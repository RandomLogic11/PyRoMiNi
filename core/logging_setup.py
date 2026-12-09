"""Logging setup for Ishmael.

Configures dual logging output:
1. Console output (stdout) with clean, readable formatting.
2. Rotating file output (logs/app.log) with detailed timestamps, module names, line numbers,
   and automatic log rotation to prevent infinite disk space usage.
"""

import logging
from logging.handlers import RotatingFileHandler
from pathlib import Path

from core.config import LoggingConfig

# Standard format strings
CONSOLE_FORMAT = "%(asctime)s [%(levelname)s] %(name)s: %(message)s"
CONSOLE_DATE_FORMAT = "%H:%M:%S"

FILE_FORMAT = "%(asctime)s [%(levelname)s] %(name)s (%(filename)s:%(lineno)d): %(message)s"
FILE_DATE_FORMAT = "%Y-%m-%d %H:%M:%S"


def setup_logging(log_config: LoggingConfig, app_name: str = "Ishmael") -> logging.Logger:
    """Initializes and configures the application logger.

    Args:
        log_config: Validated LoggingConfig instance.
        app_name: Name of the root application logger.

    Returns:
        Configured logging.Logger instance.
    """
    logger = logging.getLogger(app_name)
    logger.setLevel(getattr(logging, log_config.level))

    # Avoid duplicate handlers if setup_logging is called multiple times
    if logger.hasHandlers():
        logger.handlers.clear()

    # 1. Console Handler (stdout)
    console_handler = logging.StreamHandler()
    console_handler.setLevel(getattr(logging, log_config.level))
    console_formatter = logging.Formatter(fmt=CONSOLE_FORMAT, datefmt=CONSOLE_DATE_FORMAT)
    console_handler.setFormatter(console_formatter)
    logger.addHandler(console_handler)

    # 2. Rotating File Handler
    log_dir_path = Path(log_config.log_dir)
    log_dir_path.mkdir(parents=True, exist_ok=True)
    file_path = log_config.log_file_path

    file_handler = RotatingFileHandler(
        filename=file_path,
        maxBytes=log_config.max_bytes,
        backupCount=log_config.backup_count,
        encoding="utf-8",
    )
    file_handler.setLevel(getattr(logging, log_config.level))
    file_formatter = logging.Formatter(fmt=FILE_FORMAT, datefmt=FILE_DATE_FORMAT)
    file_handler.setFormatter(file_formatter)
    logger.addHandler(file_handler)

    # Do not propagate to root logger to maintain explicit handler scoping
    logger.propagate = False

    return logger
