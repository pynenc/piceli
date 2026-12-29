"""Did a pull request's CI already pass on exactly the files of this commit?

``.github/workflows/ci.yml`` asks this first on a push to ``main``. Yes: its
tests are skipped and the release starts at once. No, or any doubt: they run.

GitHub merges a pull request as soon as its required checks pass, which can be
a minute before its whole CI run ends, so an unfinished run is waited for.

    tree_tested.py --repo OWNER/NAME --sha SHA [--wait SECONDS]

Prints the answer and writes ``ok=true|false`` to ``$GITHUB_OUTPUT``; the exit
code is always 0, because "not tested" is an answer. ``GH_TOKEN`` signs the
requests. Standard library only, so it runs before anything is installed.
"""

from __future__ import annotations

import argparse
import json
import os
import re
import sys
import time
import urllib.request
from collections.abc import Callable, Sequence
from typing import Any

#: ``(path below the API's root) -> parsed JSON``; a failure raises ``OSError``.
Fetch = Callable[[str], Any]
Sleep = Callable[[float], None]

POLL_SECONDS = 10.0


def github(path: str) -> Any:
    root = os.environ.get("GITHUB_API_URL", "https://api.github.com")
    request = urllib.request.Request(
        f"{root}/{path}",
        headers={
            "Accept": "application/vnd.github+json",
            "Authorization": f"Bearer {os.environ.get('GH_TOKEN', '')}",
            "User-Agent": "piceli-tree-tested/1",
        },
    )
    with urllib.request.urlopen(request, timeout=30) as response:
        return json.loads(response.read())


def merged_head(repo: str, sha: str, message: str, fetch: Fetch) -> str | None:
    """The last commit of the pull request that was merged as ``sha``."""
    for pull in fetch(f"repos/{repo}/commits/{sha}/pulls"):
        if pull.get("merged_at") and pull.get("merge_commit_sha") == sha:
            return str(pull["head"]["sha"])
    # Seconds after a merge that list can be empty: the squash subject names
    # the pull request, whose merge commit must be this one.
    number = re.search(r"\(#(\d+)\)$", (message.splitlines() or [""])[0])
    if number is None:
        return None
    pull = fetch(f"repos/{repo}/pulls/{number[1]}")
    if pull.get("merge_commit_sha") != sha:
        return None
    return str(pull["head"]["sha"])


def tested(
    repo: str,
    sha: str,
    *,
    fetch: Fetch = github,
    wait: float = 600.0,
    sleep: Sleep = time.sleep,
) -> tuple[bool, str]:
    """Whether the tree of ``sha`` passed CI in its pull request, and why."""
    commit = fetch(f"repos/{repo}/commits/{sha}")["commit"]
    head = merged_head(repo, sha, commit["message"], fetch)
    if head is None:
        return False, "no merged pull request"
    if fetch(f"repos/{repo}/commits/{head}")["commit"]["tree"] != commit["tree"]:
        return False, f"the files differ from the pull request's ({head})"
    path = (
        f"repos/{repo}/actions/workflows/ci.yml/runs?head_sha={head}&event=pull_request"
    )
    waited = 0.0
    while True:
        runs = fetch(path)["workflow_runs"]
        if any(run["conclusion"] == "success" for run in runs):
            return True, f"CI passed on {head} (waited {waited:.0f}s)"
        if all(run["status"] == "completed" for run in runs):
            return False, f"no passing CI run on {head}"
        if waited >= wait:
            return False, f"CI on {head} did not end within {wait:.0f}s"
        sleep(POLL_SECONDS)
        waited += POLL_SECONDS


def main(argv: Sequence[str] | None = None, *, fetch: Fetch = github) -> int:
    parser = argparse.ArgumentParser(description=(__doc__ or "").splitlines()[0])
    parser.add_argument("--repo", required=True)
    parser.add_argument("--sha", required=True)
    parser.add_argument("--wait", type=float, default=600.0)
    args = parser.parse_args(argv)
    try:
        ok, why = tested(args.repo, args.sha, fetch=fetch, wait=args.wait)
    except (OSError, ValueError, KeyError, TypeError) as error:
        ok, why = False, f"cannot tell: {type(error).__name__}: {error}"
    sys.stdout.write(f"tested in its pull request: {str(ok).lower()} ({why})\n")
    if path := os.environ.get("GITHUB_OUTPUT"):
        with open(path, "a", encoding="utf-8") as handle:
            handle.write(f"ok={str(ok).lower()}\n")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
