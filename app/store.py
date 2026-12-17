import psycopg
from psycopg.types.json import Jsonb

from app.models import Event, EventStatus, Upsert


class EventConflict(Exception):
    pass


def normalized(value: str) -> str:
    return value.strip().casefold()


def connect(database_url: str) -> psycopg.Connection:
    return psycopg.connect(database_url, connect_timeout=5, prepare_threshold=None)


def ingest(database_url: str, company: str, event: Event) -> EventStatus:
    document_key = (company, event.document_id, event.revision)
    business = event.model_dump(exclude={"event_id", "document_id", "revision"})
    supplier_key = normalized(event.supplier) if isinstance(event, Upsert) else None
    with connect(database_url) as db:
        db.isolation_level = psycopg.IsolationLevel.READ_COMMITTED
        # Serialize writers for this company until the event and latest pointer commit.
        db.execute("SELECT 1 FROM companies WHERE company = %s FOR UPDATE", (company,))
        accepted = db.execute(
            """
            SELECT document_id, revision, business
            FROM accepted_events JOIN revisions USING (company, document_id, revision)
            WHERE company = %s AND event_id = %s
            """,
            (company, event.event_id),
        ).fetchone()
        if accepted is not None:
            if accepted == (event.document_id, event.revision, business):
                return "retry"
            raise EventConflict("event_id_conflict")

        prior = db.execute(
            """
            SELECT business FROM revisions
            WHERE company = %s AND document_id = %s AND revision = %s
            """,
            document_key,
        ).fetchone()
        if prior is not None:
            if prior[0] != business:
                raise EventConflict("revision_conflict")
            status = "duplicate_revision"
        else:
            db.execute(
                """
                INSERT INTO revisions (company, document_id, revision, business, supplier_key)
                VALUES (%s, %s, %s, %s, %s)
                """,
                (*document_key, Jsonb(business), supplier_key),
            )
            latest = db.execute(
                """
                INSERT INTO documents (company, document_id, revision)
                VALUES (%s, %s, %s)
                ON CONFLICT (company, document_id) DO UPDATE SET revision = EXCLUDED.revision
                WHERE documents.revision < EXCLUDED.revision
                RETURNING revision
                """,
                document_key,
            ).fetchone()
            status = "applied" if latest is not None else "stale"
        db.execute(
            """
            INSERT INTO accepted_events (company, event_id, document_id, revision)
            VALUES (%s, %s, %s, %s)
            """,
            (company, event.event_id, event.document_id, event.revision),
        )
        return status


def visible_excerpts(database_url: str, company: str, supplier: str, finance: bool):
    with connect(database_url) as db:
        # Resolve the latest pointer before checking supplier and visibility.
        return db.execute(
            """
            SELECT document_id, revision, business->>'excerpt'
            FROM documents JOIN revisions USING (company, document_id, revision)
            WHERE company = %s AND supplier_key = %s
              AND business->>'operation' = 'upsert'
              AND (business->>'visibility' = 'operations' OR %s)
            ORDER BY document_id COLLATE "C"
            """,
            (company, normalized(supplier), finance),
        ).fetchall()


def is_ready(database_url: str) -> bool:
    with connect(database_url) as db:
        row = db.execute(
            "SELECT count(*) FROM companies WHERE company IN ('alder', 'birch')"
        ).fetchone()
        return row == (2,)
