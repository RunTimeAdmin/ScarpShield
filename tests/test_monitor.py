"""What the monitor alerts on, read through web3's own response formatting."""
import pytest

from conftest import OTHER, OWNER, FakeChain, topic
from scarp_shield import monitor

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
    assert monitor.load_state() == {"last_block": {"ethereum": 102}}


def test_a_long_gap_is_capped_at_the_newest_blocks(watch):
    chain = FakeChain()
    chain.add_call("0x8456cb59", block=150)
    chain.add_call("0x3f4ba83a", block=1000)

    [alert] = watch(chain, new_head=1000)

    assert alert["event_type"] == "ADMIN: unpause()"


def test_a_damaged_state_file_reads_as_empty(isolated):
    (isolated / "state.json").write_text("{", encoding="utf-8")

    assert monitor.load_state() == {}
