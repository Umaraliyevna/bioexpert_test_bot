import os
import sqlite3
import sys
from datetime import datetime

import psycopg
from psycopg.rows import dict_row

SQLITE_PATH = os.getenv("SQLITE_PATH", "tests.db")
DATABASE_URL = os.getenv("DATABASE_URL", "").strip()

SCHEMA = """
CREATE TABLE IF NOT EXISTS tests (
    id BIGSERIAL PRIMARY KEY,
    title TEXT NOT NULL,
    answer_key TEXT NOT NULL,
    is_active INTEGER NOT NULL DEFAULT 1,
    is_archived INTEGER NOT NULL DEFAULT 0,
    allow_retake INTEGER NOT NULL DEFAULT 0,
    created_at TIMESTAMP NOT NULL DEFAULT CURRENT_TIMESTAMP
);
CREATE TABLE IF NOT EXISTS attempts (
    id BIGSERIAL PRIMARY KEY,
    test_id BIGINT NOT NULL REFERENCES tests(id),
    user_id BIGINT NOT NULL,
    full_name TEXT NOT NULL,
    username TEXT,
    answers TEXT NOT NULL,
    correct INTEGER NOT NULL,
    total INTEGER NOT NULL,
    created_at TIMESTAMP NOT NULL DEFAULT CURRENT_TIMESTAMP
);
CREATE TABLE IF NOT EXISTS users (
    user_id BIGINT PRIMARY KEY,
    full_name TEXT NOT NULL,
    username TEXT,
    joined_at TIMESTAMP NOT NULL DEFAULT CURRENT_TIMESTAMP
);
CREATE TABLE IF NOT EXISTS settings (
    key TEXT PRIMARY KEY,
    value TEXT NOT NULL
);
ALTER TABLE tests ADD COLUMN IF NOT EXISTS is_active INTEGER NOT NULL DEFAULT 1;
ALTER TABLE tests ADD COLUMN IF NOT EXISTS is_archived INTEGER NOT NULL DEFAULT 0;
ALTER TABLE tests ADD COLUMN IF NOT EXISTS allow_retake INTEGER NOT NULL DEFAULT 0;
"""


def rows(conn, table):
    names = {r["name"] for r in conn.execute(f"PRAGMA table_info({table})")}
    return conn.execute(f"SELECT * FROM {table}").fetchall(), names


def as_datetime(value):
    if value is None or isinstance(value, datetime):
        return value
    return datetime.fromisoformat(str(value).replace("Z", "+00:00"))


def main():
    if not DATABASE_URL:
        sys.exit("XATO: DATABASE_URL muhit o'zgaruvchisi kiritilmagan.")
    if not os.path.isfile(SQLITE_PATH):
        sys.exit(f"XATO: SQLite fayli topilmadi: {SQLITE_PATH}")

    src = sqlite3.connect(SQLITE_PATH)
    src.row_factory = sqlite3.Row
    dst = psycopg.connect(DATABASE_URL, row_factory=dict_row)

    try:
        with dst.transaction():
            with dst.cursor() as cur:
                for statement in SCHEMA.split(";"):
                    if statement.strip():
                        cur.execute(statement)

                test_rows, test_cols = rows(src, "tests")
                for r in test_rows:
                    cur.execute("""
                        INSERT INTO tests(id,title,answer_key,is_active,is_archived,allow_retake,created_at)
                        VALUES(%s,%s,%s,%s,%s,%s,%s) ON CONFLICT(id) DO NOTHING
                    """, (
                        r["id"], r["title"], r["answer_key"],
                        r["is_active"] if "is_active" in test_cols else 1,
                        r["is_archived"] if "is_archived" in test_cols else 0,
                        r["allow_retake"] if "allow_retake" in test_cols else 0,
                        as_datetime(r["created_at"]) if "created_at" in test_cols else None,
                    ))

                user_rows, _ = rows(src, "users")
                for r in user_rows:
                    cur.execute("""
                        INSERT INTO users(user_id,full_name,username,joined_at)
                        VALUES(%s,%s,%s,%s) ON CONFLICT(user_id) DO NOTHING
                    """, (r["user_id"], r["full_name"], r["username"], as_datetime(r["joined_at"])))

                attempt_rows, _ = rows(src, "attempts")
                for r in attempt_rows:
                    cur.execute("""
                        INSERT INTO attempts(id,test_id,user_id,full_name,username,answers,correct,total,created_at)
                        VALUES(%s,%s,%s,%s,%s,%s,%s,%s,%s) ON CONFLICT(id) DO NOTHING
                    """, (r["id"], r["test_id"], r["user_id"], r["full_name"], r["username"],
                          r["answers"], r["correct"], r["total"], as_datetime(r["created_at"])))

                settings_rows, _ = rows(src, "settings")
                for r in settings_rows:
                    cur.execute("""
                        INSERT INTO settings(key,value) VALUES(%s,%s)
                        ON CONFLICT(key) DO NOTHING
                    """, (r["key"], r["value"]))

                for table in ("tests", "attempts"):
                    cur.execute(
                        "SELECT setval(pg_get_serial_sequence(%s, 'id'), "
                        "GREATEST(COALESCE((SELECT MAX(id) FROM " + table + "), 1), 1), "
                        "EXISTS(SELECT 1 FROM " + table + "))",
                        (table,),
                    )

        with dst.cursor() as cur:
            print("Migratsiya yakunlandi. PostgreSQL qatorlari:")
            for table in ("tests", "users", "attempts", "settings"):
                cur.execute(f"SELECT COUNT(*) AS n FROM {table}")
                print(f"  {table}: {cur.fetchone()['n']}")
        print("SQLite manba fayli o'zgartirilmadi.")
    finally:
        src.close()
        dst.close()


if __name__ == "__main__":
    main()
