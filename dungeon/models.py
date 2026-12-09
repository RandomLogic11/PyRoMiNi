"""Domain models for DemonicScans.org Guild Dungeon data.

Enforces frozen (immutable) dataclasses to represent parsed dungeon structures safely.
"""

from dataclasses import dataclass, field


@dataclass(frozen=True)
class PlayerDamageRecord:
    """Represents an individual player's damage record on a specific mob."""

    player_name: str
    damage: int

    def __post_init__(self) -> None:
        if self.damage < 0:
            raise ValueError(f"Damage cannot be negative (got {self.damage} for {self.player_name}).")


@dataclass(frozen=True)
class MobInstanceData:
    """Represents a single mob instance on a dungeon location page."""

    mob_id: str  # dgmid extracted from battle.php?dgmid=...
    mob_name: str
    battle_url: str
    player_damages: tuple[PlayerDamageRecord, ...] = field(default_factory=tuple)
    max_hp: int = 0
    is_dead: bool = False
    killer_name: str = ""


@dataclass(frozen=True)
class LocationData:
    """Represents a location pin within a dungeon instance."""

    location_url: str
    mobs: tuple[MobInstanceData, ...] = field(default_factory=tuple)


@dataclass(frozen=True)
class DungeonInstanceData:
    """Represents a full dungeon instance containing location pins."""

    instance_id: str
    locations: tuple[LocationData, ...] = field(default_factory=tuple)


@dataclass(frozen=True)
class GuildMemberRecord:
    """Represents a member record extracted from guild_members.php."""

    pid: str  # Player ID from player.php?pid=...
    player_name: str  # Clean player name
    role: str = "Member"  # Leader, Vice, Member, etc.
    level: int = 0
    player_class: str = "Unknown"
    last_login: str = ""
    avatar_url: str = ""


@dataclass(frozen=True)
class GuildApplicationRecord:
    """Represents a pending guild application extracted from guild_applications_manage.php."""

    app_id: str
    pid: str
    player_name: str
    applied_at: str = ""
    message: str = ""
    avatar_url: str = ""
    profile_url: str = ""



def get_players_above_threshold(
    mob: MobInstanceData, threshold: int
) -> tuple[PlayerDamageRecord, ...]:
    """Filter records for a mob where player damage meets or exceeds the threshold.

    Args:

        mob: The mob instance data holding damage records.
        threshold: Minimum damage threshold.

    Returns:

        Tuple of PlayerDamageRecord objects meeting or exceeding the threshold.
    """
    return tuple(rec for rec in mob.player_damages if rec.damage >= threshold)
