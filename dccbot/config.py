"""Configuration loading, normalization, and validation helpers."""

import json
import logging
from typing import Any

from dccbot.extract import SUPPORTED_FORMATS

logger = logging.getLogger(__name__)


def _require_key_type(config: dict[str, Any], key: str, expected: type | tuple[type, ...], message: str) -> None:
    """Require a config key to have the expected type when present."""
    if key in config and not isinstance(config[key], expected):
        raise ValueError(message)


def _validate_numeric_transfer_keys(config: dict[str, Any]) -> None:
    """Validate numeric transfer and timeout settings."""
    for key in (
        "server_idle_timeout",
        "channel_idle_timeout",
        "resume_timeout",
        "transfer_list_timeout",
        "send_queue_delay",
        "send_queue_cooldown",
        "send_queue_max_wait",
    ):
        _require_key_type(config, key, (int, float), f"'{key}' must be a number")


def _validate_integer_transfer_keys(config: dict[str, Any]) -> None:
    """Validate integer transfer settings."""
    for key in ("max_file_size", "send_queue_max_concurrent"):
        _require_key_type(config, key, int, f"'{key}' must be an integer")


def _validate_processing_integer_keys(config: dict[str, Any]) -> None:
    """Validate integer post-processing and reconnect settings."""
    for key in ("auto_extract_max_depth", "reconnect_max_attempts"):
        _require_key_type(config, key, int, f"'{key}' must be an integer")


def _validate_auto_extract_bool_keys(config: dict[str, Any]) -> None:
    """Validate boolean auto-extraction settings."""
    for key in ("auto_extract", "auto_extract_delete_archives", "auto_extract_flatten"):
        _require_key_type(config, key, bool, f"'{key}' must be a boolean")


def _validate_auto_extract_formats(config: dict[str, Any]) -> None:
    """Validate the enabled archive formats."""
    if "auto_extract_formats" not in config:
        return
    formats = config["auto_extract_formats"]
    if not isinstance(formats, list) or not all(isinstance(f, str) for f in formats):
        raise ValueError("'auto_extract_formats' must be a list of strings")
    unknown = sorted(set(formats) - SUPPORTED_FORMATS)
    if unknown:
        raise ValueError(f"'auto_extract_formats' contains unsupported formats: {', '.join(unknown)} (supported: {', '.join(sorted(SUPPORTED_FORMATS))})")


def _validate_allowed_mimetypes(config: dict[str, Any]) -> None:
    """Validate the optional MIME type allowlist."""
    if "allowed_mimetypes" in config and config["allowed_mimetypes"] is not None and not isinstance(config["allowed_mimetypes"], list):
        raise ValueError("'allowed_mimetypes' must be a list")


def validate_transfer_keys(config: dict[str, Any]) -> None:
    """Validate types for transfer-related config keys."""
    _validate_numeric_transfer_keys(config)
    _validate_integer_transfer_keys(config)
    _validate_auto_extract_bool_keys(config)
    _validate_processing_integer_keys(config)
    _validate_auto_extract_formats(config)
    _validate_allowed_mimetypes(config)


def normalize_server_config(server_config: dict[str, Any]) -> None:
    """Normalize case-insensitive values inside a single server config block."""
    if not isinstance(server_config, dict):
        return
    for key in ("rewrite_to_ssend", "channels"):
        value = server_config.get(key)
        if value is None:
            continue
        if not isinstance(value, list) or not all(isinstance(c, str) for c in value):
            raise ValueError(f"'{key}' must be a list of strings")
        server_config[key] = [c.lower() for c in value]
    if "also_join" in server_config:
        also_join = server_config["also_join"]
        if not isinstance(also_join, dict):
            raise ValueError("'also_join' must be a dictionary")
        normalized: dict[str, list[str]] = {}
        for k, v in also_join.items():
            if not isinstance(k, str) or not isinstance(v, list) or not all(isinstance(c, str) for c in v):
                raise ValueError("'also_join' must map strings to lists of strings")
            normalized[k.lower()] = [c.lower() for c in v]
        server_config["also_join"] = normalized


def normalize_servers(config: dict[str, Any]) -> None:
    """Lowercase server-related keys and normalize each server config."""
    if "servers" in config and isinstance(config["servers"], dict):
        config["servers"] = {k.lower(): v for k, v in config["servers"].items()}

    if "ssend_map" in config and isinstance(config["ssend_map"], dict):
        config["ssend_map"] = {k.lower(): v for k, v in config["ssend_map"].items()}

    for server_config in config.get("servers", {}).values():
        normalize_server_config(server_config)

    if isinstance(config.get("default_server_config"), dict):
        normalize_server_config(config["default_server_config"])


def normalize_download_path(config: dict[str, Any]) -> None:
    """Handle the deprecated download_path key and apply the default."""
    if "default_download_path" not in config and "download_path" in config:
        config["default_download_path"] = config["download_path"]
        logger.warning("Config key 'download_path' is deprecated; use 'default_download_path'.")

    if "default_download_path" not in config:
        config["default_download_path"] = "./downloads"


def normalize_http_config(config: dict[str, Any]) -> None:
    """Normalize legacy http keys and validate http key types."""
    http_config = config.get("http")
    if http_config is None:
        return
    if not isinstance(http_config, dict):
        raise ValueError("'http' must be a dictionary if provided")

    for legacy, current in (("bind_addr", "host"), ("bind_port", "port")):
        if current not in http_config and legacy in http_config:
            http_config[current] = http_config[legacy]
            logger.warning("Config key 'http.%s' is deprecated; use 'http.%s'.", legacy, current)

    if "host" in http_config and not isinstance(http_config["host"], str):
        raise ValueError("'http.host' must be a string")
    if "port" in http_config and not isinstance(http_config["port"], int):
        raise ValueError("'http.port' must be an integer")
    if (
        "auth_token" in http_config
        and http_config["auth_token"] is not None
        and (
            not isinstance(http_config["auth_token"], str)
            or not http_config["auth_token"].strip()
            or http_config["auth_token"] != http_config["auth_token"].strip()
        )
    ):
        raise ValueError("'http.auth_token' must be a non-empty string without leading or trailing whitespace, or null")


def normalize_cert_keys(config: dict[str, Any]) -> None:
    """Validate the DCC certificate config keys."""
    for key in ("dcc_ssl_cert", "dcc_ssl_key"):
        if config.get(key) is not None and not isinstance(config[key], str):
            raise ValueError(f"'{key}' must be a string")


def normalize_config_contract(config: dict[str, Any]) -> None:
    """Normalize legacy config keys and validate key types."""
    normalize_servers(config)
    normalize_download_path(config)
    normalize_http_config(config)
    normalize_cert_keys(config)
    validate_transfer_keys(config)


def load_config_file(config_file: str) -> dict[str, Any]:
    """Load and normalize a JSON configuration file."""
    try:
        with open(config_file) as f:
            config = json.load(f)
        if "servers" not in config:
            raise ValueError("Missing 'servers' key in config")
        if not isinstance(config["servers"], dict):
            raise ValueError("'servers' must be a dictionary")

        normalize_config_contract(config)
        return config
    except Exception as e:
        logger.error("Error loading config: %s", e)
        raise
