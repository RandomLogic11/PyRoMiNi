"""Repository CRUD operations for Ishmael Player, Dungeon, and Strike Database.

Provides functions to upsert players, mobs, save damage records, manage strikes,
purge daily dungeon records, and query leaderboard statistics by dungeon type (ND, HD, CD).
"""

import sqlite3
from typing import Any, Dict, List, Optional, Tuple, Union

from dungeon.models import GuildMemberRecord, MobInstanceData


def upsert_guild_member(conn: sqlite3.Connection, member: GuildMemberRecord) -> int:
    """Upsert guild member profile details from guild_members.php.
    Prioritizes PID matching to preserve discord_id and prevent duplicate records if in-game name changes.
    Also matches via tag-stripped aliases to prevent orphan unlinking when a player changes their in-game tag.
    Safely resolves any name collisions or duplicate records without violating UNIQUE constraints.
    """
    import re
    cursor = conn.cursor()
    avatar = getattr(member, "avatar_url", "") or ""
    clean_name = re.sub(r"^\[ahab\]\s*", "", member.player_name, flags=re.I).strip()

    def _row_to_candidate(row):
        if not row:
            return None
        if hasattr(row, "keys"):
            return dict(row)
        return {
            "id": row[0],
            "pid": row[1],
            "player_name": row[2],
            "discord_id": row[3],
            "is_alt": row[4],
        }

    # Collect all existing candidate rows in players table that could match this member
    candidates = []

    # 1. Search by PID
    if member.pid:
        cursor.execute("SELECT id, pid, player_name, discord_id, is_alt FROM players WHERE pid = ?", (member.pid,))
        r_pid = cursor.fetchone()
        if r_pid:
            candidates.append(_row_to_candidate(r_pid))

    # 2. Search by exact or case-insensitive player_name
    cursor.execute("SELECT id, pid, player_name, discord_id, is_alt FROM players WHERE LOWER(player_name) = LOWER(?)", (member.player_name,))
    r_name = cursor.fetchone()
    if r_name:
        cand_name = _row_to_candidate(r_name)
        if not any(c["id"] == cand_name["id"] for c in candidates):
            candidates.append(cand_name)

    # 3. Search by tag-stripped aliases
    cursor.execute(
        """
        SELECT id, pid, player_name, discord_id, is_alt FROM players
        WHERE LOWER(player_name) IN (LOWER(?), LOWER(?), LOWER(?))
        """,
        (clean_name, f"[AHAB] {clean_name}", f"[AHAB]{clean_name}"),
    )
    for r_alias in cursor.fetchall():
        cand_alias = _row_to_candidate(r_alias)
        if not any(c["id"] == cand_alias["id"] for c in candidates):
            candidates.append(cand_alias)

    # 4. Search if any row has exact player_name (needed for unique constraint safety)
    cursor.execute("SELECT id, pid, player_name, discord_id, is_alt FROM players WHERE player_name = ?", (member.player_name,))
    r_exact = cursor.fetchone()
    if r_exact:
        cand_exact = _row_to_candidate(r_exact)
        if not any(c["id"] == cand_exact["id"] for c in candidates):
            candidates.append(cand_exact)

    if candidates:
        # Sort candidates to choose best primary row:
        # Priority: matching PID > exact name > has discord_id > lowest ID
        def _sort_key(c):
            has_pid = 1 if (member.pid and str(c.get("pid")) == str(member.pid)) else 0
            has_exact_name = 1 if c.get("player_name") == member.player_name else 0
            has_did = 1 if c.get("discord_id") else 0
            return (has_pid, has_exact_name, has_did, -c["id"])

        candidates.sort(key=_sort_key, reverse=True)
        primary = candidates[0]
        primary_id = int(primary["id"])

        # Merge discord_id, pid, is_alt from all duplicate candidates into primary
        merged_discord_id = primary.get("discord_id")
        merged_pid = member.pid or primary.get("pid")
        merged_alt = primary.get("is_alt", 0)

        for other in candidates[1:]:
            other_id = int(other["id"])
            if not merged_discord_id and other.get("discord_id"):
                merged_discord_id = other["discord_id"]
            if not merged_pid and other.get("pid"):
                merged_pid = other["pid"]
            if other.get("is_alt"):
                merged_alt = 1
            # Delete duplicate row so it never violates UNIQUE constraint
            cursor.execute("DELETE FROM players WHERE id = ?", (other_id,))

        # Safety check: ensure no remaining row in players table holds member.player_name
        cursor.execute("SELECT id, discord_id FROM players WHERE player_name = ? AND id != ?", (member.player_name, primary_id))
        for colliding in cursor.fetchall():
            c_did = colliding["discord_id"] if hasattr(colliding, "keys") else colliding[1]
            if not merged_discord_id and c_did:
                merged_discord_id = c_did
            c_id = colliding["id"] if hasattr(colliding, "keys") else colliding[0]
            cursor.execute("DELETE FROM players WHERE id = ?", (c_id,))

        # Update the surviving primary record
        try:
            cursor.execute(
                """
                UPDATE players SET
                    player_name = ?,
                    role = ?,
                    level = ?,
                    player_class = ?,
                    last_login = ?,
                    avatar_url = COALESCE(NULLIF(?, ''), avatar_url),
                    pid = COALESCE(?, pid),
                    discord_id = COALESCE(?, discord_id),
                    is_alt = MAX(COALESCE(is_alt, 0), ?),
                    in_guild = 1,
                    departed_at = NULL
                WHERE id = ?;
                """,
                (
                    member.player_name,
                    member.role,
                    member.level,
                    member.player_class,
                    member.last_login,
                    avatar,
                    merged_pid,
                    merged_discord_id,
                    merged_alt,
                    primary_id,
                ),
            )
        except sqlite3.IntegrityError:
            cursor.execute("DELETE FROM players WHERE player_name = ? AND id != ?", (member.player_name, primary_id))
            cursor.execute(
                """
                UPDATE players SET
                    player_name = ?,
                    role = ?,
                    level = ?,
                    player_class = ?,
                    last_login = ?,
                    avatar_url = COALESCE(NULLIF(?, ''), avatar_url),
                    pid = COALESCE(?, pid),
                    discord_id = COALESCE(?, discord_id),
                    is_alt = MAX(COALESCE(is_alt, 0), ?),
                    in_guild = 1,
                    departed_at = NULL
                WHERE id = ?;
                """,
                (
                    member.player_name,
                    member.role,
                    member.level,
                    member.player_class,
                    member.last_login,
                    avatar,
                    merged_pid,
                    merged_discord_id,
                    merged_alt,
                    primary_id,
                ),
            )
        return primary_id

    # If completely unknown, insert new player row with collision fallback
    try:
        cursor.execute(
            """
            INSERT INTO players (pid, player_name, role, level, player_class, last_login, avatar_url, in_guild)
            VALUES (?, ?, ?, ?, ?, ?, ?, 1)
            ON CONFLICT(player_name) DO UPDATE SET
                pid = COALESCE(excluded.pid, players.pid),
                role = excluded.role,
                level = excluded.level,
                player_class = excluded.player_class,
                last_login = excluded.last_login,
                avatar_url = COALESCE(NULLIF(excluded.avatar_url, ''), players.avatar_url),
                in_guild = 1,
                departed_at = NULL;
            """,
            (member.pid, member.player_name, member.role, member.level, member.player_class, member.last_login, avatar),
        )
        cursor.execute("SELECT id FROM players WHERE player_name = ?", (member.player_name,))
        row = cursor.fetchone()
        return int(row["id"] if hasattr(row, "keys") else row[0]) if row else 0
    except sqlite3.IntegrityError:
        cursor.execute("SELECT id FROM players WHERE LOWER(player_name) = LOWER(?)", (member.player_name,))
        row = cursor.fetchone()
        if row:
            p_id = int(row["id"] if hasattr(row, "keys") else row[0])
            cursor.execute(
                """
                UPDATE players SET
                    pid = COALESCE(?, pid),
                    role = ?,
                    level = ?,
                    player_class = ?,
                    last_login = ?,
                    avatar_url = COALESCE(NULLIF(?, ''), avatar_url),
                    in_guild = 1,
                    departed_at = NULL
                WHERE id = ?;
                """,
                (member.pid, member.role, member.level, member.player_class, member.last_login, avatar, p_id),
            )
            return p_id
        return 0


def detect_and_record_roster_departures(
    conn: sqlite3.Connection,
    live_members: List[Any],
) -> List[Dict[str, Any]]:
    """Compares active guild members in SQLite against live crawled members.

    Flags departed members with in_guild = 0, records them in roster_departures table,
    and returns the list of newly departed player dictionaries.
    Guards against false departures when players change in-game tags (e.g. adding [AHAB]).
    """
    if not live_members:
        return []

    import re
    cursor = conn.cursor()
    live_names = {m.player_name.strip().lower() for m in live_members if getattr(m, "player_name", None)}
    live_pids = {str(m.pid).strip() for m in live_members if getattr(m, "pid", None)}
    live_clean_names = {
        re.sub(r"^\[ahab\]\s*", "", m.player_name, flags=re.I).strip().lower(): m
        for m in live_members
        if getattr(m, "player_name", None)
    }

    cursor.execute(
        """
        SELECT id, pid, player_name, role, level, player_class, last_login, discord_id
        FROM players
        WHERE in_guild = 1;
        """
    )
    active_db_players = [dict(row) for row in cursor.fetchall()]

    newly_departed = []
    for player in active_db_players:
        p_name = player["player_name"].strip().lower()
        p_clean = re.sub(r"^\[ahab\]\s*", "", p_name, flags=re.I).strip()
        p_pid = str(player["pid"]).strip() if player.get("pid") else None

        # Check 1: Direct PID match
        if p_pid and p_pid in live_pids:
            continue

        # Check 2: Direct name match
        if p_name in live_names:
            continue

        # Check 3: Tag-stripped name match (Player renamed/added tag!)
        if p_clean in live_clean_names:
            live_m = live_clean_names[p_clean]
            cursor.execute("SELECT id, discord_id FROM players WHERE player_name = ? AND id != ?", (live_m.player_name, player["id"]))
            existing_target = cursor.fetchone()
            if existing_target:
                # Merge discord_id from player into existing_target if needed, then delete player["id"]
                if player.get("discord_id") and not existing_target["discord_id"]:
                    cursor.execute("UPDATE players SET discord_id = ? WHERE id = ?", (player["discord_id"], existing_target["id"]))
                cursor.execute("DELETE FROM players WHERE id = ?", (player["id"],))
                conn.commit()
                continue
            else:
                try:
                    cursor.execute(
                        """
                        UPDATE players SET
                            pid = COALESCE(?, pid),
                            player_name = ?,
                            role = ?,
                            level = ?,
                            player_class = ?,
                            last_login = ?,
                            in_guild = 1,
                            departed_at = NULL
                        WHERE id = ?;
                        """,
                        (live_m.pid, live_m.player_name, live_m.role, live_m.level, live_m.player_class, live_m.last_login, player["id"]),
                    )
                    conn.commit()
                except sqlite3.IntegrityError:
                    cursor.execute("DELETE FROM players WHERE player_name = ? AND id != ?", (live_m.player_name, player["id"]))
                    cursor.execute(
                        """
                        UPDATE players SET
                            pid = COALESCE(?, pid),
                            player_name = ?,
                            role = ?,
                            level = ?,
                            player_class = ?,
                            last_login = ?,
                            in_guild = 1,
                            departed_at = NULL
                        WHERE id = ?;
                        """,
                        (live_m.pid, live_m.player_name, live_m.role, live_m.level, live_m.player_class, live_m.last_login, player["id"]),
                    )
                    conn.commit()
                continue

        # Genuinely departed
        cursor.execute(
            "SELECT id FROM roster_departures WHERE player_name = ? AND departure_type = 'INGAME';",
            (player["player_name"],),
        )
        already_recorded = cursor.fetchone()
        if not already_recorded:
            cursor.execute(
                """
                INSERT INTO roster_departures (pid, player_name, discord_id, level, player_class, role, departure_type)
                VALUES (?, ?, ?, ?, ?, ?, 'INGAME');
                """,
                (
                    player.get("pid"),
                    player["player_name"],
                    player.get("discord_id"),
                    player.get("level", 0),
                    player.get("player_class", "Unknown"),
                    player.get("role", "Member"),
                ),
            )
            cursor.execute(
                "UPDATE players SET in_guild = 0, departed_at = CURRENT_TIMESTAMP WHERE id = ?;",
                (player["id"],),
            )
            conn.commit()
            newly_departed.append(player)

    return newly_departed


def upsert_player(conn: sqlite3.Connection, player_name: str) -> int:
    """Insert player if not present, returning internal player_id integer.
    Checks for alias / tagged variants to prevent duplicate records.
    """
    cursor = conn.cursor()
    existing = _find_player_in_db(cursor, player_name)
    if existing:
        return int(existing["id"])

    cursor.execute(
        """
        INSERT INTO players (player_name)
        VALUES (?)
        ON CONFLICT(player_name) DO UPDATE SET player_name=excluded.player_name
        RETURNING id;
        """,
        (player_name,),
    )
    row = cursor.fetchone()
    if row:
        return int(row["id"])

    cursor.execute("SELECT id FROM players WHERE player_name = ?", (player_name,))
    fetch_row = cursor.fetchone()
    return int(fetch_row["id"]) if fetch_row else 0


def upsert_mob(
    conn: sqlite3.Connection,
    mob_id: str,
    mob_name: str,
    battle_url: str,
    dungeon_type: str = "ND",
    max_hp: int = 0,
    is_dead: int = 0,
    killer_name: str = "",
) -> None:
    """Upsert mob metadata record with dungeon_type ('ND', 'HD', 'CD'), max_hp, is_dead, and killer_name."""
    cursor = conn.cursor()
    cursor.execute(
        """
        INSERT INTO mobs (mob_id, mob_name, battle_url, dungeon_type, max_hp, is_dead, killer_name)
        VALUES (?, ?, ?, ?, ?, ?, ?)
        ON CONFLICT(mob_id) DO UPDATE SET
            mob_name = excluded.mob_name,
            battle_url = excluded.battle_url,
            dungeon_type = excluded.dungeon_type,
            max_hp = CASE WHEN excluded.max_hp > 0 THEN excluded.max_hp ELSE mobs.max_hp END,
            is_dead = CASE WHEN excluded.is_dead = 1 THEN 1 ELSE mobs.is_dead END,
            killer_name = CASE WHEN excluded.killer_name != '' THEN excluded.killer_name ELSE mobs.killer_name END;
        """,
        (mob_id, mob_name, battle_url, dungeon_type.upper(), max_hp, 1 if is_dead else 0, killer_name or ""),
    )


def save_mob_damage_records(
    conn: sqlite3.Connection,
    mob: MobInstanceData,
    dungeon_type: str = "ND",
) -> int:
    """Persist mob metadata and all associated player damage records."""
    upsert_mob(
        conn,
        mob_id=mob.mob_id,
        mob_name=mob.mob_name,
        battle_url=mob.battle_url,
        dungeon_type=dungeon_type,
        max_hp=getattr(mob, "max_hp", 0),
        is_dead=1 if getattr(mob, "is_dead", False) else 0,
        killer_name=getattr(mob, "killer_name", ""),
    )

    records_count = 0
    cursor = conn.cursor()

    for record in mob.player_damages:
        player_id = upsert_player(conn, record.player_name)
        cursor.execute(
            """
            INSERT INTO damage_records (mob_id, player_id, damage)
            VALUES (?, ?, ?)
            ON CONFLICT(mob_id, player_id) DO UPDATE SET damage = excluded.damage;
            """,
            (mob.mob_id, player_id, record.damage),
        )
        records_count += 1

    return records_count


def clear_daily_dungeon_data(conn: sqlite3.Connection, dungeon_type: Optional[str] = None) -> int:
    """Purge mob and damage records for daily dungeon resets.

    Args:

        conn: Active SQLite connection.
        dungeon_type: Optional filter ('ND', 'HD', 'CD'). If None, purges all daily dungeon data.

    Returns:

        Count of damage records purged.
    """
    cursor = conn.cursor()
    if dungeon_type:
        dt = dungeon_type.upper()
        cursor.execute(
            """
            DELETE FROM damage_records
            WHERE mob_id IN (SELECT mob_id FROM mobs WHERE dungeon_type = ?);
            """,
            (dt,),
        )
        purged = cursor.rowcount
        cursor.execute("DELETE FROM mobs WHERE dungeon_type = ?;", (dt,))
        if dt == "ND":
            try:
                cursor.execute("DELETE FROM nd_pre6pm_hits;")
            except sqlite3.OperationalError:
                pass
    else:
        cursor.execute("SELECT COUNT(*) as cnt FROM damage_records;")
        purged = cursor.fetchone()["cnt"]
        cursor.execute("DELETE FROM damage_records;")
        cursor.execute("DELETE FROM mobs;")
        try:
            cursor.execute("DELETE FROM nd_pre6pm_hits;")
        except sqlite3.OperationalError:
            pass

    return int(purged)


def get_top_players_by_total_damage(
    conn: sqlite3.Connection,
    limit: int = 10,
    dungeon_type: Optional[str] = None,
) -> List[Dict[str, Any]]:
    """Retrieve top players ordered by aggregate damage across all mobs or specific dungeon type.

    Args:

        conn: Active SQLite connection.
        limit: Max number of top players to return.
        dungeon_type: Optional dungeon filter ('ND', 'HD', 'CD').

    Returns:

        List of dictionary records: [{'player_name': str, 'total_damage': int, 'mobs_hit': int}].
    """
    cursor = conn.cursor()

    if dungeon_type:
        query = """
        SELECT 
            p.player_name,
            SUM(dr.damage) AS total_damage,
            COUNT(dr.mob_id) AS mobs_hit
        FROM players p
        JOIN damage_records dr ON p.id = dr.player_id
        JOIN mobs m ON dr.mob_id = m.mob_id
        WHERE m.dungeon_type = ?
        GROUP BY p.id, p.player_name
        ORDER BY total_damage DESC
        LIMIT ?;
        """
        cursor.execute(query, (dungeon_type.upper(), limit))
    else:
        query = """
        SELECT 
            p.player_name,
            SUM(dr.damage) AS total_damage,
            COUNT(dr.mob_id) AS mobs_hit
        FROM players p
        JOIN damage_records dr ON p.id = dr.player_id
        GROUP BY p.id, p.player_name
        ORDER BY total_damage DESC
        LIMIT ?;
        """
        cursor.execute(query, (limit,))

    rows = cursor.fetchall()
    return [
        {
            "player_name": row["player_name"],
            "total_damage": row["total_damage"],
            "mobs_hit": row["mobs_hit"],
        }
        for row in rows
    ]


def link_discord_id(conn: sqlite3.Connection, player_name: str, discord_id: str) -> bool:
    """Link a Discord User ID to an in-game player account."""
    cursor = conn.cursor()
    player_id = upsert_player(conn, player_name)
    cursor.execute(
        """
        UPDATE players
        SET discord_id = ?
        WHERE id = ?;
        """,
        (discord_id.strip(), player_id),
    )
    return cursor.rowcount > 0


def _find_player_in_db(cursor: sqlite3.Cursor, target: str) -> Optional[sqlite3.Row]:
    """Helper to locate a player record by PID, Discord ID, Exact Name, or Tagged Name."""
    clean = target.strip()
    if not clean:
        return None

    # 1. Check by Discord ID (if long digit string)
    if clean.isdigit() and len(clean) > 10:
        cursor.execute(
            "SELECT id, pid, player_name, role, level, player_class, last_login, avatar_url, discord_id FROM players WHERE discord_id = ?;",
            (clean,),
        )
        res = cursor.fetchone()
        if res:
            return res

    # 2. Check by PID (if digit string)
    if clean.isdigit():
        cursor.execute(
            "SELECT id, pid, player_name, role, level, player_class, last_login, avatar_url, discord_id FROM players WHERE pid = ?;",
            (clean,),
        )
        res = cursor.fetchone()
        if res:
            return res

    # 3. Check by Exact Name, or auto-prefixing '[HAVOC] ' / '[HVC] ' / '[AHAB] '
    cursor.execute(
        """
        SELECT id, pid, player_name, role, level, player_class, last_login, avatar_url, discord_id 
        FROM players 
        WHERE LOWER(player_name) = LOWER(?)
           OR LOWER(player_name) = LOWER(?)
           OR LOWER(player_name) = LOWER(?)
           OR LOWER(player_name) = LOWER(?)
           OR LOWER(player_name) = LOWER(?)
           OR LOWER(player_name) = LOWER(?)
           OR LOWER(player_name) = LOWER(?);
        """,
        (
            clean,
            f"[HAVOC] {clean}",
            f"[HAVOC]{clean}",
            f"[HVC] {clean}",
            f"[HVC]{clean}",
            f"[AHAB] {clean}",
            f"[AHAB]{clean}",
        ),
    )
    res = cursor.fetchone()
    if res:
        return res

    # 4. Controlled fallback: substring search ONLY on the unique player name part
    clean_lower = (
        clean.lower()
        .replace("[havoc]", "")
        .replace("[hvc]", "")
        .replace("[ahab]", "")
        .strip()
    )
    if len(clean_lower) >= 3:
        cursor.execute(
            "SELECT id, pid, player_name, role, level, player_class, last_login, avatar_url, discord_id FROM players WHERE LOWER(player_name) LIKE LOWER(?);",
            (f"%{clean_lower}%",),
        )
        return cursor.fetchone()

    return None


def verify_and_link_player(
    conn: sqlite3.Connection,
    pid_or_name: str,
    discord_id: str,
) -> Tuple[bool, str, Optional[Dict[str, Any]]]:
    """Validates PID against official roster, checks existing verification, and links if clean.

    Returns:
        Tuple of (success: bool, status_code: str, player_info_dict)
    """
    cursor = conn.cursor()
    clean_target = pid_or_name.strip()
    clean_did = discord_id.strip()

    # 1. Check if this Discord user is already verified & linked
    cursor.execute("SELECT id, pid, player_name, discord_id FROM players WHERE discord_id = ?;", (clean_did,))
    existing_user_link = cursor.fetchone()
    if existing_user_link:
        return False, "ERR_DISCORD_ALREADY_LINKED", dict(existing_user_link)

    # 2. Find target player record
    target_player = _find_player_in_db(cursor, clean_target)
    if not target_player:
        # Create a player record stub for the newly admitted voyager so they can be linked immediately
        is_num = clean_target.isdigit()
        p_name = clean_target if not is_num else f"Voyager #{clean_target}"
        p_pid = clean_target if is_num else None
        cursor.execute(
            """
            INSERT INTO players (player_name, pid, discord_id, in_guild)
            VALUES (?, ?, ?, 1);
            """,
            (p_name, p_pid, clean_did),
        )
        conn.commit()
        cursor.execute("SELECT id, pid, player_name, discord_id FROM players WHERE id = last_insert_rowid();")
        new_row = cursor.fetchone()
        return True, "SUCCESS", dict(new_row) if new_row else {"player_name": p_name, "discord_id": clean_did, "pid": p_pid}

    target_dict = dict(target_player)

    # 3. Check if target in-game account is already linked to another Discord user
    if target_dict.get("discord_id"):
        return False, "ERR_PID_ALREADY_LINKED", target_dict

    # 4. Perform link
    cursor.execute("UPDATE players SET discord_id = ? WHERE id = ?;", (clean_did, target_dict["id"]))
    conn.commit()
    target_dict["discord_id"] = clean_did
    return True, "SUCCESS", target_dict


def unlink_player_record(conn: sqlite3.Connection, target: str) -> Tuple[bool, Optional[Dict[str, Any]]]:
    """Unlinks a player's Discord ID by PID, Player Name, or Discord ID.

    Returns:
        Tuple of (success: bool, player_dict: Optional[Dict[str, Any]])
    """
    cursor = conn.cursor()
    player = _find_player_in_db(cursor, target)
    if not player:
        return False, None

    p_dict = dict(player)
    cursor.execute("UPDATE players SET discord_id = NULL WHERE id = ?;", (p_dict["id"],))
    conn.commit()
    return True, p_dict


def force_link_player_record(
    conn: sqlite3.Connection,
    target: str,
    discord_id: str,
) -> Tuple[bool, str, Optional[Dict[str, Any]]]:
    """Forcibly links a player's PID or Name to a Discord ID, overwriting previous links.

    Returns:
        Tuple of (success: bool, status: str, player_dict: Optional[Dict[str, Any]])
    """
    cursor = conn.cursor()
    clean_did = discord_id.strip()

    player = _find_player_in_db(cursor, target)
    if not player:
        return False, "NOT_FOUND", None

    p_dict = dict(player)

    # Check if this exact player is already linked to this exact Discord user
    if str(p_dict.get("discord_id") or "").strip() == clean_did:
        return False, "ALREADY_LINKED", p_dict

    # Clear any previous link for this Discord ID
    cursor.execute("UPDATE players SET discord_id = NULL WHERE discord_id = ?;", (clean_did,))

    # Update player record with the new discord_id
    cursor.execute("UPDATE players SET discord_id = ? WHERE id = ?;", (clean_did, p_dict["id"]))
    conn.commit()
    p_dict["discord_id"] = clean_did
    return True, "SUCCESS", p_dict




def link_player_by_pid(conn: sqlite3.Connection, pid: str, discord_id: str) -> bool:
    """Link a Discord User ID to an in-game player account by PID."""
    cursor = conn.cursor()
    cursor.execute(
        """
        UPDATE players
        SET discord_id = ?
        WHERE pid = ?;
        """,
        (discord_id.strip(), pid.strip()),
    )
    if cursor.rowcount > 0:
        return True

    # Insert fallback placeholder if pid record does not exist yet
    cursor.execute(
        """
        INSERT INTO players (pid, player_name, discord_id)
        VALUES (?, ?, ?)
        ON CONFLICT(player_name) DO UPDATE SET discord_id = excluded.discord_id;
        """,
        (pid.strip(), f"Player_{pid}", discord_id.strip()),
    )
    return True



def bulk_link_players(
    conn: sqlite3.Connection,
    mappings: Dict[str, str],
) -> Dict[str, Any]:
    """Bulk link a dictionary of {PID_or_Name: Discord_ID} records into SQLite."""
    linked_count = 0

    for key, discord_id in mappings.items():
        clean_key = str(key).strip()
        clean_did = str(discord_id).strip()

        if not clean_key or not clean_did:
            continue

        if clean_key.isdigit():
            success = link_player_by_pid(conn, pid=clean_key, discord_id=clean_did)
        else:
            success = link_discord_id(conn, player_name=clean_key, discord_id=clean_did)

        if success:
            linked_count += 1

    return {"total_submitted": len(mappings), "linked": linked_count}


def get_unlinked_players(conn: sqlite3.Connection) -> List[Dict[str, Any]]:
    """Retrieve roster members currently lacking a linked Discord ID."""
    cursor = conn.cursor()
    cursor.execute(
        """
        SELECT pid, player_name, role, level, player_class, last_login
        FROM players
        WHERE discord_id IS NULL OR discord_id = ''
        ORDER BY level DESC;
        """
    )
    rows = cursor.fetchall()
    return [
        {
            "pid": row["pid"] or "N/A",
            "player_name": row["player_name"],
            "role": row["role"],
            "level": row["level"],
            "player_class": row["player_class"],
            "last_login": row["last_login"],
        }
        for row in rows
    ]



def get_player_by_discord_id(conn: sqlite3.Connection, discord_id: str) -> Optional[Dict[str, Any]]:
    """Retrieve player stats by their linked Discord User ID."""
    cursor = conn.cursor()
    cursor.execute(
        """
        SELECT 
            p.id,
            p.player_name,
            p.discord_id,
            COALESCE(SUM(dr.damage), 0) AS total_damage,
            COUNT(dr.mob_id) AS mobs_hit
        FROM players p
        LEFT JOIN damage_records dr ON p.id = dr.player_id
        WHERE p.discord_id = ?
        GROUP BY p.id, p.player_name, p.discord_id;
        """,
        (discord_id,),
    )
    row = cursor.fetchone()
    if not row:
        return None

    return {
        "player_id": row["id"],
        "player_name": row["player_name"],
        "discord_id": row["discord_id"],
        "total_damage": row["total_damage"],
        "mobs_hit": row["mobs_hit"],
    }


# =====================================================================
# Phase 7: Strike System Repository Functions
# =====================================================================


def add_strike(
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
        player_name: In-game player username.
        reason: Reason string for strike.
        issued_by: Issuer username or Discord tag.
        strike_type: 'minor' or 'major'.
        multiplier: Penalty multiplier (e.g. number of extra mobs hit).

    Returns:

        Dict with created strike details and total strike count for player.
    """
    player_id = upsert_player(conn, player_name)
    cursor = conn.cursor()
    cursor.execute(
        """
        INSERT INTO strikes (player_id, reason, issued_by, strike_type, multiplier)
        VALUES (?, ?, ?, ?, ?)
        RETURNING id, issued_at;
        """,
        (player_id, reason, issued_by, strike_type.lower(), max(1, multiplier)),
    )
    row = cursor.fetchone()
    strike_id = row["id"]
    issued_at = row["issued_at"]

    # Count total active strikes for player
    cursor.execute("SELECT COUNT(*) AS count FROM strikes WHERE player_id = ?;", (player_id,))
    total_strikes = cursor.fetchone()["count"]

    return {
        "strike_id": strike_id,
        "player_name": player_name,
        "reason": reason,
        "issued_by": issued_by,
        "issued_at": issued_at,
        "strike_type": strike_type.lower(),
        "multiplier": max(1, multiplier),
        "total_strikes": total_strikes,
    }


def remove_strike(conn: sqlite3.Connection, strike_id: int) -> bool:
    """Remove a strike record by strike ID.

    Args:

        conn: Active SQLite connection.
        strike_id: Primary key ID of strike.

    Returns:

        True if a strike record was deleted, False otherwise.
    """
    cursor = conn.cursor()
    cursor.execute("DELETE FROM strikes WHERE id = ?;", (strike_id,))
    return cursor.rowcount > 0


def get_player_strikes(
    conn: sqlite3.Connection,
    player_name: Optional[str] = None,
) -> List[Dict[str, Any]]:
    """Retrieve strikes for a specific player or all guild players with active strikes.

    Args:

        conn: Active SQLite connection.
        player_name: Optional in-game player username filter.

    Returns:

        List of strike dict records.
    """
    cursor = conn.cursor()
    if player_name:
        query = """
        SELECT s.id, p.player_name, s.reason, s.issued_by, s.issued_at, 
               COALESCE(s.strike_type, 'minor') AS strike_type, 
               COALESCE(s.multiplier, 1) AS multiplier
        FROM strikes s
        JOIN players p ON s.player_id = p.id
        WHERE LOWER(p.player_name) = LOWER(?)
        ORDER BY s.issued_at DESC;
        """
        cursor.execute(query, (player_name.strip(),))
    else:
        query = """
        SELECT s.id, p.player_name, s.reason, s.issued_by, s.issued_at,
               COALESCE(s.strike_type, 'minor') AS strike_type, 
               COALESCE(s.multiplier, 1) AS multiplier
        FROM strikes s
        JOIN players p ON s.player_id = p.id
        ORDER BY p.player_name, s.issued_at DESC;
        """
        cursor.execute(query)

    rows = cursor.fetchall()
    return [
        {
            "strike_id": row["id"],
            "player_name": row["player_name"],
            "reason": row["reason"],
            "issued_by": row["issued_by"],
            "issued_at": row["issued_at"],
            "strike_type": row["strike_type"],
            "multiplier": row["multiplier"],
        }
        for row in rows
    ]


def check_and_run_startup_catchup_reset(conn: sqlite3.Connection, logger: Optional[Any] = None) -> bool:
    """Checks if midnight IST (12:00 AM IST) has passed since the last daily reset.

    If today's IST date > last_daily_reset_date, automatically runs clear_daily_dungeon_data
    and updates system_metadata so morning launches after PC reboot always start fresh!
    """
    from datetime import datetime
    import zoneinfo

    try:
        ist_tz = zoneinfo.ZoneInfo("Asia/Kolkata")
        today_ist = datetime.now(ist_tz).strftime("%Y-%m-%d")
    except Exception:
        today_ist = datetime.now().strftime("%Y-%m-%d")

    cursor = conn.cursor()
    cursor.execute("SELECT value FROM system_metadata WHERE key = 'last_daily_reset_date';")
    row = cursor.fetchone()
    last_reset_date = row["value"] if row else ""

    if last_reset_date != today_ist:
        if logger:
            logger.info(
                "🌅 [Startup Catch-Up Reset] Midnight IST has passed since last reset ('%s' vs today '%s'). "
                "Purging daily dungeon records...",
                last_reset_date,
                today_ist,
            )
        purged = clear_daily_dungeon_data(conn)
        cursor.execute(
            """
            INSERT INTO system_metadata (key, value, updated_at)
            VALUES ('last_daily_reset_date', ?, CURRENT_TIMESTAMP)
            ON CONFLICT(key) DO UPDATE SET value = excluded.value, updated_at = CURRENT_TIMESTAMP;
            """,
            (today_ist,),
        )
        conn.commit()
        try:
            from crawler.ffa_monitor import reset_ffa_tracker_state
            reset_ffa_tracker_state()
        except Exception as ffa_err:
            if logger:
                logger.warning("Catch-up FFA reset note: %s", ffa_err)
        if logger:
            logger.info("✅ [Startup Catch-Up Reset] Completed! Purged %d daily mob records.", purged)
        return True
    return False


def save_guild_application(
    conn: sqlite3.Connection,
    app_id: str,
    pid: str,
    player_name: str,
    message: str = "",
    avatar_url: str = "",
    applied_at: str = "",
) -> bool:
    """Saves a guild application record. Returns True if newly inserted, False if already existed."""
    cursor = conn.cursor()
    cursor.execute("SELECT app_id FROM guild_applications WHERE app_id = ?;", (app_id,))
    if cursor.fetchone():
        return False

    cursor.execute(
        """
        INSERT INTO guild_applications (app_id, pid, player_name, message, avatar_url, applied_at, status)
        VALUES (?, ?, ?, ?, ?, ?, 'pending');
        """,
        (app_id, pid, player_name, message, avatar_url, applied_at),
    )
    conn.commit()
    return True


def get_pending_applications(conn: sqlite3.Connection) -> List[Dict[str, Any]]:
    """Returns all pending guild applications."""
    cursor = conn.cursor()
    cursor.execute(
        """
        SELECT app_id, pid, player_name, message, avatar_url, applied_at, status, announced_at
        FROM guild_applications
        WHERE status = 'pending'
        ORDER BY applied_at DESC;
        """
    )
    return [dict(row) for row in cursor.fetchall()]


def update_application_status(
    conn: sqlite3.Connection,
    app_id: str,
    status: str,
) -> bool:
    """Updates the status of an application ('accepted', 'rejected', etc.)."""
    cursor = conn.cursor()
    cursor.execute(
        "UPDATE guild_applications SET status = ? WHERE app_id = ?;",
        (status, app_id),
    )
    conn.commit()
    return cursor.rowcount > 0


def link_alt_player_record(
    conn: sqlite3.Connection,
    pid_or_name: str,
    discord_id: str,
) -> Tuple[bool, str, Optional[Dict[str, Any]]]:
    """Links an additional (alt) character to a Discord user who already has a main account.

    Returns:
        Tuple of (success: bool, status_code: str, player_info: Optional[Dict])
    """
    cursor = conn.cursor()
    clean_target = pid_or_name.strip()
    discord_id_str = str(discord_id).strip()

    # 1. Verify that user already has at least one account linked
    cursor.execute(
        "SELECT id, pid, player_name FROM players WHERE discord_id = ? LIMIT 1;",
        (discord_id_str,),
    )
    main_account = cursor.fetchone()
    if not main_account:
        return False, "ERR_NO_MAIN_ACCOUNT", None

    # 2. Find target alt character
    target_player = _find_player_in_db(cursor, clean_target)
    if not target_player:
        return False, "ERR_PLAYER_NOT_FOUND", None

    # 3. Check if target character is already linked
    if target_player["discord_id"]:
        if target_player["discord_id"] == discord_id_str:
            return False, "ERR_ALREADY_LINKED_TO_YOU", dict(target_player)
        return False, "ERR_TARGET_ALREADY_LINKED", dict(target_player)

    # 4. Link as alt
    cursor.execute(
        "UPDATE players SET discord_id = ?, is_alt = 1 WHERE id = ?;",
        (discord_id_str, target_player["id"]),
    )
    conn.commit()

    updated = _find_player_in_db(cursor, clean_target)
    return True, "OK", dict(updated) if updated else dict(target_player)


def unlink_alt_player_record(
    conn: sqlite3.Connection,
    pid_or_name: str,
) -> Tuple[bool, str, Optional[Dict[str, Any]]]:
    """Unlinks an alt character (is_alt = 1) by PID or Player Name."""
    cursor = conn.cursor()
    player = _find_player_in_db(cursor, pid_or_name.strip())
    if not player:
        return False, "ERR_PLAYER_NOT_FOUND", None
    p_dict = dict(player)
    if not p_dict.get("discord_id"):
        return False, "ERR_NOT_LINKED", p_dict
    if not int(p_dict.get("is_alt") or 0):
        return False, "ERR_NOT_AN_ALT", p_dict
    cursor.execute("UPDATE players SET discord_id = NULL, is_alt = 0 WHERE id = ?;", (p_dict["id"],))
    conn.commit()
    return True, "OK", p_dict


def get_players_by_discord_id(
    conn: sqlite3.Connection,
    discord_id: str,
) -> List[Dict[str, Any]]:
    """Returns all character records (main and alts) linked to the given Discord ID."""
    cursor = conn.cursor()
    cursor.execute(
        """
        SELECT id, pid, player_name, role, level, player_class, last_login, discord_id,
               COALESCE(is_alt, 0) as is_alt, COALESCE(avatar_url, '') as avatar_url
        FROM players
        WHERE discord_id = ?
        ORDER BY is_alt ASC, level DESC;
        """,
        (str(discord_id).strip(),),
    )
    return [dict(r) for r in cursor.fetchall()]


def record_dungeon_strike(
    conn: sqlite3.Connection,
    dungeon: str,
    player_name: str,
    reason: str,
    issued_by: str = "System",
    strike_type: str = "minor",
    multiplier: int = 1,
    fine_amount_m: float = 0.0,
    fine_amount_gold: int = 0,
) -> int:
    """Records a strike into the dungeon's specific strike table (nd_strikes, hd_strikes, cd_strikes).

    Returns:
        Primary key ID of the newly inserted strike record.
    """
    cursor = conn.cursor()
    player = _find_player_in_db(cursor, player_name)
    player_id = player["id"] if player else None
    pid = player["pid"] if player else ""
    discord_id = player["discord_id"] if player else ""

    # Synchronize fine_amount_gold and fine_amount_m
    if fine_amount_gold == 0 and fine_amount_m > 0:
        fine_amount_gold = int(fine_amount_m * 1_000_000)
    elif fine_amount_gold > 0 and fine_amount_m == 0:
        fine_amount_m = round(fine_amount_gold / 1_000_000, 3)

    table_name = f"{dungeon.lower().strip()}_strikes"
    if table_name not in ("nd_strikes", "hd_strikes", "cd_strikes"):
        table_name = "nd_strikes"

    cursor.execute(
        f"""
        INSERT INTO {table_name} (
            player_id, player_name, pid, discord_id, strike_type, multiplier,
            fine_amount_m, fine_amount_gold, is_paid, reason, issued_by
        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, 0, ?, ?);
        """,
        (player_id, player_name, pid, discord_id, strike_type.lower(), max(1, multiplier), fine_amount_m, fine_amount_gold, reason, issued_by),
    )
    strike_id = cursor.lastrowid

    # Also log to global strikes table for legacy history
    if player_id:
        cursor.execute(
            """
            INSERT INTO strikes (player_id, reason, issued_by, strike_type, multiplier)
            VALUES (?, ?, ?, ?, ?);
            """,
            (player_id, f"[{dungeon.upper()}] {reason}", issued_by, strike_type.lower(), max(1, multiplier)),
        )

    conn.commit()
    return strike_id


def update_dungeon_strike_announcement_id(
    conn: sqlite3.Connection,
    dungeon: str,
    strike_ids: List[int],
    msg_id: str,
) -> None:
    """Associates Discord announcement message ID with specific dungeon strikes."""
    if not strike_ids:
        return
    cursor = conn.cursor()
    table_name = f"{dungeon.lower().strip()}_strikes"
    if table_name not in ("nd_strikes", "hd_strikes", "cd_strikes"):
        return

    placeholders = ",".join("?" for _ in strike_ids)
    cursor.execute(
        f"UPDATE {table_name} SET announcement_msg_id = ? WHERE id IN ({placeholders});",
        (str(msg_id), *strike_ids),
    )
    conn.commit()


def get_unpaid_daily_strikes(
    conn: sqlite3.Connection,
    target_date: Optional[str] = None,
) -> List[Dict[str, Any]]:
    """Returns all unpaid strikes from target_date (or today if None) across ND, HD, and CD for linked players."""
    cursor = conn.cursor()
    all_unpaid = []

    for d_type in ("nd", "hd", "cd"):
        table = f"{d_type}_strikes"
        if target_date:
            date_filter = "DATE(COALESCE(announced_at, created_at)) = ?"
            params = (str(target_date).strip(),)
        else:
            date_filter = "DATE(COALESCE(announced_at, created_at)) = DATE('now')"
            params = ()

        query = f"""
            SELECT id, '{d_type.upper()}' as dungeon, player_id, player_name, pid, discord_id,
                   strike_type, multiplier, fine_amount_m, COALESCE(fine_amount_gold, 0) as fine_amount_gold,
                   is_paid, reason, announcement_msg_id, announced_at
            FROM {table}
            WHERE is_paid = 0
              AND discord_id IS NOT NULL AND discord_id != ''
              AND (fine_amount_m > 0 OR fine_amount_gold > 0)
              AND {date_filter}
            ORDER BY id ASC;
        """
        cursor.execute(query, params)
        for row in cursor.fetchall():
            rec = dict(row)
            if not rec.get("fine_amount_gold") and rec.get("fine_amount_m"):
                rec["fine_amount_gold"] = int(rec["fine_amount_m"] * 1_000_000)
            all_unpaid.append(rec)

    return all_unpaid


def mark_dungeon_strike_paid(
    conn: sqlite3.Connection,
    dungeon: str,
    strike_id: int,
    paid_amount: int,
) -> bool:
    """Marks a dungeon strike record as paid."""
    cursor = conn.cursor()
    table = f"{dungeon.lower().strip()}_strikes"
    if table not in ("nd_strikes", "hd_strikes", "cd_strikes"):
        return False

    cursor.execute(
        f"""
        UPDATE {table}
        SET is_paid = 1, paid_at = CURRENT_TIMESTAMP, paid_amount = ?
        WHERE id = ?;
        """,
        (paid_amount, strike_id),
    )
    conn.commit()
    return cursor.rowcount > 0


def get_all_strikes_by_discord_id(
    conn: sqlite3.Connection,
    discord_id: str,
    include_paid: bool = False,
) -> Dict[str, List[Dict[str, Any]]]:
    """Retrieves active (unpaid) strikes across all 3 dungeons for all characters linked to discord_id.
    If include_paid=True, historical paid strikes are also included."""
    cursor = conn.cursor()
    result = {"ND": [], "HD": [], "CD": []}

    # Find all character names and PIDs for this user
    cursor.execute(
        "SELECT player_name FROM players WHERE discord_id = ?;",
        (str(discord_id).strip(),),
    )
    names = [r["player_name"] for r in cursor.fetchall()]

    paid_clause = "" if include_paid else "AND is_paid = 0"

    for d_key, table in (("ND", "nd_strikes"), ("HD", "hd_strikes"), ("CD", "cd_strikes")):
        if names:
            placeholders = ",".join("?" for _ in names)
            query = f"""
                SELECT id, player_name, strike_type, multiplier, fine_amount_m, COALESCE(fine_amount_gold, 0) as fine_amount_gold, is_paid, paid_at, reason, announced_at, created_at
                FROM {table}
                WHERE (discord_id = ? OR player_name IN ({placeholders})) {paid_clause}
                ORDER BY COALESCE(announced_at, created_at) DESC;
            """
            cursor.execute(query, (str(discord_id).strip(), *names))
        else:
            query = f"""
                SELECT id, player_name, strike_type, multiplier, fine_amount_m, COALESCE(fine_amount_gold, 0) as fine_amount_gold, is_paid, paid_at, reason, announced_at, created_at
                FROM {table}
                WHERE discord_id = ? {paid_clause}
                ORDER BY COALESCE(announced_at, created_at) DESC;
            """
            cursor.execute(query, (str(discord_id).strip(),))

        result[d_key] = [dict(r) for r in cursor.fetchall()]

    return result


def record_treasury_donations(
    conn: sqlite3.Connection,
    donations: List[Dict[str, Any]],
) -> int:
    """Inserts newly crawled treasury log donation entries into the treasury_donations table.

    Only records rows where kind == 'donation', resource == 'gold', and amount > 0.
    Initializes remaining_amount = amount and used_amount = 0.
    Existing entries matching (pid, tx_timestamp, amount) are ignored.

    Args:
        conn: Active SQLite database connection.
        donations: List of parsed treasury log dicts.

    Returns:
        Number of new donation records inserted.
    """
    cursor = conn.cursor()
    inserted_count = 0

    for d in donations:
        kind = str(d.get("kind", "")).lower().strip()
        resource = str(d.get("resource", "")).lower().strip()
        amount = int(d.get("amount", 0))
        tx_ts = str(d.get("timestamp", "")).strip()
        pid = str(d.get("pid", "")).strip()
        player_name = str(d.get("user_name", "")).strip()

        if kind != "donation" or resource != "gold" or amount <= 0 or not tx_ts:
            continue

        try:
            cursor.execute(
                """
                INSERT INTO treasury_donations (tx_timestamp, pid, player_name, amount, used_amount, remaining_amount)
                VALUES (?, ?, ?, ?, 0, ?)
                ON CONFLICT(pid, tx_timestamp, amount) DO NOTHING;
                """,
                (tx_ts, pid, player_name, amount, amount),
            )
            if cursor.rowcount > 0:
                inserted_count += 1
        except Exception:
            pass

    if inserted_count > 0:
        conn.commit()

    return inserted_count


def get_available_donations_for_player(
    conn: sqlite3.Connection,
    pids: List[str],
    player_names: List[str],
    since_timestamp: Optional[str] = None,
) -> List[Dict[str, Any]]:
    """Retrieves all unconsumed or partially unconsumed donations for a player with remaining_amount > 0.

    Args:
        conn: Active SQLite connection.
        pids: In-game Player IDs.
        player_names: In-game Character names.
        since_timestamp: Optional cutoff timestamp string (e.g. '2026-09-08 11:25:00').

    Returns:
        List of matching donation dicts sorted chronologically (oldest first).
    """
    import re

    def _clean(val: str) -> str:
        if not val:
            return ""
        clean = re.sub(r"\[.*?\]", "", val)
        clean = re.sub(r"\(.*?\)", "", clean)
        clean = re.sub(r"[^a-zA-Z0-9]", "", clean)
        return clean.lower().strip()

    pid_set = {str(p).strip() for p in pids if p and str(p).strip()}
    name_set = {_clean(n) for n in player_names if n and _clean(n)}

    cursor = conn.cursor()
    if since_timestamp:
        cursor.execute(
            """
            SELECT id, tx_timestamp, pid, player_name, amount, used_amount, remaining_amount, created_at
            FROM treasury_donations
            WHERE remaining_amount > 0 AND tx_timestamp >= ?
            ORDER BY tx_timestamp ASC, id ASC;
            """,
            (str(since_timestamp)[:19],),
        )
    else:
        cursor.execute(
            """
            SELECT id, tx_timestamp, pid, player_name, amount, used_amount, remaining_amount, created_at
            FROM treasury_donations
            WHERE remaining_amount > 0
            ORDER BY tx_timestamp ASC, id ASC;
            """
        )

    cols = ["id", "tx_timestamp", "pid", "player_name", "amount", "used_amount", "remaining_amount", "created_at"]
    matched = []
    for r in cursor.fetchall():
        if isinstance(r, (sqlite3.Row, dict)):
            row_dict = dict(r)
        else:
            row_dict = dict(zip(cols, r))
        row_pid = str(row_dict.get("pid", "")).strip()
        row_clean = _clean(row_dict.get("player_name", ""))

        if (row_pid and row_pid in pid_set) or (row_clean and row_clean in name_set):
            matched.append(row_dict)

    return matched


def consume_donation_amount(
    conn: sqlite3.Connection,
    donation_id: int,
    amount_to_use: int,
) -> bool:
    """Deducts an amount from a donation's remaining_amount and adds to used_amount.

    Args:
        conn: Active SQLite connection.
        donation_id: Primary key in treasury_donations.
        amount_to_use: Integer gold amount to deduct.

    Returns:
        True if updated successfully, False otherwise.
    """
    if amount_to_use <= 0:
        return False

    cursor = conn.cursor()
    cursor.execute(
        """
        UPDATE treasury_donations
        SET used_amount = used_amount + ?, remaining_amount = remaining_amount - ?
        WHERE id = ? AND remaining_amount >= ?;
        """,
        (amount_to_use, amount_to_use, donation_id, amount_to_use),
    )
    conn.commit()
    return cursor.rowcount > 0


def get_unpaid_fine_summaries_for_player(
    conn: sqlite3.Connection,
    discord_id: str,
) -> List[Dict[str, Any]]:
    """Retrieves all unpaid daily fine summaries for a given Discord user, sorted oldest first."""
    cursor = conn.cursor()
    cursor.execute(
        """
        SELECT id, discord_id, summary_date, total_base_fine_m, COALESCE(total_base_fine_gold, 0) as total_base_fine_gold,
               current_multiplier, current_fine_m, COALESCE(current_fine_gold, 0) as current_fine_gold,
               due_at, is_paid, fines_msg_id, created_at
        FROM daily_fine_summaries
        WHERE discord_id = ? AND is_paid = 0
        ORDER BY summary_date ASC, id ASC;
        """,
        (str(discord_id).strip(),),
    )
    return [dict(r) for r in cursor.fetchall()]


def purge_all_strikes_and_fines(conn: sqlite3.Connection) -> Dict[str, int]:
    """Completely purges all past strikes and fine summaries for a clean slate."""
    cursor = conn.cursor()
    purged_counts: Dict[str, int] = {}
    for tbl in ("nd_strikes", "hd_strikes", "cd_strikes", "daily_fine_summaries", "strikes"):
        try:
            cursor.execute(f"SELECT COUNT(*) as cnt FROM {tbl};")
            purged_counts[tbl] = cursor.fetchone()["cnt"]
            cursor.execute(f"DELETE FROM {tbl};")
        except Exception:
            purged_counts[tbl] = 0
    conn.commit()
    return purged_counts


def update_player_stats(
    conn: sqlite3.Connection,
    target: Union[str, int],
    attack: int,
    defense: int,
    stamina: int,
) -> bool:
    """Updates a player's attack, defense, and stamina attributes in the database."""
    cursor = conn.cursor()
    player = _find_player_in_db(cursor, str(target))
    if not player:
        return False
    p_id = player["id"]
    cursor.execute(
        """
        UPDATE players
        SET attack = ?, defense = ?, stamina = ?, stats_updated_at = CURRENT_TIMESTAMP
        WHERE id = ?;
        """,
        (attack, defense, stamina, p_id),
    )
    conn.commit()
    return True


FEATURE_APPLICATIONS_SCAN = "feature_applications_scan_enabled"
FEATURE_STRIKE_SYSTEM = "feature_strike_system_enabled"
FEATURE_DUNGEON_HOURLY_PINGS = "feature_dungeon_hourly_pings_enabled"
ADMIN_CONTROLS_MSG_ID_KEY = "admin_controls_msg_id"


def get_system_metadata_value(
    db_path: str,
    key: str,
    default: Optional[str] = None,
) -> Optional[str]:
    """Reads a persisted configuration/state value from system_metadata."""
    from database.schema import get_db_connection

    try:
        with get_db_connection(db_path) as conn:
            row = conn.execute(
                "SELECT value FROM system_metadata WHERE key = ?;",
                (key,),
            ).fetchone()
            return str(row["value"]) if row else default
    except sqlite3.OperationalError:
        return default


def set_system_metadata_value(db_path: str, key: str, value: str) -> None:
    """Persists a key-value entry in system_metadata."""
    from database.schema import get_db_connection

    with get_db_connection(db_path) as conn:
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS system_metadata (
                key TEXT PRIMARY KEY,
                value TEXT NOT NULL,
                updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
            );
            """
        )
        conn.execute(
            """
            INSERT INTO system_metadata (key, value, updated_at)
            VALUES (?, ?, CURRENT_TIMESTAMP)
            ON CONFLICT(key) DO UPDATE SET value = excluded.value, updated_at = CURRENT_TIMESTAMP;
            """,
            (key, str(value)),
        )
        conn.commit()


def is_system_feature_enabled(
    db_path: str,
    feature_key: str,
    default: bool = True,
) -> bool:
    """Returns True when a persisted feature toggle is enabled (defaults to True)."""
    raw = get_system_metadata_value(db_path, feature_key)
    if raw is None:
        return default
    return str(raw).strip().lower() not in {"0", "false", "off", "no", "disabled"}


def set_system_feature_enabled(db_path: str, feature_key: str, enabled: bool) -> bool:
    """Persists a boolean feature toggle ("1" or "0") and returns the stored state."""
    state = bool(enabled)
    set_system_metadata_value(db_path, feature_key, "1" if state else "0")
    return state

