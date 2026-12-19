"""Configuration loader and schema validation for Ishmael.

Loads application configuration from YAML files and environment variables (.env).
Implements fail-fast startup validation to ensure invalid configuration halts execution
immediately with actionable diagnostic messages.
"""

from dataclasses import dataclass
import os
from pathlib import Path
from typing import Any, Dict, Set


import importlib

# Dynamic resolution of optional third-party packages (PyYAML, python-dotenv)
# Avoids static IDE linter warnings (e.g. Pylance reportMissingImports) when optional packages are not installed.
try:
    yaml: Any = importlib.import_module("yaml")
    HAS_YAML = True
except ImportError:
    yaml = None
    HAS_YAML = False

try:
    _dotenv_mod = importlib.import_module("dotenv")
    load_dotenv = getattr(_dotenv_mod, "load_dotenv", None)
    HAS_DOTENV = load_dotenv is not None
except ImportError:
    load_dotenv = None
    HAS_DOTENV = False



class ConfigError(Exception):
    """Raised when configuration loading or validation fails at startup."""

    pass


ALLOWED_ENVIRONMENTS: Set[str] = {"development", "staging", "production"}
ALLOWED_LOG_LEVELS: Set[str] = {"DEBUG", "INFO", "WARNING", "ERROR", "CRITICAL"}


@dataclass(frozen=True)
class AppConfig:
    """Application metadata and environment settings."""

    name: str
    version: str
    env: str


@dataclass(frozen=True)
class LoggingConfig:
    """Logging handlers and threshold parameters."""

    level: str
    log_dir: str
    filename: str
    max_bytes: int
    backup_count: int

    @property
    def log_file_path(self) -> Path:
        """Returns full absolute or relative Path to target log file."""
        return Path(self.log_dir) / self.filename


@dataclass(frozen=True)
class HttpConfig:
    """HTTP session and transport parameters."""

    base_url: str
    timeout_seconds: int
    user_agent: str


@dataclass(frozen=True)
class DatabaseConfig:
    """Database connection and storage parameters."""

    db_path: str


@dataclass(frozen=True)
class DiscordConfig:
    """Discord bot integration parameters."""

    enabled: bool
    command_prefix: str
    token: str
    guild_id: str
    strike_channel_id: str
    linking_channel_id: str
    applications_channel_id: str
    officer_role_id: str
    harbor_channel_id: str = "1424416002548170827"
    spirit_realm_channel_id: str = "1563919418302664844"
    enable_members_intent: bool = False
    personnel_stats_channel_id: str = ""
    fines_channel_id: str = ""
    applications_check_interval_seconds: int = 300
    colosseum_channel_id: str = ""
    radar_channel_id: str = ""
    radar_wave3_channel_id: str = ""
    radar_wave3_ping_role_id: str = ""
    radar_olympus_channel_id: str = ""
    radar_olympus_ping_role_id: str = ""
    dungeon_channel_id: str = ""




@dataclass(frozen=True)
class Config:
    """Root configuration object containing all system config sections."""

    app: AppConfig
    logging: LoggingConfig
    http: HttpConfig
    database: DatabaseConfig
    discord: DiscordConfig



def _load_env_file(env_path: str = ".env") -> None:
    """Loads environment variables from a .env file if present.

    Uses `python-dotenv` if available, with a simple line-based fallback.
    """
    path = Path(env_path)
    if not path.is_file():
        return

    if HAS_DOTENV and load_dotenv is not None:
        load_dotenv(dotenv_path=env_path)
    else:
        # Fallback: simple line reader for .env if python-dotenv is not installed
        with open(path, "r", encoding="utf-8") as f:
            for line in f:
                line = line.strip()
                if line and not line.startswith("#") and "=" in line:
                    key, val = line.split("=", 1)
                    os.environ.setdefault(key.strip(), val.strip())


def _read_yaml_file(config_path: str) -> Dict[str, Any]:
    """Reads YAML file using PyYAML if installed, or simple parser fallback."""
    path = Path(config_path)
    if not path.exists():
        raise ConfigError(
            f"Configuration file '{config_path}' not found. "
            f"Please create '{config_path}' or copy from 'config.example.yaml'."
        )

    if HAS_YAML and yaml is not None:
        try:
            with open(path, "r", encoding="utf-8") as f:
                data = yaml.safe_load(f)
                if not isinstance(data, dict):
                    raise ConfigError(f"Root of YAML file '{config_path}' must be a mapping/object.")
                return data
        except yaml.YAMLError as exc:
            raise ConfigError(f"Malformed YAML in '{config_path}': {exc}") from exc
    else:
        # Fallback simple parser for basic yaml structure if PyYAML is not installed
        return _fallback_yaml_parser(path)



def _fallback_yaml_parser(path: Path) -> Dict[str, Any]:
    """Lightweight fallback YAML reader for simple nested key-value structures."""
    data: Dict[str, Any] = {}
    current_section = None

    with open(path, "r", encoding="utf-8") as f:
        for line_num, line in enumerate(f, start=1):
            line_str = line.strip()
            if not line_str or line_str.startswith("#"):
                continue

            if not line.startswith(" ") and ":" in line_str:
                section_name = line_str.split(":", 1)[0].strip()
                current_section = {}
                data[section_name] = current_section
            elif line.startswith("  ") and ":" in line_str and current_section is not None:
                key, val = line_str.split(":", 1)
                key = key.strip()
                val = val.split("#")[0].strip().strip('"').strip("'")
                # Parse numeric values if applicable
                if val.isdigit():
                    parsed_val: Any = int(val)
                else:
                    parsed_val = val
                current_section[key] = parsed_val

    return data


def load_config(config_path: str = "config.yaml", env_path: str = ".env") -> Config:
    """Loads, merges, and validates project configuration.

    Args:
        config_path: Path to YAML configuration file.
        env_path: Path to environment variables file (.env).

    Returns:
        Validated Config dataclass instance.

    Raises:
        ConfigError: If config file is missing, malformed, or fails validation.
    """
    # 1. Resolve environment variables from .env
    _load_env_file(env_path)

    # 2. Parse base YAML config
    raw_config = _read_yaml_file(config_path)

    # 3. Verify top-level sections
    if "app" not in raw_config or not isinstance(raw_config["app"], dict):
        raise ConfigError(f"Missing required 'app' section in '{config_path}'.")
    if "logging" not in raw_config or not isinstance(raw_config["logging"], dict):
        raise ConfigError(f"Missing required 'logging' section in '{config_path}'.")

    raw_app = raw_config["app"]
    raw_logging = raw_config["logging"]
    raw_http = raw_config.get("http", {})
    raw_db = raw_config.get("database", {})
    raw_discord = raw_config.get("discord", {})

    # 4. Resolve environment overrides (secrets or environment-specific values)
    app_env = os.getenv("APP_ENV", raw_app.get("env", "development")).lower()
    log_level = os.getenv("LOG_LEVEL", raw_logging.get("level", "INFO")).upper()

    app_name = str(raw_app.get("name", "")).strip()
    app_version = str(raw_app.get("version", "")).strip()

    log_dir = str(raw_logging.get("log_dir", "logs")).strip()
    log_filename = str(raw_logging.get("filename", "app.log")).strip()
    max_bytes = raw_logging.get("max_bytes", 5242880)
    backup_count = raw_logging.get("backup_count", 5)

    base_url = str(raw_http.get("base_url", "https://httpbin.org")).strip()
    timeout_seconds = raw_http.get("timeout_seconds", 10)
    user_agent = str(
        raw_http.get("user_agent", f"{app_name}/{app_version}")
    ).strip()

    db_path = os.getenv(
        "DATABASE_PATH",
        os.getenv("DB_PATH", str(raw_db.get("db_path", "data/pyro.db"))),
    ).strip()

    discord_enabled = bool(raw_discord.get("enabled", True))
    command_prefix = str(raw_discord.get("command_prefix", "!")).strip() or "!"
    bot_token = os.getenv("DISCORD_BOT_TOKEN", "").strip()
    guild_id = os.getenv(
        "DISCORD_GUILD_ID",
        str(raw_discord.get("guild_id", "1424416001306525760")),
    ).strip()
    strike_channel_id = os.getenv(
        "DISCORD_STRIKE_CHANNEL_ID",
        str(raw_discord.get("strike_channel_id", "1430927314769678491")),
    ).strip()
    linking_channel_id = os.getenv(
        "DISCORD_LINKING_CHANNEL_ID",
        str(raw_discord.get("linking_channel_id", "1425909651232264364")),
    ).strip()
    applications_channel_id = os.getenv(
        "DISCORD_APPLICATIONS_CHANNEL_ID",
        str(raw_discord.get("applications_channel_id", "1517511064625877012")),
    ).strip()
    officer_role_id = os.getenv(
        "DISCORD_OFFICER_ROLE_ID",
        str(raw_discord.get("officer_role_id", "1424425050102042644")),
    ).strip()
    harbor_channel_id = os.getenv(
        "DISCORD_HARBOR_CHANNEL_ID",
        str(raw_discord.get("harbor_channel_id", "1424416002548170827")),
    ).strip()
    spirit_realm_channel_id = os.getenv(
        "DISCORD_SPIRIT_REALM_CHANNEL_ID",
        str(raw_discord.get("spirit_realm_channel_id", "1563919418302664844")),
    ).strip()
    enable_members_intent_raw = os.getenv(
        "DISCORD_ENABLE_MEMBERS_INTENT",
        str(raw_discord.get("enable_members_intent", "false")),
    ).strip().lower()
    enable_members_intent = enable_members_intent_raw in ("true", "1", "yes")
    personnel_stats_channel_id = os.getenv(
        "DISCORD_PERSONNEL_STATS_CHANNEL_ID",
        str(raw_discord.get("personnel_stats_channel_id", "")),
    ).strip()
    fines_channel_id = os.getenv(
        "DISCORD_FINES_CHANNEL_ID",
        str(raw_discord.get("fines_channel_id", "")),
    ).strip()
    applications_check_interval_seconds = int(
        os.getenv(
            "APPLICATIONS_CHECK_INTERVAL_SECONDS",
            raw_discord.get("applications_check_interval_seconds", 300),
        )
    )
    colosseum_channel_id = os.getenv(
        "DISCORD_COLOSSEUM_CHANNEL_ID",
        str(raw_discord.get("colosseum_channel_id", "")),
    ).strip()
    radar_channel_id = os.getenv(
        "DISCORD_RADAR_CHANNEL_ID",
        str(raw_discord.get("radar_channel_id", "")),
    ).strip()
    radar_wave3_channel_id = os.getenv(
        "DISCORD_RADAR_WAVE3_CHANNEL_ID",
        str(raw_discord.get("radar_wave3_channel_id", "")),
    ).strip()
    radar_wave3_ping_role_id = os.getenv(
        "DISCORD_RADAR_WAVE3_PING_ROLE_ID",
        str(raw_discord.get("radar_wave3_ping_role_id", "")),
    ).strip()
    radar_olympus_channel_id = os.getenv(
        "DISCORD_RADAR_OLYMPUS_CHANNEL_ID",
        str(raw_discord.get("radar_olympus_channel_id", "")),
    ).strip()
    radar_olympus_ping_role_id = os.getenv(
        "DISCORD_RADAR_OLYMPUS_PING_ROLE_ID",
        str(raw_discord.get("radar_olympus_ping_role_id", "")),
    ).strip()
    dungeon_channel_id = os.getenv(
        "DISCORD_DUNGEON_CHANNEL_ID",
        str(raw_discord.get("dungeon_channel_id", "")),
    ).strip()


    # 5. Fail-Fast Validation Checks
    if not app_name:
        raise ConfigError("Invalid configuration: 'app.name' cannot be empty.")

    if not app_version:
        raise ConfigError("Invalid configuration: 'app.version' cannot be empty.")

    if not db_path:
        raise ConfigError("Invalid configuration: 'database.db_path' cannot be empty.")

    if app_env not in ALLOWED_ENVIRONMENTS:
        allowed = ", ".join(sorted(ALLOWED_ENVIRONMENTS))
        raise ConfigError(
            f"Invalid environment '{app_env}'. Allowed options are: {allowed}."
        )

    if log_level not in ALLOWED_LOG_LEVELS:
        allowed = ", ".join(sorted(ALLOWED_LOG_LEVELS))
        raise ConfigError(
            f"Invalid log level '{log_level}'. Allowed options are: {allowed}."
        )

    if not isinstance(max_bytes, int) or max_bytes <= 0:
        raise ConfigError(
            f"Invalid 'logging.max_bytes' ({max_bytes}). Must be a positive integer."
        )

    if not isinstance(backup_count, int) or backup_count < 0:
        raise ConfigError(
            f"Invalid 'logging.backup_count' ({backup_count}). Must be a non-negative integer."
        )

    if not isinstance(timeout_seconds, (int, float)) or timeout_seconds <= 0:
        raise ConfigError(
            f"Invalid 'http.timeout_seconds' ({timeout_seconds}). Must be a positive number."
        )

    # 6. Instantiate immutable config objects
    app_config = AppConfig(name=app_name, version=app_version, env=app_env)
    logging_config = LoggingConfig(
        level=log_level,
        log_dir=log_dir,
        filename=log_filename,
        max_bytes=max_bytes,
        backup_count=backup_count,
    )
    http_config = HttpConfig(
        base_url=base_url,
        timeout_seconds=int(timeout_seconds),
        user_agent=user_agent,
    )
    database_config = DatabaseConfig(db_path=db_path)
    discord_config = DiscordConfig(
        enabled=discord_enabled,
        command_prefix=command_prefix,
        token=bot_token,
        guild_id=guild_id,
        strike_channel_id=strike_channel_id,
        linking_channel_id=linking_channel_id,
        applications_channel_id=applications_channel_id,
        officer_role_id=officer_role_id,
        harbor_channel_id=harbor_channel_id,
        spirit_realm_channel_id=spirit_realm_channel_id,
        enable_members_intent=enable_members_intent,
        personnel_stats_channel_id=personnel_stats_channel_id,
        fines_channel_id=fines_channel_id,
        applications_check_interval_seconds=applications_check_interval_seconds,
        colosseum_channel_id=colosseum_channel_id,
        radar_channel_id=radar_channel_id,
        radar_wave3_channel_id=radar_wave3_channel_id,
        radar_wave3_ping_role_id=radar_wave3_ping_role_id,
        radar_olympus_channel_id=radar_olympus_channel_id,
        radar_olympus_ping_role_id=radar_olympus_ping_role_id,
        dungeon_channel_id=dungeon_channel_id,
    )




    return Config(
        app=app_config,
        logging=logging_config,
        http=http_config,
        database=database_config,
        discord=discord_config,
    )

