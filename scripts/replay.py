import argparse
import json
import os
from http.client import HTTPException
from pathlib import Path
from time import monotonic, sleep
from urllib.error import HTTPError, URLError
from urllib.request import HTTPRedirectHandler, Request, build_opener

FIXTURES = Path(__file__).resolve().parents[1] / "events.jsonl"
EXPECTED = (
    (200, "applied"),
    (200, "applied"),
    (200, "applied"),
    (200, "stale"),
    (200, "retry"),
    (200, "duplicate_revision"),
    (200, "applied"),
    (200, "applied"),
    (200, "stale"),
    (200, "applied"),
    (200, "applied"),
    (409, "revision_conflict"),
)
KNOWN_OUTCOMES = {outcome for _, outcome in EXPECTED} | {
    "unauthorized", "forbidden", "invalid_request", "database_unavailable", "event_id_conflict",
}
NETWORK_ERRORS = (URLError, ConnectionError, TimeoutError, HTTPException)


class NoRedirects(HTTPRedirectHandler):
    def redirect_request(self, *_args, **_kwargs):
        return None


HTTP = build_opener(NoRedirects())


def request(base_url, path, token_name=None, payload=None, *, timeout=20):
    request_headers = {"Accept": "application/json"}
    if token_name:
        token = os.environ.get(token_name)
        if not token:
            raise SystemExit(f"Missing {token_name}")
        request_headers["Authorization"] = f"Bearer {token}"
        request_headers["Content-Type"] = "application/json"
    data = json.dumps(payload).encode("utf-8") if payload is not None else None
    http_request = Request(base_url + path, data=data, headers=request_headers)
    try:
        response = HTTP.open(http_request, timeout=timeout)
    except HTTPError as error:
        response = error
    with response:
        try:
            body = json.load(response)
        except ValueError:
            body = {}
        return response.status, body if isinstance(body, dict) else {}


def check_readiness(base_url):
    deadline = monotonic() + 30
    last_result = "connection unavailable"
    while monotonic() < deadline:
        try:
            status, body = request(base_url, "/readyz", timeout=5)
        except NETWORK_ERRORS:
            pass
        else:
            if (status, body) == (200, {"status": "ready"}):
                print("GET /readyz 200 ready")
                return
            last_result = f"HTTP {status}"
            if status not in (502, 503):
                break
        sleep(0.5)
    raise SystemExit(f"Readiness did not return 200 ready ({last_result})")


def replay(base_url):
    rows = FIXTURES.read_text(encoding="utf-8").splitlines()
    issues = len(rows) != len(EXPECTED)
    if issues:
        print(f"Expected {len(EXPECTED)} fixture rows, found {len(rows)}")
    for row_number, row in enumerate(rows, 1):
        fixture = json.loads(row)
        feed = fixture["feed"]
        status, body = request(base_url, "/events", f"{feed.upper()}_TOKEN", fixture["event"])
        outcome = body.get("status", body.get("detail"))
        expected = EXPECTED[row_number - 1] if row_number <= len(EXPECTED) else None
        matched = (status, outcome) == expected
        safe_outcome = "unexpected response"
        if isinstance(outcome, str) and outcome in KNOWN_OUTCOMES:
            safe_outcome = outcome
        suffix = "" if matched else f" [expected {expected}]"
        print(f"{row_number:02} {feed} {status} {safe_outcome}{suffix}")
        issues |= not matched
    return not issues


def smoke_answers(base_url):
    question = {"supplier": "  kITE beARings ", "question": "  WHAT are the payment terms? "}
    birch = request(base_url, "/answers", "BIRCH_OPERATIONS_TOKEN", question)
    expected = {
        "status": "answered",
        "net_days": 90,
        "citations": [
            {"document_id": "terms-01", "revision": 1, "line": "Payment terms: net 90 days."},
        ],
    }
    if birch != (200, expected):
        raise SystemExit("Unexpected Birch Operations answer")
    print("Birch Operations 200 " + json.dumps(birch[1], separators=(",", ":")))

    alder = request(base_url, "/answers", "ALDER_OPERATIONS_TOKEN", question)
    if alder != (200, {
        "status": "answered",
        "net_days": 30,
        "citations": [
            {"document_id": "terms-02", "revision": 1, "line": "Payment terms: net 30 days."},
        ],
    }):
        raise SystemExit("Unexpected Alder Operations answer")
    print("Alder Operations 200 answered from terms-02 only")

    finance = request(base_url, "/answers", "ALDER_FINANCE_TOKEN", question)
    if finance != (200, {
        "status": "conflicting_evidence",
        "citations": [
            {"document_id": "terms-01", "revision": 3, "line": "Payment terms: net 45 days."},
            {"document_id": "terms-02", "revision": 1, "line": "Payment terms: net 30 days."},
        ],
    }):
        raise SystemExit("Unexpected Alder Finance result")
    print("Alder Finance 200 conflicting_evidence (2 citations checked)")

    for supplier in ("Wren Plastics", "Absent supplier", "Finch Metals", "Cedar Components"):
        result = request(base_url, "/answers", "ALDER_OPERATIONS_TOKEN", {**question, "supplier": supplier})
        if result != (200, {"status": "insufficient_evidence"}):
            raise SystemExit("Unexpected Alder Operations insufficient evidence result")
    print("Alder Operations 200 insufficient_evidence for all 4 no-evidence cases")


def main():
    parser = argparse.ArgumentParser(description="Replay the supplied fixture on a fresh database")
    parser.add_argument("base_url")
    parser.add_argument("--smoke", action="store_true", help="check readiness and fixture answers")
    args = parser.parse_args()
    base_url = args.base_url.rstrip("/")
    try:
        if args.smoke:
            check_readiness(base_url)
        if not replay(base_url):
            raise SystemExit("Fixture replay had unexpected results")
        if args.smoke:
            smoke_answers(base_url)
    except NETWORK_ERRORS:
        raise SystemExit("Could not reach the API") from None


if __name__ == "__main__":
    main()
