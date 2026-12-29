# ScarpShield - Official monitoring tool for CounterScarp.io
# https://counterscarp.io

import copy
import json
import os
from pathlib import Path
from dataclasses import dataclass, field

from web3 import Web3

# Resolve config relative to project root (where main.py lives)
PROJECT_ROOT = Path(__file__).resolve().parent.parent
CONFIG_FILE = PROJECT_ROOT / "config.json"
ENV_FILE = PROJECT_ROOT / ".env"


@dataclass
class AlertChannelConfig:
    """Configuration for a single alert channel."""
    enabled: bool = False
    settings: dict = field(default_factory=dict)


@dataclass
class ContractEntry:
    """A monitored contract."""
    address: str
    label: str = ""
    chain: str = "ethereum"
    events: list = field(default_factory=lambda: ["Transfer", "OwnershipTransferred"])


DEFAULT_CONFIG = {
    "project": "CounterScarp.io",
    "tool": "ScarpShield",
    "version": "0.1.0",
    "contracts": [],
    "rpc_endpoints": {
        "ethereum": "https://ethereum-rpc.publicnode.com",
        "polygon": "https://polygon-bor-rpc.publicnode.com",
        "bsc": "https://bsc-rpc.publicnode.com",
        "arbitrum": "https://arb1.arbitrum.io/rpc",
        "base": "https://base-rpc.publicnode.com",
    },
    "poll_interval_seconds": 15,
    "alerts": {
        "console": {
            "enabled": True,
            "settings": {}
        },
        "email": {
            "enabled": False,
            "settings": {
                "smtp_host": "",
                "smtp_port": 587,
                "smtp_user": "",
                "smtp_password": "",
                "from_address": "",
                "to_addresses": []
            }
        },
        "discord": {
            "enabled": False,
            "settings": {
                "webhook_url": ""
            }
        },
        "slack": {
            "enabled": False,
            "settings": {
                "webhook_url": ""
            }
        },
        "telegram": {
            "enabled": False,
            "settings": {
                "bot_token": "",
                "chat_id": ""
            }
        }
    },
    "filters": {
        "min_transfer_value": 0.0,
        "watch_admin_events": True,
        "watch_large_transfers": True,
        "watch_approvals": True
    }
}

KNOWN_CHAINS = {"ethereum", "polygon", "bsc", "arbitrum", "base"}
ALERT_CHANNELS = set(DEFAULT_CONFIG["alerts"].keys())


def _default_config_copy() -> dict:
    """Return an isolated deep copy of default config."""
    return copy.deepcopy(DEFAULT_CONFIG)


def _merge_defaults(config: dict) -> dict:
    """Merge a potentially partial config onto defaults."""
    merged = _default_config_copy()
    if not isinstance(config, dict):
        return merged

    # Top-level scalar values
    for key in ("project", "tool", "version", "poll_interval_seconds"):
        if key in config:
            merged[key] = config[key]

    # Collections
    if isinstance(config.get("contracts"), list):
        merged["contracts"] = config["contracts"]
    if isinstance(config.get("rpc_endpoints"), dict):
        merged["rpc_endpoints"].update(config["rpc_endpoints"])
    if isinstance(config.get("filters"), dict):
        merged["filters"].update(config["filters"])
        # The dashboard used to save this filter under a name the monitor ignored
        legacy = merged["filters"].pop("min_transfer_value_eth", None)
        if legacy and not merged["filters"]["min_transfer_value"]:
            merged["filters"]["min_transfer_value"] = legacy

    # Alerts with per-channel settings
    if isinstance(config.get("alerts"), dict):
        for channel, payload in config["alerts"].items():
            if channel not in ALERT_CHANNELS or not isinstance(payload, dict):
                continue
            if "enabled" in payload:
                merged["alerts"][channel]["enabled"] = bool(payload["enabled"])
            if isinstance(payload.get("settings"), dict):
                merged["alerts"][channel]["settings"].update(payload["settings"])

    return merged


def load_config() -> dict:
    """Load config from config.json, creating default if missing."""
    if CONFIG_FILE.exists():
        try:
            raw = json.loads(CONFIG_FILE.read_text(encoding="utf-8"))
            return _merge_defaults(raw)
        except json.JSONDecodeError:
            print("[!] config.json is malformed. Loading defaults.")
            return _default_config_copy()
    return _default_config_copy()


def save_config(config: dict) -> None:
    """Save config to config.json atomically with restrictive permissions."""
    normalized = _merge_defaults(config)
    payload = json.dumps(normalized, indent=2)

    tmp_path = CONFIG_FILE.with_suffix(".tmp")
    with open(tmp_path, "w", encoding="utf-8") as f:
        f.write(payload)
        f.flush()
        os.fsync(f.fileno())
    os.replace(tmp_path, CONFIG_FILE)

    # Best effort hardening for sensitive settings (no-op on unsupported FS).
    try:
        os.chmod(CONFIG_FILE, 0o600)
    except OSError:
        pass


def get_enabled_alerts(config: dict) -> list[str]:
    """Return list of enabled alert channel names."""
    alerts = config.get("alerts", {})
    return [name for name, channel in alerts.items() if channel.get("enabled")]


def get_rpc_url(config: dict, chain: str) -> str:
    """Get RPC endpoint for a given chain."""
    endpoints = config.get("rpc_endpoints", {})
    return endpoints.get(chain, endpoints.get("ethereum", DEFAULT_CONFIG["rpc_endpoints"]["ethereum"]))


def add_contract(config: dict, address: str, label: str = "", chain: str = "ethereum") -> dict:
    """Add a contract to the watchlist."""
    chain = str(chain).lower().strip()
    if chain not in KNOWN_CHAINS:
        raise ValueError(
            f"Unsupported chain '{chain}'. Allowed: {', '.join(sorted(KNOWN_CHAINS))}"
        )

    # Validate and checksum the address
    try:
        address = Web3.to_checksum_address(address)
    except (ValueError, Exception):
        raise ValueError(f"Invalid Ethereum address: {address}")

    entry = {
        "address": address,
        "label": label or address[:10],
        "chain": chain,
        "events": ["Transfer", "OwnershipTransferred", "Approval"]
    }
    # Avoid duplicates
    existing = [c["address"].lower() for c in config.get("contracts", [])]
    if address.lower() not in existing:
        config.setdefault("contracts", []).append(entry)
    return config


def remove_contract(config: dict, address: str) -> dict:
    """Remove a contract from the watchlist."""
    config["contracts"] = [
        c for c in config.get("contracts", [])
        if c["address"].lower() != address.lower()
    ]
    return config


def configure_alert(config: dict, channel: str, enabled: bool, **settings) -> dict:
    """Enable/disable and configure an alert channel."""
    channel = str(channel).lower().strip()
    if channel not in ALERT_CHANNELS:
        raise ValueError(
            f"Unsupported alert channel '{channel}'. Allowed: {', '.join(sorted(ALERT_CHANNELS))}"
        )

    if channel not in config.get("alerts", {}):
        config.setdefault("alerts", {})[channel] = {"enabled": False, "settings": {}}
    config["alerts"][channel]["enabled"] = enabled
    if settings:
        config["alerts"][channel]["settings"].update(settings)
    return config
