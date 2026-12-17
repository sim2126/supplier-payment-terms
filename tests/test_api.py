import os
import secrets
import time
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from uuid import uuid4

import psycopg
import pytest
from fastapi.testclient import TestClient
from psycopg import sql
from psycopg.conninfo import make_conninfo

from app.main import TOKEN_IDENTITIES, Settings, create_app
from app.migrate import migrate

QUESTION = "What are the payment terms?"
NO_EVIDENCE = {"status": "insufficient_evidence"}


@dataclass
class Pilot:
    client: TestClient
    url: str
    schema: str
    tokens: dict[str, str]

    def headers(self, identity):
        return {"Authorization": f"Bearer {self.tokens[identity]}"}

    def event(self, payload, identity="alder_feed"):
        return self.client.post("/events", json=payload, headers=self.headers(identity))

    def answer(self, identity, supplier="Kite Bearings", question=QUESTION):
        return self.client.post(
            "/answers",
            json={"supplier": supplier, "question": question},
            headers=self.headers(identity),
        )


@pytest.fixture
def pilot():
    url = os.environ.get("TEST_DATABASE_URL")
    if not url:
        pytest.fail("Set TEST_DATABASE_URL to a disposable Postgres database")
    schema = f"test_{uuid4().hex}"
    with psycopg.connect(url, autocommit=True) as admin:
        admin.execute(sql.SQL("CREATE SCHEMA {}").format(sql.Identifier(schema)))
        try:
            scoped_url = make_conninfo(url, options=f"-csearch_path={schema}", application_name=schema)
            migrate(scoped_url)
            tokens = {name.removesuffix("_TOKEN").lower(): secrets.token_urlsafe(16) for name in TOKEN_IDENTITIES}
            identities = {
                tokens[name.removesuffix("_TOKEN").lower()]: identity
                for name, identity in TOKEN_IDENTITIES.items()
            }
            with TestClient(create_app(Settings(scoped_url, identities))) as client:
                yield Pilot(client, scoped_url, schema, tokens)
        finally:
            admin.execute(sql.SQL("DROP SCHEMA {} CASCADE").format(sql.Identifier(schema)))


def upsert(event_id="one", revision=1, **fields):
    return {
        "event_id": event_id,
        "document_id": "terms",
        "revision": revision,
        "operation": "upsert",
        "supplier": "Kite Bearings",
        "visibility": "operations",
        "excerpt": "Purchase schedule.\nPayment terms: net 30 days.",
        **fields,
    }


def counts(pilot):
    with psycopg.connect(pilot.url) as db:
        return db.execute(
            """
            SELECT (SELECT count(*) FROM accepted_events),
                   (SELECT count(*) FROM revisions),
                   (SELECT count(*) FROM documents)
            """
        ).fetchone()


def persisted(pilot):
    with psycopg.connect(pilot.url) as db:
        latest = db.execute(
            """
            SELECT revision, business->>'excerpt'
            FROM documents JOIN revisions USING (company, document_id, revision)
            WHERE company = 'alder' AND document_id = 'terms'
            """
        ).fetchone()
        accepted = db.execute("SELECT event_id FROM accepted_events ORDER BY event_id").fetchall()
    return latest, [row[0] for row in accepted]


def test_retries_and_revision_conflicts_include_stale_history(pilot):
    latest = upsert("latest", 3)
    assert pilot.event(latest).json() == {"status": "applied"}
    reordered = dict(reversed(list(latest.items())))
    assert pilot.event(reordered).json() == {"status": "retry"}
    changed_id = pilot.event({**latest, "document_id": "different", "revision": 5})
    assert (changed_id.status_code, changed_id.json()) == (409, {"detail": "event_id_conflict"})

    stale = upsert("stale", 2)
    assert pilot.event(stale).json() == {"status": "stale"}
    duplicate = {**stale, "event_id": "duplicate"}
    assert pilot.event(duplicate).json() == {"status": "duplicate_revision"}
    assert pilot.event(duplicate).json() == {"status": "retry"}

    corrected = {**stale, "event_id": "corrected"}
    conflict = pilot.event({**corrected, "supplier": "kite bearings"})
    assert (conflict.status_code, conflict.json()) == (409, {"detail": "revision_conflict"})
    assert pilot.event(corrected).json() == {"status": "duplicate_revision"}
    current_conflict = pilot.event(upsert("new", 3, excerpt="Different"))
    assert current_conflict.status_code == 409
    assert counts(pilot) == (4, 2, 1)
    assert persisted(pilot)[0][0] == 3


def test_withdrawal_blocks_older_update_and_allows_restore(pilot):
    assert pilot.event(upsert()).json() == {"status": "applied"}
    assert pilot.answer("alder_finance").json()["net_days"] == 30
    withdrawal = {"event_id": "withdraw", "document_id": "terms", "revision": 3, "operation": "withdraw"}
    assert pilot.event(withdrawal).json() == {"status": "applied"}
    assert pilot.event(upsert("late", 2)).json() == {"status": "stale"}
    assert pilot.answer("alder_finance").json() == NO_EVIDENCE
    assert persisted(pilot)[0] == (3, None)
    restored = upsert("restore", 2**63, excerpt="Payment terms: net 45 days.")
    assert pilot.event(restored).json() == {"status": "applied"}
    assert pilot.answer("alder_operations").json() == {
        "status": "answered",
        "net_days": 45,
        "citations": [{"document_id": "terms", "revision": 2**63, "line": restored["excerpt"]}],
    }


def test_company_role_and_question_isolation(pilot):
    alder = upsert()
    birch = upsert(excerpt="Payment terms: net 90 days.")
    assert pilot.event(alder).json() == {"status": "applied"}
    assert pilot.event(birch, "birch_feed").json() == {"status": "applied"}
    assert pilot.event(upsert("only-alder", supplier="Alder only", document_id="alder")).status_code == 200
    for role in ("finance", "operations"):
        assert pilot.answer(f"alder_{role}").json()["net_days"] == 30
        assert pilot.answer(f"birch_{role}").json()["net_days"] == 90
        assert pilot.answer(f"birch_{role}", supplier="Alder only").json() == NO_EVIDENCE
    assert pilot.event(upsert("reader"), "alder_finance").status_code == 403
    assert pilot.answer("alder_feed").status_code == 403
    assert pilot.client.post("/events", json=alder).status_code == 401
    invalid = pilot.client.post("/events", json=alder, headers={"Authorization": "Bearer unknown"})
    assert invalid.status_code == 401
    assert invalid.headers["www-authenticate"] == "Bearer"
    outside_scope = pilot.answer("alder_finance", question="When does the contract expire?")
    assert (outside_scope.status_code, outside_scope.json()) == (400, {"detail": "unsupported_question"})
    assert counts(pilot) == (3, 3, 3)


def test_latest_visibility_and_supplier_precede_filtering(pilot):
    assert pilot.event(upsert(supplier="  Straße Bearings ")).status_code == 200
    assert pilot.answer("alder_operations", "STRASSE BEARINGS").json()["net_days"] == 30
    line = "Payment terms: net 45 days."
    assert pilot.event(upsert("finance", 2, supplier="Straße Bearings", visibility="finance", excerpt=line)).status_code == 200
    hidden = pilot.answer("alder_operations", "  strasse bearings  ")
    absent = pilot.answer("alder_operations", "Missing supplier")
    assert (hidden.status_code, hidden.content) == (absent.status_code, absent.content)
    assert hidden.json() == NO_EVIDENCE
    finance = pilot.answer("alder_finance", "STRASSE bearings", "  WHAT ARE THE PAYMENT TERMS?  ")
    assert finance.json() == {
        "status": "answered",
        "net_days": 45,
        "citations": [{"document_id": "terms", "revision": 2, "line": line}],
    }
    assert pilot.event(upsert("renamed", 3, supplier="Kite Components")).status_code == 200
    assert pilot.answer("alder_finance", "Straße Bearings").json() == NO_EVIDENCE
    assert pilot.answer("alder_finance", "Kite").json() == NO_EVIDENCE
    assert pilot.answer("alder_finance", "Kite Components").json()["net_days"] == 30


def test_only_whole_supporting_lines_count_and_visible_documents_can_disagree(pilot):
    malformed = "\r\n".join([
        "A review was requested 10 days ago.",
        "Text before Payment terms: net 45 days.",
        "Payment terms: net 45 days. Text after",
        " Payment terms: net 45 days.",
        "Payment terms: net 45 days",
        "Payment terms: net 1.5 days.",
        "Payment terms: net 0 days.",
        "Payment terms: net -30 days.",
    ])
    assert pilot.event(upsert("malformed", excerpt=malformed)).status_code == 200
    assert pilot.answer("alder_finance").json() == NO_EVIDENCE

    line_30 = "Payment terms: net 30 days."
    padded_30 = "Payment terms: net 030 days."
    assert pilot.event(upsert("valid", 5, excerpt=f"{malformed}\r\n{line_30}\r\n{padded_30}")).status_code == 200
    citations = [{"document_id": "terms", "revision": 5, "line": line} for line in (line_30, padded_30)]
    assert pilot.answer("alder_finance").json() == {"status": "answered", "net_days": 30, "citations": citations}

    line_60 = "Payment terms: net 60 days."
    assert pilot.event(upsert("alternate", document_id="terms-2", excerpt=line_60)).status_code == 200
    assert pilot.answer("alder_finance").json() == {
        "status": "conflicting_evidence",
        "citations": [*citations, {"document_id": "terms-2", "revision": 1, "line": line_60}],
    }


def test_bad_requests_leave_no_data_or_secret_echo(pilot):
    event = upsert(excerpt="Private text should never be echoed")
    invalid_events = [
        {**event, "event_id": " "},
        {**event, "document_id": ""},
        *({**event, "revision": revision} for revision in (0, -1, 1.0, True, "1")),
        {**event, "operation": "delete"},
        {**event, "visibility": "public"},
        {**event, "company": "birch"},
        {**event, "excerpt": "\x00"},
        {key: value for key, value in event.items() if key != "supplier"},
        {"event_id": "withdraw", "document_id": "terms", "revision": 3, "operation": "withdraw", "excerpt": None},
    ]
    for payload in invalid_events:
        response = pilot.event(payload)
        assert (response.status_code, response.json()) == (422, {"detail": "invalid_request"})
    malformed = pilot.client.post(
        "/events",
        content='{"excerpt": "Private text should never be echoed",',
        headers={**pilot.headers("alder_feed"), "Content-Type": "application/json"},
    )
    assert (malformed.status_code, malformed.json()) == (422, {"detail": "invalid_request"})
    assert counts(pilot) == (0, 0, 0)
    assert pilot.event(event).json() == {"status": "applied"}


def race(pilot, first, second):
    with ThreadPoolExecutor(max_workers=2) as workers:
        with psycopg.connect(pilot.url) as gate, psycopg.connect(pilot.url, autocommit=True) as observer:
            gate.execute("SELECT 1 FROM companies WHERE company = 'alder' FOR UPDATE")
            pending = [workers.submit(pilot.event, event) for event in (first, second)]
            deadline = time.monotonic() + 8
            while time.monotonic() < deadline:
                blocked = observer.execute(
                    """
                    SELECT count(*) FROM pg_stat_activity
                    WHERE application_name = %s AND wait_event_type = 'Lock'
                    """,
                    (pilot.schema,),
                ).fetchone()
                if blocked == (2,):
                    break
                time.sleep(0.02)
            else:
                pytest.fail("Both HTTP requests must reach Postgres and wait on the company row")
        return [request.result(timeout=10) for request in pending]


def test_simultaneous_same_revision_has_one_winner(pilot):
    inputs = [upsert("a", 5, excerpt="Payment terms: net 30 days."), upsert("b", 5, excerpt="Payment terms: net 60 days.")]
    responses = race(pilot, *inputs)
    assert sorted(response.status_code for response in responses) == [200, 409]
    winner = inputs[0] if responses[0].status_code == 200 else inputs[1]
    assert {response.json().get("status", response.json().get("detail")) for response in responses} == {
        "applied", "revision_conflict",
    }
    assert persisted(pilot) == ((5, winner["excerpt"]), [winner["event_id"]])
    print(f"Same revision with 2 lock waiters: {[r.status_code for r in responses]}, persisted revision 5, winner {winner['event_id']}")


def test_simultaneous_different_revisions_keep_highest(pilot):
    higher = upsert("high", 7, excerpt="Payment terms: net 75 days.")
    lower_response, higher_response = race(pilot, upsert("low", 2), higher)
    assert lower_response.status_code == higher_response.status_code == 200
    assert lower_response.json()["status"] in {"stale", "applied"}
    assert higher_response.json() == {"status": "applied"}
    assert persisted(pilot) == ((7, higher["excerpt"]), ["high", "low"])
    print(f"Different revisions with 2 lock waiters: 200 {lower_response.json()['status']}, 200 applied, persisted revision 7")


def test_database_failure_rolls_back_and_retry_succeeds(pilot, caplog):
    assert pilot.event(upsert()).status_code == 200
    with psycopg.connect(pilot.url) as db:
        db.execute(
            """
            CREATE FUNCTION block_accept() RETURNS trigger LANGUAGE plpgsql AS $$
            BEGIN
                RAISE EXCEPTION 'Private failure detail';
            END
            $$;
            CREATE TRIGGER block_accept BEFORE INSERT ON accepted_events
            FOR EACH ROW EXECUTE FUNCTION block_accept();
            """
        )
    event = upsert("try-again", 2, excerpt="Payment terms: net 45 days.")
    failed = pilot.event(event)
    assert (failed.status_code, failed.json()) == (503, {"detail": "database_unavailable"})
    assert "Private failure detail" not in caplog.text
    assert counts(pilot) == (1, 1, 1)
    assert persisted(pilot)[0][0] == 1
    with psycopg.connect(pilot.url) as db:
        db.execute("DROP TRIGGER block_accept ON accepted_events")
    assert pilot.event(event).json() == {"status": "applied"}
    assert persisted(pilot)[0] == (2, event["excerpt"])
    print("Failed write returned 503, prior state survived, and identical retry applied")


def test_readiness_and_docs(pilot):
    assert migrate(pilot.url) == []
    assert pilot.client.get("/readyz").json() == {"status": "ready"}
    root = pilot.client.get("/", follow_redirects=False)
    assert (root.status_code, root.headers["location"]) == (307, "/docs")
    assert pilot.client.get("/docs").status_code == 200
    openapi = pilot.client.get("/openapi.json")
    assert "HTTPBearer" in openapi.json()["components"]["securitySchemes"]
    assert all(token not in openapi.text for token in pilot.tokens.values())
    missing_schema = make_conninfo(pilot.url, options="-csearch_path=unmigrated")
    with TestClient(create_app(Settings(missing_schema, {}))) as client:
        response = client.get("/readyz")
        assert (response.status_code, response.json()) == (503, {"status": "unavailable"})
