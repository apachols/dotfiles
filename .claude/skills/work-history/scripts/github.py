#!/usr/bin/env python3
"""Collect one person's GitHub activity in a date window, using the gh CLI.

Usage: github.py <login> --org ORG --start YYYY-MM-DD --end YYYY-MM-DD --out github.json

Writes a list of entries: PRs they authored and PRs by others that they reviewed
or commented on. Dates are UTC and inclusive.
"""

import argparse
import json
import re
import subprocess
import sys
from concurrent.futures import ThreadPoolExecutor
from datetime import date, timedelta
from pathlib import Path

SEARCH_CAP = 1000  # GitHub search never returns more results than this per query

COMMON = "number title url createdAt repository{nameWithOwner} author{login}"
FIELDS = {
    "authored": COMMON + " state isDraft mergedAt closedAt additions deletions baseRefName body",
    "reviewed": COMMON + " reviews(author:$login,first:50){nodes{submittedAt state comments{totalCount}}}",
    "commented": COMMON + " comments(first:100){nodes{createdAt author{login}}}",
}


def gql(query, **variables):
    cmd = ["gh", "api", "graphql", "-f", f"query={query}"]
    for key, value in variables.items():
        if value is not None:
            cmd += ["-f", f"{key}={value}"]
    result = subprocess.run(cmd, capture_output=True, text=True, timeout=60)
    if result.returncode:
        sys.exit(f"gh failed: {result.stderr.strip()}")
    return json.loads(result.stdout)["data"]


def search(kind, search_query, login):
    declare = "$q:String!,$c:String" + (",$login:String!" if "$login" in FIELDS[kind] else "")
    query = (
        f"query({declare}){{search(query:$q,type:ISSUE,first:50,after:$c)"
        f"{{issueCount pageInfo{{hasNextPage endCursor}} nodes{{... on PullRequest{{{FIELDS[kind]}}}}}}}}}"
    )
    extra = {"login": login} if "$login" in declare else {}
    nodes, cursor = [], None
    while True:
        page = gql(query, q=search_query, c=cursor, **extra)["search"]
        if page["issueCount"] > SEARCH_CAP:
            sys.exit(f"{page['issueCount']} results for {search_query!r}: use a shorter window")
        nodes += [n for n in page["nodes"] if n]
        if not page["pageInfo"]["hasNextPage"]:
            return nodes
        cursor = page["pageInfo"]["endCursor"]


def months(start, end):
    """Split the window into calendar months so queries run in parallel."""
    out, day = [], date.fromisoformat(start)
    last = date.fromisoformat(end)
    while day <= last:
        month_end = (day.replace(day=28) + timedelta(days=4)).replace(day=1) - timedelta(days=1)
        out.append(f"{day}..{min(month_end, last)}")
        day = month_end + timedelta(days=1)
    return out


def excerpt(body, limit=500):
    body = re.sub(r"<!--.*?-->|!?\[[^\]]*\]\([^)]*\)|https?://\S+|<[^>]+>", " ", body or "", flags=re.S)
    return re.sub(r"\s+", " ", body).strip()[:limit]


def main():
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("login")
    parser.add_argument("--org", required=True)
    parser.add_argument("--start", required=True)
    parser.add_argument("--end", required=True)
    parser.add_argument("--out", required=True)
    args = parser.parse_args()
    login, start, end = args.login, args.start, args.end
    inside = lambda stamp: bool(stamp) and start <= stamp[:10] <= end

    base = f"org:{args.org} is:pr"
    jobs = {}
    with ThreadPoolExecutor(4) as pool:
        for span in months(start, end):
            jobs[pool.submit(search, "authored", f"{base} author:{login} created:{span}", login)] = "authored"
            jobs[pool.submit(search, "authored", f"{base} author:{login} merged:{span}", login)] = "authored"
        for kind, term in (("reviewed", "reviewed-by"), ("commented", "commenter")):
            query = f"{base} {term}:{login} -author:{login} updated:>={start}"
            jobs[pool.submit(search, kind, query, login)] = kind
    found = {"authored": {}, "reviewed": {}, "commented": {}}
    for job, kind in jobs.items():
        found[kind].update({n["url"]: n for n in job.result()})

    entries = []

    def add(node, kind, day, **extra):
        entries.append({
            "date": day[:10], "source": "github", "kind": kind, "title": node["title"].strip(),
            "url": node["url"], "ref": f"{node['repository']['nameWithOwner'].split('/')[1]}#{node['number']}",
            "author": (node["author"] or {}).get("login", "ghost"), **extra,
        })

    for node in found["authored"].values():
        if inside(node["mergedAt"]):
            kind, day = "merged", node["mergedAt"]
        elif inside(node["createdAt"]):
            kind, day = ("closed" if node["state"] == "CLOSED" else "opened"), node["createdAt"]
        else:
            continue
        add(node, kind, day, opened=node["createdAt"][:10], draft=node["isDraft"], base=node["baseRefName"],
            size=node["additions"] + node["deletions"], excerpt=excerpt(node["body"]))
    reviewed = set()
    for url, node in found["reviewed"].items():
        reviews = sorted((r for r in node["reviews"]["nodes"] if inside(r["submittedAt"])), key=lambda r: r["submittedAt"])
        if reviews:
            reviewed.add(url)
            add(node, "reviewed", reviews[0]["submittedAt"], last=reviews[-1]["submittedAt"][:10],
                rounds=len(reviews), comments=sum(r["comments"]["totalCount"] for r in reviews),
                approved=any(r["state"] == "APPROVED" for r in reviews))
    for url, node in found["commented"].items():
        days = sorted(c["createdAt"] for c in node["comments"]["nodes"]
                      if (c["author"] or {}).get("login", "").lower() == login.lower() and inside(c["createdAt"]))
        if days and url not in reviewed:
            add(node, "commented", days[0], comments=len(days))

    entries.sort(key=lambda e: e["date"])
    Path(args.out).write_text(json.dumps(entries, indent=1))
    counts = {}
    for entry in entries:
        counts[entry["kind"]] = counts.get(entry["kind"], 0) + 1
    print(json.dumps(counts))


if __name__ == "__main__":
    main()
