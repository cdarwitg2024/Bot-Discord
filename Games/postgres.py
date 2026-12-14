import os
import sqlite3
from contextlib import contextmanager

import psycopg


def backend():
    value = os.getenv("MIKU_DB", "sqlite").strip().lower()
    if value not in ("sqlite", "supabase"):
        raise ValueError("MIKU_DB debe ser sqlite o supabase")
    return value


class Queries:
    """Las consultas compartidas usan ? solo como marcador de parámetro."""
    def __init__(self, conn):
        self.conn = conn

    def execute(self, query, args=()):
        return self.conn.execute(query.replace("?", "%s"), args)

    def executemany(self, query, rows):
        with self.conn.cursor() as cursor:
            cursor.executemany(query.replace("?", "%s"), rows)


@contextmanager
def postgres_transaction():
    url = os.getenv("SUPABASE_DB_URL", "").strip()
    if not url:
        raise RuntimeError("Falta SUPABASE_DB_URL")
    try:
        with psycopg.connect(url, sslmode="require", connect_timeout=12,
                             prepare_threshold=None) as conn:
            conn.execute("SET LOCAL search_path TO miku_bot")
            conn.execute("SET LOCAL TIME ZONE 'UTC'")
            conn.execute("SET LOCAL statement_timeout = '20s'")
            # Equivalente a BEGIN IMMEDIATE para las operaciones de leer y modificar.
            conn.execute("SELECT pg_advisory_xact_lock(76492153)")
            yield Queries(conn)
    except psycopg.Error as exc:
        # Mantener el manejo de errores de los comandos sin registrar credenciales.
        raise sqlite3.DatabaseError(
            f"Supabase: {type(exc).__name__} ({exc.sqlstate or 'conexión'})"
        ) from None
