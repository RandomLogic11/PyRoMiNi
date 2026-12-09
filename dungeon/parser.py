"""Pure HTML Parsers for DemonicScans.org Guild Dungeon pages.

Enforces Rule 4 ("Parsers are pure functions"):
- Parsers accept raw HTML strings (or soup objects).
- Parsers NEVER execute network requests or import HTTP client libraries.
"""

import re
from typing import Any

from bs4 import BeautifulSoup, NavigableString

from dungeon.models import GuildMemberRecord, PlayerDamageRecord


def parse_instance_locations(html: str) -> list[str]:

    """Parse location URLs from a Guild Dungeon Instance page (guild_dungeon_instance.php).

    CSS Selector logic:
        a.pin[href*="guild_dungeon_location.php"]

    Args:

        html: Raw HTML content of the dungeon instance page.

    Returns:

        List of location URL relative or absolute strings.
    """
    soup = BeautifulSoup(html, "html.parser")
    pins = soup.select('a.pin[href*="guild_dungeon_location.php"]')
    location_urls: list[str] = []

    for pin in pins:
        href = pin.get("href")
        if isinstance(href, str) and href.strip():
            location_urls.append(href.strip())

    return location_urls


def parse_location_mobs(html: str) -> list[dict[str, Any]]:
    """Parse mob cards from a Guild Dungeon Location page (guild_dungeon_location.php).

    CSS Selector logic:
        - Mob Container: .mon
        - Mob Name: div[style*="font-weight:700"] (Extract direct text node)
        - Battle Link: a.btn[href*="battle.php"]
        - Mob ID (dgmid): Regex match `dgmid=(\\d+)`

    Args:

        html: Raw HTML content of the location page.

    Returns:

        List of dictionaries with keys: 'mob_name', 'mob_id', 'battle_url'.
    """
    soup = BeautifulSoup(html, "html.parser")
    mon_divs = soup.select(".mon")
    mobs: list[dict[str, Any]] = []

    for mon in mon_divs:
        # Extract mob name container
        name_container = mon.select_one('div[style*="font-weight:700"]')
        mob_name = "Unknown Mob"

        if name_container:
            # Extract direct text nodes, ignoring child tag texts if present
            text_nodes = [
                child.strip()
                for child in name_container.children
                if isinstance(child, NavigableString) and child.strip()
            ]
            if text_nodes:
                mob_name = text_nodes[0]
            else:
                # Fallback to get_text if direct text node isn't isolated
                mob_name = name_container.get_text(strip=True)

        # Extract battle button link
        battle_link = mon.select_one('a.btn[href*="battle.php"]') or mon.select_one('a[href*="battle.php"]')
        if not battle_link:
            continue

        href = battle_link.get("href")
        if not isinstance(href, str) or not href.strip():
            continue

        # Extract dgmid via regex
        dgmid_match = re.search(r"dgmid=(\d+)", href)
        dgmid = dgmid_match.group(1) if dgmid_match else ""

        # Extract max_hp and dead status from mon card if present
        mon_text = mon.get_text()
        max_hp = 0
        is_dead = False
        hp_match = re.search(r"([\d,]+)\s*/\s*([\d,]+)\s*HP", mon_text)
        if hp_match:
            cur_hp_val = int(hp_match.group(1).replace(",", ""))
            max_hp = int(hp_match.group(2).replace(",", ""))
            if cur_hp_val <= 0:
                is_dead = True
        elif "hp:" in mon_text.lower():
            hp_single = re.search(r"HP:\s*([\d,]+)", mon_text, flags=re.I)
            if hp_single:
                max_hp = int(hp_single.group(1).replace(",", ""))

        if "dead" in mon_text.lower():
            is_dead = True

        mobs.append(
            {
                "mob_name": mob_name,
                "mob_id": dgmid,
                "battle_url": href.strip(),
                "max_hp": max_hp,
                "is_dead": is_dead,
            }
        )

    return mobs


def parse_battle_leaderboard(html: str) -> list[PlayerDamageRecord]:
    """Parse player damage records from a Battle Leaderboard page (battle.php?dgmid=...).

    CSS Selector logic:
        - Row Container: .lb-row
        - Player Link: .lb-name a
        - Damage Text: .lb-dmg (Strips all non-digit characters)

    Args:

        html: Raw HTML content of the battle leaderboard page.

    Returns:

        List of PlayerDamageRecord dataclasses (filters out damage <= 0).
    """
    soup = BeautifulSoup(html, "html.parser")
    rows = soup.select(".lb-row")
    records: list[PlayerDamageRecord] = []

    for row in rows:
        link = row.select_one(".lb-name a")
        if not link:
            continue

        player_name = link.get_text(strip=True)
        if not player_name:
            continue

        dmg_span = row.select_one(".lb-dmg")
        if not dmg_span:
            continue

        # Clean digits from damage string (e.g. "1,250,000 pts" -> 1250000)
        raw_dmg_text = dmg_span.get_text()
        digits_only = re.sub(r"[^\d]", "", raw_dmg_text)

        try:
            damage = int(digits_only) if digits_only else 0
        except ValueError:
            damage = 0

        if damage > 0:
            records.append(PlayerDamageRecord(player_name=player_name, damage=damage))

    return records


def parse_battle_details(html: str) -> dict[str, Any]:
    """Parse complete battle details from a Battle page (battle.php?dgmid=...).

    Extracts:
        - player_damages: list[PlayerDamageRecord]
        - cur_hp: int
        - max_hp: int
        - is_dead: bool
        - killer_name: str (player who delivered the final blow on dead mob)
    """
    records = parse_battle_leaderboard(html)
    soup = BeautifulSoup(html, "html.parser")

    max_hp = 0
    cur_hp = 0
    is_dead = False

    hp_elem = soup.select_one(".hp-text")
    if hp_elem:
        m = re.search(r"([\d,]+)\s*/\s*([\d,]+)\s*HP", hp_elem.get_text())
        if m:
            cur_hp = int(m.group(1).replace(",", ""))
            max_hp = int(m.group(2).replace(",", ""))
            if cur_hp <= 0:
                is_dead = True

    if "Monster has been slain" in html or "slain!" in html.lower():
        is_dead = True

    killer_name = ""
    log_panel = soup.select_one(".log-panel")
    if log_panel and is_dead:
        raw = str(log_panel)
        entries = raw.split("⚔️")
        if len(entries) > 1:
            first_entry = BeautifulSoup(entries[1], "html.parser")
            a_tag = first_entry.select_one("a")
            if a_tag:
                killer_name = a_tag.get_text(strip=True)

    if is_dead and not killer_name and len(records) == 1:
        killer_name = records[0].player_name

    return {
        "player_damages": records,
        "cur_hp": cur_hp,
        "max_hp": max_hp,
        "is_dead": is_dead,
        "killer_name": killer_name,
    }


def parse_guild_members(html: str) -> list[GuildMemberRecord]:
    """Parse member roster records from Guild Members page (guild_members.php).

    CSS Selector logic:
        - Player Link: a[href*="player.php"]
        - Extract pid via regex match pid=(\\d+) or id=(\\d+)
        - Strips trailing '(you)' from player names if present.
        - Table row cells for role, login, level, class.

    Args:

        html: Raw HTML content of the guild members page.

    Returns:

        List of GuildMemberRecord dataclass objects.
    """
    soup = BeautifulSoup(html, "html.parser")
    members: list[GuildMemberRecord] = []

    # Dynamically discover column indices from table headers (<th>) if available
    role_idx = None
    level_idx = None
    class_idx = None
    login_idx = None

    table = None
    for tbl in soup.select("table"):
        if tbl.select('a[href*="player.php"]'):
            table = tbl
            break

    player_links = table.select('a[href*="player.php"]') if table else soup.select('a[href*="player.php"]')
    if not player_links:
        return []

    if table:
        for header_tr in table.find_all("tr"):
            th_cells = header_tr.find_all(["th", "td"])
            th_texts = [c.get_text(strip=True).lower() for c in th_cells]
            if any("level" in t or "lvl" in t or "class" in t for t in th_texts):
                for idx, t in enumerate(th_texts):
                    if ("role" in t or "rank" in t) and role_idx is None:
                        role_idx = idx
                    elif ("level" in t or "lvl" in t) and level_idx is None:
                        level_idx = idx
                    elif ("class" in t or "job" in t or "spec" in t) and class_idx is None:
                        class_idx = idx
                    elif ("login" in t or "seen" in t or "active" in t) and login_idx is None:
                        login_idx = idx
                break

    KNOWN_CLASSES = {
        "warrior", "berserker", "paladin",
        "cleric", "saint", "inquisitor",
        "hunter", "archer", "assassin",
        "mage", "grand mage", "mage knight",
    }
    KNOWN_ROLES = {"leader", "vice", "elder", "officer", "member", "recruit"}

    for link in player_links:
        href = link.get("href", "")
        pid_match = re.search(r"[?&](?:pid|id)=(\d+)", str(href))
        if not pid_match:
            continue

        pid = pid_match.group(1)
        raw_name = link.get_text(strip=True)
        clean_name = re.sub(r"\s*\(you\)$", "", raw_name, flags=re.IGNORECASE).strip()

        tr = link.find_parent("tr")
        if table is not None and tr is None:
            continue
        role = "Member"
        level = 0
        player_class = "Unknown"
        last_login = ""
        avatar_url = ""

        if tr:
            img = tr.find("img")
            if img and img.get("src"):
                src = str(img.get("src")).strip()
                if src.startswith("http://") or src.startswith("https://"):
                    avatar_url = src
                elif src:
                    avatar_url = f"https://demonicscans.org/{src.lstrip('/')}"

            cells = tr.find_all("td")
            if cells:
                # 1. Use discovered header indices if available
                if role_idx is not None and role_idx < len(cells):
                    r_text = cells[role_idx].get_text(strip=True)
                    if r_text:
                        role = r_text
                if login_idx is not None and login_idx < len(cells):
                    l_text = cells[login_idx].get_text(strip=True)
                    if l_text:
                        last_login = l_text
                if level_idx is not None and level_idx < len(cells):
                    lvl_str = re.sub(r"[^\d]", "", cells[level_idx].get_text())
                    if lvl_str:
                        level = int(lvl_str)
                if class_idx is not None and class_idx < len(cells):
                    c_text = cells[class_idx].get_text(strip=True)
                    if c_text:
                        player_class = c_text

                # 2. Heuristic cell inspection for class if undetermined
                if not player_class or player_class == "Unknown":
                    for c in cells:
                        ct = c.get_text(strip=True)
                        if ct.lower() in KNOWN_CLASSES:
                            player_class = ct.title()
                            break

                # 3. Heuristic cell inspection for level if undetermined
                if level == 0:
                    for c in cells:
                        ct = c.get_text(strip=True)
                        # Skip cells with dates, colons, class names, or names
                        if "-" in ct or ":" in ct or ct.lower() in KNOWN_CLASSES or ct.lower() in KNOWN_ROLES:
                            continue
                        num_str = re.sub(r"[^\d]", "", ct)
                        if num_str and num_str.isdigit():
                            val = int(num_str)
                            if 1 <= val <= 300_000 and str(val) != pid:
                                level = val
                                break

                # 4. Fallback to fixed 7-cell table layout if still needed
                if len(cells) >= 7:
                    if role == "Member" and cells[1].get_text(strip=True):
                        role = cells[1].get_text(strip=True)
                    if not last_login and cells[4].get_text(strip=True):
                        last_login = cells[4].get_text(strip=True)
                    if level == 0:
                        lvl_str = re.sub(r"[^\d]", "", cells[5].get_text())
                        if lvl_str:
                            level = int(lvl_str)
                    if player_class == "Unknown":
                        player_class = cells[6].get_text(strip=True) or "Unknown"

        members.append(
            GuildMemberRecord(
                pid=pid,
                player_name=clean_name,
                role=role,
                level=level,
                player_class=player_class,
                last_login=last_login,
                avatar_url=avatar_url,
            )
        )

    return members

