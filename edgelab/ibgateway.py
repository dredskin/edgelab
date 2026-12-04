"""Start IB Gateway with an automatic PAPER login through IBC (Windows).

IBC (github.com/IbcAlpha/IBC, retired 1 Sept 2026, last release 3.24.2 for Gateway 10.48+) fills in the Gateway login
dialog. The owner approved storing the IB paper login on this PC, on these terms:

  * The username and password live in Windows Credential Manager (via the `keyring` package), never in a file
    in the repository and never on a command line (command lines are visible in the process list).
  * At start, a temporary IBC settings file is written in %LOCALAPPDATA%\\EdgeLab\\ibc, readable only by the
    current Windows account, and deleted as soon as IBC reports it has read it ("End IBC Settings"), or when the
    start ends, whichever comes first.

Gateway must stop once a day. EdgeLab uses IBC's Auto-Logoff (owner's choice, 2026-12-03), NOT Auto-Restart: IBC
restarts by relaunching itself with the same settings file, which is already deleted, so the restarted Gateway could
not log in and sat dead until morning. With Auto-Logoff, Gateway closes cleanly at night and the 06:30 task logs in
afresh. IBC writes its log only to its console window, so that output is saved to logs\\ibc-YYYY-MM-DD.log.
  * Trading mode is always PAPER and the API port always 4002; the broker adapter still refuses any account whose
    id does not start with DU.

`ensure_running()` is safe to call repeatedly (a scheduled task does so at logon, every morning, and on Sunday
mornings after IB's weekly reset): if Gateway is logged in it does nothing; if Gateway is open but logged out (e.g.
a failed restart during IB's weekend maintenance) it closes that IBC-started Gateway and logs in afresh.
"""
import getpass
import os
import re
import socket
import subprocess
import time
from pathlib import Path

SERVICE = "edgelab-ibkr-paper"
PORT = 4002
WAIT_SECONDS = 300                                     # Java alone took 80 s to start on 2026-12-04
RETRIES = 1                                            # one more attempt; IB throttles accounts that fail to log in often


class GatewayError(Exception):
    pass


def _keyring():
    try:
        import keyring
    except ImportError:
        raise GatewayError('the keyring package is missing: pip install -e ".[live,ibkr]"') from None
    return keyring


def save_login(username: str = None, password: str = None) -> str:
    """Store the IB paper login in Windows Credential Manager (prompts if not given)."""
    kr = _keyring()
    username = username or input("IB PAPER trading username: ").strip()
    password = password or getpass.getpass("IB PAPER trading password (not shown): ")
    if not username or not password:
        raise GatewayError("username and password are both required")
    kr.set_password(SERVICE, "username", username)
    kr.set_password(SERVICE, "password", password)
    return username


def load_login() -> tuple:
    kr = _keyring()
    user, pw = kr.get_password(SERVICE, "username"), kr.get_password(SERVICE, "password")
    if not user or not pw:
        raise GatewayError("no IB paper login saved yet: run `edgelab ib-gateway save-login`")
    return user, pw


def port_open(port: int = PORT, host: str = "127.0.0.1") -> bool:
    try:
        with socket.create_connection((host, port), timeout=2):
            return True
    except OSError:
        return False


HEALTH_CLIENT_ID = 990                                 # distinct from EdgeLab's trading client id


def api_healthy(port: int = PORT, timeout: float = 15) -> bool:
    """True only if Gateway is logged in to IB: it answers the API with the account list and the server time.
    A Gateway left at a failed login (e.g. after IB's weekend maintenance) still opens its port but fails this."""
    try:
        from ib_async import IB
    except ImportError:
        return True                                    # cannot check: trust the open port
    ib = IB()
    try:
        ib.connect("127.0.0.1", port, clientId=HEALTH_CLIENT_ID, timeout=timeout, readonly=True)
        return bool(ib.managedAccounts()) and ib.reqCurrentTime() is not None
    except Exception:
        return False
    finally:
        try:
            ib.disconnect()
        except Exception:
            pass


def stop_ibc_gateway(run=subprocess.run) -> bool:
    """Close only a Gateway that IBC started (its Java command line names IBC's main class). Never touches a TWS or
    Gateway started by hand. Returns True if one was stopped."""
    if os.name != "nt":
        return False
    script = ("$p = Get-CimInstance Win32_Process | Where-Object { $_.CommandLine -like '*ibcalpha.ibc.IbcGateway*' }; "
              "if ($p) { $p | ForEach-Object { Stop-Process -Id $_.ProcessId -Force }; 'stopped' } else { 'none' }")
    out = run(["powershell", "-NoProfile", "-Command", script], capture_output=True, text=True)
    return "stopped" in (out.stdout or "")


def gateway_version(jts: Path) -> str:
    """Major version of the newest installed Gateway, e.g. 'C:\\Jts\\ibgateway\\1045' -> '1045'."""
    versions = sorted((p.name for p in (jts / "ibgateway").glob("*") if p.is_dir() and p.name.isdigit()), key=int)
    if not versions:
        raise GatewayError(f"no IB Gateway found under {jts / 'ibgateway'}; install the offline (stable) Gateway")
    return versions[-1]


def settings_text(template: str, user: str, pw: str, logoff_at: str) -> str:
    """IBC config.ini with the login and EdgeLab's fixed safety settings filled in."""
    values = {
        "IbLoginId": user, "IbPassword": pw,
        "TradingMode": "paper",                       # never live
        "OverrideTwsApiPort": str(PORT),
        "ReadOnlyApi": "no",                          # orders need it off
        "AcceptNonBrokerageAccountWarning": "yes",    # the paper-account notice blocks the API until accepted
        "AcceptIncomingConnectionAction": "reject",   # only addresses trusted in Gateway's own API settings
        "ExistingSessionDetectedAction": "primary",
        "AutoLogoffTime": logoff_at,                  # daily clean shutdown; the 06:30 task logs in afresh
        "AutoRestartTime": "",                        # never: IBC's relaunch needs the settings file, already deleted
        "ColdRestartTime": "",                        # the weekly full login is done by our scheduled task
        "CommandServerPort": "0",
        "AllowBlindTrading": "no",
    }
    out, seen = [], set()
    for line in template.splitlines():
        m = re.match(r"^([A-Za-z][A-Za-z0-9]*)=", line)
        if m and m.group(1) in values:
            out.append(f"{m.group(1)}={values[m.group(1)]}")
            seen.add(m.group(1))
        else:
            out.append(line)
    out += [f"{k}={v}" for k, v in values.items() if k not in seen]
    return "\n".join(out) + "\n"


def _private_file(path: Path, text: str):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="latin-1", errors="strict")
    if os.name == "nt":                               # current Windows account only, no inherited access
        user = os.environ.get("USERNAME", "")
        subprocess.run(["icacls", str(path), "/inheritance:r", "/grant:r", f"{user}:F"],
                       check=True, capture_output=True)


def ensure_running(cfg: dict, log=print, popen=subprocess.Popen, wait=WAIT_SECONDS) -> str:
    """Start Gateway through IBC unless it is already logged in on the paper port. Returns a short status."""
    if port_open():
        if api_healthy():
            return "already running"
        log("Gateway answers on its port but is not logged in to IB; restarting it")
        if not stop_ibc_gateway():
            raise GatewayError("Gateway is open but not logged in to IB, and it was not started by IBC: "
                               "close it, then run `edgelab ib-gateway start`")
        _wait_port_closed()
    c = (cfg.get("broker") or {}).get("ibc") or {}
    ibc = Path(c.get("path", r"C:\IBC"))
    jts = Path(c.get("gateway_path", r"C:\Jts"))
    start = ibc / "scripts" / "StartIBC.bat"
    template = ibc / "config.ini"
    for p in (start, template):
        if not p.exists():
            raise GatewayError(f"{p} not found: install IBC to {ibc} (see deploy\\windows\\README.md)")
    version = str(c.get("gateway_version") or gateway_version(jts))
    user, pw = load_login()
    logs = Path(cfg.get("_root", ".")) / "logs"
    logoff_at = c.get("auto_logoff", "11:45 PM")
    for attempt in range(RETRIES + 1):
        if attempt:
            log("Gateway did not log in; closing it and trying once more")
            stop_ibc_gateway()
            _wait_port_closed()
        if _launch(ibc, jts, start, template, version, user, pw, logoff_at, logs, popen, wait, log):
            return "started" if not attempt else "started on the second attempt"
    raise GatewayError(f"Gateway did not log in on port {PORT} within {wait} s, twice; "
                       f"see {logs / ('ibc-' + time.strftime('%Y-%m-%d') + '.log')}")


def _wait_port_closed():
    for _ in range(20):                                # wait for the old Gateway to release the port
        if not port_open():
            return
        time.sleep(1.5)


SETTINGS_READ = "End IBC Settings"       # IBC prints this once it has loaded its .ini file into memory
SETTINGS_MISSING = "either does not exist, or is a directory"


def _launch(ibc, jts, start, template, version, user, pw, logoff_at, logs, popen, wait, log) -> bool:
    """One IBC start. True once THIS IBC has read its settings and Gateway is logged in.

    The settings file holding the password is deleted as soon as IBC has read it (it reads it once, at start, and
    keeps it in memory), never earlier: on 2026-12-04 Java took 80 s to start, the file was deleted because another
    Gateway answered first, and this IBC quit with "ini file ... does not exist". Whatever happens, the file is gone
    when this call returns."""
    temp = Path(os.environ.get("LOCALAPPDATA", str(Path.home()))) / "EdgeLab" / "ibc" / "config.ini"
    logs.mkdir(parents=True, exist_ok=True)
    path = logs / f"ibc-{time.strftime('%Y-%m-%d')}.log"
    out = open(path, "a", encoding="utf-8", errors="replace")
    read = False
    try:
        out.write(f"=== {time.strftime('%Y-%m-%dT%H:%M:%S')} starting IBC (Gateway {version}, paper)\n")
        out.flush()
        mark = out.tell()
        _private_file(temp, settings_text(template.read_text(encoding="latin-1"), user, pw, logoff_at))
        args = ["cmd", "/c", str(start), version, "/Gateway", f"/TwsPath:{jts}", f"/IbcPath:{ibc}",
                f"/Config:{temp}", "/Mode:paper", "/On2FATimeout:exit"]
        flags = getattr(subprocess, "CREATE_NEW_CONSOLE", 0)
        proc = popen(args, creationflags=flags, cwd=str(ibc), stdout=out, stderr=subprocess.STDOUT)
        log(f"started IBC (Gateway {version}, paper, port {PORT}); waiting for the login")
        deadline = time.time() + wait
        while time.time() < deadline:
            out.flush()
            text = _read_from(path, mark)
            if not read and SETTINGS_READ in text:
                read = True
                _remove(temp)                         # IBC has it in memory: the password leaves the disk now
            if SETTINGS_MISSING in text:
                log("IBC could not read its settings file")
                return False
            if read and port_open() and api_healthy():
                return True
            if proc is not None and getattr(proc, "poll", lambda: None)() is not None:
                log("IBC exited before Gateway logged in")
                return False
            time.sleep(3)
        if not read:
            log("IBC never reported reading its settings")
        return False
    finally:
        out.close()
        _remove(temp)                                 # the password never stays on disk


def _read_from(path, offset) -> str:
    try:
        with open(path, "r", encoding="utf-8", errors="replace") as f:
            f.seek(offset)
            return f.read()
    except OSError:
        return ""


def _remove(p):
    try:
        p.unlink()
    except FileNotFoundError:
        pass
