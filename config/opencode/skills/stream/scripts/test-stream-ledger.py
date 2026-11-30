#!/usr/bin/env python3
"""Tests for stream-ledger.py. Temp HOME/XDG dirs and a stub board-push; nothing touches the real board.

    python3 test-stream-ledger.py
    STREAM_LEDGER_SCRIPT=/path/to/variant.py python3 test-stream-ledger.py LedgerCase.test_x
"""
import contextlib
import importlib.util
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import time
import unittest
from datetime import datetime, timedelta, timezone
from unittest import mock

HERE = os.path.dirname(os.path.abspath(__file__))
SCRIPT = os.environ.get("STREAM_LEDGER_SCRIPT") or os.path.join(HERE, "stream-ledger.py")

STEP_NAMES = ["research", "plan", "plan review", "refactor", "failing test", "implement", "verify", "AI review",
              "sync", "PR", "CI", "findings", "CI green", "your review", "team review", "land"]
LEDGER_HEADER = "| lane | ticket | PR | parent | branch | worktree | step | status | loop | head | pubhead | note |"
TRACKER = "https://example.com/browse/{ticket}"

STUB = """#!/usr/bin/env bash
# board-push stand-in: every call is logged to calls (argv, tab, payload); `streams` pushes are also
# captured, numbered, for the ordering tests; --list prints the file `hosted`.
case "$1" in
  --list) echo "list $2" >> "$STUB_DIR/calls"; cat "$STUB_DIR/hosted" 2>/dev/null; exit "${STUB_LIST_EXIT:-0}" ;;
  --delete) printf 'delete %s\\n' "$2" >> "$STUB_DIR/calls"; exit 0 ;;
  --reconcile) echo reconcile >> "$STUB_DIR/calls"; exit 0 ;;
esac
payload=$(cat)
name="$1"
# STUB_LEAK: leave a long-lived process behind, like a tool daemon, holding every fd it inherited
if [ -n "${STUB_LEAK:-}" ]; then sleep 30 < /dev/null > /dev/null 2>&1 & echo $! >> "$STUB_DIR/leaked"; fi
printf 'push %s\\t%s\\n' "$name" "$payload" >> "$STUB_DIR/calls"
echo started >> "$STUB_DIR/started"
case "$payload" in *'"step":1,'*|*'"step":1}'*) sleep 2 ;; esac
[ "$name" = streams ] || exit "${STUB_RUN_EXIT:-0}"
exec 9>"$STUB_DIR/capture.lock"
flock 9
touch "$STUB_DIR/capture"
count=$(wc -l < "$STUB_DIR/capture")
printf '%s %s\\n' "$((count + 1))" "$payload" >> "$STUB_DIR/capture"
exit "${STUB_EXIT:-0}"
"""

OLD_LEDGER = """# do ledger — run: PROJ-9 — profile: generic — base: main
gate: make test
| lane | ticket | PR | parent | branch | worktree | step | status | loop | head | pubhead | note |
|---|---|---|---|---|---|---|---|---|---|---|---|
| A | PROJ-10 | 11 | main | user/PROJ-10 | .worktrees/a | 14 | wait | 1 | abc1234 | abc1234 | CI green |
| B | PROJ-11 | - | A | user/PROJ-11 | .worktrees/b | 6 | run | 0 | - | - | - |
## Events
2026-11-19 A 14 wait: waiting for review
2026-11-19 A back to 6: requested changes
"""


def load_module():
    spec = importlib.util.spec_from_file_location("stream_ledger_under_test", SCRIPT)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


class LedgerCase(unittest.TestCase):
    def setUp(self):
        self.temp = os.path.realpath(tempfile.mkdtemp(prefix="stream-test-"))
        self.addCleanup(shutil.rmtree, self.temp, True)
        self.home = os.path.join(self.temp, "home")
        self.stub_dir = os.path.join(self.temp, "stub")
        self.bin = os.path.join(self.temp, "bin")
        self.runtime = os.path.join(self.temp, "runtime")
        for directory in (self.home, self.stub_dir, self.bin, self.runtime):
            os.makedirs(directory)
        with open(os.path.join(self.bin, "board-push"), "w") as handle:
            handle.write(STUB)
        os.chmod(os.path.join(self.bin, "board-push"), 0o755)
        self.repo = self.make_repo("repo")
        self.env = {"PATH": f"{self.bin}:{os.path.dirname(sys.executable)}:/usr/bin:/bin", "HOME": self.home,
                    "XDG_STATE_HOME": os.path.join(self.temp, "state"), "XDG_RUNTIME_DIR": self.runtime,
                    "STUB_DIR": self.stub_dir, "STREAM_PUBLISH": "0", "WORKBOARD_LEGACY_JS": "1", "STREAM_ORCH_PID": str(os.getpid()),
                    "STREAM_LINT_GATE": "off", "STREAM_THREAD_GATE": "off"}
        self.module = load_module()

    def make_repo(self, name):
        path = os.path.join(self.temp, name)
        os.makedirs(path)
        subprocess.run(["git", "init", "-q", path], check=True)
        return path

    def cli(self, *arguments, env=None, cwd=None, check=True):
        merged = dict(self.env, **(env or {}))
        result = subprocess.run([sys.executable, SCRIPT, *arguments], env=merged, cwd=cwd or self.repo,
                                capture_output=True, text=True, timeout=60)
        if check and result.returncode != 0:
            self.fail(f"{arguments} exited {result.returncode}: {result.stderr}")
        return result

    @contextlib.contextmanager
    def in_env(self, **overrides):
        merged = dict(self.env)
        for key, value in overrides.items():
            if value is None:
                merged.pop(key, None)
            else:
                merged[key] = value
        with mock.patch.dict(os.environ, merged, clear=True):
            yield

    def init_run(self, name="R1", repo=None, **extra):
        run_dir = os.path.join(repo or self.repo, ".stream", name)
        self.cli("init", run_dir, "--run", name, "--profile", extra.get("profile", "generic"), "--base", "main",
                 "--gate", extra.get("gate", "make test"), "--tracker-url", TRACKER, cwd=repo or self.repo)
        return run_dir

    def lane(self, run_dir, lane_id, *arguments, env=None):
        return self.cli("lane", run_dir, lane_id, *arguments, env=env)

    def status(self, run_dir):
        with open(os.path.join(run_dir, "status.json")) as handle:
            return json.load(handle)

    def lane_of(self, run_dir, lane_id):
        return next(lane for lane in self.status(run_dir)["lanes"] if lane["id"] == lane_id)

    def captures(self):
        try:
            with open(os.path.join(self.stub_dir, "capture")) as handle:
                lines = handle.read().splitlines()
        except FileNotFoundError:
            return []
        return [(int(line.split(" ", 1)[0]), line.split(" ", 1)[1]) for line in lines]

    def calls(self):
        """Every board-push call as a list of (words, payload-or-None), in order."""
        try:
            with open(os.path.join(self.stub_dir, "calls")) as handle:
                lines = handle.read().splitlines()
        except FileNotFoundError:
            return []
        result = []
        for line in lines:
            head, _, payload = line.partition("\t")
            result.append((head, json.loads(payload) if payload else None))
        return result

    def wait_for(self, predicate, timeout=20):
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            if predicate():
                return True
            time.sleep(0.05)
        return False


class TestInitAndLedger(LedgerCase):
    def test_init_writes_valid_status_ledger_and_exclude_once(self):
        run_dir = self.init_run("R1")
        self.assertEqual(self.cli("check", run_dir).stdout.strip(), "ok")
        status = self.status(run_dir)
        self.assertEqual((status["schema"], status["run"], status["state"], status["lanes"]), (1, "R1", "running", []))
        self.assertEqual(status["orchestrator"]["pid"], os.getpid())
        with open(os.path.join(run_dir, "ledger.md")) as handle:
            ledger = handle.read()
        self.assertIn(LEDGER_HEADER, ledger.splitlines())
        self.assertEqual(len(LEDGER_HEADER.strip("|").split("|")), 12)
        self.assertEqual(ledger.splitlines()[0], "# stream ledger — run: R1 — profile: generic — base: main")
        self.assertTrue(os.path.exists(os.path.join(run_dir, "events.log")))
        self.init_run("R2")
        with open(os.path.join(self.repo, ".git", "info", "exclude")) as handle:
            self.assertEqual(handle.read().splitlines().count(".stream/"), 1)

    def test_init_twice_on_same_run_refuses_and_keeps_data(self):
        run_dir = self.init_run("R1")
        self.lane(run_dir, "L1", "--step", "3")
        again = self.cli("init", run_dir, "--run", "R1", "--profile", "g", "--base", "main", "--gate", "x",
                         check=False)
        self.assertEqual(again.returncode, 1)
        self.assertEqual(len(self.status(run_dir)["lanes"]), 1)

    def test_ledger_rows_follow_status(self):
        run_dir = self.init_run()
        self.lane(run_dir, "L1", "--ticket", "PROJ-2", "--pr", "7", "--branch", "u/b", "--worktree", ".worktrees/x",
                  "--step", "11", "--head", "abc", "--pubhead", "abc", "--note", "a | b")
        with open(os.path.join(run_dir, "ledger.md")) as handle:
            rows = [line for line in handle.read().splitlines() if line.startswith("| L1")]
        self.assertEqual(rows, ["| L1 | PROJ-2 | 7 | - | u/b | .worktrees/x | 11 | run | 0 | abc | abc | a \\| b |"])

    def test_event_appends_a_line_and_touches_last_activity(self):
        run_dir = self.init_run()
        before = self.status(run_dir)["last_activity"]
        time.sleep(1.1)
        self.cli("event", run_dir, "L1 11→6 loop 1: coverage failed")
        with open(os.path.join(run_dir, "events.log")) as handle:
            line = handle.read().splitlines()[-1]
        self.assertRegex(line, r"^\d{4}-\d\d-\d\dT\d\d:\d\d:\d\dZ L1 11→6 loop 1: coverage failed$")
        self.assertGreater(self.status(run_dir)["last_activity"], before)
        with open(os.path.join(run_dir, "ledger.md")) as handle:
            self.assertTrue(handle.read().rstrip().endswith("coverage failed"))


class TestLaneDefaults(LedgerCase):
    def test_step_14_is_your_gate_and_leaving_clears_it(self):
        run_dir = self.init_run()
        self.lane(run_dir, "L1", "--pr", "7", "--step", "14", "--status", "wait")
        lane = self.lane_of(run_dir, "L1")
        self.assertEqual((lane["step_name"], lane["assignee"], lane["next"]), ("your review", "you", "/stream reviewed 7"))
        self.assertEqual(lane["awaiting_user"]["kind"], "review")
        since = lane["awaiting_user"]["since"]
        self.assertEqual(self.status(run_dir)["state"], "waiting_on_you")
        self.lane(run_dir, "L1", "--head", "abc")
        self.assertEqual(self.lane_of(run_dir, "L1")["awaiting_user"]["since"], since)
        self.lane(run_dir, "L1", "--step", "15")
        lane = self.lane_of(run_dir, "L1")
        self.assertIsNone(lane["awaiting_user"])
        self.assertEqual((lane["assignee"], lane["next"]), ("team reviewers", "post for team review"))
        self.assertEqual(self.status(run_dir)["state"], "waiting_on_team")
        self.lane(run_dir, "L1", "--approved", "yes")
        self.assertEqual(self.lane_of(run_dir, "L1")["next"], "/stream land 7")

    def test_awaiting_override_and_clear(self):
        run_dir = self.init_run()
        self.lane(run_dir, "L1", "--step", "6", "--awaiting", "answer")
        self.assertEqual(self.lane_of(run_dir, "L1")["awaiting_user"]["kind"], "answer")
        self.lane(run_dir, "L1", "--awaiting", "-")
        self.assertIsNone(self.lane_of(run_dir, "L1")["awaiting_user"])

    def test_child_of_unfinished_parent_waits_on_its_pr(self):
        run_dir = self.init_run()
        self.lane(run_dir, "P", "--ticket", "PROJ-1", "--pr", "123", "--step", "11")
        self.lane(run_dir, "C", "--ticket", "PROJ-2", "--parent", "P", "--step", "6", "--status", "wait")
        child = self.lane_of(run_dir, "C")
        self.assertEqual((child["assignee"], child["next"]), ("waiting on #123", "waiting on #123"))
        self.lane(run_dir, "P", "--status", "done")
        child = self.lane_of(run_dir, "C")
        self.assertEqual((child["assignee"], child["next"]), ("stream-coder", "stream-coder running"))

    def test_assignee_and_next_by_step(self):
        run_dir = self.init_run()
        expected = {1: "stream-coder", 2: "stream-planner", 3: "architect", 4: "stream-coder", 5: "stream-coder",
                    6: "stream-coder", 7: "stream-coder", 8: "stream-reviewer", 9: "stream-coder",
                    10: "stream-coder", 11: "CI", 12: "stream-planner", 13: "CI", 14: "you",
                    15: "team reviewers", 16: "stream-coder"}
        for step, assignee in expected.items():
            self.lane(run_dir, "L1", "--step", str(step))
            self.assertEqual(self.lane_of(run_dir, "L1")["assignee"], assignee, step)
        self.lane(run_dir, "L1", "--step", "11")
        self.assertEqual(self.lane_of(run_dir, "L1")["next"], "CI running")
        self.lane(run_dir, "L1", "--status", "fix", "--note", "flaky shard")
        self.assertEqual(self.lane_of(run_dir, "L1")["next"], "fixing: flaky shard")
        self.lane(run_dir, "L1", "--next", "custom", "--assignee", "someone")
        lane = self.lane_of(run_dir, "L1")
        self.assertEqual((lane["next"], lane["assignee"]), ("custom", "someone"))
        self.lane(run_dir, "L1", "--head", "abc")
        self.assertEqual(self.lane_of(run_dir, "L1")["next"], "custom")

    def test_all_sixteen_steps_map_to_their_names(self):
        run_dir = self.init_run()
        with self.in_env():
            for step in range(1, 17):
                self.assertEqual(self.module.main(["lane", run_dir, "L1", "--step", str(step)]), 0)
                self.assertEqual(self.lane_of(run_dir, "L1")["step_name"], STEP_NAMES[step - 1])
        for bad in ("0", "17"):
            self.assertEqual(self.cli("lane", run_dir, "L1", "--step", bad, check=False).returncode, 2)

    def test_loop_inc_adds_one_and_loop_from_is_kept(self):
        run_dir = self.init_run()
        self.lane(run_dir, "L1", "--step", "11")
        self.lane(run_dir, "L1", "--loop-inc", "--loop-from", "5", "--step", "5")
        lane = self.lane_of(run_dir, "L1")
        self.assertEqual((lane["loop"], lane["loop_from"]), (1, 5))
        self.lane(run_dir, "L1", "--loop-inc")
        self.assertEqual(self.lane_of(run_dir, "L1")["loop"], 2)

    def test_note_is_one_line_and_truncated_to_140(self):
        run_dir = self.init_run()
        self.lane(run_dir, "L1", "--note", "x" * 300)
        self.assertEqual(self.lane_of(run_dir, "L1")["note"], "x" * 140)
        self.lane(run_dir, "L1", "--note", "a\nb   c")
        self.assertEqual(self.lane_of(run_dir, "L1")["note"], "a b c")

    def test_fields_ci_skipped_watcher_and_ticket_url(self):
        run_dir = self.init_run()
        self.lane(run_dir, "L1", "--ticket", "PROJ-5", "--ci", "red", "--ci-failed", "2", "--skipped-steps", "4,5",
                  "--watcher-pid", "4242", "--assignee", "sam")
        lane = self.lane_of(run_dir, "L1")
        self.assertEqual((lane["ci"], lane["skipped_steps"], lane["watcher_pid"], lane["assignee"]),
                         ({"state": "red", "failed": 2, "threads": None}, [4, 5], 4242, "sam"))
        self.assertEqual(lane["ticket_url"], "https://example.com/browse/PROJ-5")
        self.lane(run_dir, "L1", "--watcher-pid", "-")
        self.assertIsNone(self.lane_of(run_dir, "L1")["watcher_pid"])
        self.assertEqual(self.cli("check", run_dir).returncode, 0)

    def test_run_state_is_derived(self):
        run_dir = self.init_run()
        self.lane(run_dir, "A", "--step", "16", "--status", "done")
        self.assertEqual(self.status(run_dir)["state"], "done")
        self.assertIsNotNone(self.status(run_dir)["finished_at"])
        self.lane(run_dir, "B", "--step", "3")
        self.assertEqual(self.status(run_dir)["state"], "running")
        self.assertIsNone(self.status(run_dir)["finished_at"])
        self.lane(run_dir, "B", "--status", "skip")
        self.assertEqual(self.status(run_dir)["state"], "done")


class TestReviewed(LedgerCase):
    def reviewed_lane(self, run_dir, head="aaa111"):
        self.lane(run_dir, "L1", "--pr", "7", "--pr-url", "https://example.com/org/repo/pull/7", "--title", "Seven",
                  "--step", "14", "--status", "wait", "--pubhead", head)
        self.lane(run_dir, "L1", "--reviewed", "yes", "--step", "15", "--status", "wait",
                  "--note", "in team review queue")

    def test_reviewed_at_15_waits_on_team_reviewers_and_clears_awaiting(self):
        run_dir = self.init_run()
        self.reviewed_lane(run_dir)
        lane = self.lane_of(run_dir, "L1")
        self.assertEqual((lane["step"], lane["step_name"], lane["status"], lane["assignee"], lane["next"]),
                         (15, "team review", "wait", "team reviewers", "team review"))
        self.assertTrue(lane["reviewed"])
        self.assertEqual(lane["reviewed_head"], "aaa111")
        self.assertIsNone(lane["awaiting_user"])
        self.assertEqual(self.status(run_dir)["state"], "waiting_on_team")
        self.assertEqual(self.cli("check", run_dir).stdout.strip(), "ok")

    def test_reviewed_at_15_clears_awaiting_and_restamp_only_when_asked(self):
        run_dir = self.init_run()
        self.lane(run_dir, "L1", "--step", "15", "--awaiting", "restamp")
        self.lane(run_dir, "L1", "--reviewed", "yes", "--reviewed-head", "bbb")
        self.assertIsNone(self.lane_of(run_dir, "L1")["awaiting_user"])
        self.lane(run_dir, "L1", "--awaiting", "restamp")
        self.lane(run_dir, "L1", "--head", "abc")
        self.assertEqual(self.lane_of(run_dir, "L1")["awaiting_user"]["kind"], "restamp")
        self.lane(run_dir, "L1", "--step", "15", "--awaiting", "restamp")
        lane = self.lane_of(run_dir, "L1")
        self.assertEqual((lane["awaiting_user"]["kind"], lane["reviewed"]), ("restamp", True))

    def test_step_14_on_a_reviewed_unchanged_head_is_ignored(self):
        run_dir = self.init_run()
        self.reviewed_lane(run_dir)
        result = self.lane(run_dir, "L1", "--step", "14", "--status", "wait", "--ci", "green")
        lane = self.lane_of(run_dir, "L1")
        self.assertEqual((lane["step"], lane["status"], lane["assignee"]), (15, "wait", "team reviewers"))
        self.assertIsNone(lane["awaiting_user"])
        self.assertEqual(lane["ci"]["state"], "green")
        self.assertIn("ignoring --step 14", result.stderr)
        self.lane(run_dir, "L1", "--step", "14", "--status", "run", "--pubhead", "aaa111")
        lane = self.lane_of(run_dir, "L1")
        self.assertEqual((lane["step"], lane["status"]), (15, "wait"))

    def test_other_steps_still_move_a_reviewed_lane_and_keep_reviewed(self):
        run_dir = self.init_run()
        self.reviewed_lane(run_dir)
        self.lane(run_dir, "L1", "--step", "12", "--status", "fix", "--loop-inc")
        lane = self.lane_of(run_dir, "L1")
        self.assertEqual((lane["step"], lane["status"], lane["reviewed"], lane["reviewed_head"]),
                         (12, "fix", True, "aaa111"))

    def test_new_published_head_resets_reviewed_and_step_14_applies(self):
        run_dir = self.init_run()
        self.reviewed_lane(run_dir)
        self.lane(run_dir, "L1", "--step", "14", "--status", "wait", "--pubhead", "bbb222")
        lane = self.lane_of(run_dir, "L1")
        self.assertEqual((lane["reviewed"], lane["reviewed_head"], lane["step"]), (False, None, 14))
        self.assertEqual((lane["assignee"], lane["awaiting_user"]["kind"]), ("you", "review"))

    def test_publishing_a_new_head_alone_resets_reviewed(self):
        run_dir = self.init_run()
        self.reviewed_lane(run_dir)
        self.lane(run_dir, "L1", "--pubhead", "aaa111")
        self.assertTrue(self.lane_of(run_dir, "L1")["reviewed"])
        self.lane(run_dir, "L1", "--pubhead", "ccc333")
        self.assertFalse(self.lane_of(run_dir, "L1")["reviewed"])

    def test_short_sha_matches_its_full_form(self):
        run_dir = self.init_run()
        self.lane(run_dir, "L1", "--step", "14", "--pubhead", "6124167e82a3570053b908ba4171a436ac57a7ff")
        self.lane(run_dir, "L1", "--reviewed", "yes", "--step", "15")
        self.lane(run_dir, "L1", "--pubhead", "6124167")
        self.assertTrue(self.lane_of(run_dir, "L1")["reviewed"])

    def test_explicit_reviewed_no_clears_it_and_step_14_applies(self):
        run_dir = self.init_run()
        self.reviewed_lane(run_dir)
        self.lane(run_dir, "L1", "--reviewed", "no", "--step", "14")
        lane = self.lane_of(run_dir, "L1")
        self.assertEqual((lane["reviewed"], lane["reviewed_head"], lane["step"]), (False, None, 14))

    def test_approved_reviewed_lane_points_at_land(self):
        run_dir = self.init_run()
        self.reviewed_lane(run_dir)
        self.lane(run_dir, "L1", "--approved", "yes")
        self.assertEqual(self.lane_of(run_dir, "L1")["next"], "/stream land 7")

    def test_reviewed_head_defaults_to_the_published_head_and_old_lanes_stay_valid(self):
        run_dir = self.init_run()
        self.lane(run_dir, "L1", "--step", "14", "--pubhead", "abc")
        self.lane(run_dir, "L1", "--reviewed", "yes", "--step", "15")
        self.assertEqual(self.lane_of(run_dir, "L1")["reviewed_head"], "abc")
        path = os.path.join(run_dir, "status.json")
        status = self.status(run_dir)
        for lane in status["lanes"]:
            del lane["reviewed"], lane["reviewed_head"]
        with open(path, "w") as handle:
            json.dump(status, handle)
        self.assertEqual(self.cli("check", run_dir).stdout.strip(), "ok")
        self.lane(run_dir, "L1", "--step", "14")
        self.assertEqual(self.lane_of(run_dir, "L1")["step"], 14)


class TestWritePath(LedgerCase):
    def test_atomic_write_failure_leaves_status_intact(self):
        run_dir = self.init_run()
        self.lane(run_dir, "L1", "--step", "3")
        path = os.path.join(run_dir, "status.json")
        with open(path, "rb") as handle:
            before = handle.read()
        with self.in_env(), mock.patch("os.replace", side_effect=OSError("disk full")):
            with self.assertRaises(OSError):
                self.module.main(["lane", run_dir, "L1", "--step", "9"])
        with open(path, "rb") as handle:
            self.assertEqual(handle.read(), before)
        self.assertEqual(self.module.validate_status(json.loads(before)), [])
        self.assertEqual([name for name in os.listdir(run_dir) if ".tmp." in name], [])

    def test_twenty_parallel_lane_writes_all_land(self):
        run_dir = self.init_run()
        processes = [subprocess.Popen([sys.executable, SCRIPT, "lane", run_dir, f"L{index}", "--step", "3"],
                                      env=self.env, cwd=self.repo, stderr=subprocess.PIPE) for index in range(20)]
        for process in processes:
            _, error = process.communicate(timeout=60)
            self.assertEqual(process.returncode, 0, error)
        status = self.status(run_dir)
        self.assertEqual(sorted(lane["id"] for lane in status["lanes"]), sorted(f"L{index}" for index in range(20)))
        self.assertEqual(self.module.validate_status(status), [])
        with open(os.path.join(run_dir, "ledger.md")) as handle:
            self.assertEqual(sum(1 for line in handle if re.match(r"^\| L\d+ ", line)), 20)

    def test_missing_board_push_spawns_nothing_and_write_succeeds(self):
        run_dir = self.init_run()
        with self.in_env(PATH="/usr/bin:/bin", STREAM_PUBLISH=None), \
                mock.patch.object(self.module.subprocess, "Popen") as popen:
            self.assertEqual(self.module.main(["lane", run_dir, "L1", "--step", "2"]), 0)
        popen.assert_not_called()
        self.assertEqual(self.lane_of(run_dir, "L1")["step"], 2)

    def test_publish_off_switch_spawns_nothing(self):
        run_dir = self.init_run()
        with self.in_env(STREAM_PUBLISH="0"), mock.patch.object(self.module.subprocess, "Popen") as popen:
            self.assertEqual(self.module.main(["lane", run_dir, "L1", "--step", "2"]), 0)
        popen.assert_not_called()

    def test_publish_is_spawned_detached_when_enabled(self):
        run_dir = self.init_run()
        with self.in_env(STREAM_PUBLISH=None), mock.patch.object(self.module.subprocess, "Popen") as popen:
            self.assertEqual(self.module.main(["lane", run_dir, "L1", "--step", "2"]), 0)
        popen.assert_called_once()
        command = popen.call_args.args[0]
        self.assertEqual(command[2:], ["publish", "--debounce", "30"])
        self.assertTrue(popen.call_args.kwargs["start_new_session"])

    def test_spawn_failure_never_fails_the_write(self):
        run_dir = self.init_run()
        with self.in_env(STREAM_PUBLISH=None), \
                mock.patch.object(self.module.subprocess, "Popen", side_effect=OSError("no fork")):
            self.assertEqual(self.module.main(["lane", run_dir, "L1", "--step", "2"]), 0)
        self.assertEqual(self.lane_of(run_dir, "L1")["step"], 2)


class TestImportAndRoot(LedgerCase):
    def make_old(self, name, text):
        run_dir = os.path.join(self.repo, ".do", name)
        os.makedirs(run_dir)
        with open(os.path.join(run_dir, "ledger.md"), "w") as handle:
            handle.write(text)
        return run_dir

    def test_import_old_ledger(self):
        run_dir = self.make_old("PROJ-9", OLD_LEDGER)
        self.cli("import", run_dir)
        status = self.status(run_dir)
        self.assertEqual(self.module.validate_status(status), [])
        self.assertEqual((status["run"], status["profile"], status["base"], status["gate"]),
                         ("PROJ-9", "generic", "main", "make test"))
        first, second = status["lanes"]
        self.assertEqual((first["id"], first["pr"], first["parent"], first["step"], first["loop"], first["head"]),
                         ("A", 11, None, 14, 1, "abc1234"))
        self.assertEqual((first["assignee"], first["awaiting_user"]["kind"]), ("you", "review"))
        self.assertEqual((second["parent"], second["pr"], second["status"]), ("A", None, "run"))
        with open(os.path.join(run_dir, "events.log")) as handle:
            self.assertEqual(handle.read().splitlines(), [line for line in OLD_LEDGER.splitlines()[-2:]])
        with open(os.path.join(run_dir, "ledger.md.bak")) as handle:
            self.assertEqual(handle.read(), OLD_LEDGER)
        self.assertEqual(self.cli("import", run_dir, check=False).returncode, 1)

    def test_import_malformed_exits_1_and_writes_nothing(self):
        row = OLD_LEDGER.splitlines()[4]
        cases = {"short row": OLD_LEDGER.replace(row, "| A | PROJ-10 | 11 | main | u | w | 14 | wait | 1 | abc | abc |"),
                 "no header": "\n".join(OLD_LEDGER.splitlines()[1:]) + "\n",
                 "bad step": OLD_LEDGER.replace("| 14 | wait |", "| x | wait |"),
                 "bad status": OLD_LEDGER.replace("| 14 | wait |", "| 14 | stuck |"),
                 "stray line": OLD_LEDGER.replace("## Events", "stray\n## Events")}
        for name, text in cases.items():
            run_dir = self.make_old(name.replace(" ", "-"), text)
            result = self.cli("import", run_dir, check=False)
            self.assertEqual(result.returncode, 1, name)
            self.assertEqual(sorted(os.listdir(run_dir)), ["ledger.md"], name)
            with open(os.path.join(run_dir, "ledger.md")) as handle:
                self.assertEqual(handle.read(), text, name)

    def test_root_prefers_stream_and_falls_back_to_do(self):
        def root(name):
            return self.cli("root", name).stdout.strip()
        self.assertEqual(root("X"), os.path.join(self.repo, ".stream", "X"))
        os.makedirs(os.path.join(self.repo, ".do", "Y"))
        self.assertEqual(root("Y"), os.path.join(self.repo, ".do", "Y"))
        os.makedirs(os.path.join(self.repo, ".do", "Z"))
        os.makedirs(os.path.join(self.repo, ".stream", "Z"))
        self.assertEqual(root("Z"), os.path.join(self.repo, ".stream", "Z"))
        worktree = os.path.join(self.temp, "wt")
        subprocess.run(["git", "-C", self.repo, "-c", "user.name=t", "-c", "user.email=t@example.com", "commit",
                        "-q", "--allow-empty", "-m", "x"], check=True)
        subprocess.run(["git", "-C", self.repo, "worktree", "add", "-q", worktree], check=True)
        self.assertEqual(self.cli("root", "W", cwd=worktree).stdout.strip(), os.path.join(self.repo, ".stream", "W"))
        self.assertEqual(self.cli("root", "../x", check=False).returncode, 2)


class TestTable(LedgerCase):
    def build(self):
        run_dir = self.init_run("PROJ-1-epic")
        self.lane(run_dir, "L1", "--ticket", "PROJ-2", "--title", "Add the retry policy", "--pr", "101",
                  "--pr-url", "https://example.com/pull/101", "--step", "14", "--status", "wait", "--ci", "green")
        self.lane(run_dir, "L2", "--ticket", "PROJ-3", "--title", "Use it | in the uploader", "--pr", "102",
                  "--pr-url", "https://example.com/pull/102", "--parent", "L1", "--step", "11", "--status", "fix",
                  "--ci", "red", "--ci-failed", "2", "--note", "flaky shard excluded")
        self.lane(run_dir, "L3", "--ticket", "PROJ-4", "--title", "Document the flag", "--pr", "103",
                  "--step", "16", "--status", "done")
        return run_dir

    def test_table_golden(self):
        run_dir = self.build()
        expected = """**Epic PROJ-1-epic · 3 lanes: 1 in CI · 1 in your review · 1 done**

| Ticket | Title | State | Assignee | Details |
|---|---|---|---|---|
| [PROJ-2](https://example.com/browse/PROJ-2) | Add the retry policy | 14/16 your review | **you** | [#101](https://example.com/pull/101) · CI green · /stream reviewed 101 |
| [PROJ-3](https://example.com/browse/PROJ-3) | Use it \\| in the uploader | 11/16 CI | CI | [#102](https://example.com/pull/102) · stacked on [#101](https://example.com/pull/101) · CI red (2) · fixing: flaky shard excluded |
| [PROJ-4](https://example.com/browse/PROJ-4) | Document the flag | 16/16 land | stream-coder | #103 · CI unknown |
"""
        self.assertEqual(self.cli("table", run_dir).stdout, expected)

    def test_table_you_lists_only_your_lanes(self):
        run_dir = self.build()
        output = self.cli("table", run_dir, "--you").stdout
        self.assertIn("PROJ-2", output)
        self.assertNotIn("PROJ-3", output)
        self.assertIn("Epic PROJ-1-epic · 3 lanes", output)


class TestFeed(LedgerCase):
    def feed(self):
        return json.loads(self.cli("publish", "--dry-run").stdout)

    def rewrite(self, run_dir, change):
        status = self.status(run_dir)
        change(status)
        with open(os.path.join(run_dir, "status.json"), "w") as handle:
            json.dump(status, handle)

    def test_feed_has_only_contract_fields_and_no_local_details(self):
        run_dir = self.init_run("PROJ-1-epic", profile="secret-profile-xyz", gate="make secret-gate-xyz")
        self.lane(run_dir, "L1", "--ticket", "PROJ-2", "--title", "Add retry", "--pr", "7",
                  "--pr-url", "https://example.com/pull/7", "--step", "14", "--branch", "user/secret-branch",
                  "--worktree", f"{self.repo}/.worktrees/secret-tree", "--head", "abcdef0",
                  "--note", f"see {self.repo}/src/a.go and /var/log/app/out.txt, ratio 3/4 and/or x")
        raw = self.cli("publish", "--dry-run").stdout
        for secret in ("secret-profile-xyz", "secret-gate-xyz", "secret-branch", "secret-tree", self.temp,
                       self.home, "abcdef0"):
            self.assertNotIn(secret, raw)
        self.assertIsNone(re.search(r"(?<![\w:/.~-])/(?:[\w.@+-]+/)+", raw), raw)
        self.assertIn("3/4 and/or", raw)
        feed = json.loads(raw)
        self.assertEqual((feed["schema"], sorted(feed)), (1, ["generated_at", "host", "items", "schema"]))
        item = feed["items"][0]
        self.assertEqual(sorted(item), ["epic", "epic_closed", "epic_title", "epic_url", "lanes", "last_activity",
                                        "orchestrator_alive", "rollup", "run", "state", "ticket", "ticket_links",
                                        "title", "url"])
        self.assertEqual(item["ticket"], "PROJ-1")
        self.assertEqual(item["url"], "https://example.com/browse/PROJ-1")
        self.assertEqual(item["state"], "waiting_on_you")
        self.assertEqual(item["rollup"], "Epic PROJ-1-epic · 1 lane: 1 in your review")
        self.assertEqual(sorted(item["lanes"][0]), sorted([
            "id", "ticket", "ticket_url", "ticket_title", "title", "pr", "pr_url", "parent", "follow_up_of", "landed",
            "parent_pr", "stack_position", "stack_size", "blocked_by_pr", "landed_at", "ticket_closed", "ticket_ready_to_close", "epic_ready_to_close", "step", "step_name", "status", "loop", "loop_from", "skipped_steps", "ci", "approved", "mergeable", "ready_to_land", "landing", "landing_since", "landing_source",
            "assignee", "next", "note", "watcher_alive", "updated_at", "awaiting_user", "pubhead", "reviewed", "human_comments", "comments_open", "comments", "reviews_seen", "lint", "stalled", "stalled_since"]))
        self.assertEqual(item["lanes"][0]["awaiting_user"]["kind"], "review")

    def test_retention_window(self):
        old = self.init_run("OLD")
        recent = self.init_run("RECENT")
        for run_dir, hours in ((old, 25), (recent, 1)):
            self.lane(run_dir, "L1", "--step", "16", "--status", "done")
            stamp = (datetime.now(timezone.utc) - timedelta(hours=hours)).strftime("%Y-%m-%dT%H:%M:%SZ")
            self.rewrite(run_dir, lambda status, stamp=stamp: status.update(finished_at=stamp))
        runs = [item["run"] for item in self.feed()["items"]]
        self.assertEqual(runs, ["RECENT"])
        self.assertIsNone(self.feed()["items"][0]["orchestrator_alive"])

    def test_liveness(self):
        dead = subprocess.Popen(["true"])
        dead.wait()
        alive_run = self.init_run("ALIVE")
        dead_run = self.init_run("DEAD")
        self.lane(alive_run, "L1", "--step", "6", "--watcher-pid", str(os.getpid()))
        self.lane(dead_run, "L1", "--step", "6", "--watcher-pid", str(dead.pid),
                  env={"STREAM_ORCH_PID": str(dead.pid)})
        items = {item["run"]: item for item in self.feed()["items"]}
        self.assertIs(items["ALIVE"]["orchestrator_alive"], True)
        self.assertIs(items["DEAD"]["orchestrator_alive"], False)
        self.assertIs(items["ALIVE"]["lanes"][0]["watcher_alive"], True)
        self.assertIs(items["DEAD"]["lanes"][0]["watcher_alive"], False)
        self.lane(alive_run, "L2", "--step", "6")
        self.assertIsNone(next(lane for lane in {i["run"]: i for i in self.feed()["items"]}["ALIVE"]["lanes"]
                               if lane["id"] == "L2")["watcher_alive"])
        self.rewrite(alive_run, lambda status: status["orchestrator"].update(host="another-host"))
        self.assertIsNone({i["run"]: i for i in self.feed()["items"]}["ALIVE"]["orchestrator_alive"])

    def test_untracked_orchestrator_reports_null_liveness(self):
        run_dir = self.init_run("UNTRACKED")
        self.lane(run_dir, "L1", "--step", "6", env={"STREAM_ORCH_PID": "none"})
        self.assertIsNone(self.feed()["items"][0]["orchestrator_alive"])
        self.assertEqual(self.cli("check", run_dir, env={"STREAM_ORCH_PID": "none"}).stdout.strip(), "ok")

    def test_corrupt_status_becomes_a_failed_item_and_do_is_ignored(self):
        good = self.init_run("GOOD")
        self.lane(good, "L1", "--step", "2")
        bad = os.path.join(self.repo, ".stream", "BAD")
        os.makedirs(bad)
        with open(os.path.join(bad, "status.json"), "w") as handle:
            handle.write("{broken")
        legacy = os.path.join(self.repo, ".do", "LEGACY")
        os.makedirs(legacy)
        shutil.copy(os.path.join(good, "status.json"), os.path.join(legacy, "status.json"))
        items = {item["run"]: item for item in self.feed()["items"]}
        self.assertEqual(sorted(items), ["BAD", "GOOD"])
        self.assertEqual((items["BAD"]["state"], items["BAD"]["note"]), ("failed", "status.json unreadable"))

    def test_registry_dedupes_and_survives_concurrent_inits(self):
        other = self.make_repo("other")
        self.init_run("R1")
        self.init_run("R2")
        with open(os.path.join(self.temp, "state", "stream", "roots")) as handle:
            self.assertEqual(handle.read().splitlines(), [self.repo])
        processes = []
        for index in range(6):
            repo = self.repo if index % 2 else other
            run_dir = os.path.join(repo, ".stream", f"C{index}")
            processes.append(subprocess.Popen(
                [sys.executable, SCRIPT, "init", run_dir, "--run", f"C{index}", "--profile", "g", "--base", "main",
                 "--gate", "x"], env=self.env, cwd=repo, stdout=subprocess.DEVNULL, stderr=subprocess.PIPE))
        for process in processes:
            self.assertEqual(process.wait(timeout=60), 0, process.stderr.read())
        with open(os.path.join(self.temp, "state", "stream", "roots")) as handle:
            self.assertEqual(sorted(handle.read().splitlines()), sorted([self.repo, other]))
        with open(os.path.join(other, ".git", "info", "exclude")) as handle:
            self.assertEqual(handle.read().splitlines().count(".stream/"), 1)

    def test_publish_sends_the_feed_and_maps_exit_codes(self):
        run_dir = self.init_run("PUSHED")
        self.lane(run_dir, "L1", "--step", "2")
        self.assertEqual(self.cli("publish").returncode, 0)
        sequence, payload = self.captures()[-1]
        self.assertEqual(json.loads(payload)["items"][0]["run"], "PUSHED")
        self.assertEqual(self.cli("publish", env={"STUB_EXIT": "5"}, check=False).returncode, 0)
        self.assertEqual(self.cli("publish", env={"STUB_EXIT": "1"}, check=False).returncode, 1)
        self.assertEqual(self.cli("publish", env={"PATH": "/usr/bin:/bin"}, check=False).returncode, 0)


class TestPerRunPublish(LedgerCase):
    def host(self, *names):
        with open(os.path.join(self.stub_dir, "hosted"), "w") as handle:
            handle.write("".join(f"{name}\n" for name in names))

    def finish(self, run_dir, hours):
        self.lane(run_dir, "L1", "--step", "16", "--status", "done")
        stamp = (datetime.now(timezone.utc) - timedelta(hours=hours)).strftime("%Y-%m-%dT%H:%M:%SZ")
        status = self.status(run_dir)
        status["finished_at"] = stamp
        with open(os.path.join(run_dir, "status.json"), "w") as handle:
            json.dump(status, handle)

    def test_one_file_per_run_then_deletes_then_heartbeat_then_reconcile(self):
        for name in ("PROJ-1-alpha", "beta"):
            self.lane(self.init_run(name), "L1", "--step", "3", "--note", f"in {self.repo}/src/x.go")
        self.host("streams/stale-run")
        self.assertEqual(self.cli("publish").returncode, 0)
        calls = self.calls()
        names = [call[0] for call in calls]
        self.assertEqual(sorted(names[:2]), ["push streams/PROJ-1-alpha", "push streams/beta"])  # newest-activity order; ties by second
        self.assertEqual(names[2:], ["list streams/", "delete streams/stale-run", "push streams", "reconcile"])
        runs = {call[0].split("/")[1]: call[1] for call in calls if call[0].startswith("push streams/")}
        self.assertEqual(runs["PROJ-1-alpha"]["run"], "PROJ-1-alpha")
        self.assertEqual(runs["PROJ-1-alpha"]["lanes"][0]["step"], 3)
        self.assertNotIn("items", runs["beta"])
        raw = json.dumps(calls)
        self.assertNotIn(self.repo, raw)
        self.assertNotIn(self.temp, raw)
        self.assertIsNone(re.search(r"(?<![\w:/.~-])/(?:[\w.@+-]+/)+", raw), raw)

    def test_expired_runs_are_not_pushed_and_their_hosted_file_is_deleted(self):
        self.finish(self.init_run("OLD"), 25)
        self.finish(self.init_run("RECENT"), 1)
        self.host("streams/OLD", "streams/RECENT")
        self.cli("publish")
        words = [call[0] for call in self.calls()]
        self.assertIn("push streams/RECENT", words)
        self.assertNotIn("push streams/OLD", words)
        self.assertIn("delete streams/OLD", words)
        self.assertNotIn("delete streams/RECENT", words)

    def test_removed_run_directory_is_deleted_from_the_host(self):
        run_dir = self.init_run("GONE")
        self.lane(run_dir, "L1", "--step", "2")
        shutil.rmtree(run_dir)
        self.host("streams/GONE")
        self.cli("publish")
        self.assertIn("delete streams/GONE", [call[0] for call in self.calls()])

    def test_unreadable_listing_deletes_nothing(self):
        self.lane(self.init_run("KEEP"), "L1", "--step", "2")
        self.host("streams/other")
        self.cli("publish", env={"STUB_LIST_EXIT": "1"})
        words = [call[0] for call in self.calls()]
        self.assertFalse([word for word in words if word.startswith("delete")], words)
        self.assertIn("push streams", words)

    def test_foreign_names_in_the_listing_are_left_alone(self):
        self.lane(self.init_run("KEEP"), "L1", "--step", "2")
        self.host("streams/KEEP", "streams/../x", "streams/a/b")
        self.cli("publish")
        self.assertFalse([call for call in self.calls() if call[0].startswith("delete")])

    def test_heartbeat_carries_the_run_list_only_with_legacy_on(self):
        self.lane(self.init_run("R1"), "L1", "--step", "2")
        self.cli("publish")
        heartbeat = json.loads(self.captures()[-1][1])
        self.assertEqual(sorted(heartbeat), ["host", "items", "schema"])
        self.assertEqual(heartbeat["items"][0]["run"], "R1")
        self.cli("publish", env={"WORKBOARD_LEGACY_JS": "0"})
        heartbeat = json.loads(self.captures()[-1][1])
        self.assertEqual(sorted(heartbeat), ["host", "schema"])
        env = dict(self.env)
        del env["WORKBOARD_LEGACY_JS"]
        subprocess.run([sys.executable, SCRIPT, "publish"], env=env, cwd=self.repo, check=True, capture_output=True)
        self.assertEqual(sorted(json.loads(self.captures()[-1][1])), ["host", "schema"], "default is off")

    def test_no_runs_still_pushes_a_heartbeat_and_deletes_every_hosted_run(self):
        self.host("streams/a", "streams/b")
        self.assertEqual(self.cli("publish").returncode, 0)
        words = [call[0] for call in self.calls()]
        self.assertEqual(words, ["list streams/", "delete streams/a", "delete streams/b", "push streams", "reconcile"])

    def test_a_failed_run_push_withholds_the_heartbeat_and_fails(self):
        self.lane(self.init_run("R1"), "L1", "--step", "2")
        result = self.cli("publish", env={"STUB_RUN_EXIT": "1"}, check=False)
        self.assertEqual(result.returncode, 1)
        self.assertNotIn("push streams", [call[0] for call in self.calls()])

    def test_run_names_that_cannot_be_hosted_are_skipped(self):
        self.lane(self.init_run("a..b"), "L1", "--step", "2")
        result = self.cli("publish")
        self.assertIn("no valid hosted name", result.stderr)
        self.assertNotIn("push streams/a..b", [call[0] for call in self.calls()])


class TestGrouping(LedgerCase):
    """Fields that let the board merge runs: epic, ticket title, follow-up relation, landed."""

    def test_init_and_meta_set_the_epic_and_the_feed_carries_it(self):
        run_dir = os.path.join(self.repo, ".stream", "E1")
        self.cli("init", run_dir, "--run", "E1", "--profile", "generic", "--base", "main", "--gate", "g",
                 "--tracker-url", TRACKER, "--epic", "PROJ-9", "--epic-title", "The epic <b>")
        status = self.status(run_dir)
        self.assertEqual((status["epic"], status["epic_title"]), ("PROJ-9", "The epic <b>"))
        item = json.loads(self.cli("publish", "--dry-run").stdout)["items"][0]
        self.assertEqual((item["epic"], item["epic_title"], item["epic_url"]),
                         ("PROJ-9", "The epic <b>", "https://example.com/browse/PROJ-9"))
        self.cli("meta", run_dir, "--epic", "PROJ-10", "--epic-title", "Other")
        self.assertEqual(self.status(run_dir)["epic"], "PROJ-10")
        self.assertEqual(self.cli("check", run_dir).stdout.strip(), "ok")
        bad = self.cli("meta", run_dir, "--epic", "not a key", check=False)
        self.assertEqual(bad.returncode, 2)
        self.assertEqual(self.status(run_dir)["epic"], "PROJ-10")
        self.cli("meta", run_dir, "--epic", "-", "--epic-title", "-")
        self.assertEqual((self.status(run_dir)["epic"], self.status(run_dir)["epic_title"]), (None, None))

    def test_run_without_epic_has_null_epic_fields(self):
        self.init_run("E2")
        item = json.loads(self.cli("publish", "--dry-run").stdout)["items"][0]
        self.assertEqual((item["epic"], item["epic_title"], item["epic_url"]), (None, None, None))

    def test_ticket_title_and_follow_up_of(self):
        run_dir = self.init_run("E3")
        self.lane(run_dir, "L1", "--ticket", "PROJ-2", "--ticket-title", "  Retry   the upload ",
                  "--follow-up-of", "#401520")
        lane = self.lane_of(run_dir, "L1")
        self.assertEqual((lane["ticket_title"], lane["follow_up_of"]), ("Retry the upload", 401520))
        self.lane(run_dir, "L1", "--follow-up-of", "Host-1")
        self.assertEqual(self.lane_of(run_dir, "L1")["follow_up_of"], "Host-1")
        feed_lane = json.loads(self.cli("publish", "--dry-run").stdout)["items"][0]["lanes"][0]
        self.assertEqual((feed_lane["ticket_title"], feed_lane["follow_up_of"]), ("Retry the upload", "Host-1"))
        self.lane(run_dir, "L1", "--follow-up-of", "-", "--ticket-title", "-")
        lane = self.lane_of(run_dir, "L1")
        self.assertEqual((lane["ticket_title"], lane["follow_up_of"]), (None, None))
        self.assertEqual(self.cli("check", run_dir).stdout.strip(), "ok")

    def test_ticket_closed_is_set_by_the_lane_command_and_published(self):
        run_dir = self.init_run("E3c")
        self.lane(run_dir, "L1", "--ticket", "PROJ-2", "--step", "3")
        self.assertIs(self.lane_of(run_dir, "L1")["ticket_closed"], False)
        feed = lambda: json.loads(self.cli("publish", "--dry-run").stdout)["items"][0]["lanes"][0]
        self.assertIs(feed()["ticket_closed"], False)
        self.lane(run_dir, "L1", "--ticket-closed", "yes")
        self.assertIs(self.lane_of(run_dir, "L1")["ticket_closed"], True)
        self.assertIs(feed()["ticket_closed"], True)
        self.assertEqual(self.cli("check", run_dir).stdout.strip(), "ok")
        self.lane(run_dir, "L1", "--step", "4")
        self.assertIs(self.lane_of(run_dir, "L1")["ticket_closed"], True)   # another write keeps it
        self.lane(run_dir, "L1", "--ticket-closed", "no")
        self.assertIs(feed()["ticket_closed"], False)
        self.assertNotEqual(self.cli("lane", run_dir, "L1", "--ticket-closed", "maybe", check=False).returncode, 0)
        status = self.status(run_dir)
        status["lanes"][0]["ticket_closed"] = "yes"
        with open(os.path.join(run_dir, "status.json"), "w") as handle:
            json.dump(status, handle)
        self.assertIn("ticket_closed must be a boolean", self.cli("check", run_dir, check=False).stdout + self.cli("check", run_dir, check=False).stderr)

    def test_ticket_closed_at_says_jira_was_read_and_a_new_lane_has_none(self):
        run_dir = self.init_run("E3d")
        self.lane(run_dir, "L1", "--ticket", "PROJ-2", "--step", "3")
        self.assertIsNone(self.lane_of(run_dir, "L1")["ticket_closed_at"])
        self.lane(run_dir, "L1", "--ticket-closed", "no")
        self.assertTrue(parse_time(self.lane_of(run_dir, "L1")["ticket_closed_at"]))
        self.lane(run_dir, "L1", "--step", "4")
        self.assertTrue(self.lane_of(run_dir, "L1")["ticket_closed_at"])         # another write keeps it
        status = self.status(run_dir)
        status["lanes"][0]["ticket_closed_at"] = 5
        with open(os.path.join(run_dir, "status.json"), "w") as handle:
            json.dump(status, handle)
        self.assertIn("ticket_closed_at must be a string or null", self.cli("check", run_dir, check=False).stderr)

    def ready(self, run_dir, lane_id="L1"):
        lanes = json.loads(self.cli("publish", "--dry-run").stdout)["items"]
        item = next(entry for entry in lanes if entry["run"] == os.path.basename(run_dir))
        return next(lane for lane in item["lanes"] if lane["id"] == lane_id)

    def landed_ticket(self, name="T1", ticket="PROJ-2"):
        """A run whose only lane landed and whose ticket Jira says is open: the Close button is on."""
        run_dir = self.init_run(name)
        self.lane(run_dir, "L1", "--ticket", ticket, "--step", "16", "--status", "done", "--landed", "yes", "--ticket-closed", "no")
        return run_dir

    def test_ticket_ready_to_close_when_every_lane_landed_or_dropped_and_jira_says_open(self):
        run_dir = self.landed_ticket()
        self.assertIs(self.ready(run_dir)["ticket_ready_to_close"], True)
        self.lane(run_dir, "L2", "--ticket", "PROJ-2", "--step", "3", "--status", "skip", "--ticket-closed", "no")
        for lane_id in ("L1", "L2"):                                      # one landed, one dropped: both lanes of the ticket say so
            self.assertIs(self.ready(run_dir, lane_id)["ticket_ready_to_close"], True)
        self.assertIs(self.lane_of(run_dir, "L1")["ticket_closed"], False)

    def test_ticket_ready_to_close_is_off_when_jira_was_never_read_or_says_closed(self):
        run_dir = self.init_run("T2")
        self.lane(run_dir, "L1", "--ticket", "PROJ-2", "--step", "16", "--status", "done", "--landed", "yes")
        self.assertIs(self.ready(run_dir)["ticket_ready_to_close"], False)           # unknown is not open
        self.lane(run_dir, "L1", "--ticket-closed", "no")
        self.assertIs(self.ready(run_dir)["ticket_ready_to_close"], True)
        self.lane(run_dir, "L1", "--ticket-closed", "yes")
        self.assertIs(self.ready(run_dir)["ticket_ready_to_close"], False)           # already closed
        self.lane(run_dir, "L1", "--ticket-closed", "no")
        self.lane(run_dir, "L2", "--ticket", "PROJ-2", "--step", "16", "--status", "done", "--landed", "yes")
        self.assertIs(self.ready(run_dir)["ticket_ready_to_close"], False)           # a second lane Jira was not read for

    def test_ticket_ready_to_close_needs_every_lane_finished_and_one_landed(self):
        run_dir = self.landed_ticket("T3")
        self.lane(run_dir, "L2", "--ticket", "PROJ-2", "--step", "6", "--ticket-closed", "no")
        self.assertIs(self.ready(run_dir)["ticket_ready_to_close"], False)           # a lane still working
        self.lane(run_dir, "L2", "--step", "15", "--status", "wait", "--pubhead", "abc1234", "--landing", "yes")
        self.assertIs(self.ready(run_dir)["ticket_ready_to_close"], False)           # the queue has it, not landed
        self.lane(run_dir, "L2", "--landing", "no", "--status", "skip")
        self.assertIs(self.ready(run_dir)["ticket_ready_to_close"], True)
        only_dropped = self.init_run("T3b")
        self.lane(only_dropped, "L1", "--ticket", "PROJ-3", "--step", "3", "--status", "skip", "--ticket-closed", "no")
        self.assertIs(self.ready(only_dropped)["ticket_ready_to_close"], False)      # nothing landed

    def test_ticket_ready_to_close_is_per_ticket_across_runs_and_never_for_a_lane_without_a_ticket(self):
        run_dir = self.landed_ticket("T4")
        self.lane(run_dir, "L2", "--ticket", "PROJ-9", "--step", "6", "--ticket-closed", "no")
        self.lane(run_dir, "L3", "--title", "no ticket", "--step", "16", "--status", "done", "--landed", "yes")
        self.assertEqual([self.ready(run_dir, name)["ticket_ready_to_close"] for name in ("L1", "L2", "L3")], [True, False, False])
        other = self.init_run("T4b")                                                  # the same ticket, still working, in another run
        self.lane(other, "X1", "--ticket", "PROJ-2", "--step", "6", "--ticket-closed", "no")
        self.assertIs(self.ready(run_dir)["ticket_ready_to_close"], False)             # the poller reads every run: so does the feed
        self.assertIs(self.ready(other, "X1")["ticket_ready_to_close"], False)
        self.lane(other, "X1", "--step", "16", "--status", "done", "--landed", "yes")
        self.assertIs(self.ready(run_dir)["ticket_ready_to_close"], True)
        self.assertIs(self.ready(other, "X1")["ticket_ready_to_close"], True)

    def test_epic_closed_is_set_by_meta_validated_and_published(self):
        run_dir = self.init_run("E9")
        item = lambda: json.loads(self.cli("publish", "--dry-run").stdout)["items"][0]
        self.assertIsNone(item()["epic_closed"])                                      # unknown
        self.cli("meta", run_dir, "--epic-closed", "no")
        self.assertIs(self.status(run_dir)["epic_closed"], False)
        self.assertIs(item()["epic_closed"], False)
        self.cli("meta", run_dir, "--epic", "PROJ-9")
        self.assertIs(self.status(run_dir)["epic_closed"], False)                     # other meta writes keep it
        self.cli("meta", run_dir, "--epic-closed", "yes")
        self.assertIs(item()["epic_closed"], True)
        self.assertEqual(self.cli("check", run_dir).stdout.strip(), "ok")
        self.assertNotEqual(self.cli("meta", run_dir, "--epic-closed", "maybe", check=False).returncode, 0)
        status = self.status(run_dir)
        status["epic_closed"] = "yes"
        with open(os.path.join(run_dir, "status.json"), "w") as handle:
            json.dump(status, handle)
        self.assertIn("epic_closed must be a boolean or null", self.cli("check", run_dir, check=False).stderr)

    def epic_run(self, name, epic="PROJ-9", epic_closed="no", tickets=(("PROJ-2", "yes"),)):
        run_dir = self.init_run(name)
        self.cli("meta", run_dir, "--epic", epic, *(["--epic-closed", epic_closed] if epic_closed else []))
        for index, (ticket, closed) in enumerate(tickets):
            self.lane(run_dir, f"L{index + 1}", "--ticket", ticket, "--step", "16", "--status", "done", "--landed", "yes",
                      *(["--ticket-closed", closed] if closed else []))
        return run_dir

    def test_epic_ready_to_close_when_the_epic_is_open_and_every_ticket_under_it_is_closed(self):
        run_dir = self.epic_run("EP1", tickets=(("PROJ-2", "yes"), ("PROJ-3", "yes")))
        self.assertIs(self.ready(run_dir)["epic_ready_to_close"], True)
        self.assertIs(self.ready(run_dir, "L2")["epic_ready_to_close"], True)
        self.assertIs(self.ready(run_dir)["ticket_ready_to_close"], False)            # the tickets themselves are closed

    def test_epic_ready_to_close_is_off_while_a_ticket_is_open_unknown_or_the_epic_is_closed_or_unknown(self):
        open_ticket = self.epic_run("EP2", tickets=(("PROJ-2", "yes"), ("PROJ-3", "no")))
        self.assertIs(self.ready(open_ticket)["epic_ready_to_close"], False)
        unknown_ticket = self.epic_run("EP3", tickets=(("PROJ-2", "yes"), ("PROJ-3", None)))
        self.assertIs(self.ready(unknown_ticket)["epic_ready_to_close"], False)
        epic_closed = self.epic_run("EP4", epic="PROJ-8", epic_closed="yes")
        self.assertIs(self.ready(epic_closed)["epic_ready_to_close"], False)
        epic_unknown = self.epic_run("EP5", epic="PROJ-7", epic_closed=None)
        self.assertIs(self.ready(epic_unknown)["epic_ready_to_close"], False)
        no_epic = self.init_run("EP6")
        self.lane(no_epic, "L1", "--ticket", "PROJ-5", "--step", "16", "--status", "done", "--landed", "yes", "--ticket-closed", "yes")
        self.assertIs(self.ready(no_epic)["epic_ready_to_close"], False)

    def test_epic_ready_to_close_looks_at_every_run_of_the_epic(self):
        first = self.epic_run("EP7", tickets=(("PROJ-2", "yes"),))
        second = self.epic_run("EP8", tickets=(("PROJ-3", "no"),))
        self.assertIs(self.ready(first)["epic_ready_to_close"], False)                # a ticket of the other run is open
        self.assertIs(self.ready(second)["epic_ready_to_close"], False)
        self.lane(second, "L1", "--ticket-closed", "yes")
        self.assertIs(self.ready(first)["epic_ready_to_close"], True)
        self.assertIs(self.ready(second)["epic_ready_to_close"], True)
        self.cli("meta", second, "--epic-closed", "yes")                              # the runs disagree on the epic: not ready
        self.assertIs(self.ready(first)["epic_ready_to_close"], False)
        elsewhere = self.epic_run("EP9", epic="PROJ-6", tickets=(("PROJ-4", "no"),))   # another epic's open ticket does not matter
        self.cli("meta", second, "--epic-closed", "no")
        self.assertIs(self.ready(first)["epic_ready_to_close"], True)
        self.assertIs(self.ready(elsewhere)["epic_ready_to_close"], False)

    def test_landed_yes_means_step_16_done_with_a_time_and_no_gate(self):
        run_dir = self.init_run("E4")
        self.lane(run_dir, "L1", "--step", "14")
        self.assertIsNotNone(self.lane_of(run_dir, "L1")["awaiting_user"])
        self.lane(run_dir, "L1", "--landed", "yes", "--landed-at", "2026-11-20T09:24:36Z")
        lane = self.lane_of(run_dir, "L1")
        self.assertEqual((lane["landed"], lane["landed_at"], lane["step"], lane["status"], lane["awaiting_user"]),
                         (True, "2026-11-20T09:24:36Z", 16, "done", None))
        feed_lane = json.loads(self.cli("publish", "--dry-run").stdout)["items"][0]["lanes"][0]
        self.assertEqual((feed_lane["landed"], feed_lane["landed_at"]), (True, "2026-11-20T09:24:36Z"))

    def test_reaching_step_16_done_lands_the_lane_once(self):
        run_dir = self.init_run("E5")
        self.lane(run_dir, "L1", "--step", "16", "--status", "done")
        first = self.lane_of(run_dir, "L1")
        self.assertTrue(first["landed"])
        self.assertTrue(parse_time(first["landed_at"]))
        time.sleep(1.1)
        self.lane(run_dir, "L1", "--note", "touch")
        self.assertEqual(self.lane_of(run_dir, "L1")["landed_at"], first["landed_at"])

    def test_landed_no_wins_and_a_reopened_lane_is_not_landed(self):
        run_dir = self.init_run("E6")
        self.lane(run_dir, "L1", "--step", "16", "--status", "done", "--landed", "no")
        lane = self.lane_of(run_dir, "L1")
        self.assertEqual((lane["landed"], lane["landed_at"], lane["step"], lane["status"]), (False, None, 16, "done"))
        self.lane(run_dir, "L1", "--landed", "yes")
        self.lane(run_dir, "L1", "--step", "11", "--status", "run")
        lane = self.lane_of(run_dir, "L1")
        self.assertEqual((lane["landed"], lane["landed_at"]), (False, None))

    def test_a_skipped_or_done_early_lane_is_not_landed(self):
        run_dir = self.init_run("E7")
        self.lane(run_dir, "L1", "--status", "skip", "--note", "dropped")
        self.lane(run_dir, "L2", "--step", "9", "--status", "done")
        self.assertEqual([self.lane_of(run_dir, i)["landed"] for i in ("L1", "L2")], [False, False])

    def test_old_status_json_without_the_new_keys_still_validates_and_publishes(self):
        run_dir = self.init_run("E8")
        self.lane(run_dir, "L1", "--step", "3")
        status = self.status(run_dir)
        for key in ("epic", "epic_title", "epic_closed"):
            status.pop(key, None)
        for key in ("ticket_title", "follow_up_of", "landed", "landed_at", "ticket_closed", "ticket_closed_at"):
            status["lanes"][0].pop(key, None)
        with open(os.path.join(run_dir, "status.json"), "w") as handle:
            json.dump(status, handle)
        self.assertEqual(self.cli("check", run_dir).stdout.strip(), "ok")
        item = json.loads(self.cli("publish", "--dry-run").stdout)["items"][0]
        self.assertEqual((item["epic"], item["lanes"][0]["landed"], item["lanes"][0]["follow_up_of"]), (None, False, None))
        self.lane(run_dir, "L1", "--ticket-title", "now set")
        self.assertEqual(self.cli("check", run_dir).stdout.strip(), "ok")

    def test_check_rejects_bad_new_fields(self):
        run_dir = self.init_run("E9")
        self.lane(run_dir, "L1", "--step", "3")
        for change in (lambda s: s["lanes"][0].update(landed="yes"), lambda s: s["lanes"][0].update(follow_up_of=[1]),
                       lambda s: s["lanes"][0].update(landed_at=5), lambda s: s.update(epic=5)):
            status = self.status(run_dir)
            change(status)
            problems = self.module.validate_status(status)
            self.assertTrue(problems, status)

    def test_feed_scrubs_paths_in_the_new_text_fields(self):
        run_dir = self.init_run("E10")
        self.cli("meta", run_dir, "--epic", "PROJ-9", "--epic-title", f"see {self.repo}/src/x.go")
        self.lane(run_dir, "L1", "--ticket-title", "fix /var/log/app/out.txt")
        raw = self.cli("publish", "--dry-run").stdout
        self.assertNotIn(self.repo, raw)
        self.assertNotIn("/var/log/app", raw)

    def test_ticket_links_are_set_validated_and_published_as_keys_only(self):
        run_dir = self.init_run("E12")
        self.assertEqual(json.loads(self.cli("publish", "--dry-run").stdout)["items"][0]["ticket_links"], [])
        links = [{"from": "PROJ-1", "to": "PROJ-2", "kind": "blocks"}, {"from": "PROJ-3", "to": "PROJ-2", "kind": "parent"},
                 {"from": "PROJ-1", "to": "PROJ-2", "kind": "blocks"}]
        self.cli("meta", run_dir, "--ticket-links", json.dumps(links))
        self.assertEqual(self.status(run_dir)["ticket_links"], links[:2])
        self.assertEqual(self.cli("check", run_dir).stdout.strip(), "ok")
        item = json.loads(self.cli("publish", "--dry-run").stdout)["items"][0]
        self.assertEqual(item["ticket_links"], links[:2])
        self.assertEqual(sorted(item["ticket_links"][0]), ["from", "kind", "to"])
        self.cli("meta", run_dir, "--epic", "PROJ-9")
        self.assertEqual(self.status(run_dir)["ticket_links"], links[:2])      # other meta writes keep them
        self.cli("meta", run_dir, "--ticket-links", "-")
        self.assertEqual(self.status(run_dir)["ticket_links"], [])

    def test_ticket_links_reject_bad_input_and_the_feed_drops_bad_entries(self):
        run_dir = self.init_run("E13")
        for bad in ("not json", "{}", '[{"from":"x","to":"PROJ-2","kind":"blocks"}]',
                    '[{"from":"PROJ-1","to":"PROJ-1","kind":"blocks"}]',
                    '[{"from":"PROJ-1","to":"PROJ-2","kind":"relates"}]', '[1]'):
            result = self.cli("meta", run_dir, "--ticket-links", bad, check=False)
            self.assertEqual(result.returncode, 2, bad)
        self.assertNotIn("ticket_links", self.status(run_dir))
        status = self.status(run_dir)
        status["ticket_links"] = [{"from": "PROJ-1", "to": "PROJ-2", "kind": "blocks"}, {"from": "<b>", "to": "PROJ-2", "kind": "blocks"}, 7]
        with open(os.path.join(run_dir, "status.json"), "w") as handle:
            json.dump(status, handle)
        self.assertEqual(self.cli("check", run_dir).stdout.strip(), "ok")
        item = json.loads(self.cli("publish", "--dry-run").stdout)["items"][0]
        self.assertEqual((item["state"], item["ticket_links"]), ("running", [{"from": "PROJ-1", "to": "PROJ-2", "kind": "blocks"}]))
        status["ticket_links"] = "PROJ-1"
        self.assertTrue(self.module.validate_status(status))

    def test_feed_ticket_links_carry_only_keys_and_are_capped(self):
        run_dir = self.init_run("E14")
        status = self.status(run_dir)
        status["ticket_links"] = [{"from": "PROJ-1", "to": "PROJ-2", "kind": "blocks", "title": "secret name", "url": "https://x.example/"}]
        with open(os.path.join(run_dir, "status.json"), "w") as handle:
            json.dump(status, handle)
        item = json.loads(self.cli("publish", "--dry-run").stdout)["items"][0]
        self.assertEqual(item["ticket_links"], [{"from": "PROJ-1", "to": "PROJ-2", "kind": "blocks"}])
        status["ticket_links"] = [{"from": f"PROJ-{number}", "to": f"PROJ-{number + 1}", "kind": "parent"} for number in range(1, 400)]
        with open(os.path.join(run_dir, "status.json"), "w") as handle:
            json.dump(status, handle)
        item = json.loads(self.cli("publish", "--dry-run").stdout)["items"][0]
        self.assertEqual(len(item["ticket_links"]), self.module.LINK_LIMIT)
        self.assertEqual(item["ticket_links"][0]["from"], "PROJ-1")

    def test_table_names_the_follow_up(self):
        run_dir = self.init_run("E11")
        self.lane(run_dir, "L1", "--ticket", "PROJ-2", "--follow-up-of", "401520", "--step", "5")
        table = self.cli("table", run_dir).stdout
        self.assertIn("follow-up of #401520", table)


def parse_time(value):
    return bool(re.fullmatch(r"\d{4}-\d\d-\d\dT\d\d:\d\d:\d\dZ", value or ""))


class TestPublishConcurrency(LedgerCase):
    def test_a_process_left_behind_by_board_push_does_not_hold_the_publish_locks(self):
        self.addCleanup(self.kill_leaked)
        run_dir = self.init_run()
        self.lane(run_dir, "L1", "--step", "2")
        started = time.monotonic()
        for _ in range(2):
            result = self.cli("publish", "--debounce", "0.1", env={"STUB_LEAK": "1"})
            self.assertNotIn("held the lock", result.stderr)
        self.assertLess(time.monotonic() - started, 20)
        leaked = self.leaked_pids()
        self.assertGreaterEqual(len(leaked), 2)
        for pid in leaked:
            held = [os.readlink(f"/proc/{pid}/fd/{fd}") for fd in os.listdir(f"/proc/{pid}/fd")]
            self.assertEqual([path for path in held if "stream-publish" in path], [])

    def leaked_pids(self):
        try:
            with open(os.path.join(self.stub_dir, "leaked")) as handle:
                return [int(line) for line in handle.read().split()]
        except FileNotFoundError:
            return []

    def kill_leaked(self):
        for pid in self.leaked_pids():
            with contextlib.suppress(OSError):
                os.kill(pid, 15)

    def test_t9_last_upload_is_the_latest_state(self):
        run_dir = self.init_run()
        self.lane(run_dir, "L1", "--step", "1")
        command = [sys.executable, SCRIPT, "publish", "--debounce", "0.1"]
        first = subprocess.Popen(command, env=self.env, cwd=self.repo)
        self.assertTrue(self.wait_for(lambda: os.path.exists(os.path.join(self.stub_dir, "started"))))
        time.sleep(0.2)
        self.lane(run_dir, "L1", "--step", "2")
        second = subprocess.Popen(command, env=self.env, cwd=self.repo)
        self.assertEqual(first.wait(timeout=60), 0)
        self.assertEqual(second.wait(timeout=60), 0)
        captures = self.captures()
        self.assertEqual(len(captures), 2)
        self.assertIn('"step":1,', captures[0][1])
        self.assertIn('"step":2,', captures[-1][1])

    def test_debounce_collapses_a_burst_of_writes(self):
        run_dir = self.init_run()
        env = {"STREAM_PUBLISH": "1", "STREAM_PUBLISH_DEBOUNCE": "1"}
        started = time.monotonic()
        for step in range(2, 7):
            self.lane(run_dir, "L1", "--step", str(step), env=env)
        self.assertLess(time.monotonic() - started, 3)
        self.assertTrue(self.wait_for(lambda: len(self.captures()) >= 1))
        time.sleep(3)
        captures = self.captures()
        self.assertLessEqual(len(captures), 2, captures)
        self.assertIn('"step":6,', captures[-1][1])

class InboxCase(LedgerCase):
    def feed(self):
        return json.loads(self.cli("publish", "--dry-run").stdout)

    def feed_lane(self, run, lane_id):
        item = next(item for item in self.feed()["items"] if item["run"] == run)
        return next(lane for lane in item["lanes"] if lane["id"] == lane_id)

    def inbox(self, *arguments, env=None, check=True):
        return self.cli("inbox", *arguments, env=env, check=check)

    def lines(self, run_dir, name="inbox.jsonl"):
        try:
            with open(os.path.join(run_dir, name)) as handle:
                return [json.loads(line) for line in handle if line.strip()]
        except FileNotFoundError:
            return []

    def append(self, run_dir, identifier, text="hello", kind="chat", *extra, check=True):
        return self.inbox("append", run_dir, "--id", identifier, "--kind", kind, "--text", text, *extra, check=check)

    def pending_ids(self, run_dir):
        return [json.loads(line)["id"] for line in self.inbox("pending", run_dir).stdout.splitlines()]

    def start_wait(self, run_dir, *arguments):
        return subprocess.Popen([sys.executable, SCRIPT, "inbox", "wait", run_dir, *arguments], env=self.env,
                                cwd=self.repo, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)

    def listeners(self, *arguments):
        return [json.loads(line) for line in self.inbox("listeners", *arguments).stdout.splitlines()]


class TestOrchestratorKeep(InboxCase):
    """STREAM_ORCH_PID=keep: a writer that is not the orchestrator must not touch the orchestrator field."""

    def setUp(self):
        super().setUp()
        # a live process that is NOT the test runner (the writer's parent), standing in for the orchestrator
        self.orchestrator = subprocess.Popen(["sleep", "120"])
        self.addCleanup(self.orchestrator.wait)
        self.addCleanup(self.orchestrator.kill)
        self.run_dir = self.init_run("R1", env={"STREAM_ORCH_PID": str(self.orchestrator.pid)})

    def init_run(self, name="R1", repo=None, env=None, **extra):
        run_dir = os.path.join(repo or self.repo, ".stream", name)
        self.cli("init", run_dir, "--run", name, "--profile", "generic", "--base", "main", "--gate", "make test",
                 "--tracker-url", TRACKER, env=env)
        return run_dir

    def test_keep_leaves_the_orchestrator_untouched_on_every_kind_of_write(self):
        before = self.status(self.run_dir)["orchestrator"]
        self.assertEqual(before["pid"], self.orchestrator.pid)
        keep = {"STREAM_ORCH_PID": "keep"}
        self.lane(self.run_dir, "L1", "--step", "6", env=keep)
        self.cli("event", self.run_dir, "L1 poller wrote", env=keep)
        self.cli("meta", self.run_dir, "--title", "new title", env=keep)
        self.assertEqual(self.status(self.run_dir)["orchestrator"], before)
        self.assertEqual(self.cli("check", self.run_dir, env=keep).stdout.strip(), "ok")

    def test_a_keep_write_neither_hides_a_dead_orchestrator_nor_revives_it(self):
        self.lane(self.run_dir, "L1", "--step", "6", env={"STREAM_ORCH_PID": "keep"})
        self.assertIs(self.feed()["items"][0]["orchestrator_alive"], True)
        self.orchestrator.kill()
        self.orchestrator.wait()
        self.lane(self.run_dir, "L1", "--step", "7", env={"STREAM_ORCH_PID": "keep"})
        self.assertIs(self.feed()["items"][0]["orchestrator_alive"], False)

    def test_without_keep_the_writer_replaces_the_orchestrator(self):
        env = dict(self.env)
        env.pop("STREAM_ORCH_PID")
        env["STREAM_AGENT_PROCESSES"] = "no-such-agent"
        subprocess.run([sys.executable, SCRIPT, "lane", self.run_dir, "L1", "--step", "6"], env=env, cwd=self.repo,
                       check=True)
        self.assertEqual(self.status(self.run_dir)["orchestrator"]["pid"], os.getpid())

    def test_the_orchestrator_is_the_agent_process_not_the_short_lived_tool_shell(self):
        import importlib.util
        spec = importlib.util.spec_from_file_location("stream_ledger_under_test", SCRIPT)
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
        here = os.getppid()
        tree = {here: (500, "zsh"), 500: (400, "node"), 400: (300, "opencode"), 300: (1, "zellij")}
        module.process_parent_and_name = lambda pid: tree.get(pid)
        self.assertEqual(module.agent_ancestor(), 400)
        tree[400] = (300, "bash")
        self.assertIsNone(module.agent_ancestor())

    def test_none_is_not_keep(self):
        self.lane(self.run_dir, "L1", "--step", "6", env={"STREAM_ORCH_PID": "none"})
        self.assertEqual(self.status(self.run_dir)["orchestrator"]["pid"], -1)
        self.assertIsNone(self.feed()["items"][0]["orchestrator_alive"])

    def test_keep_on_a_run_without_an_orchestrator_records_an_untracked_one(self):
        self.rewrite(self.run_dir, lambda status: status.update(orchestrator=None))
        self.lane(self.run_dir, "L1", "--step", "6", env={"STREAM_ORCH_PID": "keep"})
        self.assertEqual(self.status(self.run_dir)["orchestrator"]["pid"], -1)
        self.assertEqual(self.cli("check", self.run_dir).stdout.strip(), "ok")

    def test_keep_at_init_records_an_untracked_orchestrator(self):
        run_dir = self.init_run("R2", env={"STREAM_ORCH_PID": "keep"})
        self.assertEqual(self.status(run_dir)["orchestrator"]["pid"], -1)

    def rewrite(self, run_dir, change):
        status = self.status(run_dir)
        change(status)
        with open(os.path.join(run_dir, "status.json"), "w") as handle:
            json.dump(status, handle)


class TestBoardFields(InboxCase):
    def test_feed_carries_pubhead_cut_to_twelve_characters(self):
        run_dir = self.init_run("R1")
        self.lane(run_dir, "L1", "--step", "11", "--pubhead", "0123456789abcdef0123")
        self.lane(run_dir, "L2", "--step", "6")
        self.assertEqual(self.feed_lane("R1", "L1")["pubhead"], "0123456789ab")
        self.assertIsNone(self.feed_lane("R1", "L2")["pubhead"])

    def test_feed_carries_reviewed_and_it_clears_on_a_new_head(self):
        run_dir = self.init_run("R1")
        self.lane(run_dir, "L1", "--step", "14", "--pubhead", "aaaaaaaaaaaa")
        self.assertIs(self.feed_lane("R1", "L1")["reviewed"], False)
        self.lane(run_dir, "L1", "--reviewed", "yes", "--step", "15")
        self.assertIs(self.feed_lane("R1", "L1")["reviewed"], True)
        self.lane(run_dir, "L1", "--pubhead", "bbbbbbbbbbbb")
        self.assertIs(self.feed_lane("R1", "L1")["reviewed"], False)

    def test_scrub_applies_to_pubhead_free_text_only_not_sha(self):
        run_dir = self.init_run("R1")
        self.lane(run_dir, "L1", "--step", "11", "--pubhead", "abc1234def56789")
        raw = self.cli("publish", "--dry-run").stdout
        self.assertIn('"pubhead":"abc1234def56"', raw)


class TestExpectPubhead(InboxCase):
    """The ledger side of the board's Reviewed button: refuse unless the lane's pubhead is the head the caller names."""

    def reviewed(self, run_dir, expected, check=False):
        return self.cli("lane", run_dir, "L1", "--reviewed", "yes", "--step", "15", "--reviewed-head", expected,
                        "--expect-pubhead", expected, check=check)

    def setUp(self):
        super().setUp()
        self.run_dir = self.init_run("R1")
        self.lane(self.run_dir, "L1", "--step", "14", "--pr", "7", "--pubhead", "abcdef0123456789")

    def test_matching_head_marks_the_lane_reviewed(self):
        result = self.reviewed(self.run_dir, "abcdef012345", check=True)
        lane = self.lane_of(self.run_dir, "L1")
        self.assertEqual((result.returncode, lane["reviewed"], lane["step"], lane["reviewed_head"]),
                         (0, True, 15, "abcdef012345"))

    def test_other_head_is_refused_and_nothing_is_written(self):
        before = self.lane_of(self.run_dir, "L1")
        result = self.reviewed(self.run_dir, "1111111aaaa")
        self.assertEqual(result.returncode, 3)
        self.assertIn("pubhead", result.stderr)
        self.assertEqual(self.lane_of(self.run_dir, "L1"), before)

    def test_lane_without_a_pubhead_is_refused(self):
        self.lane(self.run_dir, "L2", "--step", "14")
        result = self.cli("lane", self.run_dir, "L2", "--reviewed", "yes", "--step", "15",
                          "--expect-pubhead", "abcdef012345", check=False)
        self.assertEqual(result.returncode, 3)
        self.assertFalse(self.lane_of(self.run_dir, "L2")["reviewed"])

    def test_unknown_lane_is_refused_and_not_created(self):
        result = self.cli("lane", self.run_dir, "NOPE", "--reviewed", "yes", "--expect-pubhead", "abcdef012345",
                          check=False)
        self.assertEqual(result.returncode, 3)
        self.assertEqual([lane["id"] for lane in self.status(self.run_dir)["lanes"]], ["L1"])

    def test_a_short_head_is_refused(self):
        self.assertEqual(self.reviewed(self.run_dir, "abcd").returncode, 3)
        self.assertFalse(self.lane_of(self.run_dir, "L1")["reviewed"])

    def test_head_that_moved_after_the_page_showed_it_is_refused(self):
        self.lane(self.run_dir, "L1", "--pubhead", "ffffffffffff0000")
        self.assertEqual(self.reviewed(self.run_dir, "abcdef012345").returncode, 3)
        self.assertFalse(self.lane_of(self.run_dir, "L1")["reviewed"])


class TestInbox(InboxCase):
    def setUp(self):
        super().setUp()
        self.run_dir = self.init_run("R1")
        self.lane(self.run_dir, "L1", "--step", "6")

    def test_a_resume_line_is_accepted_for_a_lane_listed_by_pending_and_acked_like_the_rest(self):
        self.append(self.run_dir, "resume-1-1", "board: resume lane L1 (#1): it has no live owner", "resume", "--lane", "L1")
        (line,) = self.lines(self.run_dir)
        self.assertEqual((line["kind"], line["lane"], line["untrusted"]), ("resume", "L1", True))
        self.assertEqual(self.pending_ids(self.run_dir), ["resume-1-1"])
        self.inbox("ack", self.run_dir, "resume-1-1")
        self.assertEqual(self.pending_ids(self.run_dir), [])

    def test_an_unknown_inbox_kind_is_still_refused(self):
        self.assertNotEqual(self.append(self.run_dir, "x-1", "t", "land", check=False).returncode, 0)
        self.assertEqual(self.lines(self.run_dir), [])

    def test_append_writes_one_untrusted_line_and_leaves_status_alone(self):
        before = self.status(self.run_dir)
        self.append(self.run_dir, "r-1", "please look at the retry", "chat", "--lane", "L1")
        (line,) = self.lines(self.run_dir)
        self.assertEqual((line["id"], line["kind"], line["lane"], line["text"], line["untrusted"]),
                         ("r-1", "chat", "L1", "please look at the retry", True))
        self.assertRegex(line["at"], r"^\d{4}-\d\d-\d\dT\d\d:\d\d:\d\dZ$")
        self.assertEqual(self.status(self.run_dir), before)

    def test_append_is_idempotent_on_the_id(self):
        self.append(self.run_dir, "r-1", "first")
        again = self.append(self.run_dir, "r-1", "second")
        self.assertIn("duplicate", again.stdout)
        self.assertEqual([line["text"] for line in self.lines(self.run_dir)], ["first"])

    def test_append_rejects_bad_input(self):
        for arguments in (("bad id", "chat", "x"), ("../x", "chat", "x"), ("a" * 65, "chat", "x"),
                          ("ok", "shell", "x"), ("ok", "chat", "")):
            result = self.inbox("append", self.run_dir, "--id", arguments[0], "--kind", arguments[1],
                                "--text", arguments[2], check=False)
            self.assertEqual(result.returncode, 2, arguments)
        result = self.append(self.run_dir, "ok", "x", "chat", "--lane", "NOPE", check=False)
        self.assertEqual(result.returncode, 2)
        self.assertEqual(self.lines(self.run_dir), [])

    def test_append_caps_text_and_drops_control_characters(self):
        subprocess.run([sys.executable, SCRIPT, "inbox", "append", self.run_dir, "--id", "r-1", "--kind", "chat",
                        "--text", "-"], input="a\x00b\x1b[31m\nc" + "x" * 5000, env=self.env, cwd=self.repo,
                       text=True, check=True, capture_output=True)
        (line,) = self.lines(self.run_dir)
        self.assertLessEqual(len(line["text"]), 4000)
        self.assertNotRegex(line["text"], r"[\x00-\x08\x0b-\x1f]")
        self.assertIn("a", line["text"])

    def test_append_reads_text_from_stdin(self):
        result = subprocess.run([sys.executable, SCRIPT, "inbox", "append", self.run_dir, "--id", "r-1", "--kind",
                                 "follow_up", "--text", "-"], input="from stdin\n", env=self.env, cwd=self.repo,
                                capture_output=True, text=True)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(self.lines(self.run_dir)[0]["text"], "from stdin")

    def test_pending_lists_unacknowledged_lines_in_order(self):
        for number in range(3):
            self.append(self.run_dir, f"r-{number}", f"text {number}")
        self.assertEqual(self.pending_ids(self.run_dir), ["r-0", "r-1", "r-2"])
        self.inbox("ack", self.run_dir, "r-1")
        self.assertEqual(self.pending_ids(self.run_dir), ["r-0", "r-2"])
        self.inbox("ack", self.run_dir, "r-1")      # twice is fine
        self.assertEqual(self.inbox("ack", self.run_dir, "nope", check=False).returncode, 2)

    def test_pending_on_an_empty_inbox_prints_nothing(self):
        self.assertEqual(self.inbox("pending", self.run_dir).stdout, "")

    def test_wait_returns_at_once_for_a_line_already_pending(self):
        self.append(self.run_dir, "r-1", "old")
        result = self.inbox("wait", self.run_dir, "--timeout", "5")
        self.assertEqual(json.loads(result.stdout)["id"], "r-1")

    def test_wait_blocks_then_exits_when_a_new_line_lands(self):
        waiter = self.start_wait(self.run_dir, "--timeout", "30")
        self.assertTrue(self.wait_for(lambda: len(self.listeners(self.run_dir)) == 1))
        self.assertIsNone(waiter.poll())
        self.append(self.run_dir, "r-9", "now")
        out, _ = waiter.communicate(timeout=10)
        self.assertEqual((waiter.returncode, json.loads(out)["id"]), (0, "r-9"))

    def test_wait_times_out_with_code_3_and_no_output(self):
        result = self.inbox("wait", self.run_dir, "--timeout", "1", check=False)
        self.assertEqual((result.returncode, result.stdout), (3, ""))

    def test_wait_ignores_acknowledged_lines(self):
        self.append(self.run_dir, "r-1", "old")
        self.inbox("ack", self.run_dir, "r-1")
        self.assertEqual(self.inbox("wait", self.run_dir, "--timeout", "1", check=False).returncode, 3)

    def test_a_waiter_is_a_listener_until_it_exits_or_dies(self):
        waiter = self.start_wait(self.run_dir)
        self.assertTrue(self.wait_for(lambda: len(self.listeners(self.run_dir)) == 1))
        (entry,) = self.listeners(self.run_dir)
        self.assertEqual((entry["run"], entry["listeners"]), ("R1", 1))
        waiter.kill()                                  # no cleanup runs: the dead pid must not count
        waiter.wait()
        self.assertEqual(self.listeners(self.run_dir), [])
        self.assertEqual(self.listeners(), [])

    def test_a_waiter_that_is_terminated_cleans_up_its_listener_file(self):
        waiter = self.start_wait(self.run_dir)
        self.assertTrue(self.wait_for(lambda: len(self.listeners(self.run_dir)) == 1))
        waiter.terminate()
        waiter.wait(timeout=10)
        self.assertEqual(os.listdir(os.path.join(self.run_dir, "inbox.listeners")), [])

    def test_listeners_across_runs_lists_live_ones_most_recent_first(self):
        older = self.run_dir
        newer = self.init_run("R2")
        quiet = self.init_run("R3")
        for run_dir, step in ((older, 6), (quiet, 6), (newer, 6)):
            self.lane(run_dir, "L1", "--step", str(step))
            time.sleep(1.1)
        waiters = [self.start_wait(older), self.start_wait(newer)]
        self.assertTrue(self.wait_for(lambda: len(self.listeners()) == 2))
        self.assertEqual([entry["run"] for entry in self.listeners()], ["R2", "R1"])
        self.assertEqual(self.listeners()[0]["run_dir"], newer)
        for waiter in waiters:
            waiter.kill()
            waiter.wait()

    def test_reply_scrubs_paths_emails_handles_and_secrets(self):
        self.append(self.run_dir, "r-1", "q", "follow_up")
        text = (f"done in {self.repo}/src/a.go and ~/notes/x.md by dev@example.com, ping @someone, "
                "token ghp_abcdefghijklmnopqrstuvwx and Bearer abcdefghijklmnopqrstuvwxyz0123, 3/4 and/or x")
        self.inbox("reply", self.run_dir, "r-1", "--text", text)
        (reply,) = self.lines(self.run_dir, "outbox.jsonl")
        for leak in (self.repo, "~/notes", "dev@example.com", "@someone", "ghp_", "Bearer abc"):
            self.assertNotIn(leak, reply["text"])
        self.assertIn("3/4 and/or", reply["text"])
        self.assertIn("<path>", reply["text"])

    def test_reply_is_cut_to_280_and_chat_answers_to_2000(self):
        self.append(self.run_dir, "r-f", "q", "follow_up")
        self.append(self.run_dir, "r-c", "q", "chat")
        self.inbox("reply", self.run_dir, "r-f", "--text", "w " * 600)
        self.inbox("reply", self.run_dir, "r-c", "--text", "w " * 2000)
        short, long = self.lines(self.run_dir, "outbox.jsonl")
        self.assertEqual(len(short["text"]), 280)
        self.assertTrue(short["text"].endswith("…"))
        self.assertEqual(len(long["text"]), 2000)

    def test_reply_acknowledges_the_line_and_records_each_reply(self):
        self.append(self.run_dir, "r-1", "q")
        self.inbox("reply", self.run_dir, "r-1", "--text", "first")
        self.assertEqual(self.pending_ids(self.run_dir), [])
        self.inbox("reply", self.run_dir, "r-1", "--text", "second")
        self.assertEqual([line["text"] for line in self.lines(self.run_dir, "outbox.jsonl")], ["first", "second"])
        (reply, _) = self.lines(self.run_dir, "outbox.jsonl")
        self.assertEqual((reply["id"], reply["kind"]), ("r-1", "chat"))
        self.assertRegex(reply["at"], r"^\d{4}-")

    def test_reply_to_an_unknown_id_is_refused(self):
        result = self.inbox("reply", self.run_dir, "ghost", "--text", "hi", check=False)
        self.assertEqual(result.returncode, 2)
        self.assertEqual(self.lines(self.run_dir, "outbox.jsonl"), [])

    def test_concurrent_appends_keep_every_line_whole(self):
        processes = [subprocess.Popen([sys.executable, SCRIPT, "inbox", "append", self.run_dir, "--id", f"c-{n}",
                                       "--kind", "chat", "--text", "t" * 3000], env=self.env, cwd=self.repo)
                     for n in range(12)]
        for process in processes:
            self.assertEqual(process.wait(timeout=60), 0)
        self.assertEqual(sorted(line["id"] for line in self.lines(self.run_dir)), sorted(f"c-{n}" for n in range(12)))

    def test_a_missing_run_directory_is_refused(self):
        result = self.inbox("pending", os.path.join(self.repo, ".stream", "GONE"), check=False)
        self.assertEqual(result.returncode, 1)


class TestConsistency(LedgerCase):
    """The ledger derives pr_url and the waiting-on text, and `check` names every lane that contradicts itself."""

    URL = "https://example.com/org/repo/pull/{}"

    def write_status(self, run_dir, change):
        status = self.status(run_dir)
        change(status)
        with open(os.path.join(run_dir, "status.json"), "w") as handle:
            json.dump(status, handle)

    def chain(self, name="CH"):
        """e -> f -> fu, all at step 14 awaiting review, with a title, a PR and a url each."""
        run_dir = self.init_run(name)
        parent = "main"
        for lane_id, pr in (("e", 10), ("f", 11), ("fu", 12)):
            self.lane(run_dir, lane_id, "--ticket", "PROJ-1", "--ticket-title", "The ticket", "--title", f"T{pr}",
                      "--pr", str(pr), "--pr-url", self.URL.format(pr), "--parent", parent, "--step", "14", "--status", "wait")
            parent = lane_id
        return run_dir

    def problems(self, run_dir):
        result = self.cli("check", run_dir, check=False)
        return result.returncode, result.stderr

    def test_a_consistent_chain_passes(self):
        run_dir = self.chain()
        self.assertEqual(self.cli("check", run_dir).stdout.strip(), "ok")

    def test_pr_without_url_takes_the_prefix_of_a_sibling_lane(self):
        run_dir = self.init_run()
        self.lane(run_dir, "A", "--pr", "5", "--pr-url", self.URL.format(5))
        self.lane(run_dir, "B", "--pr", "9")
        self.assertEqual(self.lane_of(run_dir, "B")["pr_url"], self.URL.format(9))

    def test_pr_without_url_is_derived_from_the_origin_remote(self):
        for remote, expected in (("git@code.example.com:org/repo.git", "https://code.example.com/org/repo/pull/9"),
                                 ("https://user:secret@code.example.com/org/repo.git", "https://code.example.com/org/repo/pull/9"),
                                 ("ssh://git@code.example.com/org/repo", "https://code.example.com/org/repo/pull/9")):
            subprocess.run(["git", "-C", self.repo, "remote", "remove", "origin"], capture_output=True)
            subprocess.run(["git", "-C", self.repo, "remote", "add", "origin", remote], check=True)
            run_dir = self.init_run("O" + str(abs(hash(remote)) % 1000))
            self.lane(run_dir, "B", "--pr", "9")
            self.assertEqual(self.lane_of(run_dir, "B")["pr_url"], expected, remote)

    def test_an_explicit_pr_url_wins_and_a_new_pr_number_rederives_a_stale_url(self):
        run_dir = self.init_run()
        self.lane(run_dir, "A", "--pr", "5", "--pr-url", self.URL.format(5))
        self.lane(run_dir, "B", "--pr", "9", "--pr-url", "https://other.example.com/x/y/pull/9")
        self.assertEqual(self.lane_of(run_dir, "B")["pr_url"], "https://other.example.com/x/y/pull/9")
        self.lane(run_dir, "B", "--pr", "10")
        self.assertEqual(self.lane_of(run_dir, "B")["pr_url"], self.URL.format(10))

    def test_no_source_for_the_url_leaves_it_empty_and_check_fails(self):
        run_dir = self.init_run()
        self.lane(run_dir, "B", "--pr", "9", "--title", "t")
        self.assertIsNone(self.lane_of(run_dir, "B")["pr_url"])
        code, text = self.problems(run_dir)
        self.assertEqual(code, 1)
        self.assertIn("B has PR #9 but no pr_url", text)

    def test_check_flags_a_url_for_another_pr(self):
        run_dir = self.chain()
        self.write_status(run_dir, lambda s: s["lanes"][1].update(pr_url=self.URL.format(99)))
        code, text = self.problems(run_dir)
        self.assertEqual(code, 1)
        self.assertIn("f pr_url does not end in the PR number 11", text)

    def test_check_flags_a_review_gate_on_a_lane_that_is_not_at_a_user_step(self):
        run_dir = self.chain()
        self.lane(run_dir, "f", "--step", "11")
        self.lane(run_dir, "f", "--awaiting", "review")
        code, text = self.problems(run_dir)
        self.assertEqual(code, 1)
        self.assertIn("f is awaiting review at step 11 (CI)", text)

    def test_check_allows_a_question_to_the_user_at_any_step(self):
        run_dir = self.chain()
        self.lane(run_dir, "f", "--step", "6", "--awaiting", "answer")
        self.assertEqual(self.cli("check", run_dir).stdout.strip(), "ok")

    def test_check_flags_step_14_with_nobody_waiting_and_a_gate_on_a_finished_lane(self):
        run_dir = self.chain()
        self.write_status(run_dir, lambda s: s["lanes"][0].update(awaiting_user=None))
        code, text = self.problems(run_dir)
        self.assertEqual(code, 1)
        self.assertIn("e is at step 14 (your review) but awaiting_user is empty", text)
        run_dir = self.chain("CH2")
        self.write_status(run_dir, lambda s: s["lanes"][0].update(status="done", step=16, step_name="land"))
        code, text = self.problems(run_dir)
        self.assertIn("e is done but awaiting_user is set", text)

    def test_check_flags_a_follow_up_cycle(self):
        run_dir = self.chain()
        self.lane(run_dir, "e", "--follow-up-of", "12")
        code, text = self.problems(run_dir)
        self.assertEqual(code, 1)
        self.assertRegex(text, r"follow_up_of cycle: e -> fu -> f -> e")
        run_dir = self.chain("CH2")
        self.lane(run_dir, "e", "--follow-up-of", "e")
        self.assertIn("follow_up_of cycle: e -> e", self.problems(run_dir)[1])

    def test_check_accepts_a_follow_up_of_a_pr_outside_the_run(self):
        run_dir = self.chain()
        self.lane(run_dir, "e", "--follow-up-of", "777")
        self.assertEqual(self.cli("check", run_dir).stdout.strip(), "ok")

    def test_check_flags_different_ticket_titles_within_one_ticket(self):
        run_dir = self.chain()
        self.lane(run_dir, "f", "--ticket-title", "Another text")
        code, text = self.problems(run_dir)
        self.assertEqual(code, 1)
        self.assertIn("PROJ-1 has different ticket_title values (f)", text)
        self.lane(run_dir, "f", "--ticket-title", "The ticket")
        self.lane(run_dir, "e", "--ticket", "PROJ-2", "--ticket-title", "Other ticket")
        self.assertEqual(self.cli("check", run_dir).stdout.strip(), "ok")

    def test_check_flags_an_empty_title_on_a_lane_with_a_pr(self):
        run_dir = self.chain()
        self.lane(run_dir, "f", "--title", "")
        code, text = self.problems(run_dir)
        self.assertEqual(code, 1)
        self.assertIn("f has PR #11 but no title", text)

    def test_check_flags_waiting_on_the_ticket_key_instead_of_the_parent_pr(self):
        run_dir = self.chain()
        self.lane(run_dir, "f", "--step", "11", "--status", "wait", "--awaiting", "-", "--assignee", "waiting on PROJ-1",
                  "--next", "waiting on PROJ-1")
        code, text = self.problems(run_dir)
        self.assertEqual(code, 1)
        self.assertIn("f assignee says 'waiting on PROJ-1', its parent is #10", text)
        self.assertIn("f next says 'waiting on PROJ-1', its parent is #10", text)
        self.lane(run_dir, "f", "--assignee", "waiting on #10", "--next", "waiting on #10")
        self.assertEqual(self.cli("check", run_dir).stdout.strip(), "ok")

    def test_check_flags_waiting_on_with_no_parent_lane(self):
        run_dir = self.chain()
        self.lane(run_dir, "e", "--assignee", "waiting on #3")
        self.assertIn("e assignee says 'waiting on #3' but it has no parent lane", self.problems(run_dir)[1])

    def test_problems_never_block_a_write_or_the_feed(self):
        run_dir = self.chain()
        self.lane(run_dir, "f", "--step", "11")
        self.lane(run_dir, "f", "--awaiting", "review")
        self.assertEqual(self.problems(run_dir)[0], 1)
        item = json.loads(self.cli("publish", "--dry-run").stdout)["items"][0]
        self.assertEqual(item["run"], "CH")
        self.assertNotEqual(item["state"], "failed")
        self.assertEqual(len(item["lanes"]), 3)


class TestStalled(InboxCase):
    """A lane at run/fix (or red CI at wait) with no live owner is stalled: no agent heartbeat or lane write inside the threshold."""

    def setUp(self):
        super().setUp()
        self.run_dir = self.init_run("R1")

    def age(self, lane_id, minutes, field="last_activity", run_dir=None):
        run_dir = run_dir or self.run_dir
        status = self.status(run_dir)
        lane = next(item for item in status["lanes"] if item["id"] == lane_id)
        lane[field] = (datetime.now(timezone.utc) - timedelta(minutes=minutes)).strftime("%Y-%m-%dT%H:%M:%SZ")
        if field == "last_activity":
            lane["updated_at"] = lane[field]
        with open(os.path.join(run_dir, "status.json"), "w") as handle:
            json.dump(status, handle)

    def stalled(self, *arguments, env=None, check=True):
        return self.cli("stalled", *arguments, env=env, check=check)

    def stalled_ids(self, *arguments, env=None):
        return [item["lane"] for item in json.loads(self.stalled(*arguments, env=env).stdout)]

    def fix_lane(self, lane_id="Solo-1", minutes=30, ci="red"):
        self.lane(self.run_dir, lane_id, "--step", "12", "--status", "fix", "--ci", ci, "--ci-failed", "1")
        self.age(lane_id, minutes)

    def test_fix_lane_with_no_activity_past_the_threshold_is_listed_with_details(self):
        self.fix_lane(minutes=30)
        (item,) = json.loads(self.stalled(self.run_dir).stdout)
        self.assertEqual((item["run"], item["lane"], item["status"], item["step"], item["assignee"]),
                         ("R1", "Solo-1", "fix", 12, "stream-planner"))
        self.assertEqual(item["run_dir"], self.run_dir)
        self.assertGreaterEqual(item["quiet_minutes"], 29)
        self.assertRegex(item["stalled_since"], r"^\d{4}-\d\d-\d\dT\d\d:\d\d:\d\dZ$")
        self.assertIsNone(item["agent_session"])

    def test_a_fresh_lane_is_not_stalled(self):
        self.fix_lane(minutes=5)
        self.assertEqual(self.stalled_ids(self.run_dir), [])

    def test_threshold_is_configurable_by_flag_and_env_and_zero_means_at_once(self):
        self.fix_lane(minutes=5)
        self.assertEqual(self.stalled_ids(self.run_dir, "--minutes", "3"), ["Solo-1"])
        self.assertEqual(self.stalled_ids(self.run_dir, env={"STREAM_STALL_MINUTES": "3"}), ["Solo-1"])
        self.assertEqual(self.stalled_ids(self.run_dir, "--minutes", "0"), ["Solo-1"])
        self.fix_lane("Solo-2", minutes=20)
        self.assertEqual(self.stalled_ids(self.run_dir, env={"STREAM_STALL_MINUTES": "60"}), [])
        self.assertEqual(self.stalled_ids(self.run_dir, "--minutes", "60", env={"STREAM_STALL_MINUTES": "3"}), [])

    def test_env_threshold_zero_means_at_once(self):
        self.fix_lane(minutes=0.5)
        self.assertEqual(self.stalled_ids(self.run_dir, env={"STREAM_STALL_MINUTES": "0"}), ["Solo-1"])

    def test_a_bad_env_threshold_falls_back_to_fifteen(self):
        self.fix_lane(minutes=20)
        self.assertEqual(self.stalled_ids(self.run_dir, env={"STREAM_STALL_MINUTES": "soon"}), ["Solo-1"])
        self.fix_lane("Solo-2", minutes=10)
        self.assertNotIn("Solo-2", self.stalled_ids(self.run_dir, env={"STREAM_STALL_MINUTES": "-4"}))

    def test_run_status_lane_counts_too(self):
        self.lane(self.run_dir, "A", "--step", "6", "--status", "run")
        self.age("A", 40)
        self.assertEqual(self.stalled_ids(self.run_dir), ["A"])

    def test_agent_heartbeat_keeps_a_quiet_lane_alive(self):
        self.fix_lane(minutes=60)
        self.age("Solo-1", 60, "agent_heartbeat_at")
        self.assertEqual(self.stalled_ids(self.run_dir), ["Solo-1"])
        self.lane(self.run_dir, "Solo-1", "--agent-heartbeat")
        self.assertEqual(self.stalled_ids(self.run_dir), [])
        self.assertRegex(self.lane_of(self.run_dir, "Solo-1")["agent_heartbeat_at"], r"^\d{4}-")

    def test_a_fresh_heartbeat_alone_is_enough_and_a_poller_heartbeat_counts(self):
        self.fix_lane(minutes=60)
        status = self.status(self.run_dir)
        status["lanes"][0]["agent_heartbeat_at"] = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
        with open(os.path.join(self.run_dir, "status.json"), "w") as handle:
            json.dump(status, handle)
        self.assertEqual(self.stalled_ids(self.run_dir), [])
        self.age("Solo-1", 60)
        self.age("Solo-1", 60, "agent_heartbeat_at")
        self.assertEqual(self.stalled_ids(self.run_dir), ["Solo-1"])
        self.lane(self.run_dir, "Solo-1", "--agent-heartbeat", env={"STREAM_ORCH_PID": "keep"})
        self.assertEqual(self.stalled_ids(self.run_dir), [])
        beat = datetime.strptime(self.lane_of(self.run_dir, "Solo-1")["agent_heartbeat_at"],
                                 "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=timezone.utc)
        self.assertLess((datetime.now(timezone.utc) - beat).total_seconds(), 60)

    def test_an_old_heartbeat_does_not_hide_a_dead_agent(self):
        self.fix_lane(minutes=60)
        self.lane(self.run_dir, "Solo-1", "--agent-session", "ses_1")
        self.age("Solo-1", 60)
        self.age("Solo-1", 45, "agent_heartbeat_at")
        (item,) = json.loads(self.stalled(self.run_dir).stdout)
        self.assertEqual(item["agent_session"], "ses_1")
        self.assertGreaterEqual(item["quiet_minutes"], 44)

    def test_agent_session_is_set_and_cleared_and_dispatch_starts_the_clock(self):
        self.fix_lane(minutes=60)
        self.lane(self.run_dir, "Solo-1", "--agent-session", "ses_9")
        self.assertEqual(self.lane_of(self.run_dir, "Solo-1")["agent_session"], "ses_9")
        self.assertEqual(self.stalled_ids(self.run_dir), [])
        self.lane(self.run_dir, "Solo-1", "--agent-session", "-")
        self.assertIsNone(self.lane_of(self.run_dir, "Solo-1")["agent_session"])
        self.assertEqual(self.feed_lane("R1", "Solo-1")["stalled"], False)

    def test_orchestrator_writes_reset_the_clock_but_poller_writes_do_not(self):
        self.fix_lane(minutes=60)
        self.lane(self.run_dir, "Solo-1", "--ci", "red", env={"STREAM_ORCH_PID": "keep"})
        self.assertEqual(self.stalled_ids(self.run_dir), ["Solo-1"])
        self.lane(self.run_dir, "Solo-1", "--note", "dispatched coder")
        self.assertEqual(self.stalled_ids(self.run_dir), [])

    def test_legacy_lane_without_last_activity_keeps_its_own_clock_through_a_poller_write(self):
        self.fix_lane(minutes=60)
        status = self.status(self.run_dir)
        del status["lanes"][0]["last_activity"]
        with open(os.path.join(self.run_dir, "status.json"), "w") as handle:
            json.dump(status, handle)
        self.assertEqual(self.stalled_ids(self.run_dir), ["Solo-1"])
        self.lane(self.run_dir, "Solo-1", "--ci", "red", env={"STREAM_ORCH_PID": "keep"})
        self.assertEqual(self.stalled_ids(self.run_dir), ["Solo-1"])

    def test_live_watcher_keeps_a_run_lane_alive_but_not_a_fix_lane(self):
        watcher = subprocess.Popen(["sleep", "120"])
        self.addCleanup(watcher.wait)
        self.addCleanup(watcher.kill)
        self.lane(self.run_dir, "A", "--step", "6", "--status", "run", "--watcher-pid", str(watcher.pid))
        self.age("A", 60)
        self.assertEqual(self.stalled_ids(self.run_dir), [])
        self.lane(self.run_dir, "A", "--status", "fix", "--watcher-pid", str(watcher.pid))
        self.age("A", 60)
        self.assertEqual(self.stalled_ids(self.run_dir), ["A"])
        self.lane(self.run_dir, "A", "--status", "run", "--watcher-pid", "-")
        self.age("A", 60)
        self.assertEqual(self.stalled_ids(self.run_dir), ["A"])

    def test_lanes_that_wait_on_someone_else_are_never_stalled(self):
        self.lane(self.run_dir, "Y", "--step", "14", "--status", "wait")
        self.lane(self.run_dir, "T", "--step", "15", "--status", "wait", "--ci", "red")
        self.lane(self.run_dir, "C", "--step", "11", "--status", "run", "--ci", "pending")
        self.lane(self.run_dir, "P", "--step", "6", "--status", "run")
        self.lane(self.run_dir, "K", "--step", "6", "--status", "run", "--parent", "P")
        self.lane(self.run_dir, "K", "--step", "11", "--status", "wait", "--ci", "red")
        self.lane(self.run_dir, "G", "--step", "7", "--status", "run", "--awaiting", "answer")
        self.lane(self.run_dir, "D", "--step", "16", "--status", "done")
        self.lane(self.run_dir, "S", "--step", "6", "--status", "skip")
        for lane_id in ("Y", "T", "C", "P", "K", "G", "D", "S"):
            self.age(lane_id, 600)
        self.assertEqual(self.stalled_ids(self.run_dir), ["P"])

    def test_wait_with_red_ci_and_no_owner_is_stalled_but_green_or_pending_is_not(self):
        self.lane(self.run_dir, "R", "--step", "11", "--status", "wait", "--ci", "red", "--ci-failed", "2")
        self.lane(self.run_dir, "G", "--step", "11", "--status", "wait", "--ci", "green")
        self.lane(self.run_dir, "P", "--step", "11", "--status", "wait", "--ci", "pending")
        for lane_id in ("R", "G", "P"):
            self.age(lane_id, 90)
        self.assertEqual(self.stalled_ids(self.run_dir), ["R"])

    def test_ci_that_finished_green_at_a_run_lane_is_stalled(self):
        self.lane(self.run_dir, "C", "--step", "11", "--status", "run", "--ci", "green")
        self.age("C", 40)
        self.assertEqual(self.stalled_ids(self.run_dir), ["C"])

    def test_all_covers_registered_runs_and_skips_finished_ones(self):
        self.fix_lane()
        other = self.init_run("R2")
        self.lane(other, "B", "--step", "6", "--status", "run")
        self.age("B", 50, run_dir=other)
        done = self.init_run("R3")
        self.lane(done, "Z", "--step", "16", "--status", "done")
        found = json.loads(self.stalled("--all").stdout)
        self.assertEqual(sorted((item["run"], item["lane"]) for item in found), [("R1", "Solo-1"), ("R2", "B")])

    def test_negative_minutes_is_refused(self):
        self.assertEqual(self.stalled(self.run_dir, "--minutes", "-1", check=False).returncode, 2)

    def test_needs_a_run_dir_or_all(self):
        self.assertEqual(self.stalled(check=False).returncode, 2)
        self.assertEqual(self.stalled(self.run_dir, "--all", check=False).returncode, 2)

    def test_ack_resets_the_clock_logs_an_event_and_refuses_unknown_lanes(self):
        self.fix_lane(minutes=60)
        self.stalled(self.run_dir, "--ack", "Solo-1")
        self.assertEqual(self.stalled_ids(self.run_dir), [])
        with open(os.path.join(self.run_dir, "events.log")) as handle:
            self.assertRegex(handle.read(), r"Solo-1 stall acked")
        bad = self.stalled(self.run_dir, "--ack", "Nope", check=False)
        self.assertEqual(bad.returncode, 2)

    def test_ack_goes_stale_again_after_the_threshold(self):
        self.fix_lane(minutes=60)
        self.stalled(self.run_dir, "--ack", "Solo-1")
        self.age("Solo-1", 20)
        self.assertEqual(self.stalled_ids(self.run_dir), ["Solo-1"])

    def test_ack_works_when_the_poller_keeps_writing_and_does_not_touch_other_lanes(self):
        self.fix_lane(minutes=60)
        self.fix_lane("Solo-2", minutes=60)
        self.stalled(self.run_dir, "--ack", "Solo-1", env={"STREAM_ORCH_PID": "keep"})
        self.assertEqual(self.stalled_ids(self.run_dir), ["Solo-2"])

    def test_wait_returns_at_once_when_a_lane_is_already_stalled(self):
        self.fix_lane()
        started = time.monotonic()
        result = self.stalled(self.run_dir, "--wait", "--interval", "1", "--max", "30")
        self.assertLess(time.monotonic() - started, 10)
        self.assertEqual([item["lane"] for item in json.loads(result.stdout)], ["Solo-1"])

    def test_wait_times_out_with_exit_three_and_prints_nothing(self):
        self.fix_lane(minutes=1)
        result = self.stalled(self.run_dir, "--wait", "--interval", "0.2", "--max", "1", check=False)
        self.assertEqual((result.returncode, result.stdout), (3, ""))

    def test_wait_wakes_when_a_lane_goes_stale_while_it_blocks(self):
        self.fix_lane(minutes=1)
        process = subprocess.Popen([sys.executable, SCRIPT, "stalled", self.run_dir, "--wait", "--interval", "0.2",
                                    "--max", "60"], env=self.env, cwd=self.repo, stdout=subprocess.PIPE, text=True)
        self.addCleanup(process.kill)
        time.sleep(1.0)
        self.assertIsNone(process.poll())
        self.age("Solo-1", 40)
        out, _ = process.communicate(timeout=20)
        self.assertEqual(process.returncode, 0)
        self.assertEqual([item["lane"] for item in json.loads(out)], ["Solo-1"])

    def test_wait_all_sees_a_run_created_after_it_started(self):
        process = subprocess.Popen([sys.executable, SCRIPT, "stalled", "--all", "--wait", "--interval", "0.2",
                                    "--max", "60"], env=self.env, cwd=self.repo, stdout=subprocess.PIPE, text=True)
        self.addCleanup(process.kill)
        time.sleep(0.6)
        other = self.init_run("R9")
        self.lane(other, "N", "--step", "6", "--status", "run")
        self.age("N", 40, run_dir=other)
        out, _ = process.communicate(timeout=20)
        self.assertEqual([(item["run"], item["lane"]) for item in json.loads(out)], [("R9", "N")])

    def test_wait_ends_when_terminated(self):
        self.fix_lane(minutes=1)
        process = subprocess.Popen([sys.executable, SCRIPT, "stalled", self.run_dir, "--wait", "--interval", "0.2"],
                                   env=self.env, cwd=self.repo, stdout=subprocess.PIPE, text=True)
        time.sleep(0.6)
        process.terminate()
        process.communicate(timeout=10)
        self.assertNotEqual(process.returncode, 0)

    def test_feed_marks_stalled_lanes_with_the_moment_they_stalled(self):
        self.fix_lane(minutes=30)
        self.lane(self.run_dir, "Fine", "--step", "6", "--status", "run")
        stalled = self.feed_lane("R1", "Solo-1")
        self.assertIs(stalled["stalled"], True)
        moment = datetime.strptime(stalled["stalled_since"], "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=timezone.utc)
        expected = datetime.now(timezone.utc) - timedelta(minutes=15)
        self.assertLess(abs((moment - expected).total_seconds()), 90)
        fine = self.feed_lane("R1", "Fine")
        self.assertEqual((fine["stalled"], fine["stalled_since"]), (False, None))

    def test_feed_follows_the_env_threshold_and_clears_after_an_ack(self):
        self.fix_lane(minutes=30)
        self.assertIs(self.feed_lane("R1", "Solo-1")["stalled"], True)
        self.stalled(self.run_dir, "--ack", "Solo-1")
        self.assertIs(self.feed_lane("R1", "Solo-1")["stalled"], False)

    def test_check_flags_a_fix_lane_without_an_agent_session_past_the_threshold(self):
        self.fix_lane(minutes=30)
        result = self.cli("check", self.run_dir, check=False)
        self.assertEqual(result.returncode, 1)
        self.assertIn("Solo-1 is in fix with no agent_session and quiet for", result.stderr)
        self.lane(self.run_dir, "Solo-1", "--agent-session", "ses_2")
        self.assertEqual(self.cli("check", self.run_dir).stdout.strip(), "ok")
        self.age("Solo-1", 60)
        self.assertEqual(self.cli("check", self.run_dir).stdout.strip(), "ok")
        self.assertEqual(self.stalled_ids(self.run_dir), ["Solo-1"])

    def test_check_is_quiet_for_a_fresh_fix_lane_and_for_other_statuses(self):
        self.fix_lane(minutes=2)
        self.lane(self.run_dir, "A", "--step", "6", "--status", "run")
        self.age("A", 90)
        self.assertEqual(self.cli("check", self.run_dir).stdout.strip(), "ok")

    def test_check_threshold_follows_env(self):
        self.fix_lane(minutes=5)
        result = self.cli("check", self.run_dir, env={"STREAM_STALL_MINUTES": "3"}, check=False)
        self.assertEqual(result.returncode, 1)

    def test_check_rejects_bad_agent_fields(self):
        self.fix_lane(minutes=1)
        status = self.status(self.run_dir)
        status["lanes"][0]["agent_session"] = 5
        status["lanes"][0]["agent_heartbeat_at"] = ["x"]
        with open(os.path.join(self.run_dir, "status.json"), "w") as handle:
            json.dump(status, handle)
        text = self.cli("check", self.run_dir, check=False).stderr
        self.assertIn("agent_session must be a string or null", text)
        self.assertIn("agent_heartbeat_at must be a string or null", text)


class TestRunStateAndApprovals(InboxCase):
    """A run whose lanes all wait on a person, a team, a parent or CI is waiting, not running; a lane that is approved, green,
    mergeable and on the head you reviewed is ready to land, and `approvals --wait` says so once."""

    HEAD = "0123456789abcdef"

    def setUp(self):
        super().setUp()
        self.run_dir = self.init_run("R1")

    def run_state(self, run="R1"):
        return next(item for item in self.feed()["items"] if item["run"] == run)["state"]

    def ready_lane(self, lane_id="A", **overrides):
        arguments = ["--pr", "501", "--step", "15", "--status", "wait", "--ci", "green", "--approved", "yes",
                     "--mergeable", "yes", "--pubhead", self.HEAD, "--reviewed", "yes", "--reviewed-head", self.HEAD]
        self.lane(self.run_dir, lane_id, *arguments)

    def approvals(self, *arguments, check=True):
        return self.cli("approvals", *arguments, check=check)

    def approval_ids(self, *arguments):
        return [item["lane"] for item in json.loads(self.approvals(*arguments).stdout)]

    # -- run state
    def test_lanes_that_only_wait_make_the_run_waiting_on_team_not_running(self):
        self.lane(self.run_dir, "A", "--step", "15", "--status", "wait")
        self.lane(self.run_dir, "B", "--step", "15", "--status", "wait")
        self.assertEqual(self.status(self.run_dir)["state"], "waiting_on_team")
        self.assertEqual(self.run_state(), "waiting_on_team")

    def test_ci_pending_counts_as_waiting_but_a_working_agent_does_not(self):
        self.lane(self.run_dir, "A", "--step", "11", "--status", "run", "--ci", "pending")
        self.assertEqual(self.run_state(), "waiting_on_team")
        self.lane(self.run_dir, "B", "--step", "6", "--status", "run")
        self.assertEqual(self.run_state(), "running")

    def test_a_red_lane_with_nobody_on_it_is_not_waiting(self):
        self.lane(self.run_dir, "A", "--step", "11", "--status", "wait", "--ci", "red")
        self.assertEqual(self.run_state(), "running")

    def test_a_child_waiting_on_a_running_parent_keeps_the_run_running(self):
        self.lane(self.run_dir, "P", "--step", "6", "--status", "run")
        self.lane(self.run_dir, "K", "--step", "6", "--parent", "P")
        self.lane(self.run_dir, "K", "--step", "11", "--status", "wait")
        self.assertEqual(self.run_state(), "running")

    def test_a_gate_for_you_wins_and_finished_lanes_do_not_count(self):
        self.lane(self.run_dir, "A", "--step", "15", "--status", "wait")
        self.lane(self.run_dir, "B", "--step", "14", "--status", "wait")
        self.assertEqual(self.run_state(), "waiting_on_you")
        self.lane(self.run_dir, "B", "--step", "16", "--status", "done")
        self.assertEqual(self.run_state(), "waiting_on_team")
        self.lane(self.run_dir, "A", "--step", "16", "--status", "done")
        self.assertEqual(self.run_state(), "done")

    def test_the_feed_corrects_a_stored_running_state_without_a_write(self):
        self.lane(self.run_dir, "A", "--step", "15", "--status", "wait")
        status = self.status(self.run_dir)
        status["state"] = "running"
        with open(os.path.join(self.run_dir, "status.json"), "w") as handle:
            json.dump(status, handle)
        self.assertEqual(self.run_state(), "waiting_on_team")
        self.assertEqual(self.cli("check", self.run_dir).stdout.strip(), "ok")

    def test_an_untracked_orchestrator_is_unknown_not_dead(self):
        self.lane(self.run_dir, "A", "--step", "15", "--status", "wait", env={"STREAM_ORCH_PID": "none"})
        item = next(item for item in self.feed()["items"] if item["run"] == "R1")
        self.assertEqual(self.status(self.run_dir)["orchestrator"]["pid"], -1)
        self.assertIsNone(item["orchestrator_alive"])
        self.assertEqual(item["state"], "waiting_on_team")

    # -- ready to land
    def test_ready_needs_every_condition(self):
        self.ready_lane()
        self.assertIs(self.feed_lane("R1", "A")["ready_to_land"], True)
        self.assertIs(self.lane_of(self.run_dir, "A")["ready_to_land"], True)
        for arguments, name in ((("--approved", "no"), "approved"), (("--mergeable", "no"), "mergeable"),
                                (("--ci", "pending"), "ci green"), (("--ci", "red"), "ci green")):
            self.ready_lane()
            self.lane(self.run_dir, "A", *arguments)
            self.assertIs(self.feed_lane("R1", "A")["ready_to_land"], False, name)

    def test_a_moved_head_or_an_unreviewed_lane_is_not_ready(self):
        self.ready_lane()
        self.lane(self.run_dir, "A", "--pubhead", "ffffffffffff")
        self.assertIs(self.feed_lane("R1", "A")["ready_to_land"], False)
        self.assertIs(self.feed_lane("R1", "A")["reviewed"], False)
        self.ready_lane("B")
        self.lane(self.run_dir, "B", "--reviewed", "no")
        self.assertIs(self.feed_lane("R1", "B")["ready_to_land"], False)

    def test_an_unknown_head_is_never_ready(self):
        self.lane(self.run_dir, "A", "--step", "15", "--status", "wait", "--ci", "green", "--approved", "yes",
                  "--mergeable", "yes", "--reviewed", "yes")
        self.assertIs(self.feed_lane("R1", "A")["ready_to_land"], False)

    def test_a_landed_or_dropped_lane_is_not_ready(self):
        self.ready_lane()
        self.lane(self.run_dir, "A", "--step", "16", "--status", "done")
        self.assertIs(self.feed_lane("R1", "A")["ready_to_land"], False)
        self.ready_lane("B")
        self.lane(self.run_dir, "B", "--status", "skip")
        self.assertIs(self.feed_lane("R1", "B")["ready_to_land"], False)

    # -- a stacked PR waits for its parent
    def stacked(self, parent_landed=False):
        self.lane(self.run_dir, "P", "--pr", "500", "--step", "15", "--status", "wait", "--ci", "green")
        if parent_landed:
            self.lane(self.run_dir, "P", "--landed", "yes")
        self.ready_lane("K")
        self.lane(self.run_dir, "K", "--parent", "P")

    def test_a_child_is_not_ready_while_its_parent_has_not_landed(self):
        self.stacked()
        self.assertIs(self.feed_lane("R1", "K")["approved"], True)
        self.assertIs(self.feed_lane("R1", "K")["ready_to_land"], False)
        self.assertIs(self.lane_of(self.run_dir, "K")["ready_to_land"], False)
        self.assertEqual(self.approval_ids(self.run_dir), [])
        self.assertEqual(self.approval_ids("--all"), [])

    def test_a_blocked_child_says_what_it_waits_for_and_not_to_land(self):
        self.stacked()
        self.assertEqual(self.lane_of(self.run_dir, "K")["next"], "blocked #500")
        self.assertEqual(self.feed_lane("R1", "K")["next"], "blocked #500")
        self.lane(self.run_dir, "P", "--landed", "yes")
        self.assertEqual(self.lane_of(self.run_dir, "K")["next"], "/stream land 501")

    def test_a_child_is_ready_once_its_parent_landed(self):
        self.stacked(parent_landed=True)
        self.assertIs(self.feed_lane("R1", "K")["ready_to_land"], True)
        self.assertEqual(self.approval_ids(self.run_dir), ["K"])

    def test_a_grandchild_waits_for_every_ancestor(self):
        self.lane(self.run_dir, "G", "--pr", "499", "--step", "15", "--status", "wait")
        self.lane(self.run_dir, "P", "--pr", "500", "--step", "15", "--status", "wait", "--parent", "G")
        self.lane(self.run_dir, "P", "--landed", "yes")
        self.ready_lane("K")
        self.lane(self.run_dir, "K", "--parent", "P")
        self.assertIs(self.feed_lane("R1", "K")["ready_to_land"], False)
        self.lane(self.run_dir, "G", "--landed", "yes")
        self.assertIs(self.feed_lane("R1", "K")["ready_to_land"], True)

    def test_a_lane_without_a_parent_is_trunk_based_and_ready(self):
        self.ready_lane("K")
        self.assertIs(self.feed_lane("R1", "K")["ready_to_land"], True)

    def test_acking_a_blocked_child_acks_nothing(self):
        self.stacked()
        self.lane(self.run_dir, "K", "--reviewed", "yes")
        self.approvals(self.run_dir, "--ack", "K")
        self.assertIsNone(self.lane_of(self.run_dir, "K")["ready_acked"])

    def test_feed_carries_approved_and_mergeable(self):
        self.ready_lane()
        lane = self.feed_lane("R1", "A")
        self.assertIs(lane["approved"], True)
        self.assertIs(lane["mergeable"], True)

    def test_check_rejects_bad_new_fields(self):
        self.ready_lane()
        status = self.status(self.run_dir)
        status["lanes"][0]["mergeable"] = "yes"
        status["lanes"][0]["ready_acked"] = 4
        with open(os.path.join(self.run_dir, "status.json"), "w") as handle:
            json.dump(status, handle)
        text = self.cli("check", self.run_dir, check=False).stderr
        self.assertIn("mergeable must be a boolean", text)
        self.assertIn("ready_acked must be a string or null", text)

    # -- approvals command
    def test_approvals_lists_ready_lanes_with_details(self):
        self.ready_lane()
        self.lane(self.run_dir, "B", "--step", "15", "--status", "wait", "--approved", "yes")
        (item,) = json.loads(self.approvals(self.run_dir).stdout)
        self.assertEqual((item["run"], item["lane"], item["pr"], item["head"]), ("R1", "A", 501, self.HEAD))
        self.assertEqual(item["run_dir"], self.run_dir)
        self.assertEqual(self.approval_ids("--all"), ["A"])

    def test_wait_exits_with_the_lane_when_one_becomes_ready(self):
        self.lane(self.run_dir, "A", "--step", "15", "--status", "wait", "--ci", "green", "--pubhead", self.HEAD,
                  "--reviewed", "yes")
        waiter = subprocess.Popen([sys.executable, SCRIPT, "approvals", "--all", "--wait", "--interval", "0.1", "--max", "30"],
                                  env=self.env, cwd=self.repo, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
        self.addCleanup(waiter.kill)
        self.addCleanup(waiter.wait)
        time.sleep(0.5)
        self.assertIsNone(waiter.poll())
        self.lane(self.run_dir, "A", "--approved", "yes", "--mergeable", "yes")
        out, _ = waiter.communicate(timeout=20)
        self.assertEqual(waiter.returncode, 0)
        self.assertEqual([item["lane"] for item in json.loads(out)], ["A"])

    def test_wait_times_out_with_exit_3_and_prints_nothing(self):
        result = self.approvals("--all", "--wait", "--interval", "0.1", "--max", "0.4", check=False)
        self.assertEqual((result.returncode, result.stdout), (3, ""))

    def test_ack_silences_the_lane_until_it_stops_being_ready_or_its_head_moves(self):
        self.ready_lane()
        self.approvals(self.run_dir, "--ack", "A")
        self.assertEqual(self.approval_ids(self.run_dir), [])
        with open(os.path.join(self.run_dir, "events.log")) as handle:
            self.assertIn("A ready to land acked", handle.read())
        self.lane(self.run_dir, "A", "--mergeable", "no")
        self.assertIsNone(self.lane_of(self.run_dir, "A")["ready_acked"])
        self.lane(self.run_dir, "A", "--mergeable", "yes")
        self.assertEqual(self.approval_ids(self.run_dir), ["A"])
        self.approvals(self.run_dir, "--ack", "A")
        self.lane(self.run_dir, "A", "--pubhead", "bbbbbbbbbbbb", "--reviewed", "yes", "--reviewed-head", "bbbbbbbbbbbb")
        self.assertEqual(self.approval_ids(self.run_dir), ["A"])

    def test_ack_needs_a_run_and_a_known_lane_and_all_needs_no_run(self):
        self.assertEqual(self.approvals("--all", "--ack", "A", check=False).returncode, 2)
        self.assertEqual(self.approvals(self.run_dir, "--ack", "nope", check=False).returncode, 2)
        self.assertEqual(self.approvals(check=False).returncode, 2)
        self.assertEqual(self.approvals(self.run_dir, "--all", check=False).returncode, 2)

    def edit_lane(self, lane_id, **fields):
        status = self.status(self.run_dir)
        next(lane for lane in status["lanes"] if lane["id"] == lane_id).update(fields)
        with open(os.path.join(self.run_dir, "status.json"), "w") as handle:
            json.dump(status, handle)

    def test_a_run_with_no_lanes_is_running(self):
        self.assertEqual(self.run_state(), "running")

    def test_a_waiting_run_still_reports_its_orchestrator(self):
        self.lane(self.run_dir, "A", "--step", "15", "--status", "wait")
        item = next(item for item in self.feed()["items"] if item["run"] == "R1")
        self.assertEqual(item["state"], "waiting_on_team")
        self.assertIsNotNone(item["orchestrator_alive"])

    def test_each_condition_alone_blocks_ready_whatever_the_cli_does_around_it(self):
        self.ready_lane()
        for fields, name in (({"reviewed": False}, "not reviewed"), ({"pubhead": "ffffffffffffffff"}, "head moved"),
                             ({"pubhead": None}, "pr head unknown"), ({"reviewed_head": None}, "reviewed head unknown"),
                             ({"landed": True}, "landed flag"), ({"mergeable": False}, "not mergeable"), ({"approved": False}, "not approved")):
            self.ready_lane()
            self.edit_lane("A", **fields)
            self.assertIs(self.feed_lane("R1", "A")["ready_to_land"], False, name)
            self.assertEqual(self.approval_ids(self.run_dir), [], name)

    def test_a_lane_nobody_called_mergeable_is_not(self):
        self.lane(self.run_dir, "A", "--step", "15", "--status", "wait", "--approved", "yes")
        self.assertIs(self.lane_of(self.run_dir, "A")["mergeable"], False)
        self.assertIs(self.feed_lane("R1", "A")["mergeable"], False)
        self.assertIs(self.feed_lane("R1", "A")["approved"], True)

    def test_a_run_written_before_approvals_reads_as_not_mergeable(self):
        self.lane(self.run_dir, "A", "--step", "15", "--status", "wait", "--approved", "yes")
        status = self.status(self.run_dir)
        for lane in status["lanes"]:
            for key in ("mergeable", "ready_to_land", "ready_acked"):
                lane.pop(key, None)
        with open(os.path.join(self.run_dir, "status.json"), "w") as handle:
            json.dump(status, handle)
        self.lane(self.run_dir, "A", "--note", "x")
        self.assertIs(self.lane_of(self.run_dir, "A")["mergeable"], False)
        self.assertIs(self.feed_lane("R1", "A")["ready_to_land"], False)

    def test_approvals_list_only_what_is_ready_even_when_approved_and_reviewed(self):
        self.lane(self.run_dir, "B", "--pr", "502", "--step", "15", "--status", "wait", "--approved", "yes", "--ci", "green",
                  "--pubhead", self.HEAD, "--reviewed", "yes", "--reviewed-head", self.HEAD)
        self.assertEqual(self.approval_ids(self.run_dir), [])

    def test_acking_a_lane_that_is_not_ready_stores_nothing(self):
        self.lane(self.run_dir, "B", "--pr", "502", "--step", "15", "--status", "wait", "--approved", "yes",
                  "--pubhead", self.HEAD, "--reviewed", "yes", "--reviewed-head", self.HEAD)
        self.approvals(self.run_dir, "--ack", "B")
        self.assertIsNone(self.lane_of(self.run_dir, "B")["ready_acked"])

    def test_a_poller_write_keeps_the_ack(self):
        self.ready_lane()
        self.approvals(self.run_dir, "--ack", "A")
        self.lane(self.run_dir, "A", "--note", "x", env={"STREAM_ORCH_PID": "keep"})
        self.assertEqual(self.approval_ids(self.run_dir), [])


class TestLanding(InboxCase):
    """`landing`: the merge queue has the PR (the poller's merge request worked and GitHub shows it queued; the producer decides
    that and writes --landing yes). The ledger carries it through the feed, and a landing lane is never ready to land again."""

    HEAD = "0123456789abcdef"

    def setUp(self):
        super().setUp()
        self.run_dir = self.init_run("R1")

    def ready_lane(self, lane_id="A"):
        self.lane(self.run_dir, lane_id, "--pr", "501", "--title", "T", "--pr-url", "https://github.com/o/r/pull/501",
                  "--step", "15", "--status", "wait", "--ci", "green", "--approved", "yes",
                  "--mergeable", "yes", "--pubhead", self.HEAD, "--reviewed", "yes", "--reviewed-head", self.HEAD)

    def approval_ids(self, *arguments):
        return [item["lane"] for item in json.loads(self.cli("approvals", *arguments).stdout)]

    def edit_lane(self, lane_id, **fields):
        status = self.status(self.run_dir)
        next(lane for lane in status["lanes"] if lane["id"] == lane_id).update(fields)
        with open(os.path.join(self.run_dir, "status.json"), "w") as handle:
            json.dump(status, handle)

    def landing_lane(self, lane_id="A", *extra):
        self.ready_lane(lane_id)
        self.lane(self.run_dir, lane_id, "--landing", "yes", "--landing-source", "merge-queue", *extra)

    def test_a_lane_is_not_landing_until_told(self):
        self.ready_lane()
        for lane in (self.lane_of(self.run_dir, "A"), self.feed_lane("R1", "A")):
            self.assertIs(lane["landing"], False)
        self.assertIsNone(self.feed_lane("R1", "A")["landing_since"])
        self.assertIsNone(self.feed_lane("R1", "A")["landing_source"])
        self.assertIs(self.feed_lane("R1", "A")["ready_to_land"], True)

    def test_landing_reaches_the_feed_with_since_and_source(self):
        self.landing_lane("A", "--landing-since", "2026-11-25T09:36:24Z")
        lane = self.feed_lane("R1", "A")
        self.assertIs(lane["landing"], True)
        self.assertEqual((lane["landing_since"], lane["landing_source"]), ("2026-11-25T09:36:24Z", "merge-queue"))
        self.assertEqual(self.cli("check", self.run_dir).stdout.strip(), "ok")

    def test_since_defaults_to_now_and_is_kept_by_a_later_confirmation(self):
        self.landing_lane()
        first = self.lane_of(self.run_dir, "A")["landing_since"]
        self.assertRegex(first, r"^\d{4}-\d\d-\d\dT\d\d:\d\d:\d\dZ$")
        self.edit_lane("A", landing_since="2026-11-25T09:00:00Z", landing_seen="2026-11-25T09:00:00Z")
        self.lane(self.run_dir, "A", "--landing", "yes")
        lane = self.lane_of(self.run_dir, "A")
        self.assertEqual((lane["landing_since"], lane["landing_source"]), ("2026-11-25T09:00:00Z", "merge-queue"))
        self.assertNotEqual(lane["landing_seen"], "2026-11-25T09:00:00Z")   # the confirmation clock moved

    def test_a_landing_lane_is_not_ready_to_land_and_the_approvals_watcher_stays_quiet(self):
        self.ready_lane()
        self.assertEqual(self.approval_ids(self.run_dir), ["A"])
        self.lane(self.run_dir, "A", "--landing", "yes")
        self.assertIs(self.feed_lane("R1", "A")["ready_to_land"], False)
        self.assertIs(self.lane_of(self.run_dir, "A")["ready_to_land"], False)
        self.assertEqual(self.approval_ids(self.run_dir), [])
        self.assertEqual(self.approval_ids("--all"), [])
        self.assertIs(self.feed_lane("R1", "A")["approved"], True)   # still approved, still on the board

    def test_a_landing_lane_stays_in_the_feed_and_says_landing_not_land_it(self):
        self.ready_lane()
        self.assertEqual(self.lane_of(self.run_dir, "A")["next"], "/stream land 501")
        self.lane(self.run_dir, "A", "--landing", "yes")
        self.assertEqual(self.feed_lane("R1", "A")["next"], "landing")
        self.assertEqual([item["id"] for item in next(i for i in self.feed()["items"] if i["run"] == "R1")["lanes"]], ["A"])
        self.lane(self.run_dir, "A", "--landing", "no")
        self.assertEqual(self.feed_lane("R1", "A")["next"], "/stream land 501")

    def test_a_landing_lane_never_reads_ci_running_whatever_step_the_run_says(self):
        # autoland: the orchestrator's lane sits at step 11 (CI) while the merge queue already has the PR
        self.lane(self.run_dir, "A", "--pr", "501", "--title", "T", "--pr-url", "https://github.com/o/r/pull/501",
                  "--step", "11", "--status", "run", "--ci", "pending", "--approved", "yes", "--pubhead", self.HEAD)
        self.assertEqual(self.lane_of(self.run_dir, "A")["next"], "CI running")
        self.lane(self.run_dir, "A", "--landing", "yes", "--landing-source", "merge-queue")
        lane = self.lane_of(self.run_dir, "A")
        self.assertEqual((lane["step"], lane["status"], lane["next"]), (11, "run", "landing"))
        self.lane(self.run_dir, "A", "--landing", "no")
        self.assertEqual(self.lane_of(self.run_dir, "A")["next"], "CI running")

    def test_landing_no_clears_every_trace(self):
        self.landing_lane()
        self.lane(self.run_dir, "A", "--landing", "no")
        lane = self.lane_of(self.run_dir, "A")
        self.assertEqual([lane[key] for key in ("landing", "landing_since", "landing_source", "landing_head", "landing_seen")],
                         [False, None, None, None, None])
        self.assertIs(self.feed_lane("R1", "A")["ready_to_land"], True)

    def test_the_landed_path_wins_and_clears_landing(self):
        self.landing_lane()
        self.lane(self.run_dir, "A", "--landed", "yes")
        lane = self.lane_of(self.run_dir, "A")
        self.assertIs(lane["landed"], True)
        self.assertIs(lane["landing"], False)
        self.assertIsNone(lane["landing_since"])
        self.assertIs(self.feed_lane("R1", "A")["landing"], False)

    def test_a_dropped_or_done_lane_is_not_landing(self):
        self.landing_lane("A")
        self.lane(self.run_dir, "A", "--status", "skip")
        self.assertIs(self.lane_of(self.run_dir, "A")["landing"], False)
        self.landing_lane("B")
        self.lane(self.run_dir, "B", "--step", "16", "--status", "done")
        self.assertIs(self.lane_of(self.run_dir, "B")["landing"], False)

    def test_a_new_head_clears_landing(self):
        self.landing_lane()
        self.assertEqual(self.lane_of(self.run_dir, "A")["landing_head"], self.HEAD)
        self.lane(self.run_dir, "A", "--pubhead", self.HEAD[:8])     # a short form of the same head
        self.assertIs(self.lane_of(self.run_dir, "A")["landing"], True)
        self.lane(self.run_dir, "A", "--pubhead", "ffffffffffffffff")
        lane = self.lane_of(self.run_dir, "A")
        self.assertIs(lane["landing"], False)
        self.assertIsNone(lane["landing_since"])

    def test_landing_with_a_new_head_in_the_same_call_pins_that_head(self):
        self.landing_lane()
        self.lane(self.run_dir, "A", "--pubhead", "eeeeeeeeeeeeeeee", "--landing", "yes")
        lane = self.lane_of(self.run_dir, "A")
        self.assertIs(lane["landing"], True)
        self.assertEqual(lane["landing_head"], "eeeeeeeeeeeeeeee")

    def test_a_lane_with_the_flag_set_by_hand_and_a_bad_type_is_refused_by_check(self):
        self.landing_lane()
        self.edit_lane("A", landing="yes")
        self.assertNotEqual(self.cli("check", self.run_dir, check=False).returncode, 0)
        self.edit_lane("A", landing=True, landing_since=5)
        self.assertNotEqual(self.cli("check", self.run_dir, check=False).returncode, 0)

    def test_a_run_written_before_landing_reads_as_not_landing(self):
        self.ready_lane()
        status = self.status(self.run_dir)
        for lane in status["lanes"]:
            for key in ("landing", "landing_since", "landing_source", "landing_head", "landing_seen"):
                lane.pop(key, None)
        with open(os.path.join(self.run_dir, "status.json"), "w") as handle:
            json.dump(status, handle)
        self.assertIs(self.feed_lane("R1", "A")["landing"], False)
        self.assertEqual(self.cli("check", self.run_dir).stdout.strip(), "ok")
        self.lane(self.run_dir, "A", "--note", "x")
        self.assertIs(self.lane_of(self.run_dir, "A")["landing"], False)


class TestStackFields(InboxCase):
    """The feed tells the board where a lane sits in its stack (parent_pr, stack_position, stack_size, blocked_by_pr)."""

    def stack(self):
        run_dir = self.init_run("R1")
        parent = None
        for lane_id, pr in (("a", 10), ("b", 11), ("c", 12)):
            arguments = ["--pr", str(pr), "--step", "11"] + (["--parent", parent] if parent else [])
            self.lane(run_dir, lane_id, *arguments)
            parent = lane_id
        return run_dir

    def fields(self, lane_id):
        lane = self.feed_lane("R1", lane_id)
        return (lane["parent_pr"], lane["stack_position"], lane["stack_size"], lane["blocked_by_pr"])

    def test_every_lane_of_a_chain_knows_its_place(self):
        self.stack()
        self.assertEqual(self.fields("a"), (None, 1, 3, None))
        self.assertEqual(self.fields("b"), (10, 2, 3, 10))
        self.assertEqual(self.fields("c"), (11, 3, 3, 11))

    def test_a_lane_without_stack_is_one_of_one(self):
        run_dir = self.init_run("R1")
        self.lane(run_dir, "solo", "--pr", "5", "--step", "11")
        self.assertEqual(self.fields("solo"), (None, 1, 1, None))

    def test_blocked_by_is_the_nearest_ancestor_that_has_not_landed(self):
        run_dir = self.stack()
        self.lane(run_dir, "b", "--landed", "yes")
        self.assertEqual(self.fields("c"), (11, 2, 2, 10))
        self.lane(run_dir, "a", "--landed", "yes")
        self.assertEqual(self.fields("c"), (11, 1, 1, None))

    def test_landed_ancestors_do_not_count_in_the_position_or_the_size(self):
        run_dir = self.stack()
        self.lane(run_dir, "a", "--landed", "yes")
        self.assertEqual(self.fields("b"), (10, 1, 2, None))
        self.assertEqual(self.fields("c"), (11, 2, 2, 11))

    def test_a_branching_stack_counts_the_longest_chain(self):
        run_dir = self.stack()
        self.lane(run_dir, "d", "--pr", "13", "--step", "11", "--parent", "a")
        self.assertEqual(self.fields("a"), (None, 1, 3, None))
        self.assertEqual(self.fields("d"), (10, 2, 2, 10))

    def test_a_parent_without_a_pr_has_no_parent_pr(self):
        run_dir = self.init_run("R1")
        self.lane(run_dir, "a", "--step", "5")
        self.lane(run_dir, "b", "--pr", "6", "--step", "11", "--parent", "a")
        self.assertEqual(self.fields("b"), (None, 2, 2, None))


FETCH_STUB = """#!/usr/bin/env python3
import json, os, sys
if os.path.exists(os.environ["FETCH_DIR"] + "/fail"):
    sys.exit(1)
if os.path.exists(os.environ["FETCH_DIR"] + "/ack-during"):    # an ack lands between the look and the write
    import subprocess
    subprocess.run([sys.executable, os.environ["LEDGER"], "comments", os.environ["RUN_DIR"], "--ack", "A", "issue:2"], check=True, stdout=subprocess.DEVNULL)
with open(os.environ["FETCH_DIR"] + "/cwd", "a") as handle:
    handle.write(os.getcwd() + " " + sys.argv[-1] + "\\n")
print(open(os.environ["FETCH_DIR"] + "/data.json").read())
"""


HEAD_NOW = "c0ffee" * 6 + "ab"


class TestComments(InboxCase):
    """`comments`: human review comments on a PR that waits at step 14/15, once each, until acknowledged."""

    URL = "https://github.com/acme/widgets/pull/501"

    def setUp(self):
        super().setUp()
        self.run_dir = self.init_run("R1")
        self.fetch_dir = os.path.join(self.temp, "fetch")
        os.makedirs(self.fetch_dir)
        stub = os.path.join(self.fetch_dir, "fetch-stub")
        with open(stub, "w") as handle:
            handle.write(FETCH_STUB)
        os.chmod(stub, 0o755)
        self.env["STREAM_COMMENTS_FETCH"] = stub
        self.env["FETCH_DIR"] = self.fetch_dir
        self.waiting_lane("A")
        self.set_comments()

    def waiting_lane(self, lane_id, step="15", pr="501"):
        self.lane(self.run_dir, lane_id, "--ticket", "PROJ-7", "--pr", pr, "--pr-url", self.URL.replace("501", pr),
                  "--step", step, "--status", "wait", "--title", "t")

    def inline(self, number, author="semyon", body="please fold these tests", thread="T1", reply=False, resolved=False,
               outdated=False, last=None, path="a/b_test.go", line=12):
        return {"id": f"inline:{number}", "kind": "inline", "author": author, "body": body, "path": path, "line": line,
                "created_at": f"2026-11-24T10:0{number % 10}:00Z", "url": f"{self.URL}#discussion_r{number}",
                "thread": thread, "reply": reply, "resolved": resolved, "outdated": outdated,
                "thread_last_author": last or author}

    def issue(self, number, author="semyon", body="general remark"):
        return {"id": f"issue:{number}", "kind": "issue", "author": author, "body": body, "path": None, "line": None,
                "created_at": "2026-11-24T11:00:00Z", "url": f"{self.URL}#issuecomment-{number}", "thread": None,
                "reply": False, "resolved": False, "outdated": False, "thread_last_author": None}

    def set_comments(self, *comments, pr_author="luchev", reviews=None, head=None):
        data = {"pr_author": pr_author, "comments": list(comments)}
        if reviews is not None:
            data["reviews"], data["head"] = reviews, head or HEAD_NOW
        with open(os.path.join(self.fetch_dir, "data.json"), "w") as handle:
            json.dump(data, handle)

    def review(self, number, author="semyon", state="COMMENTED", commit="head"):
        return {"id": f"review:{number}", "author": author, "state": state, "commit": HEAD_NOW if commit == "head" else commit,
                "created_at": "2026-11-24T09:00:00Z", "url": f"{self.URL}#pullrequestreview-{number}"}

    def comments(self, *arguments, check=True, env=None):
        return self.cli("comments", *arguments, check=check, env=env)

    def woken(self, *arguments, env=None):
        result = self.comments(self.run_dir, *arguments, env=env)
        return [json.loads(line) for line in result.stdout.splitlines() if line.strip()]

    def ids(self, *arguments, env=None):
        return [item["id"] for item in self.woken(*arguments, env=env)]

    def raw_status(self):
        with open(os.path.join(self.run_dir, "status.json"), "rb") as handle:
            return handle.read()

    def events_text(self):
        with open(os.path.join(self.run_dir, "events.log")) as handle:
            return handle.read()

    def test_a_new_human_comment_is_one_json_line_with_everything_needed(self):
        self.set_comments(self.inline(1, body="I assume this was a typo?", path="src/x.go", line=284))
        (item,) = self.woken()
        self.assertEqual((item["run"], item["lane"], item["ticket"], item["pr"], item["pr_url"]),
                         ("R1", "A", "PROJ-7", 501, self.URL))
        self.assertEqual((item["id"], item["author"], item["thread"], item["reply"]), ("inline:1", "semyon", "T1", False))
        self.assertEqual((item["path"], item["line"], item["location"]), ("src/x.go", 284, "src/x.go:284"))
        self.assertEqual((item["body"], item["created_at"]), ("I assume this was a typo?", "2026-11-24T10:01:00Z"))
        self.assertEqual(item["run_dir"], self.run_dir)
        self.assertTrue(item["untrusted"])

    def test_one_line_per_comment_replies_are_marked(self):
        self.set_comments(self.inline(1), self.inline(2, author="emil", reply=True, last="emil"), self.issue(3))
        items = self.woken()
        self.assertEqual(sorted(item["id"] for item in items), ["inline:1", "inline:2", "issue:3"])
        self.assertEqual({item["id"]: item["reply"] for item in items}, {"inline:1": False, "inline:2": True, "issue:3": False})
        self.assertIsNone(next(item for item in items if item["id"] == "issue:3")["location"])

    def test_bots_are_ignored_by_default_and_by_the_profile_file(self):
        self.set_comments(self.issue(1, author="github-actions[bot]"), self.issue(2, author="some-bot-x"),
                          self.issue(3, author="corp-review-tool"), self.issue(4, author="Alice"))
        self.assertEqual(self.ids(), ["issue:3", "issue:4"])
        ignore = os.path.join(self.temp, "ignore.txt")
        with open(ignore, "w") as handle:
            handle.write("# profile bots\ncorp-review*\n\n")
        self.assertEqual(self.ids(env={"STREAM_COMMENTS_IGNORE": ignore}), ["issue:4"])

    def test_the_pr_authors_own_comments_are_ignored_in_any_case(self):
        self.set_comments(self.issue(1, author="LUCHEV"), self.inline(2, author="luchev", reply=True), self.issue(3))
        self.assertEqual(self.ids(), ["issue:3"])

    def test_resolved_threads_are_ignored_even_when_outdated(self):
        self.set_comments(self.inline(1, thread="T1", resolved=True), self.inline(2, thread="T2", resolved=True, outdated=True),
                          self.inline(3, thread="T3"))
        self.assertEqual(self.ids(), ["inline:3"])

    def test_an_outdated_but_unresolved_thread_wakes_once_flagged_outdated(self):
        self.set_comments(self.inline(1, thread="T1", outdated=True), self.inline(2, thread="T2"), self.issue(3))
        flags = {item["id"]: item["outdated"] for item in self.woken()}
        self.assertEqual(flags, {"inline:1": True, "inline:2": False, "issue:3": False})
        self.comments(self.run_dir, "--ack", "A", "inline:1")
        self.assertEqual(sorted(self.ids()), ["inline:2", "issue:3"])
        self.assertEqual(self.lane_of(self.run_dir, "A")["comments"]["seen"], ["inline:1"])

    def test_an_acked_outdated_thread_wakes_again_after_it_was_resolved_and_reopened(self):
        self.set_comments(self.inline(1, outdated=True))
        self.comments(self.run_dir, "--ack", "A", "inline:1")
        self.set_comments(self.inline(1, outdated=True, resolved=True))
        self.assertEqual(self.ids(), [])
        self.set_comments(self.inline(1, outdated=True))
        self.assertEqual(self.ids(), ["inline:1"])

    def test_only_waiting_lanes_at_14_or_15_with_a_pr_are_watched(self):
        self.lane(self.run_dir, "B", "--step", "11", "--status", "wait", "--pr", "502", "--pr-url", self.URL.replace("501", "502"))
        self.lane(self.run_dir, "C", "--step", "15", "--status", "run", "--pr", "503", "--pr-url", self.URL.replace("501", "503"))
        self.lane(self.run_dir, "D", "--step", "14", "--status", "wait")
        self.lane(self.run_dir, "E", "--step", "15", "--status", "wait", "--pr", "505", "--pr-url", self.URL.replace("501", "505"),
                  "--landed", "yes")
        self.lane(self.run_dir, "F", "--step", "15", "--status", "skip", "--pr", "506", "--pr-url", self.URL.replace("501", "506"))
        self.waiting_lane("G", step="14", pr="507")
        self.set_comments(self.issue(1))
        self.assertEqual(sorted(item["lane"] for item in self.woken()), ["A", "G"])

    def test_the_body_is_cut_to_600_characters(self):
        self.set_comments(self.issue(1, body="x" * 2000))
        (item,) = self.woken()
        self.assertLessEqual(len(item["body"]), 600)
        self.assertTrue(item["body"].endswith("…"))

    def test_the_fetch_runs_in_the_lanes_worktree_else_the_repo(self):
        worktree = os.path.join(self.repo, ".worktrees", "a")
        os.makedirs(worktree)
        self.lane(self.run_dir, "A", "--worktree", ".worktrees/a")
        self.set_comments(self.issue(1))
        self.woken()
        self.lane(self.run_dir, "A", "--worktree", ".worktrees/gone")
        self.woken()
        with open(os.path.join(self.fetch_dir, "cwd")) as handle:
            lines = handle.read().splitlines()
        self.assertEqual(lines, [f"{worktree} {self.URL}", f"{self.repo} {self.URL}"])

    def test_a_failed_fetch_is_unknown_not_a_wake_and_writes_nothing(self):
        self.set_comments(self.issue(1))
        self.comments(self.run_dir, "--ack", "A", "issue:1")
        with open(os.path.join(self.fetch_dir, "fail"), "w"):
            pass
        before = self.raw_status()
        self.assertEqual(self.woken(), [])
        self.assertEqual(self.raw_status(), before)
        waited = self.comments(self.run_dir, "--wait", "--interval", "0.1", "--max", "0.5", check=False)
        self.assertEqual((waited.returncode, waited.stdout), (3, ""))

    def test_ack_silences_a_comment_and_is_per_lane(self):
        self.waiting_lane("B", pr="502")
        self.set_comments(self.issue(1), self.issue(2))
        self.comments(self.run_dir, "--ack", "A", "issue:1")
        self.assertEqual(sorted((i["lane"], i["id"]) for i in self.woken()), [("A", "issue:2"), ("B", "issue:1"), ("B", "issue:2")])
        self.assertEqual(self.lane_of(self.run_dir, "A")["comments"]["seen"], ["issue:1"])
        with open(os.path.join(self.run_dir, "events.log")) as handle:
            self.assertIn("A comments acked: 1", handle.read())

    def test_ack_needs_a_run_and_a_known_lane_and_all_needs_no_run(self):
        self.assertEqual(self.comments("--all", "--ack", "A", "x", check=False).returncode, 2)
        self.assertEqual(self.comments(self.run_dir, "--ack", "nope", "x", check=False).returncode, 2)
        self.assertEqual(self.comments(self.run_dir, "--ack", "A", check=False).returncode, 2)
        self.assertEqual(self.comments(check=False).returncode, 2)
        self.assertEqual(self.comments(self.run_dir, "--all", check=False).returncode, 2)
        self.assertEqual(self.comments(self.run_dir, "--ack", "A", "x", "--dry-run", check=False).returncode, 2)

    def test_dry_run_reports_and_writes_nothing_at_all(self):
        self.set_comments(self.inline(1), self.issue(2))
        self.comments(self.run_dir, "--ack", "A", "issue:2")
        before = self.raw_status()
        events = self.events_text()
        self.set_comments(self.inline(1), self.issue(2), self.issue(3), self.inline(9, thread="T9", resolved=True))
        self.assertEqual(sorted(self.ids("--dry-run")), ["inline:1", "issue:3"])
        self.assertEqual(self.raw_status(), before)
        self.assertEqual(self.events_text(), events)

    def test_resolving_a_thread_clears_its_ack_so_a_reopened_thread_wakes_again(self):
        self.set_comments(self.inline(1))
        self.comments(self.run_dir, "--ack", "A", "inline:1")
        self.assertEqual(self.ids(), [])
        self.set_comments(self.inline(1, resolved=True))
        self.assertEqual(self.ids(), [])
        self.assertEqual(self.lane_of(self.run_dir, "A")["comments"]["seen"], [])
        self.set_comments(self.inline(1))
        self.assertEqual(self.ids(), ["inline:1"])

    def test_a_scan_that_changes_nothing_does_not_rewrite_the_ledger(self):
        self.set_comments(self.issue(1))
        self.woken()
        before = self.raw_status()
        time.sleep(1.1)
        self.woken()
        self.assertEqual(self.raw_status(), before)

    def test_an_ack_that_lands_while_the_scan_reads_github_is_kept(self):
        self.set_comments(self.issue(1), self.issue(2))
        with open(os.path.join(self.fetch_dir, "ack-during"), "w"):
            pass
        self.assertEqual(sorted(self.ids(env={"LEDGER": SCRIPT, "RUN_DIR": self.run_dir})), ["issue:1", "issue:2"])
        os.remove(os.path.join(self.fetch_dir, "ack-during"))
        self.assertEqual(self.ids(), ["issue:1"])

    def test_an_automatic_scan_never_counts_as_the_lane_working_or_the_orchestrator(self):
        self.set_comments(self.issue(1))
        before = self.lane_of(self.run_dir, "A")
        orchestrator = self.status(self.run_dir)["orchestrator"]
        self.woken(env={"STREAM_ORCH_PID": "1"})
        after = self.lane_of(self.run_dir, "A")
        self.assertEqual((after["updated_at"], after["last_activity"]), (before["updated_at"], before["last_activity"]))
        self.assertEqual(self.status(self.run_dir)["orchestrator"], orchestrator)

    def test_answered_marks_a_comment_the_author_already_replied_to(self):
        self.set_comments(self.inline(1, last="luchev"), self.inline(2, thread="T2"))
        items = {item["id"]: item for item in self.woken()}
        self.assertEqual({key: item["answered"] for key, item in items.items()}, {"inline:1": True, "inline:2": False})

    # -- the feed
    def human_comments(self):
        return self.feed_lane("R1", "A")["human_comments"]

    def test_the_feed_counts_unacknowledged_comments_and_unanswered_open_threads(self):
        self.assertEqual(self.human_comments(), 0)
        self.set_comments(self.inline(1), self.issue(2), self.inline(3, thread="T3", last="luchev"))
        self.woken()
        self.assertEqual(self.human_comments(), 3 - 1)    # the thread the author answered is not unanswered; the issue is unseen
        self.comments(self.run_dir, "--ack", "A", "issue:2", "inline:1", "inline:3")
        self.assertEqual(self.human_comments(), 1)         # inline:1 is acked but its thread is still unanswered
        self.set_comments(self.inline(1, last="luchev"), self.issue(2), self.inline(3, thread="T3", last="luchev"))
        self.woken()
        self.assertEqual(self.human_comments(), 0)

    def test_the_feed_counts_an_unanswered_outdated_thread(self):
        self.set_comments(self.inline(1, outdated=True))
        self.woken()
        self.assertEqual(self.human_comments(), 1)

    def test_the_feed_drops_resolved_threads_and_landed_lanes(self):
        self.set_comments(self.inline(1))
        self.woken()
        self.assertEqual(self.human_comments(), 1)
        self.set_comments(self.inline(1, resolved=True))
        self.woken()
        self.assertEqual(self.human_comments(), 0)
        self.set_comments(self.inline(1))
        self.woken()
        status = self.status(self.run_dir)
        status["lanes"][0]["landed"] = True
        with open(os.path.join(self.run_dir, "status.json"), "w") as handle:
            json.dump(status, handle)
        self.assertEqual(self.human_comments(), 0)

    def test_check_rejects_a_malformed_comments_record(self):
        status = self.status(self.run_dir)
        status["lanes"][0]["comments"] = {"seen": "x", "unthreaded": [1], "unanswered": None}
        with open(os.path.join(self.run_dir, "status.json"), "w") as handle:
            json.dump(status, handle)
        text = self.cli("check", self.run_dir, check=False).stderr
        for key in ("seen", "unthreaded", "unanswered"):
            self.assertIn(f"comments.{key} must be a list of strings", text)

    # -- the per-lane details in the feed
    def details(self):
        return self.feed_lane("R1", "A")["comments"]

    def test_the_feed_lists_each_open_comment_with_everything_the_page_needs(self):
        self.set_comments(self.inline(1, body="I assume this was a typo?", path="src/x.go", line=284), self.issue(2, author="Emil"))
        self.woken()
        lane = self.feed_lane("R1", "A")
        by_id = {entry["id"]: entry for entry in lane["comments"]}
        self.assertEqual(by_id["inline:1"], {
            "id": "inline:1", "author": "semyon", "url": f"{self.URL}#discussion_r1", "path": "src/x.go", "line": 284,
            "snippet": "I assume this was a typo?", "created_at": "2026-11-24T10:01:00Z", "kind": "inline", "answered": False,
            "outdated": False, "resolved": False, "reply_drafted": False})
        self.assertEqual((by_id["issue:2"]["kind"], by_id["issue:2"]["author"], by_id["issue:2"]["path"], by_id["issue:2"]["line"]),
                         ("issue", "Emil", None, None))
        self.assertEqual((lane["comments_open"], lane["human_comments"]), (2, 2))

    def test_the_list_is_newest_first_and_cut_to_twenty(self):
        self.set_comments(*[dict(self.issue(number), created_at=f"2026-11-24T10:{number:02d}:00Z") for number in range(1, 26)])
        self.woken()
        listed = [entry["id"] for entry in self.details()]
        self.assertEqual(listed, [f"issue:{number}" for number in range(25, 5, -1)])
        self.assertEqual(self.feed_lane("R1", "A")["comments_open"], 25)

    def test_comments_open_is_the_old_human_comments_count_and_answered_ones_stay_listed(self):
        self.set_comments(self.inline(1), self.inline(2, thread="T2", last="luchev"), self.issue(3), self.issue(4))
        self.woken()
        lane = self.feed_lane("R1", "A")
        self.assertEqual({entry["id"]: entry["answered"] for entry in lane["comments"]},
                         {"inline:1": False, "inline:2": True, "issue:3": False, "issue:4": False})
        self.assertEqual((lane["comments_open"], lane["human_comments"]), (3, 3))
        self.comments(self.run_dir, "--ack", "A", "issue:3", "inline:1")
        lane = self.feed_lane("R1", "A")
        self.assertEqual({entry["id"]: entry["answered"] for entry in lane["comments"]},
                         {"inline:1": False, "inline:2": True, "issue:3": True, "issue:4": False})
        self.assertEqual((lane["comments_open"], lane["human_comments"]), (2, 2))

    def test_an_ack_keeps_the_details_and_the_review_count(self):
        self.set_comments(self.inline(1), reviews=[self.review(9)])
        self.woken()
        self.comments(self.run_dir, "--ack", "A", "inline:1")
        lane = self.feed_lane("R1", "A")
        self.assertEqual(([entry["id"] for entry in lane["comments"]], lane["reviews_seen"]), (["inline:1"], 1))

    def test_resolved_threads_bots_and_the_author_are_not_listed_and_leave_the_list_when_resolved(self):
        self.set_comments(self.inline(1, thread="T1", resolved=True), self.issue(2, author="some-bot-x"),
                          self.issue(3, author="luchev"), self.inline(4, thread="T4"))
        self.woken()
        self.assertEqual([entry["id"] for entry in self.details()], ["inline:4"])
        self.set_comments(self.inline(4, thread="T4", resolved=True))
        self.woken()
        self.assertEqual(self.details(), [])

    def test_outdated_is_flagged_and_a_draft_marker_is_shown_until_the_comment_goes(self):
        self.set_comments(self.inline(1, outdated=True), self.inline(2, thread="T2"))
        self.woken()
        self.assertEqual({entry["id"]: (entry["outdated"], entry["reply_drafted"]) for entry in self.details()},
                         {"inline:1": (True, False), "inline:2": (False, False)})
        self.comments(self.run_dir, "--drafted", "A", "inline:2", "inline:gone")
        self.assertEqual({entry["id"]: entry["reply_drafted"] for entry in self.details()}, {"inline:1": False, "inline:2": True})
        self.assertEqual(self.lane_of(self.run_dir, "A")["comments"]["unanswered"], ["inline:1", "inline:2"])   # the look's lists survive
        self.set_comments(self.inline(1, outdated=True), self.inline(2, thread="T2", resolved=True))
        self.woken()
        self.assertNotIn("drafted", self.lane_of(self.run_dir, "A")["comments"])
        self.set_comments(self.inline(1, outdated=True), self.inline(2, thread="T2"))
        self.woken()
        self.assertEqual({entry["id"]: entry["reply_drafted"] for entry in self.details()}, {"inline:1": False, "inline:2": False})

    def test_a_draft_marker_survives_a_look_that_finds_something_new(self):
        self.set_comments(self.inline(1))
        self.woken()
        self.comments(self.run_dir, "--drafted", "A", "inline:1")
        self.set_comments(self.inline(1), self.issue(2))
        self.woken()
        self.assertEqual({entry["id"]: entry["reply_drafted"] for entry in self.details()}, {"inline:1": True, "issue:2": False})

    def test_a_look_that_finds_the_same_things_does_not_rewrite_the_ledger_and_a_draft_alone_is_not_overwritten_by_it(self):
        self.set_comments(self.inline(1), reviews=[self.review(9)])
        self.woken()
        self.comments(self.run_dir, "--drafted", "A", "inline:1")
        before = self.raw_status()
        self.woken()
        self.assertEqual(self.raw_status(), before)

    def test_drafted_needs_a_lane_an_id_the_run_and_a_write(self):
        self.assertNotEqual(self.comments(self.run_dir, "--drafted", "A", check=False).returncode, 0)
        self.assertNotEqual(self.comments(self.run_dir, "--drafted", "NOPE", "x", check=False).returncode, 0)
        self.assertNotEqual(self.comments(self.run_dir, "--drafted", "A", "x", "--dry-run", check=False).returncode, 0)
        self.assertNotEqual(self.comments("--all", "--drafted", "A", "x", check=False).returncode, 0)

    def test_the_snippet_is_one_scrubbed_line_of_at_most_140_characters(self):
        body = ("first line\n\n  second\tline \x07 mail me at who@example.com or see /home/user/secret/file.go "
                "token ghp_" + "a" * 30 + " " + "tail " * 60)
        self.set_comments(self.issue(1, body=body))
        self.woken()
        (entry,) = self.details()
        snippet = entry["snippet"]
        self.assertLessEqual(len(snippet), 140)
        self.assertTrue(snippet.startswith("first line second line "))
        self.assertTrue(snippet.endswith("…"))
        for leaked in ("\n", "\t", "\x07", "who@example.com", "/home/user", "ghp_a", "  "):
            self.assertNotIn(leaked, snippet)
        self.assertIn("<email>", snippet)
        self.assertIn("<path>", snippet)

    def test_a_secret_is_scrubbed_before_the_cut_never_half_cut(self):
        self.set_comments(self.issue(1, body="x" * 120 + " ghp_" + "b" * 30))
        self.woken()
        self.assertNotIn("ghp_", self.details()[0]["snippet"])

    def test_only_an_https_url_reaches_the_feed(self):
        for url, expected in ((f"{self.URL}#issuecomment-1", True), ("http://github.com/acme/widgets/pull/501#issuecomment-1", False),
                              ("javascript:alert(1)", False), ("ftp://x/y", False), (None, False)):
            with self.subTest(url):
                self.set_comments(dict(self.issue(1), url=url))
                self.woken()
                self.assertEqual(self.details()[0]["url"], url if expected else None)

    def test_a_hand_edited_record_cannot_put_markup_or_a_bad_url_in_the_feed(self):
        self.set_comments(self.issue(1))
        self.woken()
        status = self.status(self.run_dir)
        status["lanes"][0]["comments"]["items"] = [
            {"id": "issue:1", "kind": "issue", "author": "a" * 500, "url": "javascript:x", "snippet": "<img src=x>\nline  two " + "y" * 400,
             "created_at": "2026-11-24T11:00:00Z"}, {"id": "bad", "kind": "nope"}, {"kind": "issue"}]
        with open(os.path.join(self.run_dir, "status.json"), "w") as handle:
            json.dump(status, handle)
        (entry,) = self.details()
        self.assertIsNone(entry["url"])
        self.assertLessEqual((len(entry["author"]), len(entry["snippet"])), (80, 140))
        self.assertNotIn("\n", entry["snippet"])

    def test_landed_and_finished_lanes_and_lanes_without_a_look_have_an_empty_list(self):
        self.assertEqual(self.feed_lane("R1", "A")["comments"], [])
        self.set_comments(self.inline(1), reviews=[self.review(9)])
        self.woken()
        self.assertEqual(len(self.details()), 1)
        for key, value in (("landed", True), ("status", "done")):
            status = self.status(self.run_dir)
            status["lanes"][0][key] = value
            with open(os.path.join(self.run_dir, "status.json"), "w") as handle:
                json.dump(status, handle)
            lane = self.feed_lane("R1", "A")
            self.assertEqual((lane["comments"], lane["comments_open"], lane["reviews_seen"]), ([], 0, 0), key)

    def test_reviews_seen_counts_human_reviews_on_the_current_head_in_the_three_states(self):
        stale = "deadbeef" * 5
        self.set_comments(reviews=[
            self.review(1, state="COMMENTED"), self.review(2, author="emil", state="APPROVED"),
            self.review(3, author="sem", state="CHANGES_REQUESTED"),
            self.review(4, state="PENDING"), self.review(5, state="DISMISSED"),
            self.review(6, author="some-bot-x"), self.review(7, author="review-bot[bot]"),
            self.review(8, author="LUCHEV"), self.review(9, commit=stale), self.review(10, commit=None)])
        self.woken()
        self.assertEqual(self.feed_lane("R1", "A")["reviews_seen"], 3)

    def test_reviews_seen_follows_the_head_and_the_pr_authors_reviews_do_not_count(self):
        self.set_comments(reviews=[self.review(1)])
        self.woken()
        self.assertEqual(self.feed_lane("R1", "A")["reviews_seen"], 1)
        self.set_comments(reviews=[self.review(1)], head="1" * 40)       # a new head: that review is on the old one
        self.woken()
        self.assertEqual(self.feed_lane("R1", "A")["reviews_seen"], 0)

    def test_a_reader_without_reviews_leaves_the_stored_count_and_a_reader_without_a_head_counts_none(self):
        self.set_comments(reviews=[self.review(1), self.review(2, author="emil")])
        self.woken()
        self.set_comments(self.issue(5))
        self.woken()
        self.assertEqual(self.feed_lane("R1", "A")["reviews_seen"], 2)
        with open(os.path.join(self.fetch_dir, "data.json"), "w") as handle:
            json.dump({"pr_author": "luchev", "comments": [], "reviews": [self.review(1)]}, handle)
        self.woken()
        self.assertEqual(self.feed_lane("R1", "A")["reviews_seen"], 0)

    def test_check_rejects_malformed_details(self):
        status = self.status(self.run_dir)
        status["lanes"][0]["comments"] = {"items": "x", "reviews_seen": -1, "drafted": [1]}
        with open(os.path.join(self.run_dir, "status.json"), "w") as handle:
            json.dump(status, handle)
        text = self.cli("check", self.run_dir, check=False).stderr
        for expected in ("comments.items must be a list of objects", "comments.reviews_seen must be a non-negative integer",
                         "comments.drafted must be a list of strings"):
            self.assertIn(expected, text)

    def test_a_lane_that_never_had_a_look_has_the_empty_fields(self):
        self.lane(self.run_dir, "Z", "--step", "6")
        lane = self.feed_lane("R1", "Z")
        self.assertEqual((lane["comments"], lane["comments_open"], lane["human_comments"], lane["reviews_seen"]), ([], 0, 0, 0))

    # -- waiting
    def test_wait_wakes_when_a_comment_appears_and_times_out_otherwise(self):
        waiter = subprocess.Popen([sys.executable, SCRIPT, "comments", "--all", "--wait", "--interval", "0.1", "--max", "30"],
                                  env=self.env, cwd=self.repo, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
        self.addCleanup(waiter.kill)
        self.addCleanup(waiter.wait)
        time.sleep(0.6)
        self.assertIsNone(waiter.poll())
        self.set_comments(self.issue(1, body="late"))
        out, _ = waiter.communicate(timeout=20)
        self.assertEqual(waiter.returncode, 0)
        self.assertEqual([json.loads(line)["body"] for line in out.splitlines()], ["late"])
        self.set_comments()
        result = self.comments("--all", "--wait", "--interval", "0.1", "--max", "0.4", check=False)
        self.assertEqual((result.returncode, result.stdout), (3, ""))


class TestThreadGate(InboxCase):
    """A lane enters step 13 or 14 only with 0 unresolved review threads recorded (`--open-threads`) since its last push;
    a lane with open threads stays at step 12, also while one waits on your decision (`--awaiting decide`)."""

    def setUp(self):
        super().setUp()
        self.env.pop("STREAM_THREAD_GATE")
        self.run_dir = self.init_run("R1")
        self.lane(self.run_dir, "A", "--step", "12", "--status", "run", "--pubhead", "aaaa1111",
                  env={"STREAM_THREAD_GATE": "off"})

    def raw(self):
        with open(os.path.join(self.run_dir, "status.json"), "rb") as handle:
            return handle.read()

    def refused(self, *arguments, reason=None):
        before = self.raw()
        result = self.cli("lane", self.run_dir, "A", *arguments, check=False)
        self.assertEqual(result.returncode, 3, result.stderr)
        self.assertIn("refused", result.stderr)
        if reason:
            self.assertIn(reason, result.stderr)
        self.assertEqual(self.raw(), before)

    def accepted(self, *arguments):
        result = self.cli("lane", self.run_dir, "A", *arguments, check=False)
        self.assertEqual(result.returncode, 0, result.stderr)

    def test_entering_13_with_unknown_threads_is_refused(self):
        self.refused("--step", "13", "--status", "wait", "--ci", "green", reason="--open-threads")

    def test_entering_13_with_open_threads_is_refused_and_points_at_step_12(self):
        self.refused("--step", "13", "--status", "wait", "--ci", "green", "--open-threads", "1", reason="step 12")

    def test_entering_13_with_zero_threads_records_them(self):
        self.accepted("--step", "13", "--status", "wait", "--ci", "green", "--open-threads", "0")
        self.assertEqual(self.lane_of(self.run_dir, "A")["ci"]["threads"], 0)

    def test_entering_14_after_a_recorded_zero_needs_no_recount(self):
        self.accepted("--step", "13", "--status", "wait", "--ci", "green", "--open-threads", "0")
        self.accepted("--step", "14", "--status", "wait", "--awaiting", "review")

    def test_a_new_push_forgets_the_count(self):
        self.accepted("--step", "13", "--status", "wait", "--ci", "green", "--open-threads", "0")
        self.accepted("--step", "11", "--status", "wait", "--pubhead", "bbbb2222")
        self.assertIsNone(self.lane_of(self.run_dir, "A")["ci"]["threads"])
        self.refused("--step", "14", "--status", "wait", reason="--open-threads")

    def test_parking_on_a_decision_at_step_12_is_allowed_with_open_threads(self):
        self.accepted("--step", "12", "--status", "wait", "--awaiting", "decide", "--open-threads", "1")

    def test_feed_carries_the_thread_count(self):
        self.accepted("--open-threads", "2")
        self.assertEqual(self.feed_lane("R1", "A")["ci"]["threads"], 2)

    def test_threads_at_step_14_do_not_block_other_updates(self):
        self.accepted("--step", "13", "--status", "wait", "--ci", "green", "--open-threads", "0")
        self.accepted("--step", "14", "--status", "wait")
        self.accepted("--open-threads", "2", "--note", "your comments arrived")


class TestLintGate(InboxCase):
    """A lane leaves step 7 (or gets a pubhead or a PR) only with `lint: 0 violations at <sha>` in <lane>/verify.md for its
    current head, or an explicit waiver; lanes already past step 7 are not held to it until they loop back."""

    HEAD = "0123456789abcdef0123456789abcdef01234567"

    def setUp(self):
        super().setUp()
        self.env.pop("STREAM_LINT_GATE")
        self.run_dir = self.init_run("R1")

    def at_step(self, step, *extra, lane_id="A", head=None, env=None):
        """Put a lane at a step the way the orchestrator would, gate off (it is the setup, not the thing under test)."""
        arguments = ["--step", str(step), "--status", "run", *extra]
        if head:
            arguments += ["--head", head]
        return self.lane(self.run_dir, lane_id, *arguments, env=dict({"STREAM_LINT_GATE": "off"}, **(env or {})))

    def evidence(self, text, lane_id="A"):
        os.makedirs(os.path.join(self.run_dir, lane_id), exist_ok=True)
        with open(os.path.join(self.run_dir, lane_id, "verify.md"), "w") as handle:
            handle.write(text)

    def good(self, head=None, lane_id="A"):
        self.evidence(f"# verify\nall green\nlint: 0 violations at {head or self.HEAD}\nlint command: lint check-diff main\nlint violations: 0\n", lane_id)

    def attempt(self, *arguments, lane_id="A", env=None):
        return self.cli("lane", self.run_dir, lane_id, *arguments, check=False, env=env)

    def raw(self):
        with open(os.path.join(self.run_dir, "status.json"), "rb") as handle:
            return handle.read()

    def refused(self, *arguments, lane_id="A", reason=None, env=None):
        before = self.raw()
        result = self.attempt(*arguments, lane_id=lane_id, env=env)
        self.assertEqual(result.returncode, 3, result.stderr)
        self.assertIn("refused", result.stderr)
        if reason:
            self.assertIn(reason, result.stderr)
        self.assertEqual(self.raw(), before)
        return result

    def accepted(self, *arguments, lane_id="A", env=None):
        result = self.attempt(*arguments, lane_id=lane_id, env=env)
        self.assertEqual(result.returncode, 0, result.stderr)

    def lint_feed(self, lane_id="A"):
        return self.feed_lane("R1", lane_id)["lint"]

    # -- the gate
    def test_leaving_step_7_needs_the_evidence_file(self):
        self.at_step(7, head=self.HEAD)
        self.refused("--step", "8", reason="verify.md")
        self.assertEqual(self.lane_of(self.run_dir, "A")["step"], 7)

    def test_matching_evidence_lets_the_lane_go_and_records_it(self):
        self.at_step(7, head=self.HEAD)
        self.good()
        self.accepted("--step", "8")
        lane = self.lane_of(self.run_dir, "A")
        self.assertEqual(lane["step"], 8)
        self.assertEqual((lane["lint"]["head"], lane["lint"]["waiver"]), (self.HEAD, None))
        self.assertEqual(self.lint_feed(), {"ok": True, "head": self.HEAD[:12], "waiver": None})

    def test_a_missing_line_a_violation_count_or_a_bad_line_is_refused(self):
        self.at_step(7, head=self.HEAD)
        for label, text, reason in (("no line", "# verify\nall green\n", "lint: 0 violations at"),
                                    ("violations", f"lint: 3 violations at {self.HEAD}\n", "3 violations"),
                                    ("no sha", "lint: 0 violations\n", "lint: 0 violations at"),
                                    ("short sha", "lint: 0 violations at 012345\n", "lint: 0 violations at"),
                                    ("prose", f"I ran lint, 0 violations at {self.HEAD}\n", "lint: 0 violations at"),
                                    ("indented code fence", f"```\nlint: 0 violations at {self.HEAD} (example)\n```\n", "lint: 0 violations at")):
            with self.subTest(label):
                self.evidence(text)
                self.refused("--step", "8", reason=reason)

    def test_the_last_lint_line_wins(self):
        self.at_step(7, head=self.HEAD)
        self.evidence(f"lint: 0 violations at {self.HEAD}\nlint: 2 violations at {self.HEAD}\n")
        self.refused("--step", "8", reason="2 violations")
        self.evidence(f"lint: 2 violations at {self.HEAD}\nlint: 0 violations at {self.HEAD}\n")
        self.accepted("--step", "8")

    def test_evidence_for_another_head_is_refused_and_names_both_heads(self):
        self.at_step(7, head=self.HEAD)
        self.good(head="fedcba9876543210fedcba9876543210fedcba98")
        result = self.refused("--step", "8", reason="run `lint check-diff")
        self.assertIn("fedcba9", result.stderr)
        self.assertIn(self.HEAD[:7], result.stderr)

    def test_a_new_head_voids_the_evidence(self):
        self.at_step(7, head=self.HEAD)
        self.good()
        self.accepted("--step", "8")
        self.at_step(6, head="1111111222222233333334444444555555566666")
        self.refused("--step", "8")
        self.good(head="1111111")
        self.accepted("--step", "8")

    def test_a_head_given_in_the_same_call_is_the_one_checked(self):
        self.at_step(7, head=self.HEAD)
        self.good()
        self.refused("--step", "8", "--head", "7777777888888899999990000000aaaaaaabbbb")
        self.accepted("--step", "8", "--head", self.HEAD)

    def test_sha_prefixes_match_either_way_but_not_shorter_than_seven(self):
        self.at_step(7, head=self.HEAD[:10])
        self.good(head=self.HEAD)
        self.accepted("--step", "8")
        self.at_step(7, head=self.HEAD)
        self.good(head=self.HEAD[:7].upper())
        self.accepted("--step", "9")
        self.at_step(7, head=self.HEAD[:6])
        self.good(head=self.HEAD[:6])
        self.refused("--step", "8")

    def test_a_lane_without_a_known_head_cannot_pass(self):
        self.at_step(7)
        self.good()
        self.refused("--step", "8", reason="head")

    def test_evidence_is_read_from_the_lanes_own_directory(self):
        self.at_step(7, head=self.HEAD)
        self.at_step(7, lane_id="B", head=self.HEAD)
        self.good(lane_id="A")
        self.refused("--step", "8", lane_id="B")
        self.good(lane_id="B")
        self.accepted("--step", "8", lane_id="B")

    def test_the_sha_compare_ignores_case(self):
        head = "abcdef0123456789abcdef0123456789abcdef01"
        self.at_step(7, head=head)
        self.good(head=head[:9].upper())
        self.accepted("--step", "8")

    def test_a_head_shorter_than_seven_characters_is_not_trusted_even_with_full_evidence(self):
        self.at_step(7, head=self.HEAD[:6])
        self.good()
        self.refused("--step", "8")

    def test_jumping_past_step_7_in_one_call_is_gated_too(self):
        self.at_step(6, head=self.HEAD)
        for step in ("8", "9", "10", "15"):
            self.refused("--step", step)

    def test_a_pubhead_or_a_pr_on_a_lane_still_before_step_8_is_gated(self):
        self.at_step(7, head=self.HEAD)
        self.refused("--pubhead", self.HEAD)
        self.refused("--pr", "501")
        self.good()
        self.accepted("--pubhead", self.HEAD, "--pr", "501", "--pr-url", "https://example.com/o/r/pull/501")

    def test_calls_that_do_not_leave_step_7_are_not_gated(self):
        self.at_step(6, head=self.HEAD)
        self.accepted("--note", "working", "--head", "2222222333333344444445555555666666677777", "--ci", "pending")
        self.accepted("--step", "7")
        self.accepted("--step", "5")
        self.accepted("--status", "fix")

    # -- migration
    def test_lanes_already_past_step_7_are_not_held_to_it_retroactively(self):
        self.at_step(10, "--pr", "501", "--pr-url", "https://example.com/o/r/pull/501", head=self.HEAD)
        self.accepted("--pubhead", self.HEAD)
        self.accepted("--pr", "502", "--pr-url", "https://example.com/o/r/pull/502")
        for step in ("11", "13", "14", "15"):
            self.accepted("--step", step)
        self.assertIsNone(self.lane_of(self.run_dir, "A").get("lint"))
        self.assertIsNone(self.lint_feed()["ok"])

    def test_a_legacy_lane_that_loops_back_is_gated_when_it_moves_forward_again(self):
        self.at_step(10, head=self.HEAD)
        self.accepted("--step", "6")
        self.refused("--step", "8")

    def test_a_lane_that_passed_the_gate_is_held_for_later_pubheads(self):
        self.at_step(7, head=self.HEAD)
        self.good()
        self.accepted("--step", "10")
        self.accepted("--pubhead", self.HEAD)
        self.accepted("--head", "3333333444444455555556666666777777788888")
        self.refused("--pubhead", "3333333444444455555556666666777777788888")

    def test_a_lane_written_before_the_gate_existed_reads_as_not_gated(self):
        self.at_step(11, head=self.HEAD)
        status = self.status(self.run_dir)
        status["lanes"][0].pop("lint", None)
        with open(os.path.join(self.run_dir, "status.json"), "w") as handle:
            json.dump(status, handle)
        self.assertEqual(self.cli("check", self.run_dir).stdout.strip(), "ok")
        self.assertEqual(self.lint_feed(), {"ok": None, "head": None, "waiver": None})

    # -- who is exempt
    def test_pollers_and_syncers_that_run_with_keep_are_not_gated(self):
        self.accepted("--step", "11", "--pr", "501", "--pr-url", "https://example.com/o/r/pull/501", "--pubhead", self.HEAD,
                      env={"STREAM_ORCH_PID": "keep"})
        self.assertIsNone(self.lane_of(self.run_dir, "A").get("lint"))

    def test_the_off_switch_disables_the_gate(self):
        self.accepted("--step", "11", "--pubhead", self.HEAD, env={"STREAM_LINT_GATE": "off"})

    # -- waiver
    def test_a_waiver_passes_the_gate_and_is_recorded_and_shown(self):
        self.at_step(7, head=self.HEAD)
        self.accepted("--step", "8", "--lint-waiver", "docs only: no lintable files")
        self.assertEqual(self.lint_feed(), {"ok": True, "head": self.HEAD[:12], "waiver": "docs only: no lintable files"})
        with open(os.path.join(self.run_dir, "events.log")) as handle:
            self.assertIn("A lint waived: docs only: no lintable files", handle.read())

    def test_a_waiver_is_for_one_head_and_a_new_commit_voids_it(self):
        self.at_step(7, head=self.HEAD)
        self.accepted("--step", "8", "--lint-waiver", "docs only: no lintable files")
        self.at_step(6, head="4444444555555566666667777777888888899999")
        self.assertFalse(self.lint_feed()["ok"])
        self.refused("--step", "8")
        self.accepted("--step", "8", "--lint-waiver", "docs only: still no lintable files")

    def test_a_waiver_needs_a_real_reason_and_can_be_cleared(self):
        self.at_step(7, head=self.HEAD)
        for reason in ("", "x", "   "):
            result = self.attempt("--step", "8", "--lint-waiver", reason)
            self.assertEqual(result.returncode, 2, reason)
        self.accepted("--lint-waiver", "docs only: no lintable files")
        self.accepted("--lint-waiver", "-")
        self.assertIsNone(self.lane_of(self.run_dir, "A")["lint"]["waiver"])
        self.refused("--step", "8")

    def test_a_waiver_does_not_hide_a_later_commit_from_the_feed(self):
        self.at_step(7, head=self.HEAD)
        self.accepted("--step", "8", "--lint-waiver", "docs only: no lintable files")
        self.accepted("--head", "5555555666666677777778888888999999900000")
        self.assertFalse(self.lint_feed()["ok"])

    # -- feed and schema
    def test_a_lane_before_step_8_shows_not_ok_and_no_head(self):
        self.at_step(3)
        self.assertEqual(self.lint_feed(), {"ok": False, "head": None, "waiver": None})

    def test_check_rejects_a_malformed_lint_record(self):
        self.at_step(7, head=self.HEAD)
        status = self.status(self.run_dir)
        status["lanes"][0]["lint"] = {"head": 5, "waiver": ["x"], "at": None}
        with open(os.path.join(self.run_dir, "status.json"), "w") as handle:
            json.dump(status, handle)
        text = self.cli("check", self.run_dir, check=False).stderr
        self.assertIn("lint.head must be a string or null", text)
        self.assertIn("lint.waiver must be a string or null", text)


if __name__ == "__main__":
    unittest.main(verbosity=1)
