import re

import pytest
from typer.testing import CliRunner

from conftest import VAULT
from scarp_shield import config
from scarp_shield.cli import app as cli
from scarp_shield.gui import create_app

HOOK = "https://hooks.example/secret"
SAME_ORIGIN = {"Origin": "http://localhost"}


@pytest.fixture
def client():
    return create_app(password="correct horse").test_client()


@pytest.fixture
def signed_in(client):
    client.post("/login", data={"password": "correct horse"})
    with client.session_transaction() as session:
        client.headers = {**SAME_ORIGIN, "X-CSRF-Token": session["csrf_token"]}
    return client


@pytest.fixture
def discord():
    settings = config.load_config()
    config.configure_alert(settings, "discord", True, webhook_url=HOOK)
    config.save_config(settings)


@pytest.mark.parametrize("path", ["/", "/settings", "/api/config", "/api/alerts", "/api/logs", "/api/events/stream"])
def test_pages_and_data_need_a_login(client, path):
    response = client.get(path)

    assert response.status_code == 302
    assert response.location == "/login"


def test_the_dashboard_works_without_a_password():
    client = create_app().test_client()

    for path in ("/", "/contracts", "/alerts", "/logs", "/settings"):
        assert client.get(path).status_code == 200

    with client.session_transaction() as session:
        headers = {**SAME_ORIGIN, "X-CSRF-Token": session["csrf_token"]}
    added = client.post("/api/contracts", json={"address": VAULT}, headers=headers)
    assert added.status_code in (200, 201)
    assert client.post("/api/contracts", json={"address": VAULT}).status_code == 403


def test_a_wrong_password_is_refused(client):
    assert client.post("/login", data={"password": "guess"}).status_code == 401
    assert client.get("/").status_code == 302


@pytest.mark.parametrize("change", [
    {"Origin": "https://evil.example"},
    {"Origin": None},
    {"X-CSRF-Token": None},
    {"X-CSRF-Token": "guess"},
])
def test_changes_need_our_own_page_and_its_token(signed_in, change):
    headers = {k: v for k, v in {**signed_in.headers, **change}.items() if v is not None}

    response = signed_in.post("/api/contracts", json={"address": VAULT}, headers=headers)

    assert response.status_code == 403
    assert config.load_config()["contracts"] == []


def test_add_and_remove_a_contract(signed_in):
    added = signed_in.post("/api/contracts", json={"address": VAULT, "chain": "base"}, headers=signed_in.headers)
    refused = signed_in.post("/api/contracts", json={"address": "0x12"}, headers=signed_in.headers)

    assert (added.status_code, refused.status_code) == (200, 400)
    assert [entry["address"] for entry in signed_in.get("/api/contracts").json] == [VAULT]

    signed_in.delete(f"/api/contracts/{VAULT}", headers=signed_in.headers)
    assert signed_in.get("/api/contracts").json == []


def test_saving_settings_keeps_the_stored_secrets(signed_in, discord, saved):
    """The settings page posts back the whole config it was given, placeholders included."""
    shown = signed_in.get("/api/config").json
    assert shown["alerts"]["discord"]["settings"]["webhook_url"] == "********"

    response = signed_in.post(
        "/api/config", json={**shown, "poll_interval_seconds": 30}, headers=signed_in.headers
    )

    assert response.status_code == 200
    assert saved()["poll_interval_seconds"] == 30
    assert saved()["alerts"]["discord"] == {"enabled": True, "settings": {"webhook_url": HOOK}}


def email(**changes):
    return {
        "smtp_host": "mail.example", "smtp_port": 587, "smtp_user": "watch",
        "smtp_password": "hunter2", "from_address": "a@example.com",
        "to_addresses": ["b@example.com"], **changes,
    }


@pytest.fixture
def every_secret(discord):
    settings = config.load_config()
    config.configure_alert(settings, "slack", True, webhook_url=HOOK)
    config.configure_alert(settings, "telegram", True, bot_token="123:secret", chat_id="42")
    config.configure_alert(settings, "email", True, **email())
    config.save_config(settings)


@pytest.mark.parametrize("path", ["/api/alerts", "/api/config"])
def test_stored_secrets_never_leave_the_server(signed_in, every_secret, path):
    page = signed_in.get(path).text

    for secret in (HOOK, "123:secret", "hunter2"):
        assert secret not in page
    assert page.count("********") == 4
    assert "mail.example" in page


def test_the_alerts_page_saves_without_retyping_the_secret(signed_in, every_secret, saved):
    shown = signed_in.get("/api/alerts").json
    for channel in ("discord", "slack", "telegram", "email"):
        response = signed_in.post(
            f"/api/setup/{channel}", json=shown[channel]["settings"], headers=signed_in.headers
        )
        assert response.status_code == 200

    stored = saved()["alerts"]
    assert stored["discord"]["settings"]["webhook_url"] == HOOK
    assert stored["slack"]["settings"]["webhook_url"] == HOOK
    assert stored["telegram"]["settings"]["bot_token"] == "123:secret"
    assert stored["email"]["settings"] == email()


def test_a_new_mail_server_needs_the_password_again(signed_in, every_secret, saved):
    """Otherwise a test alert would hand the stored password to any server named here."""
    moved = email(smtp_host="evil.example", smtp_password="********")
    whole = signed_in.get("/api/config").json
    whole["alerts"]["email"]["settings"] = moved

    for path, payload in (("/api/setup/email", moved), ("/api/config", whole)):
        response = signed_in.post(path, json=payload, headers=signed_in.headers)
        assert response.status_code == 400
        assert "SMTP password" in response.json["error"]
    assert saved()["alerts"]["email"]["settings"] == email()

    moved["smtp_password"] = "new"
    assert signed_in.post("/api/setup/email", json=moved, headers=signed_in.headers).status_code == 200
    assert saved()["alerts"]["email"]["settings"]["smtp_host"] == "evil.example"


def test_a_secret_can_still_be_changed_or_cleared(signed_in, discord, saved):
    shown = signed_in.get("/api/config").json
    for value in ("https://hooks.example/new", ""):
        shown["alerts"]["discord"]["settings"]["webhook_url"] = value
        signed_in.post("/api/config", json=shown, headers=signed_in.headers)
        assert saved()["alerts"]["discord"]["settings"]["webhook_url"] == value


@pytest.mark.parametrize("payload", [
    {"poll_interval_seconds": 0},
    {"poll_interval_seconds": "15"},
    {"alerts": []},
    {"shell": "id"},
])
def test_bad_settings_are_refused(signed_in, payload):
    assert signed_in.post("/api/config", json=payload, headers=signed_in.headers).status_code == 400


def test_the_alerts_page_saves_the_filter_the_monitor_reads(signed_in):
    page = signed_in.get("/alerts").text
    names = set(re.findall(r"min_transfer_value\w*", page))

    assert names == {"min_transfer_value"}


def test_the_command_line_manages_the_watch_list(saved):
    run = CliRunner().invoke

    assert run(cli, ["add", VAULT, "--label", "Vault", "--chain", "base"]).exit_code == 0
    assert run(cli, ["add", "0x12"]).exit_code == 1
    assert f"[base] Vault - {VAULT}" in run(cli, ["list"]).output
    assert run(cli, ["enable-alert", "pager"]).exit_code == 1
    assert run(cli, ["remove", VAULT]).exit_code == 0
    assert saved()["contracts"] == []
