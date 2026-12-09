"""One-shot script to post HAVOC Chaos Dungeon Opening, FFA, and Strike Cap templates (no redirect buttons)."""

import asyncio
import discord

from core import load_config, setup_logging
from crawler.ffa_monitor import (
    DungeonFFAStatus,
    LocationTarget,
    build_dungeon_open_embed,
    build_ffa_announcement_embed,
)
from crawler.pipeline import DUNGEON_METADATA
from database import init_db
from strike.cd_evaluator import CD_IMAGE_URL
from strike.hd_evaluator import HD_IMAGE_URL
from strike.nd_evaluator import ND_IMAGE_URL


async def main() -> None:
    config = load_config("config.yaml", ".env")
    logger = setup_logging(config.logging, config.app.name)
    init_db(config.database.db_path)

    target_channel_id = int(config.discord.dungeon_channel_id or config.discord.applications_channel_id)

    intents = discord.Intents.default()
    client = discord.Client(intents=intents)

    async with client:
        await client.login(config.discord.token)
        channel = await client.fetch_channel(target_channel_id)

        # 1. Schedule Overview Embed
        sched_emb = discord.Embed(
            title="🔥 HAVOC Dungeon Open & FFA Schedule (IST)",
            description=(
                "**Weekly Dungeon Open Times (`UTC+05:30`):**\n"
                "• **Mon:** `20:30` | **Tue:** `10:00` | **Wed:** `13:00`\n"
                "• **Thu:** `18:00` | **Fri:** `17:00` | **Sat:** `12:00`\n"
                "• **Sun:** `05:30` *(Fast Run — ND Gribbs only, no CD)*\n\n"
                "**Pre-FFA vs FFA (Mon–Sat):**\n"
                "• **+3h:** CD PvE FFA\n"
                "• **+6h:** ND Gribbs & HD Minis FFA *(Strike check -10m)*\n"
                "• **+12h:** HDB & CDB FFA *(Strike check -10m)*"
            ),
            color=0xDC2626,
        )
        sched_emb.set_footer(text="HAVOC • Agents of Chaos • PyRo")
        await channel.send(embed=sched_emb)

        # 2. Dungeon Opening Templates (ND, HD, CD — No redirect button)
        open_specs = [
            {
                "dungeon_type": "ND",
                "display_name": "Normal",
                "instance_id": "17150",
                "hp_multiplier": "1",
                "difficulty_label": "Normal",
                "enter_url": "https://demonicscans.org/guild_dungeon_enter.php?id=17150",
                "image_url": DUNGEON_METADATA["ND"]["image_url"],
            },
            {
                "dungeon_type": "HD",
                "display_name": "Hard",
                "instance_id": "17151",
                "hp_multiplier": "1.5",
                "difficulty_label": "Normal",
                "enter_url": "https://demonicscans.org/guild_dungeon_enter.php?id=17151",
                "image_url": DUNGEON_METADATA["HD"]["image_url"],
            },
            {
                "dungeon_type": "CD",
                "display_name": "Cube",
                "instance_id": "17152",
                "hp_multiplier": "3",
                "difficulty_label": "Cataclysm (Tier 5)",
                "enter_url": "https://demonicscans.org/guild_dungeon_enter.php?id=17152",
                "image_url": DUNGEON_METADATA["CD"]["image_url"],
            },
        ]
        for spec in open_specs:
            await channel.send(embed=build_dungeon_open_embed(spec, opened_by="PyRo (Template)"))

        # 3. FFA Templates (No redirect button)
        ffa_samples = [
            DungeonFFAStatus(
                dungeon_type="ND",
                instance_id="17150",
                phase="ND_MOBS",
                is_cleared=False,
                targets=[
                    LocationTarget(name="Location 1", url="https://demonicscans.org/guild_dungeon_location.php?instance_id=17150&location_id=1", status_text="12 mobs remaining"),
                    LocationTarget(name="Location 2", url="https://demonicscans.org/guild_dungeon_location.php?instance_id=17150&location_id=2", status_text="Cleared ✅"),
                ],
                enter_url="https://demonicscans.org/guild_dungeon_enter.php?id=17150",
                image_url=DUNGEON_METADATA["ND"]["image_url"],
            ),
            DungeonFFAStatus(
                dungeon_type="HD",
                instance_id="17151",
                phase="HD_MINIS",
                is_cleared=False,
                targets=[
                    LocationTarget(name="The Vizier's Conspiracy Hall", url="https://demonicscans.org/guild_dungeon_location.php?instance_id=17151&location_id=6", status_text="Alive ⚔️"),
                    LocationTarget(name="Hall of the Bloodbound", url="https://demonicscans.org/guild_dungeon_location.php?instance_id=17151&location_id=7", status_text="Alive ⚔️"),
                    LocationTarget(name="Room of Beasts", url="https://demonicscans.org/guild_dungeon_location.php?instance_id=17151&location_id=8", status_text="Alive ⚔️"),
                    LocationTarget(name="Room of the Dead Crown", url="https://demonicscans.org/guild_dungeon_location.php?instance_id=17151&location_id=9", status_text="Alive ⚔️"),
                ],
                enter_url="https://demonicscans.org/guild_dungeon_enter.php?id=17151",
                image_url=DUNGEON_METADATA["HD"]["image_url"],
            ),
            DungeonFFAStatus(
                dungeon_type="HD",
                instance_id="17151",
                phase="HD_BOSS",
                is_cleared=False,
                boss_name="Khaal Sovereign of the Shattered Bloodline",
                boss_url="https://demonicscans.org/guild_dungeon_location.php?instance_id=17151&location_id=10",
                enter_url="https://demonicscans.org/guild_dungeon_enter.php?id=17151",
                image_url=DUNGEON_METADATA["HD"]["image_url"],
            ),
            DungeonFFAStatus(
                dungeon_type="CD",
                instance_id="17152",
                phase="CD_PVE",
                is_cleared=False,
                targets=[
                    LocationTarget(name="Gate Prism", url="https://demonicscans.org/guild_dungeon_location.php?instance_id=17152&location_id=11", status_text="Alive ⚔️"),
                    LocationTarget(name="Ash Lane", url="https://demonicscans.org/guild_dungeon_location.php?instance_id=17152&location_id=12", status_text="Alive ⚔️"),
                    LocationTarget(name="Crown Lens", url="https://demonicscans.org/guild_dungeon_location.php?instance_id=17152&location_id=13", status_text="Cleared ✅"),
                ],
                enter_url="https://demonicscans.org/guild_dungeon_enter.php?id=17152",
                image_url=DUNGEON_METADATA["CD"]["image_url"],
            ),
            DungeonFFAStatus(
                dungeon_type="CD",
                instance_id="17152",
                phase="CD_BOSS",
                is_cleared=False,
                boss_name="The Polyhedral Apex",
                boss_url="https://demonicscans.org/guild_dungeon_location.php?instance_id=17152&location_id=14",
                enter_url="https://demonicscans.org/guild_dungeon_enter.php?id=17152",
                image_url=DUNGEON_METADATA["CD"]["image_url"],
            ),
        ]
        for st in ffa_samples:
            _, emb, _ = build_ffa_announcement_embed(st, is_test_mode=True)
            await channel.send(embed=emb)

        # 4. Strike Cap Templates (No exceeded dmg brackets, linked=<@id>, unlinked=hyperlinked IGN)
        templates = [
            ("🔥 Shadowbridge Warrens (ND) — Gribbs Cap Report", ND_IMAGE_URL, "⚠️ Exceeded Cap (10M)"),
            ("🔥 Hard Dungeon MINIs — Cap Report", HD_IMAGE_URL, "⚠️ Exceeded Cap (7B)"),
            ("💀 Hard Dungeon Final Boss (HDB) — Cap Report", HD_IMAGE_URL, "⚠️ Exceeded Cap (7B)"),
            ("⚡ Cube Dungeon Boss (CDB) — Cap Report", CD_IMAGE_URL, "⚠️ Exceeded Cap (1.5B)"),
        ]
        for title, thumb, field_name in templates:
            emb = discord.Embed(title=title, color=0xDC2626)
            emb.set_thumbnail(url=thumb)
            emb.add_field(
                name=field_name,
                value=(
                    "━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━\n"
                    "`[01]`  <@123456789012345678>\n"
                    "`[02]`  [**UnlinkedPlayer**](https://demonicscans.org/player.php?pid=12345)\n"
                    "━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━"
                ),
                inline=False,
            )
            emb.set_footer(text="HAVOC • Agents of Chaos • Total Offenders: 2")
            await channel.send(embed=emb)

        logger.info("Posted updated HAVOC Chaos templates to %s.", target_channel_id)


if __name__ == "__main__":
    asyncio.run(main())
