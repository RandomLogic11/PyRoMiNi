"""Crawler Pipeline Orchestrator for Ishmael Guild Management System.

Connects GuildSession network transport, pure HTML parsers, and SQLite persistence.
Enforces Rule 4 ("Parsers are pure functions"):
- Pipeline fetches raw HTML strings using GuildSession.
- Pipeline passes raw strings to pure parser functions in `dungeon/parser.py`.
- Pipeline persists results into SQLite via `database/repository.py`.
"""

import logging
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

from auth import AuthError, GuildSession
from database import (
    get_db_connection,
    save_mob_damage_records,
    upsert_guild_member,
    detect_and_record_roster_departures,
)
from dungeon import (
    GuildMemberRecord,
    MobInstanceData,
    parse_battle_details,
    parse_battle_leaderboard,
    parse_guild_members,
    parse_instance_locations,
    parse_location_mobs,
)


def get_active_dungeon_instance_ids(
    session: GuildSession,
    logger: logging.Logger,
) -> Dict[str, str]:
    """Parses guild_dungeon.php to extract today's live active instance IDs for ND, HD, and CD.
    Correctly identifies active instances whether currently open ('Enter') or ended ('View').

    Returns:
        Dict mapping dungeon_type ('ND', 'HD', 'CD') to instance_id string.
    """
    active_instances = {"ND": "", "HD": "", "CD": ""}
    dungeon_candidates: Dict[str, List[Tuple[int, bool, str]]] = {"CD": [], "HD": [], "ND": []}

    try:
        html = session.fetch_page("guild_dungeon.php")
        from bs4 import BeautifulSoup

        soup = BeautifulSoup(html, "html.parser")

        for card in soup.find_all("div", class_="card"):
            card_text = card.get_text(separator=" ", strip=True)

            # Skip failed instances from previous days
            if "Status: failed" in card_text:
                continue

            for enter_link in card.find_all("a", href=lambda h: h and "guild_dungeon_enter.php?id=" in h):
                inst_id_str = enter_link["href"].split("id=")[-1].strip()
                if not inst_id_str.isdigit():
                    continue

                inst_id_num = int(inst_id_str)
                is_currently_open = "Enter" in enter_link.get_text() or "Opened today" in card_text

                if "Polyhedral Crucible" in card_text or "Cube" in card_text:
                    dungeon_candidates["CD"].append((inst_id_num, is_currently_open, inst_id_str))
                elif "Castle of the Fallen Prince" in card_text or "Fallen" in card_text:
                    dungeon_candidates["HD"].append((inst_id_num, is_currently_open, inst_id_str))
                elif "Shadowbridge Warrens" in card_text or "Shadowbridge" in card_text:
                    dungeon_candidates["ND"].append((inst_id_num, is_currently_open, inst_id_str))

        for dt, candidates in dungeon_candidates.items():
            if candidates:
                # Prioritize currently open instances first, then highest instance ID number
                candidates.sort(key=lambda x: (x[1], x[0]), reverse=True)
                active_instances[dt] = candidates[0][2]

        logger.info("🎯 Dynamic Active Dungeon Instance IDs parsed: %s", active_instances)
    except Exception as err:
        logger.warning("Could not dynamically parse active dungeon instance IDs: %s", err)

    return active_instances


def get_currently_open_dungeon_instances(
    session: GuildSession,
    logger: logging.Logger,
) -> Dict[str, str]:
    """Returns only currently open ('Enter' / 'Opened today') instance IDs for ND, HD, and CD."""
    open_instances: Dict[str, str] = {}
    candidates: Dict[str, List[Tuple[int, str]]] = {"CD": [], "HD": [], "ND": []}
    try:
        html = session.fetch_page("guild_dungeon.php")
        from bs4 import BeautifulSoup

        soup = BeautifulSoup(html, "html.parser")
        for card in soup.find_all("div", class_="card"):
            card_text = card.get_text(separator=" ", strip=True)
            if "Status: failed" in card_text:
                continue
            for enter_link in card.find_all("a", href=lambda h: h and "guild_dungeon_enter.php?id=" in h):
                inst_id_str = enter_link["href"].split("id=")[-1].strip()
                if not inst_id_str.isdigit():
                    continue
                is_currently_open = "Enter" in enter_link.get_text() or "Opened today" in card_text
                if not is_currently_open:
                    continue
                inst_id_num = int(inst_id_str)
                if "Polyhedral Crucible" in card_text or "Cube" in card_text:
                    candidates["CD"].append((inst_id_num, inst_id_str))
                elif "Castle of the Fallen Prince" in card_text or "Fallen" in card_text:
                    candidates["HD"].append((inst_id_num, inst_id_str))
                elif "Shadowbridge Warrens" in card_text or "Shadowbridge" in card_text:
                    candidates["ND"].append((inst_id_num, inst_id_str))
        for dt, cands in candidates.items():
            if cands:
                cands.sort(key=lambda x: x[0], reverse=True)
                open_instances[dt] = cands[0][1]
    except Exception as err:
        logger.warning("Could not parse currently open dungeon instances: %s", err)
    return open_instances


def deduce_dungeon_hp_multiplier(
    session: GuildSession,
    dungeon_type: str,
    instance_id: str,
    logger: Optional[logging.Logger] = None,
) -> str:
    """Deduces the live HP multiplier by checking a reference mob's max_hp against its 1x base HP."""
    from dungeon import parse_location_mobs

    dt = dungeon_type.strip().upper()
    spec = {
        "ND": ("4", "gribble", 200_000_000),
        "HD": ("6", "", 80_000_000_000),
        "CD": ("11", "prismblade", 2_500_000_000),
    }.get(dt)
    if not spec or not instance_id:
        return ""

    loc_id, name_hint, base_hp = spec
    try:
        html = session.fetch_page(f"guild_dungeon_location.php?instance_id={instance_id}&location_id={loc_id}")
        mobs = parse_location_mobs(html)
        target_mob = None
        if name_hint:
            for m in mobs:
                if name_hint in str(m.get("mob_name", "")).lower():
                    target_mob = m
                    break
        if not target_mob and mobs:
            target_mob = mobs[0]
        if target_mob:
            max_hp = int(target_mob.get("max_hp") or 0)
            if max_hp > 0:
                mult = round(max_hp / base_hp, 2)
                return f"{mult:g}"
    except Exception as exc:
        if logger:
            logger.debug("Could not deduce %s HP multiplier for #%s: %s", dt, instance_id, exc)
    return ""


def _fetch_roster_via_boss_accounts(db_path: str, user_agent: str, logger: logging.Logger) -> Optional[str]:
    """Attempts to fetch live guild_members.php using cookies or credentials from registered boss_farm_accounts."""
    import json
    import sqlite3
    import requests
    from urllib.parse import urljoin
    try:
        from farming.crypto import decrypt_secret, encrypt_secret  # type: ignore
    except ImportError:
        return None

    try:
        with sqlite3.connect(db_path) as db_c:
            db_c.row_factory = sqlite3.Row
            cur = db_c.cursor()

            # 1. First attempt: accounts with encrypted_cookies
            cur.execute(
                """
                SELECT discord_id, ign, encrypted_cookies 
                FROM boss_farm_accounts 
                WHERE is_active = 1 AND encrypted_cookies IS NOT NULL AND encrypted_cookies != ''
                ORDER BY (discord_id = '770622164621721611') DESC;
                """
            )
            for row in cur.fetchall():
                raw_sec = decrypt_secret(row["encrypted_cookies"])
                if not raw_sec:
                    continue
                try:
                    c_map = json.loads(raw_sec)
                except Exception:
                    continue
                if c_map.get("demon") and c_map.get("demontemp"):
                    s = requests.Session()
                    s.verify = False
                    s.headers.update({
                        "User-Agent": user_agent or "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36",
                        "Referer": "https://demonicscans.org/game_dash.php",
                    })
                    s.cookies.set("demon", str(c_map["demon"]).strip())
                    s.cookies.set("demontemp", str(c_map["demontemp"]).strip())
                    if c_map.get("cf_clearance"):
                        s.cookies.set("cf_clearance", str(c_map["cf_clearance"]).strip())
                    try:
                        r = s.get("https://demonicscans.org/guild_members.php", timeout=12)
                        if r.status_code == 200 and "player.php" in r.text.lower() and "signin.php" not in r.text.lower():
                            logger.info("Successfully fetched live guild_members.php using fallback cookies for %s (%s).", row["ign"], row["discord_id"])
                            return r.text
                    except Exception as req_err:
                        logger.debug("Cookie fallback request note for %s: %s", row["ign"], req_err)

            # 2. Second attempt: accounts with username/password credentials
            cur.execute(
                """
                SELECT discord_id, ign, encrypted_username, encrypted_password 
                FROM boss_farm_accounts 
                WHERE is_active = 1 AND encrypted_username IS NOT NULL AND encrypted_password IS NOT NULL
                ORDER BY (discord_id = '770622164621721611') DESC;
                """
            )
            for row in cur.fetchall():
                u = decrypt_secret(row["encrypted_username"])
                p = decrypt_secret(row["encrypted_password"])
                if u and p:
                    s = requests.Session()
                    s.verify = False
                    s.headers.update({
                        "User-Agent": user_agent or "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36",
                        "Referer": "https://demonicscans.org/signin.php",
                    })
                    try:
                        login_resp = s.post(
                            "https://demonicscans.org/signin.php",
                            data={"email": u, "password": p, "submit": "Sign In"},
                            timeout=12,
                            allow_redirects=True,
                        )
                        demon_cookie = s.cookies.get("demon")
                        temp_cookie = s.cookies.get("demontemp")
                        if demon_cookie and temp_cookie:
                            try:
                                fresh_json = json.dumps({"demon": demon_cookie, "demontemp": temp_cookie})
                                cur.execute(
                                    "UPDATE boss_farm_accounts SET encrypted_cookies = ? WHERE discord_id = ?;",
                                    (encrypt_secret(fresh_json), row["discord_id"]),
                                )
                                db_c.commit()
                            except Exception:
                                pass
                            r = s.get("https://demonicscans.org/guild_members.php", timeout=12)
                            if r.status_code == 200 and "player.php" in r.text.lower() and "signin.php" not in r.text.lower():
                                logger.info("Successfully fetched live guild_members.php via credential login for %s (%s).", row["ign"], row["discord_id"])
                                return r.text
                    except Exception as cred_err:
                        logger.debug("Credential fallback request note for %s: %s", row["ign"], cred_err)
    except Exception as fb_err:
        logger.debug("Boss farm accounts fallback fetch note: %s", fb_err)
    return None


def crawl_guild_roster(
    session: GuildSession,
    db_path: str,
    logger: logging.Logger,
    use_offline_fallback: bool = True,
) -> List[GuildMemberRecord]:
    """Fetch live guild_members.php page, parse roster, and persist to SQLite.

    Args:
        session: Authenticated GuildSession instance.
        db_path: Path to SQLite database file.
        logger: Logger instance.
        use_offline_fallback: If True, falls back to offline fixtures on network error.

    Returns:
        List of GuildMemberRecord dataclass objects.
    """
    logger.info("Starting guild roster crawl (guild_members.php)...")
    html_content: str = ""
    ua = getattr(getattr(session, "_config", None), "http", None).user_agent if getattr(session, "_config", None) and hasattr(session._config, "http") else "Mozilla/5.0"

    try:
        html_content = session.fetch_page("guild_members.php")
        logger.info("Fetched guild_members.php page via primary GuildSession.")
    except Exception as err:
        logger.warning("Live roster fetch via primary session failed: %s. Attempting fallback via boss farm accounts...", err)
        html_content = ""

    members = parse_guild_members(html_content) if html_content else []

    # If primary session returned 0 members (e.g. redirected or unauthenticated), try fallback via boss accounts
    if not members:
        if html_content:
            logger.warning("Primary session HTML yielded 0 roster members (possible session expiry or redirect). Attempting boss accounts fallback...")
        fb_html = _fetch_roster_via_boss_accounts(db_path, ua, logger)
        if fb_html:
            html_content = fb_html
            members = parse_guild_members(html_content)

    # If still 0 members, check offline fixture fallback
    if not members:
        if use_offline_fallback:
            fixture_file = Path("tests/fixtures/members_sample.html")
            if fixture_file.exists():
                logger.info("Using offline fixture fallback: '%s'", fixture_file)
                html_content = fixture_file.read_text(encoding="utf-8")
                members = parse_guild_members(html_content)
            else:
                logger.error("Offline fixture '%s' not found.", fixture_file)
                return []
        else:
            logger.warning("No guild members parsed and offline fallback is disabled.")
            return []

    logger.info("Parsed %d member records from HTML.", len(members))

    # Persist to SQLite Database
    if members:
        with get_db_connection(db_path) as conn:
            for member in members:
                player_id = upsert_guild_member(conn, member)
                logger.debug(
                    "Persisted member '%s' (PID: %s) to DB ID %d.",
                    member.player_name,
                    member.pid,
                    player_id,
                )
            departed = detect_and_record_roster_departures(conn, members)
            if departed:
                logger.info(
                    "⚠️ Detected %d departed guild member(s) from DemonicScans: %s",
                    len(departed),
                    [d['player_name'] for d in departed],
                )
                try:
                    from scheduler import _bot_ref, _get_bot_loop
                    loop = _get_bot_loop()
                    if _bot_ref and hasattr(_bot_ref, "dispatch_roster_departure_announcement") and loop:
                        import asyncio
                        for dep in departed:
                            asyncio.run_coroutine_threadsafe(
                                _bot_ref.dispatch_roster_departure_announcement(dep),
                                loop,
                            )
                except Exception as dispatch_err:
                    logger.debug("Roster departure dispatch note: %s", dispatch_err)

            # Sync fresh member levels into Colosseum LFG and Teams
            try:
                from database.colosseum_repository import sync_colosseum_levels_from_roster
                updated_col = sync_colosseum_levels_from_roster(conn)
                if updated_col:
                    logger.info("⚔️ Synced Colosseum LFG & crew roster levels (%d entries updated).", updated_col)
            except Exception as col_sync_err:
                logger.debug("Colosseum level sync note: %s", col_sync_err)

        # Dispatch Colosseum hub refresh if bot is active
        try:
            from scheduler import _bot_ref, _get_bot_loop
            loop = _get_bot_loop()
            if _bot_ref and hasattr(_bot_ref, "colosseum_cog") and loop:
                import asyncio
                asyncio.run_coroutine_threadsafe(
                    _bot_ref.colosseum_cog.refresh_hub_message(),
                    loop,
                )
        except Exception as col_dispatch_err:
            logger.debug("Colosseum deck refresh dispatch note: %s", col_dispatch_err)

    return members


def crawl_dungeon_instance(
    session: GuildSession,
    instance_id: str,
    db_path: str,
    logger: logging.Logger,
    dungeon_type: str = "ND",
    use_offline_fallback: bool = False,
) -> Dict[str, Any]:
    """Orchestrate 3-tier crawling traversal for a Guild Dungeon instance:

    1. Fetch instance page -> parse location links (or construct CD node links for Type 3 CD)
    2. Fetch each location page -> parse mob cards
    3. Fetch each battle page -> parse leaderboard damage records
    4. Persist all records into SQLite database with dungeon_type ('ND', 'HD', 'CD')

    Args:

        session: Authenticated GuildSession instance.
        instance_id: Unique dungeon instance string ID.
        db_path: Path to SQLite database file.
        logger: Logger instance.
        dungeon_type: Dungeon category tag ('ND', 'HD', 'CD').
        use_offline_fallback: If True, falls back to offline fixtures on network error.

    Returns:

        Summary dictionary.
    """
    logger.info("Starting dungeon instance crawl for ID '%s' (Type: %s)...", instance_id, dungeon_type.upper())
    dt = dungeon_type.upper()
    location_urls: List[str] = []

    # If CD (Cube Dungeon) or explicit Type 3, construct node URLs for monster sections 11, 12, 13, and 14 (CDB)
    if dt == "CD" or instance_id == "12372":
        dt = "CD"
        location_urls = [
            f"guild_dungeon_location.php?instance_id={instance_id}&location_id={node}"
            for node in ["11", "12", "13", "14"]
        ]
        logger.info("Configured %d Cube Dungeon (CD) node URLs: %s", len(location_urls), location_urls)
    else:
        instance_url = f"guild_dungeon_instance.php?id={instance_id}"
        instance_html: str = ""

        try:
            instance_html = session.fetch_page(instance_url)
        except AuthError as err:
            logger.warning("Live instance fetch failed for '%s': %s", instance_url, err)
            if use_offline_fallback:
                fixture_file = Path("tests/fixtures/instance_sample.html")
                if fixture_file.exists():
                    logger.info("Using offline instance fixture: '%s'", fixture_file)
                    instance_html = fixture_file.read_text(encoding="utf-8")
                else:
                    logger.error("Offline fixture '%s' not found.", fixture_file)
                    return {"instance_id": instance_id, "locations_scanned": 0, "mobs_scanned": 0, "records_saved": 0}
            else:
                raise

        # 1. Parse Location links (Pure parser for ND/HD)
        location_urls = parse_instance_locations(instance_html)
        logger.info("Parsed %d location pins for instance '%s'.", len(location_urls), instance_id)

    total_mobs = 0
    total_records = 0

    for loc_url in location_urls:
        loc_html: str = ""
        try:
            loc_html = session.fetch_page(loc_url)
        except AuthError as err:
            logger.warning("Location fetch failed for '%s': %s", loc_url, err)
            if use_offline_fallback:
                fixture_file = Path("tests/fixtures/location_sample.html")
                if fixture_file.exists():
                    loc_html = fixture_file.read_text(encoding="utf-8")
            if not loc_html:
                continue

        # 2. Parse Mob Cards (Pure parser)
        mobs = parse_location_mobs(loc_html)
        total_mobs += len(mobs)

        if not mobs:
            continue

        from concurrent.futures import ThreadPoolExecutor

        def _fetch_single_battle(m: dict) -> tuple[dict, dict]:
            b_url = m["battle_url"]
            b_html = ""
            try:
                b_html = session.fetch_page(b_url)
            except AuthError as b_err:
                logger.warning("Battle fetch failed for '%s': %s", b_url, b_err)
                if use_offline_fallback:
                    f_file = Path("tests/fixtures/battle_sample.html")
                    if f_file.exists():
                        b_html = f_file.read_text(encoding="utf-8")
            if not b_html:
                return m, {}
            return m, parse_battle_details(b_html)

        # Concurrently fetch battle leaderboards (5 parallel workers)
        with ThreadPoolExecutor(max_workers=5) as executor:
            battle_results = list(executor.map(_fetch_single_battle, mobs))

        with get_db_connection(db_path) as conn:
            for m_data, battle_info in battle_results:
                damage_records = battle_info.get("player_damages", [])
                if not damage_records:
                    continue
                max_hp = battle_info.get("max_hp", 0) or m_data.get("max_hp", 0)
                is_dead = battle_info.get("is_dead", False) or m_data.get("is_dead", False)
                killer_name = battle_info.get("killer_name", "")
                mob_model = MobInstanceData(
                    mob_id=m_data["mob_id"],
                    mob_name=m_data["mob_name"],
                    battle_url=m_data["battle_url"],
                    player_damages=tuple(damage_records),
                    max_hp=max_hp,
                    is_dead=is_dead,
                    killer_name=killer_name,
                )
                saved_count = save_mob_damage_records(conn, mob_model, dungeon_type=dt)
                total_records += saved_count
                logger.info(
                    "Persisted [%s] mob '%s' (%s) with %d player damage records (HP: %s, Dead: %s, Killer: %s).",
                    dt,
                    mob_model.mob_name,
                    mob_model.mob_id,
                    saved_count,
                    max_hp,
                    is_dead,
                    killer_name or "N/A",
                )


    return {
        "instance_id": instance_id,
        "locations_scanned": len(location_urls),
        "mobs_scanned": total_mobs,
        "records_saved": total_records,
    }


DUNGEON_METADATA = {
    "ND": {
        "id": 1,
        "name": "Shadowbridge Warrens",
        "display_name": "Normal",
        "cost_gold": 1_000_000,
        "image_url": "https://demonicscans.org/images/dungeons/dng_04df85148276536b.webp",
        "role_id": "1426021708866912419",
        "default_hp": "1.5",
        "default_diff": "1",
    },
    "HD": {
        "id": 2,
        "name": "Castle of the Fallen Prince",
        "display_name": "Hard",
        "cost_gold": 3_000_000,
        "image_url": "https://demonicscans.org/images/dungeons/dng_54a980d81882ecbd.webp",
        "role_id": "1426021708866912419",
        "default_hp": "5",
        "default_diff": "1",
    },
    "CD": {
        "id": 3,
        "name": "The Polyhedral Crucible",
        "display_name": "Cube",
        "cost_gold": 4_500_000,
        "image_url": "https://demonicscans.org/images/dungeons/the_cube.webp",
        "role_id": "1426021708866912419",
        "default_hp": "3",
        "default_diff": "5",
    },
}

CD_DIFFICULTY_LABELS = {
    "1": "Easy (Tier 1)",
    "2": "Normal (Tier 2)",
    "3": "Hard (Tier 3)",
    "4": "Nightmare (Tier 4)",
    "5": "Cataclysm (Tier 5)",
}


def open_guild_dungeon(
    session: GuildSession,
    dungeon_type: str,
    hp_multiplier: Optional[str] = None,
    difficulty_tier: Optional[str] = None,
    logger: Optional[logging.Logger] = None,
) -> Dict[str, Any]:
    """Posts to guild_dungeon_open.php to open a guild dungeon.

    Args:
        session: Authenticated GuildSession.
        dungeon_type: 'ND', 'HD', or 'CD'.
        hp_multiplier: Optional multiplier ('1', '1.25', '1.5', '1.75', '2', '2.25', '2.5', '2.75', '3').
        difficulty_tier: Optional tier ('1' to '5'). Only relevant for CD.
        logger: Optional system logger.

    Returns:
        Dict with result metadata, success status, and error/info messages.
    """
    import re

    dt_key = dungeon_type.strip().upper()
    if dt_key not in DUNGEON_METADATA:
        return {
            "success": False,
            "message": f"Unknown dungeon type '{dungeon_type}'. Supported: ND, HD, CD.",
        }

    meta = DUNGEON_METADATA[dt_key]
    dungeon_id = meta["id"]

    # Resolve HP Multiplier
    if not hp_multiplier:
        final_hp = meta["default_hp"]
    else:
        final_hp = str(hp_multiplier).replace("x", "").replace("X", "").strip()

    # Resolve Difficulty Tier
    if dt_key == "CD":
        raw_diff = str(difficulty_tier).strip().lower() if difficulty_tier else ""
        diff_name_map = {
            "easy": "1",
            "normal": "2",
            "hard": "3",
            "nightmare": "4",
            "cataclysm": "5",
        }
        if raw_diff in diff_name_map:
            final_diff = diff_name_map[raw_diff]
        else:
            clean_digits = re.sub(r"[^\d]", "", raw_diff)
            if clean_digits in CD_DIFFICULTY_LABELS:
                final_diff = clean_digits
            else:
                final_diff = meta["default_diff"]
    else:
        final_diff = "1"

    # In DemonicScans, normal x1 HP multi is an empty string in form data
    hp_form_val = "" if final_hp in ("1", "1.0", "") else final_hp

    form_payload = {
        "dungeon_id": str(dungeon_id),
        "difficulty_tier": final_diff,
    }
    if hp_form_val:
        form_payload["HP_MULTI"] = hp_form_val

    if logger:
        logger.info(
            "Sending dungeon open request for [%s] (ID: %d, Diff: %s, HP: %s)...",
            dt_key,
            dungeon_id,
            final_diff,
            final_hp,
        )

    try:
        response = session.post("guild_dungeon_open.php", data=form_payload, timeout=15)
        try:
            res_json = response.json()
        except Exception:
            return {
                "success": False,
                "message": f"Unexpected server response format (HTTP {response.status_code}).",
                "raw_text": response.text[:300],
            }

        if res_json.get("status") == "ok":
            inst_id = str(res_json.get("instance_id", "")).strip()
            redirect_url = res_json.get("redirect") or f"guild_dungeon_enter.php?id={inst_id}"
            if not redirect_url.startswith("http"):
                enter_url = f"https://demonicscans.org/{redirect_url.lstrip('/')}"
            else:
                enter_url = redirect_url

            if logger:
                logger.info(
                    "✅ Dungeon [%s] successfully opened! Instance ID: %s, URL: %s",
                    dt_key,
                    inst_id,
                    enter_url,
                )

            return {
                "success": True,
                "instance_id": inst_id,
                "dungeon_type": dt_key,
                "display_name": meta["display_name"],
                "dungeon_name": meta["name"],
                "enter_url": enter_url,
                "image_url": meta["image_url"],
                "role_id": meta["role_id"],
                "cost_gold": meta["cost_gold"],
                "hp_multiplier": final_hp,
                "difficulty_tier": final_diff,
                "difficulty_label": CD_DIFFICULTY_LABELS.get(final_diff, f"Tier {final_diff}"),
                "message": res_json.get("message", "Dungeon opened successfully!"),
            }
        else:
            err_msg = res_json.get("message") or "Failed to open dungeon."
            if logger:
                logger.warning("❌ Failed to open dungeon [%s]: %s", dt_key, err_msg)
            return {
                "success": False,
                "message": err_msg,
                "dungeon_type": dt_key,
                "display_name": meta["display_name"],
                "dungeon_name": meta["name"],
            }
    except Exception as exc:
        if logger:
            logger.error("Exception opening dungeon [%s]: %s", dt_key, exc)
        return {
            "success": False,
            "message": f"Network or execution error: {exc}",
            "dungeon_type": dt_key,
        }

