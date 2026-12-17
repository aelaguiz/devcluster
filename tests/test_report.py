"""The report a machine posts each time its sync runs: sent before the lock, inert without an address
or a key, and never a reason for a sync to fail."""

import getpass
import json
import shutil
import sys
import tempfile
import textwrap
import threading
import unittest
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path

from devcluster import config as configs
from tests.fakes import ClusterTest


class Receiver(BaseHTTPRequestHandler):
    def do_POST(self):
        body = self.rfile.read(int(self.headers["Content-Length"]))
        self.server.posts.append((self.headers["Authorization"], json.loads(body)))
        self.send_response(204)
        self.end_headers()

    def log_message(self, *args):
        pass


class ReportConfigTest(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory(prefix="devcluster-report-cfg-")
        self.root = Path(self._tmp.name)
        (self.root / "machines").mkdir()
        for name in ("devbox", "laptop", "both"):
            (self.root / "machines" / f"{name}.toml").write_text("")
        (self.root / "cluster.toml").write_text("")

    def tearDown(self):
        self._tmp.cleanup()

    def errors(self, text):
        (self.root / "report.toml").write_text(textwrap.dedent(text))
        try:
            configs.load(self.root)
        except configs.ConfigError as error:
            return error.errors
        return []

    def test_valid_report_loads(self):
        self.assertEqual(self.errors("""\
            timeout = 5
            extra = "cat extra.json"
            [to.site]
            url = "https://example.invalid/in"
            key = "~/key"
            [machines.devbox]
            to = "site"
            user = "someone"
            [machines.laptop]
            user = "someone"
            [machines.both]
            to = ["site"]
        """), [])

    def test_invalid_report_rejected(self):
        errors = "\n".join(self.errors("""\
            colour = "blue"
            [to.site]
            url = "https://example.invalid/in"
            [machines.devbox]
            to = "elsewhere"
            [machines.ghost]
            user = "someone"
            [machines.laptop]
            to = ["site", "nowhere"]
            [machines.both]
            to = 3
        """))
        for text in ("unknown setting 'colour'", "to.site needs key", "there is no [to.elsewhere]",
                     "sending a report needs a timeout",
                     "there is no machines/ghost.toml", "there is no [to.nowhere]",
                     "machines.both: to must be a name or a list of names"):
            self.assertIn(text, errors)


def receiver():
    server = HTTPServer(("127.0.0.1", 0), Receiver)
    server.posts = []
    threading.Thread(target=server.serve_forever, daemon=True).start()
    return server


class ReportSyncTest(ClusterTest):
    def setUp(self):
        super().setUp()
        self.server, self.other = receiver(), receiver()
        self.addCleanup(self.server.server_close)
        self.addCleanup(self.other.server_close)
        on = 'mode = "on"\n'
        self.world.config("", {"devbox": on, "laptop": on, "both": on}, {
            "report.toml": textwrap.dedent(f"""\
                timeout = 5
                extra = "sh extra.sh"
                [to.site]
                url = "http://127.0.0.1:{self.server.server_port}/in"
                key = "~/report-key"
                [to.other]
                url = "http://127.0.0.1:{self.other.server_port}/in"
                key = "~/other-key"
                [machines.devbox]
                to = "site"
                user = "{getpass.getuser()}"
                [machines.laptop]
                user = "{getpass.getuser()}"
                [machines.both]
                to = ["other", "site"]
            """),
            # the extra is told which page it is building for
            "extra.sh": """printf '{"devices": {"revision": 1, "members": ["a"]}, "machine": "not-this", "page": "%s"}' "$DEVCLUSTER_TO"\n""",
            "cleanup.toml": '[machines.devbox]\nfloors = { "/" = "1K" }\n',
        })
        self.devbox = self.world.machine("devbox")
        self.laptop = self.world.machine("laptop")

    def test_no_key_sends_nothing(self):
        self.devbox.sync()
        self.assertEqual(self.server.posts, [])

    def test_report_goes_with_each_sync(self):
        self.devbox.path("report-key").write_text("secret-key\n")
        self.devbox.sync()
        self.devbox.sync()
        self.assertEqual(len(self.server.posts), 2)
        key, body = self.server.posts[0]
        self.assertEqual(key, "Bearer secret-key")
        self.assertEqual(body["machine"], "devbox")  # the engine's own facts win over the extra command's
        self.assertEqual(body["devices"], {"revision": 1, "members": ["a"]})
        self.assertEqual(body["page"], "site")
        self.assertEqual("logged_in" in body, shutil.which("launchctl") is not None)  # read from launchd, so Macs only
        self.assertEqual("memory" in body, sys.platform == "darwin")  # macOS's own reading, so Macs only
        self.assertIs(body["disk"], True)  # cleanup.toml gives it a floor, though its plan has no disk-cleanup
        self.assertEqual(body["machines"]["members"], ["both", "devbox"])  # every machine whose `to` names this page
        self.assertIsInstance(body["machines"]["revision"], int)

    def test_memory_is_macos_own_pressure_verdict(self):
        self.devbox.path("report-key").write_text("secret-key\n")
        folder = self.devbox.path("fake-sysctl")
        folder.mkdir()
        sysctl = folder / "sysctl"
        path = f"{folder}:{self.devbox.env()['PATH']}"
        for script, memory in (("echo 1", True), ("echo 2", False), ("echo 4", False), ("exit 1", None)):
            sysctl.write_text(f"#!/bin/sh\n{script}\n")
            sysctl.chmod(0o755)
            self.devbox.sync(PATH=path)
            body = self.server.posts[-1][1]
            self.assertEqual(body.get("memory"), memory, script)  # normal, warning, critical, unreadable: left out

    def test_machine_without_an_address_sends_nothing(self):
        self.laptop.path("report-key").write_text("secret-key\n")
        self.laptop.sync()
        self.assertEqual(self.server.posts, [])

    def test_a_machine_naming_two_pages_sends_each_its_own(self):
        both = self.world.machine("both")
        both.path("report-key").write_text("site-key\n")
        both.path("other-key").write_text("other-key\n")
        both.sync()
        [(site_key, site)], [(other_key, other)] = self.server.posts, self.other.posts
        self.assertEqual((site_key, site["page"], site["machines"]["members"]), ("Bearer site-key", "site", ["both", "devbox"]))
        self.assertEqual((other_key, other["page"], other["machines"]["members"]), ("Bearer other-key", "other", ["both"]))
        self.assertEqual(site["machine"], "both")
        self.assertNotIn("disk", site)  # cleanup.toml gives it no floors

    def test_one_page_failing_leaves_the_others_send_and_the_sync(self):
        both = self.world.machine("both")
        both.path("report-key").write_text("site-key\n")
        both.path("other-key").write_text("other-key\n")
        before = both.sync()
        self.other.shutdown()
        self.other.server_close()  # "other" comes first in its list, and can no longer be reached
        after = both.sync()
        self.assertEqual(len(self.server.posts), 2)
        self.assertEqual([(i["name"], i["state"]) for i in after["items"]],
                         [(i["name"], i["state"]) for i in before["items"]])

    def test_unreachable_address_leaves_the_sync_as_it_was(self):
        self.devbox.path("report-key").write_text("secret-key\n")
        before = self.devbox.sync()
        self.server.shutdown()
        self.server.server_close()
        after = self.devbox.sync()
        self.assertEqual([(i["name"], i["state"]) for i in after["items"]],
                         [(i["name"], i["state"]) for i in before["items"]])


if __name__ == "__main__":
    unittest.main()
