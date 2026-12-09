#!/usr/bin/env python3
"""Keep the PR Watcher site: find PRs, record status changes, store summaries, publish.

The agent writes nicknames, headlines and change-log entries; this script does
everything that has a right answer:

    watcher.py sync [--scan] [--no-kv]   find PRs, refresh pinned ones, print the to-do list
    watcher.py events KEY                a pinned PR's activity since its change-log cursor
    watcher.py apply KEY ENTRIES.json --to T [--headline H]
    watcher.py set KEY [--nickname N] [--headline H] [--pin|--unpin] [--hide|--unhide]
    watcher.py add PR [--pin]            track a PR by number, key (web/123) or URL
    watcher.py requests                  the request box, oldest first
    watcher.py request-done ID [--note N]
    watcher.py request-hold ID --note N  mark a request as waiting for an interactive run
    watcher.py status-events [--enable ID] [--disable ID]
    watcher.py status                    one line per PR
    watcher.py build
    watcher.py publish [--dry-run]

A KEY is <repo>/<number>, e.g. web/108409. The watcher covers one repo, so a bare number works.
Settings live in ~/.claude/pr-watcher.json ($PR_WATCHER_CONFIG); state in <dataDir>/watcher.json.
"""

from __future__ import annotations

import argparse
import json
import os
import re
import shutil
import subprocess
import sys
from datetime import datetime
from datetime import timedelta
from datetime import timezone
from pathlib import Path


CONFIG_FILE = Path(os.environ.get("PR_WATCHER_CONFIG", "~/.claude/pr-watcher.json")).expanduser()
SITE_TEMPLATE = Path(__file__).resolve().parent.parent / "site"
BURST_GAP = timedelta(hours=2)
STATUS_MERGE_GAP = timedelta(minutes=30)
SCAN_EVERY = timedelta(hours=1)

# Everything particular to one person's watcher lives in CONFIG_FILE, not here:
# this script is in a public repo. These are its keys; None means required.
CONFIG_KEYS = {
    "site": None,             # Yard site name
    "title": "PR Watcher",
    "dataDir": None,          # where watcher.json and the built site live
    "repo": None,             # owner/name; the watcher covers this one repo
    "me": None,               # your GitHub login
    "teams": None,            # org/team-slug list: review requests to these count as tagging you
    "teamMembers": [],        # logins whose PRs go in "Team PRs" when you're tagged
    "jiraUrl": "",            # ticket links: this + "DEV-123"
    "timeZone": "America/New_York",
    "closedDays": 3,          # pinned PRs that close unmerged stay up this long
    "mergedDays": 30,         # merged PRs stay on /merged this long
    "changelogDays": 10,      # a new change log starts this far back, or at the PR's start
    "ciWorkflow": "web-ci",   # CI status follows only this GitHub Actions workflow
    # People on GitHub who post as machines. Their comments never count as
    # "person commented" and stay out of the change log.
    "machineUsers": [],
    "aiReviewers": [],
    "translationBots": [],
    "triageBots": [],         # authors whose PRs get their own section
    "dependencyBots": [],
    # Extra discovery rules: {"reason": "...", "query": "<GitHub search terms>"}.
    "extraQueries": [],
}

DEFAULT_STATUS_EVENTS = [
    {"id": "ci_started", "label": "CI started", "enabled": True,
     "rule": "The CI workflow (ciWorkflow) started on the head commit."},
    {"id": "ci_passed", "label": "CI passing", "enabled": True,
     "rule": "The CI workflow (ciWorkflow) finished on the head commit and succeeded."},
    {"id": "ci_failed", "label": "CI failed", "enabled": True,
     "rule": "The CI workflow (ciWorkflow) finished on the head commit and did not succeed."},
    {"id": "merge_conflicts", "label": "Merge conflicts", "enabled": True,
     "rule": "GitHub reports the PR as conflicting with its base branch."},
    {"id": "person_commented", "label": "Person commented", "enabled": True,
     "rule": "A person other than you commented or reviewed. Bursts within 30 minutes are one update."},
    {"id": "ai_review", "label": "AI review feedback", "enabled": True,
     "rule": "A review or comment from an official AI reviewer (see aiReviewers). Other bots are ignored."},
    {"id": "translations_back", "label": "Translations came back", "enabled": True,
     "rule": "The Polyglot bot reported a completed translation job, or opened its translations PR."},
    {"id": "merged", "label": "Merged", "enabled": True, "rule": "The PR merged."},
    {"id": "closed", "label": "Closed", "enabled": True, "rule": "The PR closed without merging."},
    {"id": "conflicts_resolved", "label": "Conflicts resolved", "enabled": False,
     "rule": "The PR stopped conflicting with its base branch."},
    {"id": "commits_pushed", "label": "Commits pushed", "enabled": False,
     "rule": "New commits or a force push on the branch."},
    {"id": "ready_for_review", "label": "Ready for review", "enabled": False,
     "rule": "The PR left draft."},
]


def die(message: str) -> None:
    sys.exit(f"watcher: {message}")


def run(argv: list[str], **kwargs) -> subprocess.CompletedProcess:
    try:
        return subprocess.run(argv, text=True, **kwargs)
    except FileNotFoundError:
        die(f"{argv[0]} not found on PATH")


def emit(value) -> None:
    print(json.dumps(value, indent=2, ensure_ascii=False))


def load_config() -> dict:
    if not CONFIG_FILE.is_file():
        die(f"no config at {CONFIG_FILE}. Create it with these keys: {', '.join(CONFIG_KEYS)}")
    try:
        raw = json.loads(CONFIG_FILE.read_text(encoding="utf-8"))
    except json.JSONDecodeError:
        die(f"{CONFIG_FILE} is not valid JSON")
    cfg = {}
    for key, default in CONFIG_KEYS.items():
        if key in raw:
            cfg[key] = raw[key]
        elif default is None:
            die(f"{CONFIG_FILE} is missing {key!r}")
        else:
            cfg[key] = default
    cfg["org"], cfg["repoName"] = cfg["repo"].split("/")
    return cfg


CONFIG = load_config()
DATA_DIR = Path(os.environ.get("PR_WATCHER_DIR") or CONFIG["dataDir"]).expanduser()
STATE_FILE = DATA_DIR / "watcher.json"


# --------------------------------------------------------------------------- time


def parse_time(value: str) -> datetime:
    try:
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        die(f"not an ISO timestamp: {value!r}")
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    return parsed.astimezone(timezone.utc)


def iso(moment: datetime) -> str:
    return moment.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def now() -> datetime:
    return datetime.now(timezone.utc).replace(microsecond=0)


# --------------------------------------------------------------------------- state


class State:
    def __init__(self) -> None:
        if STATE_FILE.is_file():
            try:
                self.data = json.loads(STATE_FILE.read_text(encoding="utf-8"))
            except json.JSONDecodeError:
                die(f"{STATE_FILE} is not valid JSON")
        else:
            self.data = {}
        self.data.pop("config", None)
        self.data.setdefault("statusEvents", [dict(e) for e in DEFAULT_STATUS_EVENTS])
        stored = {e["id"]: e for e in self.data["statusEvents"]}
        for event in DEFAULT_STATUS_EVENTS:
            if event["id"] not in stored:
                self.data["statusEvents"].append(dict(event))
            else:  # wording comes from the code; only "enabled" is the owner's
                stored[event["id"]]["label"] = event["label"]
                stored[event["id"]]["rule"] = event["rule"]
        self.data.setdefault("prs", {})
        self.data.setdefault("entries", [])
        self.data.setdefault("requestLog", [])

    @property
    def config(self) -> dict:
        return CONFIG

    @property
    def prs(self) -> dict:
        return self.data["prs"]

    def save(self) -> None:
        DATA_DIR.mkdir(parents=True, exist_ok=True)
        tmp = STATE_FILE.with_suffix(".tmp")
        tmp.write_text(json.dumps(self.data, indent=1, ensure_ascii=False) + "\n", encoding="utf-8")
        tmp.replace(STATE_FILE)

    def key_for(self, ref: str) -> str:
        """Accept 123, web/123, roverdotcom/web#123 or a PR URL."""
        ref = ref.strip()
        repo = self.config["repoName"]
        m = re.search(r"github\.com/([^/]+)/([^/]+)/pull/(\d+)", ref) or \
            re.fullmatch(r"(?:([\w.-]+)/)?([\w.-]+)[/#](\d+)", ref)
        if m:
            if m.group(2) != repo:
                die(f"the watcher only covers {self.config['repo']}, not {m.group(2)}")
            return f"{repo}/{m.group(3)}"
        if ref.lstrip("#").isdigit():
            return f"{repo}/{ref.lstrip('#')}"
        die(f"not a PR reference: {ref!r}")

    def find(self, ref: str) -> dict:
        key = self.key_for(ref)
        if key not in self.prs:
            die(f"{key} is not in the watcher. Add it with `watcher.py add {key}`")
        return self.prs[key]

    def status_enabled(self) -> set[str]:
        return {e["id"] for e in self.data["statusEvents"] if e.get("enabled")}


def full_repo(state: State, key: str) -> tuple[str, str, int]:
    repo, number = key.split("/")
    return state.config["org"], repo, int(number)


# --------------------------------------------------------------------------- GitHub


def gh_search(query: str, limit: int = 300) -> list[dict]:
    items: list[dict] = []
    page = 1
    while len(items) < limit:
        proc = run(
            ["gh", "api", "-X", "GET", "search/issues", "-f", f"q={query}",
             "-f", "per_page=100", "-f", f"page={page}"],
            capture_output=True,
        )
        if proc.returncode != 0:
            sys.stderr.write(proc.stderr)
            die(f"gh search failed for {query!r}")
        batch = json.loads(proc.stdout).get("items", [])
        items.extend(batch)
        if len(batch) < 100:
            break
        page += 1
    return items[:limit]


def gh_graphql(query: str, **variables) -> dict:
    argv = ["gh", "api", "graphql", "-f", f"query={query}"]
    for name, value in variables.items():
        if value is None:
            continue
        flag = "-F" if isinstance(value, int) else "-f"
        argv += [flag, f"{name}={value}"]
    proc = run(argv, capture_output=True)
    if proc.returncode != 0:
        sys.stderr.write(proc.stderr)
        die("gh api graphql failed")
    body = json.loads(proc.stdout)
    if body.get("errors"):
        die(f"GraphQL error: {body['errors'][0].get('message')}")
    return body["data"]


PR_QUERY = """
query($owner: String!, $name: String!, $n: Int!, $since: DateTime, $after: String) {
  repository(owner: $owner, name: $name) {
    pullRequest(number: $n) {
      number title url state isDraft createdAt updatedAt mergedAt closedAt mergeable
      author { login __typename }
      comments(last: 50) { nodes { createdAt url body author { login } } }
      commits(last: 1) { nodes { commit { oid
        checkSuites(first: 100) { nodes { status conclusion createdAt updatedAt
          workflowRun { workflow { name } } } } } } }
      timelineItems(first: 100, since: $since, after: $after) {
        pageInfo { hasNextPage endCursor }
        nodes { __typename
          ... on PullRequestCommit { id url commit { oid messageHeadline committedDate
                author { name user { login } } } }
          ... on IssueComment { id createdAt url body author { login __typename } }
          ... on PullRequestReview { id submittedAt createdAt url state body
                author { login __typename }
                comments(first: 50) { nodes { id createdAt url body path } } }
          ... on MergedEvent { id createdAt actor { login } }
          ... on ClosedEvent { id createdAt actor { login } }
          ... on ReopenedEvent { id createdAt actor { login } }
          ... on ReadyForReviewEvent { id createdAt actor { login } }
          ... on ConvertToDraftEvent { id createdAt actor { login } }
          ... on HeadRefForcePushedEvent { id createdAt actor { login } }
          ... on CrossReferencedEvent { id createdAt
                source { ... on PullRequest { number title url author { login } } } }
        }
      }
    }
  }
}
"""


THREADS_QUERY = """
query($owner: String!, $name: String!, $n: Int!) {
  repository(owner: $owner, name: $name) {
    pullRequest(number: $n) {
      reviewThreads(last: 100) { nodes { comments(last: 50) { nodes {
        id createdAt url body path author { login __typename } } } } }
    }
  }
}
"""


def thread_replies(state: State, key: str, since: datetime | None, items: list[dict]) -> list[dict]:
    """Inline comments the timeline misses, shaped like the reviews that carry them.

    A reply in an old review thread belongs to the review that started the thread,
    so a timeline read with `since` never sees it. Comments already inside a
    timeline review are skipped.
    """
    seen = {c["id"] for n in items if n["__typename"] == "PullRequestReview"
            for c in ((n.get("comments") or {}).get("nodes") or [])}
    owner, name, number = full_repo(state, key)
    data = gh_graphql(THREADS_QUERY, owner=owner, name=name, n=number)
    threads = ((data["repository"]["pullRequest"] or {}).get("reviewThreads") or {}).get("nodes") or []
    out = []
    for thread in threads:
        for c in ((thread or {}).get("comments") or {}).get("nodes") or []:
            if not c or c["id"] in seen or (since and c["createdAt"] < iso(since)):
                continue
            out.append({
                "__typename": "PullRequestReview", "id": c["id"], "createdAt": c["createdAt"],
                "submittedAt": c["createdAt"], "url": c.get("url"), "state": "COMMENTED", "body": "",
                "author": c.get("author") or {},
                "comments": {"nodes": [{k: c.get(k) for k in ("id", "createdAt", "url", "body", "path")}]},
            })
    return out


def fetch_pr(state: State, key: str, since: datetime | None) -> tuple[dict, list[dict]]:
    """The PR's current fields and its timeline items updated since `since`, plus thread replies."""
    owner, name, number = full_repo(state, key)
    items: list[dict] = []
    after = None
    pr = None
    while True:
        data = gh_graphql(
            PR_QUERY, owner=owner, name=name, n=number,
            since=iso(since) if since else None, after=after,
        )
        pr = data["repository"]["pullRequest"]
        if pr is None:
            die(f"{key} not found on GitHub")
        page = pr["timelineItems"]
        items.extend(n for n in page["nodes"] if n)
        if not page["pageInfo"]["hasNextPage"]:
            break
        after = page["pageInfo"]["endCursor"]
    items.extend(thread_replies(state, key, since, items))
    items.sort(key=lambda n: node_time(n) or "")
    return pr, items


# --------------------------------------------------------------------------- people


def login_of(node: dict) -> str:
    who = node.get("author") or node.get("actor") or {}
    if who.get("login"):
        return who["login"]
    commit = node.get("commit") or {}
    author = commit.get("author") or {}
    return (author.get("user") or {}).get("login") or author.get("name") or "unknown"


def kind_of_actor(state: State, node: dict) -> str:
    """me | person | ai | translations | bot"""
    login = login_of(node)
    cfg = state.config
    if login == cfg["me"]:
        return "me"
    if login in cfg["aiReviewers"]:
        return "ai"
    if login in cfg["translationBots"]:
        return "translations"
    who = node.get("author") or node.get("actor") or {}
    if who.get("__typename") == "Bot" or login in cfg["machineUsers"] or login.endswith("[bot]"):
        return "bot"
    return "person"


def node_time(node: dict) -> str | None:
    if node["__typename"] == "PullRequestCommit":
        return node["commit"]["committedDate"]
    return node.get("submittedAt") or node.get("createdAt")


def is_empty_review(node: dict) -> bool:
    """GitHub wraps every inline reply in its own empty COMMENTED review."""
    return (
        node["__typename"] == "PullRequestReview"
        and node["state"] == "COMMENTED"
        and not (node.get("body") or "").strip()
    )


# --------------------------------------------------------------------------- status events


def ci_snapshot(pr: dict) -> dict:
    """The ciWorkflow run on the head commit: PENDING, SUCCESS or FAILURE, or None if it hasn't run.

    Only that one workflow counts. The rollup of every check is noise: merge
    blockers and translation checks fail on purpose until someone acts.
    """
    nodes = pr["commits"]["nodes"]
    if not nodes:
        return {"sha": None, "state": None}
    commit = nodes[0]["commit"]
    name = CONFIG["ciWorkflow"]
    suites = [
        su for su in ((commit.get("checkSuites") or {}).get("nodes") or [])
        if ((su.get("workflowRun") or {}).get("workflow") or {}).get("name") == name
    ]
    if not suites:
        return {"sha": commit["oid"], "state": None}
    suite = max(suites, key=lambda su: su.get("createdAt") or "")  # a re-run is a newer suite
    if suite.get("status") != "COMPLETED":
        ci_state = "PENDING"
    elif suite.get("conclusion") in ("SUCCESS", "NEUTRAL", "SKIPPED"):
        ci_state = "SUCCESS"
    else:
        ci_state = "FAILURE"
    return {
        "sha": commit["oid"],
        "state": ci_state,
        "startedAt": suite.get("createdAt"),
        "completedAt": suite.get("updatedAt") if ci_state != "PENDING" else None,
    }


VERDICT_RE = re.compile(r"\*\*Verdict:\*\*\s*([^\n*]+)", re.I)


def ai_name(login: str) -> str:
    """rover-codex-reviewer -> Codex, claude -> Claude."""
    name = re.sub(r"^rover-|-reviewer$", "", login)
    return name[:1].upper() + name[1:]


def ai_verdicts(pr: dict) -> list[dict]:
    """Each AI reviewer's latest verdict, read from its newest summary comment that has one.

    A run that errored out has no verdict, so the one before it stands.
    approve -> ok, blocking -> bad, anything else (suggestions, ...) -> warn.
    """
    latest: dict[str, dict] = {}
    for c in (pr.get("comments") or {}).get("nodes") or []:
        login = re.sub(r"\[bot\]$", "", (c.get("author") or {}).get("login") or "")
        if login not in CONFIG["aiReviewers"]:
            continue
        m = VERDICT_RE.search(c.get("body") or "")
        if not m:
            continue
        verdict = m.group(1).strip().lower()
        if login not in latest or c["createdAt"] >= latest[login]["at"]:
            tone = "ok" if verdict.startswith("approve") else "bad" if verdict.startswith("block") else "warn"
            latest[login] = {"name": ai_name(login), "verdict": verdict, "tone": tone,
                             "at": c["createdAt"], "url": c.get("url")}
    order = CONFIG["aiReviewers"]
    return [latest[k] for k in sorted(latest, key=order.index)]


def add_status(pr_rec: dict, enabled: set[str], event: dict) -> bool:
    """Append a status event unless it is off or already there. Merges person bursts."""
    if event["type"] not in enabled:
        return False
    log = pr_rec.setdefault("statusEvents", [])
    if any(e["id"] == event["id"] or event["id"] in e.get("merged", []) for e in log):
        return False
    if event["type"] in ("person_commented", "ai_review"):
        for prev in reversed(log):
            if prev["type"] != event["type"] or prev.get("actor") != event.get("actor"):
                continue
            if abs(parse_time(event["at"]) - parse_time(prev.get("lastAt", prev["at"]))) <= STATUS_MERGE_GAP:
                prev["count"] = prev.get("count", 1) + 1
                prev["lastAt"] = max(prev.get("lastAt", prev["at"]), event["at"])
                prev.setdefault("merged", []).append(event["id"])
                return True
            break
    log.append(event)
    log.sort(key=lambda e: e["at"])
    return True


def status_from_timeline(state: State, pr_rec: dict, items: list[dict]) -> int:
    enabled = state.status_enabled()
    added = 0
    pushes: dict[str, list[dict]] = {}
    for node in items:
        kind = node["__typename"]
        at = node_time(node)
        if not at:
            continue
        actor = login_of(node)
        who = kind_of_actor(state, node)
        if kind in ("IssueComment", "PullRequestReview"):
            if is_empty_review(node):
                inline = (node.get("comments") or {}).get("nodes") or []
                if not inline:
                    continue
            body = node.get("body") or ""
            if who == "person":
                label = {"APPROVED": "approved", "CHANGES_REQUESTED": "requested changes"}.get(
                    node.get("state"), "commented"
                )
                added += add_status(pr_rec, enabled, {
                    "id": node["id"], "type": "person_commented", "at": at, "actor": actor,
                    "label": f"{actor} {label}", "url": node.get("url"),
                })
            elif who == "ai":
                added += add_status(pr_rec, enabled, {
                    "id": node["id"], "type": "ai_review", "at": at, "actor": actor,
                    "label": f"{actor} left review feedback", "url": node.get("url"),
                })
            elif who == "translations" and re.search(r"status\**:\s*completed", body, re.I):
                added += add_status(pr_rec, enabled, {
                    "id": node["id"], "type": "translations_back", "at": at, "actor": actor,
                    "label": "Translations came back", "url": node.get("url"),
                })
        elif kind == "CrossReferencedEvent":
            src = node.get("source") or {}
            if (src.get("author") or {}).get("login") in state.config["translationBots"] and re.search(
                r"translations", src.get("title") or "", re.I
            ):
                added += add_status(pr_rec, enabled, {
                    "id": node["id"], "type": "translations_back", "at": at,
                    "actor": src["author"]["login"],
                    "label": f"Translations PR #{src.get('number')} opened", "url": src.get("url"),
                })
        elif kind == "MergedEvent":
            added += add_status(pr_rec, enabled, {
                "id": node["id"], "type": "merged", "at": at, "actor": actor,
                "label": f"Merged by {actor}",
            })
        elif kind == "ClosedEvent" and pr_rec.get("state") != "MERGED":
            added += add_status(pr_rec, enabled, {
                "id": node["id"], "type": "closed", "at": at, "actor": actor,
                "label": f"Closed by {actor}",
            })
        elif kind == "ReadyForReviewEvent":
            added += add_status(pr_rec, enabled, {
                "id": node["id"], "type": "ready_for_review", "at": at, "actor": actor,
                "label": "Ready for review",
            })
        elif kind in ("PullRequestCommit", "HeadRefForcePushedEvent"):
            pushes.setdefault(actor, []).append(node)
    for actor, nodes in pushes.items():
        nodes.sort(key=node_time)
        burst: list[dict] = []
        for node in nodes + [None]:
            if node is not None and burst and parse_time(node_time(node)) - parse_time(node_time(burst[-1])) <= STATUS_MERGE_GAP:
                burst.append(node)
                continue
            if burst:
                commits = sum(1 for n in burst if n["__typename"] == "PullRequestCommit")
                forced = any(n["__typename"] == "HeadRefForcePushedEvent" for n in burst)
                what = f"{commits} commit{'s' if commits != 1 else ''}" if commits else "a force push"
                if commits and forced:
                    what += " (force push)"
                added += add_status(pr_rec, enabled, {
                    "id": burst[0]["id"], "type": "commits_pushed", "at": node_time(burst[-1]),
                    "actor": actor, "label": f"{actor} pushed {what}",
                })
            burst = [node] if node is not None else []
    return added


def status_from_snapshot(state: State, pr_rec: dict, pr: dict, seen_at: datetime) -> int:
    """CI and conflicts have no history; compare with what the last sync saw."""
    enabled = state.status_enabled()
    observed = pr_rec.setdefault("observed", {})
    added = 0
    ci = ci_snapshot(pr)
    prev_sha, prev_ci = observed.get("sha"), observed.get("ci")
    if ci["state"] and (ci["sha"], ci["state"]) != (prev_sha, prev_ci):
        mapping = {"PENDING": "ci_started", "SUCCESS": "ci_passed", "FAILURE": "ci_failed"}
        etype = mapping.get(ci["state"])
        if etype:
            at = ci["startedAt"] if etype == "ci_started" else ci["completedAt"]
            short = (ci["sha"] or "")[:7]
            label = {"ci_started": "started", "ci_passed": "passed",
                     "ci_failed": "failed"}[etype]
            label = f"{CONFIG['ciWorkflow']} {label}"
            added += add_status(pr_rec, enabled, {
                "id": f"{etype}:{ci['sha']}:{at or iso(seen_at)}", "type": etype, "at": at or iso(seen_at),
                "label": f"{label} on {short}",
                "url": f"{pr['url']}/checks?sha={ci['sha']}",
            })
    observed["sha"], observed["ci"] = ci["sha"], ci["state"]
    pr_rec["ci"] = ci["state"]
    mergeable = pr.get("mergeable")
    if mergeable in ("MERGEABLE", "CONFLICTING"):
        prev = observed.get("mergeable")
        if mergeable == "CONFLICTING" and prev != "CONFLICTING":
            added += add_status(pr_rec, enabled, {
                "id": f"conflicts:{ci['sha']}:{iso(seen_at)}", "type": "merge_conflicts",
                "at": iso(seen_at), "label": "Merge conflicts with the base branch",
            })
        elif mergeable == "MERGEABLE" and prev == "CONFLICTING":
            added += add_status(pr_rec, enabled, {
                "id": f"resolved:{ci['sha']}:{iso(seen_at)}", "type": "conflicts_resolved",
                "at": iso(seen_at), "label": "Merge conflicts resolved",
            })
        observed["mergeable"] = mergeable
        pr_rec["conflicts"] = mergeable == "CONFLICTING"
    return added


# --------------------------------------------------------------------------- Yard kv


def kv_get(site: str, key: str) -> tuple[dict | list | None, int | None]:
    proc = run(["yard", "curl", "--site", site, f"/_yard/v1/kv/{key}", "--json"], capture_output=True)
    try:
        doc = json.loads(proc.stdout or "{}")
    except json.JSONDecodeError:
        return None, None
    if doc.get("status") != 200:
        return None, None
    body = doc.get("body") or {}
    try:
        return json.loads(body.get("value") or "null"), body.get("version")
    except json.JSONDecodeError:
        return None, body.get("version")


def kv_update(site: str, key: str, patch, default) -> bool:
    """Compare-and-set: re-read, patch, write with If-Match; retry on 412."""
    for _ in range(4):
        value, version = kv_get(site, key)
        value = value if value is not None else default
        patch(value)
        argv = ["yard", "curl", "-X", "PUT", "--site", site, f"/_yard/v1/kv/{key}",
                "-H", "Content-Type: application/json",
                "-H", "If-Match: " + ("*" if version is None else f'"{version}"'),
                "-d", "@-", "--json"]
        proc = run(argv, input=json.dumps(value), capture_output=True)
        try:
            status = json.loads(proc.stdout or "{}").get("status")
        except json.JSONDecodeError:
            status = None
        if status in (200, 201, 204):
            return True
        if status != 412:
            sys.stderr.write((proc.stdout or "") + (proc.stderr or ""))
            return False
    return False


def read_choices(state: State) -> dict:
    value, _ = kv_get(state.config["site"], "choices")
    value = value if isinstance(value, dict) else {}
    return {"pins": value.get("pins") or {}, "hidden": value.get("hidden") or {}}


# --------------------------------------------------------------------------- discovery


def search_reasons(state: State) -> dict[str, dict]:
    cfg = state.config
    base = f"is:pr is:open archived:false repo:{cfg['repo']}"
    queries = [
        ("mine", f"{base} author:@me"),
        ("requested", f"{base} user-review-requested:@me"),
    ] + [
        ("team", f"{base} team-review-requested:{team}") for team in cfg["teams"]
    ] + [
        ("mentioned", f"{base} mentions:@me"),
        ("involved", f"{base} involves:@me"),
    ] + [(q["reason"], f"{base} {q['query']}") for q in cfg.get("extraQueries", [])]
    found: dict[str, dict] = {}
    for reason, query in queries:
        for item in gh_search(query):
            repo = item["repository_url"].rsplit("/", 1)[1]
            key = f"{repo}/{item['number']}"
            rec = found.setdefault(key, {"item": item, "reasons": set()})
            rec["reasons"].add(reason)
    for key, item in past_team_requests(state, base, found).items():
        found[key] = {"item": item, "reasons": {"team"}}
    return found


REQUESTS_QUERY = """
query($owner: String!, $name: String!, $n: Int!) {
  repository(owner: $owner, name: $name) {
    pullRequest(number: $n) {
      timelineItems(first: 50, itemTypes: [REVIEW_REQUESTED_EVENT]) { nodes {
        ... on ReviewRequestedEvent { requestedReviewer {
          ... on User { login } ... on Team { slug } } } } }
    }
  }
}
"""


def past_team_requests(state: State, base: str, found: dict) -> dict[str, dict]:
    """Team members' open PRs that once asked you or your team for review.

    GitHub drops a team's review request once a team member reviews, so the
    team-review-requested search loses the PR. Each unknown PR is checked once
    per update (`teamChecked` remembers its updatedAt).
    """
    cfg = state.config
    members = cfg.get("teamMembers") or []
    if not members:
        return {}
    me = cfg["me"].lower()
    slugs = {t.split("/")[-1].lower() for t in cfg["teams"]}
    checked = state.data.setdefault("teamChecked", {})
    out = {}
    for item in gh_search(f"{base} " + " ".join(f"author:{m}" for m in members)):
        repo = item["repository_url"].rsplit("/", 1)[1]
        key = f"{repo}/{item['number']}"
        if key in found or key in state.prs or checked.get(key) == item["updated_at"]:
            continue
        checked[key] = item["updated_at"]
        owner, name, number = full_repo(state, key)
        data = gh_graphql(REQUESTS_QUERY, owner=owner, name=name, n=number)
        events = (((data["repository"]["pullRequest"] or {}).get("timelineItems") or {}).get("nodes")) or []
        for e in events:
            who = (e or {}).get("requestedReviewer") or {}
            if (who.get("login") or "").lower() == me or (who.get("slug") or "").lower() in slugs:
                out[key] = item
                break
    return out


def new_record(key: str, item: dict, reasons: set[str], me: str, at: str) -> dict:
    author = (item.get("user") or {}).get("login")
    return {
        "key": key,
        "repo": item["repository_url"].split("/repos/", 1)[1],
        "number": item["number"],
        "url": item["html_url"],
        "title": item["title"],
        "author": author,
        "draft": bool(item.get("draft")),
        "state": "OPEN",
        "createdAt": item["created_at"],
        "updatedAt": item["updated_at"],
        "reasons": sorted(reasons),
        # Your own new PRs start pinned; everything else starts in the unpinned lists.
        "pinned": author == me,
        "hidden": False,
        "nickname": None,
        "headline": None,
        "firstSeen": at,
        "statusEvents": [],
    }


TICKET_RE = re.compile(r"\b([A-Z][A-Z0-9]{1,9}-\d+)\b")


def tickets_in(title: str) -> list[str]:
    return list(dict.fromkeys(TICKET_RE.findall(title or "")))


def refresh_fields(rec: dict, pr: dict) -> None:
    rec["title"] = pr["title"]
    rec["draft"] = pr["isDraft"]
    rec["state"] = pr["state"]
    rec["updatedAt"] = pr["updatedAt"]
    rec["closedAt"] = pr.get("mergedAt") or pr.get("closedAt")
    rec["author"] = (pr.get("author") or {}).get("login") or rec.get("author")


def cmd_sync(args) -> int:
    state = State()
    cfg = state.config
    at = now()
    todo: dict = {"newPrs": [], "closed": [], "statusAdded": {}, "needsNickname": [],
                  "needsChangelog": [], "requests": [], "kv": "read"}

    # Your pins and hides from the site win over what the state file says.
    if not args.no_kv:
        choices = read_choices(state)
        for key, pinned in choices["pins"].items():
            if key in state.prs:
                state.prs[key]["pinned"] = bool(pinned)
        for key, hidden in choices["hidden"].items():
            if key in state.prs:
                state.prs[key]["hidden"] = bool(hidden)
        value, _ = kv_get(cfg["site"], "requests")
        todo["requests"] = (value or {}).get("items", []) if isinstance(value, dict) else []
    else:
        todo["kv"] = "skipped"

    last_scan = state.data.get("lastScan")
    if args.scan or not last_scan or at - parse_time(last_scan) >= SCAN_EVERY:
        found = search_reasons(state)
        for key, hit in found.items():
            rec = state.prs.get(key)
            if rec is None:
                rec = new_record(key, hit["item"], hit["reasons"], cfg["me"], iso(at))
                state.prs[key] = rec
                todo["newPrs"].append(key)
            else:
                # PRs stay listed while open even after a team request is satisfied,
                # the same way the email thread keeps coming.
                rec["reasons"] = sorted(set(rec.get("reasons", [])) | hit["reasons"])
                rec["title"] = hit["item"]["title"]
                rec["draft"] = bool(hit["item"].get("draft"))
                rec["updatedAt"] = hit["item"]["updated_at"]
            rec["lastSeen"] = iso(at)
        # Anything open in the state that no search returned: check whether it closed.
        for key, rec in state.prs.items():
            if rec.get("state") == "OPEN" and key not in found:
                pr, _ = fetch_pr(state, key, at)
                refresh_fields(rec, pr)
                if rec["state"] != "OPEN":
                    todo["closed"].append(key)
        state.data["lastScan"] = iso(at)
        todo["scanned"] = True
    else:
        todo["scanned"] = False

    for key, rec in state.prs.items():
        if not rec.get("pinned") or rec.get("hidden") or not visible(state, rec, at):
            continue
        if rec.get("state") != "OPEN" and rec.get("statusSyncedAt") and rec.get("closedAt") and \
                parse_time(rec["statusSyncedAt"]) > parse_time(rec["closedAt"]):
            continue
        since = parse_time(rec["statusSyncedAt"]) - timedelta(minutes=10) if rec.get("statusSyncedAt") \
            else first_since(state, rec, at)
        pr, items = fetch_pr(state, key, since)
        was_open = rec.get("state") == "OPEN"
        refresh_fields(rec, pr)
        if was_open and rec["state"] != "OPEN" and key not in todo["closed"]:
            todo["closed"].append(key)
        added = status_from_timeline(state, rec, items) + status_from_snapshot(state, rec, pr, at)
        rec["ai"] = ai_verdicts(pr)
        rec["statusSyncedAt"] = iso(at)
        if added:
            todo["statusAdded"][key] = added
        cursor = rec.get("changelogTo")
        fresh = [n for n in items if node_time(n) and (not cursor or node_time(n) > cursor)
                 and kind_of_actor(state, n) != "bot"]
        # Each sync only fetches the last few minutes, so remember the newest activity:
        # the PR keeps asking for a change log until one covers it, however long the
        # next Claude run takes to come round.
        if fresh:
            rec["activityAt"] = max([rec.get("activityAt") or ""] + [node_time(n) for n in fresh])
        pending = bool(cursor and rec.get("activityAt") and rec["activityAt"] > cursor)
        if pending or not cursor:
            todo["needsChangelog"].append({"key": key, "since": cursor or iso(first_since(state, rec, at)),
                                           "newItems": len(fresh)})

    for key, rec in state.prs.items():
        if published(state, rec, at) and not rec.get("nickname"):
            todo["needsNickname"].append({"key": key, "title": rec["title"], "author": rec["author"]})
    if todo["needsNickname"]:
        todo["nicknamesInUse"] = sorted(r["nickname"] for r in state.prs.values()
                                        if r.get("nickname") and published(state, r, at))

    state.data["lastSync"] = iso(at)
    state.save()
    emit(todo)
    return 0


def first_since(state: State, rec: dict, at: datetime) -> datetime:
    """Where a new change log starts: the PR's creation or changelogDays ago, whichever is later."""
    floor = at - timedelta(days=state.config["changelogDays"])
    created = rec.get("createdAt")
    return max(floor, parse_time(created)) if created else floor


def published(state: State, rec: dict, at: datetime) -> bool:
    """On the site: everything visible, plus merged PRs for /merged."""
    if visible(state, rec, at):
        return True
    if rec.get("state") != "MERGED" or not rec.get("closedAt"):
        return False
    return at - parse_time(rec["closedAt"]) <= timedelta(days=state.config["mergedDays"])


def visible(state: State, rec: dict, at: datetime) -> bool:
    if rec.get("state") == "OPEN":
        return True
    if not rec.get("pinned") or not rec.get("closedAt"):
        return False
    return at - parse_time(rec["closedAt"]) <= timedelta(days=state.config["closedDays"])


# --------------------------------------------------------------------------- change log


def trim(text: str, limit: int) -> str:
    text = (text or "").strip()
    return text if len(text) <= limit else text[:limit] + " …[truncated]"


def readable_events(state: State, items: list[dict], since: str, max_chars: int) -> list[dict]:
    events = []
    for node in items:
        at = node_time(node)
        if not at or at <= since:
            continue
        who = kind_of_actor(state, node)
        if who == "bot":
            continue
        kind = node["__typename"]
        base = {"at": at, "actor": login_of(node), "who": who, "url": node.get("url")}
        if kind == "PullRequestCommit":
            events.append({**base, "type": "commit", "sha": node["commit"]["oid"][:10],
                           "text": node["commit"]["messageHeadline"]})
        elif kind == "IssueComment":
            events.append({**base, "type": "comment", "text": trim(node.get("body"), max_chars)})
        elif kind == "PullRequestReview":
            inline = [{"path": c.get("path"), "text": trim(c.get("body"), max_chars // 2), "url": c.get("url")}
                      for c in ((node.get("comments") or {}).get("nodes") or [])]
            if is_empty_review(node) and not inline:
                continue
            events.append({**base, "type": f"review:{node['state'].lower()}",
                           "text": trim(node.get("body"), max_chars), "inline": inline})
        elif kind == "CrossReferencedEvent":
            src = node.get("source") or {}
            if not src.get("number"):
                continue
            events.append({**base, "actor": (src.get("author") or {}).get("login") or "unknown",
                           "type": "cross-reference", "text": f"#{src['number']} {src.get('title')}",
                           "url": src.get("url")})
        else:
            label = re.sub(r"(?<!^)(?=[A-Z])", " ", kind.replace("Event", "")).lower()
            events.append({**base, "type": label, "text": ""})
    return sorted(events, key=lambda e: e["at"])


def group_bursts(events: list[dict], gap: timedelta = BURST_GAP) -> list[dict]:
    """One burst per actor per stretch of activity with no gap longer than `gap`."""
    by_actor: dict[str, list[dict]] = {}
    for event in sorted(events, key=lambda e: e["at"]):
        by_actor.setdefault(event.get("actor") or "unknown", []).append(event)
    bursts = []
    for actor, items in by_actor.items():
        current: list[dict] = []
        for event in items:
            if current and parse_time(event["at"]) - parse_time(current[-1]["at"]) > gap:
                bursts.append(current)
                current = []
            current.append(event)
        if current:
            bursts.append(current)
    result = [{"start": b[0]["at"], "end": b[-1]["at"], "actor": b[0].get("actor") or "unknown",
               "count": len(b), "events": b} for b in bursts]
    return sorted(result, key=lambda b: b["start"])


def cmd_events(args) -> int:
    state = State()
    rec = state.find(args.pr)
    at = now()
    since = rec.get("changelogTo") or iso(first_since(state, rec, at))
    pr, items = fetch_pr(state, rec["key"], parse_time(since) - timedelta(minutes=1))
    events = readable_events(state, items, since, args.max_chars)
    last_entries = [e for e in state.data["entries"] if e["pr"] == rec["key"]]
    last_entries.sort(key=lambda e: e["start"], reverse=True)
    emit({
        "key": rec["key"], "title": pr["title"], "author": rec["author"], "url": pr["url"],
        "state": pr["state"], "draft": pr["isDraft"], "ci": rec.get("ci"),
        "conflicts": rec.get("conflicts"), "headline": rec.get("headline"),
        "range": {"from": since, "to": iso(at)},
        "recentStatus": rec.get("statusEvents", [])[-5:],
        "latestEntry": last_entries[0] if last_entries else None,
        "eventCount": len(events),
        "bursts": group_bursts(events),
    })
    return 0


def entry_id(key: str, start: str) -> str:
    return f"{key.replace('/', '-')}-{start.replace(':', '').replace('-', '')}"


def cmd_apply(args) -> int:
    state = State()
    rec = state.find(args.pr)
    raw = json.loads(Path(args.entries).read_text(encoding="utf-8")) if args.entries != "-" else []
    if not isinstance(raw, list):
        die("entries file must hold a JSON list")
    stamp = iso(now())
    by_id = {e["id"]: e for e in state.data["entries"]}
    added = updated = 0
    for item in raw:
        for field in ("start", "title", "bullets"):
            if not item.get(field):
                die(f"entry is missing {field!r}: {item}")
        start = iso(parse_time(item["start"]))
        eid = item.get("id") or entry_id(rec["key"], start)
        entry = {
            "id": eid, "pr": rec["key"], "start": start,
            "end": iso(parse_time(item.get("end") or item["start"])),
            "title": item["title"].strip(), "bullets": [str(b).strip() for b in item["bullets"]],
            "actors": item.get("actors") or [], "links": item.get("links") or [],
            "updated": stamp,
        }
        if eid in by_id:
            updated += 1
        else:
            added += 1
        by_id[eid] = entry
    state.data["entries"] = sorted(by_id.values(), key=lambda e: e["start"])
    rec["changelogTo"] = iso(parse_time(args.to))
    if args.headline:
        rec["headline"] = args.headline.strip()
        rec["headlineAt"] = stamp
    state.save()
    print(f"{rec['key']}: {added} added, {updated} updated, covered to {rec['changelogTo']}")
    return 0


# --------------------------------------------------------------------------- edits


def write_choice(state: State, field: str, key: str, value: bool) -> None:
    def patch(v):
        v.setdefault(field, {})[key] = value
    if not kv_update(state.config["site"], "choices", patch, {}):
        print(f"warning: could not save {field} for {key} to the site; the next sync may undo it",
              file=sys.stderr)


def cmd_set(args) -> int:
    state = State()
    rec = state.find(args.pr)
    if args.nickname is not None:
        rec["nickname"] = args.nickname.strip() or None
    if args.headline is not None:
        rec["headline"] = args.headline.strip() or None
        rec["headlineAt"] = iso(now())
    for flag, field, value in ((args.pin, "pins", True), (args.unpin, "pins", False),
                               (args.hide, "hidden", True), (args.unhide, "hidden", False)):
        if flag:
            rec["pinned" if field == "pins" else "hidden"] = value
            if field == "pins" and value:
                rec["hidden"] = False
            if not args.no_kv:
                write_choice(state, field, rec["key"], value)
    state.save()
    emit({k: rec.get(k) for k in ("key", "nickname", "headline", "pinned", "hidden")})
    return 0


def cmd_add(args) -> int:
    state = State()
    key = state.key_for(args.pr)
    owner, name, number = full_repo(state, key)
    pr, _ = fetch_pr(state, key, now())
    rec = state.prs.get(key)
    if rec is None:
        item = {
            "repository_url": f"https://api.github.com/repos/{owner}/{name}",
            "number": number, "html_url": pr["url"], "title": pr["title"],
            "user": {"login": (pr.get("author") or {}).get("login")}, "draft": pr["isDraft"],
            "created_at": pr["createdAt"], "updated_at": pr["updatedAt"],
        }
        rec = new_record(key, item, {"manual"}, state.config["me"], iso(now()))
        state.prs[key] = rec
    else:
        rec["reasons"] = sorted(set(rec.get("reasons", [])) | {"manual"})
    refresh_fields(rec, pr)
    rec["hidden"] = False
    if args.pin:
        rec["pinned"] = True
    state.save()
    if args.pin and not args.no_kv:
        write_choice(state, "pins", key, True)
    emit({k: rec.get(k) for k in ("key", "title", "author", "state", "pinned")})
    return 0


def cmd_requests(args) -> int:
    state = State()
    value, _ = kv_get(state.config["site"], "requests")
    emit((value or {}).get("items", []) if isinstance(value, dict) else [])
    return 0


def cmd_request_done(args) -> int:
    state = State()
    taken: list[dict] = []

    def patch(v):
        items = v.setdefault("items", [])
        taken.extend(i for i in items if i.get("id") == args.id)
        v["items"] = [i for i in items if i.get("id") != args.id]

    if not kv_update(state.config["site"], "requests", patch, {"items": []}):
        die("could not update the request list on the site")
    if not taken:
        die(f"no request with id {args.id!r}")
    state.data["requestLog"] = (state.data["requestLog"] + [
        {**taken[0], "doneAt": iso(now()), "note": args.note or ""}
    ])[-50:]
    state.save()
    print(f"done: {taken[0].get('text')!r}")
    return 0


def cmd_request_hold(args) -> int:
    """Mark a request as held, so the scheduler stops starting Claude for it.

    The note shows under the request in the box. Interactive runs still see and
    handle held requests; only scheduled.py skips them.
    """
    state = State()
    found: list[dict] = []

    def patch(v):
        for item in v.setdefault("items", []):
            if item.get("id") == args.id:
                item["held"] = {"at": iso(now()), "note": args.note}
                found.append(item)

    if not kv_update(state.config["site"], "requests", patch, {"items": []}):
        die("could not update the request list on the site")
    if not found:
        die(f"no request with id {args.id!r}")
    print(f"held: {found[0].get('text')!r}")
    return 0


def cmd_status_events(args) -> int:
    state = State()
    events = state.data["statusEvents"]
    for ident, value in ((args.enable, True), (args.disable, False)):
        if not ident:
            continue
        match = [e for e in events if e["id"] == ident]
        if not match:
            die(f"no status event {ident!r}; ids: {', '.join(e['id'] for e in events)}")
        match[0]["enabled"] = value
    if args.enable or args.disable:
        state.save()
    emit(events)
    return 0


def cmd_status(args) -> int:
    state = State()
    at = now()
    rows = []
    for key, rec in sorted(state.prs.items(), key=lambda kv: kv[1].get("updatedAt") or "", reverse=True):
        if not args.all and not published(state, rec, at):
            continue
        flags = "".join(c for c, on in (("P", rec.get("pinned")), ("H", rec.get("hidden")),
                                        ("D", rec.get("draft"))) if on)
        rows.append(f"{key:<14} {flags:<3} {rec.get('state', ''):<7} {rec.get('author') or '':<16} "
                    f"{rec.get('nickname') or '-':<24} {rec['title'][:60]}")
    print("\n".join(rows) or "no PRs yet; run sync")
    print(f"\nlast sync {state.data.get('lastSync')}, last scan {state.data.get('lastScan')}")
    return 0


# --------------------------------------------------------------------------- site


def read_schedule() -> dict | None:
    """The scheduled job's health (scripts/scheduled.py writes it), for the site footer."""
    try:
        return json.loads((DATA_DIR / "schedule.json").read_text())
    except (OSError, json.JSONDecodeError):
        return None


def public_data(state: State) -> dict:
    at = now()
    keys = {k for k, rec in state.prs.items() if published(state, rec, at)}
    prs = []
    for key in keys:
        rec = state.prs[key]
        prs.append({k: rec.get(k) for k in (
            "key", "repo", "number", "url", "title", "author", "draft", "state", "createdAt",
            "updatedAt", "closedAt", "reasons", "pinned", "hidden", "nickname", "headline",
            "headlineAt", "ci", "conflicts", "ai")} | {
            "tickets": tickets_in(rec.get("title")),
            "statusEvents": [{k: e.get(k) for k in ("id", "type", "at", "lastAt", "label", "count", "url")}
                             for e in rec.get("statusEvents", [])],
        })
    prs.sort(key=lambda p: p.get("updatedAt") or "", reverse=True)
    cfg = state.config
    return {
        "title": cfg["title"], "me": cfg["me"], "timeZone": cfg["timeZone"],
        "jiraUrl": cfg["jiraUrl"], "teamMembers": cfg["teamMembers"], "teams": cfg["teams"],
        "mergedDays": cfg["mergedDays"],
        "triageBots": cfg["triageBots"], "dependencyBots": cfg["dependencyBots"],
        "generatedAt": iso(at), "lastScan": state.data.get("lastScan"),
        "statusEvents": state.data["statusEvents"],
        "schedule": read_schedule(),
        "prs": prs,
        "entries": [e for e in state.data["entries"] if e["pr"] in keys],
    }


def build_site(state: State) -> Path:
    out = DATA_DIR / "site"
    if out.exists():
        shutil.rmtree(out)
    shutil.copytree(SITE_TEMPLATE, out)
    (out / "data.json").write_text(json.dumps(public_data(state), indent=1, ensure_ascii=False),
                                   encoding="utf-8")
    return out


def cmd_build(args) -> int:
    state = State()
    out = build_site(state)
    print(f"built {out}")
    print(f"local preview: python3 -m http.server -d {out} 8765")
    return 0


def require_login() -> str:
    proc = run(["yard", "whoami", "--json"], capture_output=True)
    email = ""
    if proc.returncode == 0:
        try:
            email = str(json.loads(proc.stdout).get("email") or "")
        except json.JSONDecodeError:
            email = ""
    if not email:
        die("not signed in to Yard. Run `yard login` and try again")
    return email


def cmd_publish(args) -> int:
    state = State()
    site = state.config["site"]
    email = require_login()
    out = build_site(state)
    links = [p for p in out.rglob("*") if p.is_symlink()]
    if links:
        die(f"yard refuses symlinks: {links}")
    if args.dry_run:
        print(f"dry run as {email}: built {out}, would publish https://{site}.yard.roversvc.com/")
        return 0
    proc = run(["yard", "publish", str(out), site, "--spa", "--yes", "--json"], capture_output=True)
    if proc.returncode != 0:
        sys.stderr.write((proc.stdout or "") + (proc.stderr or ""))
        die(f"yard publish failed (exit {proc.returncode})")
    state.data["lastPublish"] = iso(now())
    state.save()
    print(f"published https://{site}.yard.roversvc.com/")
    return 0


# --------------------------------------------------------------------------- main


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = parser.add_subparsers(dest="command", required=True)

    p = sub.add_parser("sync", help="find PRs, refresh pinned ones, print the to-do list")
    p.add_argument("--scan", action="store_true", help="run discovery even if the last scan is recent")
    p.add_argument("--no-kv", action="store_true", help="don't read pins, hides or requests from the site")
    p.set_defaults(func=cmd_sync)

    p = sub.add_parser("events", help="a PR's activity since its change-log cursor, as bursts")
    p.add_argument("pr")
    p.add_argument("--max-chars", type=int, default=1500)
    p.set_defaults(func=cmd_events)

    p = sub.add_parser("apply", help="upsert change-log entries and move the cursor")
    p.add_argument("pr")
    p.add_argument("entries", help="JSON list of entries, or - for none")
    p.add_argument("--to", required=True, help="the range end `events` printed")
    p.add_argument("--headline")
    p.set_defaults(func=cmd_apply)

    p = sub.add_parser("set", help="nickname, headline, pin or hide one PR")
    p.add_argument("pr")
    p.add_argument("--nickname")
    p.add_argument("--headline")
    for flag in ("pin", "unpin", "hide", "unhide"):
        p.add_argument(f"--{flag}", action="store_true")
    p.add_argument("--no-kv", action="store_true")
    p.set_defaults(func=cmd_set)

    p = sub.add_parser("add", help="watch a PR the searches don't find")
    p.add_argument("pr")
    p.add_argument("--pin", action="store_true")
    p.add_argument("--no-kv", action="store_true")
    p.set_defaults(func=cmd_add)

    sub.add_parser("requests", help="print the request box").set_defaults(func=cmd_requests)

    p = sub.add_parser("request-done", help="remove a handled request from the box")
    p.add_argument("id")
    p.add_argument("--note")
    p.set_defaults(func=cmd_request_done)

    p = sub.add_parser("request-hold", help="mark a request as waiting for an interactive run")
    p.add_argument("id")
    p.add_argument("--note", required=True)
    p.set_defaults(func=cmd_request_hold)

    p = sub.add_parser("status-events", help="list or toggle the status-update types")
    p.add_argument("--enable")
    p.add_argument("--disable")
    p.set_defaults(func=cmd_status_events)

    p = sub.add_parser("status", help="one line per PR")
    p.add_argument("--all", action="store_true", help="include closed and dropped PRs")
    p.set_defaults(func=cmd_status)

    sub.add_parser("build").set_defaults(func=cmd_build)

    p = sub.add_parser("publish")
    p.add_argument("--dry-run", action="store_true")
    p.set_defaults(func=cmd_publish)

    args = parser.parse_args(argv)
    return args.func(args)


if __name__ == "__main__":
    sys.exit(main())
