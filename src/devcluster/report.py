"""The report a machine posts each time its sync runs, to each page its config's report.toml names.

It goes once to each page, before the sync takes its lock. Nothing in it can fail the sync, hold it up
past its timeouts or change what the sync does, one page's failing never stops the next page's, and a
page with no address or no key is sent nothing at all. A page's 2xx answer is kept, as it came, for the next run's
extra command to read.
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

ANSWER_LIMIT = 8192  # bytes of a page's answer kept; a longer answer is not kept


def send(layout, machine):
    try:
        config = configs.load(layout.config)
        pages = configs.report_pages(config.report.get("machines", {}).get(machine, {}))
    except Exception:
        return  # a config that can't be read sends nothing
    for page in pages:
        try:
            _send(layout, config, machine, page)
        except Exception:
            pass  # a report that can't go is simply not sent; the next sync sends the next one


def _send(layout, config, machine, page):
    target = config.report.get("to", {}).get(page)
    if target is None:
        return
    key = Path(target["key"]).expanduser().read_text().strip()
    if not key:
        return
    timeout = config.report["timeout"]
    answer = answer_path(layout, page)
    body = _extra(config, machine, page, timeout, answer) if config.report.get("extra") else {}
    body.update(facts(config, machine, page))
    request = urllib.request.Request(target["url"], data=json.dumps(body).encode(), method="POST",
                                     headers={"Authorization": f"Bearer {key}", "Content-Type": "application/json",
                                              # urllib's own name for itself is refused by some hosts' bot checks
                                              "User-Agent": "devcluster"})
    with urllib.request.urlopen(request, timeout=timeout) as response:
        if 200 <= response.status < 300:
            _keep(answer, response.read(ANSWER_LIMIT + 1))


def answer_path(layout, page):
    """Where the newest 2xx answer from a page is kept, one file for each page."""
    return layout.state / "report" / f"answer-{page}.json"


def _keep(path, answer):
    """Write the answer as it came, by write-then-rename, so a reader sees the whole of one answer or the last one."""
    if len(answer) > ANSWER_LIMIT:
        return
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_name(f".{path.name}.{os.getpid()}.tmp")
    temporary.write_bytes(answer)
    os.replace(temporary, path)


def facts(config, machine, page):
    """What the machine reads about itself now, for one page. A fact its report.toml entry doesn't set, or that can't
    be read, is left out, and the rest still goes. `run` is read first, after the extra command has finished, so
    whatever that command read came before it. A machine whose table says `roster = false` is left out of every
    page's members and says so in its own report, which carries none of the facts a page reads to watch a machine."""
    mine = config.report["machines"][machine]
    body = {"machine": machine, "run": datetime.fromtimestamp(now(), timezone.utc).isoformat(timespec="seconds")}
    if mine.get("roster") is False:
        body["roster"] = False
    else:
        _watched(body, config, machine, mine)
    members = sorted(name for name, entry in config.report["machines"].items()
                     if page in configs.report_pages(entry) and entry.get("roster") is not False)
    body["machines"] = {"revision": _revision(config.root, "report.toml"), "members": members}
    return body


def _watched(body, config, machine, mine):
    """The facts a page reads to watch a machine on its roster."""
    if mine.get("user"):
        # logged_in: the user has a graphical login session on this Mac (launchd keeps a gui/<uid> domain for exactly
        # that), whether or not another account's session is the one in front.
        _fact(body, "logged_in", lambda: subprocess.run(
            ["launchctl", "print", f"gui/{pwd.getpwnam(mine['user']).pw_uid}"], stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL, timeout=5).returncode == 0)
    if config.cleanup_machines.get(machine, {}).get("floors"):
        from .cleanup import disk_health
        _fact(body, "disk", lambda: all(result.state == OK for result in disk_health(config, machine)))
    # memory: macOS's own verdict on memory pressure is normal (1), not warning (2) or critical (4). Elsewhere
    # sysctl has no such value, so the fact is left out.
    _fact(body, "memory", lambda: int(subprocess.run(
        ["sysctl", "-n", "kern.memorystatus_vm_pressure_level"], capture_output=True, text=True, timeout=5,
        check=True).stdout) == 1)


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


def _extra(config, machine, page, timeout, answer):
    try:
        done = subprocess.run(["/bin/sh", "-c", config.report["extra"]], cwd=config.root, capture_output=True,
                              text=True, timeout=timeout, stdin=subprocess.DEVNULL,
                              env=dict(os.environ, DEVCLUSTER_MACHINE=machine, DEVCLUSTER_TO=page,
                                       DEVCLUSTER_ANSWER=str(answer)))
        extra = json.loads(done.stdout) if done.returncode == 0 else {}
    except (OSError, ValueError, subprocess.SubprocessError):
        return {}
    return extra if isinstance(extra, dict) else {}
