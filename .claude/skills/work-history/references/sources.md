# Reading each source

Slack, Jira and Confluence are behind the gateway MCP in codemode. Scripts start with
`/* @codemode unwrap-mcp-results */ async () => { ... }`. Find exact tool names and parameters with
`portal_codemode_search`.

## Limits that lose data quietly

- **Each response is cut at about 40,000 characters**, marked `--- TRUNCATED ---`. Return compact
  lines (date, title, link) and keep each call under 35,000. If the marker appears, fetch the
  missing part again.
- **Long calls time out and return nothing.** Split the window into months, or half-months for busy
  Slack users. Stop at a deadline inside the script and return the windows that didn't finish.
- **Too many calls at once get rate-limited (HTTP 429).** Run at most 2 Slack calls at once, and 4
  for Jira and Confluence. On a 429, wait 6 seconds and retry the same page. These numbers worked
  in practice. They aren't Slack's documented limit, so go down to 1 if 429s keep coming.
- **A search that stopped early looks like a quiet month.** Don't write entries or `coverage` for a
  window until it reports `ok`.

## Slack

- Find the user id with the user search tool.
- Use [`scripts/slack_search.js`](../scripts/slack_search.js): set its first three lines and paste it
  into the codemode execute tool. It handles paging, 429s, the deadline and the output limit, and
  starts with one status line per window. Rerun an `UNFINISHED` window from the day before its last
  message. Send one of these calls at a time, because its limit of 2 applies to each call.
- Run it twice per window, one for public and one for private channels. Both take `filters: "from:<@USERID> after:YYYY-MM-DD before:YYYY-MM-DD"`, empty
  `natural_language_query`, `sort: "timestamp"`, `limit: 20`, `include_context: false`.
- **`after:` and `before:` exclude the day you give.** For March, use `after:` the last day of
  February and `before:` April 1.
- Page with the cursor in `pagination_info`. A page takes about half a second.
- Results are text. Split on `### Result`, then group by channel and thread (`thread_ts=` in the
  permalink) so a conversation becomes one entry. Drop threads under about 90 characters.
- **To read a whole thread, pass the parent message's timestamp** (`parent=` in the script's output).
  A reply's timestamp returns only that reply. Thread reads count toward the limit of 2.
- Private channels: use the public-and-private search tool with `channel_types: "private_channel"`.
  **Always set `channel_types`.** The default also returns direct and group messages.
- **Private results cover only channels the user is in.** For a coworker, that means channels the two
  share. Say so in `coverage`, and don't read a gap as inactivity.
- Results can include comments on canvases and files, in channels named `FC:...`. Most are too short to use.

## Jira

Get the cloud id, then the person's account id by name. Useful JQL:

| Query | Use |
|---|---|
| `assignee = ID AND resolved >= START AND resolved <= END` | Finished work |
| `reporter = ID AND created >= START AND created <= END` | Tickets they wrote |
| `assignee was ID AND updated >= START` | Work handed to someone else. Check who finished it |
| `issue in updatedBy(ID, "START", "END")` | Last resort. Full of bulk edits to old tickets |

Page with `nextPageToken`. Return key, summary, status, created, resolved, assignee, reporter, epic.
Epics are the best guide to areas.

## Confluence

- Pages written: `creator = ID AND created >= START AND type in (page, blogpost)`
- Comments: `creator = ID AND created >= START AND type = comment`, grouped by page into one entry
- Pages edited: `contributor = ID AND lastmodified >= START`
- **The last-modified date is the last edit by anyone.** Use edited pages as hints, and say so in
  `coverage` if any are listed.

## Claude artifacts

- For the user's own report, `list_artifacts` marks theirs `mine`. The date is the last change, not
  creation.
- For a coworker, neither the list nor `get_artifact` names an artifact's owner. Use only artifacts
  the person linked in their own Slack messages, PRs, tickets or comments. Never assume that a
  shared artifact is theirs.

## GitHub

`github.py` covers one org and needs `gh` signed in with access to its private repos. It stops if a
query passes GitHub's 1,000-result cap. Work in personal repos and commits without a PR are not
included.
