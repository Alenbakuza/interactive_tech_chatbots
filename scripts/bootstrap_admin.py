#!/usr/bin/env python3
import os
import sys
from werkzeug.security import generate_password_hash
from psycopg import connect

def main() -> int:
    db_url = os.getenv("DATABASE_URL", "").strip()
    username = os.getenv("DASHBOARD_ADMIN_USERNAME", "admin").strip()
    password = os.getenv("DASHBOARD_ADMIN_PASSWORD", "").strip()
    if not db_url:
        print("DATABASE_URL is required", file=sys.stderr)
        return 2
    if not password:
        print("DASHBOARD_ADMIN_PASSWORD is required", file=sys.stderr)
        return 2

    with connect(db_url) as conn:
        with conn.cursor() as cur:
            cur.execute(
                """
                INSERT INTO users(username, password_hash, role, created_at)
                VALUES (%s, %s, 'admin', NOW())
                ON CONFLICT(username) DO UPDATE
                SET password_hash = EXCLUDED.password_hash,
                    role = 'admin'
                """,
                (username, generate_password_hash(password, method="pbkdf2:sha256", salt_length=16)),
            )
        conn.commit()
    print(f"Admin user '{username}' is ready.")
    return 0

if __name__ == "__main__":
    raise SystemExit(main())
