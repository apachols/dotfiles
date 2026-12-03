---
name: pr-bot-fixes
description: 'Work through the bot review comments on a GitHub PR (claude[bot], rover-codex-reviewer[bot], copilot and other [bot] reviewers): assess each one, fix the ones worth fixing, and print a numbered list with each comment''s link, status and a ready-to-paste reply. Targets the PR given, or the PR for the current branch; covers every unresolved bot comment unless told which ones. Use when the user says /pr-bot-fixes, or asks to resolve, address, fix or triage the bot comments on a PR.'
metadata:
  tags: "PR, Code Review, Bots, GitHub"
  category: "productivity"
---

# pr-bot-fixes

Assess and fix the bot review comments on one PR, then report on each in a fixed
format. Never post to GitHub: the user posts the replies.

## Arguments

All optional, in any order:

- **The PR**: a number (`108378`) or URL. Default: the PR for the current branch
  (`gh pr view --json number`). Stop and ask if there is none.
- **Which comments**: comment URLs (`...#discussion_r4774496822`) or ids. Default:
  every unresolved bot comment.
- **Guidance**: what the user wants done differently, e.g. "skip the rename on r123,
  do r456 instead" or "do it in a worktree". It overrides your own assessment.

## Step 1: Fetch the comments

`gh` may need the sandbox disabled to reach the network. Retry once that way if it
reports `network is unreachable`.

```bash
gh pr view <N> --json number,headRefName,baseRefName,title,state,url
gh api --paginate repos/<owner>/<repo>/pulls/<N>/comments \
  --jq '.[] | select(.user.type == "Bot" or (.user.login | endswith("[bot]")))
        | {id, user: .user.login, path, line, in_reply_to_id, html_url, body}'
```

- Keep only top-level comments (`in_reply_to_id == null`). Read the replies under
  each one too, since the user may have answered a bot already.
- Drop resolved threads. Get `isResolved` from the GraphQL `reviewThreads`
  connection: `gh api graphql` on `pullRequest.reviewThreads { isResolved comments(first:1) { nodes { databaseId } } }`.
- Also read bot review bodies (`pulls/<N>/reviews`) and bot issue comments
  (`issues/<N>/comments`). Include any that hold a real finding. Summary bodies that
  only list the inline comments add nothing.
- Order the list the way the user referred to the comments, otherwise by file and line.

## Step 2: Get onto the PR branch

- If the current checkout is on the PR's head branch and clean, work here.
- Otherwise, or if the user asked for a worktree, make one:
  `git fetch origin <head>` then
  `git worktree add ../<repo>-wt-<N> -B <head> origin/<head>`.
  Don't switch the user's main checkout yourself.

## Step 3: Assess every comment before changing anything

Read the code each comment points at and the PR's full diff
(`git diff origin/<base>...HEAD`). For each comment, decide:

- **fix**: the bot is right and the fix belongs in this PR.
- **no action**: the bot is wrong, the point is out of scope, or another comment
  supersedes it. Write down the reason, because it becomes the reply.
- **partial**: fix part of it and say which part.

Look for comments that overlap or conflict, such as a rename of a helper that
another comment deletes. Settle them together, and follow the user's guidance where
they named a preference. If a fix needs a fact you can't check (an external URL, a
product decision), make the reasonable choice, mark it in the code, and raise it in
the report. Don't guess silently.

## Step 4: Fix

- Follow the repo's CLAUDE.md files and the existing patterns the bot points to,
  e.g. reuse `BrandValueMap` rather than inventing a new mapping.
- Change tests in lockstep. When a fix moves logic between modules, move its tests
  with it, and add the regression test the bot asks for. Check that the new test
  fails against the old behavior, not only that it passes.
- **When you move tests or helpers, check the names each class body uses at import
  time.** Decorators like `@override_flag(**{SOME_FLAG: True})` and class
  attributes run when the module loads. A constant defined further down the file
  then raises `NameError`, and the whole test module fails to import. Define
  module-level constants above the first class that uses them.
- If a template's translatable string or its location changes, regenerate
  translations.
- Grep for the old names, including in comments and docs, after any rename or
  removal.

## Step 5: Check

- Run the linters and type checkers the repo's CLAUDE.md names on the changed
  files (in `web`: `ruff format`, `ruff check`, and
  `python -m mypy --config-file config/mypy.ini --explicit-package-bases <files>`).
- **Don't run unit tests without asking.** Offer to run only the changed test files,
  or better the changed test classes. Name them in the report. A test module that
  doesn't import fails CI as a whole, so recommend at least running each changed
  test module.
- Don't commit or push unless the user asks. When they do, re-read the diff for
  secrets first.

## Step 6: Report

Print exactly this format, one block per comment, numbered from 1, in the order of
Step 1:

````
<1> <short name of the comment, 2-6 words>
<the comment's html_url>

* Status:  <fixed | no action taken | partially fixed>
* Comment:

```text
<the reply to post on the thread>
```


<2> <short name>
<url>

* Status:  fixed
* Comment:

```text
good idea, implemented in the next commit
```
````

Print each reply in its own fenced `text` block, with no quotation marks, so the app
shows a copy button on it. Start the fence at the beginning of the line, after a
blank line, so it renders as a block of its own rather than inside the bullet.

- **Short name**: what the bot asked for, e.g. "rename _get to _find" or
  "consolidate rate display logic".
- **Comment**: a reply the user can paste as is. Keep it short and in the user's
  voice: "good idea, implemented in the next commit" or "good catch, ...", plus one
  clause saying what changed when that isn't obvious. For no action, give the
  reason ("we are going to consolidate the rate display logic per the other comment").

Before the list, add at most a few lines covering anything the user must check:
choices you made without being able to verify them, scope that grew beyond what
the bot asked, and the test classes to run. After the list, say what is committed,
what isn't, and where the changes are (branch, worktree path).
