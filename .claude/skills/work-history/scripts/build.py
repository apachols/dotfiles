#!/usr/bin/env python3
"""Join collected activity into one self-contained work-history page.

Usage: build.py <dir> [--out index.html]

<dir> holds report.json (person, window, areas, bases, coverage), github.json
(from github.py) and entries.tsv (every other source, one line per data point:
date, source, area, text, link). SKILL.md describes each file. Exits 1 and lists
the problems when an entry has no area, a bad date or an unusable link.
"""

import argparse
import json
import re
import sys
from datetime import date
from pathlib import Path

TEMPLATE = Path(__file__).resolve().parent.parent / "assets" / "template.html"
SOURCES = {"slack", "jira", "confluence", "artifact", "github"}
VERBS = {"merged": "Merged", "opened": "Opened", "closed": "Opened, later closed unmerged",
         "reviewed": "Reviewed", "commented": "Commented on"}


def resolve(link, bases):
    """Expand shorthand such as jira:ABC-1 with the prefix in report.json's bases."""
    scheme, _, rest = link.partition(":")
    if scheme in bases:
        return bases[scheme] + rest
    return link


def expand_bullet(text, bases):
    return re.sub(r"\]\(([^)\s]+)\)", lambda m: f"]({resolve(m[1], bases)})", text)


def main():
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("dir", type=Path)
    parser.add_argument("--out", type=Path)
    args = parser.parse_args()

    report = json.loads((args.dir / "report.json").read_text())
    window, areas, bases = report["window"], report["areas"], report.get("bases", {})
    ids = {a["id"] for a in areas}
    pinned = report.get("github", {})
    problems, entries = [], []

    def add(where, day, source, area, text, url, **extra):
        try:
            date.fromisoformat(day)
        except ValueError:
            problems.append(f"{where}: bad date {day!r}")
            return
        if not window["start"] <= day <= window["end"]:
            problems.append(f"{where}: {day} is outside the window")
        if area not in ids:
            problems.append(f"{where}: no area (got {area!r}): {text}")
        if url and not url.startswith("https://"):
            problems.append(f"{where}: link is not https: {url!r}")
        entries.append({"d": day, "s": source, "a": area, "t": text, "u": url, **extra})

    github = args.dir / "github.json"
    for item in json.loads(github.read_text()) if github.exists() else []:
        ref = item["ref"]
        if ref in report.get("skip", []):
            continue
        area = pinned.get(ref) or next(
            (a["id"] for a in areas if any(re.search(p, item["title"], re.I) for p in a.get("match", []))), None)
        mine = item["kind"] in ("merged", "opened", "closed")
        note = [ref] if mine else [ref, f"by {item['author']}"]
        if mine and item["opened"] != item["date"]:
            note.append(f"opened {item['opened']}")
        if item.get("last", item["date"]) != item["date"]:
            note.append(f"through {item['last']}")
        add(ref, item["date"], "pr" if mine else "review", area,
            f"{VERBS[item['kind']]}: {item['title']}", item["url"], n=", ".join(note))

    lines = args.dir / "entries.tsv"
    for number, line in enumerate(lines.read_text().splitlines() if lines.exists() else [], 1):
        if not line.strip() or line.startswith("#"):
            continue
        parts = line.split("\t")
        if len(parts) != 5:
            problems.append(f"entries.tsv:{number}: {len(parts)} columns, need 5")
            continue
        day, source, area, text, link = (p.strip() for p in parts)
        if source not in SOURCES:
            problems.append(f"entries.tsv:{number}: unknown source {source!r}")
        add(f"entries.tsv:{number}", day, source, area, text, resolve(link, bases))

    for area in areas:
        days = [e["d"] for e in entries if e["a"] == area["id"]]
        if not days:
            problems.append(f"area {area['id']!r} has no entries")
            continue
        area["start"], area["end"], area["n"] = min(days), max(days), len(days)
        area["bullets"] = [expand_bullet(b, bases) for b in area["bullets"]]
        for link in re.findall(r"\]\(([^)]*)\)", " ".join(area["bullets"])):
            if not link.startswith("https://"):
                problems.append(f"area {area['id']!r}: bullet link is not https: {link!r}")
        area.pop("match", None)
    if problems:
        sys.exit("\n".join(problems))

    entries.sort(key=lambda e: e["d"], reverse=True)
    areas.sort(key=lambda a: (a["end"], a["start"]), reverse=True)
    data = {k: report[k] for k in ("person", "window", "coverage")} | {
        "areas": areas, "entries": entries, "built": date.today().isoformat()}
    blob = json.dumps(data, ensure_ascii=False).replace("<", "\\u003c")
    out = args.out or args.dir / "index.html"
    out.write_text(TEMPLATE.read_text().replace("/*DATA*/null", blob))
    counts = {}
    for entry in entries:
        counts[entry["s"]] = counts.get(entry["s"], 0) + 1
    print(json.dumps({"entries": counts, "areas": {a["id"]: a["n"] for a in areas}, "out": str(out)}, indent=1))


if __name__ == "__main__":
    main()
