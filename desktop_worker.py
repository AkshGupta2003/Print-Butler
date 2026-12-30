"""Print Butler - desktop side. Runs on the Windows PC with the printer.

It runs in the background as a separate Windows account, "PrintButler", which has
no admin rights and can't open your personal files. You never sign in to it.

In a Command Prompt opened with "Run as administrator":
  Install or change:  python desktop_worker.py --setup
  Remove:             python desktop_worker.py --uninstall
Needs: Python and SumatraPDF, both installed "for all users".

The Samsung is treated as untrusted: everything it sends is checked here again.
"""
import base64
import http.client
import ipaddress
import json
import os
import re
import secrets
import shutil
import subprocess
import sys
import tempfile
import time
import urllib.error
import urllib.request
from pathlib import Path

if os.name == "nt":
    DEFAULT_HOME = Path(os.environ.get("PROGRAMDATA", r"C:\ProgramData")) / "PrintButler"
else:
    DEFAULT_HOME = Path.home() / ".print-butler"
HOME = Path(os.environ.get("PRINT_WORKER_DATA", str(DEFAULT_HOME)))
CONFIG = HOME / "config.json"
LOG = HOME / "worker.log"
PORT = 8631
POLL = 3
MAX_BYTES = 50 * 1024 * 1024
MAGIC = {"pdf": b"%PDF-", "png": b"\x89PNG\r\n\x1a\n", "jpg": b"\xff\xd8\xff"}
NET_ERRORS = (OSError, ValueError, http.client.HTTPException)


class NoRedirect(urllib.request.HTTPRedirectHandler):
    """A hacked phone must not be able to send this PC to another address."""
    def redirect_request(self, *args):
        return None


# Talk to the phone directly, never through a proxy.
opener = urllib.request.build_opener(urllib.request.ProxyHandler({}), NoRedirect)


def log(text):
    line = time.strftime("%Y-%m-%d %H:%M:%S ") + text
    if sys.stdout:
        print(line, flush=True)
    if LOG.exists() and LOG.stat().st_size > 500_000:
        LOG.unlink()
    with open(LOG, "a", encoding="utf-8") as f:
        f.write(line + "\n")


def safe_job(raw):
    """Rebuild the job from checked values only. Anything unexpected is refused."""
    if not isinstance(raw, dict):
        raise ValueError("not a job")
    text = {k: raw.get(k) for k in ("id", "kind", "pages")}
    if not all(isinstance(v, str) for v in text.values()):
        raise ValueError("wrong type")
    if not re.fullmatch(r"[0-9a-f]{16}", text["id"]):
        raise ValueError("bad id")
    if text["kind"] not in MAGIC:
        raise ValueError("file type not allowed")
    if len(text["pages"]) > 200 or not re.fullmatch(
            r"([0-9]{1,4}(-[0-9]{1,4})?(,[0-9]{1,4}(-[0-9]{1,4})?)*)?", text["pages"]):
        raise ValueError("bad page list")
    copies, attempt = raw.get("copies"), raw.get("attempt")
    if type(copies) is not int or not 1 <= copies <= 20 or type(attempt) is not int:
        raise ValueError("bad number")
    return {**text, "copies": copies, "attempt": attempt,
            "bw": raw.get("bw") is True, "duplex": raw.get("duplex") is True}


def looks_right(kind, data):
    if kind == "pdf":
        return MAGIC["pdf"] in data[:1024]
    return data.startswith(MAGIC[kind])


def call(cfg, path, data=None, limit=1024 * 1024):
    body = None if data is None else json.dumps(data).encode()
    req = urllib.request.Request(cfg["url"] + path, data=body,
                                 headers={"X-Worker-Token": cfg["token"]})
    with opener.open(req, timeout=60) as r:
        out = r.read(limit + 1)
    if len(out) > limit:
        raise ValueError("the phone sent too much data")
    return out


def print_command(cfg, job, path):
    settings = [f"{job['copies']}x", "fit",
                "monochrome" if job["bw"] else "color",
                "duplexlong" if job["duplex"] else "simplex"]
    if job["pages"]:
        settings.insert(0, job["pages"])
    target = ["-print-to", cfg["printer"]] if cfg["printer"] else ["-print-to-default"]
    return [cfg["sumatra"], *target, "-print-settings", ",".join(settings), "-silent", str(path)]


def do_job(cfg, job):
    path = None
    try:
        data = call(cfg, "/worker/file/" + job["id"], limit=MAX_BYTES)
        if not looks_right(job["kind"], data):
            return False, "Refused: the file isn't really a " + job["kind"].upper() + "."
        fd, path = tempfile.mkstemp(suffix="." + job["kind"], dir=HOME)
        with os.fdopen(fd, "wb") as f:
            f.write(data)
        code = subprocess.run(print_command(cfg, job, path), timeout=300).returncode
        if code:
            return False, f"SumatraPDF could not print it (code {code})."
        return True, ""
    except subprocess.TimeoutExpired:
        return False, "Printing took over 5 minutes. Check the printer before retrying."
    except NET_ERRORS as e:
        return False, f"Desktop problem: {e}"
    finally:
        if path:
            Path(path).unlink(missing_ok=True)


def report(cfg, job, ok, note):
    for _ in range(20):
        try:
            call(cfg, "/worker/result/" + job["id"],
                 {"ok": ok, "note": note, "attempt": job["attempt"]})
            return
        except NET_ERRORS:
            time.sleep(POLL)
    log("Could not tell the phone the result.")


def run(cfg):
    for old in HOME.glob("tmp*"):       # leftovers from a crash
        old.unlink(missing_ok=True)
    log("Started.")
    startup, online = True, None
    while True:
        try:
            job = json.loads(call(cfg, "/worker/claim", {"startup": startup}))["job"]
            startup = False
            if online is not True:
                log("Connected to the phone.")
            online = True
        except urllib.error.HTTPError as e:
            job = None
            if online != e.code:
                log("Wrong desktop code. Run --setup again." if e.code == 401
                    else f"The phone refused the connection ({e.code}).")
            online = e.code
        except (*NET_ERRORS, KeyError, TypeError) as e:
            job = None
            if online is not False:
                log(f"Can't reach the phone ({e}). Will keep trying.")
            online = False
        if not job:
            time.sleep(POLL)
            continue
        try:
            job = safe_job(job)
        except ValueError as e:
            log(f"Refused a suspicious job from the phone: {e}")
            time.sleep(POLL)
            continue
        ok, note = do_job(cfg, job)
        log("Sent a job to the printer." if ok else "Job failed: " + note)
        report(cfg, job, ok, note)


# ---------- Windows install ----------
INSTALL_PS = r"""
$ErrorActionPreference = 'Stop'
$name = 'PrintButler'
Get-ScheduledTask -TaskName $name -ErrorAction SilentlyContinue | Stop-ScheduledTask
$pw = ConvertTo-SecureString $env:PB_PASSWORD -AsPlainText -Force
if (Get-LocalUser -Name $name -ErrorAction SilentlyContinue) {
    Set-LocalUser -Name $name -Password $pw
} else {
    New-LocalUser -Name $name -Password $pw -PasswordNeverExpires -UserMayNotChangePassword `
        -Description 'Prints files for Print Butler' | Out-Null
}
$sid = (Get-LocalUser -Name $name).SID.Value
if (Get-LocalGroupMember -SID 'S-1-5-32-544' -ErrorAction SilentlyContinue | Where-Object { $_.SID.Value -eq $sid }) {
    throw 'The PrintButler account is an administrator. Remove its admin rights first.'
}
try { Add-LocalGroupMember -SID 'S-1-5-32-545' -Member $name } catch { }

# Keep it off the Windows sign-in screen
$key = 'HKLM:\SOFTWARE\Microsoft\Windows NT\CurrentVersion\Winlogon\SpecialAccounts\UserList'
if (-not (Test-Path $key)) { New-Item -Path $key -Force | Out-Null }
New-ItemProperty -Path $key -Name $name -Value 0 -PropertyType DWord -Force | Out-Null

# Only administrators, Windows and PrintButler can open the data folder
icacls $env:PB_DATA /inheritance:r /grant:r '*S-1-5-32-544:(OI)(CI)F' '*S-1-5-18:(OI)(CI)F' "*${sid}:(OI)(CI)M" | Out-Null
if ($LASTEXITCODE) { throw 'Could not protect the data folder.' }

# This account may reach the Samsung and nothing else on the network
Get-NetFirewallRule -Name 'PrintButler-*' -ErrorAction SilentlyContinue | Remove-NetFirewallRule
New-NetFirewallRule -Name 'PrintButler-block' -DisplayName 'Print Butler: Samsung only' `
    -Direction Outbound -Action Block -LocalUser "D:(A;;CC;;;$sid)" `
    -RemoteAddress ($env:PB_BLOCK -split ' ') | Out-Null

$action = New-ScheduledTaskAction -Execute $env:PB_PYTHON -Argument ('"' + $env:PB_SCRIPT + '"')
$settings = New-ScheduledTaskSettingsSet -ExecutionTimeLimit ([TimeSpan]::Zero) -RestartCount 999 `
    -RestartInterval (New-TimeSpan -Minutes 1) -AllowStartIfOnBatteries -DontStopIfGoingOnBatteries
Register-ScheduledTask -TaskName $name -Force -Action $action -Settings $settings -RunLevel Limited `
    -Trigger (New-ScheduledTaskTrigger -AtStartup) `
    -User "$env:COMPUTERNAME\$name" -Password $env:PB_PASSWORD | Out-Null
"""

DRIVES_PS = r"""
Get-Volume | Where-Object { $_.DriveLetter -and $_.DriveType -eq 'Fixed' -and "$($_.DriveLetter):" -ne $env:SystemDrive } |
    ForEach-Object { "$($_.DriveLetter) $($_.FileSystemType)" }
"""

UNINSTALL_PS = r"""
$name = 'PrintButler'
Get-ScheduledTask -TaskName $name -ErrorAction SilentlyContinue | Stop-ScheduledTask
Unregister-ScheduledTask -TaskName $name -Confirm:$false -ErrorAction SilentlyContinue
Get-NetFirewallRule -Name 'PrintButler-*' -ErrorAction SilentlyContinue | Remove-NetFirewallRule
$user = Get-LocalUser -Name $name -ErrorAction SilentlyContinue
if ($user) {
    foreach ($d in ($env:PB_DRIVES -split ' ' | Where-Object { $_ })) {
        icacls "${d}:\" /remove:d "*$($user.SID.Value)" | Out-Null
    }
    Remove-LocalUser -Name $name
}
Remove-ItemProperty -Name $name -ErrorAction SilentlyContinue `
    -Path 'HKLM:\SOFTWARE\Microsoft\Windows NT\CurrentVersion\Winlogon\SpecialAccounts\UserList'
"""


def powershell(script, **env):
    code = base64.b64encode(("$ProgressPreference='SilentlyContinue'\n" + script).encode("utf-16-le")).decode()
    r = subprocess.run(["powershell.exe", "-NoProfile", "-NonInteractive", "-EncodedCommand", code],
                       env={**os.environ, **env}, capture_output=True, text=True, errors="replace")
    return r.returncode, r.stdout.strip(), r.stderr.strip()


def allow_background(sid):
    """Give the account the Windows right "Log on as a batch job". Returns "" or an error."""
    import ctypes
    from ctypes import wintypes as w

    class LsaString(ctypes.Structure):
        _fields_ = [("Length", w.USHORT), ("MaximumLength", w.USHORT), ("Buffer", w.LPWSTR)]

    class LsaAttributes(ctypes.Structure):
        _fields_ = [("Length", w.ULONG), ("RootDirectory", w.HANDLE), ("ObjectName", ctypes.c_void_p),
                    ("Attributes", w.ULONG), ("SecurityDescriptor", ctypes.c_void_p),
                    ("SecurityQualityOfService", ctypes.c_void_p)]

    api = ctypes.WinDLL("advapi32", use_last_error=True)
    api.ConvertStringSidToSidW.argtypes = [w.LPCWSTR, ctypes.POINTER(ctypes.c_void_p)]
    api.LsaOpenPolicy.argtypes = [ctypes.c_void_p, ctypes.POINTER(LsaAttributes), w.DWORD,
                                  ctypes.POINTER(w.HANDLE)]
    api.LsaAddAccountRights.argtypes = [w.HANDLE, ctypes.c_void_p, ctypes.POINTER(LsaString), w.ULONG]
    api.LsaClose.argtypes = [w.HANDLE]
    api.LsaNtStatusToWinError.argtypes = [w.ULONG]
    for f in (api.LsaOpenPolicy, api.LsaAddAccountRights, api.LsaNtStatusToWinError):
        f.restype = w.ULONG
    account, policy = ctypes.c_void_p(), w.HANDLE()
    if not api.ConvertStringSidToSidW(sid, ctypes.byref(account)):
        return ctypes.FormatError(ctypes.get_last_error())
    attributes = LsaAttributes(Length=ctypes.sizeof(LsaAttributes))
    status = api.LsaOpenPolicy(None, ctypes.byref(attributes), 0x0010 | 0x0800, ctypes.byref(policy))
    if not status:
        name = "SeBatchLogonRight"
        right = LsaString(len(name) * 2, len(name) * 2 + 2, name)
        status = api.LsaAddAccountRights(policy, account, ctypes.byref(right), 1)
        api.LsaClose(policy)
    return ctypes.FormatError(api.LsaNtStatusToWinError(status)) if status else ""


def background_login_problem(password):
    """Try the same kind of sign-in Task Scheduler uses. Returns "" or the reason it fails."""
    import ctypes
    from ctypes import wintypes as w
    api = ctypes.WinDLL("advapi32", use_last_error=True)
    api.LogonUserW.argtypes = [w.LPCWSTR, w.LPCWSTR, w.LPCWSTR, w.DWORD, w.DWORD, ctypes.POINTER(w.HANDLE)]
    login = w.HANDLE()
    if not api.LogonUserW("PrintButler", ".", password, 4, 0, ctypes.byref(login)):
        code = ctypes.get_last_error()
        return f"{ctypes.FormatError(code)} (error {code})"
    kernel = ctypes.WinDLL("kernel32")
    kernel.CloseHandle.argtypes = [w.HANDLE]
    kernel.CloseHandle(login)
    return ""


TASK_LOG = "Microsoft-Windows-TaskScheduler/Operational"
EVENTS_PS = r"""
Get-WinEvent -FilterHashtable @{ LogName = $env:PB_LOG; StartTime = (Get-Date).AddMinutes(-2) } -ErrorAction SilentlyContinue |
    Where-Object { $_.Message -like '*PrintButler*' } | Select-Object -First 8 |
    ForEach-Object { "$($_.Id): $($_.Message)" }
"""


def ask_yes(question):
    return input(question + " [Y/n] ").strip().lower() in ("", "y", "yes")


def need_admin():
    if os.name != "nt":
        sys.exit("Run this on the Windows PC.")
    import ctypes
    if not ctypes.windll.shell32.IsUserAnAdmin():
        sys.exit('Open Command Prompt with "Run as administrator", then try again.')


def in_user_folder(path):
    return Path(path).resolve().is_relative_to(Path.home().resolve())


def everything_but(address):
    """Address ranges covering the whole network except the Samsung."""
    n = int(ipaddress.IPv4Address(address))
    ip = ipaddress.IPv4Address
    return f"1.0.0.0-{ip(n - 1)} {ip(n + 1)}-255.255.255.254 2000::/3 fc00::/7 fe80::/10"


def install_dir():
    return Path(os.environ.get("PROGRAMFILES", r"C:\Program Files")) / "PrintButler"


def old_startup():
    return (Path(os.environ.get("APPDATA", str(Path.home())))
            / "Microsoft/Windows/Start Menu/Programs/Startup/PrintButler.vbs")


def ask_settings(sumatra):
    host = input("Samsung's Tailscale address (100.x.x.x): ").strip()
    try:
        if ipaddress.IPv4Address(host) not in ipaddress.ip_network("100.64.0.0/10"):
            raise ValueError
    except ValueError:
        sys.exit("That isn't a Tailscale address. It should look like 100.x.x.x.")
    token = input("Desktop code shown on the Samsung: ").strip()
    code, out, err = powershell("(Get-Printer).Name")
    printers = out.splitlines()
    if code or not printers:
        sys.exit("Couldn't find any printers. " + err)
    for i, p in enumerate(printers, 1):
        print(f"  {i}. {p}")
    try:
        pick = int(input("Printer number: "))
        if pick < 1:
            raise IndexError
        printer = printers[pick - 1]
    except (ValueError, IndexError):
        sys.exit("That isn't one of the numbers.")
    return {"url": f"http://{host}:{PORT}", "token": token, "printer": printer, "sumatra": str(sumatra)}, host


def setup():
    need_admin()
    python = Path(sys.executable).with_name("pythonw.exe")
    if in_user_folder(python) or in_user_folder(sys.base_prefix) or not python.is_file():
        sys.exit("Python is installed only for you, so the background account can't use it.\n"
                 "Reinstall it from python.org and choose to install it for all users.")
    sumatra = next((p for v in ("PROGRAMFILES", "PROGRAMFILES(X86)") if os.environ.get(v)
                    for p in [Path(os.environ[v]) / "SumatraPDF" / "SumatraPDF.exe"] if p.is_file()), None)
    if not sumatra:
        sys.exit("SumatraPDF isn't installed for all users.\n"
                 "Reinstall it and choose the all-users option in the installer.")
    old = {}
    try:
        old = json.loads(CONFIG.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        pass
    if old.get("url") and ask_yes(f"Keep the saved phone, code and printer ({old.get('printer')})?"):
        cfg = {**{k: old[k] for k in ("url", "token", "printer")}, "sumatra": str(sumatra)}
        host = cfg["url"].removeprefix("http://").split(":")[0]
    else:
        cfg, host = ask_settings(sumatra)
    try:
        # Checks the code without taking a job out of the queue.
        call(cfg, "/worker/result/" + "0" * 16, {"attempt": 0})
    except urllib.error.HTTPError as e:
        sys.exit("That code is wrong." if e.code == 401 else f"The phone refused ({e.code}).")
    except NET_ERRORS as e:
        sys.exit(f"Can't reach the Samsung: {e}\nIs Tailscale on at both ends?")

    print("Creating the background account...")
    HOME.mkdir(parents=True, exist_ok=True)
    install_dir().mkdir(parents=True, exist_ok=True)
    script = install_dir() / "desktop_worker.py"
    if Path(__file__).resolve() != script.resolve():
        shutil.copyfile(__file__, script)
    password = secrets.token_urlsafe(32) + "aA1!"
    code, _, err = powershell(INSTALL_PS, PB_PASSWORD=password,
                              PB_DATA=str(HOME), PB_PYTHON=str(python), PB_SCRIPT=str(script),
                              PB_BLOCK=everything_but(host))
    if code:
        sys.exit("Windows refused a step, so nothing was started:\n" + err)
    CONFIG.write_text(json.dumps(cfg, indent=2), encoding="utf-8")
    old_startup().unlink(missing_ok=True)

    _, sid, _ = powershell("(Get-LocalUser -Name PrintButler).SID.Value")
    problem = allow_background(sid)
    if problem:
        print("Couldn't give the account permission to run in the background: " + problem)
    problem = background_login_problem(password)
    print("Background sign-in: " + (problem or "OK"))

    _, out, _ = powershell(DRIVES_PS)
    blocked = []
    for line in out.splitlines():
        letter, _, fs = line.partition(" ")
        if letter in old.get("drives", []):
            print(f"Drive {letter}: already blocked.")
            blocked.append(letter)
            continue
        if fs.strip() not in ("NTFS", "ReFS"):
            print(f"Drive {letter}: can't be locked ({fs.strip()} has no permissions). "
                  "Don't keep private files there.")
            continue
        if ask_yes(f"Block the print account from drive {letter}: ? (recommended)"):
            print("  Locking it. A full drive can take several minutes...")
            r = subprocess.run(["icacls", f"{letter}:\\", "/deny", "PrintButler:(OI)(CI)F"],
                               capture_output=True, text=True, errors="replace")
            if r.returncode == 0:
                print("  Done.")
                blocked.append(letter)
            else:
                print("  FAILED: " + (r.stderr or r.stdout).strip())
    cfg["drives"] = blocked
    CONFIG.write_text(json.dumps(cfg, indent=2), encoding="utf-8")

    LOG.unlink(missing_ok=True)
    # Turn on Windows' own task log while starting, so a failure can be explained.
    state = subprocess.run(["wevtutil", "gl", TASK_LOG], capture_output=True, text=True, errors="replace").stdout
    log_was_off = "enabled: false" in state
    if log_was_off:
        subprocess.run(["wevtutil", "sl", TASK_LOG, "/e:true"], capture_output=True)
    try:
        start_and_check()
    finally:
        if log_was_off:
            subprocess.run(["wevtutil", "sl", TASK_LOG, "/e:false"], capture_output=True)


def start_and_check():
    code, _, err = powershell("$ErrorActionPreference='Stop'; Start-ScheduledTask -TaskName PrintButler")
    print("Starting...")
    for _ in range(30):
        if LOG.exists() and "Connected to the phone." in LOG.read_text(encoding="utf-8"):
            print("It's working. Print Butler now starts with the PC, whoever is signed in.")
            return
        time.sleep(1)
    _, out, _ = powershell("'{0:X}' -f (Get-ScheduledTaskInfo -TaskName PrintButler).LastTaskResult")
    print(f"It was installed but hasn't connected yet (Windows code {out}). {err}")
    print(LOG.read_text(encoding="utf-8") if LOG.exists() else "The background account never started.")
    _, out, _ = powershell(EVENTS_PS, PB_LOG=TASK_LOG)
    print("What Windows says:\n" + (out or "nothing recorded"))


def uninstall():
    need_admin()
    drives = []
    if CONFIG.exists():
        drives = json.loads(CONFIG.read_text(encoding="utf-8")).get("drives", [])
    drives = [d for d in drives if re.fullmatch("[A-Z]", str(d))]
    code, _, err = powershell(UNINSTALL_PS, PB_DRIVES=" ".join(drives))
    if err:
        print("Windows reported:\n" + err)
    old_startup().unlink(missing_ok=True)
    shutil.rmtree(HOME, ignore_errors=True)
    shutil.rmtree(install_dir(), ignore_errors=True)
    print("Removed.")


if __name__ == "__main__":
    if "--setup" in sys.argv:
        setup()
    elif "--uninstall" in sys.argv:
        uninstall()
    elif not CONFIG.exists():
        sys.exit("Run this first: python desktop_worker.py --setup")
    else:
        if os.name == "nt":             # allow only one copy at a time
            import msvcrt
            guard_file = open(HOME / "lock", "w")
            try:
                msvcrt.locking(guard_file.fileno(), msvcrt.LK_NBLCK, 1)
            except OSError:
                sys.exit("Print Butler is already running.")
        try:
            run(json.loads(CONFIG.read_text(encoding="utf-8")))
        except KeyboardInterrupt:
            pass
