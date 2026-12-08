"""Guarded closing of leftover processes and desktop apps (`devcluster cleanup close`).

Every path that closes a process or app — an orphan reaper, deterministic desktop rules,
or a cleanup agent's judgment — runs through `devcluster cleanup close`, so the hard
safety invariants live in one place and no rule or model can bypass them:

- Machine identity comes from devcluster's machine file, never the hostname.
- Machines omitted from desktop.toml or declared `personal` are always refused.
- Machines declared `shared` allow windowless orphan termination (`term`) and polite
  quits (`quit`) only for app bundles under configured agent prefixes.
- Processes belonging to another user, core system/fleet apps, kept processes
  (`keep-processes.toml` and `$DEVCLUSTER_CLEANUP_RUN/keep-processes.txt`), and this
  process or its ancestors are always refused.
- `(pid, start)` is re-verified immediately before acting to prevent PID-reuse races.
- `--method term` refuses live parents (`ppid != 1`), processes with a GUI window, and
  processes with an active loopback TCP peer outside the target (or verified orphan
  batch). It never sends SIGTERM to a Cocoa app with a window.
- `--method quit` (macOS) sends a bounded polite AppKit `NSRunningApplication.terminate()`
  request; if the app stays open (for example, an unsaved document prompt), it leaves the
  app open and reports `refused-quit` without escalating to SIGTERM.
- Every close records a `leak_sig` so repeat leaks can be fixed in their launchers.
"""

import datetime
import json
import os
import plistlib
import re
import signal
import subprocess
import sys
import time
from dataclasses import dataclass
from pathlib import Path

from . import config as configs
from .keep import kept_paths
from .paths import Layout, now as clock_now

DEFAULT_CORE_APPS = {
    "finder",
    "dock",
    "windowserver",
    "loginwindow",
    "systemuiserver",
    "controlcenter",
    "notificationcenter",
    "sshd",
    "launchd",
    "tailscale",
    "tailscaled",
    "amphetamine",
    "browseros neo",
    "browserclaw",
    "herdr",
    "devcluster",
    "aimgr",
    "com.apple.finder",
    "com.apple.dock",
    "com.apple.loginwindow",
    "com.apple.systemuiserver",
    "com.apple.controlcenter",
    "com.apple.notificationcenterui",
    "io.tailscale.ipn.macos",
    "com.if.amphetamine",
}

METHODS = ("quit", "term")
_LOOPBACK_HOSTS = {"127.0.0.1", "::1", "[::1]", "localhost"}
_TCP_ESTABLISHED_RE = re.compile(
    r"^(?P<local>(?:\[[^\]]+\]|[^:\s]+):\d+)->(?P<remote>(?:\[[^\]]+\]|[^:\s]+):\d+)\s*(?:\(ESTABLISHED\))?$"
)


@dataclass
class ProcessInfo:
    pid: int
    uid: int
    ppid: int
    pgid: int
    rss_kb: int
    start: str
    comm: str
    args: str
    exe: str
    cwd: str = ""
    app_name: str = ""
    bundle_id: str = ""
    bundle_path: str = ""


def _today():
    return datetime.date.fromtimestamp(clock_now())


def normalize_start(text):
    return " ".join(str(text or "").split())


def _run_cmd(args, timeout=10):
    try:
        done = subprocess.run(args, capture_output=True, text=True, errors="replace", timeout=timeout)
    except (OSError, subprocess.TimeoutExpired) as error:
        return None, "", str(error)
    return done.returncode, done.stdout, done.stderr


def inspect_process(pid):
    """Live metadata for `pid`, or None if it does not exist."""
    code, out, _ = _run_cmd(["ps", "-p", str(pid), "-o", "uid=,ppid=,pgid=,rss="], timeout=5)
    if code != 0 or not out.strip():
        return None
    parts = out.strip().splitlines()[0].split()
    if len(parts) < 4:
        return None
    try:
        uid, ppid, pgid, rss_kb = int(parts[0]), int(parts[1]), int(parts[2]), int(parts[3])
    except ValueError:
        return None

    code_s, out_s, _ = _run_cmd(["ps", "-p", str(pid), "-o", "lstart="], timeout=5)
    if code_s != 0 or not out_s.strip():
        return None
    start = normalize_start(out_s.strip().splitlines()[0])

    code_c, out_c, _ = _run_cmd(["ps", "-p", str(pid), "-o", "comm="], timeout=5)
    comm = out_c.strip().splitlines()[0].strip() if code_c == 0 and out_c.strip() else ""

    code_a, out_a, _ = _run_cmd(["ps", "-p", str(pid), "-o", "args="], timeout=5)
    args = out_a.strip().splitlines()[0].strip() if code_a == 0 and out_a.strip() else comm

    exe = _resolve_exe(pid, comm, args)
    bundle_path, app_name, bundle_id = _bundle_info(exe)
    cwd = _process_cwd(pid)
    return ProcessInfo(
        pid=pid,
        uid=uid,
        ppid=ppid,
        pgid=pgid,
        rss_kb=rss_kb,
        start=start,
        comm=comm,
        args=args,
        exe=exe,
        cwd=cwd,
        app_name=app_name,
        bundle_id=bundle_id,
        bundle_path=bundle_path,
    )


def _resolve_exe(pid, comm, args):
    if sys.platform.startswith("linux"):
        try:
            return os.path.realpath(f"/proc/{pid}/exe")
        except OSError:
            pass
    if comm.startswith("/") and os.path.exists(comm):
        return os.path.realpath(comm)
    # On macOS, comm can hold a full path containing spaces (e.g. /Applications/Google Chrome.app/...).
    if comm.startswith("/"):
        return comm
    first = args.split()[0] if args else comm
    if first.startswith("/") and os.path.exists(first):
        return os.path.realpath(first)
    return comm or first


def _bundle_info(exe):
    """Extract (bundle_path, app_name, bundle_id) if `exe` lives inside a macOS .app bundle."""
    marker = ".app/Contents/MacOS/"
    idx = exe.rfind(marker)
    if idx == -1:
        marker = ".app/Contents/"
        idx = exe.find(marker)
        if idx == -1:
            return "", "", ""
    bundle_path = exe[: idx + 4]
    app_name = Path(bundle_path).stem
    bundle_id = ""
    plist_path = Path(bundle_path) / "Contents" / "Info.plist"
    try:
        with open(plist_path, "rb") as handle:
            info = plistlib.load(handle)
        bundle_id = str(info.get("CFBundleIdentifier") or "")
        display = str(info.get("CFBundleDisplayName") or info.get("CFBundleName") or "")
        if display:
            app_name = display
    except Exception:
        pass
    return bundle_path, app_name, bundle_id


def _process_cwd(pid):
    if sys.platform.startswith("linux"):
        try:
            return os.path.realpath(f"/proc/{pid}/cwd")
        except OSError:
            return ""
    code, out, _ = _run_cmd(["lsof", "-a", "-p", str(pid), "-d", "cwd", "-Fn"], timeout=5)
    if code == 0:
        for line in out.splitlines():
            if line.startswith("n") and len(line) > 1:
                return line[1:]
    return ""


def _process_table():
    """Return list of (pid, ppid, pgid, uid, comm) for all visible processes."""
    code, out, _ = _run_cmd(["ps", "-axo", "pid=,ppid=,pgid=,uid=,comm="], timeout=10)
    if code != 0:
        code, out, _ = _run_cmd(["ps", "-eo", "pid=,ppid=,pgid=,uid=,comm="], timeout=10)
    if code != 0:
        return []
    rows = []
    for line in out.splitlines():
        parts = line.strip().split(None, 4)
        if len(parts) < 4:
            continue
        try:
            pid, ppid, pgid, uid = int(parts[0]), int(parts[1]), int(parts[2]), int(parts[3])
        except ValueError:
            continue
        comm = parts[4] if len(parts) > 4 else ""
        rows.append((pid, ppid, pgid, uid, comm))
    return rows


def _ancestors(pid, table):
    parents = {p: pp for p, pp, _, _, _ in table}
    seen = {pid}
    cur = pid
    while cur > 1:
        parent = parents.get(cur)
        if not parent or parent in seen:
            break
        seen.add(parent)
        cur = parent
    return seen


def _subtree(root_pid, table):
    children = {}
    for p, pp, _, _, _ in table:
        children.setdefault(pp, []).append(p)
    seen = {root_pid}
    stack = [root_pid]
    while stack:
        cur = stack.pop()
        for child in children.get(cur, ()):
            if child not in seen:
                seen.add(child)
                stack.append(child)
    return seen


def _has_gui_window(proc, subtree_pids):
    """True when `proc` or any descendant owns a macOS GUI window or regular GUI app session.
    Fail-closed for non-headless .app bundles if the probe cannot run."""
    if sys.platform != "darwin":
        return False
    is_headless_flag = bool(re.search(r"(?:^|\s)--headless(?:=|\s|$)", proc.args)) or "chrome-headless-shell" in proc.exe.lower()
    if is_headless_flag:
        # Chromium --headless=new allocates an offscreen virtual NSWindow (layer=0) even when
        # running purely headlessly; an explicitly headless CLI browser has no user-facing document UI.
        return False
    pids_json = json.dumps(sorted(subtree_pids))
    script = (
        'ObjC.import("AppKit");\n'
        'ObjC.import("CoreGraphics");\n'
        f"var want = new Set({pids_json});\n"
        "var regular = false;\n"
        "want.forEach(function(p) {\n"
        "  var app = $.NSRunningApplication.runningApplicationWithProcessIdentifier(p);\n"
        "  if (app && !app.isNil() && Number(app.activationPolicy) === 0) regular = true;\n"
        "});\n"
        "var winCount = 0;\n"
        "var raw = $.CGWindowListCopyWindowInfo($.kCGWindowListOptionAll, 0);\n"
        "var arr = ObjC.castRefToObject(raw);\n"
        "var n = arr ? Number(arr.count) : 0;\n"
        "for (var i = 0; i < n; i++) {\n"
        "  var w = ObjC.unwrap(arr.objectAtIndex(i));\n"
        "  if (!w) continue;\n"
        "  var owner = Number(ObjC.unwrap(w.kCGWindowOwnerPID));\n"
        "  if (!want.has(owner)) continue;\n"
        "  var layer = Number(ObjC.unwrap(w.kCGWindowLayer));\n"
        "  if (layer !== 0) continue;\n"
        "  var b = w.kCGWindowBounds ? ObjC.unwrap(w.kCGWindowBounds) : null;\n"
        "  var width = b ? Number(ObjC.unwrap(b.Width)) : 0;\n"
        "  var height = b ? Number(ObjC.unwrap(b.Height)) : 0;\n"
        "  if (width >= 50 && height >= 50) winCount++;\n"
        "}\n"
        "JSON.stringify({regular: regular, windows: winCount});\n"
    )
    code, out, _ = _run_cmd(["osascript", "-l", "JavaScript", "-e", script], timeout=8)
    if code != 0 or not out.strip():
        return bool(proc.bundle_path) and not is_headless_flag
    try:
        data = json.loads(out.strip().splitlines()[-1])
    except ValueError:
        return bool(proc.bundle_path) and not is_headless_flag
    if int(data.get("windows") or 0) > 0:
        return True
    if bool(data.get("regular")) and not is_headless_flag:
        return True
    return False


def _split_host_port(endpoint):
    if endpoint.startswith("["):
        host, _, port = endpoint.rpartition(":")
        return host.strip("[]"), port
    host, _, port = endpoint.rpartition(":")
    return host, port


def _is_loopback(endpoint):
    host, _ = _split_host_port(endpoint)
    return host in _LOOPBACK_HOSTS or host.startswith("127.")


def _loopback_established():
    """Return list of (pid, local_ep, remote_ep) for all visible ESTABLISHED loopback TCP sockets."""
    edges = []
    code, out, _ = _run_cmd(["lsof", "-nP", "-iTCP", "-sTCP:ESTABLISHED", "-F", "pn"], timeout=10)
    if code == 0 and out.strip():
        cur_pid = None
        for line in out.splitlines():
            if not line:
                continue
            tag, val = line[0], line[1:]
            if tag == "p":
                try:
                    cur_pid = int(val)
                except ValueError:
                    cur_pid = None
            elif tag == "n" and cur_pid is not None:
                match = _TCP_ESTABLISHED_RE.match(val.strip())
                if not match:
                    continue
                local_ep, remote_ep = match.group("local"), match.group("remote")
                if _is_loopback(local_ep) and _is_loopback(remote_ep):
                    edges.append((cur_pid, local_ep, remote_ep))
        return edges
    if sys.platform.startswith("linux"):
        code, out, _ = _run_cmd(["ss", "-Htnp", "state", "established"], timeout=10)
        if code == 0:
            for line in out.splitlines():
                cols = line.split()
                if len(cols) < 4:
                    continue
                local_ep, remote_ep = cols[2], cols[3]
                if not (_is_loopback(local_ep) and _is_loopback(remote_ep)):
                    continue
                for match in re.finditer(r"pid=(\d+)", line):
                    edges.append((int(match.group(1)), local_ep, remote_ep))
    return edges


def _live_loopback_peer(subtree_pids, allowed_peer_pids, table):
    """Return (peer_pid, peer_comm) if any PID in `subtree_pids` has an established loopback
    TCP peer outside `subtree_pids | allowed_peer_pids`, else None."""
    edges = _loopback_established()
    if not edges:
        return None
    by_pair = {}
    for pid, local_ep, remote_ep in edges:
        by_pair.setdefault((local_ep, remote_ep), set()).add(pid)
    comm_by_pid = {p: comm for p, _, _, _, comm in table}
    ignored = set(subtree_pids) | set(allowed_peer_pids)
    for pid, local_ep, remote_ep in edges:
        if pid not in subtree_pids:
            continue
        peers = by_pair.get((remote_ep, local_ep), set())
        if not peers:
            # Peer end isn't visible under our UID (e.g. another user's live process); fail closed.
            return (0, f"unowned peer {remote_ep}")
        for peer in sorted(peers):
            if peer not in ignored:
                return (peer, comm_by_pid.get(peer, "unknown"))
    return None


def _is_cocoa_app(pid):
    if sys.platform != "darwin":
        return False
    script = (
        'ObjC.import("AppKit");\n'
        f"var app = $.NSRunningApplication.runningApplicationWithProcessIdentifier({int(pid)});\n"
        "app && !app.isNil() ? 'yes' : 'no';\n"
    )
    code, out, _ = _run_cmd(["osascript", "-l", "JavaScript", "-e", script], timeout=8)
    return code == 0 and out.strip().splitlines()[-1:] == ["yes"]


def _polite_quit(pid, expected_start, timeout):
    """Send polite AppKit terminate() and poll until exit or timeout. Never sends SIGTERM."""
    script = (
        'ObjC.import("AppKit");\n'
        f"var app = $.NSRunningApplication.runningApplicationWithProcessIdentifier({int(pid)});\n"
        "if (!app || app.isNil()) { 'none'; } else { String(app.terminate); }\n"
    )
    code, out, err = _run_cmd(["osascript", "-l", "JavaScript", "-e", script], timeout=10)
    if code != 0:
        return "error", (err.strip().splitlines() or ["polite quit command failed"])[0]
    verdict = (out.strip().splitlines() or [""])[-1].strip().lower()
    if verdict == "none":
        return "closed", "already exited"
    deadline = time.monotonic() + max(1.0, float(timeout))
    while time.monotonic() < deadline:
        current = inspect_process(pid)
        if current is None or current.start != expected_start:
            return "closed", "exited cleanly"
        time.sleep(0.25)
    current = inspect_process(pid)
    if current is None or current.start != expected_start:
        return "closed", "exited cleanly"
    return "refused-quit", "stayed open after polite quit (may have unsaved work or modal dialog)"


def _terminate_subtree(proc, table, timeout):
    """Signal target and its descendants cleanly (group if self-contained, else exact subtree)."""
    subtree = _subtree(proc.pid, table)
    group_members = {p for p, _, pgid, _, _ in table if pgid == proc.pgid}
    use_group = bool(group_members) and group_members.issubset(subtree) and proc.pgid > 1 and proc.pgid != os.getpgrp()

    def _still_alive():
        cur = inspect_process(proc.pid)
        return cur is not None and cur.start == proc.start

    def _signal_targets(sig):
        if use_group:
            try:
                os.killpg(proc.pgid, sig)
                return
            except ProcessLookupError:
                return
            except PermissionError:
                pass
        # Signal children first, then target after re-checking start time.
        for child in sorted(subtree - {proc.pid}, reverse=True):
            try:
                os.kill(child, sig)
            except OSError:
                pass
        if _still_alive():
            try:
                os.kill(proc.pid, sig)
            except OSError:
                pass

    _signal_targets(signal.SIGTERM)
    term_wait = min(5.0, max(1.0, float(timeout)))
    deadline = time.monotonic() + term_wait
    while time.monotonic() < deadline:
        if not _still_alive():
            return "closed", "exited on SIGTERM"
        time.sleep(0.2)

    _signal_targets(signal.SIGKILL)
    kill_deadline = time.monotonic() + 3.0
    while time.monotonic() < kill_deadline:
        if not _still_alive():
            return "closed", "exited on SIGKILL"
        time.sleep(0.2)
    return "error", "process did not exit after SIGKILL"


def _kept_process_signatures(config, machine, run_dir):
    sigs = []
    on = _today()
    for entry in config.keep_processes:
        if entry["machine"] == machine and entry["until"] >= on:
            sigs.append(entry["process"])
    if run_dir:
        try:
            lines = Path(run_dir, "keep-processes.txt").read_text().splitlines()
        except OSError:
            lines = []
        for line in lines:
            text = line.strip()
            if text and not text.startswith("#"):
                sigs.append(text)
    return list(dict.fromkeys(sigs))


def _matches_core(proc, core_apps):
    candidates = {
        os.path.basename(proc.exe).casefold(),
        os.path.basename(proc.comm).casefold(),
        proc.app_name.casefold(),
        proc.bundle_id.casefold(),
    }
    candidates.discard("")
    for name in core_apps:
        if name.casefold() in candidates:
            return name
    return None


def _matches_keep(proc, kept_sigs):
    haystacks = [
        proc.bundle_id.casefold(),
        proc.app_name.casefold(),
        proc.exe.casefold(),
        proc.args.casefold(),
    ]
    for sig in kept_sigs:
        needle = sig.casefold()
        if any(needle in h for h in haystacks if h):
            return sig
    return None


def _within_prefixes(proc, prefixes):
    targets = [os.path.realpath(proc.exe)]
    if proc.bundle_path:
        targets.append(os.path.realpath(proc.bundle_path))
    for prefix in prefixes:
        root = os.path.realpath(os.path.expanduser(prefix)).rstrip("/") + "/"
        if sys.platform == "darwin":
            root_cf = root.casefold()
            if any(t.casefold().startswith(root_cf) for t in targets):
                return True
        else:
            if any(t.startswith(root) for t in targets):
                return True
    return False


def _scrub_sig(text):
    """Strip URL query strings or inline token assignments from a leak signature."""
    if not text:
        return ""
    cleaned = re.sub(r"([?&](?:token|key|secret|auth|code|session|password)=)[^&\s]+", r"\1REDACTED", text, flags=re.I)
    return cleaned[:240]


def _default_leak_sig(proc):
    if proc.bundle_path:
        return _scrub_sig(proc.bundle_path)
    if proc.exe:
        return _scrub_sig(proc.exe)
    return _scrub_sig(proc.comm)


def _record_event(layout, run_dir, dry_run, entry):
    filename = "would-close.jsonl" if dry_run else "closed.jsonl"
    line = json.dumps(entry, sort_keys=True) + "\n"
    if run_dir:
        try:
            with open(Path(run_dir, filename), "a") as out:
                out.write(line)
        except OSError:
            pass
    if not dry_run:
        state_dir = layout.state / "desktop-cleanup"
        try:
            state_dir.mkdir(parents=True, exist_ok=True)
            with open(state_dir / "closed.jsonl", "a") as out:
                out.write(line)
        except OSError:
            pass


def close(pid, start, method, reason, leak_sig="", allow_peer_pids=(), timeout=15, dry_run=False):
    """`devcluster cleanup close`: enforce every mechanical invariant, close one process/app
    (or record a dry-run verdict), and append the audit + leak signature record."""
    if method not in METHODS:
        print(f"refused, method must be quit or term, not {method!r}: pid {pid}")
        return 1
    if not str(reason or "").strip():
        print(f"refused, --reason is required: pid {pid}")
        return 1

    layout = Layout()
    machine = layout.machine() or os.environ.get("DEVCLUSTER_MACHINE")
    run_dir = os.environ.get("DEVCLUSTER_CLEANUP_RUN")
    dry_run = dry_run or os.environ.get("DEVCLUSTER_CLEANUP_DRY_RUN") == "1"

    if not machine:
        print(f"refused, devcluster machine identity is missing ({layout.machine_file}): pid {pid}")
        return 1

    try:
        config = configs.load(layout.config)
    except configs.ConfigError as error:
        print(f"refused, the config has problems ({error.errors[0]}): pid {pid}")
        return 1

    machine_cfg = config.desktop_machines.get(machine, {})
    mode = machine_cfg.get("mode", "personal")
    if mode == "personal":
        print(f"refused, desktop cleanup is disabled on machine {machine} (mode personal): pid {pid}")
        return 1

    proc = inspect_process(pid)
    if proc is None:
        print(f"already gone: pid {pid}")
        return 0

    expected_start = normalize_start(start)
    if not expected_start or proc.start != expected_start:
        print(f"refused, process start time changed (expected {expected_start!r}, got {proc.start!r}; pid was reused): pid {pid}")
        return 1

    if proc.uid != os.getuid():
        print(f"refused, belongs to another user (uid {proc.uid}): pid {pid}")
        return 1

    table = _process_table()
    if pid == 1 or pid in _ancestors(os.getpid(), table):
        print(f"refused, it is this process or one of its ancestors: pid {pid}")
        return 1

    core_apps = set(DEFAULT_CORE_APPS)
    core_apps.update(config.desktop.get("core_apps", ()))
    core_apps.update(machine_cfg.get("core_apps", ()))
    core_hit = _matches_core(proc, core_apps)
    if core_hit:
        print(f"refused, it is a protected core app ({core_hit}): pid {pid}")
        return 1

    kept_sigs = _kept_process_signatures(config, machine, run_dir)
    keep_hit = _matches_keep(proc, kept_sigs)
    if keep_hit:
        print(f"refused, it's kept ({keep_hit}): pid {pid}")
        return 1

    # Also honor folder keeps (keep.toml): a process running from or inside a kept folder stays.
    kept_folders = kept_paths(config.keep, machine, _today())
    if kept_folders:
        check_paths = [p for p in (proc.exe, proc.cwd, proc.bundle_path) if p]
        for folder in kept_folders:
            root = os.path.realpath(folder).rstrip("/")
            for target in check_paths:
                real_t = os.path.realpath(target)
                if sys.platform == "darwin":
                    if real_t.casefold() == root.casefold() or real_t.casefold().startswith(root.casefold() + "/"):
                        print(f"refused, it runs from a kept folder ({folder}): pid {pid}")
                        return 1
                elif real_t == root or real_t.startswith(root + "/"):
                    print(f"refused, it runs from a kept folder ({folder}): pid {pid}")
                    return 1

    if mode == "shared" and method == "quit":
        prefixes = machine_cfg.get("agent_app_prefixes", ())
        if not prefixes or not _within_prefixes(proc, prefixes):
            print(f"refused, machine {machine} is shared; only agent-owned apps under configured prefixes may be quit: pid {pid}")
            return 1

    if method == "term":
        if proc.ppid != 1:
            print(f"refused, its parent process (pid {proc.ppid}) is still alive: pid {pid}")
            return 1
        subtree = _subtree(proc.pid, table)
        if _has_gui_window(proc, subtree):
            print(f"refused, it has a GUI window; use --method quit, never SIGTERM: pid {pid}")
            return 1
        # Validate any --allow-peer-pid: an allowed peer must itself be an orphan (ppid == 1) owned by this UID.
        validated_peers = set()
        for raw_peer in allow_peer_pids or ():
            peer_info = inspect_process(int(raw_peer))
            if peer_info and peer_info.uid == os.getuid() and peer_info.ppid == 1:
                validated_peers.update(_subtree(peer_info.pid, table))
        peer = _live_loopback_peer(subtree, validated_peers, table)
        if peer is not None:
            peer_pid, peer_comm = peer
            print(f"refused, it has an active loopback connection to live process pid {peer_pid} ({peer_comm}): pid {pid}")
            return 1
    else:
        if sys.platform != "darwin":
            print(f"refused, polite GUI quit is only supported on macOS; use --method term for windowless processes: pid {pid}")
            return 1
        if not _is_cocoa_app(pid):
            print(f"refused, not a running Cocoa application; use --method term if windowless: pid {pid}")
            return 1

    # Re-verify (pid, start) immediately before acting.
    recheck = inspect_process(pid)
    if recheck is None:
        print(f"already gone: pid {pid}")
        return 0
    if recheck.start != expected_start:
        print(f"refused, process start time changed before acting (pid was reused): pid {pid}")
        return 1

    label = proc.app_name or os.path.basename(proc.exe) or proc.comm
    sig = _scrub_sig(leak_sig) or _default_leak_sig(proc)
    entry = {
        "at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(clock_now())),
        "machine": machine,
        "pid": proc.pid,
        "start": proc.start,
        "method": method,
        "app": label,
        "bundle_id": proc.bundle_id,
        "exe": proc.exe,
        "cwd": proc.cwd,
        "rss_mb": round(proc.rss_kb / 1024.0, 1),
        "reason": str(reason).strip(),
        "leak_sig": sig,
    }

    if dry_run:
        entry["outcome"] = "would-close"
        _record_event(layout, run_dir, True, entry)
        print(f"would close pid {proc.pid} ({label}) via {method}: {entry['reason']}")
        return 0

    if method == "quit":
        outcome, detail = _polite_quit(proc.pid, expected_start, timeout)
    else:
        outcome, detail = _terminate_subtree(proc, table, timeout)

    entry["outcome"] = outcome
    entry["detail"] = detail
    _record_event(layout, run_dir, False, entry)

    if outcome == "closed":
        print(f"closed pid {proc.pid} ({label}) via {method}: {entry['reason']}")
        return 0
    print(f"{outcome}: pid {proc.pid} ({label}) via {method} ({detail})")
    return 1


def swap_used_bytes():
    """Current swap space used in bytes, or None if unavailable."""
    if sys.platform == "darwin":
        code, out, _ = _run_cmd(["sysctl", "-n", "vm.swapusage"], timeout=5)
        if code == 0:
            match = re.search(r"used\s*=\s*(\d+(?:\.\d+)?)\s*([KMGT])", out, re.IGNORECASE)
            if match:
                amount, unit = float(match.group(1)), match.group(2).upper()
                return int(amount * 1024 ** ("KMGT".index(unit) + 1))
        return None
    try:
        total = free = None
        for line in Path("/proc/meminfo").read_text().splitlines():
            if line.startswith("SwapTotal:"):
                total = int(line.split()[1]) * 1024
            elif line.startswith("SwapFree:"):
                free = int(line.split()[1]) * 1024
        if total is not None and free is not None:
            return max(0, total - free)
    except (OSError, ValueError, IndexError):
        pass
    return None
