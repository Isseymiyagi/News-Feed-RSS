import time
from psycopg import OperationalError, InterfaceError
from news_vault_supabase_db import get_connection

class DatabaseUnavailable(RuntimeError): pass

def db(operation, retry=True):
    # Never replay a non-idempotent quota reservation after an ambiguous commit.
    for attempt in range(5 if retry else 1):
        try:
            with get_connection() as conn:
                return operation(conn)
        except (OperationalError, InterfaceError) as exc:
            if not retry or attempt == 4:
                raise DatabaseUnavailable('Database operation failed; stopping safely') from exc
            time.sleep(2**(attempt+1))

