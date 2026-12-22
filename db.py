import psycopg2
from contextlib import contextmanager

DATABASE_URL = "postgresql://neondb_owner:npg_YCJ4kq5wHBWT@ep-aged-moon-bn0k41zd-pooler.c-10.us-east-2.aws.neon.tech/neondb?sslmode=require&channel_binding=require"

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
                CREATE TABLE IF NOT EXISTS users (
                    user_id BIGINT PRIMARY KEY,
                    username TEXT,
                    points INTEGER DEFAULT 0
                )
            """)
        conn.commit()

def save_user(user_id, username):
    with db() as conn:
        with conn.cursor() as cur:
            cur.execute("""
                INSERT INTO users (user_id, username)
                VALUES (%s, %s)
                ON CONFLICT (user_id) DO UPDATE SET username = EXCLUDED.username
            """, (user_id, username))
        conn.commit()

def get_points(user_id):
    with db() as conn:
        with conn.cursor() as cur:
            cur.execute("SELECT points FROM users WHERE user_id = %s", (user_id,))
            row = cur.fetchone()
    return row[0] if row else 0
