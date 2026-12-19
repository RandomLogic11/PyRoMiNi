"""FFA Scanner, Target Monitor, and Announcement Engine for Ishmael.

Monitors daily guild dungeon states on DemonicScans.org:
- ND (Normal Dungeon): 9:00 PM FFA, hourly monitoring with location links & mobs left, NDB spawn alert.
- HD (Hard Dungeon): 12:00 PM MINIs FFA, hourly monitoring with 4 MINI links, HDB spawn alert, 10:00 PM HDB FFA.
- CD (Cube Dungeon): 4:00 PM PvE FFA (Nodes 11, 12, 13), hourly monitoring, 30-min Node 14 check, CDB spawn alert, 11:00 PM CDB FFA.
"""

from dataclasses import dataclass, field
from datetime import datetime
import logging
import re
from typing import Any, Dict, List, Optional, Tuple
from urllib.parse import urljoin
import zoneinfo

from bs4 import BeautifulSoup
import discord

from auth import GuildSession
from core.config import load_config
from crawler.pipeline import DUNGEON_METADATA, get_active_dungeon_instance_ids
from database import FEATURE_DUNGEON_HOURLY_PINGS, is_system_feature_enabled


@dataclass
class LocationTarget:
    name: str
    url: str
    killed: int = 0
    total: int = 0
    remaining: int = 0
    is_cleared: bool = False
    is_sealed: bool = False
    is_boss: bool = False
    status_text: str = ""


@dataclass
class DungeonFFAStatus:
    dungeon_type: str  # 'ND', 'HD', 'CD'
    instance_id: str
    phase: str         # 'ND_MOBS', 'HD_MINIS', 'HD_BOSS', 'CD_PVE', 'CD_BOSS'
    is_cleared: bool
    targets: List[LocationTarget] = field(default_factory=list)
    boss_spawned: bool = False
    boss_cleared: bool = False
    boss_name: str = ""
    boss_url: str = ""
    enter_url: str = ""
    image_url: str = ""
    role_id: str = ""


def get_nd_ffa_status(session: GuildSession, instance_id: str, logger: Optional[logging.Logger] = None) -> DungeonFFAStatus:
    """Parses Normal Dungeon (ND) pins for mobs left in locations 1-4 and Boss status."""
    enter_url = f"https://demonicscans.org/guild_dungeon_enter.php?id={instance_id}"
    meta = DUNGEON_METADATA.get("ND", {})
    image_url = meta.get("image_url", "https://demonicscans.org/images/guild_dungeons/1.png")
    role_id = meta.get("role_id", "1426021708866912419")

    targets: List[LocationTarget] = []
    boss_target: Optional[LocationTarget] = None

    try:
        html = session.fetch_page(f"guild_dungeon_instance.php?id={instance_id}")
        soup = BeautifulSoup(html, "html.parser")

        for a in soup.select("a.pin"):
            href = a.get("href", "")
            title = a.get("title", "").strip()
            label = a.select_one(".label")
            label_text = label.get_text(" ", strip=True) if label else ""

            m = re.search(r"(\d+)/(\d+)", label_text)
            killed, total = (int(m.group(1)), int(m.group(2))) if m else (0, 0)
            remaining = max(0, total - killed)
            is_cleared = (remaining == 0 and total > 0)

            loc_m = re.search(r"location_id=(\d+)", href)
            loc_id = loc_m.group(1) if loc_m else ""
            clean_name = title.split("(")[0].strip() or f"Location {loc_id}"

            is_boss = "boss" in title.lower() or "boss" in label_text.lower() or loc_id == "5"

            if not href.startswith("http"):
                loc_url = urljoin(session._config.http.base_url, href)
            else:
                loc_url = href

            target = LocationTarget(
                name=clean_name,
                url=loc_url,
                killed=killed,
                total=total,
                remaining=remaining,
                is_cleared=is_cleared,
                is_boss=is_boss,
                status_text=f"{remaining} mobs remaining" if not is_cleared else "Cleared ✅",
            )

            if is_boss:
                boss_target = target
            else:
                targets.append(target)

    except Exception as err:
        if logger:
            logger.error("Error checking ND FFA status for instance %s: %s", instance_id, err)

    all_mobs_cleared = all(t.is_cleared for t in targets) if targets else False
    boss_url = boss_target.url if boss_target else f"https://demonicscans.org/guild_dungeon_location.php?instance_id={instance_id}&location_id=5"
    boss_cleared = boss_target.is_cleared if boss_target else False

    return DungeonFFAStatus(
        dungeon_type="ND",
        instance_id=instance_id,
        phase="ND_MOBS",
        is_cleared=all_mobs_cleared,
        targets=targets,
        boss_spawned=all_mobs_cleared,
        boss_cleared=boss_cleared,
        boss_name="NDB",
        boss_url=boss_url,
        enter_url=enter_url,
        image_url=image_url,
        role_id=role_id,
    )


def get_nd_boss_ffa_status(session: GuildSession, instance_id: str, logger: Optional[logging.Logger] = None) -> DungeonFFAStatus:
    """Checks the status of Normal Dungeon Boss (NDB)."""
    status = get_nd_ffa_status(session, instance_id, logger)
    status.phase = "ND_BOSS"
    status.is_cleared = status.boss_cleared
    return status


def get_hd_minis_ffa_status(session: GuildSession, instance_id: str, logger: Optional[logging.Logger] = None) -> DungeonFFAStatus:
    """Parses Hard Dungeon (HD) pins for the 4 MINIs (Locations 6, 7, 8, 9) and HDB status."""
    enter_url = f"https://demonicscans.org/guild_dungeon_enter.php?id={instance_id}"
    meta = DUNGEON_METADATA.get("HD", {})
    image_url = meta.get("image_url", "https://demonicscans.org/images/guild_dungeons/2.png")
    role_id = meta.get("role_id", "1426021708866912419")

    targets: List[LocationTarget] = []
    boss_target: Optional[LocationTarget] = None

    try:
        html = session.fetch_page(f"guild_dungeon_instance.php?id={instance_id}")
        soup = BeautifulSoup(html, "html.parser")

        for idx, a in enumerate(soup.select("a.pin")):
            href = a.get("href", "")
            title = a.get("title", "").strip()
            label = a.select_one(".label")
            label_text = label.get_text(" ", strip=True) if label else ""

            m = re.search(r"(\d+)/(\d+)", label_text)
            killed, total = (int(m.group(1)), int(m.group(2))) if m else (0, 0)
            remaining = max(0, total - killed)
            is_cleared = (remaining == 0 and total > 0)
            is_locked = "locked" in a.get("class", [])

            loc_m = re.search(r"location_id=(\d+)", href)
            loc_id = loc_m.group(1) if loc_m else ""

            is_boss = "boss" in title.lower() or "boss" in label_text.lower() or idx == 4
            clean_name = title.split("(")[0].replace("— locked", "").strip() or f"Location {loc_id}"

            if not href.startswith("http") and href != "javascript:void(0)":
                loc_url = urljoin(session._config.http.base_url, href)
            elif href == "javascript:void(0)" and is_boss:
                loc_url = f"https://demonicscans.org/guild_dungeon_location.php?instance_id={instance_id}&location_id=10"
            else:
                loc_url = href

            target = LocationTarget(
                name=clean_name,
                url=loc_url,
                killed=killed,
                total=total,
                remaining=remaining,
                is_cleared=is_cleared,
                is_sealed=is_locked,
                is_boss=is_boss,
                status_text="Defeated ✅" if is_cleared else ("Locked 🔒" if is_locked else "Alive ⚔️"),
            )

            if is_boss:
                boss_target = target
            else:
                targets.append(target)

    except Exception as err:
        if logger:
            logger.error("Error checking HD MINIs FFA status for instance %s: %s", instance_id, err)

    all_minis_cleared = all(t.is_cleared for t in targets) if targets else False
    boss_url = boss_target.url if boss_target else f"https://demonicscans.org/guild_dungeon_location.php?instance_id={instance_id}&location_id=10"
    boss_cleared = boss_target.is_cleared if boss_target else False

    return DungeonFFAStatus(
        dungeon_type="HD",
        instance_id=instance_id,
        phase="HD_MINIS",
        is_cleared=all_minis_cleared,
        targets=targets,
        boss_spawned=all_minis_cleared,
        boss_cleared=boss_cleared,
        boss_name="HDB",
        boss_url=boss_url,
        enter_url=enter_url,
        image_url=image_url,
        role_id=role_id,
    )


def get_hd_boss_ffa_status(session: GuildSession, instance_id: str, logger: Optional[logging.Logger] = None) -> DungeonFFAStatus:
    """Checks the status of Hard Dungeon Boss (HDB) at Location 10."""
    status = get_hd_minis_ffa_status(session, instance_id, logger)
    status.phase = "HD_BOSS"

    # Fetch Location 10 directly to confirm alive/dead mob card
    boss_url = f"https://demonicscans.org/guild_dungeon_location.php?instance_id={instance_id}&location_id=10"
    status.boss_url = boss_url

    try:
        html = session.fetch_page(f"guild_dungeon_location.php?instance_id={instance_id}&location_id=10")
        if "still sealed" in html.lower() or "boss unlock: locked" in html.lower():
            status.boss_spawned = False
            status.boss_cleared = False
        else:
            soup = BeautifulSoup(html, "html.parser")
            mobs = soup.select(".mon")
            if mobs:
                status.boss_spawned = True
                mob_text = " ".join(mobs[0].stripped_strings).lower()
                status.boss_cleared = ("dead" in mob_text or "0 /" in mob_text or "view" in mob_text)
            elif "unlocked" in html.lower():
                status.boss_spawned = True
                status.boss_cleared = False
            else:
                status.boss_spawned = False
                status.boss_cleared = False
    except Exception as err:
        if logger:
            logger.warning("Could not directly inspect HD Boss room: %s", err)

    status.is_cleared = status.boss_cleared
    return status


def get_cd_pve_ffa_status(session: GuildSession, instance_id: str, logger: Optional[logging.Logger] = None) -> DungeonFFAStatus:
    """Parses Cube Dungeon (CD) PvE Nodes 11, 12, 13 and checks Node 14 Boss availability."""
    enter_url = f"https://demonicscans.org/guild_dungeon_cube.php?instance_id={instance_id}"
    meta = DUNGEON_METADATA.get("CD", {})
    image_url = meta.get("image_url", "https://demonicscans.org/images/guild_dungeons/3.png")
    role_id = meta.get("role_id", "1426021708866912419")

    node_names = {
        11: "Node 11 (Gate Prism)",
        12: "Node 12 (Ash Lane)",
        13: "Node 13 (Crown Lens)",
    }

    targets: List[LocationTarget] = []

    for node_id in [11, 12, 13]:
        node_url = f"https://demonicscans.org/guild_dungeon_location.php?instance_id={instance_id}&location_id={node_id}"
        node_name = node_names.get(node_id, f"Node {node_id}")

        try:
            html = session.fetch_page(f"guild_dungeon_location.php?instance_id={instance_id}&location_id={node_id}")
            if "still sealed" in html.lower():
                targets.append(
                    LocationTarget(
                        name=node_name,
                        url=node_url,
                        is_sealed=True,
                        is_cleared=False,
                        status_text="Sealed 🔒",
                    )
                )
            else:
                soup = BeautifulSoup(html, "html.parser")
                mobs = soup.select(".mon")
                alive_count = 0
                dead_count = 0
                for m in mobs:
                    txt = " ".join(m.stripped_strings).lower()
                    if "dead" in txt or "view" in txt or "0 /" in txt:
                        dead_count += 1
                    else:
                        alive_count += 1

                total = len(mobs)
                is_cleared = (alive_count == 0 and total > 0)
                status_text = "Cleared ✅" if is_cleared else f"{alive_count} mobs left ⚔️"

                targets.append(
                    LocationTarget(
                        name=node_name,
                        url=node_url,
                        killed=dead_count,
                        total=total,
                        remaining=alive_count,
                        is_cleared=is_cleared,
                        is_sealed=False,
                        status_text=status_text,
                    )
                )
        except Exception as err:
            if logger:
                logger.error("Error inspecting CD Node %d for instance %s: %s", node_id, instance_id, err)
            targets.append(
                LocationTarget(
                    name=node_name,
                    url=node_url,
                    is_sealed=True,
                    is_cleared=False,
                    status_text="Unknown / Error",
                )
            )

    all_pve_cleared = all(t.is_cleared for t in targets) if targets else False

    # Check Node 14 (CDB Boss Node)
    boss_url = f"https://demonicscans.org/guild_dungeon_location.php?instance_id={instance_id}&location_id=14"
    boss_spawned = False
    boss_cleared = False

    try:
        b_html = session.fetch_page(f"guild_dungeon_location.php?instance_id={instance_id}&location_id=14")
        if "still sealed" in b_html.lower() or "boss unlock: locked" in b_html.lower():
            boss_spawned = False
            boss_cleared = False
        else:
            b_soup = BeautifulSoup(b_html, "html.parser")
            b_mobs = b_soup.select(".mon")
            if b_mobs:
                boss_spawned = True
                b_txt = " ".join(b_mobs[0].stripped_strings).lower()
                boss_cleared = ("dead" in b_txt or "view" in b_txt or "0 /" in b_txt)
            elif "unlocked" in b_html.lower():
                boss_spawned = True
                boss_cleared = False
            else:
                boss_spawned = False
                boss_cleared = False
    except Exception as b_err:
        if logger:
            logger.debug("CD Node 14 check: %s", b_err)

    return DungeonFFAStatus(
        dungeon_type="CD",
        instance_id=instance_id,
        phase="CD_PVE",
        is_cleared=all_pve_cleared,
        targets=targets,
        boss_spawned=boss_spawned,
        boss_cleared=boss_cleared,
        boss_name="CDB",
        boss_url=boss_url,
        enter_url=enter_url,
        image_url=image_url,
        role_id=role_id,
    )


def get_cd_boss_ffa_status(session: GuildSession, instance_id: str, logger: Optional[logging.Logger] = None) -> DungeonFFAStatus:
    """Checks the status of Cube Dungeon Boss (CDB) at Node 14."""
    status = get_cd_pve_ffa_status(session, instance_id, logger)
    status.phase = "CD_BOSS"
    status.is_cleared = status.boss_cleared
    return status


# =====================================================================
# Discord Embed & View Builders
# =====================================================================

class EnterFFAView(discord.ui.View):
    def __init__(self, enter_url: str, button_label: str = "Enter the Dungeon"):
        super().__init__(timeout=None)
        self.add_item(
            discord.ui.Button(
                label=button_label,
                url=enter_url,
                style=discord.ButtonStyle.link,
                emoji="⚔️",
            )
        )


def build_dungeon_open_embed(
    open_res: Dict[str, Any],
    opened_by: str = "PyRo",
) -> discord.Embed:
    """Builds the HAVOC Chaos Dungeon Opening embed (hyperlinked, no redirect button)."""
    dt = str(open_res.get("dungeon_type", "")).upper()
    display = open_res.get("display_name", dt or "Dungeon")
    enter_url = open_res.get("enter_url") or "https://demonicscans.org/guild_dungeon.php"
    hp_mult = str(open_res.get("hp_multiplier") or "").strip()
    diff_label = open_res.get("difficulty_label", "Normal")
    inst_id = open_res.get("instance_id", "N/A")
    img_url = open_res.get("image_url", "")

    spec_lines: List[str] = []
    if hp_mult:
        hp_str = f"{hp_mult}x" if not hp_mult.endswith("x") else hp_mult
        spec_lines.append(f"• **HP Multiplier:** `{hp_str}`")
    if dt == "CD":
        spec_lines.append(f"• **Difficulty:** `{diff_label}`")
    spec_lines.append(f"• **Opened By:** {opened_by}")

    embed = discord.Embed(
        title=f"🔥 New {display} Dungeon Unleashed!",
        description=(
            f"⚔️ **[Enter the Dungeon]({enter_url})**\n\n"
            f"🩸 **Dungeon Specifications:**\n"
            + "\n".join(spec_lines)
        ),
        color=0xDC2626,
    )
    if img_url:
        embed.set_thumbnail(url=img_url)
    embed.set_footer(text=f"HAVOC • Agents of Chaos • Instance #{inst_id}")
    return embed


def build_combined_dungeon_open_embed(
    open_results: List[Dict[str, Any]],
    opened_by: str = "PyRo",
) -> discord.Embed:
    """Builds a single combined HAVOC Chaos embed when ALL Dungeons are opened together."""
    sections: List[str] = []
    thumb_url: Optional[str] = None
    inst_ids: List[str] = []

    for res in open_results:
        if not res.get("success"):
            continue
        dt = res.get("dungeon_type", "?")
        display = res.get("display_name", dt)
        enter_url = res.get("enter_url") or "https://demonicscans.org/guild_dungeon.php"
        hp_mult = res.get("hp_multiplier", "1")
        hp_str = f"{hp_mult}x" if not str(hp_mult).endswith("x") else str(hp_mult)
        diff_label = res.get("difficulty_label", "Normal")
        inst_id = str(res.get("instance_id", "N/A"))
        inst_ids.append(f"{dt} #{inst_id}")
        if thumb_url is None and res.get("image_url"):
            thumb_url = res.get("image_url")

        if dt == "CD":
            detail_line = f"• **HP Multiplier:** `{hp_str}` • **Difficulty:** `{diff_label}` • **Instance:** `#{inst_id}`"
        else:
            detail_line = f"• **HP Multiplier:** `{hp_str}` • **Instance:** `#{inst_id}`"

        sections.append(
            f"⚔️ **[{display} Dungeon ({dt})]({enter_url})**\n"
            f"{detail_line}"
        )

    embed = discord.Embed(
        title="🔥 All HAVOC Dungeons Unleashed!",
        description=(
            "\n\n".join(sections)
            + f"\n\n🩸 **Opened By:** {opened_by}"
        ),
        color=0xDC2626,
    )
    if thumb_url:
        embed.set_thumbnail(url=thumb_url)
    footer_ids = " | ".join(inst_ids) if inst_ids else "N/A"
    embed.set_footer(text=f"HAVOC • Agents of Chaos • {footer_ids}")
    return embed


def build_ffa_announcement_embed(
    status: DungeonFFAStatus,
    is_hourly_reminder: bool = False,
    is_test_mode: bool = False,
) -> Tuple[str, discord.Embed, Optional[discord.ui.View]]:
    """Generates the Discord announcement embed for FFA milestones (HAVOC Chaos theme, no redirect button)."""
    dt = status.dungeon_type
    dt_display = DUNGEON_METADATA.get(dt, {}).get("display_name", dt)
    role_ping = ""

    # Resolve Titles & Colors (HAVOC Chaos theme)
    if status.phase == "ND_MOBS":
        if is_hourly_reminder:
            title = "⚠️ ND Gribbs & Mobs Still Standing!"
            color = 0x991B1B
        else:
            title = "🔥 ND Gribbs are now FFA!"
            color = 0xDC2626
        section_title = "📍 Uncleared Locations & Remaining Mobs:"

    elif status.phase == "ND_BOSS":
        if is_hourly_reminder:
            title = "⚠️ NDB Still Alive!"
            color = 0x991B1B
        else:
            title = "💀 NDB is now FFA!"
            color = 0xDC2626
        section_title = "📍 Boss Target:"

    elif status.phase == "HD_MINIS":
        if is_hourly_reminder:
            title = "⚠️ HD MINIs Still Alive!"
            color = 0x991B1B
        else:
            title = "🔥 HD MINIs are now FFA!"
            color = 0xDC2626
        section_title = "📍 HD MINIs Status:"

    elif status.phase == "HD_BOSS":
        if is_hourly_reminder:
            title = "⚠️ HDB Still Alive!"
            color = 0x991B1B
        else:
            title = "💀 HDB is now FFA!"
            color = 0xDC2626
        section_title = "📍 Boss Target:"

    elif status.phase == "CD_PVE":
        if is_hourly_reminder:
            title = "⚠️ CD PvE Sections Still Uncleared!"
            color = 0x991B1B
        else:
            title = "⚡ CD PvE Sections are now FFA!"
            color = 0xDC2626
        section_title = "📍 CD PvE Nodes:"

    elif status.phase == "CD_BOSS":
        if is_hourly_reminder:
            title = "⚠️ CDB Still Alive!"
            color = 0x991B1B
        else:
            title = "⚡ CDB is now FFA!"
            color = 0xDC2626
        section_title = "📍 Boss Target:"
    else:
        title = f"🔥 {dt_display} Dungeon FFA Update"
        color = 0xDC2626
        section_title = "📍 Targets:"

    # Build target lines
    lines: List[str] = []
    if status.phase in ("HD_BOSS", "CD_BOSS", "ND_BOSS"):
        boss_state = "Defeated ✅" if status.boss_cleared else "Alive ⚔️"
        lines.append(f"• **[{status.boss_name}]({status.boss_url})** — {boss_state}")
        top_link = f"⚔️ **[Fight {status.boss_name}]({status.boss_url})**"
    else:
        for t in status.targets:
            lines.append(f"• **[{t.name}]({t.url})** — {t.status_text}")
        top_link = f"⚔️ **[Enter the Dungeon]({status.enter_url})**"

    targets_text = "\n".join(lines) if lines else "• All targets cleared!"

    embed = discord.Embed(
        title=title,
        description=(
            f"{top_link}\n\n"
            f"{section_title}\n"
            f"{targets_text}"
        ),
        color=color,
    )
    if status.image_url:
        embed.set_thumbnail(url=status.image_url)

    embed.set_footer(text=f"HAVOC • Agents of Chaos • Instance #{status.instance_id}")
    return role_ping, embed, None


def build_boss_spawned_embed(
    status: DungeonFFAStatus,
    is_test_mode: bool = False,
) -> Tuple[str, discord.Embed, Optional[discord.ui.View]]:
    """Generates the Boss Spawn alert when all preceding mobs/locations are cleared."""
    dt = status.dungeon_type
    role_ping = "<@&1426021708866912419>"

    b_name = status.boss_name
    if dt == "ND":
        b_name = "NDB"
    elif dt == "HD":
        b_name = "HDB"
    elif dt == "CD":
        b_name = "CDB"

    boss_title = f"🔥 {b_name} has Spawned!"
    description = f"⚔️ **[Fight {b_name}]({status.boss_url})**"

    embed = discord.Embed(
        title=boss_title,
        description=description,
        color=0xDC2626,
    )
    if status.image_url:
        embed.set_thumbnail(url=status.image_url)

    embed.set_footer(text=f"HAVOC • Agents of Chaos • Instance #{status.instance_id}")
    return role_ping, embed, None


# =====================================================================
# Daily FFA State Tracker
# =====================================================================

@dataclass
class DailyFFATrackerState:
    # ND
    nd_ffa_announced: bool = False
    nd_boss_spawn_announced: bool = False
    # HD
    hd_minis_ffa_announced: bool = False
    hd_boss_spawn_announced: bool = False
    hd_boss_ffa_announced: bool = False
    # CD
    cd_pve_ffa_announced: bool = False
    cd_pve_cleared: bool = False
    cd_boss_spawn_announced: bool = False
    cd_boss_ffa_announced: bool = False


_ffa_tracker = DailyFFATrackerState()


def get_ffa_tracker_state() -> DailyFFATrackerState:
    global _ffa_tracker
    return _ffa_tracker


def reset_ffa_tracker_state(db_path: Optional[str] = None) -> None:
    global _ffa_tracker
    _ffa_tracker = DailyFFATrackerState()
    if db_path:
        try:
            from database import get_db_connection
            with get_db_connection(db_path) as conn:
                cursor = conn.cursor()
                cursor.execute("DELETE FROM system_metadata WHERE key LIKE 'ffa_%_msg_id_%'")
                conn.commit()
        except Exception:
            pass


def is_ffa_flag_set(db_path: str, flag_name: str) -> bool:
    """Checks if an FFA event flag has been set in system_metadata for today's IST date."""
    now_ist = datetime.now(zoneinfo.ZoneInfo("Asia/Kolkata"))
    date_key = now_ist.strftime("%Y-%m-%d")
    full_key = f"ffa_flag_{date_key}_{flag_name}"
    try:
        from database import get_db_connection
        with get_db_connection(db_path) as conn:
            cursor = conn.cursor()
            cursor.execute("SELECT value FROM system_metadata WHERE key = ?", (full_key,))
            row = cursor.fetchone()
            if row and row["value"] == "1":
                return True
    except Exception:
        pass
    return getattr(_ffa_tracker, flag_name, False)


def set_ffa_flag(db_path: str, flag_name: str) -> None:
    """Marks an FFA event flag in system_metadata for today's IST date and memory."""
    setattr(_ffa_tracker, flag_name, True)
    now_ist = datetime.now(zoneinfo.ZoneInfo("Asia/Kolkata"))
    date_key = now_ist.strftime("%Y-%m-%d")
    full_key = f"ffa_flag_{date_key}_{flag_name}"
    try:
        from database import get_db_connection
        with get_db_connection(db_path) as conn:
            cursor = conn.cursor()
            cursor.execute(
                "INSERT OR REPLACE INTO system_metadata (key, value, updated_at) VALUES (?, '1', CURRENT_TIMESTAMP)",
                (full_key,),
            )
            conn.commit()
    except Exception:
        pass


def get_saved_ffa_msg_id(db_path: str, category: str, dungeon_type: str) -> Optional[int]:
    """Retrieves the tracked message ID for this category ('mob' or 'boss') and dungeon."""
    key = f"ffa_{category}_msg_id_{dungeon_type.upper()}"
    try:
        from database import get_db_connection
        with get_db_connection(db_path) as conn:
            cursor = conn.cursor()
            cursor.execute("SELECT value FROM system_metadata WHERE key = ?", (key,))
            row = cursor.fetchone()
            if row and row["value"]:
                return int(row["value"])
    except Exception:
        pass
    return None


def set_saved_ffa_msg_id(db_path: str, category: str, dungeon_type: str, message_id: Optional[int]) -> None:
    """Saves or clears the tracked message ID for this category ('mob' or 'boss') and dungeon."""
    key = f"ffa_{category}_msg_id_{dungeon_type.upper()}"
    try:
        from database import get_db_connection
        with get_db_connection(db_path) as conn:
            cursor = conn.cursor()
            if message_id is None:
                cursor.execute("DELETE FROM system_metadata WHERE key = ?", (key,))
            else:
                cursor.execute(
                    "INSERT OR REPLACE INTO system_metadata (key, value, updated_at) VALUES (?, ?, CURRENT_TIMESTAMP)",
                    (key, str(message_id)),
                )
            conn.commit()
    except Exception:
        pass


def delete_previous_ffa_msg(
    bot: Any,
    db_path: str,
    category: str,
    dungeon_type: str,
    logger: logging.Logger,
    channel_id: Optional[int] = None,
) -> None:
    """Deletes previous tracked FFA / reminder message for this category and clears the stored ID."""
    old_msg_id = get_saved_ffa_msg_id(db_path, category, dungeon_type)
    if not old_msg_id:
        return
    if channel_id is None:
        cfg = load_config()
        raw_cid = str(
            getattr(cfg.discord, "dungeon_channel_id", "")
            or getattr(cfg.discord, "applications_channel_id", "")
        ).strip()
        if not raw_cid.isdigit():
            set_saved_ffa_msg_id(db_path, category, dungeon_type, None)
            return
        channel_id = int(raw_cid)
    loop = getattr(bot, "loop", None) or getattr(bot, "event_loop", None)
    if bot and loop and hasattr(bot, "delete_channel_message"):
        import asyncio
        try:
            logger.info("🗑️ Deleting previous %s message (ID %s) for %s to keep channel clean...", category, old_msg_id, dungeon_type)
            fut = asyncio.run_coroutine_threadsafe(
                bot.delete_channel_message(channel_id, old_msg_id),
                loop,
            )
            fut.result(timeout=10)
        except Exception as exc:
            logger.warning("Error deleting previous %s message for %s (ID %s): %s", category, dungeon_type, old_msg_id, exc)
    set_saved_ffa_msg_id(db_path, category, dungeon_type, None)


def _dispatch_embed(
    bot: Any,
    ping: str,
    embed: Optional[discord.Embed],
    view: Optional[discord.ui.View],
    logger: logging.Logger,
    target_channel_id: Optional[int] = None,
    embeds: Optional[List[discord.Embed]] = None,
) -> Optional[discord.Message]:
    """Helper to dispatch announcements from scheduler thread to the Discord event loop."""
    loop = getattr(bot, "loop", None) or getattr(bot, "event_loop", None)
    if not bot or not loop:
        logger.warning("Cannot dispatch FFA announcement: bot reference or event loop is missing.")
        return None
    import asyncio
    fut = asyncio.run_coroutine_threadsafe(
        bot.dispatch_ffa_announcement(content=ping, embed=embed, view=view, target_channel_id=target_channel_id, embeds=embeds),
        loop,
    )
    try:
        return fut.result(timeout=15)
    except Exception as exc:
        logger.error("Error dispatching FFA announcement: %s", exc)
        return None


def run_nd_mobs_ffa_job(bot_ref: Any, db_path: str, logger: logging.Logger) -> None:
    """Triggered at 9:00 PM IST: Announces Normal Dungeon Mobs FFA."""
    logger.info("⏰ [9:00 PM IST] Triggering ND Mobs FFA Announcement...")
    try:
        cfg = load_config()
        with GuildSession(cfg, logger) as s:
            active_ids = get_active_dungeon_instance_ids(s, logger)
            nd_id = active_ids.get("ND")
            if not nd_id:
                logger.info("ℹ️ No active ND instance found for 9:00 PM FFA announcement.")
                return

            status = get_nd_ffa_status(s, nd_id, logger)
            set_ffa_flag(db_path, "nd_ffa_announced")
            if status.is_cleared:
                if not is_ffa_flag_set(db_path, "nd_boss_spawn_announced"):
                    delete_previous_ffa_msg(bot_ref, db_path, "mob", "ND", logger)
                    ping, embed, view = build_boss_spawned_embed(status)
                    _dispatch_embed(bot_ref, ping, embed, view, logger)
                    set_ffa_flag(db_path, "nd_boss_spawn_announced")
            else:
                delete_previous_ffa_msg(bot_ref, db_path, "mob", "ND", logger)
                ping, embed, view = build_ffa_announcement_embed(status, is_hourly_reminder=False)
                sent_msg = _dispatch_embed(bot_ref, ping, embed, view, logger)
                if sent_msg:
                    set_saved_ffa_msg_id(db_path, "mob", "ND", sent_msg.id)
    except Exception as err:
        logger.error("❌ Error in run_nd_mobs_ffa_job: %s", err)


def run_hd_minis_ffa_job(bot_ref: Any, db_path: str, logger: logging.Logger) -> None:
    """Triggered at 12:00 PM IST: Announces Hard Dungeon MINIs FFA."""
    logger.info("⏰ [12:00 PM IST] Triggering HD MINIs FFA Announcement...")
    try:
        cfg = load_config()
        with GuildSession(cfg, logger) as s:
            active_ids = get_active_dungeon_instance_ids(s, logger)
            hd_id = active_ids.get("HD")
            if not hd_id:
                logger.info("ℹ️ No active HD instance found for 12:00 PM FFA announcement.")
                return

            status = get_hd_minis_ffa_status(s, hd_id, logger)
            set_ffa_flag(db_path, "hd_minis_ffa_announced")
            if status.is_cleared:
                if not is_ffa_flag_set(db_path, "hd_boss_spawn_announced"):
                    delete_previous_ffa_msg(bot_ref, db_path, "mob", "HD", logger)
                    ping, embed, view = build_boss_spawned_embed(status)
                    _dispatch_embed(bot_ref, ping, embed, view, logger)
                    set_ffa_flag(db_path, "hd_boss_spawn_announced")
            else:
                delete_previous_ffa_msg(bot_ref, db_path, "mob", "HD", logger)
                ping, embed, view = build_ffa_announcement_embed(status, is_hourly_reminder=False)
                sent_msg = _dispatch_embed(bot_ref, ping, embed, view, logger)
                if sent_msg:
                    set_saved_ffa_msg_id(db_path, "mob", "HD", sent_msg.id)
    except Exception as err:
        logger.error("❌ Error in run_hd_minis_ffa_job: %s", err)


def run_hd_boss_ffa_job(bot_ref: Any, db_path: str, logger: logging.Logger) -> None:
    """Triggered at 10:00 PM IST: Announces Hard Dungeon Boss (HDB) FFA."""
    logger.info("⏰ [10:00 PM IST] Triggering HD Boss FFA Announcement...")
    try:
        cfg = load_config()
        with GuildSession(cfg, logger) as s:
            active_ids = get_active_dungeon_instance_ids(s, logger)
            hd_id = active_ids.get("HD")
            if not hd_id:
                logger.info("ℹ️ No active HD instance found for 10:00 PM FFA announcement.")
                return

            status = get_hd_boss_ffa_status(s, hd_id, logger)
            if not status.boss_spawned:
                logger.info("ℹ️ HDB (Khaal) has not spawned yet. Skipping HDB FFA ping.")
                return
            set_ffa_flag(db_path, "hd_boss_ffa_announced")
            if status.boss_cleared:
                logger.info("ℹ️ HD Boss is already cleared today. Skipping 10:00 PM FFA ping.")
                return

            delete_previous_ffa_msg(bot_ref, db_path, "boss", "HD", logger)
            ping, embed, view = build_ffa_announcement_embed(status, is_hourly_reminder=False)
            sent_msg = _dispatch_embed(bot_ref, ping, embed, view, logger)
            if sent_msg:
                set_saved_ffa_msg_id(db_path, "boss", "HD", sent_msg.id)
    except Exception as err:
        logger.error("❌ Error in run_hd_boss_ffa_job: %s", err)


def run_cd_pve_ffa_job(bot_ref: Any, db_path: str, logger: logging.Logger) -> None:
    """Triggered at 4:00 PM IST: Announces Cube Dungeon PvE Sections FFA."""
    logger.info("⏰ [4:00 PM IST] Triggering CD PvE Sections FFA Announcement...")
    try:
        cfg = load_config()
        with GuildSession(cfg, logger) as s:
            active_ids = get_active_dungeon_instance_ids(s, logger)
            cd_id = active_ids.get("CD")
            if not cd_id:
                logger.info("ℹ️ No active CD instance found for 4:00 PM FFA announcement.")
                return

            status = get_cd_pve_ffa_status(s, cd_id, logger)
            set_ffa_flag(db_path, "cd_pve_ffa_announced")
            if status.is_cleared:
                set_ffa_flag(db_path, "cd_pve_cleared")
                if status.boss_spawned and not is_ffa_flag_set(db_path, "cd_boss_spawn_announced"):
                    delete_previous_ffa_msg(bot_ref, db_path, "mob", "CD", logger)
                    ping, embed, view = build_boss_spawned_embed(status)
                    _dispatch_embed(bot_ref, ping, embed, view, logger)
                    set_ffa_flag(db_path, "cd_boss_spawn_announced")
            else:
                delete_previous_ffa_msg(bot_ref, db_path, "mob", "CD", logger)
                ping, embed, view = build_ffa_announcement_embed(status, is_hourly_reminder=False)
                sent_msg = _dispatch_embed(bot_ref, ping, embed, view, logger)
                if sent_msg:
                    set_saved_ffa_msg_id(db_path, "mob", "CD", sent_msg.id)
    except Exception as err:
        logger.error("❌ Error in run_cd_pve_ffa_job: %s", err)


def run_cd_boss_ffa_job(bot_ref: Any, db_path: str, logger: logging.Logger) -> None:
    """Triggered at 11:00 PM IST: Announces Cube Dungeon Boss (CDB) FFA."""
    logger.info("⏰ [11:00 PM IST] Triggering CD Boss FFA Announcement...")
    try:
        cfg = load_config()
        with GuildSession(cfg, logger) as s:
            active_ids = get_active_dungeon_instance_ids(s, logger)
            cd_id = active_ids.get("CD")
            if not cd_id:
                logger.info("ℹ️ No active CD instance found for 11:00 PM FFA announcement.")
                return

            status = get_cd_boss_ffa_status(s, cd_id, logger)
            if not status.boss_spawned:
                logger.info("ℹ️ CDB has not spawned yet. Skipping CDB FFA ping.")
                return
            set_ffa_flag(db_path, "cd_boss_ffa_announced")
            if status.boss_cleared:
                logger.info("ℹ️ CD Boss is already cleared today. Skipping 11:00 PM FFA ping.")
                return

            delete_previous_ffa_msg(bot_ref, db_path, "boss", "CD", logger)
            ping, embed, view = build_ffa_announcement_embed(status, is_hourly_reminder=False)
            sent_msg = _dispatch_embed(bot_ref, ping, embed, view, logger)
            if sent_msg:
                set_saved_ffa_msg_id(db_path, "boss", "CD", sent_msg.id)
    except Exception as err:
        logger.error("❌ Error in run_cd_boss_ffa_job: %s", err)


def run_dungeon_ffa_hourly_monitor_job(bot_ref: Any, db_path: str, logger: logging.Logger) -> None:
    """Monitors uncleared dungeons every 60 minutes and dispatches re-pings or boss spawn alerts."""
    now_ist = datetime.now(zoneinfo.ZoneInfo("Asia/Kolkata"))
    hour = now_ist.hour
    logger.info("⏰ [Hourly FFA Monitor] Checking dungeon states at %02d:%02d IST...", hour, now_ist.minute)
    reminders_enabled = is_system_feature_enabled(db_path, FEATURE_DUNGEON_HOURLY_PINGS, default=True)
    if not reminders_enabled:
        logger.info("ℹ️ [Hourly FFA Monitor] Dungeon hourly reminder pings are currently toggled OFF.")

    try:
        cfg = load_config()
        with GuildSession(cfg, logger) as s:
            active_ids = get_active_dungeon_instance_ids(s, logger)

            # 1. Normal Dungeon (ND): between 9:00 PM and midnight (21:00 - 23:59)
            # Mobs FFA announced at 21:00; reminders start at 22:00 (after 1 hour has passed)
            if hour >= 21 and active_ids.get("ND"):
                nd_id = active_ids["ND"]
                if not is_ffa_flag_set(db_path, "nd_boss_spawn_announced"):
                    status = get_nd_ffa_status(s, nd_id, logger)
                    if status.is_cleared:
                        logger.info("🔥 ND all location mobs cleared! Announcing NDB spawn...")
                        delete_previous_ffa_msg(bot_ref, db_path, "mob", "ND", logger)
                        ping, embed, view = build_boss_spawned_embed(status)
                        _dispatch_embed(bot_ref, ping, embed, view, logger)
                        set_ffa_flag(db_path, "nd_boss_spawn_announced")
                    elif hour >= 22:
                        if not reminders_enabled:
                            logger.info("ℹ️ [Hourly FFA Monitor] ND mobs hourly reminder ping skipped (feature toggled OFF).")
                        else:
                            logger.info("⚠️ ND mobs still remaining! Sending hourly reminder...")
                            delete_previous_ffa_msg(bot_ref, db_path, "mob", "ND", logger)
                            ping, embed, view = build_ffa_announcement_embed(status, is_hourly_reminder=True)
                            sent_msg = _dispatch_embed(bot_ref, ping, embed, view, logger)
                            if sent_msg:
                                set_saved_ffa_msg_id(db_path, "mob", "ND", sent_msg.id)

            # 2. Hard Dungeon (HD) MINIs: between 12:00 PM and 10:00 PM (12:00 - 22:00)
            # MINIs FFA announced at 12:00; reminders start at 13:00 (after 1 hour has passed)
            if 12 <= hour < 22 and active_ids.get("HD"):
                hd_id = active_ids["HD"]
                if not is_ffa_flag_set(db_path, "hd_boss_spawn_announced"):
                    status = get_hd_minis_ffa_status(s, hd_id, logger)
                    if status.is_cleared:
                        logger.info("🔥 HD all 4 MINIs cleared! Announcing HDB spawn...")
                        delete_previous_ffa_msg(bot_ref, db_path, "mob", "HD", logger)
                        ping, embed, view = build_boss_spawned_embed(status)
                        _dispatch_embed(bot_ref, ping, embed, view, logger)
                        set_ffa_flag(db_path, "hd_boss_spawn_announced")
                    elif hour >= 13:
                        if not reminders_enabled:
                            logger.info("ℹ️ [Hourly FFA Monitor] HD MINIs hourly reminder ping skipped (feature toggled OFF).")
                        else:
                            logger.info("⚠️ HD MINIs still alive! Sending hourly reminder...")
                            delete_previous_ffa_msg(bot_ref, db_path, "mob", "HD", logger)
                            ping, embed, view = build_ffa_announcement_embed(status, is_hourly_reminder=True)
                            sent_msg = _dispatch_embed(bot_ref, ping, embed, view, logger)
                            if sent_msg:
                                set_saved_ffa_msg_id(db_path, "mob", "HD", sent_msg.id)

            # 3. Hard Dungeon (HD) Boss: between 10:00 PM and midnight (22:00 - 23:59)
            # Boss FFA announced at 22:00; reminders start at 23:00 (after 1 hour has passed)
            if hour >= 22 and active_ids.get("HD"):
                hd_id = active_ids["HD"]
                status = get_hd_boss_ffa_status(s, hd_id, logger)
                if not status.boss_cleared and hour >= 23:
                    if not reminders_enabled:
                        logger.info("ℹ️ [Hourly FFA Monitor] HDB hourly reminder ping skipped (feature toggled OFF).")
                    else:
                        logger.info("⚠️ HDB still alive after 10 PM! Sending hourly reminder...")
                        delete_previous_ffa_msg(bot_ref, db_path, "boss", "HD", logger)
                        ping, embed, view = build_ffa_announcement_embed(status, is_hourly_reminder=True)
                        sent_msg = _dispatch_embed(bot_ref, ping, embed, view, logger)
                        if sent_msg:
                            set_saved_ffa_msg_id(db_path, "boss", "HD", sent_msg.id)

            # 4. Cube Dungeon (CD) PvE: between 4:00 PM and 11:00 PM (16:00 - 23:00)
            # PvE FFA announced at 16:00; reminders start at 17:00 (after 1 hour has passed)
            if 16 <= hour < 23 and active_ids.get("CD"):
                cd_id = active_ids["CD"]
                if not is_ffa_flag_set(db_path, "cd_pve_cleared"):
                    status = get_cd_pve_ffa_status(s, cd_id, logger)
                    if status.is_cleared:
                        logger.info("🔥 CD PvE sections cleared! Enabling 30m Boss Node monitor...")
                        set_ffa_flag(db_path, "cd_pve_cleared")
                        if status.boss_spawned and not is_ffa_flag_set(db_path, "cd_boss_spawn_announced"):
                            delete_previous_ffa_msg(bot_ref, db_path, "mob", "CD", logger)
                            ping, embed, view = build_boss_spawned_embed(status)
                            _dispatch_embed(bot_ref, ping, embed, view, logger)
                            set_ffa_flag(db_path, "cd_boss_spawn_announced")
                    elif hour >= 17:
                        if not reminders_enabled:
                            logger.info("ℹ️ [Hourly FFA Monitor] CD PvE hourly reminder ping skipped (feature toggled OFF).")
                        else:
                            logger.info("⚠️ CD PvE nodes still uncleared! Sending hourly reminder...")
                            delete_previous_ffa_msg(bot_ref, db_path, "mob", "CD", logger)
                            ping, embed, view = build_ffa_announcement_embed(status, is_hourly_reminder=True)
                            sent_msg = _dispatch_embed(bot_ref, ping, embed, view, logger)
                            if sent_msg:
                                set_saved_ffa_msg_id(db_path, "mob", "CD", sent_msg.id)

            # 5. Cube Dungeon (CD) Boss: after 11:00 PM (23:00 onwards)
            # Boss FFA announced at 23:00; midnight (24:00) is reset, so no pre-midnight reminder
            if hour >= 23 and active_ids.get("CD"):
                cd_id = active_ids["CD"]
                status = get_cd_boss_ffa_status(s, cd_id, logger)
                if not status.boss_cleared and hour >= 24:
                    if not reminders_enabled:
                        logger.info("ℹ️ [Hourly FFA Monitor] CDB hourly reminder ping skipped (feature toggled OFF).")
                    else:
                        logger.info("⚠️ CDB still alive! Sending hourly reminder...")
                        delete_previous_ffa_msg(bot_ref, db_path, "boss", "CD", logger)
                        ping, embed, view = build_ffa_announcement_embed(status, is_hourly_reminder=True)
                        sent_msg = _dispatch_embed(bot_ref, ping, embed, view, logger)
                        if sent_msg:
                            set_saved_ffa_msg_id(db_path, "boss", "CD", sent_msg.id)

    except Exception as err:
        logger.error("❌ Error in run_dungeon_ffa_hourly_monitor_job: %s", err)


def run_cd_boss_spawn_30m_monitor_job(bot_ref: Any, db_path: str, logger: logging.Logger) -> None:
    """Checks every 30 minutes if CD Node 14 (Boss) has unlocked after PvE was cleared."""
    if not is_ffa_flag_set(db_path, "cd_pve_cleared") or is_ffa_flag_set(db_path, "cd_boss_spawn_announced"):
        return

    logger.info("⏰ [30m CD Boss Monitor] Checking if Node 14 (CDB) has unlocked...")
    try:
        from crawler.pipeline import get_currently_open_dungeon_instances
        from database import get_system_metadata_value, set_system_metadata_value

        cfg = load_config()
        with GuildSession(cfg, logger) as s:
            open_ids = get_currently_open_dungeon_instances(s, logger)
            cd_id = open_ids.get("CD", "").strip()
            if not cd_id or get_system_metadata_value(db_path, "boss_spawn_pinged_CD") == cd_id:
                return

            status = get_cd_boss_ffa_status(s, cd_id, logger)
            if status.boss_spawned and not status.boss_cleared:
                logger.info("🔥 CD Node 14 has unlocked! Announcing CDB spawn...")
                delete_previous_ffa_msg(bot_ref, db_path, "mob", "CD", logger)
                ping, embed, view = build_boss_spawned_embed(status)
                _dispatch_embed(bot_ref, ping, embed, view, logger)
                set_ffa_flag(db_path, "cd_boss_spawn_announced")
                set_system_metadata_value(db_path, "boss_spawn_pinged_CD", cd_id)
    except Exception as err:
        logger.error("❌ Error in run_cd_boss_spawn_30m_monitor_job: %s", err)


def run_boss_spawn_10m_monitor_job(bot_ref: Any, db_path: str, logger: logging.Logger) -> None:
    """10-minute monitor checking for HDB and CDB spawns on currently open instances only."""
    try:
        from crawler.pipeline import get_currently_open_dungeon_instances
        from database import get_system_metadata_value, set_system_metadata_value

        cfg = load_config()
        with GuildSession(cfg, logger) as s:
            open_ids = get_currently_open_dungeon_instances(s, logger)
            if not open_ids:
                return

            hd_id = open_ids.get("HD", "").strip()
            if (
                hd_id
                and not is_ffa_flag_set(db_path, "hd_boss_spawn_announced")
                and get_system_metadata_value(db_path, "boss_spawn_pinged_HD") != hd_id
            ):
                hd_status = get_hd_minis_ffa_status(s, hd_id, logger)
                if hd_status.is_cleared and not hd_status.boss_cleared:
                    logger.info("🔥 HD Minis cleared! Announcing HDB spawn...")
                    delete_previous_ffa_msg(bot_ref, db_path, "mob", "HD", logger)
                    ping, embed, view = build_boss_spawned_embed(hd_status)
                    _dispatch_embed(bot_ref, ping, embed, view, logger)
                    set_ffa_flag(db_path, "hd_boss_spawn_announced")
                    set_system_metadata_value(db_path, "boss_spawn_pinged_HD", hd_id)

            cd_id = open_ids.get("CD", "").strip()
            if (
                cd_id
                and not is_ffa_flag_set(db_path, "cd_boss_spawn_announced")
                and get_system_metadata_value(db_path, "boss_spawn_pinged_CD") != cd_id
            ):
                cd_status = get_cd_boss_ffa_status(s, cd_id, logger)
                if cd_status.boss_spawned and not cd_status.boss_cleared:
                    logger.info("🔥 CD Node 14 unlocked! Announcing CDB spawn...")
                    delete_previous_ffa_msg(bot_ref, db_path, "mob", "CD", logger)
                    ping, embed, view = build_boss_spawned_embed(cd_status)
                    _dispatch_embed(bot_ref, ping, embed, view, logger)
                    set_ffa_flag(db_path, "cd_boss_spawn_announced")
                    set_system_metadata_value(db_path, "boss_spawn_pinged_CD", cd_id)
    except Exception as err:
        logger.error("❌ Error in run_boss_spawn_10m_monitor_job: %s", err)


def run_dungeon_open_2m_monitor_job(bot_ref: Any, db_path: str, logger: logging.Logger) -> None:
    """Checks every 2 minutes from today's scheduled open time and auto-pings newly opened dungeons."""
    try:
        from crawler.pipeline import (
            CD_DIFFICULTY_LABELS,
            DUNGEON_METADATA,
            deduce_dungeon_hp_multiplier,
            get_currently_open_dungeon_instances,
        )
        from database import get_system_metadata_value, set_system_metadata_value
        from scheduler.daily_reset import WEEKLY_OPEN_SCHEDULE_IST

        now_ist = datetime.now(zoneinfo.ZoneInfo("Asia/Kolkata"))
        open_h, open_m = WEEKLY_OPEN_SCHEDULE_IST.get(now_ist.weekday(), (10, 0))
        scheduled_open = now_ist.replace(hour=open_h, minute=open_m, second=0, microsecond=0)
        if now_ist < scheduled_open:
            return

        allowed_dts = ["ND"] if now_ist.weekday() == 6 else ["ND", "HD", "CD"]
        newly_opened: List[Dict[str, Any]] = []

        cfg = load_config()
        with GuildSession(cfg, logger) as s:
            open_ids = get_currently_open_dungeon_instances(s, logger)
            if not open_ids:
                return

            for dt in allowed_dts:
                inst_id = open_ids.get(dt, "").strip()
                if not inst_id:
                    continue
                prev_id = get_system_metadata_value(db_path, f"auto_open_pinged_{dt}")
                if prev_id == inst_id:
                    continue
                meta = DUNGEON_METADATA[dt]
                diff = meta["default_diff"]
                deduced_hp = deduce_dungeon_hp_multiplier(s, dt, inst_id, logger)
                newly_opened.append(
                    {
                        "success": True,
                        "instance_id": inst_id,
                        "dungeon_type": dt,
                        "display_name": meta["display_name"],
                        "dungeon_name": meta["name"],
                        "enter_url": f"https://demonicscans.org/guild_dungeon_enter.php?id={inst_id}",
                        "image_url": meta["image_url"],
                        "role_id": meta["role_id"],
                        "hp_multiplier": deduced_hp,
                        "difficulty_tier": diff,
                        "difficulty_label": CD_DIFFICULTY_LABELS.get(diff, f"Tier {diff}"),
                    }
                )

        if not newly_opened:
            return

        open_embeds = [
            build_dungeon_open_embed(item, opened_by="Auto-Detected In-Game")
            for item in newly_opened
        ]
        ping = "<@&1426021708866912419>"
        sent = _dispatch_embed(bot_ref, ping, None, None, logger, embeds=open_embeds)
        if sent:
            for item in newly_opened:
                set_system_metadata_value(db_path, f"auto_open_pinged_{item['dungeon_type']}", item["instance_id"])
            logger.info("📢 Auto-pinged opened dungeon(s): %s", [i["dungeon_type"] for i in newly_opened])
    except Exception as err:
        logger.error("❌ Error in run_dungeon_open_2m_monitor_job: %s", err)

