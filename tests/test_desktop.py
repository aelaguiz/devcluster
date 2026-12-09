"""Tests for desktop.toml, keep-processes.toml, `devcluster keep --process`,
`devcluster cleanup close` guards, and swap-triggered `devcluster cleanup due`."""

import datetime
import json
import os
import socket
import subprocess
import sys
import tempfile
import textwrap
import time
import unittest
from pathlib import Path
from unittest import mock

from devcluster import config as configs, desktop
from tests.fakes import ClusterTest, git


def day(offset=0):
    return (datetime.date.today() + datetime.timedelta(days=offset)).isoformat()


def spawn_orphan(code="import time; time.sleep(60)"):
    """Spawn a real double-forked orphan (ppid == 1) and return its (pid, lstart)."""
    helper = textwrap.dedent(f"""\
        import os, subprocess, sys
        p = subprocess.Popen(
            [sys.executable, "-c", {code!r}],
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            start_new_session=True,
        )
        print(p.pid)
    """)
    out = subprocess.check_output([sys.executable, "-c", helper], text=True).strip()
    pid = int(out.splitlines()[-1])
    deadline = time.monotonic() + 5.0
    info = None
    while time.monotonic() < deadline:
        info = desktop.inspect_process(pid)
        if info is not None and info.ppid == 1:
            return pid, info.start
        time.sleep(0.05)
    raise AssertionError(f"orphan pid {pid} never reparented to 1 (got {info})")


class DesktopConfigTest(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory(prefix="devcluster-desktop-cfg-")
        self.root = Path(self._tmp.name)
        (self.root / "machines").mkdir()
        (self.root / "machines" / "devbox.toml").write_text("")
        (self.root / "machines" / "shared.toml").write_text("")
        (self.root / "machines" / "laptop.toml").write_text("")
        (self.root / "cluster.toml").write_text("")

    def tearDown(self):
        self._tmp.cleanup()

    def errors(self, **files):
        for name, text in files.items():
            (self.root / name).write_text(textwrap.dedent(text))
        try:
            configs.load(self.root)
        except configs.ConfigError as error:
            return error.errors
        return []

    def test_valid_desktop_and_keep_processes_load(self):
        errs = self.errors(**{
            "desktop.toml": """\
                swap_trigger = "8G"
                core_apps = ["MyDaemon"]

                [machines.devbox]
                mode = "unattended"

                [machines.shared]
                mode = "shared"
                agent_app_prefixes = ["~/pod-work/", "/tmp/"]

                [machines.laptop]
                mode = "personal"
                swap_trigger = ""
            """,
            "keep-processes.toml": f"""\
                [[keep]]
                machine = "devbox"
                process = "remote-debugging-port=9222"
                who = "gateway"
                why = "shared browser gateway"
                until = "{day(5)}"
            """,
        })
        self.assertEqual(errs, [])
        loaded = configs.load(self.root)
        self.assertEqual(loaded.desktop["swap_trigger"], "8G")
        self.assertEqual(loaded.desktop_machines["devbox"]["mode"], "unattended")
        self.assertEqual(loaded.desktop_machines["shared"]["mode"], "shared")
        self.assertEqual(loaded.keep_processes[0]["process"], "remote-debugging-port=9222")

    def test_invalid_desktop_and_keep_processes_rejected(self):
        errs = self.errors(**{
            "desktop.toml": """\
                swap_trigger = "10%"
                [machines.ghost]
                mode = "unattended"
                [machines.shared]
                mode = "yolo"
                agent_app_prefixes = ["relative/path"]
            """,
            "keep-processes.toml": """\
                [[keep]]
                machine = "ghost"
                process = ""
                who = "a"
                why = "b"
                until = "tomorrow"
            """,
        })
        joined = "\n".join(errs)
        self.assertIn("swap_trigger must be a size", joined)
        self.assertIn("there is no machines/ghost.toml", joined)
        self.assertIn("mode must be one of", joined)
        self.assertIn("agent_app_prefixes must be a list of paths", joined)
        self.assertIn("process must be text", joined)


class KeepProcessCLITest(ClusterTest):
    def setUp(self):
        super().setUp()
        self.world.config("", {
            "devbox": 'mode = "on"\n',
            "laptop": 'mode = "on"\n',
        }, {
            "cleanup.toml": 'command = "true"\n',
            "desktop.toml": '[machines.devbox]\nmode = "unattended"\n[machines.laptop]\nmode = "personal"\n',
        })
        self.devbox = self.world.machine("devbox")
        self.laptop = self.world.machine("laptop")

    def test_add_list_remove_process_keep(self):
        r = self.devbox.run(
            "keep", "add", "--process", "remote-debugging-port=9222",
            "--until", day(7), "--who", "gateway", "--why", "gateway browser",
        )
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertIn("kept process remote-debugging-port=9222 on devbox", r.stdout)

        self.laptop.sync()
        listed = self.laptop.run("keep", "list", "--all")
        self.assertEqual(listed.returncode, 0)
        self.assertIn("process:remote-debugging-port=9222", listed.stdout)
        self.assertIn("gateway: gateway browser", listed.stdout)

        removed = self.devbox.run("keep", "remove", "--process", "remote-debugging-port=9222")
        self.assertEqual(removed.returncode, 0, removed.stdout + removed.stderr)
        self.assertIn("is off the keep list", removed.stdout)

        again = self.devbox.run("keep", "remove", "--process", "remote-debugging-port=9222")
        self.assertEqual(again.returncode, 1)


class CleanupCloseGuardsTest(ClusterTest):
    def setUp(self):
        super().setUp()
        self.spawned_pids = []
        self.world.config("", {
            "devbox": 'mode = "on"\n',
            "shared": 'mode = "on"\n',
            "laptop": 'mode = "on"\n',
        }, {
            "cleanup.toml": 'command = "true"\n',
            "desktop.toml": textwrap.dedent("""\
                swap_trigger = "8G"
                [machines.devbox]
                mode = "unattended"
                [machines.shared]
                mode = "shared"
                agent_app_prefixes = ["~/pod-work/", "/tmp/"]
                [machines.laptop]
                mode = "personal"
            """),
        })
        self.devbox = self.world.machine("devbox")
        self.shared = self.world.machine("shared")
        self.laptop = self.world.machine("laptop")

    def tearDown(self):
        for pid in self.spawned_pids:
            try:
                os.kill(pid, 9)
            except OSError:
                pass
        super().tearDown()

    def test_personal_machine_always_refused(self):
        pid, start = spawn_orphan()
        self.spawned_pids.append(pid)
        r = self.laptop.run(
            "cleanup", "close", "--pid", str(pid), "--start", start,
            "--method", "term", "--reason", "test",
        )
        self.assertEqual(r.returncode, 1)
        self.assertIn("mode personal", r.stdout)
        self.assertIsNotNone(desktop.inspect_process(pid))

    def test_pid_reuse_wrong_start_time_refused(self):
        pid, _ = spawn_orphan()
        self.spawned_pids.append(pid)
        r = self.devbox.run(
            "cleanup", "close", "--pid", str(pid), "--start", "Mon Jan 1 00:00:00 2020",
            "--method", "term", "--reason", "test",
        )
        self.assertEqual(r.returncode, 1)
        self.assertIn("pid was reused", r.stdout)
        self.assertIsNotNone(desktop.inspect_process(pid))

    def test_live_parent_refused_for_term(self):
        proc = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(60)"])
        self.spawned_pids.append(proc.pid)
        try:
            info = desktop.inspect_process(proc.pid)
            self.assertNotEqual(info.ppid, 1)
            r = self.devbox.run(
                "cleanup", "close", "--pid", str(proc.pid), "--start", info.start,
                "--method", "term", "--reason", "test",
            )
            self.assertEqual(r.returncode, 1)
            self.assertIn("parent process", r.stdout)
            self.assertIsNone(proc.poll())
        finally:
            proc.kill()
            proc.wait()

    def test_kept_process_refused(self):
        marker = "devcluster_unique_keep_test_marker_99182"
        pid, start = spawn_orphan(f"import time; _={marker!r}; time.sleep(60)")
        self.spawned_pids.append(pid)
        add = self.devbox.run(
            "keep", "add", "--process", marker, "--until", day(3),
            "--who", "test", "--why", "keep test",
        )
        self.assertEqual(add.returncode, 0, add.stdout + add.stderr)
        r = self.devbox.run(
            "cleanup", "close", "--pid", str(pid), "--start", start,
            "--method", "term", "--reason", "test",
        )
        self.assertEqual(r.returncode, 1)
        self.assertIn("it's kept", r.stdout)
        self.assertIsNotNone(desktop.inspect_process(pid))

    def test_orphan_term_dry_run_then_live_close_and_leak_sig_logged(self):
        pid, start = spawn_orphan()
        self.spawned_pids.append(pid)
        run_dir = self.devbox.path("run-dir")
        run_dir.mkdir(parents=True)
        dry = self.devbox.run(
            "cleanup", "close", "--pid", str(pid), "--start", start,
            "--method", "term", "--reason", "orphan sleep",
            "--leak-sig", "test-launcher:sleep?token=secret123",
            "--dry-run",
            DEVCLUSTER_CLEANUP_RUN=str(run_dir),
        )
        self.assertEqual(dry.returncode, 0, dry.stdout + dry.stderr)
        self.assertIn("would close", dry.stdout)
        self.assertIsNotNone(desktop.inspect_process(pid))
        would = [json.loads(l) for l in (run_dir / "would-close.jsonl").read_text().splitlines()]
        self.assertEqual(would[0]["outcome"], "would-close")
        self.assertIn("REDACTED", would[0]["leak_sig"])
        self.assertNotIn("secret123", would[0]["leak_sig"])

        live = self.devbox.run(
            "cleanup", "close", "--pid", str(pid), "--start", start,
            "--method", "term", "--reason", "orphan sleep",
            "--leak-sig", "test-launcher:sleep",
            DEVCLUSTER_CLEANUP_RUN=str(run_dir),
        )
        self.assertEqual(live.returncode, 0, live.stdout + live.stderr)
        self.assertIn("closed pid", live.stdout)
        self.assertIsNone(desktop.inspect_process(pid))
        closed = [json.loads(l) for l in (run_dir / "closed.jsonl").read_text().splitlines()]
        self.assertEqual(closed[0]["outcome"], "closed")
        self.assertEqual(closed[0]["leak_sig"], "test-launcher:sleep")
        state_log = self.devbox.dc / "state" / "desktop-cleanup" / "closed.jsonl"
        self.assertTrue(state_log.exists())

    def test_live_loopback_peer_refuses_orphan_close(self):
        # Start a local TCP server in an orphan process and connect to it from this live test process.
        port_file = self.devbox.path("port.txt")
        server_code = textwrap.dedent(f"""\
            import socket, time
            s = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
            s.bind(("127.0.0.1", 0))
            s.listen(5)
            open({str(port_file)!r}, "w").write(str(s.getsockname()[1]))
            conn, _ = s.accept()
            time.sleep(60)
        """)
        pid, start = spawn_orphan(server_code)
        self.spawned_pids.append(pid)
        deadline = time.monotonic() + 5.0
        while not port_file.exists() and time.monotonic() < deadline:
            time.sleep(0.05)
        port = int(port_file.read_text().strip())
        client = socket.create_connection(("127.0.0.1", port), timeout=5)
        try:
            time.sleep(0.2)
            r = self.devbox.run(
                "cleanup", "close", "--pid", str(pid), "--start", start,
                "--method", "term", "--reason", "orphan server",
            )
            self.assertEqual(r.returncode, 1, r.stdout + r.stderr)
            self.assertIn("active loopback connection", r.stdout)
            self.assertIsNotNone(desktop.inspect_process(pid))
        finally:
            client.close()

    def test_mutual_orphan_allow_peer_pid_rejects_live_parent_peer(self):
        # Even if caller passes --allow-peer-pid pointing at a live-parent process, the guard refuses.
        port_file = self.devbox.path("port2.txt")
        server_code = textwrap.dedent(f"""\
            import socket, time
            s = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
            s.bind(("127.0.0.1", 0))
            s.listen(5)
            open({str(port_file)!r}, "w").write(str(s.getsockname()[1]))
            conn, _ = s.accept()
            time.sleep(60)
        """)
        pid, start = spawn_orphan(server_code)
        self.spawned_pids.append(pid)
        deadline = time.monotonic() + 5.0
        while not port_file.exists() and time.monotonic() < deadline:
            time.sleep(0.05)
        port = int(port_file.read_text().strip())
        client = socket.create_connection(("127.0.0.1", port), timeout=5)
        try:
            time.sleep(0.2)
            r = self.devbox.run(
                "cleanup", "close", "--pid", str(pid), "--start", start,
                "--method", "term", "--reason", "orphan server",
                "--allow-peer-pid", str(os.getpid()),
            )
            self.assertEqual(r.returncode, 1, r.stdout + r.stderr)
            self.assertIn("active loopback connection", r.stdout)
        finally:
            client.close()

    def test_unit_guards_gui_window_and_shared_prefix_and_refused_quit(self):
        # Verify GUI window refusal on --method term, shared prefix enforcement, and refused-quit never escalates.
        fake_proc = desktop.ProcessInfo(
            pid=99999, uid=os.getuid(), ppid=1, pgid=99999, rss_kb=102400,
            start="Tue Dec 8 10:00:00 2026", comm="/Applications/Example.app/Contents/MacOS/Example",
            args="/Applications/Example.app/Contents/MacOS/Example",
            exe="/Applications/Example.app/Contents/MacOS/Example",
            app_name="Example", bundle_id="com.example.App", bundle_path="/Applications/Example.app",
        )
        env = {"DEVCLUSTER_HOME": str(self.devbox.dc)}
        with mock.patch.dict(os.environ, env), \
             mock.patch.object(desktop, "inspect_process", return_value=fake_proc), \
             mock.patch.object(desktop, "_process_table", return_value=[(99999, 1, 99999, os.getuid(), "Example")]), \
             mock.patch.object(desktop, "_has_gui_window", return_value=True):
            rc = desktop.close(99999, fake_proc.start, "term", "test gui term")
            self.assertEqual(rc, 1)

        # Shared machine refuses polite quit outside agent_app_prefixes
        shared_env = {"DEVCLUSTER_HOME": str(self.shared.dc)}
        with mock.patch.dict(os.environ, shared_env), \
             mock.patch.object(desktop, "inspect_process", return_value=fake_proc), \
             mock.patch.object(desktop, "_process_table", return_value=[(99999, 1, 99999, os.getuid(), "Example")]), \
             mock.patch.object(desktop, "_is_cocoa_app", return_value=True), \
             mock.patch.object(sys, "platform", "darwin"):
            rc = desktop.close(99999, fake_proc.start, "quit", "test shared")
            self.assertEqual(rc, 1)

        # Unattended polite quit that refuses never sends SIGTERM
        with mock.patch.dict(os.environ, env), \
             mock.patch.object(desktop, "inspect_process", return_value=fake_proc), \
             mock.patch.object(desktop, "_process_table", return_value=[(99999, 1, 99999, os.getuid(), "Example")]), \
             mock.patch.object(desktop, "_is_cocoa_app", return_value=True), \
             mock.patch.object(desktop, "_polite_quit", return_value=("refused-quit", "unsaved doc")), \
             mock.patch.object(desktop, "_terminate_subtree") as term_mock, \
             mock.patch.object(sys, "platform", "darwin"):
            rc = desktop.close(99999, fake_proc.start, "quit", "test polite")
            self.assertEqual(rc, 1)
            term_mock.assert_not_called()

    def test_process_running_from_kept_folder_is_refused(self):
        kept_dir = self.devbox.path("kept-qa-stack")
        kept_dir.mkdir(parents=True)
        add = self.devbox.run(
            "keep", "add", str(kept_dir), "--until", day(3),
            "--who", "qa", "--why", "active qa stack",
        )
        self.assertEqual(add.returncode, 0, add.stdout + add.stderr)
        fake_proc = desktop.ProcessInfo(
            pid=99998, uid=os.getuid(), ppid=1, pgid=99998, rss_kb=51200,
            start="Tue Dec 8 10:00:00 2026", comm=str(kept_dir / "bin" / "server"),
            args=str(kept_dir / "bin" / "server"),
            exe=str(kept_dir / "bin" / "server"),
            cwd=str(kept_dir),
        )
        with mock.patch.dict(os.environ, {"DEVCLUSTER_HOME": str(self.devbox.dc)}), \
             mock.patch.object(desktop, "inspect_process", return_value=fake_proc), \
             mock.patch.object(desktop, "_process_table", return_value=[(99998, 1, 99998, os.getuid(), "server")]):
            rc = desktop.close(99998, fake_proc.start, "term", "test kept folder")
            self.assertEqual(rc, 1)

    def test_nested_bundle_resolves_inner_app(self):
        bundle_path, app_name, _ = desktop._bundle_info(
            "/Applications/Xcode.app/Contents/Developer/Applications/Simulator.app/Contents/MacOS/Simulator"
        )
        self.assertEqual(bundle_path, "/Applications/Xcode.app/Contents/Developer/Applications/Simulator.app")
        self.assertEqual(app_name, "Simulator")

    def test_headless_chrome_is_not_treated_as_gui_window(self):
        headless = desktop.ProcessInfo(
            pid=45029, uid=os.getuid(), ppid=1, pgid=45029, rss_kb=100000,
            start="Tue Dec 8 10:00:00 2026",
            comm="/Applications/Google Chrome.app/Contents/MacOS/Google Chrome",
            args="/Applications/Google Chrome.app/Contents/MacOS/Google Chrome --headless=new --user-data-dir=/tmp/pw",
            exe="/Applications/Google Chrome.app/Contents/MacOS/Google Chrome",
            bundle_path="/Applications/Google Chrome.app", bundle_id="com.google.Chrome", app_name="Google Chrome",
        )
        with mock.patch.object(sys, "platform", "darwin"):
            self.assertFalse(desktop._has_gui_window(headless, {45029}))

    def test_swap_trigger_makes_cleanup_due_on_unattended_not_personal(self):
        gib = 1024 ** 3
        with mock.patch.dict(os.environ, {"DEVCLUSTER_HOME": str(self.devbox.dc)}), \
             mock.patch.object(desktop, "swap_used_bytes", return_value=10 * gib):
            from devcluster import cleanup
            self.assertEqual(cleanup.due(), 0)
        with mock.patch.dict(os.environ, {"DEVCLUSTER_HOME": str(self.laptop.dc)}), \
             mock.patch.object(desktop, "swap_used_bytes", return_value=10 * gib):
            from devcluster import cleanup
            self.assertEqual(cleanup.due(), 1)

    def test_deterministic_swap_run_does_not_block_under_floor_disk_due(self):
        from devcluster import cleanup
        gib = 1024 ** 3
        started = 1_800_000_000.0
        run_dir = self.devbox.dc / "state" / "cleanup" / "runs" / "20261209T130900Z"
        run_dir.mkdir(parents=True, exist_ok=True)
        (run_dir / "result.json").write_text(json.dumps({
            "started": started,
            "ended": started + 45,
            "status": "ok",
            "summary": {"status": "ok", "stage": "deterministic", "said": "above floor"},
        }))
        latest = self.devbox.dc / "state" / "cleanup" / "latest"
        latest.unlink(missing_ok=True)
        latest.symlink_to(run_dir)
        # 1 hour later: swap-only trigger is still cooled down by the deterministic run
        healthy_vol = [{"path": "/", "floor": "10%", "before_free": 20 * gib, "total": 100 * gib}]
        with mock.patch.dict(os.environ, {"DEVCLUSTER_HOME": str(self.devbox.dc)}), \
             mock.patch.object(cleanup, "clock_now", return_value=started + 3600), \
             mock.patch.object(cleanup, "measure", return_value=healthy_vol), \
             mock.patch.object(desktop, "swap_used_bytes", return_value=10 * gib):
            self.assertEqual(cleanup.due(), 1)
        # 1 hour later: disk actually drops under floor (8% < 10%) -> deterministic run does NOT block
        under_vol = [{"path": "/", "floor": "10%", "before_free": 8 * gib, "total": 100 * gib}]
        with mock.patch.dict(os.environ, {"DEVCLUSTER_HOME": str(self.devbox.dc)}), \
             mock.patch.object(cleanup, "clock_now", return_value=started + 3600), \
             mock.patch.object(cleanup, "measure", return_value=under_vol), \
             mock.patch.object(desktop, "swap_used_bytes", return_value=0):
            self.assertEqual(cleanup.due(), 0)

    def test_deep_run_uses_critical_two_hour_cooldown_below_half_floor(self):
        from devcluster import cleanup
        gib = 1024 ** 3
        started = 1_800_000_000.0
        run_dir = self.devbox.dc / "state" / "cleanup" / "runs" / "20261209T130900Z"
        run_dir.mkdir(parents=True, exist_ok=True)
        (run_dir / "result.json").write_text(json.dumps({
            "started": started,
            "ended": started + 600,
            "status": "warning",
            "summary": {"status": "warning", "said": "deep run finished"},
        }))
        latest = self.devbox.dc / "state" / "cleanup" / "latest"
        latest.unlink(missing_ok=True)
        latest.symlink_to(run_dir)
        # 3 hours later at 8% free (floor 10%, above half-floor 5%): still blocked by 6h cooldown
        mild_vol = [{"path": "/", "floor": "10%", "before_free": 8 * gib, "total": 100 * gib}]
        with mock.patch.dict(os.environ, {"DEVCLUSTER_HOME": str(self.devbox.dc)}), \
             mock.patch.object(cleanup, "clock_now", return_value=started + 3 * 3600), \
             mock.patch.object(cleanup, "measure", return_value=mild_vol), \
             mock.patch.object(desktop, "swap_used_bytes", return_value=0):
            self.assertEqual(cleanup.due(), 1)
        # 3 hours later at 4% free (< half-floor 5%): critical 2h cooldown allows immediate retry
        crit_vol = [{"path": "/", "floor": "10%", "before_free": 4 * gib, "total": 100 * gib}]
        with mock.patch.dict(os.environ, {"DEVCLUSTER_HOME": str(self.devbox.dc)}), \
             mock.patch.object(cleanup, "clock_now", return_value=started + 3 * 3600), \
             mock.patch.object(cleanup, "measure", return_value=crit_vol), \
             mock.patch.object(desktop, "swap_used_bytes", return_value=0):
            self.assertEqual(cleanup.due(), 0)
        # 1 hour later at 4% free: still within 2h critical cooldown
        with mock.patch.dict(os.environ, {"DEVCLUSTER_HOME": str(self.devbox.dc)}), \
             mock.patch.object(cleanup, "clock_now", return_value=started + 3600), \
             mock.patch.object(cleanup, "measure", return_value=crit_vol), \
             mock.patch.object(desktop, "swap_used_bytes", return_value=0):
            self.assertEqual(cleanup.due(), 1)


if __name__ == "__main__":
    unittest.main()
