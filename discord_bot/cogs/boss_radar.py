"""Boss Radar module and Cog for PyRo (HAVOC).

Scans live Veyra wave pages (`active_wave.php`) and battle pages (`battle.php`)
to build the structured World Boss Spawn & Death Radar embed with dynamic Discord
timestamps (`<t:ts:R>` / `<t:ts:t>`) that adapt to each user's device timezone.
"""

import asyncio
from datetime import datetime, timedelta, timezone
import logging
import re
import time
from typing import Any, Dict, List, Optional, Tuple

from bs4 import BeautifulSoup
import discord
from discord.ext import commands

from auth import GuildSession
from core.config import Config

IST_TZ = timezone(timedelta(hours=5, minutes=30))

RADAR_CATEGORIES: List[Dict[str, Any]] = [
    {
        "name": "🐉 Gate 3 Wave 8 • Tyrant & Sunfang Generals",
        "gate": 3,
        "wave": 8,
        "bosses": [
            {"short": "Drakzareth", "boss_key": "baron_drakzareth", "match": lambda n: "drakzareth" in n or "baron" in n or "tyrant" in n},
            {"short": "Skarn", "boss_key": "general_skarn", "match": lambda n: "skarn" in n},
            {"short": "Vessir", "boss_key": "general_vessir", "match": lambda n: "vessir" in n},
            {"short": "Hrazz", "boss_key": "general_hrazz", "match": lambda n: "hrazz" in n},
        ],
    },
    {
        "name": "🌊 Gate 5 Wave 9 • Primordial Water Titans",
        "gate": 5,
        "wave": 9,
        "bosses": [
            {"short": "Oceanus", "boss_key": "oceanus", "match": lambda n: "oceanus" in n},
            {"short": "Old Poseidon", "boss_key": "old_poseidon", "match": lambda n: "sea emperor" in n or ("poseidon" in n and "sovereign" not in n)},
        ],
    },
    {
        "name": "🌪️ Wind Domain (Wave 10)",
        "gate": 5,
        "wave": 10,
        "bosses": [
            {"short": "Pan", "boss_key": "herald_pan", "match": lambda n: "pan" in n},
            {"short": "Hermes", "boss_key": "god_hermes", "is_god": True, "match": lambda n: "hermes" in n and "pan" not in n},
        ],
    },
    {
        "name": "🏹 Nature Domain (Wave 11)",
        "gate": 5,
        "wave": 11,
        "bosses": [
            {"short": "Orion", "boss_key": "herald_orion", "match": lambda n: "orion" in n},
            {"short": "Artemis", "boss_key": "god_artemis", "is_god": True, "match": lambda n: "artemis" in n and "orion" not in n},
        ],
    },
    {
        "name": "🌊 Water Domain (Wave 12)",
        "gate": 5,
        "wave": 12,
        "bosses": [
            {"short": "Triton", "boss_key": "herald_triton", "match": lambda n: "triton" in n},
            {"short": "Poseidon", "boss_key": "god_poseidon", "is_god": True, "match": lambda n: "poseidon" in n and "triton" not in n},
        ],
    },
    {
        "name": "🔥 Fire Domain (Wave 13)",
        "gate": 5,
        "wave": 13,
        "bosses": [
            {"short": "Deimos", "boss_key": "herald_deimos", "match": lambda n: "deimos" in n},
            {"short": "Ares", "boss_key": "god_ares", "is_god": True, "match": lambda n: "ares" in n and "deimos" not in n},
        ],
    },
    {
        "name": "☀️ Light Domain (Wave 14)",
        "gate": 5,
        "wave": 14,
        "bosses": [
            {"short": "Asclepius", "boss_key": "herald_asclepius", "match": lambda n: "asclepius" in n},
            {"short": "Apollo", "boss_key": "god_apollo", "is_god": True, "match": lambda n: "apollo" in n and "asclepius" not in n},
        ],
    },
    {
        "name": "🌌 Void Domain (Wave 15)",
        "gate": 5,
        "wave": 15,
        "bosses": [
            {"short": "Nike", "boss_key": "herald_nike", "match": lambda n: "nike" in n},
            {"short": "Athena", "boss_key": "god_athena", "is_god": True, "match": lambda n: "athena" in n and "nike" not in n},
        ],
    },
    {
        "name": "🌿 Nature & Retribution Domain (Wave 16)",
        "gate": 5,
        "wave": 16,
        "bosses": [
            {"short": "Nemesis", "boss_key": "herald_nemesis", "match": lambda n: "nemesis" in n},
            {"short": "Hera", "boss_key": "god_hera", "is_god": True, "match": lambda n: "hera" in n and "nemesis" not in n},
        ],
    },
    {
        "name": "⚡ Thunder Domain (Wave 17)",
        "gate": 5,
        "wave": 17,
        "bosses": [
            {"short": "Aeolus", "boss_key": "herald_aeolus", "match": lambda n: "aeolus" in n},
            {"short": "Zeus", "boss_key": "god_zeus", "is_god": True, "match": lambda n: "zeus" in n and "aeolus" not in n},
        ],
    },
]

_RADAR_WAVE_FALLBACK: Dict[Tuple[int, int], str] = {}
_LAST_KNOWN_SPAWNS: Dict[str, int] = {}


def is_general_baron_phase2(now_ts: Optional[int] = None) -> bool:
    """Returns True when Baron & Generals are in Phase 2 (05:00-11:01 AM or 05:00-11:01 PM IST)."""
    ts = now_ts if now_ts is not None else int(time.time())
    dt_ist = datetime.fromtimestamp(ts, tz=IST_TZ)
    mins = dt_ist.hour * 60 + dt_ist.minute
    return (5 * 60 <= mins < 11 * 60 + 2) or (17 * 60 <= mins < 23 * 60 + 2)


def get_upcoming_wave_milestones(now_ts: Optional[int] = None) -> List[int]:
    """Returns upcoming IST boundary timestamps (00:01, 05:00, 11:01, 12:01, 17:00, 23:01)."""
    ts = now_ts if now_ts is not None else int(time.time())
    dt_ist = datetime.fromtimestamp(ts, tz=IST_TZ)
    day_start = dt_ist.replace(hour=0, minute=0, second=0, microsecond=0)
    boundaries = [(0, 1), (5, 0), (11, 1), (12, 1), (17, 0), (23, 1)]
    upcoming: List[int] = []
    for day_offset in (0, 1):
        base = day_start + timedelta(days=day_offset)
        for h, m in boundaries:
            candidate = int((base + timedelta(hours=h, minutes=m)).timestamp())
            if candidate > ts:
                upcoming.append(candidate)
    return upcoming


async def build_boss_radar_embeds(
    config: Config,
    logger: logging.Logger,
    session: Optional[GuildSession] = None,
) -> Tuple[List[discord.Embed], List[int], bool, Dict[str, Dict[str, Any]]]:
    """Builds the 2 structured World Boss Radar embeds (Wave 3 Bosses & Olympus Bosses)."""
    owns_session = session is None
    if session is None:
        session = GuildSession(config=config, logger=logger)

    try:
        loop = asyncio.get_running_loop()
        now = int(time.time())
        wave_cache: Dict[Tuple[int, int], str] = {}
        live_bosses: Dict[str, Dict[str, Any]] = {}
        wave_sem = asyncio.Semaphore(5)

        async def get_wave_html(gate: int, wave: int) -> str:
            key = (gate, wave)
            if key not in wave_cache:
                url = f"{config.http.base_url.rstrip('/')}/active_wave.php?gate={gate}&wave={wave}"
                async with wave_sem:
                    for attempt in range(3):
                        try:
                            resp = await loop.run_in_executor(None, lambda u=url: session._session.get(u, timeout=10, verify=False))
                            if resp.status_code == 403:
                                logger.warning("HTTP 403 fetching wave gate=%s wave=%s", gate, wave)
                                break
                            if resp.status_code != 200:
                                await asyncio.sleep(0.5)
                                continue
                            if "signin.php" in resp.text.lower() or "please sign in" in resp.text.lower():
                                await loop.run_in_executor(None, session._login_with_env_credentials)
                                continue
                            wave_cache[key] = resp.text
                            if "auto-summon-card" in resp.text or "monster-card" in resp.text:
                                _RADAR_WAVE_FALLBACK[key] = resp.text
                            break
                        except Exception as exc:
                            logger.warning("Failed to fetch wave gate=%s wave=%s (attempt %d/3): %s", gate, wave, attempt + 1, exc)
                            await asyncio.sleep(0.5)
                if key not in wave_cache:
                    wave_cache[key] = _RADAR_WAVE_FALLBACK.get(key, "")
            return wave_cache[key]

        unique_waves = list(dict.fromkeys((sec["gate"], sec["wave"]) for sec in RADAR_CATEGORIES))
        await asyncio.gather(*(get_wave_html(g, w) for g, w in unique_waves))

        battle_die_cache: Dict[str, int] = {}
        battle_sem = asyncio.Semaphore(6)

        async def get_battle_die_ts(mid_str: str) -> Optional[int]:
            if not mid_str:
                return None
            if mid_str in battle_die_cache:
                c_val = battle_die_cache[mid_str]
                return c_val if c_val > now else None
            try:
                b_url = f"{config.http.base_url.rstrip('/')}/battle.php?id={mid_str}"
                async with battle_sem:
                    resp = await loop.run_in_executor(None, lambda u=b_url: session._session.get(u, timeout=8, verify=False))
                if resp.status_code == 200:
                    match = re.search(r"nextDieMs:\s*(\d+)", resp.text)
                    if match:
                        die_sec = int(match.group(1)) // 1000
                        battle_die_cache[mid_str] = die_sec
                        return die_sec if die_sec > now else None
            except Exception as be:
                logger.debug("Could not fetch battle die ts for %s: %s", mid_str, be)
            return None

        soup_cache: Dict[Tuple[int, int], BeautifulSoup] = {}
        live_mids_to_fetch: List[str] = []
        for g, w in unique_waves:
            w_html = wave_cache.get((g, w), "")
            if w_html:
                sp = BeautifulSoup(w_html, "html.parser")
                soup_cache[(g, w)] = sp
                for mcard in sp.select(".monster-card, [data-monster-id]"):
                    m_id = mcard.get("data-monster-id")
                    if m_id and mcard.get("data-dead") != "1":
                        live_mids_to_fetch.append(str(m_id))
        unique_mids = list(dict.fromkeys(live_mids_to_fetch))
        if unique_mids:
            await asyncio.gather(*(get_battle_die_ts(m_id) for m_id in unique_mids))

        wave3_embed = discord.Embed(
            title="🐉 Veyra Boss Radar • Wave 3 Bosses",
            description="Live spawn windows, dynamic death timers, and direct battle portals for Gate 3 Wave 8.",
            color=0xDC2626,
        )
        olympus_embed = discord.Embed(
            title="⚡ Veyra Boss Radar • Olympus Bosses",
            description="Live spawn windows, dynamic death timers, and direct battle portals for Old Poseidon & Olympus Waves.",
            color=0xDC2626,
        )

        wave3_up = False
        olympus_up = False
        has_any_up = False
        upcoming_ts: List[int] = []

        for sec in RADAR_CATEGORIES:
            target_embed = wave3_embed if sec["gate"] == 3 else olympus_embed
            html = wave_cache.get((sec["gate"], sec["wave"]), "")
            if not html:
                lines = [f"⚪ **{b['short']}** is DOWN" for b in sec["bosses"]]
                target_embed.add_field(name=sec["name"], value="\n".join(lines), inline=False)
                continue

            soup = soup_cache.get((sec["gate"], sec["wave"])) or BeautifulSoup(html, "html.parser")
            if not soup.select(".auto-summon-card") and not soup.select(".monster-card, [data-monster-id]"):
                lines = [f"⚪ **{b['short']}** Status Unavailable (Retrying)" for b in sec["bosses"]]
                target_embed.add_field(name=sec["name"], value="\n".join(lines), inline=False)
                continue

            sec_has_up = False
            lines = []
            for b in sec["bosses"]:
                matched_card = None
                for acard in soup.select(".auto-summon-card"):
                    name_el = acard.select_one(".auto-summon-name")
                    cname = name_el.get_text(strip=True) if name_el else ""
                    if b["match"](cname.lower()):
                        matched_card = acard
                        break

                matched_mid = None
                for m in soup.select(".monster-card, [data-monster-id]"):
                    h3_el = m.select_one("h3")
                    mname = (m.get("data-name") or (h3_el.get_text() if h3_el else "") or "").strip().lower()
                    if b["match"](mname):
                        matched_mid = m.get("data-monster-id")
                        break

                first_name = b["short"]

                if matched_card:
                    alive = matched_card.get("data-alive") == "1"
                    ts = int(matched_card.get("data-next-ts") or 0)

                    sub_el = matched_card.select_one(".auto-summon-sub")
                    auto_die_text = sub_el.get_text(strip=True) if sub_el else ""
                    bk_name = b.get("boss_key", "")
                    is_11h = "11h" in auto_die_text or (
                        not b.get("is_god")
                        and "old poseidon" not in b["short"].lower()
                        and "2h" not in auto_die_text
                    )
                    is_2h_gen = "2h" in auto_die_text or (
                        not is_11h and ("general" in bk_name or "baron" in bk_name)
                    )

                    battle_die_ts = await get_battle_die_ts(str(matched_mid)) if matched_mid else None

                    if battle_die_ts and battle_die_ts > 0:
                        death_ts = battle_die_ts
                    elif is_2h_gen:
                        death_ts = (ts - 14400) if ts > 0 else (now + 7200)
                        if death_ts > now + 7200:
                            death_ts = now + 7200
                    elif is_11h:
                        if ts > now:
                            death_ts = ts
                        else:
                            ist_now = now + 19800
                            sec_today = ist_now % 86400
                            if sec_today < 43260:
                                death_ts = (ist_now // 86400) * 86400 + 39660 - 19800
                            else:
                                death_ts = (ist_now // 86400) * 86400 + 82860 - 19800
                    elif b.get("is_god") and ts > 0:
                        death_ts = ts
                    elif alive and ts <= now:
                        death_ts = now + 7200
                    else:
                        death_ts = ts

                    if alive and death_ts > 0 and death_ts <= now:
                        alive = False

                    if alive:
                        has_any_up = True
                        phase_str = ""
                        time_left = max(0, death_ts - now)

                        if b.get("is_god"):
                            phase_str = " • **[Phase 3]**" if time_left <= 24 * 3600 else " • **[Phase 1]**"
                            p3_trans = death_ts - 24 * 3600
                            if p3_trans > now:
                                upcoming_ts.append(p3_trans)
                        elif b.get("boss_key") in ("general_skarn", "general_vessir", "general_hrazz", "baron_drakzareth"):
                            phase_str = " • **[Phase 2]**" if is_general_baron_phase2(now) else " • **[Phase 1]**"

                        if death_ts > now:
                            upcoming_ts.append(death_ts)

                        if matched_mid:
                            battle_url = f"https://demonicscans.org/battle.php?id={matched_mid}"
                            link_str = f"[⚔️ Fight {first_name}]({battle_url})"
                        else:
                            link_str = f"**{first_name}**"

                        lines.append(f"{link_str}{phase_str} is UP! — dies <t:{death_ts}:R> (at <t:{death_ts}:t>)")
                        if bk_name:
                            live_bosses[bk_name] = {
                                "boss_key": bk_name,
                                "short": first_name,
                                "is_alive": True,
                                "death_ts": death_ts,
                                "spawn_ts": ts,
                                "is_god": bool(b.get("is_god")),
                                "monster_id": str(matched_mid or ""),
                            }
                    else:
                        if bk_name:
                            live_bosses[bk_name] = {
                                "boss_key": bk_name,
                                "short": first_name,
                                "is_alive": False,
                                "death_ts": 0,
                                "spawn_ts": ts if ts > now else 0,
                                "is_god": bool(b.get("is_god")),
                                "monster_id": "",
                            }
                        if ts > now:
                            _LAST_KNOWN_SPAWNS[bk_name or first_name] = ts
                            upcoming_ts.append(ts)
                            lines.append(f"⏳ **{first_name}** — spawns <t:{ts}:R> (at <t:{ts}:t>)")
                        else:
                            cached_ts = _LAST_KNOWN_SPAWNS.get(bk_name or first_name, 0)
                            if cached_ts > now:
                                upcoming_ts.append(cached_ts)
                                lines.append(f"⏳ **{first_name}** — spawns <t:{cached_ts}:R> (at <t:{cached_ts}:t>)")
                            else:
                                lines.append(f"⚪ **{first_name}** is DOWN")
                else:
                    bk_name = b.get("boss_key", "")
                    if bk_name:
                        live_bosses[bk_name] = {
                            "boss_key": bk_name,
                            "short": first_name,
                            "is_alive": False,
                            "death_ts": 0,
                            "spawn_ts": 0,
                            "is_god": bool(b.get("is_god")),
                            "monster_id": "",
                        }
                    lines.append(f"⚪ **{first_name}** is DOWN")

            target_embed.add_field(name=sec["name"], value="\n".join(lines), inline=False)
            if any(" is UP!" in line for line in lines):
                if sec["gate"] == 3:
                    wave3_up = True
                else:
                    olympus_up = True

        wave3_embed.color = 0xDC2626 if wave3_up else 0xEA580C
        wave3_embed.set_footer(text="HAVOC • Agents of Chaos • All clock times adapt to your device's timezone")
        olympus_embed.color = 0xDC2626 if olympus_up else 0xEA580C
        olympus_embed.set_footer(text="HAVOC • Agents of Chaos • All clock times adapt to your device's timezone")
        upcoming_ts.extend(get_upcoming_wave_milestones(now))

        return [wave3_embed, olympus_embed], upcoming_ts, has_any_up, live_bosses
    finally:
        if owns_session:
            session.close()


async def build_boss_radar_embed(
    config: Config,
    logger: logging.Logger,
    session: Optional[GuildSession] = None,
) -> Tuple[discord.Embed, List[int], bool, Dict[str, Dict[str, Any]]]:
    """Compatibility wrapper returning the first Boss Radar embed."""
    embeds, upcoming_ts, has_any_up, live_bosses = await build_boss_radar_embeds(config, logger, session=session)
    return embeds[0], upcoming_ts, has_any_up, live_bosses


class BossRadarCog(commands.Cog):
    """Background Boss Radar updater for PyRo."""

    def __init__(self, bot: commands.Bot, config: Config, logger: logging.Logger) -> None:
        self.bot = bot
        self.config = config
        self.logger = logger
        self._radar_task: Optional[asyncio.Task[Any]] = None
        self._radar_msg_ids: Dict[str, int] = {}
        self._prev_alive: Optional[Dict[str, bool]] = None

    async def cog_load(self) -> None:
        self._radar_task = asyncio.create_task(self._radar_loop())

    async def cog_unload(self) -> None:
        if self._radar_task and not self._radar_task.done():
            self._radar_task.cancel()

    async def _fetch_text_channel(self, raw_cid: str) -> Optional[discord.TextChannel]:
        cid_s = str(raw_cid or "").strip()
        if not cid_s.isdigit():
            return None
        cid = int(cid_s)
        channel = self.bot.get_channel(cid)
        if not channel:
            try:
                channel = await self.bot.fetch_channel(cid)
            except Exception as exc:
                self.logger.warning("⚠️ Boss Radar channel %s inaccessible: %s", cid, exc)
                return None
        return channel if isinstance(channel, discord.TextChannel) else None

    async def _upsert_radar_embed(
        self,
        channel: discord.TextChannel,
        key: str,
        title_marker: str,
        emb: discord.Embed,
    ) -> Optional[discord.Message]:
        target_msg: Optional[discord.Message] = None
        mid = self._radar_msg_ids.get(key)
        if mid:
            try:
                target_msg = await channel.fetch_message(mid)
            except Exception:
                self._radar_msg_ids.pop(key, None)

        if not target_msg:
            try:
                async for msg in channel.history(limit=30):
                    if msg.author != self.bot.user or not msg.embeds:
                        continue
                    t = msg.embeds[0].title or ""
                    if "Veyra World Boss Spawn" in t:
                        try:
                            await msg.delete()
                        except Exception:
                            pass
                        continue
                    if title_marker in t:
                        target_msg = msg
                        self._radar_msg_ids[key] = msg.id
                        break
            except Exception as hist_err:
                self.logger.debug("Radar history lookup note: %s", hist_err)

        if target_msg:
            age_secs = (datetime.now(timezone.utc) - target_msg.created_at).total_seconds()
            if age_secs > 86400:
                try:
                    await target_msg.delete()
                except Exception:
                    pass
                target_msg = None
                self._radar_msg_ids.pop(key, None)

        if target_msg:
            await target_msg.edit(embed=emb)
            return target_msg

        sent = await channel.send(embed=emb)
        self._radar_msg_ids[key] = sent.id
        return sent

    async def _dispatch_spawn_alerts(
        self,
        live_bosses: Dict[str, Dict[str, Any]],
        wave3_channel: Optional[discord.TextChannel],
        olympus_channel: Optional[discord.TextChannel],
    ) -> None:
        current_alive = {k: bool(v.get("is_alive")) for k, v in live_bosses.items()}
        if self._prev_alive is None:
            # Seed silently on first scan after startup to avoid restart ping spam
            self._prev_alive = current_alive
            return

        wave3_keys = {"baron_drakzareth", "general_skarn", "general_vessir", "general_hrazz"}
        w3_role = str(getattr(self.config.discord, "radar_wave3_ping_role_id", "1448599370210476053")).strip()
        oly_role = str(getattr(self.config.discord, "radar_olympus_ping_role_id", "1502750493548740708")).strip()

        for bk, info in live_bosses.items():
            is_now_up = bool(info.get("is_alive"))
            was_up = bool(self._prev_alive.get(bk, False))
            if not (is_now_up and not was_up):
                continue

            short = info.get("short", bk)
            mid = str(info.get("monster_id") or "").strip()
            death_ts = int(info.get("death_ts") or 0)
            link = f"[⚔️ Fight {short}](https://demonicscans.org/battle.php?id={mid})" if mid else f"**{short}**"
            desc = f"{link} has spawned!"
            if death_ts > 0:
                desc += f" — dies <t:{death_ts}:R> (at <t:{death_ts}:t>)"

            is_w3 = bk in wave3_keys
            target_chan = wave3_channel if is_w3 else olympus_channel
            role_id = w3_role if is_w3 else oly_role
            if not target_chan:
                continue

            ping_txt = f"<@&{role_id}>" if role_id.isdigit() else ""
            alert_emb = discord.Embed(
                title=f"{'🐉' if is_w3 else '⚡'} {short} has Spawned!",
                description=desc,
                color=0xDC2626,
            )
            alert_emb.set_footer(text="HAVOC • Agents of Chaos • Boss Radar")
            try:
                await target_chan.send(content=ping_txt or None, embed=alert_emb)
                self.logger.info("📢 Boss spawn ping sent for %s to #%s", short, getattr(target_chan, "name", target_chan.id))
            except Exception as send_err:
                self.logger.warning("Failed to send spawn ping for %s: %s", short, send_err)

        self._prev_alive = current_alive

    async def refresh_radar_now(self, target_channel_id: Optional[int] = None) -> Optional[discord.Message]:
        """Builds and posts/updates Wave 3 & Olympus Boss Radar embeds in their configured channels."""
        if target_channel_id:
            w3_chan = await self._fetch_text_channel(str(target_channel_id))
            oly_chan = w3_chan
        else:
            fallback_cid = str(getattr(self.config.discord, "radar_channel_id", "")).strip()
            w3_raw = str(getattr(self.config.discord, "radar_wave3_channel_id", "") or fallback_cid).strip()
            oly_raw = str(getattr(self.config.discord, "radar_olympus_channel_id", "") or fallback_cid).strip()
            w3_chan = await self._fetch_text_channel(w3_raw)
            oly_chan = await self._fetch_text_channel(oly_raw)

        if not w3_chan and not oly_chan:
            return None

        embeds, _, _, live_bosses = await build_boss_radar_embeds(self.config, self.logger)
        wave3_embed, olympus_embed = embeds[0], embeds[1]

        last_sent: Optional[discord.Message] = None
        if w3_chan:
            last_sent = await self._upsert_radar_embed(w3_chan, "wave3", "Veyra Boss Radar • Wave 3 Bosses", wave3_embed)
        if oly_chan:
            last_sent = await self._upsert_radar_embed(oly_chan, "olympus", "Veyra Boss Radar • Olympus Bosses", olympus_embed)

        await self._dispatch_spawn_alerts(live_bosses, w3_chan, oly_chan)
        return last_sent

    async def _radar_loop(self) -> None:
        await self.bot.wait_until_ready()
        while not self.bot.is_closed():
            try:
                await self.refresh_radar_now()
                now = int(time.time())
                future_events = [t for t in get_upcoming_wave_milestones(now) if t > now]
                sleep_secs = max(30, min(900, min(future_events) - now)) if future_events else 300
                await asyncio.sleep(sleep_secs)
            except asyncio.CancelledError:
                break
            except Exception as exc:
                self.logger.warning("Boss Radar loop note: %s", exc)
                await asyncio.sleep(60)
