#!/usr/bin/env python3
"""Tests for stream-comments.py against a stub `gh` (no network).

    python3 test-stream-comments.py
"""
import json
import os
import shutil
import subprocess
import sys
import tempfile
import unittest

HERE = os.path.dirname(os.path.abspath(__file__))
SCRIPT = os.path.join(HERE, "stream-comments.py")
URL = "https://git.example.com/acme/widgets/pull/42"

GH_STUB = """#!/usr/bin/env python3
import os, sys
with open(os.environ["STUB_DIR"] + "/argv", "a") as handle:
    handle.write(" ".join(sys.argv[1:]) + "\\n")
mode = open(os.environ["STUB_DIR"] + "/mode").read().strip()
if mode == "fail":
    sys.exit(1)
sys.stdout.write(open(os.environ["STUB_DIR"] + "/response.json").read())
"""

RESPONSE = {"data": {"repository": {"pullRequest": {
    "author": {"login": "me_X"}, "headRefOid": "h" * 40,
    "reviews": {"nodes": [
        {"databaseId": 1, "author": {"login": "sem_X"}, "body": "", "state": "COMMENTED", "commit": {"oid": "h" * 40}, "createdAt": "t1", "url": "https://git.example.com/acme/widgets/pull/42#pullrequestreview-1"},
        {"databaseId": 2, "author": {"login": "emil_X"}, "body": "overall: split it", "state": "CHANGES_REQUESTED",
         "commit": {"oid": "old" * 13}, "createdAt": "t2", "url": "https://git.example.com/acme/widgets/pull/42#pullrequestreview-2"}]},
    "comments": {"nodes": [{"databaseId": 3, "author": {"login": "bot[bot]"}, "body": "coverage", "createdAt": "t3", "url": "https://git.example.com/acme/widgets/pull/42#issuecomment-3"},
                           {"databaseId": 4, "author": None, "body": "ghost", "createdAt": "t4", "url": "https://git.example.com/acme/widgets/pull/42#issuecomment-4"}]},
    "reviewThreads": {"nodes": [
        {"id": "TH1", "isResolved": False, "isOutdated": False, "comments": {"nodes": [
            {"databaseId": 5, "author": {"login": "sem_X"}, "body": "typo?", "path": "a.go", "line": 284, "originalLine": 280,
             "createdAt": "t5", "url": "https://git.example.com/acme/widgets/pull/42#discussion_r5"},
            {"databaseId": 6, "author": {"login": "me_X"}, "body": "yes", "path": "a.go", "line": 284, "originalLine": 280,
             "createdAt": "t6", "url": "https://git.example.com/acme/widgets/pull/42#discussion_r6"}]}},
        {"id": "TH2", "isResolved": True, "isOutdated": True, "comments": {"nodes": [
            {"databaseId": 7, "author": {"login": "sem_X"}, "body": "old", "path": "b.go", "line": None, "originalLine": 9,
             "createdAt": "t7", "url": "https://git.example.com/acme/widgets/pull/42#discussion_r7"}]}}]}}}}}


class FetchCase(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.mkdtemp(prefix="stream-comments-test-")
        self.addCleanup(shutil.rmtree, self.temp, True)
        self.bin = os.path.join(self.temp, "bin")
        os.makedirs(self.bin)
        with open(os.path.join(self.bin, "gh"), "w") as handle:
            handle.write(GH_STUB)
        os.chmod(os.path.join(self.bin, "gh"), 0o755)
        self.env = {"PATH": f"{self.bin}:{os.path.dirname(sys.executable)}:/usr/bin:/bin", "STUB_DIR": self.temp}
        self.respond(RESPONSE)
        self.checkout = self.make_checkout(("origin", "git@git.example.com:acme/widgets.git"))

    def respond(self, payload, mode="ok", raw=None):
        with open(os.path.join(self.temp, "mode"), "w") as handle:
            handle.write(mode)
        with open(os.path.join(self.temp, "response.json"), "w") as handle:
            handle.write(raw if raw is not None else json.dumps(payload))

    def make_checkout(self, *remotes):
        path = os.path.join(self.temp, "checkout")
        os.makedirs(path)
        subprocess.run(["git", "init", "-q", path], check=True)
        for name, url in remotes:
            subprocess.run(["git", "-C", path, "remote", "add", name, url], check=True)
        return path

    def run_fetch(self, url=URL, env=None, cwd=None):
        return subprocess.run([sys.executable, SCRIPT, "fetch", url], env=env or self.env, capture_output=True, text=True,
                              timeout=60, cwd=cwd or self.checkout)

    def data(self):
        result = self.run_fetch()
        self.assertEqual(result.returncode, 0, result.stderr)
        return json.loads(result.stdout)

    def by_id(self):
        return {comment["id"]: comment for comment in self.data()["comments"]}


class TestFetch(FetchCase):
    def test_reports_the_pr_author_and_every_kind_of_activity_with_stable_ids(self):
        data = self.data()
        self.assertEqual(data["pr_author"], "me_X")
        self.assertEqual(sorted(comment["id"] for comment in data["comments"]),
                         ["inline:5", "inline:6", "inline:7", "issue:3", "issue:4", "review:2"])

    def test_a_review_without_a_body_is_only_a_container_for_its_inline_comments(self):
        self.assertNotIn("review:1", self.by_id())
        review = self.by_id()["review:2"]
        self.assertEqual((review["kind"], review["author"], review["body"], review["thread"]),
                         ("review", "emil_X", "overall: split it", None))

    def test_inline_comments_carry_location_thread_reply_state_and_the_last_author(self):
        comments = self.by_id()
        first, answer, old = comments["inline:5"], comments["inline:6"], comments["inline:7"]
        self.assertEqual((first["path"], first["line"], first["thread"], first["reply"]), ("a.go", 284, "TH1", False))
        self.assertTrue(answer["reply"])
        self.assertEqual((first["thread_last_author"], answer["thread_last_author"]), ("me_X", "me_X"))
        self.assertEqual((first["resolved"], first["outdated"]), (False, False))
        self.assertEqual((old["resolved"], old["outdated"], old["line"]), (True, True, 9))

    def test_every_review_is_listed_with_its_state_and_commit_and_the_current_head_is_reported(self):
        data = self.data()
        self.assertEqual(data["head"], "h" * 40)
        self.assertEqual([(r["id"], r["author"], r["state"], r["commit"]) for r in data["reviews"]],
                         [("review:1", "sem_X", "COMMENTED", "h" * 40), ("review:2", "emil_X", "CHANGES_REQUESTED", "old" * 13)])

    def test_comment_urls_are_the_permalinks_of_the_comments(self):
        comments = self.by_id()
        self.assertEqual(comments["inline:5"]["url"], f"{URL}#discussion_r5")
        self.assertEqual(comments["issue:3"]["url"], f"{URL}#issuecomment-3")
        self.assertEqual(comments["review:2"]["url"], f"{URL}#pullrequestreview-2")
        self.assertEqual(self.data()["reviews"][1]["url"], f"{URL}#pullrequestreview-2")

    def test_a_url_that_is_not_https_on_the_prs_host_inside_the_prs_path_is_dropped(self):
        bad = ["http://git.example.com/acme/widgets/pull/42#issuecomment-3", "https://evil.example.com/acme/widgets/pull/42#issuecomment-3",
               "https://git.example.com/acme/widgets/pull/43#issuecomment-3", "https://git.example.com/other/widgets/pull/42#issuecomment-3",
               "javascript:alert(1)", "https://git.example.com@evil.example.com/acme/widgets/pull/42#issuecomment-3",
               "https://git.example.com/acme/widgets/pull/42/../../x#i", "//git.example.com/acme/widgets/pull/42#x", "", None]
        for url in bad:
            with self.subTest(url):
                payload = json.loads(json.dumps(RESPONSE))
                payload["data"]["repository"]["pullRequest"]["comments"]["nodes"][0]["url"] = url
                self.respond(payload)
                self.assertIsNone(self.by_id()["issue:3"]["url"])

    def test_the_host_check_ignores_case_and_a_trailing_slash(self):
        payload = json.loads(json.dumps(RESPONSE))
        payload["data"]["repository"]["pullRequest"]["comments"]["nodes"][0]["url"] = "https://GIT.example.com/acme/widgets/pull/42/#issuecomment-3"
        self.respond(payload)
        self.assertIsNotNone(self.by_id()["issue:3"]["url"])

    def test_a_deleted_author_is_null_not_a_crash(self):
        self.assertIsNone(self.by_id()["issue:4"]["author"])

    def argv(self):
        with open(os.path.join(self.temp, "argv")) as handle:
            return handle.read()

    def test_asks_gh_for_the_owner_repo_and_number_of_the_url_and_only_reads(self):
        self.data()
        argv = self.argv()
        for expected in ("api graphql", "owner=acme", "name=widgets", "number=42"):
            self.assertIn(expected, argv)
        self.assertNotIn("mutation", argv)
        self.assertNotIn("--method", argv)

    def test_the_host_is_the_one_of_the_checkouts_remote_not_the_urls_alias(self):
        self.run_fetch(url="https://alias.example.com/acme/widgets/pull/42")
        self.assertIn("--hostname git.example.com", self.argv())

    def test_an_https_remote_names_the_host_too_and_a_checkout_without_the_repo_uses_the_default_host(self):
        for remote, expected in (("https://token@ghe.example.org:8443/Acme/Widgets.git", True), ("git@other.example:acme/else.git", False)):
            with self.subTest(remote):
                shutil.rmtree(self.checkout)
                self.checkout = self.make_checkout(("up", remote))
                os.remove(os.path.join(self.temp, "argv")) if os.path.exists(os.path.join(self.temp, "argv")) else None
                self.run_fetch()
                self.assertEqual("--hostname ghe.example.org" in self.argv(), expected)
                self.assertEqual("--hostname" in self.argv(), expected)

    def test_every_failure_is_unknown_exit_1_with_nothing_on_stdout(self):
        for label, kwargs in (("gh fails", {"mode": "fail", "payload": {}}), ("not json", {"payload": None, "raw": "<html>"}),
                              ("no data", {"payload": {"errors": [{"message": "x"}]}}),
                              ("no pr", {"payload": {"data": {"repository": {"pullRequest": None}}}})):
            with self.subTest(label):
                self.respond(**kwargs)
                result = self.run_fetch()
                self.assertEqual((result.returncode, result.stdout), (1, ""))

    def test_without_gh_it_is_unknown(self):
        result = self.run_fetch(env={"PATH": os.path.dirname(sys.executable)})
        self.assertEqual((result.returncode, result.stdout), (1, ""))

    def test_a_url_that_is_not_a_pull_request_is_unknown_and_never_reaches_gh(self):
        result = self.run_fetch(url="https://git.example.com/acme/widgets/issues/3")
        self.assertEqual((result.returncode, result.stdout), (1, ""))
        self.assertFalse(os.path.exists(os.path.join(self.temp, "argv")))

    def test_usage_error_is_exit_2(self):
        result = subprocess.run([sys.executable, SCRIPT], env=self.env, capture_output=True, text=True)
        self.assertEqual(result.returncode, 2)


if __name__ == "__main__":
    unittest.main(verbosity=1)
