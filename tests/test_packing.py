import pytest

from x99oc import cpu, mailbox
from x99oc.errors import MailboxError, ValidationError
from x99oc.limits import Limits, VoltageRequest, check_ratios, merge_voltage
from x99oc.mailbox import DomainData


def test_requests_match_cpu_oc_sh():
    assert mailbox.request(mailbox.READ, mailbox.CORE) == 0x8000001000000000
    assert mailbox.request(mailbox.WRITE, mailbox.CORE, 0x27) == 0x8000001100000027
    assert mailbox.request(mailbox.READ, mailbox.CACHE) == 0x8000021000000000


@pytest.mark.parametrize("mv", [-150, -50, -1, 0, 1, 100, 150])
def test_offset_matches_intel_undervolt(mv):
    raw = DomainData(0, 0, False, mailbox.mv_to_units(mv)).encode()
    if mv <= 0:  # intel-undervolt only encodes undervolts
        assert raw == (int(0x800 - abs(mv) * 1.024 + 0.5) << 21) & 0xFFFFFFFF
    assert DomainData.decode(raw).offset == mailbox.mv_to_units(mv)


def test_domain_fields_round_trip():
    data = DomainData(39, mailbox.volts_to_units(1.2), True, -51)
    assert DomainData.decode(data.encode()) == data
    assert data.encode() & 0xFF == 39
    assert data.encode() & (1 << 20)


def test_stock_ratio_register():
    ratios = cpu.unpack_ratios(0x2323232323242626, 0, 8)
    assert ratios == [38, 38, 36, 35, 35, 35, 35, 35]


def test_packing_keeps_bytes_without_a_core():
    low, high = cpu.pack_ratios([40] * 6, 0x2323232323242626, 0)
    assert (low, high) == (0x2323282828282828, 0)


def test_more_than_eight_cores_use_the_second_register():
    ratios = list(range(40, 28, -1))
    low, high = cpu.pack_ratios(ratios, 0, 0xAAAAAAAAAAAAAAAA)
    assert cpu.unpack_ratios(low, high, 12) == ratios
    assert high >> 32 == 0xAAAAAAAA


@pytest.mark.parametrize("ratios", [[44], [31], [39, 39], [39.0]])
def test_bad_ratios(ratios):
    with pytest.raises(ValidationError):
        check_ratios(ratios, 8, 32, 38, Limits())


@pytest.mark.parametrize(
    "req",
    [
        VoltageRequest(offset_mv=151),
        VoltageRequest(volts=1.36),
        VoltageRequest(override=True),
        VoltageRequest(override=True, volts=1.34, offset_mv=50),
    ],
)
def test_bad_voltage(req):
    with pytest.raises(ValidationError):
        merge_voltage(DomainData(38, 0, False, 0), req, Limits())


def test_stuck_mailbox_times_out(hw):
    hw.mailbox_stuck = True
    with pytest.raises(MailboxError, match="busy"):
        mailbox.transact(hw, mailbox.READ, mailbox.CORE)
