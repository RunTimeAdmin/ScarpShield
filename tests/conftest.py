"""Fixtures: an isolated config, and a chain that answers JSON-RPC from memory."""
import json
import threading

import pytest
from web3 import Web3
from web3.providers.base import JSONBaseProvider

from scarp_shield import config as config_module
from scarp_shield import monitor

VAULT = "0x00000000000000000000000000000000000000A1"
OWNER = "0x00000000000000000000000000000000000000b2"
OTHER = "0x00000000000000000000000000000000000000C3"
SECRET_VARIABLES = (
    "SCARPSHIELD_DISCORD_WEBHOOK_URL",
    "SCARPSHIELD_SLACK_WEBHOOK_URL",
    "SCARPSHIELD_TELEGRAM_BOT_TOKEN",
    "SCARPSHIELD_TELEGRAM_CHAT_ID",
    "SCARPSHIELD_SMTP_USER",
    "SCARPSHIELD_SMTP_PASSWORD",
)


def topic(address):
    return "0x" + "0" * 24 + address[2:].lower()


class FakeChain(JSONBaseProvider):
    """Raw JSON-RPC answers, so web3 formats them exactly as it does a node's."""

    def __init__(self, extra_data="0x"):
        super().__init__()
        self.head = 100
        self.logs = []
        self.transactions = {}
        self.extra_data = extra_data
        self.calls = []
        self.fail = lambda method, params: None

    def add_log(self, event, topics, value=None, block=101):
        self.logs.append({
            "address": VAULT.lower(),
            "topics": [Web3.keccak(text=event).hex(), *topics],
            "data": "0x" if value is None else "0x" + format(value, "064x"),
            "blockNumber": hex(block),
            "transactionHash": "0x" + format(len(self.logs) + 1, "064x"),
            "transactionIndex": "0x0",
            "logIndex": "0x0",
            "blockHash": "0x" + "11" * 32,
            "removed": False,
        })

    def add_call(self, data, to=VAULT, block=101):
        self.transactions.setdefault(block, []).append({
            "hash": "0x" + format(block * 1000 + len(data), "064x"),
            "from": OWNER.lower(),
            "to": to and to.lower(),
            "input": data,
            "value": "0x0",
            "blockNumber": hex(block),
        })

    def make_request(self, method, params):
        """Answer a call. `fail` can raise, or return an error for the node to give."""
        self.calls.append((method, params))
        error = self.fail(method, params)
        if error:
            return {"jsonrpc": "2.0", "id": 1, "error": error}
        return {"jsonrpc": "2.0", "id": 1, "result": self.answer(method, params)}

    def answer(self, method, params):
        if method == "web3_clientVersion":
            return "fake/1"
        if method == "eth_chainId":
            return "0x1"
        if method == "eth_blockNumber":
            return hex(self.head)
        if method == "eth_call":  # decimals()
            return "0x" + format(6, "064x")
        if method == "eth_getLogs":
            first, last = int(params[0]["fromBlock"], 16), int(params[0]["toBlock"], 16)
            return [
                log for log in self.logs
                if first <= int(log["blockNumber"], 16) <= last
                and log["topics"][0] == params[0]["topics"][0]
            ]
        if method == "eth_getBlockByNumber":
            number = int(params[0], 16)
            return {
                "number": hex(number),
                "extraData": self.extra_data,
                "transactions": self.transactions.get(number, []),
            }
        raise AssertionError(f"unexpected call: {method}")


@pytest.fixture(autouse=True)
def isolated(tmp_path, monkeypatch):
    """Keep every test away from a real config, state file or alert channel."""
    monkeypatch.setattr(config_module, "CONFIG_FILE", tmp_path / "config.json")
    monkeypatch.setattr(monitor, "STATE_FILE", tmp_path / "state.json")
    monkeypatch.setattr(monitor, "_token_decimals", {})
    for name in SECRET_VARIABLES:
        monkeypatch.delenv(name, raising=False)
    return tmp_path


@pytest.fixture
def watch(monkeypatch):
    """Run the monitor over a chain's new blocks and return the alerts it raised.

    `then` holds what happens between one poll and the next. `restart` keeps the
    saved state from the run before.
    """

    def run(
        chain, new_head=101, filters=None, network="ethereum",
        then=(), restart=False, on_event=None,
    ):
        config = config_module.load_config()
        config["filters"].update(filters or {})
        config_module.add_contract(config, VAULT, "Vault", network)
        config_module.save_config(config)
        if not restart:
            monitor.save_state({"last_block": {network: chain.head}})
        chain.head = new_head
        between = list(then)
        monkeypatch.setattr(monitor.Web3, "HTTPProvider", lambda url, request_kwargs: chain)

        raised = []

        class Recorder:
            def __init__(self, config):
                pass

            def list_enabled(self):
                return ["recorder"]

            async def dispatch(self, message, metadata=None):
                raised.append({**metadata, "message": message})

        class Polls(threading.Event):
            def wait(self, timeout=None):
                if between:
                    between.pop(0)()
                else:
                    self.set()
                return self.is_set()

        chain.stop = Polls()
        monitor.run_monitor(chain.stop, Recorder, on_event)
        return raised

    return run


@pytest.fixture
def saved(isolated):
    """Read back the config file as it sits on disk."""
    return lambda: json.loads((isolated / "config.json").read_text(encoding="utf-8"))
