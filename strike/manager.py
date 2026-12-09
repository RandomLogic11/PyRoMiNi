"""Strike Management Module for Ishmael Guild Management System.

Provides high-level business logic for issuing strikes, format strike warnings,
and inspecting member strike records.
"""

from typing import Any, Dict, List

import sqlite3

from database.repository import add_strike, get_player_strikes, remove_strike


def issue_member_strike(
    conn: sqlite3.Connection,
    player_name: str,
    reason: str,
    issued_by: str = "Admin",
    strike_type: str = "minor",
    multiplier: int = 1,
) -> Dict[str, Any]:
    """Issue a strike warning record to a player by in-game name.

    Args:

        conn: Active SQLite connection.
        player_name: Username string.
        reason: Reason for strike.
        issued_by: Issuer username or Discord tag.
        strike_type: 'minor' or 'major'.
        multiplier: Penalty multiplier (default 1).

    Returns:

        Strike result dictionary.
    """
    return add_strike(
        conn,
        player_name=player_name,
        reason=reason,
        issued_by=issued_by,
        strike_type=strike_type,
        multiplier=multiplier,
    )


def revoke_member_strike(conn: sqlite3.Connection, strike_id: int) -> bool:
    """Revoke a strike record by strike ID.

    Args:

        conn: Active SQLite connection.
        strike_id: Primary key strike ID.

    Returns:

        True if strike was found and deleted, False otherwise.
    """
    return remove_strike(conn, strike_id=strike_id)


def list_member_strikes(
    conn: sqlite3.Connection,
    player_name: str = None,
) -> List[Dict[str, Any]]:
    """Retrieve strikes for a specific player or all guild members with strikes.

    Args:

        conn: Active SQLite connection.
        player_name: Optional username string filter.

    Returns:

        List of strike dict records.
    """
    return get_player_strikes(conn, player_name=player_name)
