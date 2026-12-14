"""Normal Dungeon (ND) 'ShadowBridge Warrens' Strike Evaluator and Auto-Announcements.

Rules:
1. Schedule (IST):
   - 12:00 AM – 6:00 PM: Priority window for < 3k. Veterans (>= 3k) may only tap Gribbles (1-10M) and Trash.
   - 6:00 PM – 9:00 PM: Controlled Treat Window for Veterans (>= 3k). Count and Damage Limits apply.
   - 9:00 PM – Reset: Full FFA & Boss Rush. No strikes issued after 9:00 PM.

2. Strike System:
   - Early Hit (< 6:00 PM): Veterans hitting Treat mobs = 1 Minor Strike (multiplier = total early treat mobs hit).
   - Count Limit Exceeded (6:00 PM – 9:00 PM): Veterans exceeding count limits = 1 Minor Strike (multiplier = total extra mobs hit).
   - Damage Caps: Exceeding damage cap on 3 or more mobs = 1 Minor Strike; every additional 3 mobs adds +1 to punishment multiplier.
   - Gribbles (12:00 AM – 9:00 PM, evaluated at 8:50 PM): 
     - Overdamage: 1 Minor Strike (multiplier = count of overdamaged Gribbles).
     - Killed / > 50M: 1 Major Strike (multiplier = count of killed Gribbles).
"""

from collections import defaultdict
import logging
import re
from typing import Any, Dict, List, Optional, Tuple

import discord

from auth import GuildSession
from core import load_config
from database import get_db_connection, record_dungeon_strike
from database.repository import _find_player_in_db

ND_IMAGE_URL = "https://demonicscans.org/images/dungeons/dng_04df85148276536b.webp"


def add_chunked_embed_fields(embed: discord.Embed, base_name: str, lines: List[str]) -> None:
    """Splits lines into chunks so no field value exceeds Discord's 1024 character limit."""
    if not lines:
        return

    current_chunk = []
    current_len = 0
    chunk_idx = 1

    for line in lines:
        line_len = len(line) + 1
        if current_len + line_len > 1000 and current_chunk:
            field_name = base_name if chunk_idx == 1 else f"{base_name} (Part {chunk_idx})"
            embed.add_field(name=field_name, value="\n".join(current_chunk), inline=False)
            current_chunk = [line]
            current_len = line_len
            chunk_idx += 1
        else:
            current_chunk.append(line)
            current_len += line_len

    if current_chunk:
        field_name = base_name if chunk_idx == 1 else f"{base_name} (Part {chunk_idx})"
        embed.add_field(name=field_name, value="\n".join(current_chunk), inline=False)

GRIBBLE_KEY = "gribble"
GRIBBLE_SAFE_CAP = 10_000_000   # 10M
GRIBBLE_MAJOR_CAP = 50_000_000  # 50M

ND_KNOWN_MAX_HPS = {
    "gorvash": 100_000_000,
    "pip": 20_000_000,
    "rukka": 50_000_000,
    "nib": 20_000_000,
    "shagra": 35_000_000,
    "vorga": 38_000_000,
    "droknar": 25_000_000,
    "talla": 25_000_000,
    "gribble": 200_000_000,
}

M_TREAT_MOBS = {
    "gorvash": {
        "display_name": "Gorvash the Stone-Ram",
        "cap_under_3k": 11_000_000,
        "cap_over_3k": 20_000_000,
        "max_count_over_3k": 1,
    },
    "pip": {
        "display_name": "Pip Tanglefoot",
        "cap_under_3k": 11_000_000,
        "cap_over_3k": 15_000_000,
        "max_count_over_3k": 2,
    },
    "rukka": {
        "display_name": "Rukka the Wolf Raider",
        "cap_under_3k": 11_000_000,
        "cap_over_3k": 15_000_000,
        "max_count_over_3k": 5,
    },
}

S_TREAT_MOBS = {
    "nib": {
        "display_name": "Nib Wickfingers",
        "cap_under_3k": 4_000_000,
        "cap_over_3k": 10_000_000,
        "max_count_over_3k": 2,
    },
    "shagra": {
        "display_name": "Shagra Bone-Singer",
        "cap_under_3k": 5_000_000,
        "cap_over_3k": 10_000_000,
        "max_count_over_3k": 2,
    },
    "vorga": {
        "display_name": "Vorga Ash-Shaman",
        "cap_under_3k": 5_000_000,
        "cap_over_3k": 10_000_000,
        "max_count_over_3k": 2,
    },
    "droknar": {
        "display_name": "Droknar Night-Blade",
        "cap_under_3k": 5_000_000,
        "cap_over_3k": 10_000_000,
        "max_count_over_3k": 2,
    },
    "talla": {
        "display_name": "Talla Flint-Stem",
        "cap_under_3k": 7_000_000,
        "cap_over_3k": 10_000_000,
        "max_count_over_3k": 2,
    },
}

BOSS_KEY = "grixkar"


def classify_nd_mob(mob_name: str) -> Tuple[str, str, Optional[Dict[str, Any]]]:
    """Classifies an ND mob name into category, key, and config dictionary."""
    clean = mob_name.lower().strip()
    if GRIBBLE_KEY in clean:
        return "GRIBBLE", "gribble", None
    if BOSS_KEY in clean:
        return "BOSS", "boss", None

    for key, cfg in M_TREAT_MOBS.items():
        if key in clean:
            return "M_TREAT", key, cfg

    for key, cfg in S_TREAT_MOBS.items():
        if key in clean:
            return "S_TREAT", key, cfg

    return "TRASH", "trash", None


def format_strike_punishment(multiplier: int, level: int = 3000, strike_type: str = "Minor") -> str:
    """Calculates punishment text: for >= 3k, 5M per minor * multiplier."""
    if level >= 3000:
        rate = 15 if strike_type.lower() == "major" else 5
        fine_millions = multiplier * rate
        return f"1 {strike_type.title()} (Multiplier: ×{multiplier}) • Fine: {fine_millions}M Gold"
    else:
        return f"1 {strike_type.title()} (Multiplier: ×{multiplier}) • Fine: Warning (< 3k)"


def _format_player_line(player_name: str, pid: str, discord_id: str, suffix: str = "") -> str:
    """Formats a clean player line with Discord mention or Unlinked, and details (without PID)."""
    discord_display = f"<@{discord_id}>" if (discord_id and discord_id.strip()) else "Unlinked"
    base = f"• **{player_name}** ({discord_display})"
    return f"{base} — {suffix}" if suffix else base


def _ensure_live_nd_crawl(session: Optional[GuildSession], db_path: str, logger: logging.Logger) -> None:
    """Ensures live sync of guild roster and crawl of today's active ND Instance."""
    from crawler import crawl_dungeon_instance, crawl_guild_roster, get_active_dungeon_instance_ids

    def _do_crawl(s: GuildSession) -> None:
        # 1. First, always refresh guild roster so player levels and PIDs are 100% current
        try:
            crawl_guild_roster(s, db_path, logger)
            logger.info("✅ Refreshed guild roster and member levels before ND evaluation.")
        except Exception as r_err:
            logger.warning("Roster pre-sync note: %s", r_err)

        # 2. Crawl active ND dungeon instance
        active_ids = get_active_dungeon_instance_ids(s, logger)
        nd_id = active_ids.get("ND", "").strip()
        if not nd_id:
            logger.error("❌ Could not find an active or today's ended Normal Dungeon (ND) instance on guild_dungeon.php.")
            return

        logger.info("🎯 Crawling Live Active Normal Dungeon (ND) Instance ID: %s", nd_id)

        with get_db_connection(db_path) as conn:
            cursor = conn.cursor()
            cursor.execute("DELETE FROM damage_records WHERE mob_id IN (SELECT mob_id FROM mobs WHERE dungeon_type = 'ND');")
            cursor.execute("DELETE FROM mobs WHERE dungeon_type = 'ND';")
            conn.commit()

        crawl_dungeon_instance(s, instance_id=nd_id, db_path=db_path, logger=logger, dungeon_type="ND", use_offline_fallback=False)

    if session:
        try:
            _do_crawl(session)
        except Exception as err:
            logger.warning("Live ND crawl note: %s. Using cached database records.", err)
    else:
        try:
            config = load_config()
            with GuildSession(config, logger) as live_session:
                _do_crawl(live_session)
        except Exception as err:
            logger.warning("Live ND crawl initialization note: %s. Using cached database records.", err)


# =============================================================
# 1. Pre-6:00 PM IST Evaluation (Early Treat Hits by Veterans)
# =============================================================
def run_nd_pre6pm_evaluation(
    session: Optional[GuildSession],
    db_path: str,
    logger: logging.Logger,
    force: bool = False,
    skip_crawl: bool = False,
) -> Tuple[int, discord.Embed, List[int]]:
    """Scans ND at ~5:55 PM IST to detect veterans (>= 3k) who hit Treat Mobs before 6:00 PM."""
    import zoneinfo
    from datetime import datetime

    try:
        ist_tz = zoneinfo.ZoneInfo("Asia/Kolkata")
        now_ist = datetime.now(ist_tz)
    except Exception:
        now_ist = datetime.now()

    # Hard Cutoff: 6:00 PM IST (18:00) window opening
    if not force and now_ist.hour >= 18:
        logger.warning(
            "⏰ Aborting ND Pre-6 PM evaluation: Current time (%02d:%02d IST) is past 6:00 PM window cutoff.",
            now_ist.hour,
            now_ist.minute,
        )
        embed = discord.Embed(
            title="Shadowbridge Warrens (ND) — Pre-6:00 PM Strike Report",
            description="⚠️ **Evaluation Skipped (Past Window):** Current time is past **6:00 PM IST**. The Controlled Treat Window is open, so Pre-6:00 PM early hit strikes cannot be evaluated.",
            color=0x2ECC71,
        )
        embed.set_thumbnail(url=ND_IMAGE_URL)
        embed.set_footer(text="Ishmael ND Strike Tracker • Window Cutoff Guard")
        return 0, embed, []

    if not skip_crawl:
        logger.info("Executing Live 5:55 PM IST ND Pre-6:00 PM Strike Evaluation...")
        _ensure_live_nd_crawl(session, db_path, logger)

    with get_db_connection(db_path) as conn:
        cursor = conn.cursor()
        query = """
            SELECT 
                p.id as player_id,
                p.player_name,
                p.pid,
                COALESCE(p.level, 0) as level,
                COALESCE(p.discord_id, '') as discord_id,
                m.mob_id,
                m.mob_name,
                dr.damage
            FROM damage_records dr
            JOIN players p ON dr.player_id = p.id
            JOIN mobs m ON dr.mob_id = m.mob_id
            WHERE m.dungeon_type = 'ND'
            ORDER BY p.player_name, m.mob_name;
        """
        cursor.execute(query)
        rows = cursor.fetchall()

        if not rows:
            logger.warning("No ND damage records found in database for pre-6 PM check.")
            embed = discord.Embed(
                title="Shadowbridge Warrens (ND) — Pre-6:00 PM Strike Report",
                description="No ND damage records found in the database.",
                color=0x2ECC71,
            )
            embed.set_thumbnail(url=ND_IMAGE_URL)
            return 0, embed, []

        # Group by player
        player_records = defaultdict(list)
        for r in rows:
            player_records[r["player_name"]].append(dict(r))

        strike_ids: List[int] = []
        early_treat_lines: List[str] = []
        pings_list: List[str] = []
        offender_count = 0

        for player_name, hits in player_records.items():
            first_hit = hits[0]
            player_level = first_hit["level"]
            pid = first_hit["pid"] or ""
            discord_id = first_hit["discord_id"]

            # Fallback to locate full player record if PID or level is missing
            if not pid or pid == "N/A" or player_level == 0:
                fallback = _find_player_in_db(cursor, player_name)
                if fallback:
                    pid = fallback["pid"] or pid
                    player_level = fallback["level"] or player_level
                    discord_id = fallback["discord_id"] or discord_id

            discord_display = f"<@{discord_id}>" if (discord_id and discord_id.strip()) else "Unlinked"
            if discord_id and f"<@{discord_id}>" not in pings_list:
                pings_list.append(f"<@{discord_id}>")

            early_treat_hits: List[Dict[str, Any]] = []

            for h in hits:
                cat, key, cfg = classify_nd_mob(h["mob_name"])
                # Veterans (>= 3k) hitting Treat Mobs before 6:00 PM
                if player_level >= 3000 and cat in ("M_TREAT", "S_TREAT"):
                    early_treat_hits.append(h)

            if early_treat_hits:
                offender_count += 1
                count_early = len(early_treat_hits)
                treat_details = [f"'{h['mob_name']}' ({h['damage']:,} pts)" for h in early_treat_hits]
                reason = (
                    f"ND Pre-6 PM Early Treat Violation: Veteran (Lvl {player_level:,}) hit {count_early} "
                    f"Treat Mob(s) before 6:00 PM window: {'; '.join(treat_details)}."
                )
                is_linked = bool(discord_id and str(discord_id).strip())
                pad = f"[{offender_count:02d}]"
                minor_str = "1 Minor" if count_early == 1 else f"{count_early} Minors"
                if is_linked:
                    if player_level >= 3000:
                        fine_gold = count_early * 5_000_000
                        fine_m = count_early * 5
                    else:
                        fine_gold = count_early * 50_000
                        fine_m = round(fine_gold / 1_000_000, 3)
                    line = f"`{pad}`  **{player_name}** ➔ ⚠️ `{minor_str}`"
                else:
                    fine_gold = 0
                    fine_m = 0
                    line = f"`{pad}`  **{player_name}** ➔ ⚠️ `[UNLINKED] — {minor_str} (Warning)`"

                s_id = record_dungeon_strike(
                    conn,
                    dungeon="ND",
                    player_name=player_name,
                    reason=reason,
                    issued_by="ND Pre-6PM Evaluator",
                    strike_type="minor",
                    multiplier=count_early,
                    fine_amount_m=fine_m,
                    fine_amount_gold=fine_gold,
                )
                strike_ids.append(s_id)
                early_treat_lines.append(line)

        # Persist Pre-6 PM damage records snapshot so Pre-9 PM evaluation knows what was already hit before 6 PM
        cursor.execute("""
            CREATE TABLE IF NOT EXISTS nd_pre6pm_hits (
                player_id INTEGER,
                mob_id TEXT,
                damage INTEGER,
                PRIMARY KEY (player_id, mob_id)
            );
        """)
        cursor.execute("""
            INSERT OR REPLACE INTO nd_pre6pm_hits (player_id, mob_id, damage)
            SELECT dr.player_id, dr.mob_id, dr.damage
            FROM damage_records dr
            JOIN mobs m ON dr.mob_id = m.mob_id
            WHERE m.dungeon_type = 'ND';
        """)
        conn.commit()

        # Build Discord Embed
        embed = discord.Embed(
            title="Shadowbridge Warrens (ND) — Pre-6:00 PM Strike Report",
            color=0x2ECC71,
        )
        embed.set_thumbnail(url=ND_IMAGE_URL)

        if not offender_count:
            embed.description = "🎉 Clean Run! No Veterans hit Treat Mobs before 6:00 PM today!"
            return 0, embed, []

        if early_treat_lines:
            formatted_lines = (
                ["━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━"]
                + early_treat_lines
                + ["━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━", "ℹ️ *Fines will be consolidated at 11:30 PM IST in <#fines>*"]
            )
            add_chunked_embed_fields(embed, "Minors — Early Treat Hits", formatted_lines)

        embed.set_footer(text=f"Ishmael ND Strike Tracker • Total Offenders: {offender_count}")
        return offender_count, embed, strike_ids


# =============================================================
# 2. Pre-FFA (8:50 PM IST) Evaluation (Count Limits, Caps, Gribbles)
# =============================================================
def run_nd_pre9pm_evaluation(
    session: Optional[GuildSession],
    db_path: str,
    logger: logging.Logger,
    force: bool = False,
    skip_crawl: bool = False,
) -> Tuple[int, discord.Embed, List[int]]:
    """Scans ND at ~8:50 PM IST (before 9:00 PM Full FFA).

    Evaluates:
    1. Count Limit Exceeded (Veterans >= 3k).
    2. Damage Cap Exceeded (every 3 mobs = 1 Minor Strike, multiplier = count // 3).
    3. Gribble Overdamage (Minor) and Gribble Killed (Major).
    """
    import zoneinfo
    from datetime import datetime

    try:
        ist_tz = zoneinfo.ZoneInfo("Asia/Kolkata")
        now_ist = datetime.now(ist_tz)
    except Exception:
        now_ist = datetime.now()

    # Hard Cutoff: 9:00 PM IST (21:00) Full FFA threshold
    if not force and now_ist.hour >= 21:
        logger.warning(
            "⏰ Aborting ND Pre-9 PM evaluation: Current time (%02d:%02d IST) is past 9:00 PM FFA threshold.",
            now_ist.hour,
            now_ist.minute,
        )
        embed = discord.Embed(
            title="Shadowbridge Warrens (ND) — Pre-FFA Strike Report",
            description="⚠️ **Evaluation Skipped (Past FFA):** Current time is past the **9:00 PM IST** FFA threshold. Shadowbridge Warrens is currently under Full Free-For-All (FFA) rules, so retrospective strikes cannot be issued.",
            color=0x2ECC71,
        )
        embed.set_thumbnail(url=ND_IMAGE_URL)
        embed.set_footer(text="Ishmael ND Strike Tracker • FFA Threshold Guard")
        return 0, embed, []

    if not skip_crawl:
        logger.info("Executing Live 8:50 PM IST ND Pre-FFA Strike Evaluation...")
        _ensure_live_nd_crawl(session, db_path, logger)

    with get_db_connection(db_path) as conn:
        cursor = conn.cursor()
        query = """
            SELECT 
                p.id as player_id,
                p.player_name,
                p.pid,
                COALESCE(p.level, 0) as level,
                COALESCE(p.discord_id, '') as discord_id,
                m.mob_id,
                m.mob_name,
                COALESCE(m.max_hp, 0) as max_hp,
                COALESCE(m.is_dead, 0) as is_dead,
                COALESCE(m.killer_name, '') as killer_name,
                dr.damage
            FROM damage_records dr
            JOIN players p ON dr.player_id = p.id
            JOIN mobs m ON dr.mob_id = m.mob_id
            WHERE m.dungeon_type = 'ND'
            ORDER BY p.player_name, m.mob_name;
        """
        cursor.execute(query)
        rows = cursor.fetchall()

        if not rows:
            logger.warning("No ND damage records found in database for pre-FFA check.")
            embed = discord.Embed(
                title="Shadowbridge Warrens (ND) — Pre-FFA Strike Report",
                description="No ND damage records found in the database.",
                color=0x2ECC71,
            )
            embed.set_thumbnail(url=ND_IMAGE_URL)
            return 0, embed, []

        # Load Pre-6 PM damage records snapshot to differentiate pre-6 PM vs post-6 PM treat hits
        cursor.execute("""
            CREATE TABLE IF NOT EXISTS nd_pre6pm_hits (
                player_id INTEGER NOT NULL,
                mob_id TEXT NOT NULL,
                damage INTEGER NOT NULL,
                recorded_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                PRIMARY KEY (player_id, mob_id)
            );
        """)
        cursor.execute("SELECT player_id, mob_id, damage FROM nd_pre6pm_hits;")
        pre6pm_map = {(r["player_id"], r["mob_id"]): r["damage"] for r in cursor.fetchall()}

        # Fallback: check if player received an Early Treat Strike today
        cursor.execute("""
            SELECT s.player_id, SUM(s.multiplier) as total_early
            FROM strikes s
            WHERE s.reason LIKE '%ND Pre-6 PM Violation%'
              AND DATE(s.issued_at) = DATE('now')
            GROUP BY s.player_id;
        """)
        early_strikes_today = {r["player_id"]: r["total_early"] for r in cursor.fetchall()}

        # Build lookup of all hits per mob to calculate total damage and prior remaining HP
        mob_damages = defaultdict(list)
        for r in rows:
            mob_damages[r["mob_id"]].append(dict(r))

        player_records = defaultdict(list)
        for r in rows:
            player_records[r["player_name"]].append(dict(r))

        strike_ids: List[int] = []
        count_limit_lines: List[str] = []
        damage_cap_lines: List[str] = []
        gribble_minor_lines: List[str] = []
        gribble_major_lines: List[str] = []
        pings_list: List[str] = []

        offenders_set = set()

        for player_name, hits in player_records.items():
            first_hit = hits[0]
            player_level = first_hit["level"]
            pid = first_hit["pid"] or ""
            discord_id = first_hit["discord_id"]
            player_id = first_hit["player_id"]

            # Fallback to locate full player record if PID or level is missing
            if not pid or pid == "N/A" or player_level == 0:
                fallback = _find_player_in_db(cursor, player_name)
                if fallback:
                    pid = fallback["pid"] or pid
                    player_level = fallback["level"] or player_level
                    discord_id = fallback["discord_id"] or discord_id

            discord_display = f"<@{discord_id}>" if (discord_id and discord_id.strip()) else "Unlinked"
            is_veteran = player_level >= 3000

            mob_counts_by_key = defaultdict(list)
            overcap_mobs: List[Dict[str, Any]] = []
            gribble_minor_violations: List[Dict[str, Any]] = []
            gribble_major_violations: List[Dict[str, Any]] = []

            # Remaining early strikes to deduct if snapshot table was empty
            early_count_remaining = early_strikes_today.get(player_id, 0)
            player_has_pre6pm_snapshot = any((h["player_id"], h["mob_id"]) in pre6pm_map for h in hits)

            for h in hits:
                cat, key, cfg = classify_nd_mob(h["mob_name"])
                dmg = h["damage"]
                p_id = h["player_id"]
                m_id = h["mob_id"]

                if cat == "GRIBBLE":
                    m_is_dead = bool(h.get("is_dead"))
                    m_killer = str(h.get("killer_name") or "").strip()
                    m_max_hp = int(h.get("max_hp") or 0) or ND_KNOWN_MAX_HPS.get(key, 0)
                    is_final_hit = False
                    all_hits_on_mob = mob_damages.get(m_id, [])

                    if m_is_dead:
                        if m_killer:
                            clean_p = re.sub(r"^\[ahab\]\s*", "", player_name, flags=re.I).strip().lower()
                            clean_k = re.sub(r"^\[ahab\]\s*", "", m_killer, flags=re.I).strip().lower()
                            if clean_p == clean_k:
                                is_final_hit = True
                        elif len(all_hits_on_mob) == 1 and all_hits_on_mob[0]["player_name"] == player_name:
                            is_final_hit = True

                    if is_final_hit and m_max_hp > 0:
                        other_players_damage = sum(
                            oh["damage"] for oh in all_hits_on_mob if oh["player_name"] != player_name
                        )
                        remaining_hp_before_hit = max(0, m_max_hp - other_players_damage)
                        if remaining_hp_before_hit < GRIBBLE_SAFE_CAP:
                            logger.info(
                                "🛡️ ND Overkill Exemption: %s on Gribble '%s' (Damage %d, but final hit with prior HP %d < Cap %d). Strike waived.",
                                player_name, h["mob_name"], dmg, remaining_hp_before_hit, GRIBBLE_SAFE_CAP
                            )
                            continue

                    if dmg > GRIBBLE_MAJOR_CAP:
                        gribble_major_violations.append(h)
                    elif dmg > GRIBBLE_SAFE_CAP:
                        gribble_minor_violations.append(h)
                    continue

                if cat in ("M_TREAT", "S_TREAT") and cfg:
                    # Check if this mob was already hit by this player before 6:00 PM
                    pre_dmg = pre6pm_map.get((p_id, m_id))

                    if is_veteran:
                        # 1. Exact snapshot check: if mob was recorded before 6:00 PM and no extra damage was dealt after 6 PM
                        if pre_dmg is not None:
                            if dmg <= pre_dmg:
                                # Hit happened completely before 6:00 PM and was already struck at 5:55 PM!
                                continue
                        # 2. Fallback safeguard: if player had an Early Treat Strike today and snapshot wasn't captured
                        elif not player_has_pre6pm_snapshot and early_count_remaining > 0:
                            early_count_remaining -= 1
                            continue

                    mob_counts_by_key[key].append(h)
                    cap = cfg["cap_over_3k"] if is_veteran else cfg["cap_under_3k"]
                    if dmg > cap:
                        # Check Last Hit / Overkill Exemption Rule
                        m_is_dead = bool(h.get("is_dead"))
                        m_killer = str(h.get("killer_name") or "").strip()
                        m_max_hp = int(h.get("max_hp") or 0) or ND_KNOWN_MAX_HPS.get(key, 0)
                        is_final_hit = False
                        all_hits_on_mob = mob_damages.get(m_id, [])

                        if m_is_dead:
                            if m_killer:
                                clean_p = re.sub(r"^\[ahab\]\s*", "", player_name, flags=re.I).strip().lower()
                                clean_k = re.sub(r"^\[ahab\]\s*", "", m_killer, flags=re.I).strip().lower()
                                if clean_p == clean_k:
                                    is_final_hit = True
                            elif len(all_hits_on_mob) == 1 and all_hits_on_mob[0]["player_name"] == player_name:
                                is_final_hit = True

                        if is_final_hit and m_max_hp > 0:
                            other_players_damage = sum(
                                oh["damage"] for oh in all_hits_on_mob if oh["player_name"] != player_name
                            )
                            remaining_hp_before_hit = max(0, m_max_hp - other_players_damage)
                            if remaining_hp_before_hit < cap:
                                logger.info(
                                    "🛡️ ND Overkill Exemption: %s on '%s' (Damage: %d > Cap: %d, but final hit with prior remaining HP %d < Cap %d). Strike waived.",
                                    player_name, h["mob_name"], dmg, cap, remaining_hp_before_hit, cap
                                )
                                continue  # Do not strike!

                        overcap_mobs.append({"mob_name": h["mob_name"], "damage": dmg, "cap": cap})

            # 1. Check Count Limit Violations (Veterans only)
            count_limit_excess = 0
            excess_details = []
            if is_veteran:
                for key, hit_list in mob_counts_by_key.items():
                    cfg = M_TREAT_MOBS.get(key) or S_TREAT_MOBS.get(key)
                    if cfg and len(hit_list) > cfg["max_count_over_3k"]:
                        extra = len(hit_list) - cfg["max_count_over_3k"]
                        count_limit_excess += extra
                        excess_details.append(f"{cfg['display_name']} ({len(hit_list)}/{cfg['max_count_over_3k']})")

            # 2. Check Damage Cap Violations (Every 3 mobs = 1 Minor Strike, multiplier = count // 3)
            rule_c_minor_strikes = len(overcap_mobs) // 3
            rule_c_multiplier = rule_c_minor_strikes

            has_count_violation = count_limit_excess > 0
            has_cap_violation = rule_c_minor_strikes > 0
            has_gribble_min = len(gribble_minor_violations) > 0
            has_gribble_maj = len(gribble_major_violations) > 0

            is_linked = bool(discord_id and str(discord_id).strip())

            if has_count_violation or has_cap_violation or has_gribble_min or has_gribble_maj:
                offenders_set.add(player_name)

            # Record & Format Count Limit Strike
            if has_count_violation:
                pad = f"[{len(count_limit_lines) + 1:02d}]"
                minor_str = "1 Minor" if count_limit_excess == 1 else f"{count_limit_excess} Minors"
                if is_linked:
                    if player_level >= 3000:
                        fine_gold = count_limit_excess * 5_000_000
                        fine_m = count_limit_excess * 5
                    else:
                        fine_gold = count_limit_excess * 50_000
                        fine_m = round(fine_gold / 1_000_000, 3)
                    line = f"`{pad}`  **{player_name}** ➔ ⚠️ `{minor_str}`"
                else:
                    fine_gold = 0
                    fine_m = 0
                    line = f"`{pad}`  **{player_name}** ➔ ⚠️ `[UNLINKED] — {minor_str} (Warning)`"

                reason = (
                    f"ND Pre-FFA Count Violation: Veteran (Lvl {player_level:,}) exceeded count limits "
                    f"by +{count_limit_excess} mob(s): {', '.join(excess_details)}."
                )
                s_id = record_dungeon_strike(
                    conn,
                    dungeon="ND",
                    player_name=player_name,
                    reason=reason,
                    issued_by="ND Pre-FFA Evaluator",
                    strike_type="minor",
                    multiplier=count_limit_excess,
                    fine_amount_m=fine_m,
                    fine_amount_gold=fine_gold,
                )
                strike_ids.append(s_id)
                count_limit_lines.append(line)

            # Record & Format Damage Cap Strike
            if has_cap_violation:
                pad = f"[{len(damage_cap_lines) + 1:02d}]"
                minor_str = "1 Minor" if rule_c_multiplier == 1 else f"{rule_c_multiplier} Minors"
                if is_linked:
                    if player_level >= 3000:
                        fine_gold = rule_c_multiplier * 5_000_000
                        fine_m = rule_c_multiplier * 5
                    else:
                        fine_gold = rule_c_multiplier * 50_000
                        fine_m = round(fine_gold / 1_000_000, 3)
                    line = f"`{pad}`  **{player_name}** ➔ ⚠️ `{minor_str}`"
                else:
                    fine_gold = 0
                    fine_m = 0
                    line = f"`{pad}`  **{player_name}** ➔ ⚠️ `[UNLINKED] — {minor_str} (Warning)`"

                cap_details = []
                for oc in overcap_mobs:
                    m_name = oc["mob_name"]
                    m_dmg = oc["damage"]
                    m_cap = oc["cap"]
                    over = max(0, m_dmg - m_cap)
                    cap_details.append(f"'{m_name}' [Did {m_dmg/1e6:.1f}M / Cap {m_cap/1e6:.1f}M, +{over/1e6:.1f}M over]")
                reason = (
                    f"ND Pre-FFA Damage Cap Violation: Exceeded mob damage cap on {len(overcap_mobs)} mob(s): "
                    f"{'; '.join(cap_details)}."
                )
                s_id = record_dungeon_strike(
                    conn,
                    dungeon="ND",
                    player_name=player_name,
                    reason=reason,
                    issued_by="ND Pre-FFA Evaluator",
                    strike_type="minor",
                    multiplier=rule_c_multiplier,
                    fine_amount_m=fine_m,
                    fine_amount_gold=fine_gold,
                )
                strike_ids.append(s_id)
                damage_cap_lines.append(line)

            # Record & Format Gribble Cap Violation (10M Exceed)
            if has_gribble_min or has_gribble_maj:
                all_gribble = gribble_minor_violations + gribble_major_violations
                count_g = len(all_gribble)
                pad = f"[{len(gribble_minor_lines) + 1:02d}]"
                clean_did = str(discord_id or "").strip()
                clean_pid = str(pid or "").strip()
                if clean_did and clean_did.isdigit():
                    who = f"<@{clean_did}>"
                elif clean_pid and clean_pid.isdigit():
                    who = f"[**{player_name}**](https://demonicscans.org/player.php?pid={clean_pid})"
                else:
                    who = f"**{player_name}**"
                line = f"`{pad}`  {who}"

                g_details = [f"'{m['mob_name']}' ({m['damage']/1e6:.1f}M)" for m in all_gribble]
                reason = f"ND Pre-FFA Gribble Violation: Exceeded 10M cap on {count_g} Gribble(s): {'; '.join(g_details)}."
                s_id = record_dungeon_strike(
                    conn,
                    dungeon="ND",
                    player_name=player_name,
                    reason=reason,
                    issued_by="ND Pre-FFA Evaluator",
                    strike_type="cap_exceeded",
                    multiplier=count_g,
                    fine_amount_m=0,
                    fine_amount_gold=0,
                )
                strike_ids.append(s_id)
                gribble_minor_lines.append(line)

        conn.commit()

        embed_color = 0xDC2626 if offenders_set else 0x2ECC71

        embed = discord.Embed(
            title="🔥 Shadowbridge Warrens (ND) — Gribbs Cap Report",
            color=embed_color,
        )
        embed.set_thumbnail(url=ND_IMAGE_URL)

        if not offenders_set:
            embed.description = "🎉 Clean Run! No agents of HAVOC exceeded the **10M** Gribble cap today."
            return 0, embed, []

        def _wrap_with_dividers(raw_lines: List[str]) -> List[str]:
            return (
                ["━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━"]
                + raw_lines
                + ["━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━"]
            )

        if count_limit_lines:
            add_chunked_embed_fields(embed, "⚠️ Count Limit Exceeded", _wrap_with_dividers(count_limit_lines))
        if damage_cap_lines:
            add_chunked_embed_fields(embed, "⚠️ Damage Cap Exceeded", _wrap_with_dividers(damage_cap_lines))
        if gribble_minor_lines:
            add_chunked_embed_fields(embed, "⚠️ Exceeded Cap", _wrap_with_dividers(gribble_minor_lines))

        embed.set_footer(text=f"HAVOC • Agents of Chaos • Total Offenders: {len(offenders_set)}")
        return len(offenders_set), embed, strike_ids


def run_nd_gribbs_evaluation(
    session: Optional[GuildSession],
    db_path: str,
    logger: logging.Logger,
) -> Tuple[int, discord.Embed, List[int]]:
    """Crawls live ND instance and checks ONLY ND Gribbs against HAVOC's 10M cap (10m before FFA)."""
    from crawler import crawl_dungeon_instance, get_active_dungeon_instance_ids

    def _crawl_nd(s: GuildSession) -> str:
        active_ids = get_active_dungeon_instance_ids(s, logger)
        nd_id = active_ids.get("ND", "").strip()
        if not nd_id:
            return ""
        with get_db_connection(db_path) as conn:
            cur = conn.cursor()
            cur.execute("DELETE FROM damage_records WHERE mob_id IN (SELECT mob_id FROM mobs WHERE dungeon_type = 'ND');")
            cur.execute("DELETE FROM mobs WHERE dungeon_type = 'ND';")
            conn.commit()
        crawl_dungeon_instance(s, nd_id, db_path, logger, dungeon_type="ND")
        return nd_id

    if session:
        nd_id = _crawl_nd(session)
    else:
        config = load_config()
        with GuildSession(config, logger) as live_session:
            nd_id = _crawl_nd(live_session)

    if not nd_id:
        embed = discord.Embed(
            title="🔥 Shadowbridge Warrens (ND) — Gribbs Cap Report",
            description="⚠️ **Evaluation Skipped:** Could not fetch active Normal Dungeon data.",
            color=0xDC2626,
        )
        embed.set_thumbnail(url=ND_IMAGE_URL)
        embed.set_footer(text="HAVOC • Agents of Chaos • ND Strike Tracker")
        return 0, embed, []

    with get_db_connection(db_path) as conn:
        cursor = conn.cursor()
        cursor.execute(
            """
            SELECT
                p.player_name,
                COALESCE(p.pid, '') AS pid,
                COALESCE(p.discord_id, '') AS discord_id,
                m.mob_name,
                dr.damage
            FROM damage_records dr
            JOIN players p ON dr.player_id = p.id
            JOIN mobs m ON dr.mob_id = m.mob_id
            WHERE m.dungeon_type = 'ND'
              AND LOWER(m.mob_name) LIKE '%gribble%'
              AND dr.damage > ?
            ORDER BY dr.damage DESC;
            """,
            (GRIBBLE_SAFE_CAP,),
        )
        rows = cursor.fetchall()

        offenders: Dict[str, Dict[str, Any]] = {}
        for r in rows:
            p_name = r["player_name"]
            entry = offenders.setdefault(
                p_name,
                {"pid": str(r["pid"] or "").strip(), "discord_id": str(r["discord_id"] or "").strip(), "hits": [], "max_dmg": 0},
            )
            dmg_val = int(r["damage"])
            if dmg_val > entry["max_dmg"]:
                entry["max_dmg"] = dmg_val
            entry["hits"].append(f"'{r['mob_name']}' ({dmg_val/1e6:.1f}M)")

        offender_lines: List[str] = []
        strike_ids: List[int] = []
        for idx, (p_name, info) in enumerate(offenders.items(), start=1):
            did = info["discord_id"]
            pid = info["pid"]
            if did and did.isdigit():
                who = f"<@{did}>"
            elif pid and pid.isdigit():
                who = f"[**{p_name}**](https://demonicscans.org/player.php?pid={pid})"
            else:
                who = f"**{p_name}**"
            offender_lines.append(f"`[{idx:02d}]`  {who} — **{info['max_dmg']/1e6:.2f}M** DMG")
            s_id = record_dungeon_strike(
                conn,
                dungeon="ND",
                player_name=p_name,
                reason=f"[ND Gribbs] Exceeded 10M Cap: {'; '.join(info['hits'])}",
                issued_by="Auto ND Gribbs Evaluator",
                strike_type="cap_exceeded",
                multiplier=len(info["hits"]),
                fine_amount_m=0,
                fine_amount_gold=0,
            )
            strike_ids.append(s_id)
        conn.commit()

    embed = discord.Embed(
        title="🔥 Shadowbridge Warrens (ND) — Gribbs Cap Report",
        color=0xDC2626 if offender_lines else 0x2ECC71,
    )
    embed.set_thumbnail(url=ND_IMAGE_URL)

    nd_link = f"https://demonicscans.org/guild_dungeon_enter.php?id={nd_id}"
    subtitle = f"🔗 [**Open Normal Dungeon (Instance #{nd_id})**]({nd_link})"
    if not offender_lines:
        embed.description = f"{subtitle}\n\n🎉 Clean Run! No agents of HAVOC exceeded the **10M** Gribble cap today."
    else:
        embed.description = subtitle
        formatted = ["━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━"] + offender_lines + ["━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━"]
        add_chunked_embed_fields(embed, "⚠️ Exceeded Cap", formatted)

    embed.set_footer(text=f"HAVOC • Agents of Chaos • Total Offenders: {len(offender_lines)}")
    return len(offender_lines), embed, strike_ids
