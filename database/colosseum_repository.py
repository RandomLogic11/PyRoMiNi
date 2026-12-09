"""Database repository for Dragon Realm Colosseum matchmaking, LFG pool, and team management."""

import sqlite3
import time
from typing import Any, Dict, List, Optional


def _row_to_dict(cursor: sqlite3.Cursor, row: Any) -> Dict[str, Any]:
    if row is None:
        return {}
    if hasattr(row, "keys"):
        return dict(row)
    return dict(zip([c[0] for c in cursor.description], row))


def get_linked_player_profile(conn: sqlite3.Connection, discord_id: str) -> Optional[Dict[str, Any]]:
    """Retrieves player profile (name, level, class) by Discord ID, checking players table, alt_links, and boss_farm_accounts."""
    cursor = conn.cursor()
    cursor.execute(
        """
        SELECT id, pid, player_name, role, level, player_class, last_login, avatar_url, discord_id
        FROM players
        WHERE discord_id = ?;
        """,
        (str(discord_id),),
    )
    row = cursor.fetchone()
    if row:
        return _row_to_dict(cursor, row)

    # Check alt_links if present
    try:
        cursor.execute("SELECT main_pid FROM alt_links WHERE discord_id = ?;", (str(discord_id),))
        alt_row = cursor.fetchone()
        if alt_row and alt_row[0]:
            cursor.execute(
                """
                SELECT id, pid, player_name, role, level, player_class, last_login, avatar_url, discord_id
                FROM players
                WHERE pid = ?;
                """,
                (str(alt_row[0]),),
            )
            row = cursor.fetchone()
            if row:
                return _row_to_dict(cursor, row)
    except Exception:
        pass

    # Check boss_farm_accounts
    try:
        cursor.execute("SELECT ign FROM boss_farm_accounts WHERE discord_id = ?;", (str(discord_id),))
        b_row = cursor.fetchone()
        if b_row and b_row[0]:
            cursor.execute(
                """
                SELECT id, pid, player_name, role, level, player_class, last_login, avatar_url, discord_id
                FROM players
                WHERE LOWER(player_name) = LOWER(?);
                """,
                (str(b_row[0]),),
            )
            row = cursor.fetchone()
            if row:
                return _row_to_dict(cursor, row)
    except Exception:
        pass

    return None


def get_colosseum_lfg(conn: sqlite3.Connection) -> List[Dict[str, Any]]:
    """Retrieves all players in the LFG pool, ordered by Level descending (highest at top), then joined_at ascending.
    Dynamically pulls the latest player level from the players table if available.
    """
    cursor = conn.cursor()
    cursor.execute(
        """
        SELECT l.discord_id,
               COALESCE(p.player_name, l.player_name) AS player_name,
               COALESCE(NULLIF(p.level, 0), l.level) AS level,
               l.base_class,
               l.adv_class,
               l.joined_at
        FROM colosseum_lfg l
        LEFT JOIN players p ON p.discord_id = l.discord_id
        ORDER BY level DESC, l.joined_at ASC;
        """
    )
    rows = cursor.fetchall()
    return [_row_to_dict(cursor, r) for r in rows]


def get_colosseum_player_lfg(conn: sqlite3.Connection, discord_id: str) -> Optional[Dict[str, Any]]:
    """Gets a specific player's LFG entry if present, reflecting latest level from players table."""
    cursor = conn.cursor()
    cursor.execute(
        """
        SELECT l.discord_id,
               COALESCE(p.player_name, l.player_name) AS player_name,
               COALESCE(NULLIF(p.level, 0), l.level) AS level,
               l.base_class,
               l.adv_class,
               l.joined_at
        FROM colosseum_lfg l
        LEFT JOIN players p ON p.discord_id = l.discord_id
        WHERE l.discord_id = ?;
        """,
        (str(discord_id),),
    )
    row = cursor.fetchone()
    return _row_to_dict(cursor, row) if row else None


def add_to_colosseum_lfg(
    conn: sqlite3.Connection,
    discord_id: str,
    player_name: str,
    level: int,
    base_class: str,
    adv_class: str,
) -> None:
    """Enlists or updates a player in the Colosseum LFG pool."""
    cursor = conn.cursor()
    now = int(time.time())
    cursor.execute(
        """
        INSERT INTO colosseum_lfg (discord_id, player_name, level, base_class, adv_class, joined_at)
        VALUES (?, ?, ?, ?, ?, ?)
        ON CONFLICT(discord_id) DO UPDATE SET
            player_name = excluded.player_name,
            level = excluded.level,
            base_class = excluded.base_class,
            adv_class = excluded.adv_class,
            joined_at = excluded.joined_at;
        """,
        (str(discord_id), player_name, level, base_class, adv_class, now),
    )
    conn.commit()


def remove_from_colosseum_lfg(conn: sqlite3.Connection, discord_id: str) -> bool:
    """Removes a player from the Colosseum LFG pool."""
    cursor = conn.cursor()
    cursor.execute("DELETE FROM colosseum_lfg WHERE discord_id = ?;", (str(discord_id),))
    conn.commit()
    return cursor.rowcount > 0


def create_colosseum_team(
    conn: sqlite3.Connection,
    team_id: str,
    team_name: str,
    leader_discord_id: str,
    leader_name: str,
    leader_level: int,
    leader_adv_class: str,
    channel_id: str,
    thread_id: Optional[str] = None,
    message_id: Optional[str] = None,
    max_members: int = 5,
) -> None:
    """Creates a new Colosseum team and enlists the leader as the first member."""
    cursor = conn.cursor()
    now = int(time.time())
    cursor.execute(
        """
        INSERT INTO colosseum_teams (
            team_id, team_name, leader_discord_id, leader_name, leader_level,
            leader_adv_class, thread_id, message_id, channel_id, max_members, created_at
        )
        VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?);
        """,
        (
            str(team_id),
            team_name,
            str(leader_discord_id),
            leader_name,
            leader_level,
            leader_adv_class,
            str(thread_id) if thread_id else None,
            str(message_id) if message_id else None,
            str(channel_id),
            max_members,
            now,
        ),
    )
    cursor.execute(
        """
        INSERT INTO colosseum_team_members (
            team_id, discord_id, player_name, level, adv_class, is_leader, joined_at
        )
        VALUES (?, ?, ?, ?, ?, 1, ?);
        """,
        (str(team_id), str(leader_discord_id), leader_name, leader_level, leader_adv_class, now),
    )
    conn.commit()


def get_colosseum_teams(conn: sqlite3.Connection) -> List[Dict[str, Any]]:
    """Retrieves all active Colosseum teams ordered by creation time, reflecting latest leader level."""
    cursor = conn.cursor()
    cursor.execute(
        """
        SELECT t.team_id, t.team_name, t.leader_discord_id,
               COALESCE(p.player_name, t.leader_name) AS leader_name,
               COALESCE(NULLIF(p.level, 0), t.leader_level) AS leader_level,
               t.leader_adv_class, t.thread_id, t.message_id, t.channel_id, t.max_members, t.created_at
        FROM colosseum_teams t
        LEFT JOIN players p ON p.discord_id = t.leader_discord_id
        ORDER BY t.created_at ASC;
        """
    )
    rows = cursor.fetchall()
    return [_row_to_dict(cursor, r) for r in rows]


def get_colosseum_team(conn: sqlite3.Connection, team_id: str) -> Optional[Dict[str, Any]]:
    """Gets a specific team by team_id, reflecting latest leader level."""
    cursor = conn.cursor()
    cursor.execute(
        """
        SELECT t.team_id, t.team_name, t.leader_discord_id,
               COALESCE(p.player_name, t.leader_name) AS leader_name,
               COALESCE(NULLIF(p.level, 0), t.leader_level) AS leader_level,
               t.leader_adv_class, t.thread_id, t.message_id, t.channel_id, t.max_members, t.created_at
        FROM colosseum_teams t
        LEFT JOIN players p ON p.discord_id = t.leader_discord_id
        WHERE t.team_id = ?;
        """,
        (str(team_id),),
    )
    row = cursor.fetchone()
    return _row_to_dict(cursor, row) if row else None


def get_colosseum_team_by_name(conn: sqlite3.Connection, team_name: str) -> Optional[Dict[str, Any]]:
    """Checks if an active team with the given name exists (case-insensitive)."""
    cursor = conn.cursor()
    cursor.execute(
        """
        SELECT t.team_id, t.team_name, t.leader_discord_id,
               COALESCE(p.player_name, t.leader_name) AS leader_name,
               COALESCE(NULLIF(p.level, 0), t.leader_level) AS leader_level,
               t.leader_adv_class, t.thread_id, t.message_id, t.channel_id, t.max_members, t.created_at
        FROM colosseum_teams t
        LEFT JOIN players p ON p.discord_id = t.leader_discord_id
        WHERE LOWER(t.team_name) = LOWER(?);
        """,
        (team_name.strip(),),
    )
    row = cursor.fetchone()
    return _row_to_dict(cursor, row) if row else None


def get_colosseum_team_by_member(conn: sqlite3.Connection, discord_id: str) -> Optional[Dict[str, Any]]:
    """Finds any team where the given Discord user is currently enrolled (as leader or member)."""
    cursor = conn.cursor()
    cursor.execute(
        """
        SELECT t.team_id, t.team_name, t.leader_discord_id,
               COALESCE(p.player_name, t.leader_name) AS leader_name,
               COALESCE(NULLIF(p.level, 0), t.leader_level) AS leader_level,
               t.leader_adv_class, t.thread_id, t.message_id, t.channel_id, t.max_members, t.created_at,
               m.is_leader, m.adv_class
        FROM colosseum_team_members m
        JOIN colosseum_teams t ON m.team_id = t.team_id
        LEFT JOIN players p ON p.discord_id = t.leader_discord_id
        WHERE m.discord_id = ?;
        """,
        (str(discord_id),),
    )
    row = cursor.fetchone()
    return _row_to_dict(cursor, row) if row else None


def get_colosseum_team_members(conn: sqlite3.Connection, team_id: str) -> List[Dict[str, Any]]:
    """Retrieves all members of a team, leader first, then by joined_at ascending, reflecting latest member levels."""
    cursor = conn.cursor()
    cursor.execute(
        """
        SELECT m.team_id, m.discord_id,
               COALESCE(p.player_name, m.player_name) AS player_name,
               COALESCE(NULLIF(p.level, 0), m.level) AS level,
               m.adv_class, m.is_leader, m.joined_at
        FROM colosseum_team_members m
        LEFT JOIN players p ON p.discord_id = m.discord_id
        WHERE m.team_id = ?
        ORDER BY m.is_leader DESC, m.joined_at ASC;
        """,
        (str(team_id),),
    )
    rows = cursor.fetchall()
    return [_row_to_dict(cursor, r) for r in rows]


def add_colosseum_team_member(
    conn: sqlite3.Connection,
    team_id: str,
    discord_id: str,
    player_name: str,
    level: int,
    adv_class: str,
    is_leader: int = 0,
) -> None:
    """Adds a member to an existing Colosseum team."""
    cursor = conn.cursor()
    now = int(time.time())
    cursor.execute(
        """
        INSERT INTO colosseum_team_members (
            team_id, discord_id, player_name, level, adv_class, is_leader, joined_at
        )
        VALUES (?, ?, ?, ?, ?, ?, ?)
        ON CONFLICT(team_id, discord_id) DO UPDATE SET
            player_name = excluded.player_name,
            level = excluded.level,
            adv_class = excluded.adv_class;
        """,
        (str(team_id), str(discord_id), player_name, level, adv_class, is_leader, now),
    )
    conn.commit()


def remove_colosseum_team_member(conn: sqlite3.Connection, team_id: str, discord_id: str) -> bool:
    """Removes a member from a team."""
    cursor = conn.cursor()
    cursor.execute(
        """
        DELETE FROM colosseum_team_members
        WHERE team_id = ? AND discord_id = ?;
        """,
        (str(team_id), str(discord_id)),
    )
    conn.commit()
    return cursor.rowcount > 0


def update_colosseum_team_message_id(conn: sqlite3.Connection, team_id: str, message_id: Optional[str]) -> None:
    """Updates the message_id of the team's card in the channel."""
    cursor = conn.cursor()
    cursor.execute(
        "UPDATE colosseum_teams SET message_id = ? WHERE team_id = ?;",
        (str(message_id) if message_id is not None else None, str(team_id)),
    )
    conn.commit()


def update_colosseum_team_thread_id(conn: sqlite3.Connection, team_id: str, thread_id: str) -> None:
    """Updates the private thread_id of the team."""
    cursor = conn.cursor()
    cursor.execute(
        "UPDATE colosseum_teams SET thread_id = ? WHERE team_id = ?;",
        (str(thread_id), str(team_id)),
    )
    conn.commit()


def disband_colosseum_team(conn: sqlite3.Connection, team_id: str) -> bool:
    """Disbands a team, returns enrolled voyagers to the LFG pool, and deletes the team records."""
    if not team_id:
        return False
    cursor = conn.cursor()
    # 1. Fetch current members to return voyagers to LFG pool
    cursor.execute(
        """
        SELECT m.discord_id, m.player_name, m.level, m.adv_class, m.is_leader,
               COALESCE(p.player_class, 'Unknown') as player_class
        FROM colosseum_team_members m
        LEFT JOIN players p ON p.discord_id = m.discord_id
        WHERE m.team_id = ?;
        """,
        (str(team_id),),
    )
    members = cursor.fetchall()
    now = int(time.time())
    for m in members:
        is_ldr = m["is_leader"] if hasattr(m, "keys") else m[4]
        if not is_ldr:
            did = str(m["discord_id"] if hasattr(m, "keys") else m[0])
            p_name = m["player_name"] if hasattr(m, "keys") else m[1]
            p_lvl = m["level"] if hasattr(m, "keys") else m[2]
            p_adv = m["adv_class"] if hasattr(m, "keys") else m[3]
            p_cls = m["player_class"] if hasattr(m, "keys") else m[5]
            # Resolve base class
            b_cls = "Warrior"
            if p_cls:
                low = str(p_cls).lower()
                if low in ("cleric", "saint", "inquisitor"):
                    b_cls = "Cleric"
                elif low in ("hunter", "archer", "assassin"):
                    b_cls = "Hunter"
                elif low in ("mage", "grand mage", "mage knight"):
                    b_cls = "Mage"
            cursor.execute(
                """
                INSERT INTO colosseum_lfg (discord_id, player_name, level, base_class, adv_class, joined_at)
                VALUES (?, ?, ?, ?, ?, ?)
                ON CONFLICT(discord_id) DO UPDATE SET
                    player_name = excluded.player_name,
                    level = excluded.level,
                    base_class = excluded.base_class,
                    adv_class = excluded.adv_class,
                    joined_at = excluded.joined_at;
                """,
                (did, p_name, p_lvl, b_cls, p_adv, now),
            )

    cursor.execute("DELETE FROM colosseum_team_members WHERE team_id = ?;", (str(team_id),))
    cursor.execute("DELETE FROM colosseum_teams WHERE team_id = ?;", (str(team_id),))
    conn.commit()
    return cursor.rowcount > 0


def get_colosseum_config(conn: sqlite3.Connection, key: str) -> Optional[str]:
    """Fetches a configuration value by key."""
    cursor = conn.cursor()
    cursor.execute("SELECT value FROM colosseum_config WHERE key = ?;", (key,))
    row = cursor.fetchone()
    return row[0] if row else None


def set_colosseum_config(conn: sqlite3.Connection, key: str, value: str) -> None:
    """Stores a configuration key/value pair."""
    cursor = conn.cursor()
    cursor.execute(
        """
        INSERT INTO colosseum_config (key, value) VALUES (?, ?)
        ON CONFLICT(key) DO UPDATE SET value = excluded.value;
        """,
        (key, str(value)),
    )
    conn.commit()


def reset_all_colosseum_data(conn: sqlite3.Connection) -> None:
    """Clears all LFG entries, teams, and team members for season/cycle reset."""
    cursor = conn.cursor()
    cursor.execute("DELETE FROM colosseum_team_members;")
    cursor.execute("DELETE FROM colosseum_teams;")
    cursor.execute("DELETE FROM colosseum_lfg;")
    conn.commit()


def sync_colosseum_levels_from_roster(conn: sqlite3.Connection) -> int:
    """Synchronizes stored levels in colosseum_lfg, colosseum_team_members, and colosseum_teams
    with the most recent level in the players table (updated via guild_members.php).
    Also links any unlinked discord_ids in players from boss_farm_accounts or alt_links,
    and normalizes obsolete advanced classes if a player's base class changed.
    """
    cursor = conn.cursor()
    updated_count = 0

    # 0. Sync missing discord_ids into players table from boss_farm_accounts and alt_links if available
    try:
        cursor.execute(
            """
            UPDATE players
            SET discord_id = (
                SELECT b.discord_id FROM boss_farm_accounts b
                WHERE LOWER(b.ign) = LOWER(players.player_name)
                   OR LOWER(b.ign) = LOWER(REPLACE(players.player_name, '[AHAB] ', ''))
                LIMIT 1
            )
            WHERE (discord_id IS NULL OR discord_id = '')
              AND EXISTS (
                SELECT 1 FROM boss_farm_accounts b
                WHERE LOWER(b.ign) = LOWER(players.player_name)
                   OR LOWER(b.ign) = LOWER(REPLACE(players.player_name, '[AHAB] ', ''))
              );
            """
        )
        updated_count += cursor.rowcount
    except Exception:
        pass

    try:
        cursor.execute(
            """
            UPDATE players
            SET discord_id = (
                SELECT a.discord_id FROM alt_links a
                WHERE a.main_pid = players.pid
                LIMIT 1
            )
            WHERE (discord_id IS NULL OR discord_id = '')
              AND EXISTS (
                SELECT 1 FROM alt_links a
                WHERE a.main_pid = players.pid
              );
            """
        )
        updated_count += cursor.rowcount
    except Exception:
        pass

    try:
        # 1. Update colosseum_lfg levels
        cursor.execute(
            """
            UPDATE colosseum_lfg
            SET level = (
                SELECT p.level FROM players p
                WHERE p.discord_id = colosseum_lfg.discord_id
                LIMIT 1
            )
            WHERE EXISTS (
                SELECT 1 FROM players p
                WHERE p.discord_id = colosseum_lfg.discord_id
                  AND p.level > 0
                  AND p.level != colosseum_lfg.level
            );
            """
        )
        updated_count += cursor.rowcount

        # 2. Update colosseum_lfg base_class and normalize adv_class if base class changed
        cursor.execute(
            """
            UPDATE colosseum_lfg
            SET base_class = (
                SELECT CASE
                    WHEN LOWER(p.player_class) IN ('warrior', 'berserker', 'paladin') THEN 'Warrior'
                    WHEN LOWER(p.player_class) IN ('cleric', 'saint', 'inquisitor') THEN 'Cleric'
                    WHEN LOWER(p.player_class) IN ('hunter', 'archer', 'assassin') THEN 'Hunter'
                    WHEN LOWER(p.player_class) IN ('mage', 'grand mage', 'mage knight') THEN 'Mage'
                    ELSE p.player_class
                END
                FROM players p
                WHERE p.discord_id = colosseum_lfg.discord_id
                LIMIT 1
            )
            WHERE EXISTS (
                SELECT 1 FROM players p
                WHERE p.discord_id = colosseum_lfg.discord_id
                  AND p.player_class IS NOT NULL
                  AND p.player_class != 'Unknown'
            );
            """
        )
        updated_count += cursor.rowcount

        cursor.execute(
            """
            UPDATE colosseum_lfg
            SET adv_class = 'Berserker'
            WHERE base_class = 'Warrior'
              AND adv_class NOT IN ('Berserker', 'Paladin');
            """
        )
        updated_count += cursor.rowcount

        # 3. Update colosseum_team_members levels
        cursor.execute(
            """
            UPDATE colosseum_team_members
            SET level = (
                SELECT p.level FROM players p
                WHERE p.discord_id = colosseum_team_members.discord_id
                LIMIT 1
            )
            WHERE EXISTS (
                SELECT 1 FROM players p
                WHERE p.discord_id = colosseum_team_members.discord_id
                  AND p.level > 0
                  AND p.level != colosseum_team_members.level
            );
            """
        )
        updated_count += cursor.rowcount

        # 4. If a member's player_class changed to Warrior, update adv_class from obsolete class (e.g. Inquisitor) to Berserker
        cursor.execute(
            """
            UPDATE colosseum_team_members
            SET adv_class = 'Berserker'
            WHERE adv_class IN ('Saint', 'Inquisitor', 'Archer', 'Assassin', 'Grand Mage', 'Mage Knight')
              AND EXISTS (
                  SELECT 1 FROM players p
                  WHERE p.discord_id = colosseum_team_members.discord_id
                    AND LOWER(p.player_class) IN ('warrior', 'berserker', 'paladin')
              );
            """
        )
        updated_count += cursor.rowcount

        # 5. Update colosseum_teams leader_level
        cursor.execute(
            """
            UPDATE colosseum_teams
            SET leader_level = (
                SELECT p.level FROM players p
                WHERE p.discord_id = colosseum_teams.leader_discord_id
                LIMIT 1
            )
            WHERE EXISTS (
                SELECT 1 FROM players p
                WHERE p.discord_id = colosseum_teams.leader_discord_id
                  AND p.level > 0
                  AND p.level != colosseum_teams.leader_level
            );
            """
        )
        updated_count += cursor.rowcount

        # 6. If a leader's player_class changed to Warrior, update leader_adv_class
        cursor.execute(
            """
            UPDATE colosseum_teams
            SET leader_adv_class = 'Berserker'
            WHERE leader_adv_class IN ('Saint', 'Inquisitor', 'Archer', 'Assassin', 'Grand Mage', 'Mage Knight')
              AND EXISTS (
                  SELECT 1 FROM players p
                  WHERE p.discord_id = colosseum_teams.leader_discord_id
                    AND LOWER(p.player_class) IN ('warrior', 'berserker', 'paladin')
              );
            """
        )
        updated_count += cursor.rowcount

        conn.commit()
    except Exception:
        pass

    return updated_count
