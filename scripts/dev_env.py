import os
import secrets


def main():
    password = secrets.token_urlsafe(24)
    url = f"postgresql://pilot:{password}@db:5432/pilot"
    lines = [
        f"POSTGRES_PASSWORD={password}",
        f"DATABASE_URL={url}",
        f"DATABASE_URL_DIRECT={url}",
    ]
    for company in ("ALDER", "BIRCH"):
        for role in ("FEED", "OPERATIONS", "FINANCE"):
            lines.append(f"{company}_{role}_TOKEN={secrets.token_urlsafe(32)}")
    try:
        file = os.open(".env", os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    except FileExistsError:
        raise SystemExit(".env already exists") from None
    with os.fdopen(file, "w", encoding="utf-8") as output:
        output.write("\n".join(lines) + "\n")
    print("Created .env with local demo credentials")


if __name__ == "__main__":
    main()
