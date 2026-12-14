"""Channel-based Discord <-> In-game PID linking sync and unlinked report embeds for PyRo."""

import logging
import re
from typing import Any, Dict, List, Set, Tuple

import discord

from core.config import Config
from database import get_db_connection

PLAYER_LINK_RE = re.compile(
    r"(?:demonicscans\.org|veyragame\.com)/player\.php\?(?:[^&\s]*&)*pid=(\d+)",
    re.IGNORECASE,
)
DELETED_USER_ID = "456226577798135808"


async def sync_links_from_channel(
    bot: Any,
    config: Config,
    logger: logging.Logger,
) -> Dict[str, int]:
    """Scans the configured linking channel and links unambiguous self-posted PIDs to Discord IDs."""
    channel_id_str = str(getattr(config.discord, "linking_channel_id", "")).strip()
    stats = {"messages_scanned": 0, "linked": 0, "skipped_ambiguous": 0, "ignored_proxy": 0}
    if not channel_id_str.isdigit():
        return stats

    channel = bot.get_channel(int(channel_id_str))
    if not channel:
        try:
            channel = await bot.fetch_channel(int(channel_id_str))
        except Exception as exc:
            logger.warning("Could not access linking channel %s: %s", channel_id_str, exc)
            return stats

    with get_db_connection(config.database.db_path) as conn:
        cur = conn.cursor()
        cur.execute("SELECT pid FROM players WHERE in_guild = 1 AND pid IS NOT NULL AND TRIM(pid) != '';")
        guild_pids: Set[str] = {str(r["pid"]).strip() for r in cur.fetchall()}

    author_to_pids: Dict[str, Set[str]] = {}
    pid_to_authors: Dict[str, Set[str]] = {}

    async for msg in channel.history(limit=None, oldest_first=True):
        stats["messages_scanned"] += 1
        if getattr(msg.author, "bot", False):
            continue
        author_id = str(msg.author.id)
        if author_id == DELETED_USER_ID:
            stats["ignored_proxy"] += 1
            continue

        pids = PLAYER_LINK_RE.findall(msg.content or "")
        if not pids:
            continue

        unique_msg_pids = set(pids)
        other_mentions = [u for u in getattr(msg, "mentions", []) if str(u.id) != author_id]
        if msg.reference is not None or other_mentions or len(unique_msg_pids) != 1:
            stats["ignored_proxy"] += 1
            continue

        pid = next(iter(unique_msg_pids))
        if pid not in guild_pids:
            continue

        author_to_pids.setdefault(author_id, set()).add(pid)
        pid_to_authors.setdefault(pid, set()).add(author_id)

    with get_db_connection(config.database.db_path) as conn:
        cur = conn.cursor()
        for author_id, pids in author_to_pids.items():
            if len(pids) != 1:
                stats["skipped_ambiguous"] += 1
                continue
            pid = next(iter(pids))
            if len(pid_to_authors.get(pid, set())) != 1:
                stats["skipped_ambiguous"] += 1
                continue

            cur.execute(
                "SELECT id, discord_id FROM players WHERE pid = ? AND in_guild = 1 LIMIT 1;",
                (pid,),
            )
            row = cur.fetchone()
            if not row:
                continue
            cur.execute(
                "SELECT id FROM players WHERE discord_id = ? AND pid != ?;",
                (author_id, pid),
            )
            if cur.fetchone():
                stats["skipped_ambiguous"] += 1
                continue
            if not row["discord_id"]:
                cur.execute("UPDATE players SET discord_id = ? WHERE id = ?;", (author_id, row["id"]))
                stats["linked"] += 1
        conn.commit()

    logger.info(
        "🔗 Channel link sync complete: scanned=%d, newly_linked=%d, ignored_proxy=%d, skipped_ambiguous=%d",
        stats["messages_scanned"],
        stats["linked"],
        stats["ignored_proxy"],
        stats["skipped_ambiguous"],
    )
    return stats


def build_unlinked_members_embeds(db_path: str) -> List[discord.Embed]:
    """Builds embed(s) listing all current in-guild members without a linked Discord ID."""
    with get_db_connection(db_path) as conn:
        cur = conn.cursor()
        cur.execute(
            """
            SELECT pid, player_name, role, level, player_class
            FROM players
            WHERE in_guild = 1 AND (discord_id IS NULL OR TRIM(discord_id) = '')
            ORDER BY level DESC, player_name ASC;
            """
        )
        unlinked = [dict(r) for r in cur.fetchall()]
        cur.execute("SELECT COUNT(*) AS total FROM players WHERE in_guild = 1;")
        total_guild = int(cur.fetchone()["total"])

    linked_count = total_guild - len(unlinked)

    if not unlinked:
        embed = discord.Embed(
            title="✅ Guild Member Linking Status",
            description=f"All **{total_guild}** in-game HAVOC members are linked to a Discord account!",
            color=discord.Color.green(),
        )
        embed.set_footer(text="HAVOC • PyRo Linking Tracker")
        return [embed]

    lines: List[str] = []
    for idx, m in enumerate(unlinked, start=1):
        pid = m.get("pid") or "N/A"
        name = m.get("player_name") or "Unknown"
        lvl = m.get("level") or 0
        pclass = m.get("player_class") or "Unknown"
        lines.append(
            f"`{idx:>3}.` [**{name}**](https://demonicscans.org/player.php?pid={pid}) "
            f"— PID `{pid}` • Lv `{lvl}` • {pclass}"
        )

    chunks: List[List[str]] = []
    current_chunk: List[str] = []
    current_len = 0
    for line in lines:
        if current_chunk and (current_len + len(line) + 1 > 3600 or len(current_chunk) >= 35):
            chunks.append(current_chunk)
            current_chunk = [line]
            current_len = len(line)
        else:
            current_chunk.append(line)
            current_len += len(line) + 1
    if current_chunk:
        chunks.append(current_chunk)

    embeds: List[discord.Embed] = []
    total_pages = len(chunks)
    for page_idx, chunk in enumerate(chunks, start=1):
        title = (
            f"⚠️ Unlinked In-Game Members ({len(unlinked)} / {total_guild})"
            if total_pages == 1
            else f"⚠️ Unlinked In-Game Members ({len(unlinked)} / {total_guild}) — Page {page_idx}/{total_pages}"
        )
        header = (
            f"Linked: **{linked_count}** | Unlinked: **{len(unlinked)}**\n"
            f"Use `/link` to link remaining members.\n\n"
            if page_idx == 1
            else ""
        )
        embed = discord.Embed(
            title=title,
            description=header + "\n".join(chunk),
            color=0xDC2626,
        )
        embed.set_footer(text="HAVOC • Agents of Chaos • Linking Tracker")
        embeds.append(embed)

    return embeds


def _fetch_roster_link_groups(db_path: str) -> Tuple[List[Dict[str, Any]], List[Dict[str, Any]]]:
    """Returns (linked_players, unlinked_players) for current in-guild members."""
    with get_db_connection(db_path) as conn:
        cur = conn.cursor()
        cur.execute(
            """
            SELECT pid, player_name, level, player_class, discord_id
            FROM players
            WHERE in_guild = 1
            ORDER BY level DESC, player_name ASC;
            """
        )
        rows = [dict(r) for r in cur.fetchall()]

    linked: List[Dict[str, Any]] = []
    unlinked: List[Dict[str, Any]] = []
    for r in rows:
        did = str(r.get("discord_id") or "").strip()
        if did:
            linked.append(r)
        else:
            unlinked.append(r)
    return linked, unlinked


def build_roster_link_page_embed(
    db_path: str,
    mode: str = "linked",
    page: int = 1,
    per_page: int = 25,
) -> Tuple[discord.Embed, int, int]:
    """Builds a single page-wise embed for Linked or Unlinked in-guild players."""
    linked, unlinked = _fetch_roster_link_groups(db_path)
    total_guild = len(linked) + len(unlinked)
    norm_mode = "unlinked" if str(mode).lower() == "unlinked" else "linked"
    items = linked if norm_mode == "linked" else unlinked

    total_pages = max(1, (len(items) + per_page - 1) // per_page)
    safe_page = max(1, min(int(page), total_pages))
    start_idx = (safe_page - 1) * per_page
    page_items = items[start_idx : start_idx + per_page]

    lines: List[str] = []
    for idx, m in enumerate(page_items, start=start_idx + 1):
        pid = m.get("pid") or "N/A"
        name = m.get("player_name") or "Unknown"
        lvl = m.get("level") or 0
        pclass = m.get("player_class") or "Unknown"
        if norm_mode == "linked":
            did = str(m.get("discord_id") or "").strip()
            did_str = f"<@{did}>" if did.isdigit() else f"`{did}`"
            lines.append(
                f"`{idx:>3}.` [**{name}**](https://demonicscans.org/player.php?pid={pid}) "
                f"— {did_str} • Lv `{lvl}` • {pclass}"
            )
        else:
            lines.append(
                f"`{idx:>3}.` [**{name}**](https://demonicscans.org/player.php?pid={pid}) "
                f"— PID `{pid}` • Lv `{lvl}` • {pclass}"
            )

    if not lines:
        body = (
            "No linked players found."
            if norm_mode == "linked"
            else "✅ All in-game HAVOC members are linked!"
        )
    else:
        body = "\n".join(lines)

    title = (
        f"🔗 HAVOC Linked Players ({len(linked)} / {total_guild})"
        if norm_mode == "linked"
        else f"⚠️ HAVOC Unlinked Players ({len(unlinked)} / {total_guild})"
    )
    header = f"**Total In-Guild:** `{total_guild}` | **Linked:** `{len(linked)}` | **Unlinked:** `{len(unlinked)}`\n\n"
    embed = discord.Embed(
        title=title,
        description=(header + body)[:4096],
        color=0x16A34A if norm_mode == "linked" else 0xDC2626,
    )
    embed.set_footer(text=f"HAVOC • Agents of Chaos • Page {safe_page}/{total_pages}")
    return embed, safe_page, total_pages


class RosterLinkStatusView(discord.ui.View):
    """Persistent page-wise navigation view for Linked & Unlinked HAVOC players."""

    def __init__(self, db_path: str) -> None:
        super().__init__(timeout=None)
        self.db_path = db_path

    @staticmethod
    def _parse_state(interaction: discord.Interaction) -> Tuple[str, int]:
        mode = "linked"
        page = 1
        msg = interaction.message
        if msg and msg.embeds:
            emb = msg.embeds[0]
            title = emb.title or ""
            if "Unlinked" in title:
                mode = "unlinked"
            footer = emb.footer.text if emb.footer else ""
            if footer:
                m = re.search(r"Page\s+(\d+)/(\d+)", footer)
                if m:
                    page = int(m.group(1))
        return mode, page

    async def _render(self, interaction: discord.Interaction, mode: str, page: int) -> None:
        embed, _, _ = build_roster_link_page_embed(self.db_path, mode=mode, page=page)
        await interaction.response.edit_message(embed=embed, view=self)

    @discord.ui.button(label="First", emoji="⏮️", style=discord.ButtonStyle.secondary, custom_id="roster_link_first", row=0)
    async def btn_first(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        mode, _ = self._parse_state(interaction)
        await self._render(interaction, mode, 1)

    @discord.ui.button(label="Prev", emoji="◀️", style=discord.ButtonStyle.primary, custom_id="roster_link_prev", row=0)
    async def btn_prev(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        mode, page = self._parse_state(interaction)
        await self._render(interaction, mode, max(1, page - 1))

    @discord.ui.button(label="Next", emoji="▶️", style=discord.ButtonStyle.primary, custom_id="roster_link_next", row=0)
    async def btn_next(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        mode, page = self._parse_state(interaction)
        await self._render(interaction, mode, page + 1)

    @discord.ui.button(label="Last", emoji="⏭️", style=discord.ButtonStyle.secondary, custom_id="roster_link_last", row=0)
    async def btn_last(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        mode, _ = self._parse_state(interaction)
        _, _, total_pages = build_roster_link_page_embed(self.db_path, mode=mode, page=1)
        await self._render(interaction, mode, total_pages)

    @discord.ui.button(label="Linked Players", emoji="🔗", style=discord.ButtonStyle.success, custom_id="roster_link_tab_linked", row=1)
    async def btn_linked(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        await self._render(interaction, "linked", 1)

    @discord.ui.button(label="Unlinked Players", emoji="⚠️", style=discord.ButtonStyle.danger, custom_id="roster_link_tab_unlinked", row=1)
    async def btn_unlinked(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        await self._render(interaction, "unlinked", 1)
