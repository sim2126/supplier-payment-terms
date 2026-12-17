import os
from pathlib import Path

import psycopg

from app.store import connect

MIGRATIONS = Path(__file__).resolve().parents[1] / "migrations"


def migrate(direct_url: str) -> list[str]:
    applied = []
    with connect(direct_url) as db:
        db.execute("SELECT pg_advisory_xact_lock(834271953)")
        db.execute(
            """
            CREATE TABLE IF NOT EXISTS schema_migrations (
                version text PRIMARY KEY,
                applied_at timestamptz NOT NULL DEFAULT now()
            )
            """
        )
        versions = {row[0] for row in db.execute("SELECT version FROM schema_migrations")}
        for migration in sorted(MIGRATIONS.glob("*.sql")):
            if migration.name not in versions:
                db.execute(migration.read_text(encoding="utf-8"))
                db.execute("INSERT INTO schema_migrations (version) VALUES (%s)", (migration.name,))
                applied.append(migration.name)
    return applied


def main():
    direct_url = os.environ.get("DATABASE_URL_DIRECT")
    if not direct_url:
        raise SystemExit("Set DATABASE_URL_DIRECT before running migrations")
    try:
        applied = migrate(direct_url)
    except psycopg.Error as error:
        raise SystemExit(f"Migration failed ({error.sqlstate or 'connection error'})") from None
    for version in applied:
        print(f"Applied {version}")
    if not applied:
        print("Schema is up to date")


if __name__ == "__main__":
    main()
