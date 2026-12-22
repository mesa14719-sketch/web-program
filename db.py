import os
import json
import psycopg2
from psycopg2.extras import Json
from contextlib import contextmanager

# ✅ الرابط مباشرة — أو من متغير البيئة إذا حبيت
DATABASE_URL = os.environ.get(
    "DATABASE_URL",
    "postgresql://neondb_owner:npg_YCJ4kq5wHBWT@ep-aged-moon-bn0k41zd-pooler.c-10.us-east-2.aws.neon.tech/neondb?sslmode=require&channel_binding=require"
)

def get_conn():
    return psycopg2.connect(DATABASE_URL, sslmode='require')

@contextmanager
def db():
    conn = get_conn()
    try:
        yield conn
    finally:
        conn.close()

def init_db():
    with db() as conn:
        with conn.cursor() as cur:
            cur.execute("""
                CREATE TABLE IF NOT EXISTS kv (
                    key TEXT PRIMARY KEY,
                    value JSONB NOT NULL
                )
            """)
            cur.execute("""
                CREATE TABLE IF NOT EXISTS bot_files (
                    id SERIAL PRIMARY KEY,
                    bot_id TEXT NOT NULL,
                    path TEXT NOT NULL,
                    content BYTEA NOT NULL,
                    is_dir BOOLEAN DEFAULT FALSE,
                    UNIQUE(bot_id, path)
                )
            """)
            cur.execute("""
                CREATE INDEX IF NOT EXISTS idx_bot_files_bot_id
                ON bot_files(bot_id)
            """)
        conn.commit()

# ===== KV (state + config) =====

def kv_get(key, default=None):
    with db() as conn:
        with conn.cursor() as cur:
            cur.execute("SELECT value FROM kv WHERE key = %s", (key,))
            row = cur.fetchone()
            return row[0] if row else default

def kv_set(key, value):
    with db() as conn:
        with conn.cursor() as cur:
            cur.execute("""
                INSERT INTO kv (key, value)
                VALUES (%s, %s)
                ON CONFLICT (key) DO UPDATE SET value = EXCLUDED.value
            """, (key, Json(value)))
        conn.commit()

# ===== BOT FILES =====

def file_save(bot_id, rel_path, content_bytes, is_dir=False):
    with db() as conn:
        with conn.cursor() as cur:
            cur.execute("""
                INSERT INTO bot_files (bot_id, path, content, is_dir)
                VALUES (%s, %s, %s, %s)
                ON CONFLICT (bot_id, path) DO UPDATE
                SET content = EXCLUDED.content,
                    is_dir = EXCLUDED.is_dir
            """, (bot_id, rel_path, psycopg2.Binary(content_bytes), is_dir))
        conn.commit()

def file_get(bot_id, rel_path):
    with db() as conn:
        with conn.cursor() as cur:
            cur.execute(
                "SELECT content FROM bot_files WHERE bot_id = %s AND path = %s AND is_dir = FALSE",
                (bot_id, rel_path),
            )
            row = cur.fetchone()
            return bytes(row[0]) if row else None

def file_delete(bot_id, rel_path=None):
    with db() as conn:
        with conn.cursor() as cur:
            if rel_path is None:
                cur.execute("DELETE FROM bot_files WHERE bot_id = %s", (bot_id,))
            else:
                cur.execute(
                    "DELETE FROM bot_files WHERE bot_id = %s AND path = %s",
                    (bot_id, rel_path),
                )
        conn.commit()

def file_list(bot_id):
    with db() as conn:
        with conn.cursor() as cur:
            cur.execute(
                "SELECT path, is_dir FROM bot_files WHERE bot_id = %s ORDER BY path",
                (bot_id,),
            )
            return cur.fetchall()

def bot_delete_all(bot_id):
    with db() as conn:
        with conn.cursor() as cur:
            cur.execute("DELETE FROM bot_files WHERE bot_id = %s", (bot_id,))
        conn.commit()
