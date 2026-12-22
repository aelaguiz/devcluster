"""Set devcluster up on a machine: its folder, its command, and the timer that runs it."""

import os
import plistlib
import re
import shlex
import sys
import time
from pathlib import Path

from . import config as configs
from .config import NAME
from .git import Git, clone, same_remote
from .paths import Layout, engine_root
from .proc import run

LABEL = "io.github.aelaguiz.devcluster.sync"
UNIT = "devcluster-sync"

# A Mac whose user services should keep running when nobody is logged in at the screen says Background in this file.
# The timer then runs in the user's background domain (user/<uid>), which a desktop logout leaves alone, instead of
# the login session's gui/<uid>, and its launch file says LimitLoadToSessionType Background, so a desktop login loads
# no second copy. The fleet's config decides which Macs write it; every other Mac keeps the timer as it was.
SESSION_FILE = Path.home() / ".config" / "launch-agents" / "session-type"


def background_session():
    try:
        return sys.platform == "darwin" and SESSION_FILE.read_text().strip() == "Background"
    except OSError:
        return False


# Folders that belong to one agent session: an AI Manager session's own Claude or Codex build,
# and its private runtime folder. The timer outlives the session that ran install, so a PATH
# naming them would keep running that session's old tools months later.
_SESSION_PREFIXES = ("/opt/aimgr-claude-runtime/artifacts/", "/opt/aimgr-codex-runtime/artifacts/")
_SESSION_PART = "/.aim-private-runtime-"


def timer_path(path):
    """The installing shell's PATH without the folders that belong to one session."""
    kept = [entry for entry in path.split(":") if not entry.startswith(_SESSION_PREFIXES) and _SESSION_PART not in entry]
    return ":".join(kept) or "/usr/bin:/bin"


def launchd_plist(layout, interval, path, background=False):
    program = str(layout.engine / "bin" / "devcluster")
    session = {"LimitLoadToSessionType": "Background"} if background else {}
    return plistlib.dumps({
        "Label": LABEL,
        "ProgramArguments": [program, "sync", "--quiet"],
        "StartInterval": interval,
        "RunAtLoad": True,
        "ProcessType": "Background",
        "LowPriorityIO": True,
        "Nice": 10,
        "EnvironmentVariables": {"PATH": path, "DEVCLUSTER_HOME": str(layout.root)},
        "StandardOutPath": str(layout.state / "timer.log"),
        "StandardErrorPath": str(layout.state / "timer.log"),
        **session,
    })


def systemd_units(layout, interval, path):
    program = shlex.quote(str(layout.engine / "bin" / "devcluster"))
    service = "\n".join([
        "[Unit]",
        "Description=devcluster sync",
        "",
        "[Service]",
        "Type=oneshot",
        f"ExecStart={program} sync --quiet",
        f'Environment="PATH={path}"',
        f'Environment="DEVCLUSTER_HOME={layout.root}"',
        "Nice=10",
        "IOSchedulingClass=idle",
        "",
    ])
    timer = "\n".join([
        "[Unit]",
        "Description=Run devcluster sync on a timer",
        "",
        "[Timer]",
        "OnBootSec=60",
        f"OnUnitActiveSec={interval}",
        "",
        "[Install]",
        "WantedBy=timers.target",
        "",
    ])
    return service, timer


def _launchd_path():
    return Path.home() / "Library" / "LaunchAgents" / f"{LABEL}.plist"


def _systemd_dir():
    return Path(os.environ.get("XDG_CONFIG_HOME", Path.home() / ".config")) / "systemd" / "user"


class TimerNotStarted(Exception):
    """launchd didn't take the new timer; the message says why and what runs now."""


def _schedule(layout, interval, path):
    """Write and start the timer. Returns lines to show. On a Mac, raises TimerNotStarted when the timer wasn't
    replaced."""
    if sys.platform == "darwin":
        domain, said = _load_timer(launchd_plist(layout, interval, path, background_session()))
        if not domain:
            raise TimerNotStarted(said)
        return [f"Started the launchd timer ({_launchd_path().name}) in {domain}, every {interval} seconds."]
    if sys.platform.startswith("linux"):
        folder = _systemd_dir()
        folder.mkdir(parents=True, exist_ok=True)
        service, timer = systemd_units(layout, interval, path)
        (folder / f"{UNIT}.service").write_text(service)
        (folder / f"{UNIT}.timer").write_text(timer)
        lines = []
        for command in (["systemctl", "--user", "daemon-reload"], ["systemctl", "--user", "enable", "--now", f"{UNIT}.timer"]):
            done = run(command, timeout=60)
            if not done.ok:
                return [f"Wrote the systemd units in {folder}, but `{' '.join(command)}` failed: {done.first_line()}"]
        lines.append(f"Started the systemd timer ({UNIT}.timer), every {interval} seconds.")
        linger = run(["loginctl", "show-user", os.environ.get("USER", ""), "--property=Linger"], timeout=30)
        if linger.ok and "Linger=no" in linger.out:
            lines.append(f"It only runs while you're logged in. To keep it running: sudo loginctl enable-linger {os.environ.get('USER', '')}")
        return lines
    return ["No timer for this system; run `devcluster sync` from cron."]


def _loaded(service):
    """launchd's description of service, or "" when it isn't loaded."""
    printed = run(["launchctl", "print", service], timeout=30)
    return printed.out if printed.ok else ""


def _registrations():
    """[(domain, the file it was loaded from)] for each domain the timer is loaded in."""
    uid, found = os.getuid(), []
    for domain in (f"gui/{uid}", f"user/{uid}"):
        path = re.search(r"^\s*path = (.+)$", _loaded(f"{domain}/{LABEL}"), re.M)
        if path:
            found.append((domain, path.group(1).strip()))
    return found


def _load_timer(content):
    """Writes the timer's launch file and loads it as the only copy: in user/<uid> on a Mac that asks for the
    background session, otherwise in gui/<uid> when someone is logged in at the screen and user/<uid> when not (the
    domain that exists over SSH on a Mac nobody is logged in to). Returns (the domain it is loaded in, or None and
    what went wrong).

    It holds the sync lock, so no sync is running while it replaces the timer and none starts until it is done; a
    sync the timer started would be stopped with it. Each copy must be gone before the new one loads. When one won't
    go, or launchd won't load the new file, each copy that was loaded before is loaded again from the file it was
    loaded from, so the timer keeps running as it was."""
    from .sync import lock
    held = None
    for _ in range(600):
        held = lock(Layout().state / "sync.lock")
        if held is not None:
            break
        time.sleep(1)
    if held is None:
        return None, "a sync held the lock for 10 minutes, so the timer was left as it was"
    try:
        return _replace_timer(content)
    finally:
        held.close()


def _replace_timer(content):
    plist = _launchd_path()
    plist.parent.mkdir(parents=True, exist_ok=True)
    uid = os.getuid()
    before = _registrations()
    kept = plist.read_bytes() if plist.exists() else None
    plist.write_bytes(content)
    for domain in (f"gui/{uid}", f"user/{uid}"):
        run(["launchctl", "bootout", f"{domain}/{LABEL}"], timeout=30)
    for _ in range(50):
        if not _registrations():
            break
        time.sleep(0.2)
    if _registrations():
        said = "the timer that ran before didn't stop within 10 seconds"
    else:
        background = plistlib.loads(content).get("LimitLoadToSessionType") == "Background"
        for domain in ((f"user/{uid}",) if background else (f"gui/{uid}", f"user/{uid}")):
            started = run(["launchctl", "bootstrap", domain, str(plist)], timeout=30)
            if started.ok:
                return domain, ""
        said = f"Wrote {plist}, but launchd wouldn't start it: {started.first_line()}"
    if kept is not None:
        plist.write_bytes(kept)
    for domain, path in before:
        if (domain, path) not in _registrations():
            run(["launchctl", "bootstrap", domain, path], timeout=30)
    if before and all(entry in _registrations() for entry in before):
        said += "; the timer is loaded again as before in " + ", ".join(domain for domain, _ in before)
    elif before:
        said += "; the timer that ran before could not be loaded again"
    return None, said


def timer_registration():
    """On a Mac that asks for the background session, what is wrong with the installed timer's registration, or "".
    It should be loaded only in user/<uid>, from its own launch file, which says LimitLoadToSessionType Background.
    A sync can't fix this itself: replacing the timer stops the sync it is running. `devcluster install` does it."""
    plist = _launchd_path()
    if not background_session() or not plist.exists():
        return ""
    uid = os.getuid()
    try:
        marked = plistlib.loads(plist.read_bytes()).get("LimitLoadToSessionType") == "Background"
    except Exception:
        return f"{plist} doesn't read as a launch file"
    found = _registrations()
    if marked and found == [(f"user/{uid}", str(plist))]:
        return ""
    where = ", ".join(f"{domain} from {path}" for domain, path in found) or "nowhere"
    return (f"this Mac asks for the background session, and the timer is loaded in {where}"
            + ("" if marked else f"; {plist.name} doesn't say LimitLoadToSessionType Background")
            + "; run devcluster install between syncs to move it")


def _unschedule():
    lines = []
    if sys.platform == "darwin":
        plist = _launchd_path()
        for domain in (f"gui/{os.getuid()}", f"user/{os.getuid()}"):
            run(["launchctl", "bootout", f"{domain}/{LABEL}"], timeout=30)
        if plist.exists():
            plist.unlink()
            lines.append(f"Stopped and removed {plist}.")
    elif sys.platform.startswith("linux"):
        run(["systemctl", "--user", "disable", "--now", f"{UNIT}.timer"], timeout=60)
        for suffix in ("service", "timer"):
            unit = _systemd_dir() / f"{UNIT}.{suffix}"
            if unit.exists():
                unit.unlink()
                lines.append(f"Stopped and removed {unit}.")
        run(["systemctl", "--user", "daemon-reload"], timeout=60)
    return lines


def _shim(layout, bin_dir):
    bin_dir.mkdir(parents=True, exist_ok=True)
    shim = bin_dir / "devcluster"
    program = shlex.quote(str(layout.engine / "bin" / "devcluster"))
    home = shlex.quote(str(layout.root))
    shim.write_text(
        "#!/bin/sh\n"
        f'if [ -z "${{DEVCLUSTER_HOME:-}}" ]; then DEVCLUSTER_HOME={home}; export DEVCLUSTER_HOME; fi\n'
        f'exec {program} "$@"\n'
    )
    shim.chmod(0o755)
    return shim


def installed_timer():
    """(the installed launchd timer's interval, its PATH), each None when there is none to read."""
    try:
        current = plistlib.loads(_launchd_path().read_bytes())
    except Exception:
        return None, None
    return current.get("StartInterval"), (current.get("EnvironmentVariables") or {}).get("PATH")


def install(machine, config_url, engine_url=None, interval=None, bin_dir=None, schedule=True, path=None):
    layout = Layout()
    if not NAME.match(machine or ""):
        print("Give this machine a name made of letters, digits, '.', '_' and '-'.", file=sys.stderr)
        return 2
    layout.state.mkdir(parents=True, exist_ok=True)
    lines = []

    if not Git(layout.engine).is_checkout():
        here = engine_root()
        source = engine_url or Git(here).origin_url() or str(here)
        cloned = clone(source, layout.engine, None, 600)
        if not cloned.ok:
            print(f"Couldn't get devcluster from {source}: {cloned.first_line()}", file=sys.stderr)
            return 1
        lines.append(f"Put devcluster in {layout.engine}, from {source}.")

    config_git = Git(layout.config)
    if config_git.is_checkout():
        existing = config_git.origin_url()
        if config_url and not same_remote(existing or "", config_url):
            print(f"{layout.config} already follows {existing}; uninstall and remove it to use {config_url}.", file=sys.stderr)
            return 2
    elif not config_url:
        print("Say which config repo to follow with --config.", file=sys.stderr)
        return 2
    else:
        cloned = clone(config_url, layout.config, None, 600)
        if not cloned.ok:
            print(f"Couldn't clone the config from {config_url}: {cloned.first_line()}", file=sys.stderr)
            return 1
        lines.append(f"Put the config in {layout.config}, from {config_url}.")

    layout.machine_file.write_text(machine + "\n")
    lines.append(f"This machine is {machine!r}.")
    try:
        loaded = configs.load(layout.config)
        if machine not in loaded.machines:
            lines.append(f"The config has no machines/{machine}.toml yet; until it does, each run stops and reports that.")
        else:
            mode = loaded.machines[machine].mode
            lines.append("It syncs for real." if mode == "on" else "It's in dry run until machines/" + machine + ".toml says mode = \"on\".")
    except configs.ConfigError as error:
        lines.append(f"The config has errors, so runs will stop until they're fixed: {error.errors[0]}")

    shim = _shim(layout, Path(bin_dir) if bin_dir else Path.home() / ".local" / "bin")
    lines.append(f"Put the devcluster command at {shim}.")
    if str(shim.parent) not in os.environ.get("PATH", "").split(":"):
        lines.append(f"{shim.parent} isn't on your PATH.")
    if schedule:
        # Installing again keeps the timer's cadence and PATH unless they are given.
        was_interval, was_path = installed_timer() if sys.platform == "darwin" else (None, None)
        try:
            lines += _schedule(layout, interval or was_interval or 120,
                               path and timer_path(path) or was_path or timer_path(os.environ.get("PATH", "/usr/bin:/bin")))
        except TimerNotStarted as error:
            for line in lines:
                print(line)
            print(f"The timer wasn't replaced: {error}", file=sys.stderr)
            return 1
    for line in lines:
        print(line)
    return 0


def uninstall(bin_dir=None):
    layout = Layout()
    lines = _unschedule()
    shim = (Path(bin_dir) if bin_dir else Path.home() / ".local" / "bin") / "devcluster"
    if shim.exists():
        shim.unlink()
        lines.append(f"Removed {shim}.")
    lines.append(f"Left {layout.root} in place; remove it yourself if you're done with it.")
    for line in lines:
        print(line)
    return 0
