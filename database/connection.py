"""SQLite Connection Management module for Ishmael.

Provides context-managed database connections with WAL mode and foreign key support enabled.
"""

from contextlib import contextmanager
from pathlib import Path
import sqlite3
from typing import Generator


@contextmanager
def get_db_connection(db_path: str) -> Generator[sqlite3.Connection, None, None]:
    """Context manager for managing SQLite database connections.

    Enforces:
    - Row factory set to sqlite3.Row for dict-like column access.
    - PRAGMA foreign_keys = ON.
    - Automatic commit on exit or rollback on exception.

    Args:

        db_path: Relative or absolute path to SQLite database file.

    Yields:

        Active sqlite3.Connection instance.
    """
    path = Path(db_path)
    if path.parent and not path.parent.exists():
        path.parent.mkdir(parents=True, exist_ok=True)

    conn = sqlite3.connect(path, timeout=30.0)
    conn.row_factory = sqlite3.Row

    try:
        conn.execute("PRAGMA foreign_keys = ON;")
        conn.execute("PRAGMA journal_mode = WAL;")
        yield conn
        conn.commit()
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()
