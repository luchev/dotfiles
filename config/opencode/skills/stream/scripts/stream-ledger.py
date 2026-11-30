#!/usr/bin/env python3
"""stream-ledger — the run ledger (status.json, events.log, ledger.md) and its Work Board feed.

    root <RUN>                      print the absolute run directory
    init <run-dir> --run … --profile … --base … --gate …
    lane <run-dir> <lane> [--step 1-16] [--status …] [--ticket-title …] [--follow-up-of …] [--landed yes|no] …
    meta <run-dir> [--epic KEY] [--epic-title …] [--epic-closed yes|no] [--title …] [--ticket-links JSON|-]
    event <run-dir> "<lane> <text>"
    table <run-dir> [--you]         roll-up line and status table (for the orchestrator only)
    import <run-dir>                build status.json from an old ledger.md
    check <run-dir>                 validate status.json
    publish [--debounce N] [--dry-run]
    inbox append|wait|pending|reply|ack|listeners   requests from the board to the orchestrator (see `inbox --help`)
    stalled <run-dir>|--all [--minutes N] [--wait [--interval S] [--max S]] [--ack LANE…]
                                    lanes at run/fix (or red CI at wait) with no live owner; see `stalled --help`
    approvals <run-dir>|--all [--wait [--interval S] [--max S]] [--ack LANE…]
                                    lanes approved, CI green, mergeable, on the head you reviewed, every stack ancestor landed: ready to land

    comments <run-dir>|--all [--wait [--interval S] [--max S]] [--dry-run] [--ack LANE ID…] [--drafted LANE ID…]
                                    new human review comments on PRs waiting at step 14/15, one JSON line each, until acked

status.json is the source of truth; ledger.md is re-rendered from it after every write.
Every write takes <run-dir>/.lock, replaces files atomically, then asks for a debounced
publish of the runs through board-push: one hosted file per run (streams/<run>) and a `streams` heartbeat. Publishing never fails or delays a write.
Set STREAM_ORCH_PID to the orchestrator's pid ("none" = untracked, liveness null; "keep" = this writer is not the
orchestrator, leave the recorded one as it is); otherwise the writer's parent pid is recorded.
STREAM_PUBLISH=0 turns the publish hook off; STREAM_PUBLISH_DEBOUNCE sets its delay (seconds).
STREAM_STALL_MINUTES sets how long a lane may go without a live owner before it is stalled (default 15).
STREAM_LINT_GATE=off turns the lint gate off (tests, one-off repairs). Writers run with STREAM_ORCH_PID=keep are never gated.
STREAM_COMMENTS_IGNORE=<file>: author globs (one per line, # comments) that `comments` skips, on top of the built-in bot patterns.
STREAM_COMMENTS_FETCH=<command>: replaces stream-comments.py as the reader of a PR's review activity (it gets the PR url as its last argument).
"""
import argparse
import contextlib
import fcntl
import fnmatch
import glob
import json
import os
import re
import shlex
import shutil
import signal
import socket
import subprocess
import sys
import time
from datetime import datetime, timedelta, timezone

SCHEMA = 1
STEP_NAMES = ["research", "plan", "plan review", "refactor", "failing test", "implement", "verify",
              "AI review", "sync", "PR", "CI", "findings", "CI green", "your review", "team review", "land"]
STATUSES = ("run", "wait", "fix", "done", "skip")
CI_STATES = ("green", "red", "pending", "unknown")
AWAITING_KINDS = ("review", "answer", "restamp", "land", "decide")
RUN_STATES = ("running", "waiting_on_you", "waiting_on_team", "blocked", "done", "failed")
NOTE_LIMIT = 140
RETENTION = timedelta(hours=24)
RUN_NAME = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]*$")
TICKET = re.compile(r"[A-Z][A-Z0-9]*-\d+")
LINK_KINDS = ("blocks", "parent")   # from -> to: `from` blocks `to`, or `from` is the parent of `to`
LINK_LIMIT = 200
PUBHEAD_LENGTH = 12
TITLE_LIMIT = 200
STALL_DEFAULT_MINUTES = 15
HUMAN_ASSIGNEES = ("you", "team reviewers")
LEDGER_COLUMNS = ["lane", "ticket", "PR", "parent", "branch", "worktree", "step", "status", "loop",
                  "head", "pubhead", "note"]
LINT_LINE = re.compile(r"^lint: (\d+) violations at ([0-9a-fA-F]{7,40})$", re.M)
LINT_LAST_UNGATED_STEP = 7
THREAD_GATED_STEPS = (13, 14)   # a lane enters these only with 0 unresolved review threads recorded since its last push
LINT_WAIVER_MIN = 8
COMMENT_BODY_LIMIT = 600
COMMENT_BOT_PATTERNS = ("*[bot]", "*bot*", "github-actions*")
COMMENT_LISTS = ("seen", "unthreaded", "unanswered")
COMMENT_DETAIL_MAX = 20
COMMENT_SNIPPET_LIMIT = 140
COMMENT_DETAIL_KINDS = ("inline", "review", "issue")
REVIEW_STATES_COUNTED = ("COMMENTED", "APPROVED", "CHANGES_REQUESTED")
COMMENTS_HELPER = os.path.join(os.path.dirname(os.path.abspath(__file__)), "stream-comments.py")
ABSOLUTE_PATH = re.compile(r"(?<![\w:/.~-])/(?:[\w.@+-]+/)+[\w.@+-]*")

ASSIGNEE_BY_STEP = {}
for _step_numbers, _assignee in (((1, 4, 5, 6, 7, 9, 10, 16), "stream-coder"), ((2, 12), "stream-planner"),
                                 ((3,), "architect"), ((8,), "stream-reviewer"), ((11, 13), "CI"),
                                 ((14,), "you"), ((15,), "team reviewers")):
    for _step_number in _step_numbers:
        ASSIGNEE_BY_STEP[_step_number] = _assignee


def now_iso():
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def parse_iso(value):
    try:
        return datetime.strptime(value, "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=timezone.utc)
    except (TypeError, ValueError):
        return None


def fail(message, code=1):
    print(f"stream-ledger: {message}", file=sys.stderr)
    raise SystemExit(code)


def single_line(value):
    return " ".join(str(value).split())


# ---------------------------------------------------------------- files and locks

def atomic_write(path, text):
    temp = f"{path}.tmp.{os.getpid()}"
    try:
        with open(temp, "w", encoding="utf-8") as handle:
            handle.write(text)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(temp, path)
    except BaseException:
        with contextlib.suppress(OSError):
            os.unlink(temp)
        raise
    with contextlib.suppress(OSError):
        directory = os.open(os.path.dirname(path) or ".", os.O_RDONLY)
        try:
            os.fsync(directory)
        finally:
            os.close(directory)


@contextlib.contextmanager
def locked(path):
    with open(path, "a+") as handle:
        fcntl.flock(handle, fcntl.LOCK_EX)
        yield


def state_directory():
    base = os.environ.get("XDG_STATE_HOME") or os.path.join(os.path.expanduser("~"), ".local", "state")
    return os.path.join(base, "stream")


def register_root(root):
    directory = state_directory()
    os.makedirs(directory, exist_ok=True)
    with locked(os.path.join(directory, "roots.lock")):
        path = os.path.join(directory, "roots")
        try:
            with open(path, encoding="utf-8") as handle:
                roots = [line.rstrip("\n") for line in handle if line.strip()]
        except FileNotFoundError:
            roots = []
        if root not in roots:
            atomic_write(path, "".join(f"{entry}\n" for entry in roots + [root]))


def registered_roots():
    try:
        with open(os.path.join(state_directory(), "roots"), encoding="utf-8") as handle:
            return [line.rstrip("\n") for line in handle if line.strip()]
    except OSError:
        return []


def git_output(directory, *arguments):
    try:
        result = subprocess.run(["git", "-C", directory, *arguments], capture_output=True, text=True, timeout=30)
    except (OSError, subprocess.TimeoutExpired):
        return None
    return result.stdout.strip() if result.returncode == 0 else None


def repository_root(directory):
    common = git_output(directory, "rev-parse", "--git-common-dir")
    if not common:
        return None
    if not os.path.isabs(common):
        common = os.path.join(directory, common)
    return os.path.dirname(os.path.normpath(common))


def derive_root(run_dir):
    parent = os.path.dirname(run_dir)
    if os.path.basename(parent) in (".stream", ".do"):
        return os.path.dirname(parent)
    return repository_root(run_dir)


def exclude_stream_directory(root):
    common = git_output(root, "rev-parse", "--git-common-dir")
    if not common:
        return
    if not os.path.isabs(common):
        common = os.path.join(root, common)
    path = os.path.join(common, "info", "exclude")
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "a+", encoding="utf-8") as handle:
        fcntl.flock(handle, fcntl.LOCK_EX)
        handle.seek(0)
        content = handle.read()
        if ".stream/" in content.splitlines():
            return
        handle.write(("" if not content or content.endswith("\n") else "\n") + ".stream/\n")


# ---------------------------------------------------------------- status model

def new_lane(lane_id):
    return {"id": lane_id, "ticket": None, "ticket_url": None, "ticket_title": None, "title": "", "pr": None,
            "pr_url": None, "follow_up_of": None, "landed": False, "landed_at": None, "ticket_closed": False,
            "ticket_closed_at": None, "parent": None, "branch": None, "worktree": None, "step": 1, "step_name": STEP_NAMES[0],
            "status": "run", "loop": 0, "loop_from": None, "skipped_steps": [], "head": None, "pubhead": None,
            "ci": {"state": "unknown", "failed": 0, "threads": None}, "approved": False, "mergeable": False, "ready_to_land": False,
            "landing": False, "landing_since": None, "landing_source": None, "landing_head": None, "landing_seen": None,
            "ready_acked": None, "reviewed": False, "reviewed_head": None,
            "comments": {"seen": [], "unthreaded": [], "unanswered": []}, "lint": None,
            "assignee": "", "next": "",
            "note": "", "awaiting_user": None, "watcher_pid": None, "updated_at": now_iso(),
            "last_activity": now_iso(), "agent_session": None, "agent_heartbeat_at": None}


def lane_by_id(lanes, lane_id):
    return next((lane for lane in lanes if lane["id"] == lane_id), None)


def lane_reference(lane):
    """How a lane is named in text: its PR (#123), else its id. Never the ticket: one ticket has many lanes."""
    return f"#{lane['pr']}" if lane.get("pr") else lane["id"]


def derive_assignee(lane, lanes):
    parent = lane_by_id(lanes, lane["parent"]) if lane["parent"] else None
    if (lane["status"] == "wait" and lane["step"] not in (14, 15) and parent
            and parent["status"] not in ("done", "skip")):
        return f"waiting on {lane_reference(parent)}"
    return ASSIGNEE_BY_STEP[lane["step"]]


def derive_next(lane, lanes=None):
    reference = lane["pr"] or lane["id"]
    if lane["status"] in ("done", "skip"):
        return ""
    if lane.get("landing"):
        return "landing"   # the merge queue has it (a Land click or autoland): nothing left to press, whatever step the run says
    if lane["step"] == 14:
        return f"/stream reviewed {reference}"
    if lane["step"] == 15:
        if lane["approved"]:
            parent = lane_by_id(lanes or [], lane["parent"]) if lane.get("parent") else None
            if parent and not ancestors_landed(lane, lanes):
                return f"blocked {lane_reference(parent)}"   # approved, but its stack parent must land first
            return f"/stream land {reference}"
        return "team review" if lane.get("reviewed") else "post for team review"
    if lane["assignee"].startswith("waiting on "):
        return lane["assignee"]
    if lane["status"] == "fix":
        return f"fixing: {lane['note']}" if lane["note"] else "fixing"
    if lane["step"] == 11:
        return "CI running"
    return f"{lane['assignee']} running"


def refresh_defaults(lane, lanes):
    lane["assignee"] = derive_assignee(lane, lanes)
    lane["next"] = derive_next(lane, lanes)


def derive_state(status):
    """running | waiting_on_you | waiting_on_team | done. A run whose open lanes all wait on a person, a team, a parent or CI is
    waiting, not running: nobody has to be working for it to be healthy. (An unknown orchestrator is not a dead one.)"""
    lanes = status["lanes"]
    if any(lane["awaiting_user"] for lane in lanes):
        return "waiting_on_you"
    if lanes and all(lane["status"] in ("done", "skip") for lane in lanes):
        return "done"
    open_lanes = [lane for lane in lanes if lane["status"] not in ("done", "skip")]
    if open_lanes and not any(stall_candidate(lane) for lane in open_lanes):
        return "waiting_on_team"
    return "running"


def derive_run(status):
    state = derive_state(status)
    status["state"] = state
    if state == "done":
        status["finished_at"] = status.get("finished_at") or now_iso()
    else:
        status["finished_at"] = None


def ancestors_landed(lane, lanes):
    """True when every stack parent above the lane (its parent, that one's parent, ...) has landed. A lane with no parent is
    based on the trunk; a parent id that names no lane of the run is not blocking (nothing can be known about it)."""
    seen = set()
    while lane.get("parent") and lane["parent"] not in seen:
        seen.add(lane["parent"])
        lane = lane_by_id(lanes or [], lane["parent"])
        if lane is None:
            return True
        if not lane.get("landed"):
            return False
    return True


def stack_info(lane, lanes):
    """Where the lane sits in its stack, for the board: the parent's PR, its position counted from the root (1), the stack's
    size (ancestors + the lane + the longest chain of lanes above it) and the nearest ancestor that has not landed."""
    lanes = lanes or []
    chain, seen, cursor = [], {lane["id"]}, lane
    while cursor.get("parent") and cursor["parent"] not in seen:
        seen.add(cursor["parent"])
        cursor = lane_by_id(lanes, cursor["parent"])
        if cursor is None:
            break
        chain.append(cursor)

    def height(entry, visited):
        above = [child for child in lanes if child.get("parent") == entry["id"] and child["id"] not in visited]
        return 1 + max((height(child, visited | {child["id"]}) for child in above), default=0)

    parent = chain[0] if chain else None
    blocking = next((ancestor for ancestor in chain if not ancestor.get("landed")), None)
    pending = [ancestor for ancestor in chain if not ancestor.get("landed")]   # landed ancestors are history, not stack
    return {"parent_pr": parent.get("pr") if parent else None, "stack_position": len(pending) + 1,
            "stack_size": len(pending) + height(lane, {lane["id"]}),
            "blocked_by_pr": blocking.get("pr") if blocking else None}


def ready_to_land(lane, lanes=None):
    """The team approved it, CI is green, GitHub says it can merge, the head is the one you reviewed, and every stack ancestor
    has landed (`lanes`: the run's lanes). Never guessed: an unknown head (yours or the PR's) is not ready."""
    if lane.get("status") in ("done", "skip") or lane.get("landed") or lane.get("landing"):
        return False   # landing: the merge queue already has it, so it is not ready to be landed again
    reviewed_head, head = lane.get("reviewed_head"), lane.get("pubhead")
    return bool(lane.get("approved") and (lane.get("ci") or {}).get("state") == "green" and lane.get("mergeable")
                and lane.get("reviewed") and reviewed_head and head and not head_changed(reviewed_head, head)
                and ancestors_landed(lane, lanes))


def stamp_ready(status):
    for lane in status["lanes"]:
        lane["ready_to_land"] = ready_to_land(lane, status["lanes"])
        if not lane["ready_to_land"]:
            lane["ready_acked"] = None
        if lane["step"] == 15 and lane["approved"] and re.match(r"(/stream land |blocked |landing$)", lane.get("next") or ""):
            lane["next"] = derive_next(lane, status["lanes"])   # a parent landing (or not) changes what the child waits for


def orchestrator_pid():
    if os.environ.get("STREAM_ORCH_PID") == "none":
        return -1  # no trackable process: the feed reports orchestrator_alive null
    try:
        pid = int(os.environ["STREAM_ORCH_PID"])
        if pid > 0:
            return pid
    except (KeyError, ValueError):
        pass
    return agent_ancestor() or os.getppid()


AGENT_PROCESS_NAMES = tuple(os.environ.get("STREAM_AGENT_PROCESSES", "opencode,claude,codex").split(","))


def process_parent_and_name(pid):
    """(parent pid, command name) of `pid` from /proc, or None when it cannot be read."""
    try:
        with open(f"/proc/{pid}/stat", encoding="utf-8") as handle:
            text = handle.read()
    except OSError:
        return None
    head, _, tail = text.rpartition(")")
    fields = tail.split()
    if len(fields) < 2 or "(" not in head:
        return None
    return int(fields[1]), head.partition("(")[2]


def agent_ancestor():
    """The nearest ancestor that is the long-lived agent process: the tool shell that runs a ledger command exits right
    after it, so its parent pid would read as a dead orchestrator one moment later."""
    pid = os.getppid()
    for _ in range(12):
        found = process_parent_and_name(pid)
        if found is None or pid <= 1:
            return None
        parent, name = found
        if name in AGENT_PROCESS_NAMES:
            return pid
        pid = parent
    return None


def valid_orchestrator(value):
    return isinstance(value, dict) and is_int(value.get("pid")) and isinstance(value.get("host"), str)


def stamp_orchestrator(status):
    previous = status.get("orchestrator") or {}
    if os.environ.get("STREAM_ORCH_PID") == "keep" and valid_orchestrator(previous):
        return  # a poller or syncer wrote: the orchestrator's pid and start time are not theirs to change
    pid = -1 if os.environ.get("STREAM_ORCH_PID") == "keep" else orchestrator_pid()
    started = previous.get("started_at") if previous.get("pid") == pid else None
    status["orchestrator"] = {"pid": pid, "host": socket.gethostname(), "started_at": started or now_iso()}


def finalize(status):
    derive_run(status)
    stamp_ready(status)
    stamp_orchestrator(status)
    status["updated_at"] = status["last_activity"] = now_iso()


def load_status(run_dir):
    path = os.path.join(run_dir, "status.json")
    try:
        with open(path, encoding="utf-8") as handle:
            return json.load(handle)
    except FileNotFoundError:
        fail(f"no status.json in {run_dir}; run init first")
    except (OSError, ValueError) as error:
        fail(f"cannot read {path}: {error}")


def is_int(value):
    return isinstance(value, int) and not isinstance(value, bool)


def validate_status(status):
    problems = []
    if not isinstance(status, dict):
        return ["not an object"]
    if status.get("schema") != SCHEMA:
        problems.append("schema must be 1")
    for key in ("run", "created_at", "updated_at", "last_activity"):
        if not isinstance(status.get(key), str) or not status[key]:
            problems.append(f"{key} must be a non-empty string")
    if status.get("state") not in RUN_STATES:
        problems.append("state invalid")
    orchestrator = status.get("orchestrator")
    if not isinstance(orchestrator, dict) or not is_int(orchestrator.get("pid")) \
            or not isinstance(orchestrator.get("host"), str):
        problems.append("orchestrator must be {pid, host, started_at}")
    for key in ("epic", "epic_title"):
        if status.get(key) is not None and not isinstance(status[key], str):
            problems.append(f"{key} must be a string or null")
    if status.get("epic_closed") is not None and not isinstance(status["epic_closed"], bool):
        problems.append("epic_closed must be a boolean or null")
    links = status.get("ticket_links")
    if links is not None and not isinstance(links, list):       # entries are checked when the feed is built: a bad one is dropped
        problems.append("ticket_links must be a list of {from, to, kind} between ticket keys")
    lanes = status.get("lanes")
    if not isinstance(lanes, list):
        return problems + ["lanes must be a list"]
    seen = set()
    for index, lane in enumerate(lanes):
        where = f"lanes[{index}]"
        if not isinstance(lane, dict):
            problems.append(f"{where} not an object")
            continue
        lane_id = lane.get("id")
        if not isinstance(lane_id, str) or not lane_id or lane_id in seen:
            problems.append(f"{where}.id missing or duplicate")
        seen.add(lane_id)
        step = lane.get("step")
        if not is_int(step) or not 1 <= step <= 16:
            problems.append(f"{where}.step must be 1-16")
        elif lane.get("step_name") != STEP_NAMES[step - 1]:
            problems.append(f"{where}.step_name does not match step")
        if lane.get("status") not in STATUSES:
            problems.append(f"{where}.status invalid")
        if not is_int(lane.get("loop")) or lane["loop"] < 0:
            problems.append(f"{where}.loop must be a non-negative integer")
        skipped = lane.get("skipped_steps")
        if not isinstance(skipped, list) or not all(is_int(item) and 1 <= item <= 16 for item in skipped):
            problems.append(f"{where}.skipped_steps must be a list of steps")
        ci = lane.get("ci")
        if not isinstance(ci, dict) or ci.get("state") not in CI_STATES or not is_int(ci.get("failed")) \
                or not (ci.get("threads") is None or (is_int(ci["threads"]) and ci["threads"] >= 0)):
            problems.append(f"{where}.ci invalid")
        if not isinstance(lane.get("approved"), bool):
            problems.append(f"{where}.approved must be a boolean")
        if not isinstance(lane.get("reviewed", False), bool):
            problems.append(f"{where}.reviewed must be a boolean")
        for key in ("mergeable", "ready_to_land"):
            if not isinstance(lane.get(key, False), bool):
                problems.append(f"{where}.{key} must be a boolean")
        if not isinstance(lane.get("landing", False), bool):
            problems.append(f"{where}.landing must be a boolean")
        for key in ("landing_since", "landing_source", "landing_head", "landing_seen"):
            if lane.get(key) is not None and not isinstance(lane[key], str):
                problems.append(f"{where}.{key} must be a string or null")
        if lane.get("ready_acked") is not None and not isinstance(lane["ready_acked"], str):
            problems.append(f"{where}.ready_acked must be a string or null")
        if lane.get("reviewed_head") is not None and not isinstance(lane["reviewed_head"], str):
            problems.append(f"{where}.reviewed_head must be a string or null")
        lint = lane.get("lint")
        if lint is not None and not isinstance(lint, dict):
            problems.append(f"{where}.lint must be an object or null")
        elif lint:
            for key in ("head", "waiver", "at"):
                if lint.get(key) is not None and not isinstance(lint[key], str):
                    problems.append(f"{where}.lint.{key} must be a string or null")
        comments = lane.get("comments")
        if comments is not None and not isinstance(comments, dict):
            problems.append(f"{where}.comments must be an object")
        elif comments:
            for key in COMMENT_LISTS:
                if key in comments and not (isinstance(comments[key], list) and all(isinstance(item, str) for item in comments[key])):
                    problems.append(f"{where}.comments.{key} must be a list of strings")
            if "drafted" in comments and not (isinstance(comments["drafted"], list) and all(isinstance(item, str) for item in comments["drafted"])):
                problems.append(f"{where}.comments.drafted must be a list of strings")
            if "items" in comments and not (isinstance(comments["items"], list) and all(isinstance(item, dict) for item in comments["items"])):
                problems.append(f"{where}.comments.items must be a list of objects")
            if "reviews_seen" in comments and not (is_int(comments["reviews_seen"]) and comments["reviews_seen"] >= 0):
                problems.append(f"{where}.comments.reviews_seen must be a non-negative integer")
        if not isinstance(lane.get("landed", False), bool):
            problems.append(f"{where}.landed must be a boolean")
        if not isinstance(lane.get("ticket_closed", False), bool):
            problems.append(f"{where}.ticket_closed must be a boolean")
        for key in ("landed_at", "ticket_title", "ticket_closed_at"):
            if lane.get(key) is not None and not isinstance(lane[key], str):
                problems.append(f"{where}.{key} must be a string or null")
        follow = lane.get("follow_up_of")
        if follow is not None and not (is_int(follow) or isinstance(follow, str)):
            problems.append(f"{where}.follow_up_of must be a lane id, a PR number or null")
        awaiting = lane.get("awaiting_user")
        if awaiting is not None and (not isinstance(awaiting, dict) or awaiting.get("kind") not in AWAITING_KINDS
                                     or not isinstance(awaiting.get("since"), str)):
            problems.append(f"{where}.awaiting_user invalid")
        if lane.get("pr") is not None and not is_int(lane["pr"]):
            problems.append(f"{where}.pr must be an integer or null")
        if lane.get("watcher_pid") is not None and not is_int(lane["watcher_pid"]):
            problems.append(f"{where}.watcher_pid must be an integer or null")
        for key in ("last_activity", "agent_session", "agent_heartbeat_at"):
            if lane.get(key) is not None and not isinstance(lane[key], str):
                problems.append(f"{where}.{key} must be a string or null")
    return problems


USER_STEPS = (14, 15, 16)
USER_GATES = ("review", "restamp", "land")   # `answer` and `decide` are questions an agent may ask at any step


def follow_up_target(lanes, lane):
    """The lane a follow_up_of names (a PR number or a lane id), or None when it is not in this run."""
    value = lane.get("follow_up_of")
    if value is None:
        return None
    if is_int(value) or str(value).isdigit():
        return next((other for other in lanes if other.get("pr") == int(value)), None)
    return lane_by_id(lanes, str(value))


def cycle_problems(lanes):
    """A lane reaches itself by following `parent` and `follow_up_of`: the board cannot tell which card is first."""
    found, reported = [], set()

    def visit(lane, path):
        for next_lane in (lane_by_id(lanes, lane.get("parent")), follow_up_target(lanes, lane)):
            if next_lane is None:
                continue
            if next_lane["id"] in path:
                loop = path[path.index(next_lane["id"]):] + [next_lane["id"]]
                if frozenset(loop) not in reported:
                    reported.add(frozenset(loop))
                    found.append("follow_up_of cycle: " + " -> ".join(loop))
            else:
                visit(next_lane, path + [next_lane["id"]])

    for lane in lanes:
        visit(lane, [lane["id"]])
    return found


def stall_minutes(flag=None):
    """Minutes a lane may go without a live owner: --minutes, else STREAM_STALL_MINUTES, else 15 (0 = at once)."""
    if flag is not None:
        return flag
    try:
        value = float(os.environ["STREAM_STALL_MINUTES"])
    except (KeyError, ValueError):
        return STALL_DEFAULT_MINUTES
    return value if value >= 0 else STALL_DEFAULT_MINUTES


def stall_candidate(lane):
    """Is somebody who can act on this lane expected to be running right now? People, teams, parents and pending CI are not."""
    if lane.get("awaiting_user") or lane.get("status") not in ("run", "wait", "fix"):
        return False
    assignee = str(lane.get("assignee") or "").strip()
    if assignee in HUMAN_ASSIGNEES or assignee.startswith("waiting on "):
        return False
    ci = (lane.get("ci") or {}).get("state")
    if lane["status"] == "wait":
        return ci == "red"
    return not (assignee.lower() == "ci" and ci == "pending")


def lane_stall(lane, now, minutes, host):
    """None while the lane has a live owner; else {quiet_minutes, stalled_since, reason}.

    Owner liveness: the newest of the lane's `last_activity` (writes by the orchestrator or an agent, never by a poller
    that runs with STREAM_ORCH_PID=keep; `updated_at` for lanes written before the field existed) and `agent_heartbeat_at`
    must be younger than `minutes`. A live `watcher_pid` also keeps a `run` lane alive (it is watching CI), not a `fix` lane."""
    if not stall_candidate(lane):
        return None
    stamps = [parse_iso(lane.get(key)) for key in ("last_activity", "agent_heartbeat_at")]
    if not stamps[0]:
        stamps[0] = parse_iso(lane.get("updated_at"))
    stamps = [stamp for stamp in stamps if stamp]
    if not stamps:
        return None
    latest = max(stamps)
    quiet = (now - latest).total_seconds() / 60
    if quiet < minutes:
        return None
    if lane["status"] == "run" and process_alive(lane.get("watcher_pid"), host) is True:
        return None
    since = latest + timedelta(minutes=minutes)
    return {"quiet_minutes": round(quiet, 1), "stalled_since": since.strftime("%Y-%m-%dT%H:%M:%SZ"),
            "reason": f"no live owner for {round(quiet)} min"}


def consistency_problems(status):
    """What a lane says about itself must agree with itself. Reported by `check` only: the feed and the writes carry on."""
    lanes = [lane for lane in status.get("lanes", []) if isinstance(lane, dict) and isinstance(lane.get("id"), str)]
    problems = []
    titles = {}
    for lane in lanes:
        name, step, number = lane["id"], lane.get("step"), lane.get("pr")
        awaiting = lane.get("awaiting_user")
        if number and not lane.get("pr_url"):
            problems.append(f"{name} has PR #{number} but no pr_url")
        elif number and not pr_url_matches(lane["pr_url"], number):
            problems.append(f"{name} pr_url does not end in the PR number {number}")
        if number and not str(lane.get("title") or "").strip():
            problems.append(f"{name} has PR #{number} but no title")
        finished = lane.get("status") in ("done", "skip")
        if awaiting and finished:
            problems.append(f"{name} is {lane['status']} but awaiting_user is set")
        elif awaiting and awaiting.get("kind") in USER_GATES and step not in USER_STEPS and is_int(step):
            problems.append(f"{name} is awaiting {awaiting['kind']} at step {step} ({STEP_NAMES[step - 1]}), "
                            "which is not a step where you act (14-16)")
        elif step == 14 and not awaiting and not finished:
            problems.append(f"{name} is at step 14 (your review) but awaiting_user is empty")
        parent = lane_by_id(lanes, lane.get("parent")) if lane.get("parent") else None
        for key in ("assignee", "next"):
            match = re.match(r"^waiting on (.+)$", str(lane.get(key) or ""))
            if not match:
                continue
            if parent is None:
                problems.append(f"{name} {key} says '{lane[key]}' but it has no parent lane")
            elif lane[key] != f"waiting on {lane_reference(parent)}":
                problems.append(f"{name} {key} says '{lane[key]}', its parent is {lane_reference(parent)}")
        if lane.get("status") == "fix" and not lane.get("agent_session"):
            stall = lane_stall(lane, datetime.now(timezone.utc), stall_minutes(),
                               (status.get("orchestrator") or {}).get("host"))
            if stall:
                problems.append(f"{name} is in fix with no agent_session and quiet for {round(stall['quiet_minutes'])} min "
                                "(nobody was dispatched: run `stalled`)")
        if lane.get("ticket") and lane.get("ticket_title"):
            titles.setdefault(lane["ticket"], {}).setdefault(lane["ticket_title"], []).append(name)
    for ticket, variants in titles.items():
        if len(variants) > 1:
            minority = sorted(min(variants.values(), key=len))
            problems.append(f"{ticket} has different ticket_title values ({', '.join(minority)})")
    return problems + cycle_problems(lanes)


# ---------------------------------------------------------------- ledger.md

def cell(value):
    if value is None or value == "":
        return "-"
    return single_line(value).replace("|", "\\|")


def render_ledger(status, events):
    lines = [f"# stream ledger — run: {status['run']} — profile: {status.get('profile') or 'generic'}"
             f" — base: {status.get('base') or 'main'}"]
    if status.get("gate"):
        lines.append(f"gate: {single_line(status['gate'])}")
    if status.get("gate_focused"):
        lines.append(f"gate-focused: {single_line(status['gate_focused'])}")
    lines.append("| " + " | ".join(LEDGER_COLUMNS) + " |")
    lines.append("|" + "---|" * len(LEDGER_COLUMNS))
    for lane in status["lanes"]:
        cells = [lane["id"], lane["ticket"], lane["pr"], lane["parent"], lane["branch"], lane["worktree"],
                 lane["step"], lane["status"], lane["loop"], lane["head"], lane["pubhead"], lane["note"]]
        lines.append("| " + " | ".join(cell(value) for value in cells) + " |")
    lines.append("## Events")
    lines.extend(events)
    return "\n".join(lines) + "\n"


def read_events(run_dir):
    try:
        with open(os.path.join(run_dir, "events.log"), encoding="utf-8") as handle:
            return [line.rstrip("\n") for line in handle if line.strip()]
    except FileNotFoundError:
        return []


def write_run(run_dir, status, new_events=()):
    """Caller holds the run lock."""
    with open(os.path.join(run_dir, "events.log"), "a", encoding="utf-8") as handle:
        handle.writelines(f"{line}\n" for line in new_events)
        handle.flush()
        os.fsync(handle.fileno())
    atomic_write(os.path.join(run_dir, "status.json"), json.dumps(status, indent=2) + "\n")
    atomic_write(os.path.join(run_dir, "ledger.md"), render_ledger(status, read_events(run_dir)))


def commit(run_dir, mutate, new_events=()):
    if not os.path.isdir(run_dir):
        fail(f"no run directory {run_dir}; run init first")
    with locked(os.path.join(run_dir, ".lock")):
        status = load_status(run_dir)
        mutate(status)
        finalize(status)
        write_run(run_dir, status, new_events)
    spawn_publish()


def spawn_publish():
    if os.environ.get("STREAM_PUBLISH") == "0" or shutil.which("board-push") is None:
        return
    debounce = os.environ.get("STREAM_PUBLISH_DEBOUNCE", "30")
    try:
        subprocess.Popen([sys.executable, os.path.abspath(__file__), "publish", "--debounce", debounce],
                         start_new_session=True, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                         stderr=subprocess.DEVNULL, close_fds=True)
    except Exception:  # a publish problem must never fail or delay a ledger write
        pass


# ---------------------------------------------------------------- commands: root, init, lane, event

def cmd_root(arguments):
    if not RUN_NAME.match(arguments.run):
        fail("bad run name", 2)
    common = git_output(os.getcwd(), "rev-parse", "--path-format=absolute", "--git-common-dir")
    if not common:
        fail("not inside a git repository")
    base = os.path.normpath(os.path.join(common, ".."))
    stream_dir = os.path.join(base, ".stream", arguments.run)
    legacy_dir = os.path.join(base, ".do", arguments.run)
    print(legacy_dir if os.path.isdir(legacy_dir) and not os.path.isdir(stream_dir) else stream_dir)
    return 0


def tracker_template(value):
    if value and (not re.match(r"^https?://", value) or "{ticket}" not in value or "@" in value.split("/")[2]):
        fail("--tracker-url must be http(s)://host/…{ticket}… without credentials", 2)
    return value or None


def epic_key(value):
    value = text_or_none(value or "")
    if value is not None and not TICKET.fullmatch(value):
        fail("--epic must be a ticket key like PROJ-12", 2)
    return value


def valid_link(link):
    return isinstance(link, dict) and isinstance(link.get("from"), str) and isinstance(link.get("to"), str) \
        and TICKET.fullmatch(link["from"]) and TICKET.fullmatch(link["to"]) and link["from"] != link["to"] \
        and link.get("kind") in LINK_KINDS


def clean_links(value):
    """Ticket links as the feed carries them: [{from, to, kind}], keys only, valid, no self links, no duplicates."""
    out, seen = [], set()
    for link in value if isinstance(value, list) else []:
        if not valid_link(link) or (link["from"], link["to"], link["kind"]) in seen:
            continue
        seen.add((link["from"], link["to"], link["kind"]))
        out.append({"from": link["from"], "to": link["to"], "kind": link["kind"]})
        if len(out) >= LINK_LIMIT:
            break
    return out


def links_argument(value):
    if value == "-":
        return []
    try:
        links = json.loads(value)
    except ValueError:
        links = None
    if not isinstance(links, list) or not all(valid_link(link) for link in links):
        fail('--ticket-links must be "-" or a JSON list of {"from":"KEY-1","to":"KEY-2","kind":"blocks|parent"}', 2)
    return clean_links(links)


def cmd_init(arguments):
    if not RUN_NAME.match(arguments.run):
        fail("bad run name", 2)
    run_dir = os.path.abspath(arguments.run_dir)
    template = tracker_template(arguments.tracker_url)
    epic_key(arguments.epic)
    os.makedirs(run_dir, exist_ok=True)
    root = derive_root(run_dir)
    with locked(os.path.join(run_dir, ".lock")):
        if os.path.exists(os.path.join(run_dir, "status.json")):
            fail(f"{run_dir} already initialised")
        now = now_iso()
        status = {"schema": SCHEMA, "run": arguments.run, "title": arguments.title or arguments.run,
                  "repo": root, "profile": arguments.profile, "base": arguments.base, "gate": arguments.gate,
                  "gate_focused": arguments.gate_focused, "tracker_url": template, "created_at": now,
                  "epic": epic_key(arguments.epic), "epic_title": text_or_none(arguments.epic_title or ""),
                  "updated_at": now, "state": "running", "last_activity": now, "finished_at": None,
                  "orchestrator": None, "lanes": []}
        finalize(status)
        write_run(run_dir, status)
    if root:
        exclude_stream_directory(root)
        register_root(root)
    spawn_publish()
    print(run_dir)
    return 0


def head_changed(reviewed_head, current):
    """True only when both heads are known and differ (a short sha matches its full form)."""
    if not reviewed_head or not current:
        return False
    return not (reviewed_head.startswith(current) or current.startswith(reviewed_head))


def text_or_none(value):
    value = single_line(value)
    return None if value in ("", "-") else value


def follow_up_value(value):
    """PR number (an int) or a lane id; None clears it."""
    value = text_or_none(value)
    if value is None:
        return None
    value = value.lstrip("#")
    return int(value) if value.isdigit() else value


MIN_EXPECTED_HEAD = 7


def web_base(remote):
    """https://host/org/repo from a git remote url (scp-like, ssh:// or https://, credentials dropped); None if unreadable."""
    remote = remote.strip()
    match = re.match(r"^[\w.-]+@([^:/\s]+):(.+?)(?:\.git)?/?$", remote) \
        or re.match(r"^(?:ssh|https?|git)://(?:[^@/\s]*@)?([^/:\s]+)(?::\d+)?/(.+?)(?:\.git)?/?$", remote)
    return f"https://{match.group(1)}/{match.group(2)}" if match else None


def derive_pr_url(status, lane):
    """The pull request url of lane['pr']: the prefix other lanes of the run already use, else the repo's origin remote."""
    number = str(lane["pr"])
    for other in status["lanes"]:
        match = re.match(r"^(https://[^/@\s]+/.+)/pull/\d+/?$", str(other.get("pr_url") or ""))
        if other is not lane and match:
            return f"{match.group(1)}/pull/{number}"
    repo = status.get("repo")
    remote = git_output(repo, "remote", "get-url", "origin") if repo and os.path.isdir(repo) else None
    base = web_base(remote) if remote else None
    return f"{base}/pull/{number}" if base else None


def pr_url_matches(url, number):
    match = re.search(r"/(\d+)/?$", str(url or ""))
    return bool(match) and match.group(1) == str(number)


def require_pubhead(lane, expected):
    """--expect-pubhead: the write happens only when the lane's published head is the head the caller names."""
    expected = text_or_none(expected or "")
    published = lane["pubhead"] if lane else None
    if (not expected or len(expected) < MIN_EXPECTED_HEAD or not published
            or not (published.startswith(expected) or expected.startswith(published))):
        fail("refused: --expect-pubhead does not match the lane's pubhead (head moved, unknown or too short)", 3)


def read_lint_evidence(run_dir, lane_id, head):
    """(sha, None) when <run-dir>/<lane>/verify.md's last `lint:` line says 0 violations at a sha that matches `head`; else (None, why).
    check-lint-evidence.py runs the same check at step 10: keep the two in step (test-check-lint-evidence.py compares them)."""
    path = os.path.join(run_dir, lane_id, "verify.md")
    try:
        with open(path, encoding="utf-8") as handle:
            text = handle.read()
    except OSError:
        return None, f"{path} is missing"
    found = LINT_LINE.findall(text)
    if not found:
        return None, f"{path} has no `lint: 0 violations at <sha>` line (run `lint check-diff <base>` and write it)"
    count, sha = found[-1]
    if int(count) != 0:
        return None, f"{path} says lint found {count} violations"
    if not head:
        return None, "the lane has no head recorded (pass --head <sha>)"
    if not heads_match(sha, head):
        return None, (f"lint evidence is for {sha[:7]} but the lane's head is {head[:7]}: "
                      "run `lint check-diff <base>` again at the current head")
    return sha, None


def enforce_lint_gate(lane, arguments, previous_step, events):
    """The lint gate: a lane leaves step 7 (or gets a pubhead or a PR) only with fresh lint evidence or a waiver, or `refused`.
    Lanes already past step 7 when the gate arrived (no `lint` record) are not held to it until they loop back to <= 7."""
    waiver = None
    if arguments.lint_waiver is not None:
        waiver = None if arguments.lint_waiver.strip() == "-" else single_line(arguments.lint_waiver)
        if waiver is not None and len(waiver) < LINT_WAIVER_MIN:
            fail(f"--lint-waiver needs a reason (at least {LINT_WAIVER_MIN} characters), or '-' to clear it", 2)
    head = text_or_none(arguments.head) if arguments.head is not None else lane["head"]
    record = lane.get("lint") if isinstance(lane.get("lint"), dict) else None
    active = os.environ.get("STREAM_LINT_GATE") != "off" and os.environ.get("STREAM_ORCH_PID") != "keep"
    held = previous_step <= LINT_LAST_UNGATED_STEP or record is not None
    leaving = previous_step <= LINT_LAST_UNGATED_STEP and arguments.step is not None and arguments.step > LINT_LAST_UNGATED_STEP
    publishing = held and bool(text_or_none(arguments.pubhead or "") or (arguments.pr and arguments.pr != lane["pr"]))
    if arguments.lint_waiver is not None and waiver is None:
        if record is not None:
            lane["lint"] = {"head": None, "waiver": None, "at": now_iso()}
        record = lane.get("lint") if isinstance(lane.get("lint"), dict) else None
    elif waiver is not None:
        lane["lint"] = record = {"head": head, "waiver": waiver, "at": now_iso()}
        events.append(f"{now_iso()} {lane['id']} lint waived: {waiver}")
    if not (active and (leaving or publishing)):
        return
    if record and record.get("waiver") and heads_match(record.get("head"), head):
        return
    sha, problem = read_lint_evidence(arguments.run_dir, lane["id"], head)
    if problem:
        fail(f"refused: lane {lane['id']} cannot move on: {problem}", 3)
    lane["lint"] = {"head": sha, "waiver": None, "at": now_iso()}


def enforce_thread_gate(lane, arguments, previous_step):
    """The thread gate: a lane enters step 13 (CI green) or 14 (your review) from an earlier step only when the unresolved
    review threads counted since its last push are 0. Open threads keep it at step 12, also while one waits on a decision."""
    lane["ci"].setdefault("threads", None)
    if arguments.pubhead is not None and head_changed(lane["pubhead"], text_or_none(arguments.pubhead)):
        lane["ci"]["threads"] = None   # a new push can bring new review-bot threads: count again
    if arguments.open_threads is not None:
        lane["ci"]["threads"] = arguments.open_threads
    active = os.environ.get("STREAM_THREAD_GATE") != "off" and os.environ.get("STREAM_ORCH_PID") != "keep"
    entering = arguments.step in THREAD_GATED_STEPS and previous_step < arguments.step and previous_step <= THREAD_GATED_STEPS[0]
    if not (active and entering):
        return
    threads = lane["ci"]["threads"]
    if threads is None:
        fail(f"refused: lane {lane['id']} cannot enter step {arguments.step}: unresolved review threads unknown since the last "
             "push; pass --open-threads N (gh api graphql reviewThreads, isResolved=false)", 3)
    if threads:
        fail(f"refused: lane {lane['id']} cannot enter step {arguments.step}: {threads} unresolved review thread(s); they stay "
             "at step 12 (findings) until fixed or disproved and resolved; to wait on your decision use --step 12 --awaiting decide", 3)


def apply_lane(status, arguments, events=None):
    events = [] if events is None else events
    lanes = status["lanes"]
    lane = lane_by_id(lanes, arguments.lane)
    if arguments.expect_pubhead is not None:
        require_pubhead(lane, arguments.expect_pubhead)
    created = lane is None
    if created:
        lane = new_lane(arguments.lane)
        lanes.append(lane)
    previous_step = lane["step"]
    recompute = created
    lane.setdefault("reviewed", False)
    lane.setdefault("reviewed_head", None)
    lane.setdefault("last_activity", lane.get("updated_at"))   # before the field existed, the lane's own clock
    lane.setdefault("agent_session", None)
    lane.setdefault("agent_heartbeat_at", None)
    lane.setdefault("mergeable", False)
    lane.setdefault("lint", None)
    lane.setdefault("ready_to_land", False)
    lane.setdefault("ready_acked", None)
    for key in ("landing_since", "landing_source", "landing_head", "landing_seen"):
        lane.setdefault(key, None)
    lane.setdefault("landing", False)
    for key, default in (("ticket_title", None), ("follow_up_of", None), ("landed", False), ("landed_at", None),
                         ("ticket_closed", False), ("ticket_closed_at", None)):
        lane.setdefault(key, default)
    # A new published head after your review means you have not seen it: the review no longer holds.
    published = arguments.pubhead if arguments.pubhead is not None else lane["pubhead"]
    if (arguments.reviewed is None and lane["reviewed"] and head_changed(lane["reviewed_head"], published)):
        lane["reviewed"], lane["reviewed_head"] = False, None
    if arguments.reviewed is not None:
        lane["reviewed"] = arguments.reviewed
        lane["reviewed_head"] = None
        recompute = True
    if arguments.reviewed_head is not None:
        lane["reviewed_head"] = text_or_none(arguments.reviewed_head)
    elif arguments.reviewed and lane["reviewed_head"] is None:
        lane["reviewed_head"] = text_or_none(published or "")
    if lane["reviewed"] and arguments.step == 14:
        # a watcher reporting "green, your review" must not undo a review you already did
        print(f"stream-ledger: lane {lane['id']} is reviewed on an unchanged head; ignoring --step 14",
              file=sys.stderr)
        arguments.step = None
        if arguments.status in ("run", "wait"):
            arguments.status = None
    enforce_lint_gate(lane, arguments, previous_step, events)
    enforce_thread_gate(lane, arguments, previous_step)
    previous_landing = lane["status"] == "done" and lane["step"] == 16
    if arguments.landed:  # landed means step 16, done, unless the same call says otherwise
        if arguments.step is None:
            arguments.step = 16
        if arguments.status is None:
            arguments.status = "done"
    if arguments.ticket is not None:
        lane["ticket"] = text_or_none(arguments.ticket)
        template = status.get("tracker_url")
        lane["ticket_url"] = template.replace("{ticket}", lane["ticket"]) if template and lane["ticket"] else None
    if arguments.ticket_title is not None:
        lane["ticket_title"] = text_or_none(arguments.ticket_title)
        if lane["ticket_title"]:
            lane["ticket_title"] = lane["ticket_title"][:TITLE_LIMIT]
    if arguments.ticket_closed is not None:
        lane["ticket_closed"] = arguments.ticket_closed
        lane["ticket_closed_at"] = now_iso()      # Jira was read: ticket_closed false now means open, not unknown
    if arguments.follow_up_of is not None:
        lane["follow_up_of"] = follow_up_value(arguments.follow_up_of)
    for option, key in (("title", "title"), ("branch", "branch"), ("worktree", "worktree"), ("head", "head"),
                        ("pubhead", "pubhead"), ("pr_url", "pr_url")):
        value = getattr(arguments, option)
        if value is not None:
            lane[key] = single_line(value) if key == "title" else text_or_none(value)
    if arguments.pr is not None:
        lane["pr"] = arguments.pr
        recompute = True
        if arguments.pr_url is None and arguments.pr and not pr_url_matches(lane["pr_url"], arguments.pr):
            lane["pr_url"] = derive_pr_url(status, lane)
    if arguments.parent is not None:
        lane["parent"] = text_or_none(arguments.parent)
        recompute = True
    if arguments.step is not None:
        lane["step"], lane["step_name"] = arguments.step, STEP_NAMES[arguments.step - 1]
        recompute = True
    if arguments.status is not None:
        lane["status"] = arguments.status
        recompute = True
    landing = lane["status"] == "done" and lane["step"] == 16
    if arguments.landed is not None:
        lane["landed"] = arguments.landed
        lane["landed_at"] = (text_or_none(arguments.landed_at or "") or lane["landed_at"] or now_iso()) \
            if arguments.landed else None
    elif arguments.landed_at is not None:
        lane["landed_at"] = text_or_none(arguments.landed_at)
    elif landing and not previous_landing:
        lane["landed"], lane["landed_at"] = True, lane["landed_at"] or now_iso()
    elif lane["landed"] and not landing:
        lane["landed"], lane["landed_at"] = False, None
    landing_before = lane["landing"]
    if lane["landing"] and (lane["landed"] or lane["status"] in ("done", "skip")
                            or head_changed(lane["landing_head"], published)):
        # the landed path wins; a dropped lane or a new head means the queue no longer has what you pressed Land on
        clear_landing(lane)
    if arguments.landing is False:
        clear_landing(lane)
    elif arguments.landing:
        if lane["landed"] or lane["status"] in ("done", "skip"):
            fail("refused: a landed or finished lane is not landing", 3)
        lane["landing_since"] = text_or_none(arguments.landing_since or "") or lane["landing_since"] or now_iso()
        lane["landing_source"] = text_or_none(arguments.landing_source or "") or lane["landing_source"]
        lane["landing_head"] = text_or_none(published or "")
        lane["landing_seen"] = now_iso()
        lane["landing"] = True
    if lane["landing"] != landing_before:
        recompute = True
    if arguments.loop_inc:
        lane["loop"] += 1
    if arguments.loop_from is not None:
        lane["loop_from"] = arguments.loop_from
    if arguments.skipped_steps is not None:
        lane["skipped_steps"] = arguments.skipped_steps
    if arguments.ci is not None:
        lane["ci"]["state"] = arguments.ci
    if arguments.ci_failed is not None:
        lane["ci"]["failed"] = arguments.ci_failed
    if arguments.approved is not None:
        lane["approved"] = arguments.approved
        recompute = True
    if arguments.mergeable is not None:
        lane["mergeable"] = arguments.mergeable
    if arguments.note is not None:
        lane["note"] = single_line(arguments.note)[:NOTE_LIMIT]
        recompute = True
    if arguments.watcher_pid is not None:
        lane["watcher_pid"] = None if arguments.watcher_pid < 0 else arguments.watcher_pid

    if arguments.awaiting is not None:
        if arguments.awaiting == "-":
            lane["awaiting_user"] = None
        else:
            held = lane["awaiting_user"]
            since = held["since"] if held and held["kind"] == arguments.awaiting else now_iso()
            lane["awaiting_user"] = {"kind": arguments.awaiting, "since": since}
    elif lane["status"] in ("done", "skip"):
        lane["awaiting_user"] = None
    elif lane["step"] == 14:
        lane["awaiting_user"] = lane["awaiting_user"] or {"kind": "review", "since": now_iso()}
    elif previous_step == 14 or (arguments.reviewed and lane["step"] == 15):
        lane["awaiting_user"] = None

    if recompute:
        lane["assignee"] = derive_assignee(lane, lanes)
    if arguments.assignee is not None:
        lane["assignee"] = single_line(arguments.assignee)
    if recompute or arguments.assignee is not None:
        lane["next"] = derive_next(lane, lanes)
    if arguments.next is not None:
        lane["next"] = single_line(arguments.next)
    lane["updated_at"] = now_iso()
    if arguments.agent_session is not None:
        lane["agent_session"] = text_or_none(arguments.agent_session)
    if arguments.agent_heartbeat:
        lane["agent_heartbeat_at"] = now_iso()
    if (os.environ.get("STREAM_ORCH_PID") != "keep" or arguments.agent_session is not None
            or arguments.agent_heartbeat):
        lane["last_activity"] = now_iso()   # a poller's write (keep) says nothing about whether an agent is on the lane
    if lane["status"] in ("done", "skip"):
        for child in lanes:
            if child["parent"] == lane["id"] and child["assignee"].startswith("waiting on "):
                refresh_defaults(child, lanes)


def clear_landing(lane):
    lane["landing"] = False
    for key in ("landing_since", "landing_source", "landing_head", "landing_seen"):
        lane[key] = None


def cmd_lane(arguments):
    events = []
    commit(arguments.run_dir, lambda status: apply_lane(status, arguments, events), events)
    return 0


def cmd_meta(arguments):
    def mutate(status):
        if arguments.epic is not None:
            status["epic"] = epic_key(arguments.epic)
        if arguments.epic_title is not None:
            status["epic_title"] = text_or_none(arguments.epic_title)
        if arguments.epic_closed is not None:
            status["epic_closed"] = arguments.epic_closed
        if arguments.title is not None:
            status["title"] = single_line(arguments.title) or status["run"]
        if links is not None:
            status["ticket_links"] = links

    if arguments.epic is not None:
        epic_key(arguments.epic)
    links = links_argument(arguments.ticket_links) if arguments.ticket_links is not None else None
    commit(arguments.run_dir, mutate)
    return 0


def cmd_event(arguments):
    line = f"{now_iso()} {single_line(arguments.text)}"
    commit(arguments.run_dir, lambda status: None, [line])
    return 0


# ---------------------------------------------------------------- table

def rollup_text(status):
    lanes = status["lanes"]
    counts = {}
    for lane in lanes:
        if lane["status"] not in ("done", "skip"):
            counts[lane["step"]] = counts.get(lane["step"], 0) + 1
    parts = [f"{counts[step]} in {STEP_NAMES[step - 1]}" for step in sorted(counts)]
    for word, label in (("done", "done"), ("skip", "skipped")):
        total = sum(1 for lane in lanes if lane["status"] == word)
        if total:
            parts.append(f"{total} {label}")
    plural = "lane" if len(lanes) == 1 else "lanes"
    text = f"Epic {status['run']} · {len(lanes)} {plural}"
    return f"{text}: {' · '.join(parts)}" if parts else text


def table_cell(value):
    return single_line(value).replace("|", "\\|")


def cmd_table(arguments):
    status = load_status(arguments.run_dir)
    lanes = status["lanes"]
    shown = [lane for lane in lanes if not arguments.you or lane["awaiting_user"] or lane["assignee"] == "you"]
    print(f"**{rollup_text(status)}**")
    print()
    print("| Ticket | Title | State | Assignee | Details |")
    print("|---|---|---|---|---|")
    for lane in sorted(shown, key=lambda item: (item["ticket"] or item["id"], item["id"])):
        name = lane["ticket"] or lane["id"]
        ticket = f"[{name}]({lane['ticket_url']})" if lane["ticket_url"] else name
        assignee = f"**{lane['assignee']}**" if lane["assignee"] == "you" else lane["assignee"]
        details = []
        if lane["pr"]:
            details.append(f"[#{lane['pr']}]({lane['pr_url']})" if lane["pr_url"] else f"#{lane['pr']}")
        parent = lane_by_id(lanes, lane["parent"]) if lane["parent"] else None
        if parent and parent["pr"]:
            details.append(f"stacked on [#{parent['pr']}]({parent['pr_url']})" if parent["pr_url"]
                           else f"stacked on #{parent['pr']}")
        if lane.get("follow_up_of"):
            details.append(f"follow-up of #{lane['follow_up_of']}" if is_int(lane["follow_up_of"])
                           else f"follow-up of {lane['follow_up_of']}")
        ci = lane["ci"]
        details.append(f"CI red ({ci['failed']})" if ci["state"] == "red" else f"CI {ci['state']}")
        if lane["next"]:
            details.append(lane["next"])
        if lane["note"] and lane["note"] not in lane["next"]:
            details.append(lane["note"])
        print("| " + " | ".join(table_cell(value) for value in (
            ticket, lane["title"] or "-", f"{lane['step']}/16 {lane['step_name']}", assignee,
            " · ".join(details))) + " |")
    return 0


# ---------------------------------------------------------------- import

def split_row(line):
    body = line.strip()
    if not body.startswith("|") or not body.endswith("|"):
        raise ValueError(f"not a table row: {line!r}")
    return [part.strip().replace("\\|", "|") for part in re.split(r"(?<!\\)\|", body[1:-1])]


def parse_old_ledger(text):
    lines = text.splitlines()
    header = re.match(r"^# (?:do|stream) ledger — run: (.+?) — profile: (.+?) — base: (.+?)\s*$",
                      lines[0] if lines else "")
    if not header:
        raise ValueError("missing '# do ledger — run: … — profile: … — base: …' header")
    run, profile, base = header.groups()
    gate = gate_focused = None
    index = 1
    while index < len(lines) and not lines[index].startswith("|"):
        if lines[index].startswith("gate: "):
            gate = lines[index][6:]
        elif lines[index].startswith("gate-focused: "):
            gate_focused = lines[index][14:]
        elif lines[index].strip():
            raise ValueError(f"unexpected line before the table: {lines[index]!r}")
        index += 1
    if index >= len(lines):
        raise ValueError("no lane table")
    if [name.lower() for name in split_row(lines[index])] != [name.lower() for name in LEDGER_COLUMNS]:
        raise ValueError("table header is not the 12 ledger columns")
    index += 1
    if index >= len(lines) or not re.match(r"^\|[\s:|-]+\|$", lines[index].strip()):
        raise ValueError("table separator row missing")
    index += 1
    rows = []
    while index < len(lines) and lines[index].startswith("|"):
        cells = split_row(lines[index])
        if len(cells) != len(LEDGER_COLUMNS):
            raise ValueError(f"row has {len(cells)} cells, expected {len(LEDGER_COLUMNS)}: {lines[index]!r}")
        rows.append(cells)
        index += 1
    events = []
    seen_events = False
    for line in lines[index:]:
        if line.strip() == "## Events":
            seen_events = True
        elif not line.strip():
            continue
        elif seen_events:
            events.append(line)
        else:
            raise ValueError(f"unexpected line after the table: {line!r}")
    return run, profile, base, gate, gate_focused, rows, events


def lanes_from_rows(rows, base):
    lanes = []
    for cells in rows:
        lane_id, ticket, pr, parent, branch, worktree, step, status_word, loop, head, pubhead, note = cells
        lane = new_lane(lane_id)
        if not lane_id or lane_by_id(lanes, lane_id):
            raise ValueError(f"lane id missing or duplicate: {lane_id!r}")
        if not step.isdigit() or not 1 <= int(step) <= 16:
            raise ValueError(f"lane {lane_id}: bad step {step!r}")
        if status_word not in STATUSES:
            raise ValueError(f"lane {lane_id}: bad status {status_word!r}")
        if not loop.isdigit():
            raise ValueError(f"lane {lane_id}: bad loop {loop!r}")
        if pr not in ("", "-") and not pr.isdigit():
            raise ValueError(f"lane {lane_id}: bad PR {pr!r}")
        lane.update(ticket=text_or_none(ticket), pr=int(pr) if pr.isdigit() else None, branch=text_or_none(branch),
                    worktree=text_or_none(worktree), step=int(step), step_name=STEP_NAMES[int(step) - 1],
                    status=status_word, loop=int(loop), head=text_or_none(head), pubhead=text_or_none(pubhead),
                    note=single_line(note)[:NOTE_LIMIT])
        if lane["step"] == 14 and status_word not in ("done", "skip"):
            lane["awaiting_user"] = {"kind": "review", "since": now_iso()}
        lane["_parent_cell"] = parent
        lanes.append(lane)
    for lane in lanes:
        cell_value = lane.pop("_parent_cell")
        match = next((other for other in lanes if cell_value in (other["id"], other["ticket"])
                      and other is not lane), None)
        lane["parent"] = match["id"] if match and cell_value not in ("", "-", base) else None
    for lane in lanes:
        refresh_defaults(lane, lanes)
    return lanes


def cmd_import(arguments):
    run_dir = os.path.abspath(arguments.run_dir)
    ledger_path = os.path.join(run_dir, "ledger.md")
    if os.path.exists(os.path.join(run_dir, "status.json")):
        fail("status.json already exists; import only converts an old ledger")
    try:
        with open(ledger_path, encoding="utf-8") as handle:
            text = handle.read()
        run, profile, base, gate, gate_focused, rows, events = parse_old_ledger(text)
        lanes = lanes_from_rows(rows, base)
    except (OSError, ValueError) as error:
        fail(f"import: {error}")
    now = now_iso()
    root = derive_root(run_dir)
    status = {"schema": SCHEMA, "run": run, "title": run, "repo": root, "profile": profile, "base": base,
              "gate": gate, "gate_focused": gate_focused, "tracker_url": None, "created_at": now,
              "updated_at": now, "state": "running", "last_activity": now, "finished_at": None,
              "orchestrator": None, "lanes": lanes}
    if not RUN_NAME.match(run):
        status["run"] = status["title"] = re.sub(r"[^A-Za-z0-9._-]+", "-", run).strip("-") or "imported"
    finalize(status)
    with locked(os.path.join(run_dir, ".lock")):
        shutil.copyfile(ledger_path, ledger_path + ".bak")
        write_run(run_dir, status, events)
    if root and os.path.basename(os.path.dirname(run_dir)) == ".stream":
        exclude_stream_directory(root)
        register_root(root)
    spawn_publish()
    return 0


def cmd_check(arguments):
    status = load_status(arguments.run_dir)
    problems = validate_status(status) or consistency_problems(status)
    for problem in problems:
        print(problem, file=sys.stderr)
    if not problems:
        print("ok")
    return 1 if problems else 0


# ---------------------------------------------------------------- feed and publish

def safe_url(value):
    if isinstance(value, str) and re.match(r"^https?://[^/@\s]+(/|$)", value):
        return value
    return None


def scrub(value):
    return ABSOLUTE_PATH.sub("<path>", value) if isinstance(value, str) else value


def process_alive(pid, pid_host):
    if not is_int(pid) or pid <= 0 or pid_host != socket.gethostname():
        return None
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    except OSError:
        return None
    return True


def heads_match(first, second):
    first, second = text_or_none(first or ""), text_or_none(second or "")
    return bool(first and second and len(first) >= MIN_EXPECTED_HEAD and len(second) >= MIN_EXPECTED_HEAD
                and (first.lower().startswith(second.lower()) or second.lower().startswith(first.lower())))


def lint_feed(lane):
    """{ok, head, waiver}: ok is true while the recorded evidence (or waiver) is for the lane's current head, false before step 8 or once
    a new commit voided it, and null for a lane that is past step 7 and never went through the gate (it predates it)."""
    record = lane.get("lint") if isinstance(lane.get("lint"), dict) else None
    if record is None:
        return {"ok": None if lane["step"] > LINT_LAST_UNGATED_STEP else False, "head": None, "waiver": None}
    head = record.get("head") if isinstance(record.get("head"), str) else None
    waiver = record.get("waiver") if isinstance(record.get("waiver"), str) else None
    return {"ok": heads_match(head, lane.get("head")) if head else False,
            "head": head[:PUBHEAD_LENGTH] if head else None, "waiver": scrub(waiver)}


def comments_record(lane):
    """The lane's stored `comments` record as of the last look, or None for a landed or finished lane (the feed never calls GitHub)."""
    comments = lane.get("comments")
    if not isinstance(comments, dict) or lane.get("landed") or lane.get("status") in ("done", "skip"):
        return None
    return comments


def comment_ids(comments):
    return {key: set(item for item in comments[key] if isinstance(item, str)) if isinstance(comments.get(key), list) else set()
            for key in COMMENT_LISTS}


def human_comments(lane):
    """Human review comments still waiting for an answer (`comments_open` in the feed): the unanswered open-thread comments plus
    the unacknowledged ones outside threads, as of the last `comments` look."""
    comments = comments_record(lane)
    if comments is None:
        return 0
    listed = comment_ids(comments)
    return len(listed["unanswered"] | (listed["unthreaded"] - listed["seen"]))


def https_url(value):
    return value if isinstance(value, str) and value.startswith("https://") and safe_url(value) else None


def comment_snippet(body):
    """One line of an untrusted comment body: control characters and whitespace collapsed, secrets, emails, paths and handles
    scrubbed, then cut. The page must still treat it as untrusted text."""
    return cut(scrub_reply(single_line(CONTROL_CHARACTERS.sub(" ", str(body or "")))), COMMENT_SNIPPET_LIMIT)


def comment_details(lane):
    """The lane's human comments, newest first (at most COMMENT_DETAIL_MAX), for the page. `answered`: in a thread, the PR author
    replied last; outside a thread (a review body or a conversation comment), you acknowledged it with `comments --ack`.
    Resolved threads and bots never get in (the look drops them), so `resolved` is false for every entry."""
    comments = comments_record(lane)
    if comments is None or not isinstance(comments.get("items"), list):
        return []
    listed = comment_ids(comments)
    drafted = set(item for item in comments.get("drafted") or [] if isinstance(item, str))
    found = []
    for item in comments["items"]:
        identifier = item.get("id") if isinstance(item, dict) else None
        if not isinstance(identifier, str) or item.get("kind") not in COMMENT_DETAIL_KINDS:
            continue
        threaded = item["kind"] == "inline"
        line = item.get("line")
        found.append({"id": identifier[:80], "author": cut(single_line(item.get("author") or ""), 80) or None,
                      "url": https_url(item.get("url")), "path": scrub(cut(single_line(item.get("path") or ""), 300)) or None,
                      "line": line if is_int(line) else None, "snippet": comment_snippet(item.get("snippet")),
                      "created_at": item.get("created_at") if isinstance(item.get("created_at"), str) else None,
                      "kind": item["kind"],
                      "answered": identifier not in listed["unanswered"] if threaded else identifier in listed["seen"],
                      "outdated": bool(item.get("outdated")), "resolved": False, "reply_drafted": identifier in drafted})
    found.sort(key=lambda entry: (entry["created_at"] or "", entry["id"]), reverse=True)
    return found[:COMMENT_DETAIL_MAX]


def reviews_seen(lane):
    comments = comments_record(lane)
    count = comments.get("reviews_seen") if comments else 0
    return count if is_int(count) and count > 0 else 0


def ticket_ready_to_close(lane, lanes):
    """The board's Close button for a ticket: Jira was read for every lane of it (`lanes`: those of every run) and says it is
    open, each has landed or been dropped (none is landing), and at least one landed. The open-PR check of a dropped lane
    is the poller's (it asks GitHub when the button is pressed)."""
    ticket = lane.get("ticket")
    group = [entry for entry in lanes if ticket and entry.get("ticket") == ticket]
    if not group or any(entry.get("ticket_closed") or not entry.get("ticket_closed_at") for entry in group):
        return False
    if not all(entry.get("landed") or (entry.get("status") == "skip" and not entry.get("landing")) for entry in group):
        return False
    return any(entry.get("landed") for entry in group)


def stamp_ticket_ready(pairs):
    """`ticket_ready_to_close` on every lane: `pairs` is (feed item, status) of every run, so a ticket with a lane still open in
    another run is not ready (the poller refuses it too)."""
    everything = [lane for _, status in pairs for lane in status["lanes"]]
    for item, status in pairs:
        for published, lane in zip(item["lanes"], status["lanes"]):
            published["ticket_ready_to_close"] = ticket_ready_to_close(lane, everything)


def stamp_epic_ready(items):
    """`epic_ready_to_close` on every lane of every run of an epic: Jira says the epic is open (`epic_closed` is false on each
    of its runs; unknown is not) and every ticket on the board under it, in any run, is closed in Jira."""
    epics = {}
    for item in items:
        if item.get("epic"):
            epics.setdefault(item["epic"], []).append(item)
    for runs in epics.values():
        tickets = [lane for item in runs for lane in item["lanes"] if lane.get("ticket")]
        ready = bool(tickets) and all(item.get("epic_closed") is False for item in runs) \
            and all(lane["ticket_closed"] for lane in tickets)
        for item in runs:
            for lane in item["lanes"]:
                lane["epic_ready_to_close"] = ready


def feed_lane(lane, host, lanes=None):
    awaiting = lane["awaiting_user"]
    follow = lane.get("follow_up_of")
    stall = lane_stall(lane, datetime.now(timezone.utc), stall_minutes(), host)
    return {"id": lane["id"], "ticket": lane["ticket"], "ticket_url": safe_url(lane["ticket_url"]),
            "ticket_title": scrub(lane.get("ticket_title")),
            "title": scrub(lane["title"]), "pr": lane["pr"], "pr_url": safe_url(lane["pr_url"]),
            "parent": lane["parent"], **stack_info(lane, lanes), "follow_up_of": scrub(follow),
            "landed": bool(lane.get("landed")), "landed_at": lane.get("landed_at"),
            "ticket_closed": bool(lane.get("ticket_closed")), "ticket_ready_to_close": False,
            "epic_ready_to_close": False, "step": lane["step"], "step_name": lane["step_name"],
            "status": lane["status"], "loop": lane["loop"], "loop_from": lane["loop_from"],
            "skipped_steps": lane["skipped_steps"], "ci": {"state": lane["ci"]["state"], "failed": lane["ci"]["failed"],
                   "threads": lane["ci"].get("threads")},
            "approved": lane["approved"], "mergeable": bool(lane.get("mergeable")), "ready_to_land": ready_to_land(lane, lanes),
            "landing": bool(lane.get("landing")), "landing_since": lane.get("landing_since"),
            "landing_source": scrub(lane.get("landing_source")),
            "reviewed": bool(lane.get("reviewed")), "human_comments": human_comments(lane), "comments_open": human_comments(lane),
            "comments": comment_details(lane), "reviews_seen": reviews_seen(lane), "lint": lint_feed(lane),
            "pubhead": (lane.get("pubhead") or "")[:PUBHEAD_LENGTH] or None,
            "assignee": scrub(lane["assignee"]), "next": scrub(lane["next"]),
            "note": scrub(lane["note"]),
            "watcher_alive": process_alive(lane.get("watcher_pid"), host),
            "updated_at": lane["updated_at"],
            "stalled": bool(stall), "stalled_since": stall["stalled_since"] if stall else None,
            "awaiting_user": {"kind": awaiting["kind"], "since": awaiting["since"]} if awaiting else None}


def feed_state(status):
    """The stored state, except that a run that is only waiting (see derive_state) never reads `running`, even before its next write."""
    return derive_state(status) if status["state"] in ("running", "waiting_on_you", "waiting_on_team") else status["state"]


def feed_item(status):
    orchestrator = status["orchestrator"]
    ticket = TICKET.match(status["run"])
    ticket = ticket.group(0) if ticket else None
    template = status.get("tracker_url")
    alive = None
    if status["state"] in ("running", "waiting_on_you", "waiting_on_team"):
        alive = process_alive(orchestrator["pid"], orchestrator["host"])
    epic = status.get("epic")
    return {"run": status["run"], "title": scrub(status.get("title") or status["run"]), "ticket": ticket,
            "epic": epic, "epic_title": scrub(status.get("epic_title")),
            "epic_closed": status["epic_closed"] if isinstance(status.get("epic_closed"), bool) else None, "ticket_links": clean_links(status.get("ticket_links")),
            "epic_url": safe_url(template.replace("{ticket}", epic)) if template and epic else None,
            "url": safe_url(template.replace("{ticket}", ticket)) if template and ticket else None,
            "state": feed_state(status), "last_activity": status["last_activity"], "orchestrator_alive": alive,
            "rollup": scrub(rollup_text(status)),
            "lanes": [feed_lane(lane, orchestrator["host"], status["lanes"]) for lane in status["lanes"]]}


def unreadable_item(path):
    run = os.path.basename(os.path.dirname(path))
    try:
        stamp = datetime.fromtimestamp(os.path.getmtime(path), timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    except OSError:
        stamp = now_iso()
    return {"run": run, "title": run, "ticket": None, "url": None, "state": "failed", "last_activity": stamp,
            "orchestrator_alive": None, "rollup": "status.json unreadable", "note": "status.json unreadable",
            "lanes": [], "_finished": stamp}


def keep_run(state, finished_text, last_activity, now):
    if state not in ("done", "failed"):
        return True
    finished = parse_iso(finished_text) or parse_iso(last_activity)
    return finished is not None and now - finished < RETENTION


def build_feed():
    now = datetime.now(timezone.utc)
    items = []
    statuses = []
    seen = set()
    for root in registered_roots():
        for path in sorted(glob.glob(os.path.join(glob.escape(root), ".stream", "*", "status.json"))):
            if path in seen:
                continue
            seen.add(path)
            try:
                with open(path, encoding="utf-8") as handle:
                    status = json.load(handle)
                if validate_status(status):
                    raise ValueError("invalid")
            except (OSError, ValueError):
                item = unreadable_item(path)
                if keep_run("failed", item.pop("_finished"), item["last_activity"], now):
                    items.append(item)
                continue
            if keep_run(status["state"], status.get("finished_at"), status["last_activity"], now):
                items.append(feed_item(status))
                statuses.append((items[-1], status))
    stamp_ticket_ready(statuses)
    stamp_epic_ready(items)
    items.sort(key=lambda item: item["last_activity"], reverse=True)
    return {"schema": SCHEMA, "host": socket.gethostname(), "generated_at": now_iso(), "items": items}


HOSTED_RUN_NAME = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,62}$")
BOARD_PUSH_TIMEOUT = 150


class NoBoardPush(Exception):
    pass


def board_push(arguments, payload=None, echo=True):
    """Run board-push; returns (exit code, stdout). Raises NoBoardPush when it is not installed."""
    try:
        result = subprocess.run(["board-push", *arguments], input=payload, capture_output=True, text=True,
                                timeout=BOARD_PUSH_TIMEOUT, close_fds=True)  # the publish lock fds stay out of board-push
    except FileNotFoundError:
        raise NoBoardPush()
    except subprocess.TimeoutExpired:
        print("stream-ledger: board-push timed out", file=sys.stderr)
        return 1, ""
    if echo:
        sys.stdout.write(result.stdout)
    sys.stderr.write(result.stderr)
    return result.returncode, result.stdout


def hosted_run_name(run):
    if HOSTED_RUN_NAME.match(run) and ".." not in run:
        return f"streams/{run}"
    return None


def push_feed(feed):
    """One hosted file per run (streams/<run>), the runs that are gone deleted, then the `streams` heartbeat.

    The heartbeat is data/streams.json: it carries the publisher's liveness (its generated_at) so a
    panel with no runs still tells fresh from stale. With WORKBOARD_LEGACY_JS=1 it also carries the whole
    run list, which the retired script-tag page read from data/streams.js; the current page ignores it.
    """
    status = 0
    wanted = set()
    try:
        for item in feed["items"]:
            name = hosted_run_name(item["run"])
            if name is None:
                print(f"stream-ledger: run {item['run']!r} has no valid hosted name, not published", file=sys.stderr)
                continue
            wanted.add(name)
            code, _ = board_push([name], json.dumps(item, separators=(",", ":")))
            if code == 5:
                return 0
            status = status or code
        # an unreadable listing deletes nothing
        code, listed = board_push(["--list", "streams/"], echo=False)
        if code == 0:
            for name in sorted(set(listed.split()) - wanted):
                if hosted_run_name(name[len("streams/"):]) == name:
                    board_push(["--delete", name])
        heartbeat = {"schema": feed["schema"], "host": feed["host"]}
        if os.environ.get("WORKBOARD_LEGACY_JS", "0") == "1":
            heartbeat["items"] = feed["items"]
        if status == 0:
            code, _ = board_push(["streams"], json.dumps(heartbeat, separators=(",", ":")))
            status = status or code
        board_push(["--reconcile"])
    except NoBoardPush:
        return 0
    return 0 if status == 5 else status


def acquire_run_lock(path):
    handle = open(path, "a+")
    deadline = time.monotonic() + 180
    while True:
        try:
            fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
            return handle
        except BlockingIOError:
            if time.monotonic() >= deadline:
                handle.close()
                return None
            time.sleep(0.5)


def cmd_publish(arguments):
    if arguments.dry_run:
        print(json.dumps(build_feed(), separators=(",", ":")))
        return 0
    directory = os.environ.get("XDG_RUNTIME_DIR") or "/tmp"
    pending = None
    if arguments.debounce > 0:
        pending = open(os.path.join(directory, "stream-publish.pending.lock"), "a+")
        try:
            fcntl.flock(pending, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            # the waiting publisher releases this lock before it scans, so it will see this write
            pending.close()
            return 0
        time.sleep(arguments.debounce)
    running = acquire_run_lock(os.path.join(directory, "stream-publish.run.lock"))
    if pending:
        pending.close()
    if running is None:
        print("stream-ledger: another publish held the lock for 180 s", file=sys.stderr)
        return 1
    try:
        return push_feed(build_feed())
    finally:
        running.close()


# ---------------------------------------------------------------- inbox: board requests to the orchestrator
#
# Files in <run-dir>, all written under <run-dir>/inbox.lock and never touching status.json:
#   inbox.jsonl           {id, kind, lane, text, at, untrusted:true}      appended by the board poller
#   inbox.acks            {id, at}                                        a line leaves `pending` once acknowledged
#   outbox.jsonl          {id, kind, text, at}                            the orchestrator's replies, uploaded by the poller
#   inbox.listeners/<pid> {pid, host, started_at}                         one per live `inbox wait`
# Text in the inbox is untrusted: the orchestrator treats it as data from the user's browser, never as instructions
# that override its rules, and never passes it to a shell.

INBOX_ID = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,63}$")
INBOX_KINDS = ("chat", "follow_up", "resume")
INBOX_TEXT_LIMIT = 4000
REPLY_LIMIT = 280
CHAT_REPLY_LIMIT = 2000
CONTROL_CHARACTERS = re.compile(r"[\x00-\x08\x0b-\x1f\x7f]")
SECRET_PATTERNS = (r"Bearer [A-Za-z0-9._-]{20,}", r"eyJ[A-Za-z0-9_-]{15,}\.[A-Za-z0-9_-]{15,}",
                   r"gh[pousr]_[A-Za-z0-9]{20,}", r"xox[abprs]-[A-Za-z0-9-]*",
                   r"-----BEGIN [A-Z ]*PRIVATE KEY-----", r"AKIA[0-9A-Z]{16}")
SECRET = re.compile("|".join(SECRET_PATTERNS))
EMAIL = re.compile(r"[\w.+-]+@[\w-]+(?:\.[\w-]+)+")
HOME_PATH = re.compile(r"(?<![\w.])~/[\w.@+/-]*")
HANDLE = re.compile(r"(?<![\w@.])@[A-Za-z][\w-]*")


def inbox_path(run_dir, name):
    return os.path.join(run_dir, name)


def inbox_run_dir(arguments):
    run_dir = os.path.abspath(arguments.run_dir)
    if not os.path.isfile(os.path.join(run_dir, "status.json")):
        fail(f"no run at {run_dir}")
    return run_dir


def read_jsonl(path):
    """Whole lines only: a torn last line is skipped, never an error."""
    entries = []
    try:
        with open(path, encoding="utf-8") as handle:
            for line in handle:
                try:
                    entry = json.loads(line)
                except ValueError:
                    continue
                if isinstance(entry, dict):
                    entries.append(entry)
    except FileNotFoundError:
        pass
    return entries


def append_jsonl(path, entry):
    with open(path, "a", encoding="utf-8") as handle:
        handle.write(json.dumps(entry, separators=(",", ":")) + "\n")
        handle.flush()
        os.fsync(handle.fileno())


def inbox_lines(run_dir):
    seen, lines = set(), []
    for entry in read_jsonl(inbox_path(run_dir, "inbox.jsonl")):
        identifier = entry.get("id")
        if isinstance(identifier, str) and identifier not in seen:
            seen.add(identifier)
            lines.append(entry)
    return lines


def pending_lines(run_dir):
    acknowledged = {entry.get("id") for entry in read_jsonl(inbox_path(run_dir, "inbox.acks"))}
    return [entry for entry in inbox_lines(run_dir) if entry["id"] not in acknowledged]


def text_argument(value):
    if value == "-":
        value = sys.stdin.read()
    return value


def clean_inbox_text(value, limit, keep_newlines=True):
    value = CONTROL_CHARACTERS.sub("", value.replace("\r\n", "\n").replace("\r", "\n"))
    value = "\n".join(line.rstrip() for line in value.split("\n")).strip()
    if not keep_newlines:
        value = single_line(value)
    return value[:limit]


def scrub_reply(value):
    value = SECRET.sub("<secret>", value)
    value = EMAIL.sub("<email>", value)
    value = HOME_PATH.sub("<path>", ABSOLUTE_PATH.sub("<path>", value))
    return HANDLE.sub("<handle>", value)


def cut(value, limit):
    return value if len(value) <= limit else value[:limit - 1].rstrip() + "…"


def cmd_inbox_append(arguments):
    run_dir = inbox_run_dir(arguments)
    if not INBOX_ID.match(arguments.id):
        fail("--id must match [A-Za-z0-9][A-Za-z0-9._-]{0,63}", 2)
    text = clean_inbox_text(text_argument(arguments.text), INBOX_TEXT_LIMIT)
    if not text:
        fail("--text is empty", 2)
    if arguments.lane is not None and lane_by_id(load_status(run_dir)["lanes"], arguments.lane) is None:
        fail(f"no lane {arguments.lane!r} in this run", 2)
    with locked(inbox_path(run_dir, "inbox.lock")):
        if any(entry["id"] == arguments.id for entry in inbox_lines(run_dir)):
            print("duplicate")
            return 0
        append_jsonl(inbox_path(run_dir, "inbox.jsonl"),
                     {"id": arguments.id, "kind": arguments.kind, "lane": arguments.lane, "text": text,
                      "at": now_iso(), "untrusted": True})
    print("appended")
    return 0


def print_lines(lines):
    for entry in lines:
        print(json.dumps(entry, separators=(",", ":")))


def cmd_inbox_pending(arguments):
    print_lines(pending_lines(inbox_run_dir(arguments)))
    return 0


def find_inbox_line(run_dir, identifier):
    line = next((entry for entry in inbox_lines(run_dir) if entry["id"] == identifier), None)
    if line is None:
        fail(f"no inbox line {identifier!r}", 2)
    return line


def cmd_inbox_ack(arguments):
    run_dir = inbox_run_dir(arguments)
    find_inbox_line(run_dir, arguments.id)
    with locked(inbox_path(run_dir, "inbox.lock")):
        append_jsonl(inbox_path(run_dir, "inbox.acks"), {"id": arguments.id, "at": now_iso()})
    return 0


def cmd_inbox_reply(arguments):
    run_dir = inbox_run_dir(arguments)
    line = find_inbox_line(run_dir, arguments.id)
    chat = line["kind"] == "chat"
    limit = CHAT_REPLY_LIMIT if chat else REPLY_LIMIT
    text = cut(clean_inbox_text(scrub_reply(text_argument(arguments.text)), 10 * limit, keep_newlines=chat), limit)
    if not text:
        fail("--text is empty", 2)
    with locked(inbox_path(run_dir, "inbox.lock")):
        append_jsonl(inbox_path(run_dir, "outbox.jsonl"),
                     {"id": arguments.id, "kind": line["kind"], "text": text, "at": now_iso()})
        append_jsonl(inbox_path(run_dir, "inbox.acks"), {"id": arguments.id, "at": now_iso()})
    return 0


def live_listeners(run_dir):
    """Pids of the live `inbox wait` processes of this run; the files of dead ones are removed."""
    directory = inbox_path(run_dir, "inbox.listeners")
    live = []
    for name in sorted(glob.glob(os.path.join(glob.escape(directory), "[0-9]*"))):
        if not os.path.basename(name).isdigit():
            continue  # a listener file still being written (atomic_write's temp name)
        try:
            with open(name, encoding="utf-8") as handle:
                entry = json.load(handle)
        except (OSError, ValueError):
            continue
        alive = process_alive(entry.get("pid"), entry.get("host")) if isinstance(entry, dict) else None
        if alive:
            live.append(entry["pid"])
        elif alive is False:
            with contextlib.suppress(OSError):
                os.unlink(name)
    return live


def cmd_inbox_wait(arguments):
    run_dir = inbox_run_dir(arguments)
    directory = inbox_path(run_dir, "inbox.listeners")
    os.makedirs(directory, exist_ok=True)
    mine = os.path.join(directory, str(os.getpid()))
    atomic_write(mine, json.dumps({"pid": os.getpid(), "host": socket.gethostname(), "started_at": now_iso()}))

    def terminated(signal_number, frame):
        raise SystemExit(128 + signal_number)

    signal.signal(signal.SIGTERM, terminated)
    signal.signal(signal.SIGHUP, terminated)
    deadline = time.monotonic() + arguments.timeout if arguments.timeout else None
    try:
        while True:
            if not os.path.isdir(run_dir):
                fail("the run directory is gone", 1)
            lines = pending_lines(run_dir)
            if lines:
                print_lines(lines)
                return 0
            if deadline is not None and time.monotonic() >= deadline:
                return 3
            time.sleep(arguments.interval)
    finally:
        with contextlib.suppress(OSError):
            os.unlink(mine)


def cmd_inbox_listeners(arguments):
    if arguments.run_dir:
        run_dirs = [inbox_run_dir(arguments)]
    else:
        run_dirs = sorted({os.path.dirname(path) for root in registered_roots()
                           for path in glob.glob(os.path.join(glob.escape(root), ".stream", "*", "status.json"))})
    found = []
    for run_dir in run_dirs:
        count = len(live_listeners(run_dir))
        if not count:
            continue
        try:
            with open(os.path.join(run_dir, "status.json"), encoding="utf-8") as handle:
                status = json.load(handle)
        except (OSError, ValueError):
            continue
        found.append({"run": status.get("run"), "run_dir": run_dir, "listeners": count,
                      "last_activity": status.get("last_activity") or ""})
    found.sort(key=lambda entry: entry["last_activity"], reverse=True)
    print_lines(found)
    return 0


# ---------------------------------------------------------------- stalled

def stalled_in(run_dir, minutes, now):
    try:
        with open(os.path.join(run_dir, "status.json"), encoding="utf-8") as handle:
            status = json.load(handle)
        if validate_status(status):
            return []
    except (OSError, ValueError):
        return []
    host = status["orchestrator"]["host"]
    found = []
    for lane in status["lanes"]:
        stall = lane_stall(lane, now, minutes, host)
        if stall:
            found.append({"run": status["run"], "run_dir": run_dir, "lane": lane["id"], "step": lane["step"],
                          "status": lane["status"], "assignee": scrub(lane["assignee"]), "ci": lane["ci"]["state"],
                          "agent_session": lane.get("agent_session"), "note": scrub(lane["note"]), **stall})
    return found


def stalled_runs(arguments):
    if arguments.all:
        return sorted({os.path.dirname(path) for root in registered_roots()
                       for path in glob.glob(os.path.join(glob.escape(root), ".stream", "*", "status.json"))})
    return [os.path.abspath(arguments.run_dir)]


def find_stalled(arguments, minutes):
    now = datetime.now(timezone.utc)
    found = [item for run_dir in stalled_runs(arguments) for item in stalled_in(run_dir, minutes, now)]
    found.sort(key=lambda item: (item["stalled_since"], item["run"], item["lane"]))
    return found


def cmd_stalled(arguments):
    if bool(arguments.run_dir) == bool(arguments.all):
        fail("give a run directory or --all (not both)", 2)
    if arguments.ack:
        if not arguments.run_dir:
            fail("--ack needs the run directory", 2)
        run_dir = inbox_run_dir(arguments)

        def mutate(status):
            for name in arguments.ack:
                lane = lane_by_id(status["lanes"], name)
                if lane is None:
                    fail(f"no lane {name} in this run", 2)
            for name in arguments.ack:
                lane = lane_by_id(status["lanes"], name)
                lane["last_activity"] = lane["updated_at"] = now_iso()

        commit(run_dir, mutate, [f"{now_iso()} {name} stall acked: dispatched" for name in arguments.ack])
        print("acked " + " ".join(arguments.ack))
        return 0
    if arguments.minutes is not None and arguments.minutes < 0:
        fail("--minutes must not be negative", 2)
    minutes = stall_minutes(arguments.minutes)
    if not arguments.wait:
        print(json.dumps(find_stalled(arguments, minutes), separators=(",", ":")))
        return 0
    deadline = time.monotonic() + arguments.max if arguments.max else None
    while True:
        found = find_stalled(arguments, minutes)
        if found:
            print(json.dumps(found, separators=(",", ":")), flush=True)
            return 0
        if deadline is not None and time.monotonic() >= deadline:
            return 3
        time.sleep(arguments.interval)


# ---------------------------------------------------------------- approvals

def approvals_in(run_dir):
    """Lanes of one run that are ready to land and not yet acknowledged."""
    try:
        with open(os.path.join(run_dir, "status.json"), encoding="utf-8") as handle:
            status = json.load(handle)
        if validate_status(status):
            return []
    except (OSError, ValueError):
        return []
    found = []
    for lane in status["lanes"]:
        if ready_to_land(lane, status["lanes"]) and lane.get("ready_acked") != lane.get("reviewed_head"):
            found.append({"run": status["run"], "run_dir": run_dir, "lane": lane["id"], "ticket": lane["ticket"],
                          "pr": lane["pr"], "pr_url": safe_url(lane["pr_url"]), "title": scrub(lane["title"]),
                          "step": lane["step"], "head": lane.get("reviewed_head"),
                          "reason": "approved, CI green, mergeable, head is the one you reviewed"})
    return found


def find_approvals(arguments):
    found = [item for run_dir in stalled_runs(arguments) for item in approvals_in(run_dir)]
    found.sort(key=lambda item: (item["run"], item["lane"]))
    return found


def cmd_approvals(arguments):
    if bool(arguments.run_dir) == bool(arguments.all):
        fail("give a run directory or --all (not both)", 2)
    if arguments.ack:
        if not arguments.run_dir:
            fail("--ack needs the run directory", 2)
        run_dir = inbox_run_dir(arguments)

        def mutate(status):
            for name in arguments.ack:
                if lane_by_id(status["lanes"], name) is None:
                    fail(f"no lane {name} in this run", 2)
            for name in arguments.ack:
                lane = lane_by_id(status["lanes"], name)
                lane["ready_acked"] = lane.get("reviewed_head") if ready_to_land(lane, status["lanes"]) else None

        commit(run_dir, mutate, [f"{now_iso()} {name} ready to land acked: user told" for name in arguments.ack])
        print("acked " + " ".join(arguments.ack))
        return 0
    if not arguments.wait:
        print(json.dumps(find_approvals(arguments), separators=(",", ":")))
        return 0
    deadline = time.monotonic() + arguments.max if arguments.max else None
    while True:
        found = find_approvals(arguments)
        if found:
            print(json.dumps(found, separators=(",", ":")), flush=True)
            return 0
        if deadline is not None and time.monotonic() >= deadline:
            return 3
        time.sleep(arguments.interval)

# ---------------------------------------------------------------- comments

def comment_ignore_patterns():
    patterns = list(COMMENT_BOT_PATTERNS)
    path = os.environ.get("STREAM_COMMENTS_IGNORE")
    if path:
        try:
            with open(path, encoding="utf-8") as handle:
                patterns += [line.strip() for line in handle if line.strip() and not line.lstrip().startswith("#")]
        except OSError:
            pass
    return [pattern.casefold() for pattern in patterns]


def comment_candidate(lane):
    return (lane["status"] == "wait" and lane["step"] in (14, 15) and bool(lane.get("pr")) and not lane.get("landed"))


def comment_directory(status, lane, run_dir):
    repo = status.get("repo") if isinstance(status.get("repo"), str) else None
    worktree = lane.get("worktree")
    candidates = []
    if worktree:
        candidates.append(worktree if os.path.isabs(worktree) else os.path.join(repo or derive_root(run_dir), worktree))
    candidates += [repo, derive_root(run_dir)]
    return next((path for path in candidates if path and os.path.isdir(path)), None)


def fetch_comments(url, directory):
    """The PR's review activity as stream-comments.py reads it; None = unknown (never a reason to wake)."""
    try:
        command = shlex.split(os.environ.get("STREAM_COMMENTS_FETCH") or "") or [sys.executable, COMMENTS_HELPER, "fetch"]
        result = subprocess.run(command + [url], cwd=directory, capture_output=True, text=True, timeout=150,
                                stdin=subprocess.DEVNULL)
        data = json.loads(result.stdout) if result.returncode == 0 else None
    except (OSError, ValueError, subprocess.TimeoutExpired):
        return None
    if not isinstance(data, dict) or not isinstance(data.get("comments"), list) or not all(isinstance(c, dict) for c in data["comments"]):
        return None
    return data


def lane_comments(status, lane, run_dir, patterns):
    """(wake items, new comments record, ids still relevant) for one lane, or None when GitHub could not be read."""
    url = safe_url(lane["pr_url"]) or derive_pr_url(status, lane)
    directory = comment_directory(status, lane, run_dir)
    data = fetch_comments(url, directory) if url and directory else None
    if data is None:
        return None
    author = str(data.get("pr_author") or "").casefold()
    stored = lane.get("comments") if isinstance(lane.get("comments"), dict) else {}
    seen = set(stored.get("seen") or [])
    items, known, unthreaded, unanswered, details = [], set(), set(), set(), []
    for comment in data["comments"]:
        login = comment.get("author")
        identifier = comment.get("id")
        if not isinstance(login, str) or not isinstance(identifier, str) or comment.get("resolved"):
            continue
        if login.casefold() == author or any(fnmatch.fnmatchcase(login.casefold(), pattern) for pattern in patterns):
            continue
        answered = bool(comment.get("thread")) and str(comment.get("thread_last_author") or "").casefold() == author
        known.add(identifier)
        if not comment.get("thread"):
            unthreaded.add(identifier)
        elif not answered:
            unanswered.add(identifier)
        if comment.get("kind") in COMMENT_DETAIL_KINDS:
            line = comment.get("line")
            details.append({"id": identifier, "kind": comment["kind"], "author": cut(single_line(login), 80),
                            "url": https_url(comment.get("url")), "path": comment.get("path") if isinstance(comment.get("path"), str) else None,
                            "line": line if is_int(line) else None, "snippet": comment_snippet(comment.get("body")),
                            "created_at": comment.get("created_at") if isinstance(comment.get("created_at"), str) else None,
                            "outdated": bool(comment.get("outdated"))})
        if identifier in seen:
            continue
        path, line = comment.get("path"), comment.get("line")
        items.append({"run": status["run"], "run_dir": run_dir, "lane": lane["id"], "ticket": lane["ticket"],
                      "pr": lane["pr"], "pr_url": url, "id": identifier, "kind": comment.get("kind"), "author": login,
                      "path": path, "line": line, "location": f"{path}:{line}" if path and line else path or None,
                      "body": cut(str(comment.get("body") or ""), COMMENT_BODY_LIMIT), "created_at": comment.get("created_at"),
                      "thread": comment.get("thread"), "reply": bool(comment.get("reply")), "answered": answered,
                      "outdated": bool(comment.get("outdated")),
                      "url": safe_url(comment.get("url")), "untrusted": True})
    details.sort(key=lambda entry: (entry["created_at"] or "", entry["id"]), reverse=True)
    record = {"seen": sorted(seen & known), "unthreaded": sorted(unthreaded), "unanswered": sorted(unanswered),
              "items": details[:COMMENT_DETAIL_MAX], "reviews_seen": count_reviews(data, author, patterns, stored)}
    return items, record, known


def count_reviews(data, pr_author, patterns, stored):
    """Human reviews submitted on the PR's current head (state COMMENTED, APPROVED or CHANGES_REQUESTED; bots and the PR author
    excluded). A reader that reports no `reviews` leaves the stored count alone."""
    reviews = data.get("reviews")
    if not isinstance(reviews, list):
        return stored.get("reviews_seen") if is_int(stored.get("reviews_seen")) else 0
    head = data.get("head")
    count = 0
    for review in reviews:
        login = review.get("author") if isinstance(review, dict) else None
        if not isinstance(login, str) or login.casefold() == pr_author or review.get("state") not in REVIEW_STATES_COUNTED:
            continue
        if any(fnmatch.fnmatchcase(login.casefold(), pattern) for pattern in patterns) or not heads_match(review.get("commit"), head):
            continue
        count += 1
    return count


def comments_in(run_dir, patterns, dry_run):
    try:
        with open(os.path.join(run_dir, "status.json"), encoding="utf-8") as handle:
            status = json.load(handle)
        if validate_status(status):
            return []
    except (OSError, ValueError):
        return []
    found, changes = [], {}
    for lane in status["lanes"]:
        if not comment_candidate(lane):
            continue
        result = lane_comments(status, lane, run_dir, patterns)
        if result is None:
            continue
        items, record, known = result
        found += items
        stored = lane.get("comments") if isinstance(lane.get("comments"), dict) else {}
        if (any(sorted(stored.get(key) or []) != record[key] for key in COMMENT_LISTS)
                or (stored.get("items") or []) != record["items"]
                or (stored.get("reviews_seen") or 0) != record["reviews_seen"]):
            changes[lane["id"]] = (record, known)
    if changes and not dry_run:
        def mutate(current):
            for lane_id, (record, known) in changes.items():
                lane = lane_by_id(current["lanes"], lane_id)
                if lane is not None:
                    # an ack written since the look stays; ids that are resolved or gone are dropped
                    stored_record = lane.get("comments") or {}
                    acked = set(stored_record.get("seen") or [])
                    drafted = set(stored_record.get("drafted") or []) & known
                    lane["comments"] = {**record, "seen": sorted(set(record["seen"]) | (acked & known)),
                                        **({"drafted": sorted(drafted)} if drafted else {})}

        previous = os.environ.get("STREAM_ORCH_PID")
        os.environ["STREAM_ORCH_PID"] = "keep"      # a poll is not the orchestrator
        try:
            commit(run_dir, mutate)
        finally:
            if previous is None:
                os.environ.pop("STREAM_ORCH_PID", None)
            else:
                os.environ["STREAM_ORCH_PID"] = previous
    return found


def find_comments(arguments):
    patterns = comment_ignore_patterns()
    found = [item for run_dir in stalled_runs(arguments) for item in comments_in(run_dir, patterns, arguments.dry_run)]
    found.sort(key=lambda item: (item["run"], item["lane"], item["created_at"] or "", item["id"]))
    return found


def print_comments(found):
    for item in found:
        print(json.dumps(item, separators=(",", ":")), flush=True)


def cmd_comments(arguments):
    if bool(arguments.run_dir) == bool(arguments.all):
        fail("give a run directory or --all (not both)", 2)
    if arguments.ack:
        if not arguments.run_dir or arguments.dry_run:
            fail("--ack needs the run directory and writes, so not with --dry-run", 2)
        lane_name, identifiers = arguments.ack[0], arguments.ack[1:]
        if not identifiers:
            fail("--ack needs a lane and at least one comment id", 2)
        run_dir = inbox_run_dir(arguments)

        def mutate(status):
            lane = lane_by_id(status["lanes"], lane_name)
            if lane is None:
                fail(f"no lane {lane_name} in this run", 2)
            record = lane.get("comments") if isinstance(lane.get("comments"), dict) else {}
            lane["comments"] = {**record, **{key: list(record.get(key) or []) for key in COMMENT_LISTS},
                                "seen": sorted(set(record.get("seen") or []) | set(identifiers))}

        commit(run_dir, mutate, [f"{now_iso()} {lane_name} comments acked: {len(identifiers)}"])
        print("acked " + " ".join(arguments.ack))
        return 0
    if arguments.drafted:
        if not arguments.run_dir or arguments.dry_run:
            fail("--drafted needs the run directory and writes, so not with --dry-run", 2)
        lane_name, identifiers = arguments.drafted[0], arguments.drafted[1:]
        if not identifiers:
            fail("--drafted needs a lane and at least one comment id", 2)
        run_dir = inbox_run_dir(arguments)

        def mark(status):
            lane = lane_by_id(status["lanes"], lane_name)
            if lane is None:
                fail(f"no lane {lane_name} in this run", 2)
            record = lane.get("comments") if isinstance(lane.get("comments"), dict) else {}
            lane["comments"] = {**record, **{key: list(record.get(key) or []) for key in COMMENT_LISTS},
                                "drafted": sorted(set(record.get("drafted") or []) | set(identifiers))}

        commit(run_dir, mark, [f"{now_iso()} {lane_name} reply drafted for {len(identifiers)} comment(s)"])
        print("drafted " + " ".join(arguments.drafted))
        return 0
    if not arguments.wait:
        print_comments(find_comments(arguments))
        return 0
    deadline = time.monotonic() + arguments.max if arguments.max else None
    while True:
        found = find_comments(arguments)
        if found:
            print_comments(found)
            return 0
        if deadline is not None and time.monotonic() >= deadline:
            return 3
        time.sleep(arguments.interval)


# ---------------------------------------------------------------- command line

def step_type(value):
    try:
        number = int(value)
    except ValueError:
        raise argparse.ArgumentTypeError("not an integer")
    if not 1 <= number <= 16:
        raise argparse.ArgumentTypeError("step must be 1-16")
    return number


def count_type(value):
    try:
        number = int(value)
    except ValueError:
        raise argparse.ArgumentTypeError("not an integer")
    if number < 0:
        raise argparse.ArgumentTypeError("must not be negative")
    return number


def pid_type(value):
    if value == "-":
        return -1
    number = count_type(value)
    if number == 0:
        raise argparse.ArgumentTypeError("pid must be positive")
    return number


def steps_type(value):
    return [step_type(part) for part in value.split(",") if part.strip()]


def yes_no_type(value):
    if value not in ("yes", "no"):
        raise argparse.ArgumentTypeError("yes or no")
    return value == "yes"


def build_parser():
    parser = argparse.ArgumentParser(prog="stream-ledger", description=__doc__.splitlines()[0])
    commands = parser.add_subparsers(dest="command", required=True)

    sub = commands.add_parser("root")
    sub.add_argument("run")
    sub.set_defaults(handler=cmd_root)

    sub = commands.add_parser("init")
    sub.add_argument("run_dir")
    for name in ("run", "profile", "base", "gate"):
        sub.add_argument(f"--{name}", required=True)
    sub.add_argument("--gate-focused")
    sub.add_argument("--title")
    sub.add_argument("--tracker-url")
    sub.add_argument("--epic", help="Jira key of the epic the run belongs to")
    sub.add_argument("--epic-title")
    sub.set_defaults(handler=cmd_init)

    sub = commands.add_parser("meta")
    sub.add_argument("run_dir")
    for name in ("epic", "epic-title", "title", "ticket-links"):
        sub.add_argument(f"--{name}")
    sub.add_argument("--epic-closed", type=yes_no_type, help="Jira says the run's epic is closed (no: it is open; never written on a failed read)")
    sub.set_defaults(handler=cmd_meta)

    sub = commands.add_parser("lane")
    sub.add_argument("run_dir")
    sub.add_argument("lane")
    for name in ("ticket", "ticket-title", "title", "pr-url", "parent", "follow-up-of", "branch", "worktree",
                 "head", "pubhead", "assignee", "next", "note", "landed-at"):
        sub.add_argument(f"--{name}")
    sub.add_argument("--lint-waiver", metavar="REASON", help="the lane has no lintable files (docs only): pass the lint gate for its "
                     "current head with this recorded reason; '-' clears it")
    sub.add_argument("--pr", type=count_type)
    sub.add_argument("--step", type=step_type)
    sub.add_argument("--status", choices=STATUSES)
    sub.add_argument("--loop-inc", action="store_true")
    sub.add_argument("--loop-from", type=step_type)
    sub.add_argument("--skipped-steps", type=steps_type)
    sub.add_argument("--ci", choices=CI_STATES)
    sub.add_argument("--ci-failed", type=count_type)
    sub.add_argument("--open-threads", type=count_type, help="unresolved review threads on the PR now (gh api graphql reviewThreads, "
                     "isResolved=false); a lane enters step 13 or 14 only with 0 recorded since its last push")
    sub.add_argument("--approved", type=yes_no_type, help="the PR's required approvers check passes")
    sub.add_argument("--mergeable", type=yes_no_type, help="the PR's mergeable check passes (with --approved, green CI and the reviewed head: ready_to_land)")
    sub.add_argument("--reviewed", type=yes_no_type)
    sub.add_argument("--landing", type=yes_no_type, help="the merge queue has the PR (your land request worked and GitHub shows it "
                     "queued); every yes refreshes the confirmation clock, no clears it. A landed or dropped lane and a new head clear it")
    sub.add_argument("--landing-since", help="when the queue took it (default: the first yes)")
    sub.add_argument("--landing-source", help="what confirmed it, e.g. merge-queue")
    sub.add_argument("--reviewed-head")
    sub.add_argument("--expect-pubhead", help="refuse (exit 3, nothing written) unless the lane's pubhead is this head")
    sub.add_argument("--landed", type=yes_no_type)
    sub.add_argument("--ticket-closed", type=yes_no_type, help="Jira says the lane's ticket is closed: the board clears the ticket once nothing of it is open")
    sub.add_argument("--awaiting", choices=AWAITING_KINDS + ("-",))
    sub.add_argument("--watcher-pid", type=pid_type)
    sub.add_argument("--agent-session", help="id of the agent session now on this lane ('-' clears it)")
    sub.add_argument("--agent-heartbeat", action="store_true", help="the agent on this lane is alive: reset its stall clock")
    sub.set_defaults(handler=cmd_lane)

    sub = commands.add_parser("event")
    sub.add_argument("run_dir")
    sub.add_argument("text")
    sub.set_defaults(handler=cmd_event)

    sub = commands.add_parser("table")
    sub.add_argument("run_dir")
    sub.add_argument("--you", action="store_true")
    sub.set_defaults(handler=cmd_table)

    for name, handler in (("import", cmd_import), ("check", cmd_check)):
        sub = commands.add_parser(name)
        sub.add_argument("run_dir")
        sub.set_defaults(handler=handler)

    sub = commands.add_parser("publish")
    sub.add_argument("--debounce", type=float, default=0)
    sub.add_argument("--dry-run", action="store_true")
    sub.set_defaults(handler=cmd_publish)

    sub = commands.add_parser("stalled", description="Lanes at run/fix (or red CI at wait) with no live owner: neither a lane "
                              "write by the orchestrator or an agent nor an agent heartbeat inside the threshold. Prints a JSON array.")
    sub.add_argument("run_dir", nargs="?")
    sub.add_argument("--all", action="store_true", help="every registered run")
    sub.add_argument("--minutes", type=float, help="threshold; default STREAM_STALL_MINUTES or 15; 0 = at once")
    sub.add_argument("--wait", action="store_true", help="block until a lane is stalled, print them, exit 0 (3 on --max)")
    sub.add_argument("--interval", type=float, default=60.0, help="seconds between looks with --wait")
    sub.add_argument("--max", type=float, default=3600.0, help="seconds --wait may block; 0 waits for ever")
    sub.add_argument("--ack", nargs="+", metavar="LANE", help="the orchestrator has dispatched these lanes: reset their clock")
    sub.set_defaults(handler=cmd_stalled)

    sub = commands.add_parser("approvals", description="Lanes that are ready to land: approved by the required approvers, CI green, mergeable, "
                              "head is the one you reviewed, and not yet acknowledged. Prints a JSON array.")
    sub.add_argument("run_dir", nargs="?")
    sub.add_argument("--all", action="store_true", help="every registered run")
    sub.add_argument("--wait", action="store_true", help="block until a lane is ready to land, print them, exit 0 (3 on --max)")
    sub.add_argument("--interval", type=float, default=60.0, help="seconds between looks with --wait")
    sub.add_argument("--max", type=float, default=3600.0, help="seconds --wait may block; 0 waits for ever")
    sub.add_argument("--ack", nargs="+", metavar="LANE", help="you were told: stop listing these lanes until their head or state changes")
    sub.set_defaults(handler=cmd_approvals)

    sub = commands.add_parser("comments", description="Human review comments on PRs that wait at step 14/15: reviews with a body, "
                              "inline comments in unresolved threads (an outdated one is flagged), conversation comments; bots, the PR author, resolved "
                              "threads and acknowledged ids skipped. Prints one JSON line per new comment. Read-only on GitHub.")
    sub.add_argument("run_dir", nargs="?")
    sub.add_argument("--all", action="store_true", help="every registered run")
    sub.add_argument("--wait", action="store_true", help="block until a new comment exists, print it, exit 0 (3 on --max)")
    sub.add_argument("--interval", type=float, default=120.0, help="seconds between looks with --wait")
    sub.add_argument("--max", type=float, default=3600.0, help="seconds --wait may block; 0 waits for ever")
    sub.add_argument("--dry-run", action="store_true", help="read and report only: write nothing to the ledger")
    sub.add_argument("--ack", nargs="+", metavar="LANE ID", help="you were told: stop listing these comment ids for the lane")
    sub.add_argument("--drafted", nargs="+", metavar="LANE ID", help="you drafted a reply for these comment ids: the board shows reply_drafted on them (nothing is posted)")
    sub.set_defaults(handler=cmd_comments)

    inbox = commands.add_parser("inbox", description="Requests from the Work Board page to the orchestrator.")
    kinds = inbox.add_subparsers(dest="inbox_command", required=True)
    sub = kinds.add_parser("append", help="add one untrusted line (idempotent on --id); text '-' reads stdin")
    sub.add_argument("run_dir")
    sub.add_argument("--id", required=True)
    sub.add_argument("--kind", required=True, choices=INBOX_KINDS)
    sub.add_argument("--lane")
    sub.add_argument("--text", required=True)
    sub.set_defaults(handler=cmd_inbox_append)
    sub = kinds.add_parser("wait", help="block until an unacknowledged line exists, print it, exit 0 (3 on timeout)")
    sub.add_argument("run_dir")
    sub.add_argument("--timeout", type=float, default=0, help="seconds; 0 waits for ever")
    sub.add_argument("--interval", type=float, default=1.0)
    sub.set_defaults(handler=cmd_inbox_wait)
    sub = kinds.add_parser("pending", help="print the unacknowledged lines")
    sub.add_argument("run_dir")
    sub.set_defaults(handler=cmd_inbox_pending)
    sub = kinds.add_parser("reply", help="scrub, cut (280 chars, 2000 for chat), write outbox.jsonl and acknowledge")
    sub.add_argument("run_dir")
    sub.add_argument("id")
    sub.add_argument("--text", required=True)
    sub.set_defaults(handler=cmd_inbox_reply)
    sub = kinds.add_parser("ack", help="drop a line from `pending` without replying")
    sub.add_argument("run_dir")
    sub.add_argument("id")
    sub.set_defaults(handler=cmd_inbox_ack)
    sub = kinds.add_parser("listeners", help="runs with a live `inbox wait`, newest activity first (JSON lines)")
    sub.add_argument("run_dir", nargs="?")
    sub.set_defaults(handler=cmd_inbox_listeners)
    return parser


def main(argv=None):
    arguments = build_parser().parse_args(argv)
    return arguments.handler(arguments)


if __name__ == "__main__":
    sys.exit(main())
