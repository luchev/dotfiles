#!/usr/bin/env python3
"""Read-only: the review activity of one pull request, normalised, for `stream-ledger.py comments`.

    stream-comments.py fetch <pr-url>

Run it in a git checkout of the repository (gh wants one; its remote names the host, the url's host may be an alias). Prints one JSON object:
  {"pr_author": "<login>", "head": "<headRefOid>",
   "reviews": [{id, author, state, commit, created_at, url}],
   "comments": [{id, kind, author, body, path, line, created_at, url, thread, reply, resolved, outdated, thread_last_author}]}
`reviews` lists every review (bodiless too) with its state and the commit it was submitted on; `head` is the PR's current head, so a
reader can tell the reviews on the current head. Every `url` is the comment's GitHub permalink, kept only when it is https, on the
PR url's host (what gh reports for this instance) and under the PR's own path; anything else is null.
kind is `review` (a review with a body), `issue` (a conversation comment) or `inline` (a line comment in a review thread).
Ids are `<kind>:<databaseId>`. Exit 0 = the whole picture was read; anything else (no gh, network, auth, a page that
does not parse) = unknown: print nothing, exit 1. It never writes to GitHub.
"""
import json
import re
import subprocess
import sys

QUERY = """query($owner:String!,$name:String!,$number:Int!){repository(owner:$owner,name:$name){pullRequest(number:$number){
 author{login} headRefOid
 reviews(last:100){nodes{databaseId author{login} body state createdAt url commit{oid}}}
 comments(last:100){nodes{databaseId author{login} body createdAt url}}
 reviewThreads(last:100){nodes{id isResolved isOutdated comments(first:100){nodes{databaseId author{login} body path line originalLine createdAt url}}}}
}}}"""


def parse_url(url):
    match = re.match(r"^https?://([^/@\s]+)/([^/\s]+)/([^/\s]+)/pull/(\d+)/?$", url or "")
    return match.groups() if match else None


def remote_host(owner, name):
    """The host of the remote of the current checkout that points at owner/name (a PR url's host can be an alias the
    checkout does not use); None when no remote matches, and gh then uses its default host."""
    try:
        out = subprocess.run(["git", "remote", "-v"], capture_output=True, text=True, timeout=20).stdout
    except (OSError, subprocess.TimeoutExpired):
        return None
    wanted = f"{owner}/{name}".casefold()
    for line in out.splitlines():
        parts = line.split()
        match = re.match(r"^[\w.-]+@([^:/\s]+):(.+?)(?:\.git)?/?$", parts[1]) if len(parts) > 1 else None
        match = match or (re.match(r"^(?:ssh|https?|git)://(?:[^@/\s]*@)?([^/:\s]+)(?::\d+)?/(.+?)(?:\.git)?/?$", parts[1]) if len(parts) > 1 else None)
        if match and match.group(2).casefold() == wanted:
            return match.group(1)
    return None


def permalink(url, pr_url):
    """The url when it is https, on the PR url's host and inside the PR's own path, else None."""
    parts = parse_url(pr_url)
    match = re.match(r"^https://([^/@\s]+)(/[^\s#?]*)(#[\w.-]+)?$", url) if isinstance(url, str) else None
    if not parts or not match:
        return None
    host, owner, name, number = parts
    prefix = f"/{owner}/{name}/pull/{number}"
    if match.group(1).casefold() != host.casefold() or match.group(2).rstrip("/").casefold() != prefix.casefold():
        return None
    return url


def login(node):
    author = (node or {}).get("author") or {}
    return author.get("login")


def normalise(pull_request, pr_url=None):
    pr_author = login(pull_request)
    comments = []
    reviews = []
    link = (lambda value: permalink(value, pr_url)) if pr_url else (lambda value: value)
    for review in (pull_request.get("reviews") or {}).get("nodes") or []:
        reviews.append({"id": f"review:{review['databaseId']}", "author": login(review), "state": review.get("state"),
                        "commit": ((review.get("commit") or {}).get("oid")), "created_at": review.get("createdAt"),
                        "url": link(review.get("url"))})
        if (review.get("body") or "").strip():
            comments.append({"id": f"review:{review['databaseId']}", "kind": "review", "author": login(review),
                             "body": review["body"], "path": None, "line": None, "created_at": review.get("createdAt"),
                             "url": link(review.get("url")), "thread": None, "reply": False, "resolved": False,
                             "outdated": False, "thread_last_author": None})
    for comment in (pull_request.get("comments") or {}).get("nodes") or []:
        comments.append({"id": f"issue:{comment['databaseId']}", "kind": "issue", "author": login(comment),
                         "body": comment.get("body") or "", "path": None, "line": None,
                         "created_at": comment.get("createdAt"), "url": link(comment.get("url")), "thread": None,
                         "reply": False, "resolved": False, "outdated": False, "thread_last_author": None})
    for thread in (pull_request.get("reviewThreads") or {}).get("nodes") or []:
        nodes = (thread.get("comments") or {}).get("nodes") or []
        last_author = login(nodes[-1]) if nodes else None
        for index, comment in enumerate(nodes):
            comments.append({"id": f"inline:{comment['databaseId']}", "kind": "inline", "author": login(comment),
                             "body": comment.get("body") or "", "path": comment.get("path"),
                             "line": comment.get("line") or comment.get("originalLine"),
                             "created_at": comment.get("createdAt"), "url": link(comment.get("url")), "thread": thread["id"],
                             "reply": index > 0, "resolved": bool(thread.get("isResolved")),
                             "outdated": bool(thread.get("isOutdated")), "thread_last_author": last_author})
    return {"pr_author": pr_author, "head": pull_request.get("headRefOid"), "reviews": reviews, "comments": comments}


def fetch(url):
    parts = parse_url(url)
    if not parts:
        return None
    _, owner, name, number = parts
    host = remote_host(owner, name)
    try:
        result = subprocess.run(["gh", "api", "graphql", *(["--hostname", host] if host else []), "-f", f"query={QUERY}",
                                 "-F", f"owner={owner}", "-F", f"name={name}", "-F", f"number={number}"],
                                capture_output=True, text=True, timeout=90)
        if result.returncode != 0:
            return None
        pull_request = json.loads(result.stdout)["data"]["repository"]["pullRequest"]
        return normalise(pull_request, url) if isinstance(pull_request, dict) else None
    except (OSError, subprocess.TimeoutExpired, ValueError, KeyError, TypeError):
        return None


def main(argv):
    if len(argv) != 3 or argv[1] != "fetch":
        print(__doc__, file=sys.stderr)
        return 2
    data = fetch(argv[2])
    if data is None:
        print("stream-comments: could not read the pull request", file=sys.stderr)
        return 1
    print(json.dumps(data, separators=(",", ":")))
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv))
