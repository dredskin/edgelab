"""Automatic IB Gateway paper login through IBC. No Gateway, keyring or network is touched."""

import pytest

from edgelab import ibgateway


def test_settings_force_paper_mode_and_the_paper_port():
    text = ibgateway.settings_text("IbLoginId=edemo\nIbPassword=demouser\nTradingMode=live\nOverrideTwsApiPort=\n",
                                   "paperuser", "s3cret", "11:45 PM")
    assert "TradingMode=paper" in text and "TradingMode=live" not in text
    assert "OverrideTwsApiPort=4002" in text and "AcceptNonBrokerageAccountWarning=yes" in text
    assert "IbLoginId=paperuser" in text and "edemo" not in text and "demouser" not in text
    assert "AutoLogoffTime=11:45 PM" in text and "ReadOnlyApi=no" in text
    assert "AutoRestartTime=\n" in text      # never auto-restart: IBC's relaunch would find the settings deleted


def ibc_reads_settings(kw):
    """What the real IBC prints once it has loaded its .ini file."""
    kw["stdout"].write("IBC Settings:\n    IbPassword=***\nEnd IBC Settings\n")
    kw["stdout"].flush()


def _install(tmp_path, monkeypatch, opens_after=1):
    ibc, jts = tmp_path / "IBC", tmp_path / "Jts"
    (ibc / "scripts").mkdir(parents=True)
    (ibc / "scripts" / "StartIBC.bat").write_text("rem")
    (ibc / "config.ini").write_text("IbLoginId=edemo\nIbPassword=demouser\nTradingMode=live\n")
    for v in ("1040", "1045"):
        (jts / "ibgateway" / v).mkdir(parents=True)
    monkeypatch.setenv("LOCALAPPDATA", str(tmp_path / "local"))
    monkeypatch.setattr(ibgateway, "load_login", lambda: ("paperuser", "s3cret"))
    checks = {"n": 0}

    def port_open(*a, **k):
        checks["n"] += 1
        return checks["n"] > opens_after
    monkeypatch.setattr(ibgateway, "port_open", port_open)
    monkeypatch.setattr(ibgateway.time, "sleep", lambda s: None)
    monkeypatch.setattr(ibgateway, "api_healthy", lambda *a, **k: True)
    monkeypatch.setattr(ibgateway, "stop_ibc_gateway", lambda: True)
    cfg = {"_root": str(tmp_path), "broker": {"ibc": {"path": str(ibc), "gateway_path": str(jts),
                                                        "auto_logoff": "11:45 PM"}}}
    return cfg, tmp_path / "local" / "EdgeLab" / "ibc" / "config.ini"


def test_start_passes_no_password_on_the_command_line_and_deletes_the_settings(tmp_path, monkeypatch):
    cfg, temp = _install(tmp_path, monkeypatch)
    seen = {}

    def popen(args, **kw):
        seen["args"] = args
        seen["text"] = temp.read_text(encoding="latin-1")          # the file exists while IBC starts
        ibc_reads_settings(kw)
    assert ibgateway.ensure_running(cfg, log=lambda m: None, popen=popen) == "started"
    assert "s3cret" not in " ".join(seen["args"]) and "/Mode:paper" in seen["args"] and "1045" in seen["args"]
    assert "IbPassword=s3cret" in seen["text"] and "TradingMode=paper" in seen["text"]
    assert not temp.exists()


def test_settings_are_deleted_even_when_gateway_never_answers(tmp_path, monkeypatch):
    cfg, temp = _install(tmp_path, monkeypatch, opens_after=10**9)
    with pytest.raises(ibgateway.GatewayError, match="did not log in"):
        ibgateway.ensure_running(cfg, log=lambda m: None, popen=lambda *a, **k: None, wait=0.01)
    assert not temp.exists()


def test_does_nothing_when_gateway_is_already_running(tmp_path, monkeypatch):
    cfg, temp = _install(tmp_path, monkeypatch, opens_after=0)
    monkeypatch.setattr(ibgateway, "api_healthy", lambda *a, **k: True)
    called = []
    assert ibgateway.ensure_running(cfg, popen=lambda *a, **k: called.append(1)) == "already running"
    assert not called and not temp.exists()


def test_missing_login_is_a_clear_error(tmp_path, monkeypatch):
    cfg, _ = _install(tmp_path, monkeypatch)
    monkeypatch.setattr(ibgateway, "load_login",
                        lambda: (_ for _ in ()).throw(ibgateway.GatewayError("no IB paper login saved yet")))
    with pytest.raises(ibgateway.GatewayError, match="no IB paper login"):
        ibgateway.ensure_running(cfg, popen=lambda *a, **k: None)


def test_logged_out_gateway_started_by_ibc_is_restarted(tmp_path, monkeypatch):
    """After IB's weekend maintenance Gateway can sit at a failed login with its port still open."""
    cfg, temp = _install(tmp_path, monkeypatch)
    state = {"open": True, "stopped": False, "launched": False}
    monkeypatch.setattr(ibgateway, "port_open", lambda *a, **k: state["open"])
    monkeypatch.setattr(ibgateway, "api_healthy", lambda *a, **k: state["launched"])

    def stop():
        state["stopped"], state["open"] = True, False
        return True
    monkeypatch.setattr(ibgateway, "stop_ibc_gateway", stop)
    started = []

    def popen(args, **kw):
        started.append(args)
        ibc_reads_settings(kw)
        state["open"] = state["launched"] = True                   # the new Gateway comes up and logs in
    assert ibgateway.ensure_running(cfg, log=lambda m: None, popen=popen) == "started"
    assert state["stopped"] and started and not temp.exists()


def test_logged_out_gateway_not_started_by_ibc_is_left_alone(tmp_path, monkeypatch):
    cfg, _ = _install(tmp_path, monkeypatch, opens_after=0)
    monkeypatch.setattr(ibgateway, "api_healthy", lambda *a, **k: False)
    monkeypatch.setattr(ibgateway, "stop_ibc_gateway", lambda: False)
    started = []
    with pytest.raises(ibgateway.GatewayError, match="not started by IBC"):
        ibgateway.ensure_running(cfg, log=lambda m: None, popen=lambda *a, **k: started.append(1))
    assert not started


def test_health_check_needs_accounts_and_server_time(monkeypatch):
    import ib_async

    class FakeIB:
        def __init__(self, accounts, time_ok):
            self.accounts, self.time_ok = accounts, time_ok
        def connect(self, *a, **k): pass
        def managedAccounts(self): return self.accounts
        def reqCurrentTime(self): return "now" if self.time_ok else None
        def disconnect(self): pass
    monkeypatch.setattr(ib_async, "IB", lambda: FakeIB(["DU1"], True))
    assert ibgateway.api_healthy()
    monkeypatch.setattr(ib_async, "IB", lambda: FakeIB([], True))
    assert not ibgateway.api_healthy()


def test_a_port_that_opens_without_a_login_is_not_started_and_gets_one_retry(tmp_path, monkeypatch):
    """Gateway can open its port while stuck at the login: wait for a real login, close it, try once more."""
    cfg, temp = _install(tmp_path, monkeypatch, opens_after=0)
    tries = {"n": 0}
    monkeypatch.setattr(ibgateway, "api_healthy", lambda *a, **k: tries["n"] >= 2)    # logged in on the 2nd start
    stops = []
    monkeypatch.setattr(ibgateway, "stop_ibc_gateway", lambda: stops.append(1) or True)
    clock = {"t": 0.0}
    monkeypatch.setattr(ibgateway.time, "time", lambda: clock.__setitem__("t", clock["t"] + 1) or clock["t"])

    def popen(args, **kw):
        tries["n"] += 1
        assert kw["stdout"] is not None                             # IBC's console output is kept
        ibc_reads_settings(kw)
    status = ibgateway.ensure_running(cfg, log=lambda m: None, popen=popen, wait=5)
    assert status == "started on the second attempt" and tries["n"] == 2 and not temp.exists()
    assert any((tmp_path / "logs").glob("ibc-*.log"))


def test_gives_up_after_one_retry(tmp_path, monkeypatch):
    cfg, temp = _install(tmp_path, monkeypatch, opens_after=10**9)
    launches = []
    with pytest.raises(ibgateway.GatewayError, match="twice"):
        ibgateway.ensure_running(cfg, log=lambda m: None, popen=lambda *a, **k: launches.append(1), wait=0.01)
    assert len(launches) == 2 and not temp.exists()


def test_another_gateway_answering_does_not_count_and_the_file_waits_for_ibc(tmp_path, monkeypatch):
    """2026-12-04: Java took 80 s; another Gateway answered first, the file was deleted, and IBC quit with 'ini file
    does not exist'. Now the file stays until THIS IBC has read it, and only then does a login count."""
    cfg, temp = _install(tmp_path, monkeypatch, opens_after=1)            # a Gateway answers right away...
    ticks = {"n": 0}
    clock = {"t": 0.0}
    monkeypatch.setattr(ibgateway.time, "time", lambda: clock.__setitem__("t", clock["t"] + 1) or clock["t"])
    holder = {}

    def popen(args, **kw):
        holder["out"] = kw["stdout"]                                   # ...but this IBC is still starting Java

    def sleep(s):
        ticks["n"] += 1
        assert temp.exists() or ticks["n"] > 3                         # the settings are still there for IBC
        if ticks["n"] == 3:
            ibc_reads_settings({"stdout": holder["out"]})              # IBC finally reads them
    monkeypatch.setattr(ibgateway.time, "sleep", sleep)
    assert ibgateway.ensure_running(cfg, log=lambda m: None, popen=popen, wait=30) == "started"
    assert ticks["n"] == 3 and not temp.exists()


def test_settings_file_deleted_the_moment_ibc_has_read_it(tmp_path, monkeypatch):
    cfg, temp = _install(tmp_path, monkeypatch, opens_after=10**9)        # Gateway never logs in
    seen = []
    monkeypatch.setattr(ibgateway.time, "sleep", lambda s: seen.append(temp.exists()))

    def popen(args, **kw):
        ibc_reads_settings(kw)
    with pytest.raises(ibgateway.GatewayError):
        ibgateway.ensure_running(cfg, log=lambda m: None, popen=popen, wait=0.05)
    assert seen and not any(seen)                                      # gone before the first wait


def test_ibc_reporting_a_missing_file_ends_the_attempt(tmp_path, monkeypatch):
    cfg, temp = _install(tmp_path, monkeypatch, opens_after=10**9)
    msgs = []

    def popen(args, **kw):
        kw["stdout"].write('IBC: ini file "x" either does not exist, or is a directory.  quitting...\n')
    with pytest.raises(ibgateway.GatewayError):
        ibgateway.ensure_running(cfg, log=msgs.append, popen=popen, wait=60)
    assert any("could not read its settings" in m for m in msgs) and not temp.exists()
