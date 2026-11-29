import pytest

from vela_core import diag


@pytest.mark.parametrize("t", ["fileserver01", "10.20.1.10", "oa.example.com", "\\\\fileserver01\\公共"])
def test_target_ok(t, monkeypatch):
    seen = {}
    monkeypatch.setattr(diag, "IS_WIN", True)
    monkeypatch.setattr(diag, "_run_ps", lambda item, target, wd: seen.setdefault("t", target) or "ok")
    diag.run("network", t)
    assert seen["t"] in ("fileserver01", "10.20.1.10", "oa.example.com")


@pytest.mark.parametrize("t", ["a; Remove-Item C:\\", "$(calc)", "a b", "x`y", "-oops", "a|b"])
def test_target_rejects_anything_but_a_hostname(t):
    with pytest.raises(ValueError):
        diag.run("network", t)


def test_every_item_has_a_script_and_label():
    from vela_core.tools import _DIAG_LABEL

    assert set(diag.ITEMS) == set(diag.SCRIPTS) == set(_DIAG_LABEL)


def test_scripts_never_change_anything():
    bad = ("Set-", "Remove-", "Stop-", "Start-", "Restart-", "New-", "Clear-", "Disable-", "Enable-", "Invoke-Expression", "iex ")
    for k, s in diag.SCRIPTS.items():
        for b in bad:
            assert b not in s, f"{k} 里出现了 {b}"
