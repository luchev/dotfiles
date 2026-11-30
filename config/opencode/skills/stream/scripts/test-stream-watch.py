#!/usr/bin/env python3
"""Tests for stream-watch.py: its `comments` kind end to end against a stub reader of GitHub (no network).

    python3 test-stream-watch.py
"""
import importlib.util
import json
import os
import shutil
import subprocess
import sys
import tempfile
import unittest

HERE = os.path.dirname(os.path.abspath(__file__))
WATCH = os.path.join(HERE, "stream-watch.py")
LEDGER = os.path.join(HERE, "stream-ledger.py")
URL = "https://github.com/acme/widgets/pull/501"

FETCH_STUB = """#!/usr/bin/env python3
import os, sys
if os.path.exists(os.environ["FETCH_DIR"] + "/fail"):
    sys.exit(1)
print(open(os.environ["FETCH_DIR"] + "/data.json").read())
"""


def load_watch():
    spec = importlib.util.spec_from_file_location("stream_watch_under_test", WATCH)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


class WatchCase(unittest.TestCase):
    def setUp(self):
        self.temp = os.path.realpath(tempfile.mkdtemp(prefix="stream-watch-test-"))
        self.addCleanup(shutil.rmtree, self.temp, True)
        self.repo = os.path.join(self.temp, "repo")
        os.makedirs(self.repo)
        subprocess.run(["git", "init", "-q", self.repo], check=True)
        self.fetch_dir = os.path.join(self.temp, "fetch")
        os.makedirs(self.fetch_dir)
        stub = os.path.join(self.fetch_dir, "stub")
        with open(stub, "w") as handle:
            handle.write(FETCH_STUB)
        os.chmod(stub, 0o755)
        self.env = {"PATH": f"{os.path.dirname(sys.executable)}:/usr/bin:/bin", "HOME": os.path.join(self.temp, "home"),
                    "XDG_STATE_HOME": os.path.join(self.temp, "state"), "STREAM_PUBLISH": "0", "STREAM_ORCH_PID": str(os.getpid()),
                    "STREAM_COMMENTS_FETCH": stub, "FETCH_DIR": self.fetch_dir, "STREAM_LINT_GATE": "off"}
        os.makedirs(self.env["HOME"])

    def ledger(self, *arguments):
        subprocess.run([sys.executable, LEDGER, *arguments], env=self.env, cwd=self.repo, check=True,
                       capture_output=True, text=True)

    def make_run(self, name="R1"):
        run_dir = os.path.join(self.repo, ".stream", name)
        self.ledger("init", run_dir, "--run", name, "--profile", "generic", "--base", "main", "--gate", "true")
        self.ledger("lane", run_dir, "A", "--ticket", "PROJ-7", "--pr", "501", "--pr-url", URL, "--step", "15",
                    "--status", "wait", "--title", "t")
        return run_dir

    def set_comments(self, *bodies):
        comments = [{"id": f"issue:{index}", "kind": "issue", "author": "alice", "body": body, "path": None, "line": None,
                     "created_at": "2026-11-24T10:00:00Z", "url": None, "thread": None, "reply": False,
                     "resolved": False, "outdated": False, "thread_last_author": None} for index, body in enumerate(bodies, 1)]
        with open(os.path.join(self.fetch_dir, "data.json"), "w") as handle:
            json.dump({"pr_author": "me", "comments": comments}, handle)

    def watch(self, *arguments):
        return subprocess.run([sys.executable, WATCH, "comments", "--root", self.repo, *arguments], env=self.env,
                              cwd=self.repo, capture_output=True, text=True, timeout=60)


class TestWatchComments(WatchCase):
    def test_wakes_with_the_comment_line_then_the_wake_line(self):
        self.make_run()
        self.set_comments("please rename this")
        result = self.watch("--timeout", "20", "--interval", "1")
        self.assertEqual(result.returncode, 0, result.stderr)
        lines = result.stdout.splitlines()
        self.assertEqual(lines[-1], "WAKE comments rc=0")
        (item,) = [json.loads(line) for line in lines[:-1]]
        self.assertEqual((item["lane"], item["body"], item["pr"]), ("A", "please rename this", 501))

    def test_times_out_with_rc_3_when_nothing_is_new(self):
        self.make_run()
        self.set_comments()
        result = self.watch("--timeout", "1", "--interval", "1")
        self.assertEqual(result.returncode, 3)
        self.assertEqual(result.stdout.strip().splitlines()[-1], "WAKE comments rc=3")

    def test_an_unreadable_github_is_a_timeout_not_a_wake(self):
        self.make_run()
        self.set_comments("hidden")
        with open(os.path.join(self.fetch_dir, "fail"), "w"):
            pass
        result = self.watch("--timeout", "1", "--interval", "1")
        self.assertEqual(result.returncode, 3)
        self.assertNotIn("hidden", result.stdout)

    def test_no_runs_is_rc_2(self):
        result = self.watch("--timeout", "1")
        self.assertEqual(result.returncode, 2)
        self.assertIn("WAKE comments rc=2", result.stdout)

    def test_dry_run_writes_nothing_to_the_ledger(self):
        run_dir = self.make_run()
        self.set_comments("look")
        with open(os.path.join(run_dir, "status.json"), "rb") as handle:
            before = handle.read()
        result = self.watch("--timeout", "20", "--interval", "1", "--dry-run")
        self.assertEqual(result.returncode, 0, result.stderr)
        with open(os.path.join(run_dir, "status.json"), "rb") as handle:
            self.assertEqual(handle.read(), before)

    def test_the_wake_repeats_until_the_comment_is_acked(self):
        run_dir = self.make_run()
        self.set_comments("look")
        self.assertEqual(self.watch("--timeout", "20", "--interval", "1").returncode, 0)
        self.assertEqual(self.watch("--timeout", "20", "--interval", "1").returncode, 0)
        self.ledger("comments", run_dir, "--ack", "A", "issue:1")
        self.assertEqual(self.watch("--timeout", "1", "--interval", "1").returncode, 3)


class TestWatchInbox(WatchCase):
    def watch_inbox(self, *arguments):
        return subprocess.run([sys.executable, WATCH, "inbox", "--root", self.repo, *arguments], env=self.env,
                              cwd=self.repo, capture_output=True, text=True, timeout=60)

    def test_a_resume_line_wakes_the_watcher_like_any_other_kind_and_is_printed(self):
        run_dir = self.make_run()
        text = "board: resume lane A (#501): it has no live owner; continue its current step or dispatch the next one"
        self.ledger("inbox", "append", run_dir, "--id", "resume-501-1", "--kind", "resume", "--lane", "A", "--text", text)
        result = self.watch_inbox("--timeout", "20", "--interval", "1")
        self.assertEqual(result.returncode, 0, result.stderr)
        lines = result.stdout.splitlines()
        self.assertEqual(lines[-1], "WAKE inbox rc=0")
        (item,) = [json.loads(line) for line in lines[:-1]]
        self.assertEqual((item["id"], item["kind"], item["lane"], item["text"]), ("resume-501-1", "resume", "A", text))

    def test_an_acked_resume_line_no_longer_wakes_it(self):
        run_dir = self.make_run()
        self.ledger("inbox", "append", run_dir, "--id", "resume-501-1", "--kind", "resume", "--lane", "A", "--text", "x")
        self.ledger("inbox", "ack", run_dir, "resume-501-1")
        self.assertEqual(self.watch_inbox("--timeout", "1", "--interval", "1").returncode, 3)


class TestChildCommand(unittest.TestCase):
    def test_comments_looks_every_two_minutes_by_default_and_the_others_every_ten_seconds(self):
        module = load_watch()
        self.assertEqual((module.COMMENTS_INTERVAL, module.DEFAULT_INTERVAL), (120, 10))

    def test_comments_child_is_a_wait_with_the_given_timeout_and_dry_run(self):
        module = load_watch()
        command = module.child_command("comments", "/r", 28800, 120, True)
        self.assertEqual(command[2:], ["comments", "/r", "--wait", "--interval", "120", "--max", "28800", "--dry-run"])
        self.assertNotIn("--dry-run", module.child_command("comments", "/r", 5, 120))

    def test_the_other_kinds_are_unchanged(self):
        module = load_watch()
        self.assertEqual(module.child_command("approvals", "/r", 5, 10)[2:],
                         ["approvals", "/r", "--wait", "--interval", "10", "--max", "5"])
        self.assertEqual(module.child_command("inbox", "/r", 5, 10)[2:],
                         ["inbox", "wait", "/r", "--timeout", "5", "--interval", "10"])


if __name__ == "__main__":
    unittest.main(verbosity=1)
