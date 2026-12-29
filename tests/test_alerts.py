import asyncio
import json
import urllib.error

import pytest

from scarp_shield.alerts import dispatcher as dispatcher_module
from scarp_shield.alerts.base import format_alert
from scarp_shield.alerts.dispatcher import AlertDispatcher

UPGRADE = {
    "event_type": "ADMIN: upgradeTo()",
    "contract": "Vault",
    "chain": "base",
    "severity": "CRITICAL",
    "tx_hash": "0xabc",
}
TRANSFER = {**UPGRADE, "event_type": "Transfer", "severity": "INFO"}


class Channel:
    def __init__(self, error=None):
        self.messages = []
        self.error = error

    async def send(self, message, metadata=None):
        if self.error:
            raise self.error
        self.messages.append(message)


@pytest.fixture
def channel():
    return Channel()


@pytest.fixture
def dispatcher(channel):
    built = AlertDispatcher({})
    built.backends = [("test", channel)]
    return built


@pytest.fixture
def requests(monkeypatch):
    sent = []
    monkeypatch.setattr("urllib.request.urlopen", lambda request, timeout: sent.append(request))
    return sent


def send(name, settings, metadata=UPGRADE):
    backend = dispatcher_module.BACKENDS[name](settings)
    asyncio.run(backend.send("upgraded", metadata))


def test_console_is_used_when_nothing_is_enabled():
    assert AlertDispatcher({}).list_enabled() == ["console"]


def test_repeats_are_held_back_for_a_minute(dispatcher, channel, monkeypatch):
    clock = [1000.0]
    monkeypatch.setattr(dispatcher_module.time, "time", lambda: clock[0])

    asyncio.run(dispatcher.dispatch("first", TRANSFER))
    asyncio.run(dispatcher.dispatch("repeat", TRANSFER))
    asyncio.run(dispatcher.dispatch("another contract", {**TRANSFER, "contract": "Token"}))
    clock[0] += AlertDispatcher.DEDUP_WINDOW
    asyncio.run(dispatcher.dispatch("a minute later", TRANSFER))

    assert channel.messages == ["first", "another contract", "a minute later"]


def test_critical_alerts_are_never_held_back(dispatcher, channel):
    asyncio.run(dispatcher.dispatch("one", UPGRADE))
    asyncio.run(dispatcher.dispatch("two", UPGRADE))

    assert channel.messages == ["one", "two"]


def test_one_failing_channel_does_not_stop_the_others(dispatcher, channel):
    dispatcher.backends.insert(0, ("broken", Channel(error=RuntimeError("down"))))

    asyncio.run(dispatcher.dispatch("upgraded", UPGRADE))

    assert channel.messages == ["upgraded"]


@pytest.mark.parametrize("name", ["discord", "slack"])
def test_webhooks_get_the_event_and_an_explorer_link(requests, name):
    send(name, {"webhook_url": "https://hooks.example/a"})

    [request] = requests
    assert request.full_url == "https://hooks.example/a"
    body = json.dumps(json.loads(request.data))
    assert "ADMIN: upgradeTo()" in body
    assert "https://basescan.org/tx/0xabc" in body


@pytest.mark.parametrize("name", ["discord", "slack"])
@pytest.mark.parametrize("url", ["", "http://hooks.example/a"])
def test_webhooks_need_https(requests, name, url):
    send(name, {"webhook_url": url})

    assert requests == []


def test_telegram_sends_the_message_to_the_chat(requests):
    send("telegram", {"bot_token": "123:abc", "chat_id": "42"})
    send("telegram", {"bot_token": "123:abc", "chat_id": ""})

    [request] = requests
    assert request.full_url == "https://api.telegram.org/bot123:abc/sendMessage"
    assert json.loads(request.data) == {"chat_id": "42", "text": "upgraded"}


def test_an_unreachable_webhook_does_not_raise(monkeypatch, capsys):
    def refuse(request, timeout):
        raise urllib.error.URLError("refused")

    monkeypatch.setattr("urllib.request.urlopen", refuse)
    send("discord", {"webhook_url": "https://hooks.example/a"})

    assert "Discord alert failed" in capsys.readouterr().out


def test_email_goes_over_tls_to_every_recipient(monkeypatch):
    steps = []

    class Server:
        def __init__(self, host, port, timeout):
            steps.append(("connect", host, port))

        def __enter__(self):
            return self

        def __exit__(self, *error):
            return False

        def starttls(self, context):
            steps.append(("tls", context.check_hostname))

        def login(self, user, password):
            steps.append(("login", user))

        def sendmail(self, sender, recipients, body):
            steps.append(("send", sender, recipients))

    monkeypatch.setattr("smtplib.SMTP", Server)
    send("email", {
        "smtp_host": "mail.example", "smtp_port": 587, "smtp_user": "watch",
        "smtp_password": "x", "from_address": "a@example.com",
        "to_addresses": ["b@example.com", "c@example.com"],
    })

    assert steps == [
        ("connect", "mail.example", 587),
        ("tls", True),
        ("login", "watch"),
        ("send", "a@example.com", ["b@example.com", "c@example.com"]),
    ]


@pytest.mark.parametrize("event, severity", [
    ("OwnershipTransferred", "CRITICAL"), ("Approval", "WARNING"), ("Transfer", "INFO"),
])
def test_severity_follows_the_event(event, severity):
    assert f"Severity: {severity}" in format_alert(event, "Vault", "")
