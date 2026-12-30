from x99oc import mailbox
from x99oc.status import report


def test_report_reads_without_changing_anything(hw, paths):
    text = report(hw, paths)
    assert "ratios by active cores: [38, 38, 36, 35, 35, 35, 35, 35]" in text
    assert "package temperature: 41 C" in text
    assert "core voltage: 1.120 V" in text
    assert "stock captured this boot: no" in text
    assert not paths.stock.exists()
    for write in hw.writes:
        assert write[2] == mailbox.MSR
        assert (write[3] >> 32) & 0xFF == mailbox.READ


def test_report_survives_unreadable_values(hw, paths):
    hw.lockdown = True
    del hw.msr[0x690]
    text = report(hw, paths)
    assert "mailbox core: ERROR" in text
    assert "MSR 0x690: ERROR" in text
    assert "intel_pstate mode: passive" in text
