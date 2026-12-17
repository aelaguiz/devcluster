"""The report a machine posts each time its sync runs, to the address its config's report.toml names.

It goes once, before the sync takes its lock. Nothing in it can fail the sync, hold it up past its
timeout or change what the sync does, and with no address or no key it sends nothing at all.
"""

import json
import os
import pwd
import subprocess
import urllib.request
from datetime import datetime, timezone
from pathlib import Path

from . import config as configs
from .paths import now
from .results import OK


def send(layout, machine):
    try:
        _send(layout, machine)
    except Exception:
        pass  # a report that can't go is simply not sent; the next sync sends the next one


def _send(layout, machine):
    config = configs.load(layout.config)
    mine = config.report.get("machines", {}).get(machine, {})
    target = config.report.get("to", {}).get(mine.get("to"))
    if target is None:
        return
    key = Path(target["key"]).expanduser().read_text().strip()
    if not key:
        return
    timeout = config.report["timeout"]
    body = _extra(config, machine, timeout) if config.report.get("extra") else {}
    body.update(facts(config, machine))
    request = urllib.request.Request(target["url"], data=json.dumps(body).encode(), method="POST",
                                     headers={"Authorization": f"Bearer {key}", "Content-Type": "application/json",
                                              # urllib's own name for itself is refused by some hosts' bot checks
                                              "User-Agent": "devcluster"})
    urllib.request.urlopen(request, timeout=timeout).close()


def facts(config, machine):
    """What the machine reads about itself now. A fact its report.toml entry doesn't set, or that can't be read, is
    left out, and the rest still goes. `run` is read first, after the extra command has finished, so whatever that
    command read came before it."""
    mine = config.report["machines"][machine]
    body = {"machine": machine, "run": datetime.fromtimestamp(now(), timezone.utc).isoformat(timespec="seconds")}
    if mine.get("user"):
        _fact(body, "logged_in", lambda: pwd.getpwuid(os.stat("/dev/console").st_uid).pw_name == mine["user"])
    if any(item.kind == "nightly" and item.name == "disk-cleanup" for item in config.plan(machine)):
        from .cleanup import disk_health
        _fact(body, "disk", lambda: all(result.state == OK for result in disk_health(config, machine)))
    if mine.get("memory_reserve"):
        from .desktop import free_memory_bytes  # desktop imports keep, which imports sync, which imports this
        free = free_memory_bytes()
        if free is not None:
            body["memory"] = free >= configs.size_bytes(mine["memory_reserve"])
    members = sorted(name for name, entry in config.report["machines"].items() if entry.get("to") == mine["to"])
    body["machines"] = {"revision": _revision(config.root, "report.toml"), "members": members}
    return body


def _fact(body, name, read):
    try:
        body[name] = read()
    except Exception:
        pass  # couldn't be read: left out, as a fact not set is


def _revision(root, path):
    """When the file last changed, as its newest commit's time: a later change always has a later one."""
    done = subprocess.run(["git", "-C", str(root), "log", "-1", "--format=%ct", "--", path],
                          capture_output=True, text=True, timeout=5, check=True)
    return int(done.stdout)


def _extra(config, machine, timeout):
    try:
        done = subprocess.run(["/bin/sh", "-c", config.report["extra"]], cwd=config.root, capture_output=True,
                              text=True, timeout=timeout, stdin=subprocess.DEVNULL,
                              env=dict(os.environ, DEVCLUSTER_MACHINE=machine))
        extra = json.loads(done.stdout) if done.returncode == 0 else {}
    except (OSError, ValueError, subprocess.SubprocessError):
        return {}
    return extra if isinstance(extra, dict) else {}
