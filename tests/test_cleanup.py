"""Run a local cleanup command on disposable machines and check removal guards."""

import datetime
import fcntl
import json
import os
import tempfile
import textwrap
import time
import unittest
from pathlib import Path

from devcluster import config as configs
from devcluster.cleanup import Guards, report
from tests.fakes import ClusterTest, git, wrap_git

MACHINES = {
    "laptop": 'mode = "on"\ndescription = "The owner\'s laptop"\n',
    "server": 'mode = "on"\n',
}


def at(hour, minute=0):
    """A local time today."""
    now = time.localtime()
    return time.mktime((now.tm_year, now.tm_mon, now.tm_mday, hour, minute, 0, 0, 0, -1))


def day(offset=0):
    return (datetime.date.today() + datetime.timedelta(days=offset)).isoformat()


def sweep_script(body="", summary=None):
    summary = summary if summary is not None else {"status": "ok", "said": "cleared temporary files"}
    write = f"cat > \"$DEVCLUSTER_CLEANUP_RUN/summary.json\" <<'EOF'\n{json.dumps(summary)}\nEOF\n" if summary else ""
    return f'#!/bin/sh\ncat > "$DEVCLUSTER_CLEANUP_RUN/input"\necho "$DEVCLUSTER_CLEANUP_PROTOCOL" > protocol\necho "$DEVCLUSTER_MACHINE" > "$DEVCLUSTER_CLEANUP_RUN/machine.txt"\n{body}\n{write}'


class CleanupTest(ClusterTest):
    def cluster(self, cleanup=None, cluster=""):
        if cleanup is None:
            cleanup = """command = '"$HOME/sweep"'"""
        files = {}
        if cleanup:
            files["cleanup.toml"] = cleanup
        self.world.config(cluster, MACHINES, files)
        self.laptop = self.world.machine("laptop")
        return self.laptop

    def sweep(self, machine, body="", summary=None):
        path = machine.path("sweep")
        path.write_text(sweep_script(body, summary))
        path.chmod(0o755)

    def latest(self, machine):
        return Path(os.path.realpath(machine.dc / "state" / "cleanup" / "latest"))

    def folder(self, machine, rel, files=("a.bin",)):
        path = machine.path(rel)
        path.mkdir(parents=True)
        for name in files:
            (path / name).write_text("x" * 5000)
        return path

    def keep_entry(self, machine, path, until, key="path"):
        return f'[[keep]]\nmachine = "{machine}"\n{key} = "{path}"\nwho = "qa"\nwhy = "fixture"\nuntil = "{until}"\n\n'


class Run(CleanupTest):
    def test_old_command_cannot_start_during_upgrade(self):
        old = """command = 'touch "$HOME/legacy-started"'"""
        laptop = self.cluster()
        for section in ("", "[machines.laptop]"):
            self.world.commit("config", {
                "cleanup.toml": f'{old}\n{section}\nnotes = "old.md"\n',
                "old.md": "Legacy instructions",
            })
            laptop.sync()
            for mode in ((), ("--dry-run",), ("due",)):
                result = laptop.run("cleanup", *mode)
                self.assertEqual(result.returncode, 1)
                self.assertIn("legacy cleanup command", result.stdout)
            self.assertFalse(laptop.path("legacy-started").exists())
        self.world.commit("config", {"cleanup.toml": """command = '"$HOME/sweep"'"""})
        laptop.sync()
        self.sweep(laptop)
        result = laptop.run("cleanup", "--dry-run")
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)

    def test_command_ignores_old_folder_exemptions(self):
        laptop = self.cluster()
        dead = self.folder(laptop, "workspace/task-1")
        kept = self.folder(laptop, "workspace/results")
        self.world.commit("config", {"keep.toml": self.keep_entry("laptop", os.path.realpath(kept), day(7))})
        laptop.sync()
        self.sweep(laptop, f'echo "{dead}" > keep.txt\ndevcluster cleanup rm "{dead}" "{kept}"')
        result = laptop.run("cleanup")
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        last = result.stdout.strip().splitlines()[-1]
        self.assertTrue(last.startswith("freed "), last)
        self.assertIn(": cleared temporary files", last)
        self.assertFalse(dead.exists())
        self.assertFalse(kept.exists())
        run = self.latest(laptop)
        removed = [json.loads(line) for line in (run / "removed.jsonl").read_text().splitlines()]
        self.assertEqual([r["path"] for r in removed], [os.path.realpath(dead), os.path.realpath(kept)])
        self.assertGreater(removed[0]["bytes"], 0)
        self.assertEqual((run / "machine.txt").read_text().strip(), "laptop")
        record = json.loads((run / "result.json").read_text())
        self.assertEqual(record["status"], "ok")
        self.assertEqual([v["path"] for v in record["volumes"]], ["/"])
        self.assertIsInstance(record["volumes"][0]["after_free"], int)

    def test_protocol_and_process_snapshot(self):
        laptop = self.cluster()
        self.world.commit("config", {
            "keep.toml": "invalid legacy file",
            "keep-processes.toml": self.keep_entry("laptop", "browser", day(1), "process"),
        })
        laptop.sync()
        self.sweep(laptop)
        result = laptop.run("cleanup")
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        run = self.latest(laptop)
        self.assertEqual(run.stat().st_mode & 0o777, 0o700)
        self.assertEqual((run / "protocol").read_text().strip(), "2")
        self.assertEqual((run / "input").read_bytes(), b"")
        self.assertFalse((run / "brief.md").exists())
        self.assertFalse((run / "keep.txt").exists())
        self.assertEqual((run / "keep-processes.txt").read_text(), "browser\n")
        listing = laptop.run("keep", "list", "--all")
        self.assertEqual(listing.returncode, 0)
        self.assertIn("process:browser", listing.stdout)

    def test_configured_preview_preserves_old_run_history(self):
        laptop = self.cluster()
        old = laptop.dc / "state" / "cleanup" / "runs" / "old"
        old.mkdir(parents=True)
        (old / "result.json").write_text('{"started": 1}')
        self.sweep(laptop, summary={"status": "ok", "dry_run": True})
        result = laptop.run("cleanup")
        self.assertIn("dry run: would remove 0 paths", result.stdout)
        self.assertTrue(json.loads((self.latest(laptop) / "result.json").read_text())["dry_run"])
        self.assertTrue(old.exists())

    def test_preview_detail_read_error_fails_the_run(self):
        laptop = self.cluster()
        self.sweep(laptop, "mkdir would-remove.jsonl")
        result = laptop.run("cleanup", "--dry-run")
        self.assertEqual(result.returncode, 1)
        self.assertIn("cannot read preview entries", result.stdout)
        record = json.loads((self.latest(laptop) / "result.json").read_text())
        self.assertEqual(record["status"], "failed")

    def test_a_dry_run_removes_nothing_and_says_what_would_go(self):
        laptop = self.cluster()
        dead = self.folder(laptop, "workspace/task-1")
        self.sweep(laptop, f'devcluster cleanup rm "{dead}"')
        result = laptop.run("cleanup", "--dry-run")
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertTrue(dead.exists())
        last = result.stdout.strip().splitlines()[-1]
        self.assertTrue(last.startswith("dry run: would remove 1 path, "), last)
        run = self.latest(laptop)
        self.assertTrue(json.loads((run / "result.json").read_text())["dry_run"])
        would = [json.loads(line) for line in (run / "would-remove.jsonl").read_text().splitlines()]
        self.assertEqual(would[0]["path"], os.path.realpath(dead))
        self.assertFalse((run / "removed.jsonl").exists())

    def test_a_missing_summary_fails_the_run(self):
        laptop = self.cluster()
        self.sweep(laptop, "exit 3", summary={})
        result = laptop.run("cleanup")
        self.assertEqual(result.returncode, 1)
        self.assertIn("failed: the command wrote no summary.json (the command exited 3)", result.stdout)

    def test_a_summary_with_no_known_status_fails_the_run(self):
        laptop = self.cluster()
        self.sweep(laptop, summary={"status": "great", "said": "all good"})
        result = laptop.run("cleanup")
        self.assertEqual(result.returncode, 1)
        self.assertIn("summary.json's status is 'great'", result.stdout)

    def test_the_command_saying_it_failed_fails_the_run(self):
        laptop = self.cluster()
        self.sweep(laptop, summary={"status": "failed", "said": "the snapshot came back empty"})
        result = laptop.run("cleanup")
        self.assertEqual(result.returncode, 1)
        self.assertTrue(result.stdout.strip().startswith("failed: the snapshot came back empty; freed"), result.stdout)

    def test_a_warning_is_reported_and_the_run_counts(self):
        laptop = self.cluster()
        self.sweep(laptop, summary={"status": "warning", "said": "the VM didn't answer, so its disk wasn't checked"})
        result = laptop.run("cleanup")
        self.assertEqual(result.returncode, 0)
        self.assertIn("; warning: the VM didn't answer, so its disk wasn't checked", result.stdout)

    def test_nonzero_exit_fails_even_after_a_success_summary(self):
        laptop = self.cluster()
        body = """cat > "$DEVCLUSTER_CLEANUP_RUN/summary.json" <<'EOF'\n{"status": "ok", "said": "cleared temporary files"}\nEOF\nexit 7"""
        self.sweep(laptop, body=body, summary={})
        result = laptop.run("cleanup")
        self.assertEqual(result.returncode, 1)
        self.assertIn("failed: the command exited 7", result.stdout)

    def test_a_volume_still_under_its_floor_is_a_warning(self):
        laptop = self.cluster(cleanup='command = \'"$HOME/sweep"\'\n[machines.laptop]\nfloors = { "/" = "100%" }\n')
        self.sweep(laptop)
        result = laptop.run("cleanup")
        self.assertEqual(result.returncode, 0)
        self.assertIn("warning: cleared temporary files; / is still under its 100% floor with ", result.stdout)
        self.assertEqual(json.loads((self.latest(laptop) / "result.json").read_text())["status"], "warning")

    def test_a_floor_that_is_met_is_no_warning(self):
        laptop = self.cluster(cleanup='command = \'"$HOME/sweep"\'\n[machines.laptop]\nfloors = { "/" = "1K" }\n')
        self.sweep(laptop)
        result = laptop.run("cleanup")
        self.assertNotIn("warning", result.stdout)
        self.assertIn("freed ", result.stdout)

    def test_low_space_alone_never_triggers_cleanup(self):
        laptop = self.cluster(cleanup="""command = "true"
[machines.laptop]
floors = { "/" = "100%" }
""")
        self.assertEqual(laptop.run("cleanup", "due").returncode, 1)

    def test_not_due_without_a_cleanup(self):
        laptop = self.cluster(cleanup="")
        due = laptop.run("cleanup", "due")
        self.assertEqual(due.returncode, 1)
        self.assertIn("no cleanup is set up for this machine", due.stdout)

    def test_a_missing_drive_is_skipped_and_named(self):
        laptop = self.cluster(cleanup='command = \'"$HOME/sweep"\'\n[machines.laptop]\nfloors = { "/" = "1K", "/devcluster-no-such-drive" = "10%" }\n')
        self.sweep(laptop)
        result = laptop.run("cleanup")
        self.assertIn("/devcluster-no-such-drive isn't mounted, so it wasn't cleaned", result.stdout)
        self.assertTrue(json.loads((self.latest(laptop) / "result.json").read_text())["volumes"][1]["missing"])

    def test_a_run_past_its_time_is_stopped_with_its_command(self):
        laptop = self.cluster(cleanup='command = \'"$HOME/sweep"\'\ntimeout = 2\n')
        self.sweep(laptop, 'sleep 60 &\necho $! > "$DEVCLUSTER_CLEANUP_RUN/child.pid"\nwait', summary={})
        began = time.time()
        result = laptop.run("cleanup")
        self.assertLess(time.time() - began, 40)
        self.assertEqual(result.returncode, 1)
        self.assertIn("failed: stopped after 2s, before it wrote its summary", result.stdout)
        child = int((self.latest(laptop) / "child.pid").read_text())
        time.sleep(0.5)
        with self.assertRaises(ProcessLookupError):
            os.kill(child, 0)

    def test_no_command_means_no_run(self):
        laptop = self.cluster(cleanup="")
        result = laptop.run("cleanup")
        self.assertEqual(result.returncode, 1)
        self.assertIn("cleanup.toml names no command", result.stdout)

    def test_a_second_run_waits_for_the_first(self):
        laptop = self.cluster()
        self.sweep(laptop)
        folder = laptop.dc / "state" / "cleanup"
        folder.mkdir(parents=True)
        with open(folder / "run.lock", "a+") as held:
            fcntl.flock(held, fcntl.LOCK_EX | fcntl.LOCK_NB)
            held.write("4242\n")
            held.flush()
            result = laptop.run("cleanup")
        self.assertEqual(result.returncode, 0)
        self.assertIn("didn't start: another cleanup run is going on this machine (process 4242)", result.stdout)
        self.assertFalse((folder / "runs").exists() and any((folder / "runs").iterdir()))

    def test_old_run_folders_are_removed(self):
        laptop = self.cluster(cleanup='command = \'"$HOME/sweep"\'\nkeep_days = 14\n')
        self.sweep(laptop)
        runs = laptop.dc / "state" / "cleanup" / "runs"
        old, recent = runs / "20200101T000000Z", runs / "20200102T000000Z"
        for path, age in ((old, 20), (recent, 3)):
            path.mkdir(parents=True)
            stamp = time.time() - age * 86400
            os.utime(path, (stamp, stamp))
        tampered = runs / "20200103T000000Z"
        tampered.mkdir(parents=True)
        (tampered / "result.json").write_text(json.dumps({"started": time.time() - 20 * 86400}))
        future = time.time() + 365 * 86400
        os.utime(tampered, (future, future))
        kept_run = runs / "20200104T000000Z"
        saved = kept_run / "evidence"
        saved.mkdir(parents=True)
        (kept_run / "result.json").write_text(json.dumps({"started": time.time() - 20 * 86400}))
        self.world.commit("config", {"keep.toml": self.keep_entry("laptop", os.path.realpath(saved), day(7))})
        laptop.sync()
        laptop.run("cleanup")
        self.assertFalse(old.exists())
        self.assertFalse(tampered.exists())
        self.assertFalse(kept_run.exists())
        self.assertTrue(recent.exists())
        self.assertTrue(self.latest(laptop).exists())

    def test_the_nightly_item_shows_the_runs_last_line(self):
        laptop = self.cluster(cluster='[[nightly]]\nname = "disk-cleanup"\nrun = \'"$HOME/bin/devcluster" cleanup\'\ntimeout = 6000\n')
        self.sweep(laptop)
        laptop.sync(now=at(2))
        done = laptop.dc / "state" / "nightly" / "disk-cleanup" / "exit"
        for _ in range(200):
            if done.exists():
                break
            time.sleep(0.1)
        laptop.sync(now=at(2, 5))
        item = self.assertState(laptop, "disk-cleanup", "ok", ": freed ")
        self.assertIn("cleared temporary files", item["summary"])


class Remove(CleanupTest):
    def test_outside_a_run_every_guard_still_holds(self):
        laptop = self.cluster()
        kept = self.folder(laptop, "workspace/results")
        plain = self.folder(laptop, "workspace/old-task")
        self.world.commit("config", {"keep.toml": self.keep_entry("laptop", os.path.realpath(kept), day(1))})
        laptop.sync()
        result = laptop.run("cleanup", "rm", str(kept), str(laptop.path("workspace")), str(laptop.path("nothing-here")), str(plain))
        self.assertEqual(result.returncode, 1)
        self.assertIn("refused, it's a home folder, a workspace root or a place task folders live, not a task folder", result.stdout)
        self.assertIn(f"refused, it doesn't exist: {laptop.path('nothing-here')}", result.stdout)
        self.assertIn(f"removed {os.path.realpath(plain)} (", result.stdout)
        self.assertFalse(kept.exists())
        self.assertFalse(plain.exists())

    def test_the_dry_run_flag_before_rm_removes_nothing(self):
        laptop = self.cluster()
        plain = self.folder(laptop, "workspace/old-task")
        result = laptop.run("cleanup", "--dry-run", "rm", str(plain))
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertIn("would remove", result.stdout)
        self.assertTrue(plain.exists())

    def test_locked_linked_worktree_and_its_task_folder_are_refused(self):
        laptop = self.cluster()
        primary = self.folder(laptop, "workspace/primary", files=())
        git(primary, "init", "--quiet")
        git(primary, "commit", "--quiet", "--allow-empty", "-m", "Initial commit")
        task = self.folder(laptop, "workspace/task", files=())
        locked = task / "nested" / "linked worktree"
        unlocked = task / "unlocked"
        git(primary, "worktree", "add", "--detach", "--lock", "--reason", "experiment still running", str(locked))
        git(primary, "worktree", "add", "--detach", str(unlocked))
        generated = self.folder(laptop, "workspace/task/nested/linked worktree/build")

        for dry_run in (True, False):
            args = ("--dry-run",) if dry_run else ()
            result = laptop.run("cleanup", *args, "rm", str(locked), str(task), str(generated), str(unlocked))
            self.assertEqual(result.returncode, 1, result.stdout + result.stderr)
            self.assertEqual(result.stdout.count("locked linked worktree ("), 2, result.stdout)
            self.assertEqual(result.stdout.count("experiment still running"), 2, result.stdout)
            self.assertTrue((locked / ".git").is_file())
            self.assertEqual(generated.exists(), dry_run)
            self.assertEqual(unlocked.exists(), dry_run)

        # Unlocking is the owner's decision; once unlocked, the guard no longer protects it.
        git(primary, "worktree", "unlock", str(locked))
        result = laptop.run("cleanup", "rm", str(task))
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertFalse(task.exists())

    def test_a_link_is_refused_and_what_it_points_to_stays(self):
        laptop = self.cluster()
        store = self.folder(laptop, "store")
        link = laptop.path("workspace/policies")
        link.parent.mkdir(parents=True)
        link.symlink_to(store)
        result = laptop.run("cleanup", "rm", str(link), str(link) + "/")
        self.assertEqual(result.returncode, 1)
        self.assertEqual(result.stdout.count("refused, it's a link"), 2)
        self.assertTrue((store / "a.bin").exists())


class Guarding(unittest.TestCase):
    """The guards on their own, with nothing removed."""

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory(prefix="devcluster-guards-")
        root = Path(os.path.realpath(self._tmp.name))
        self.home = root / "home"
        self.data = root / "data"
        for path in ("home/workspace/task", "home/workspace/results/round-1", "data/runs/a", "data/mounted/inside", "outside/x"):
            (root / path).mkdir(parents=True)
        (self.home / "link").symlink_to(root / "outside")
        self.root = root
        self.guards = Guards(str(self.home), [str(self.home), str(self.data)],
                             {str(self.data / "mounted"), "/"})

    def tearDown(self):
        self._tmp.cleanup()

    def refusal(self, rel):
        return self.guards.refusal(str(self.root / rel))

    def test_a_dead_task_folder_passes(self):
        self.assertIsNone(self.refusal("home/workspace/task"))
        self.assertIsNone(self.refusal("data/runs/a"))

    def test_workspace_root_is_protected(self):
        self.assertTrue(self.refusal("home/workspace").startswith("it's a home folder"))

    def test_mounts_and_what_holds_them_are_refused(self):
        self.assertEqual(self.refusal("data/mounted"), "it's a mount")
        self.assertEqual(self.refusal("data"), "it's a home folder, a workspace root or a place task folders live, not a task folder")
        self.guards.places.append(str(self.root))
        self.guards.never.discard(str(self.data))
        self.assertEqual(self.refusal("data"), "it holds a mount")

    def test_a_path_through_a_link_is_refused(self):
        self.assertIn("link", self.refusal("home/link/.") or "")
        self.assertTrue(self.refusal("home/link/x").startswith("it goes through the link"), self.refusal("home/link/x"))
        self.assertTrue(self.refusal("home/workspace/task/../task").startswith("it has '..' in it"))

    def test_other_capitals_name_the_same_folder(self):
        if not os.path.exists(str(self.root / "home/WORKSPACE")):
            self.skipTest("this disk tells capitals apart, so other capitals name another folder")
        self.assertTrue(self.refusal("home/WORKSPACE").startswith("it's a home folder"), self.refusal("home/WORKSPACE"))

    def test_canonical_does_not_open_or_list_paths(self):
        from unittest import mock
        from devcluster.cleanup import canonical
        with mock.patch("os.open", side_effect=AssertionError("os.open must not be called")), \
             mock.patch("os.listdir", side_effect=AssertionError("os.listdir must not be called")):
            self.assertEqual(canonical(str(self.home / "workspace/results")), os.path.realpath(self.home / "workspace/results"))
            self.assertEqual(canonical("/Volumes/ExternalDrive/archive/dumps"), os.path.realpath("/Volumes/ExternalDrive/archive/dumps"))

    def test_home_root_links_and_folders_outside_task_places_are_refused(self):
        self.assertTrue(self.refusal("home").startswith("it's a home folder"))
        self.assertTrue(self.guards.refusal("/").startswith("it's a home folder"))
        self.assertTrue(self.refusal("home/link").startswith("it's a link"))
        self.assertEqual(self.refusal("outside/x"), "it's outside the places task folders live")
        self.assertEqual(self.refusal("home/nothing"), "it doesn't exist")

    def test_xcode_bundle_guard(self):
        apps = self.root / "Applications"
        for name in ("Xcode-26.4.app", "Xcode-27.2.app", "Safari.app"):
            (apps / name / "Contents" / "Developer").mkdir(parents=True)
        guards = Guards(
            home=str(self.root / "home"),
            places=[str(self.root / "home")],
            mounts=set(),
            apps_root=str(apps),
            active_xcode=str(apps / "Xcode-27.2.app" / "Contents" / "Developer"),
        )
        self.assertIsNone(guards.refusal(str(apps / "Xcode-26.4.app")))
        self.assertTrue(guards.refusal(str(apps / "Xcode-27.2.app")).startswith("it's the active Xcode"))
        self.assertEqual(guards.refusal(str(apps / "Safari.app")), "it's outside the places task folders live")
        self.assertEqual(guards.refusal(str(apps / "Xcode-26.4.app" / "Contents")), "it's outside the places task folders live")
        self.assertTrue(guards.refusal(str(apps)).startswith("it's a home folder"))

    def test_relative_gitfile_and_a_lock_without_a_reason(self):
        primary = self.home / "workspace" / "primary repo"
        primary.mkdir()
        git(primary, "init", "--quiet")
        git(primary, "commit", "--quiet", "--allow-empty", "-m", "Initial commit")
        worktree = self.home / "workspace" / "task" / "nested" / "worktree"
        git(primary, "worktree", "add", "--detach", "--lock", str(worktree))
        marker = worktree / ".git"
        admin = Path(marker.read_text().rstrip("\r\n").removeprefix("gitdir: "))
        marker.write_text("gitdir: " + os.path.relpath(admin, worktree) + "\n")
        # Git itself accepts this relative path, including the space in the repository name.
        self.assertEqual(git(worktree, "rev-parse", "--show-toplevel"), str(worktree))
        self.assertIn("locked linked worktree (", self.refusal("home/workspace/task") or "")

    def test_a_separate_gitdir_without_a_lock_passes(self):
        repository = self.home / "workspace" / "task"
        admin = self.home / "workspace" / "separate.git"
        git(repository, "init", "--quiet", "--separate-git-dir", str(admin))
        self.assertIsNone(self.refusal("home/workspace/task"))

    def test_an_unreadable_nested_directory_cannot_pass_the_guard(self):
        from unittest import mock

        nested = self.home / "workspace" / "task" / "unreadable"
        nested.mkdir()
        scandir = os.scandir

        def denied(path):
            if str(path) == str(nested):
                raise PermissionError(f"permission denied: {path}")
            return scandir(path)

        with mock.patch("os.scandir", side_effect=denied):
            refusal = self.refusal("home/workspace/task")
        self.assertIn("couldn't be checked for locked linked worktrees", refusal)
        self.assertIn(str(nested), refusal)

    def test_special_and_unreadable_locks_are_refused(self):
        from unittest import mock

        worktree = self.home / "workspace" / "task"
        admin = self.home / "admin"
        admin.mkdir()
        (admin / "commondir").write_text("../..\n")
        (worktree / ".git").write_text(f"gitdir: {admin}\n")
        lock = admin / "locked"
        outside = admin / "other"
        outside.write_text("do not read")
        path_open = Path.open

        def denied(path, *args, **kwargs):
            if path == lock:
                raise AssertionError("must not open a special lock")
            return path_open(path, *args, **kwargs)

        # Reading a FIFO would hang cleanup; reading a symlink could disclose unrelated contents.
        os.mkfifo(lock)
        with mock.patch.object(Path, "open", denied):
            self.assertIn("is not a regular file", self.refusal("home/workspace/task"))
        lock.unlink()
        lock.symlink_to(outside)
        with mock.patch.object(Path, "open", denied):
            refusal = self.refusal("home/workspace/task")
            self.assertIn("is not a regular file", refusal)
            self.assertNotIn("do not read", refusal)
        lock.unlink()
        lock.write_text("locked\n")

        def unreadable(path, *args, **kwargs):
            if path == lock:
                raise PermissionError("permission denied")
            return path_open(path, *args, **kwargs)

        with mock.patch.object(Path, "open", unreadable):
            self.assertIn("couldn't be checked for locked linked worktrees", self.refusal("home/workspace/task"))

    def test_lock_search_stays_out_of_git_metadata_and_directory_symlinks(self):
        from unittest import mock

        target = self.home / "workspace" / "task"
        (target / ".git" / "objects").mkdir(parents=True)
        bare = target / "bare.git"
        (bare / "objects").mkdir(parents=True)
        (bare / "HEAD").write_text("ref: refs/heads/main\n")
        outside = self.home / "workspace" / "results"
        (target / "linked-directory").symlink_to(outside)
        scandir = os.scandir

        def guarded_scandir(path):
            self.assertFalse(str(path).startswith(str(target / ".git")))
            self.assertFalse(str(path).startswith(str(bare / "objects")))
            self.assertFalse(str(path).startswith(str(target / "linked-directory")))
            return scandir(path)

        with mock.patch("os.scandir", side_effect=guarded_scandir):
            self.assertIsNone(self.refusal("home/workspace/task"))

    def test_git_root_with_live_linked_worktree_is_refused(self):
        primary = self.root / "home" / "workspace" / "sandbox" / "repo-root"
        wt_admin = primary / ".git" / "worktrees" / "active-wt"
        wt_admin.mkdir(parents=True)
        live_wt = self.root / "home" / "workspace" / "repo-worktrees" / "active-wt"
        live_wt.mkdir(parents=True)
        (wt_admin / "gitdir").write_text(str(live_wt / ".git") + "\n")
        self.assertTrue((self.refusal("home/workspace/sandbox/repo-root") or "").startswith("it backs a linked worktree"))
        # Deleting the parent folder holding that Git root is refused too while the worktree lives outside it.
        self.assertTrue((self.refusal("home/workspace/sandbox") or "").startswith("it backs a linked worktree"))
        # Once the linked worktree itself is gone, the stale entry no longer blocks deletion.
        live_wt.rmdir()
        self.assertIsNone(self.refusal("home/workspace/sandbox/repo-root"))
        # A bare Git root (HEAD + worktrees/<name>/gitdir) is guarded the same way.
        bare = self.root / "home" / "workspace" / "bare-root.git"
        (bare / "worktrees" / "wt2").mkdir(parents=True)
        (bare / "HEAD").write_text("ref: refs/heads/main\n")
        live_wt2 = self.root / "home" / "workspace" / "repo-worktrees" / "wt2"
        live_wt2.mkdir(parents=True)
        (bare / "worktrees" / "wt2" / "gitdir").write_text(str(live_wt2 / ".git") + "\n")
        self.assertTrue((self.refusal("home/workspace/bare-root.git") or "").startswith("it backs a linked worktree"))
        live_wt2.rmdir()
        self.assertIsNone(self.refusal("home/workspace/bare-root.git"))


class Report(unittest.TestCase):
    def test_lines(self):
        gib = 2 ** 30
        volumes = [{"path": "/", "floor": "150G", "before_free": 52 * gib, "after_free": 281 * gib, "total": 900 * gib},
                   {"path": "/data", "floor": "10%", "before_free": 300 * gib, "after_free": 595 * gib, "total": 983 * gib}]
        line, status = report(volumes, {"status": "ok", "said": "cleared 137 dead folders"}, None, False, (0, 0))
        self.assertEqual(line, "freed 524 GiB (/ 229 GiB, /data 295 GiB): cleared 137 dead folders")
        self.assertEqual(status, "ok")
        volumes[0]["after_free"] = 100 * gib
        line, status = report(volumes, {"status": "ok", "said": "done"}, None, False, (0, 0))
        self.assertEqual(status, "warning")
        self.assertIn("/ is still under its 150G floor with 100 GiB free", line)
        preview, status = report(volumes, {"status": "ok"}, None, True, (2, 123))
        self.assertEqual(status, "warning")
        self.assertIn("dry run: would remove 2 paths, 123 B", preview)
        self.assertIn("/ is still under its 150G floor", preview)


class ProcessList(CleanupTest):
    def setUp(self):
        super().setUp()
        self.cluster()
        self.server = self.world.machine("server")
        self.signature = "test-runner"

    def origin_keep(self):
        checkout = self.world.work / "config"
        git(checkout, "pull", "--quiet", "--ff-only")
        path = checkout / "keep-processes.toml"
        return configs.read_keep_processes(path, {"laptop", "server"}, []) if path.exists() else []

    def add(self, signature, until, why="still reading it", machine=None, **extra):
        args = ["keep", "add", "--process", signature, "--until", until, "--who", "the graders", "--why", why]
        if machine:
            args += ["--machine", machine]
        return self.laptop.run(*args, **extra)

    def test_add_reaches_every_machine(self):
        result = self.add(self.signature, day(7))
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertIn(f"kept process {self.signature} on laptop until {day(7)}", result.stdout)
        entries = self.origin_keep()
        self.assertEqual([(e["machine"], e["process"], e["until"].isoformat()) for e in entries], [("laptop", self.signature, day(7))])
        self.assertEqual(self.laptop.git(".devcluster/config", "status", "--porcelain"), "")
        self.server.sync()
        listed = self.server.run("keep", "list", "--all")
        self.assertIn(self.signature, listed.stdout)
        self.assertIn("the graders: still reading it", listed.stdout)

    def test_adding_again_renews_and_expired_entries_drop_out(self):
        self.world.commit("config", {"keep-processes.toml": self.keep_entry("server", "old", day(-2), "process")})
        self.laptop.sync()
        self.add(self.signature, day(3))
        result = self.add(self.signature, day(10), why="the reruns need it too")
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        entries = self.origin_keep()
        self.assertEqual(len(entries), 1)
        self.assertEqual(entries[0]["until"].isoformat(), day(10))
        self.assertEqual(entries[0]["why"], "the reruns need it too")

    def test_a_dry_run_writes_nothing_and_records_the_keep(self):
        run_dir = self.folder(self.laptop, "dry-run")
        result = self.add(self.signature, day(7), DEVCLUSTER_CLEANUP_DRY_RUN="1", DEVCLUSTER_CLEANUP_RUN=str(run_dir))
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertIn("dry run, nothing written", result.stdout)
        self.assertEqual(self.origin_keep(), [])
        self.assertIn(self.signature, (run_dir / "would-keep.jsonl").read_text())

    def test_remove(self):
        self.add(self.signature, day(3))
        result = self.laptop.run("keep", "remove", "--process", self.signature)
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertEqual(self.origin_keep(), [])
        again = self.laptop.run("keep", "remove", "--process", self.signature)
        self.assertEqual(again.returncode, 1)
        self.assertIn("isn't on the keep list", again.stderr)

    def test_another_machine(self):
        result = self.add(self.signature, day(5), machine="server")
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertEqual(self.origin_keep()[0]["machine"], "server")

    def test_folder_commands_fail_before_any_write(self):
        path = str(self.folder(self.laptop, "workspace/task"))
        before = self.laptop.git(".devcluster/config", "rev-parse", "HEAD")
        for args in (["add", path, "--until", day(2), "--who", "test", "--why", "qa"],
                     ["remove", path], ["add", path, "--process", "test", "--until", day(2),
                                        "--who", "test", "--why", "qa"]):
            result = self.laptop.run("keep", *args)
            self.assertEqual(result.returncode, 2, result.stdout + result.stderr)
        self.assertEqual(self.laptop.git(".devcluster/config", "rev-parse", "HEAD"), before)
        self.assertEqual(self.laptop.git(".devcluster/config", "status", "--porcelain"), "")
        self.assertFalse((self.laptop.dc / "config" / "keep.toml").exists())

    def test_a_date_that_has_passed_or_a_bad_one_is_refused(self):
        self.assertIn("has passed", self.add(self.signature, day(-1)).stderr)
        self.assertIn("isn't one", self.add(self.signature, "next week").stderr)
        self.assertEqual(self.origin_keep(), [])

    def test_when_another_machine_pushes_first_both_changes_land(self):
        admin = self.world.work / "config"
        real_push = f'(cd "{admin}" && "$real" pull --quiet --ff-only && echo other > other.txt && "$real" add other.txt && "$real" commit --quiet -m Other && "$real" push --quiet origin HEAD)'
        path = wrap_git(self.laptop, '*" push "*', before=real_push)
        result = self.add(self.signature, day(4), PATH=path)
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertTrue(self.laptop.path("wrapped-fired").exists())
        self.assertEqual(len(self.origin_keep()), 1)
        self.assertTrue((admin / "other.txt").exists())
        log = git(admin, "log", "--format=%s", "-3")
        self.assertEqual(log.splitlines()[:2], [f"Keep process {self.signature} on laptop until {day(4)}: still reading it", "Other"])
        self.assertEqual(self.laptop.git(".devcluster/config", "rev-list", "--count", "HEAD", "--not", "--remotes"), "0")

    def test_a_push_that_fails_undoes_its_commit(self):
        self.laptop.git(".devcluster/config", "remote", "set-url", "--push", "origin", str(self.world.root / "no-such-remote.git"))
        result = self.add(self.signature, day(4))
        self.assertEqual(result.returncode, 1)
        self.assertIn("couldn't push the keep list", result.stderr)
        self.assertEqual(self.laptop.git(".devcluster/config", "rev-list", "--count", "HEAD", "--not", "--remotes"), "0")
        self.assertFalse((self.laptop.dc / "config" / "keep-processes.toml").exists())

    def test_a_commit_that_fails_leaves_nothing_staged(self):
        hook = self.laptop.dc / "config" / ".git" / "hooks" / "pre-commit"
        hook.write_text("#!/bin/sh\nexit 1\n")
        hook.chmod(0o755)
        result = self.add(self.signature, day(4))
        self.assertEqual(result.returncode, 1)
        self.assertIn("couldn't commit the keep list", result.stderr)
        self.assertEqual(self.laptop.git(".devcluster/config", "status", "--porcelain"), "")
        hook.unlink()
        again = self.add(self.signature, day(4))
        self.assertEqual(again.returncode, 0, again.stdout + again.stderr)

    def test_uncommitted_changes_to_the_list_here_stop_a_write(self):
        (self.laptop.dc / "config" / "keep-processes.toml").write_text("# someone's edit\n")
        result = self.add(self.signature, day(4))
        self.assertEqual(result.returncode, 1)
        self.assertIn("has changes nobody committed", result.stderr)


class CheckConfig(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory(prefix="devcluster-config-")
        self.root = Path(self._tmp.name)
        (self.root / "machines").mkdir()
        (self.root / "machines" / "laptop.toml").write_text("")
        (self.root / "cluster.toml").write_text("")

    def tearDown(self):
        self._tmp.cleanup()

    def errors(self, **files):
        for name, text in files.items():
            (self.root / name.replace("_", ".")).write_text(textwrap.dedent(text))
        try:
            configs.load(self.root)
        except configs.ConfigError as error:
            return error.errors
        return []

    def test_legacy_file_ignored_and_cleanup_file_loaded(self):
        (self.root / "files").mkdir()
        (self.root / "files" / "notes.md").write_text("notes\n")
        self.assertEqual(self.errors(
            keep_toml=f'[[keep]]\nmachine = "laptop"\npath = "/data/x"\nwho = "a"\nwhy = "b"\nuntil = "{day(-30)}"\n',
            cleanup_toml='command = "sweep"\nnotes = "files/notes.md"\n[machines.laptop]\nnotes = "files/notes.md"\nfloors = { "/" = "150G", "/data" = "10%" }\n',
        ), [])
        config = configs.load(self.root)
        self.assertFalse(hasattr(config, "keep"))
        self.assertEqual(config.cleanup_machines["laptop"]["floors"]["/"], "150G")

    def test_cleanup_file_problems(self):
        errors = self.errors(cleanup_toml="""\
            command = "sweep"
            notes = "files/missing.md"
            colour = "red"
            [machines.desktop]
            [machines.laptop]
            floors = { "/" = "lots", "data" = "10%" }
            """)
        text = "\n".join(errors)
        self.assertIn("cleanup.toml: notes files/missing.md isn't in the config repo", text)
        self.assertIn("cleanup.toml: unknown setting 'colour'", text)
        self.assertIn("machines.desktop: there is no machines/desktop.toml", text)
        self.assertIn("the floor for / is a size", text)
        self.assertIn("'data' isn't one", text)


if __name__ == "__main__":
    unittest.main()
