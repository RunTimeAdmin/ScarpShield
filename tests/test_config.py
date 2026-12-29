import json

import pytest

from conftest import OTHER, VAULT
from scarp_shield import config


def test_missing_and_malformed_files_give_the_defaults(isolated):
    assert config.load_config() == config.DEFAULT_CONFIG

    (isolated / "config.json").write_text("{not json", encoding="utf-8")
    assert config.load_config() == config.DEFAULT_CONFIG


def test_a_partial_file_is_filled_in_from_the_defaults(isolated):
    (isolated / "config.json").write_text(json.dumps({
        "poll_interval_seconds": 60,
        "rpc_endpoints": {"base": "https://base.example"},
        "alerts": {"discord": {"enabled": True}, "pager": {"enabled": True}},
    }), encoding="utf-8")

    loaded = config.load_config()

    assert loaded["poll_interval_seconds"] == 60
    assert loaded["rpc_endpoints"]["base"] == "https://base.example"
    assert loaded["rpc_endpoints"]["bsc"] == config.DEFAULT_CONFIG["rpc_endpoints"]["bsc"]
    assert loaded["alerts"]["discord"] == {"enabled": True, "settings": {"webhook_url": ""}}
    assert "pager" not in loaded["alerts"]


def test_loading_never_changes_the_defaults():
    config.add_contract(config.load_config(), VAULT)

    assert config.DEFAULT_CONFIG["contracts"] == []


def test_the_dashboards_old_minimum_transfer_name_is_carried_over(isolated, saved):
    (isolated / "config.json").write_text(json.dumps(
        {"filters": {"min_transfer_value": 0.0, "min_transfer_value_eth": 25}}
    ), encoding="utf-8")

    config.save_config(config.load_config())

    assert saved()["filters"]["min_transfer_value"] == 25
    assert "min_transfer_value_eth" not in saved()["filters"]


def test_contracts_are_checksummed_and_added_once():
    settings = config.load_config()
    config.add_contract(settings, VAULT.lower(), "Vault", " Base ")
    config.add_contract(settings, VAULT, "Again")

    [entry] = settings["contracts"]
    assert (entry["address"], entry["label"], entry["chain"]) == (VAULT, "Vault", "base")


@pytest.mark.parametrize("address, chain", [("0x1234", "ethereum"), ("", "ethereum"), (VAULT, "solana")])
def test_bad_contracts_are_refused(address, chain):
    settings = config.load_config()

    with pytest.raises(ValueError):
        config.add_contract(settings, address, chain=chain)
    assert settings["contracts"] == []


def test_removing_a_contract_ignores_case():
    settings = config.load_config()
    config.add_contract(settings, VAULT)
    config.add_contract(settings, OTHER)

    config.remove_contract(settings, VAULT.lower())

    assert [entry["address"] for entry in settings["contracts"]] == [OTHER]


def test_alert_channels():
    settings = config.load_config()
    config.configure_alert(settings, "Slack", True, webhook_url="https://hooks.example/a")

    assert config.get_enabled_alerts(settings) == ["console", "slack"]
    with pytest.raises(ValueError):
        config.configure_alert(settings, "pager", True)
