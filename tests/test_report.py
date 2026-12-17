"""The report a machine posts each time its sync runs: sent before the lock, inert without an address
or a key, and never a reason for a sync to fail."""

import getpass
import json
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
        for name in ("devbox", "laptop"):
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
            memory_reserve = "8G"
            [machines.laptop]
            user = "someone"
        """), [])

    def test_invalid_report_rejected(self):
        errors = "\n".join(self.errors("""\
            colour = "blue"
            [to.site]
            url = "https://example.invalid/in"
            [machines.devbox]
            to = "elsewhere"
            memory_reserve = "10%"
            [machines.ghost]
            user = "someone"
        """))
        for text in ("unknown setting 'colour'", "to.site needs key", "there is no [to.elsewhere]",
                     "sending a report needs a timeout", "memory_reserve must be a size",
                     "there is no machines/ghost.toml"):
            self.assertIn(text, errors)


class ReportSyncTest(ClusterTest):
    def setUp(self):
        super().setUp()
        self.server = HTTPServer(("127.0.0.1", 0), Receiver)
        self.server.posts = []
        threading.Thread(target=self.server.serve_forever, daemon=True).start()
        self.addCleanup(self.server.server_close)
        self.world.config("", {"devbox": 'mode = "on"\n', "laptop": 'mode = "on"\n'}, {
            "report.toml": textwrap.dedent(f"""\
                timeout = 5
                extra = "cat extra.json"
                [to.site]
                url = "http://127.0.0.1:{self.server.server_port}/in"
                key = "~/report-key"
                [machines.devbox]
                to = "site"
                user = "{getpass.getuser()}"
                [machines.laptop]
                user = "{getpass.getuser()}"
            """),
            "extra.json": '{"devices": {"revision": 1, "members": ["a"]}, "machine": "not-this"}',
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
        self.assertIn("logged_in", body)
        self.assertNotIn("memory", body)  # no reserve set
        self.assertIs(body["disk"], True)  # cleanup.toml gives it a floor, though its plan has no disk-cleanup
        self.assertEqual(body["machines"]["members"], ["devbox"])
        self.assertIsInstance(body["machines"]["revision"], int)

    def test_machine_without_an_address_sends_nothing(self):
        self.laptop.path("report-key").write_text("secret-key\n")
        self.laptop.sync()
        self.assertEqual(self.server.posts, [])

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
