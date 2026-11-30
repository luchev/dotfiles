#!/usr/bin/env python3
"""Tests for check-lint-evidence.py, and that it agrees with the ledger's gate.

    python3 test-check-lint-evidence.py
"""
import json
import os
import shutil
import subprocess
import sys
import tempfile
import unittest

HERE = os.path.dirname(os.path.abspath(__file__))
SCRIPT = os.path.join(HERE, "check-lint-evidence.py")
LEDGER = os.path.join(HERE, "stream-ledger.py")
HEAD = "0123456789abcdef0123456789abcdef01234567"


class CheckCase(unittest.TestCase):
    def setUp(self):
        self.temp = os.path.realpath(tempfile.mkdtemp(prefix="lint-evidence-test-"))
        self.addCleanup(shutil.rmtree, self.temp, True)
        self.repo = os.path.join(self.temp, "repo")
        os.makedirs(self.repo)
        subprocess.run(["git", "init", "-q", self.repo], check=True)
        subprocess.run(["git", "-C", self.repo, "-c", "user.name=t", "-c", "user.email=t@t", "commit", "-q", "--allow-empty", "-m", "x"], check=True)
        self.verify = os.path.join(self.temp, "verify.md")
        self.env = {"PATH": f"{os.path.dirname(sys.executable)}:/usr/bin:/bin", "HOME": self.temp,
                    "XDG_STATE_HOME": os.path.join(self.temp, "state"), "STREAM_PUBLISH": "0", "STREAM_ORCH_PID": str(os.getpid())}

    def write(self, text):
        with open(self.verify, "w") as handle:
            handle.write(text)

    def check(self, *arguments, cwd=None):
        return subprocess.run([sys.executable, SCRIPT, self.verify, *arguments], env=self.env, cwd=cwd or self.repo,
                              capture_output=True, text=True, timeout=60)


class TestCheck(CheckCase):
    def test_matching_evidence_passes(self):
        self.write(f"lint: 0 violations at {HEAD}\n")
        result = self.check("--head", HEAD)
        self.assertEqual((result.returncode, result.stdout.strip()), (0, "LINT=OK head 0123456"))

    def test_the_default_head_is_the_checkouts_head(self):
        head = subprocess.run(["git", "-C", self.repo, "rev-parse", "HEAD"], capture_output=True, text=True).stdout.strip()
        self.write(f"lint: 0 violations at {head}\n")
        self.assertEqual(self.check().returncode, 0)
        self.write(f"lint: 0 violations at {HEAD}\n")
        result = self.check()
        self.assertEqual(result.returncode, 1)
        self.assertIn(head[:7], result.stdout)

    def test_every_refusal_exits_1_with_the_reason_on_stdout(self):
        cases = (("missing", None, "is missing"), ("no line", "all green\n", "no `lint: 0 violations at <sha>` line"),
                 ("violations", f"lint: 4 violations at {HEAD}\n", "4 violations"),
                 ("other head", "lint: 0 violations at fedcba9876543210\n", "run `lint check-diff"),
                 ("short sha", "lint: 0 violations at 012345\n", "no `lint: 0 violations at <sha>` line"),
                 ("last line wins", f"lint: 0 violations at {HEAD}\nlint: 1 violations at {HEAD}\n", "1 violations"))
        for label, text, reason in cases:
            with self.subTest(label):
                if text is None:
                    if os.path.exists(self.verify):
                        os.remove(self.verify)
                else:
                    self.write(text)
                result = self.check("--head", HEAD)
                self.assertEqual(result.returncode, 1)
                self.assertTrue(result.stdout.startswith("LINT=REFUSED"), result.stdout)
                self.assertIn(reason, result.stdout)

    def test_an_unknown_head_is_refused(self):
        self.write(f"lint: 0 violations at {HEAD}\n")
        result = self.check("--head", "")
        self.assertEqual(result.returncode, 1)
        self.assertIn("head is unknown", result.stdout)

    def test_prefixes_match_either_way(self):
        self.write(f"lint: 0 violations at {HEAD[:9]}\n")
        self.assertEqual(self.check("--head", HEAD).returncode, 0)
        self.write(f"lint: 0 violations at {HEAD}\n")
        self.assertEqual(self.check("--head", HEAD[:8].upper()).returncode, 0)

    def test_a_head_shorter_than_seven_characters_is_not_trusted(self):
        self.write(f"lint: 0 violations at {HEAD}\n")
        result = self.check("--head", HEAD[:6])
        self.assertEqual(result.returncode, 1)

    def test_usage_errors_are_exit_2(self):
        self.write("x")
        self.assertEqual(self.check("--run-dir", self.temp).returncode, 2)
        self.assertEqual(subprocess.run([sys.executable, SCRIPT], capture_output=True).returncode, 2)


class TestAgreementWithTheLedger(CheckCase):
    """The same verify.md and head: the script says OK exactly when the ledger lets the lane leave step 7."""

    def ledger(self, *arguments):
        return subprocess.run([sys.executable, LEDGER, *arguments], env=self.env, cwd=self.repo, capture_output=True, text=True, timeout=60)

    def setUp(self):
        super().setUp()
        self.run_dir = os.path.join(self.repo, ".stream", "R1")
        self.assertEqual(self.ledger("init", self.run_dir, "--run", "R1", "--profile", "g", "--base", "main", "--gate", "true").returncode, 0)
        self.verify = os.path.join(self.run_dir, "A", "verify.md")
        os.makedirs(os.path.dirname(self.verify))

    def agree(self, head):
        env_off = dict(self.env, STREAM_LINT_GATE="off")
        subprocess.run([sys.executable, LEDGER, "lane", self.run_dir, "A", "--step", "7", "--status", "run", "--head", head],
                       env=env_off, cwd=self.repo, check=True, capture_output=True)
        script = self.check("--head", head).returncode == 0
        ledger = self.ledger("lane", self.run_dir, "A", "--step", "8").returncode == 0
        self.assertEqual(script, ledger)
        return script

    def test_same_verdict_on_a_table_of_files(self):
        for text, expected in ((f"lint: 0 violations at {HEAD}\n", True), (f"lint: 1 violations at {HEAD}\n", False),
                               ("nothing\n", False), ("lint: 0 violations at fedcba9876543210\n", False),
                               (f"lint: 0 violations at {HEAD[:8]}\nnote\n", True), (f"lint: 0 violations at {HEAD[:5]}\n", False)):
            with self.subTest(text):
                self.write(text)
                self.assertEqual(self.agree(HEAD), expected)

    def test_a_ledger_waiver_passes_when_the_run_and_lane_are_named(self):
        self.write("nothing\n")
        subprocess.run([sys.executable, LEDGER, "lane", self.run_dir, "A", "--step", "7", "--head", HEAD, "--lint-waiver", "docs only: no lintable files"],
                       env=self.env, cwd=self.repo, check=True, capture_output=True)
        self.assertEqual(self.check("--head", HEAD).returncode, 1)
        self.assertEqual(self.check("--head", HEAD, "--run-dir", self.run_dir, "--lane", "A").returncode, 0)
        self.assertEqual(self.check("--head", "9999999aaaaaaa", "--run-dir", self.run_dir, "--lane", "A").returncode, 1)
        self.assertEqual(self.check("--head", HEAD, "--run-dir", self.run_dir, "--lane", "B").returncode, 1)


if __name__ == "__main__":
    unittest.main(verbosity=1)
