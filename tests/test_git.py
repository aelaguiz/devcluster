import tempfile
import unittest
from pathlib import Path

from devcluster.git import Git

from .fakes import git


class PartialClonePush(unittest.TestCase):
    def test_a_push_downloads_no_old_files_after_another_machine_pushed(self):
        with tempfile.TemporaryDirectory() as tmp:
            origin, other, here = (Path(tmp).resolve() / name for name in ("origin.git", "other", "here"))
            git(tmp, "init", "--quiet", "--bare", "-b", "main", str(origin))
            git(origin, "config", "uploadpack.allowFilter", "true")
            git(origin, "config", "uploadpack.allowAnySHA1InWant", "true")
            git(tmp, "clone", "--quiet", str(origin), str(other))

            def publish(text, *refs):
                (other / "a").write_text(text)
                git(other, "add", "-A")
                git(other, "commit", "--quiet", "-m", text)
                git(other, "push", "--quiet", "origin", *(f"HEAD:refs/heads/{ref}" for ref in refs))

            publish("one", "main", "older")
            publish("two", "main")
            old_file = Git(other).out("rev-parse", "HEAD:a")
            publish("three", "main")
            git(tmp, "clone", "--quiet", "--filter=blob:none", origin.as_uri(), str(here))
            publish("four", "main")
            (here / "b").write_text("mine")
            git(here, "add", "-A")
            git(here, "commit", "--quiet", "-m", "mine")
            checkout = Git(here)

            def holds_the_old_file():
                return checkout.run("cat-file", "-e", old_file, env={"GIT_NO_LAZY_FETCH": "1"}).ok

            self.assertFalse(holds_the_old_file())
            self.assertTrue(checkout.partial())
            self.assertFalse(Git(other).partial())
            self.assertTrue(checkout.run("fetch", "--quiet", "origin").ok)   # as fixer.save does
            pushed = checkout.run("push", "--quiet", "origin", "HEAD:refs/heads/mine")
            self.assertTrue(pushed.ok, pushed.err)
            self.assertFalse(holds_the_old_file())
            self.assertEqual(checkout.rev("HEAD"), Git(origin).rev("mine"))
            git(origin, "fsck", "--connectivity-only")


if __name__ == "__main__":
    unittest.main()
