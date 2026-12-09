"""Dungeon module for Ishmael Guild Management System.

Exposes pure HTML parsing functions and frozen dataclasses for DemonicScans.org dungeon pages.
"""

from dungeon.models import (
    DungeonInstanceData,
    GuildMemberRecord,
    LocationData,
    MobInstanceData,
    PlayerDamageRecord,
    get_players_above_threshold,
)
from dungeon.parser import (
    parse_battle_details,
    parse_battle_leaderboard,
    parse_guild_members,
    parse_instance_locations,
    parse_location_mobs,
)

__all__ = [
    "PlayerDamageRecord",
    "MobInstanceData",
    "LocationData",
    "DungeonInstanceData",
    "GuildMemberRecord",
    "get_players_above_threshold",
    "parse_instance_locations",
    "parse_location_mobs",
    "parse_battle_leaderboard",
    "parse_battle_details",
    "parse_guild_members",
]

