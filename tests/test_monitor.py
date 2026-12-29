"""What the monitor alerts on, read through web3's own response formatting."""
import pytest
import requests

from conftest import OTHER, OWNER, VAULT, FakeChain, topic
from scarp_shield import config, monitor

TRANSFER = "Transfer(address,address,uint256)"
APPROVAL = "Approval(address,address,uint256)"
OWNERSHIP = "OwnershipTransferred(address,address)"
ARGUMENT = "00" * 12 + OTHER[2:].lower()


@pytest.mark.parametrize("name, selector", monitor.ADMIN_SIGS.items())
def test_admin_call_raises_a_critical_alert(watch, name, selector):
    chain = FakeChain()
    chain.add_call(selector + ARGUMENT)

    [alert] = watch(chain)

    assert alert["event_type"] == f"ADMIN: {name}()"
    assert alert["severity"] == "CRITICAL"
    assert f"Caller: {OWNER}" in alert["message"]


@pytest.mark.parametrize("network", ["bsc", "polygon"])
def test_admin_call_is_seen_on_chains_with_long_extra_data(watch, network):
    chain = FakeChain(extra_data="0x" + "ab" * 280)
    chain.add_call("0x3659cfe6" + ARGUMENT)

    [alert] = watch(chain, network=network)

    assert alert["event_type"] == "ADMIN: upgradeTo()"
    assert alert["chain"] == network


def test_other_transactions_raise_nothing(watch):
    chain = FakeChain()
    chain.add_call("0x3659cfe6" + ARGUMENT, to=OTHER)  # an upgrade of another contract
    chain.add_call("0x3659cfe6", to=None)              # a contract creation
    chain.add_call("0xa9059cbb" + ARGUMENT)            # transfer()
    chain.add_call("0x")                               # plain ether
    chain.add_call("0x3659")                           # shorter than a selector

    assert watch(chain) == []


def test_admin_calls_can_be_switched_off(watch):
    chain = FakeChain()
    chain.add_call("0x8456cb59")

    assert watch(chain, filters={"watch_admin_events": False}) == []


def test_ownership_transfer_is_critical_and_names_both_owners(watch):
    chain = FakeChain()
    chain.add_log(OWNERSHIP, [topic(OWNER), topic(OTHER)])

    [alert] = watch(chain)

    assert alert["event_type"] == "OwnershipTransferred"
    assert alert["severity"] == "CRITICAL"
    assert f"Old: {OWNER}" in alert["message"]
    assert f"New: {OTHER}" in alert["message"]


def test_token_amounts_use_the_tokens_own_decimals(watch):
    chain = FakeChain()  # its token has 6 decimals
    chain.add_log(TRANSFER, [topic(OWNER), topic(OTHER)], value=2_500_000)
    chain.add_log(APPROVAL, [topic(OWNER), topic(OTHER)], value=1_000_000)

    transfer, approval = watch(chain)

    assert "Value: 2.5000" in transfer["message"]
    assert transfer["severity"] == "INFO"
    assert "Value:   1.0000" in approval["message"]
    assert approval["severity"] == "WARNING"


def test_minimum_transfer_value(watch):
    chain = FakeChain()
    for amount in (9, 10, 100):
        chain.add_log(TRANSFER, [topic(OWNER), topic(OTHER)], value=amount * 10**6)

    alerts = watch(chain, filters={"min_transfer_value": 10})

    assert [alert["severity"] for alert in alerts] == ["INFO", "WARNING"]


def test_blocks_already_seen_are_not_reported_again(watch):
    chain = FakeChain()
    chain.add_call("0x8456cb59", block=100)
    chain.add_log(OWNERSHIP, [topic(OWNER), topic(OTHER)], block=100)

    assert watch(chain, new_head=102) == []
    assert monitor.load_state()["last_block"] == {"ethereum": 102}


def test_a_long_gap_is_capped_at_the_newest_blocks(watch):
    chain = FakeChain()
    chain.add_call("0x8456cb59", block=101)
    chain.add_call("0x3f4ba83a", block=102)
    told = []

    [alert] = watch(chain, new_head=101 + monitor.MAX_BLOCK_RANGE, on_event=told.append)

    assert alert["event_type"] == "ADMIN: unpause()"
    assert told[0] == "[!] ethereum: Skipping 1 blocks (backfill cap)"


def unreachable(*methods, block=None):
    """An endpoint that drops these calls, or only those for one block."""
    def fail(method, params):
        if method in methods and block in (None, params[0]):
            raise requests.ConnectionError("down")
    return fail


def next_block(chain):
    """The endpoint recovers and the chain moves on."""
    def step():
        chain.fail = lambda method, params: None
        chain.head += 1
    return step


def test_events_in_a_failed_read_arrive_once_it_works_again(watch):
    chain = FakeChain()
    chain.add_log(OWNERSHIP, [topic(OWNER), topic(OTHER)])
    chain.add_call("0x8456cb59")
    chain.fail = unreachable("eth_getLogs")

    alerts = watch(chain, then=[next_block(chain), next_block(chain)])

    # The pause was read the first time, and is not reported again
    assert [a["event_type"] for a in alerts] == ["ADMIN: pause()", "OwnershipTransferred"]


def test_admin_calls_carry_on_from_the_block_that_failed(watch):
    chain = FakeChain()
    chain.add_call("0x8456cb59", block=101)
    chain.add_call("0x3659cfe6" + ARGUMENT, block=102)
    chain.add_call("0x3f4ba83a", block=103)
    chain.fail = unreachable("eth_getBlockByNumber", block="0x66")

    alerts = watch(chain, new_head=103, then=[next_block(chain), next_block(chain)])

    assert [a["event_type"] for a in alerts] == [
        "ADMIN: pause()", "ADMIN: upgradeTo()", "ADMIN: unpause()",
    ]


def test_unread_blocks_survive_a_restart(watch):
    chain = FakeChain()
    chain.add_log(OWNERSHIP, [topic(OWNER), topic(OTHER)])
    chain.add_call("0x8456cb59")
    chain.fail = unreachable("eth_getLogs", "eth_getBlockByNumber")
    assert watch(chain) == []

    next_block(chain)()
    alerts = watch(chain, new_head=102, restart=True)

    assert [a["event_type"] for a in alerts] == ["OwnershipTransferred", "ADMIN: pause()"]
    assert monitor.load_state() == {"last_block": {"ethereum": 102}, "unread": {"ethereum": {}}}


def test_stopping_part_way_loses_nothing(watch):
    chain = FakeChain()
    chain.add_call("0x8456cb59", block=101)
    chain.add_call("0x3f4ba83a", block=103)

    def stop_at_102(method, params):
        if method == "eth_getBlockByNumber" and params[0] == "0x66":
            chain.stop.set()

    chain.fail = stop_at_102
    told = []
    before = watch(chain, new_head=103, on_event=told.append)
    after = watch(chain, new_head=104, restart=True)

    assert [a["event_type"] for a in before] == ["ADMIN: pause()"]
    assert [a["event_type"] for a in after] == ["ADMIN: unpause()"]
    assert len(told) == 1  # the pause, and no complaint about unread blocks


def test_an_endpoint_that_limits_the_range_is_read_in_smaller_pieces(watch):
    chain = FakeChain()
    for block in (101, 150, 400):
        chain.add_log(OWNERSHIP, [topic(OWNER), topic(OTHER)], block=block)

    def ten_blocks_at_most(method, params):
        if method == "eth_getLogs":
            if int(params[0]["toBlock"], 16) - int(params[0]["fromBlock"], 16) >= 10:
                return {"code": -32600, "message": "10 block range at most"}

    chain.fail = ten_blocks_at_most

    assert len(watch(chain, new_head=400)) == 3


def test_an_endpoint_that_refuses_event_logs_still_reports_admin_calls(watch):
    chain = FakeChain()
    chain.add_call("0x8456cb59", block=101)
    chain.add_call("0x3f4ba83a", block=102)

    def refuse(method, params):
        if method == "eth_getLogs":
            return {"code": -32005, "message": "limit exceeded"}

    chain.fail = refuse
    told = []

    def move_on():
        chain.head += 1

    alerts = watch(chain, then=[move_on, move_on], on_event=told.append)

    assert [a["event_type"] for a in alerts] == ["ADMIN: pause()", "ADMIN: unpause()"]
    # Said once, not on every poll
    assert [t for t in told if "could not be read" in t] == [
        "[!] ethereum: Some blocks could not be read. Will retry from block 101."
    ]


def test_an_outage_does_not_change_a_tokens_decimals(watch):
    chain = FakeChain()  # its token has 6 decimals
    chain.add_log(TRANSFER, [topic(OWNER), topic(OTHER)], value=50 * 10**6)
    chain.fail = unreachable("eth_call")

    [alert] = watch(chain, filters={"min_transfer_value": 10}, then=[next_block(chain)])

    assert "Value: 50.0000" in alert["message"]


def test_each_block_is_read_once_however_many_contracts_are_watched(watch):
    settings = config.load_config()
    config.add_contract(settings, OTHER, "Token")
    config.save_config(settings)
    chain = FakeChain()
    chain.add_call("0x8456cb59", to=OTHER)
    chain.add_call("0x3f4ba83a", to=VAULT)

    alerts = watch(chain, new_head=103)

    assert [(a["contract"], a["event_type"]) for a in alerts] == [
        ("Token", "ADMIN: pause()"), ("Vault", "ADMIN: unpause()"),
    ]
    assert [m for m, _ in chain.calls].count("eth_getBlockByNumber") == 3


def test_a_damaged_state_file_reads_as_empty(isolated):
    (isolated / "state.json").write_text("{", encoding="utf-8")

    assert monitor.load_state() == {}
