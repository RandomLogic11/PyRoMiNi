"""One-shot script to post unlinked members, pending applications, and Boss Radar embeds."""

import asyncio
import logging

import discord

from auth import GuildSession
from core import load_config, setup_logging
from crawler.applications import crawl_guild_applications
from database import get_db_connection, save_guild_application
from discord_bot.bot import ApplicationActionView, build_application_embed
from discord_bot.cogs.boss_radar import build_boss_radar_embed
from discord_bot.linking_sync import build_unlinked_members_embeds


async def main() -> None:
    config = load_config("config.yaml", ".env")
    logger = setup_logging(config.logging, config.app.name)

    app_chan_id = int(config.discord.applications_channel_id)
    radar_chan_id = int(config.discord.radar_channel_id or config.discord.applications_channel_id)

    intents = discord.Intents.default()
    intents.members = True
    intents.message_content = True
    client = discord.Client(intents=intents)

    async with client:
        await client.login(config.discord.token)

        app_channel = await client.fetch_channel(app_chan_id)
        radar_channel = app_channel if radar_chan_id == app_chan_id else await client.fetch_channel(radar_chan_id)

        # 1. Post unlinked in-game members embeds
        unlinked_embeds = build_unlinked_members_embeds(config.database.db_path)
        for emb in unlinked_embeds:
            await app_channel.send(embed=emb)
        logger.info("Posted %d unlinked-members embed(s) to %s.", len(unlinked_embeds), app_chan_id)

        # 2. Fetch and post pending guild applications in Ishmael's format
        with GuildSession(config, logger) as session:
            apps = crawl_guild_applications(session, logger)

        with get_db_connection(config.database.db_path) as conn:
            for app in apps:
                save_guild_application(
                    conn,
                    app_id=str(app.app_id),
                    pid=str(app.pid),
                    player_name=app.player_name,
                    message=app.message,
                    avatar_url=app.avatar_url,
                    applied_at=app.applied_at,
                )

        if apps:
            summary_emb = discord.Embed(
                title="📋 Existing Pending Guild Applications",
                description=f"Found **{len(apps)}** pending application(s).",
                color=discord.Color.from_rgb(52, 152, 219),
            )
            summary_emb.set_footer(text="HAVOC • PyRo Application Tracker")
            await app_channel.send(embed=summary_emb)
            for app in apps:
                emb = build_application_embed(app, title_prefix="📥 New Guild Application Received")
                view = ApplicationActionView(
                    app_id=app.app_id,
                    player_name=app.player_name,
                    pid=app.pid,
                    config=config,
                    logger=logger,
                )
                await app_channel.send(embed=emb, view=view)
        else:
            no_apps_emb = discord.Embed(
                title="🎉 No Pending Guild Applications",
                description="There are currently 0 pending guild applications.",
                color=discord.Color.green(),
            )
            no_apps_emb.set_footer(text="HAVOC • PyRo Application Tracker")
            await app_channel.send(embed=no_apps_emb)

        # 3. Post Boss Radar embed
        radar_embed, _, _, _ = await build_boss_radar_embed(config, logger)
        await radar_channel.send(embed=radar_embed)
        logger.info("Posted Boss Radar embed to %s.", radar_chan_id)


if __name__ == "__main__":
    asyncio.run(main())
