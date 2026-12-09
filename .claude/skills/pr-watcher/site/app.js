"use strict";

let DATA = null;
let SHOW_HIDDEN = false;

// ------------------------------------------------------------------ helpers

function esc(text) {
  return String(text ?? "").replace(/[&<>"']/g, (c) => ({
    "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;",
  })[c]);
}

function inline(text) {
  return esc(text)
    .replace(/`([^`]+)`/g, "<code>$1</code>")
    .replace(/\*\*([^*]+)\*\*/g, "<strong>$1</strong>");
}

function tz() {
  return (DATA && DATA.timeZone) || "America/New_York";
}

// "Dec 7, 6:02 PM ET"; the year only when it isn't this year.
function when(iso) {
  if (!iso) return "";
  const d = new Date(iso);
  const sameYear = d.getFullYear() === new Date().getFullYear();
  const text = new Intl.DateTimeFormat("en-US", {
    timeZone: tz(), month: "short", day: "numeric", year: sameYear ? undefined : "numeric",
    hour: "numeric", minute: "2-digit",
  }).format(d);
  return `${text} ET`;
}

function ago(iso) {
  if (!iso) return "";
  const m = Math.max(1, Math.round((Date.now() - new Date(iso)) / 60000));
  if (m < 60) return `${m}m ago`;
  const h = Math.round(m / 60);
  return h < 48 ? `${h}h ago` : `${Math.round(h / 24)}d ago`;
}

// ------------------------------------------------------------------ job health

function inWorkingHours(sched, at) {
  const parts = Object.fromEntries(new Intl.DateTimeFormat("en-US", {
    timeZone: tz(), weekday: "short", hour: "numeric", hourCycle: "h23",
  }).formatToParts(at).map((p) => [p.type, p.value]));
  const [start, end] = String(sched.hours || "9-18").split("-").map(Number);
  const hour = Number(parts.hour);
  return !["Sat", "Sun"].includes(parts.weekday) && hour >= start && hour < end;
}

function hourLabel(h) {
  return h === 0 ? "12am" : h < 12 ? `${h}am` : h === 12 ? "12pm" : `${h - 12}pm`;
}

// "Auto-update ✓ 3:32 PM · Claude ✓ 3:30 PM". A miss shows as ⚠: a failed run,
// or no run for 3 intervals while the job should be running.
function showHealth(sched) {
  const el = document.getElementById("health");
  if (!sched || !sched.lastRun) return;
  const now = new Date();
  const time = (iso) => new Intl.DateTimeFormat("en-US", { timeZone: tz(), hour: "numeric", minute: "2-digit" })
    .format(new Date(iso));
  const stale = inWorkingHours(sched, now) && now - new Date(sched.lastRun) > 3 * (sched.everyMinutes || 5) * 60000;
  const bad = sched.result !== "ok" || stale;
  const runText = stale ? `no run since ${when(sched.lastRun)}`
    : sched.result !== "ok" ? `${sched.result} at ${time(sched.lastRun)}` : time(sched.lastRun);
  const [start, end] = String(sched.hours || "9-18").split("-").map(Number);
  const paused = !inWorkingHours(sched, now) ? ` · paused until ${sched.days || "Mon-Fri"} ${hourLabel(start)}–${hourLabel(end)}` : "";
  const c = sched.claude;
  const claude = c ? ` · Claude ${c.result === "ok" ? "✓" : c.result === "running" ? "…" : "⚠"} ${time(c.at)}${c.result !== "ok" && c.result !== "running" ? ` (${esc(c.result)})` : ""}` : "";
  el.innerHTML = `<span class="${bad ? "health-bad" : "health-ok"}">Auto-update ${bad ? "⚠" : "✓"} ${esc(runText)}</span>${claude}${paused}`;
  el.title = `Runs every ${sched.everyMinutes || 5} minutes, ${sched.days || "Mon-Fri"} ${hourLabel(start)}–${hourLabel(end)} ET`;
  el.hidden = false;
}

function prPath(pr) {
  return `/${pr.key}`;
}

// ------------------------------------------------------------------ bits of a card

function stateBadges(pr) {
  const out = [];
  if (pr.state === "MERGED") out.push('<span class="pill merged">Merged</span>');
  else if (pr.state === "CLOSED") out.push('<span class="pill closed">Closed</span>');
  else if (pr.draft) out.push('<span class="pill draft">Draft</span>');
  if (pr.state === "OPEN" && Owner.pinned(pr)) {
    const ci = { SUCCESS: ["ok", "CI passed"], FAILURE: ["bad", "CI failed"],
      PENDING: ["wait", "CI running"] }[pr.ci];
    if (ci) out.push(`<span class="ci ci-${ci[0]}" title="${ci[1]}">${ci[1]}</span>`);
    if (pr.conflicts) out.push('<span class="pill conflict">Conflicts</span>');
  }
  return out.join("");
}

function pinButton(pr) {
  if (!Owner.isOwner()) return "";
  const on = Owner.pinned(pr);
  return `<button class="icon-btn pin ${on ? "is-on" : ""}" data-pin="${esc(pr.key)}" data-value="${on ? 0 : 1}"
    title="${on ? "Unpin: stop tracking" : "Pin: track status and change log"}" aria-label="${on ? "Unpin" : "Pin"} #${pr.number}">${pinIcon(on)}</button>`;
}

function pinIcon(on) {
  return `<svg viewBox="0 0 24 24" width="16" height="16" aria-hidden="true"><path d="M9 3h6l-1 6 4 4v2h-5v6l-1 1-1-1v-6H6v-2l4-4z"
    fill="${on ? "currentColor" : "none"}" stroke="currentColor" stroke-width="1.8" stroke-linejoin="round"/></svg>`;
}

function repoLabel(pr) {
  return `#${pr.number}`;
}

// Ticket tags like "[DEV-123]" live on the PR page, not in the name.
function bareTitle(title) {
  return String(title || "").replace(/^(\s*\[[^\]]*\]\s*)+/, "").trim() || title;
}

function nickname(pr) {
  return pr.nickname || bareTitle(pr.title);
}

function ticketLinks(pr) {
  const base = DATA.jiraUrl;
  return (pr.tickets || []).map((t) => base
    ? `<a class="ticket" href="${esc(base + t)}">${esc(t)}</a>`
    : `<span class="ticket">${esc(t)}</span>`).join("");
}

// The headline is who the PR waits on; "Waiting on" is a quiet pill in front of it.
function waitingOn(headline) {
  const value = String(headline).replace(/^\s*waiting on:?\s*/i, "");
  return `<span class="waiting">Waiting on</span> ${inline(value)}`;
}

// Each AI reviewer's latest verdict: green approve, yellow suggestions, red blocking.
function aiDots(pr) {
  if (!(pr.ai || []).length) return "";
  return `<div class="ai-dots">${pr.ai.map((a) =>
    `<a class="ai-dot ai-${esc(a.tone)}" href="${esc(a.url || pr.url)}" title="${esc(a.name)}: ${esc(a.verdict)}, ${esc(ago(a.at))}">${esc(a.name)} <span class="dot" aria-hidden="true"></span><span class="sr-only">${esc(a.verdict)}</span></a>`).join("")}</div>`;
}

function pinnedRow(pr, showAuthor) {
  const tracked = !!pr.pinned;
  const headline = pr.headline
    ? `<p class="headline">${waitingOn(pr.headline)}</p>`
    : `<p class="headline muted">${tracked ? "No summary yet." : "Pinned. Tracking starts on the next run."}</p>`;
  const latest = (pr.statusEvents || []).slice(-1)[0];
  return `<li class="square">
    <div class="square-top"><span class="nick">${esc(nickname(pr))}</span>${pinButton(pr)}</div>
    <div class="square-meta">
      <a class="num" href="${esc(pr.url)}">${esc(repoLabel(pr))}</a>
      ${showAuthor ? `<span class="author">${esc(pr.author)}</span>` : ""}
      ${stateBadges(pr)}
    </div>
    ${pr.nickname ? `<div class="title">${esc(bareTitle(pr.title))}</div>` : ""}
    ${headline}
    ${aiDots(pr)}
    <div class="square-foot">
      <span class="latest">${latest ? `${esc(latest.label)} · ${esc(ago(latest.lastAt || latest.at))}` : ""}</span>
      ${tracked ? `<a class="go" href="${prPath(pr)}" data-link aria-label="Open the change log for #${pr.number}">→</a>` : ""}
    </div>
  </li>`;
}

function tile(pr) {
  const hidden = Owner.hidden(pr);
  const hideBtn = Owner.isOwner()
    ? `<button class="btn-small" data-hide="${esc(pr.key)}" data-value="${hidden ? 0 : 1}">${hidden ? "Unhide" : "Hide"}</button>`
    : "";
  return `<li class="tile ${hidden ? "is-hidden" : ""}">
    <div class="tile-top"><span class="nick">${esc(nickname(pr))}</span>${pinButton(pr)}</div>
    ${pr.nickname ? `<div class="title">${esc(bareTitle(pr.title))}</div>` : ""}
    <div class="tile-meta"><a class="num" href="${esc(pr.url)}">${esc(repoLabel(pr))}</a>${stateBadges(pr)}</div>
    <div class="tile-foot"><span class="author">${esc(pr.author)}</span><span class="when">${esc(ago(pr.updatedAt))}</span>${hideBtn}</div>
  </li>`;
}

// ------------------------------------------------------------------ home

const TAGGED = ["requested", "team", "mentioned"];

function botName(login) {
  return String(login || "").replace(/^app\//, "").replace(/\[bot\]$/, "").toLowerCase();
}

function inList(login, list) {
  return (list || []).some((x) => x.toLowerCase() === botName(login));
}

function sectionOf(pr) {
  const mine = pr.author === DATA.me;
  if (Owner.pinned(pr)) return mine ? "mine" : "watching";
  if (mine) return "myOther";
  if (inList(pr.author, DATA.triageBots)) return "triage";
  if (inList(pr.author, DATA.dependencyBots)) return "deps";
  const tagged = (pr.reasons || []).some((r) => TAGGED.includes(r));
  if (tagged && inList(pr.author, DATA.teamMembers)) return "team";
  if (tagged) return "tagged";
  return "other";
}

const isMerged = (pr) => pr.state === "MERGED";
const byClosed = (a, b) => (b.closedAt || "").localeCompare(a.closedAt || "");

function rowList(list, showAuthor, empty) {
  return list.length ? `<ul class="squares">${list.map((pr) => pinnedRow(pr, showAuthor)).join("")}</ul>` : `<p class="empty">${empty}</p>`;
}

function renderMerged() {
  const merged = DATA.prs.filter(isMerged).sort(byClosed);
  const tracked = merged.filter((pr) => Owner.pinned(pr));
  const rest = merged.filter((pr) => !Owner.pinned(pr));
  return `
    <p class="crumb"><a href="/" data-link>← All PRs</a></p>
    <h1>Merged</h1>
    <p class="note">The last ${esc(DATA.mergedDays || 30)} days, most recently merged first.</p>
    <section class="block">
      <h3 class="sub-head">Tracked <span class="count">${tracked.length}</span></h3>
      ${rowList(tracked, true, "No tracked PRs merged lately.")}
    </section>
    <section class="block">
      <h3 class="sub-head">Not tracked <span class="count">${rest.length}</span></h3>
      ${rest.length ? `<ul class="tiles">${rest.map(tile).join("")}</ul>` : '<p class="empty">Nothing else merged lately.</p>'}
    </section>`;
}

function renderHome() {
  const groups = { mine: [], watching: [], team: [], tagged: [], other: [], myOther: [], triage: [], deps: [] };
  const mergedCount = DATA.prs.filter(isMerged).length;
  for (const pr of DATA.prs.filter((p) => !isMerged(p))) groups[sectionOf(pr)].push(pr);
  const byActivity = (a, b) => latestAt(b).localeCompare(latestAt(a));
  Object.values(groups).forEach((g) => g.sort(byActivity));

  const visibleTiles = (list) => list.filter((pr) => SHOW_HIDDEN || !Owner.hidden(pr));
  const unpinned = ["team", "tagged", "other", "myOther", "triage", "deps"].flatMap((g) => groups[g]);
  const hiddenCount = unpinned.filter((pr) => Owner.hidden(pr)).length;

  const pinnedList = rowList;
  const tileSection = (title, list, empty) =>
    `<div class="group"><h3 class="sub-head">${title} <span class="count">${visibleTiles(list).length}</span></h3>${tileList(list, empty)}</div>`;
  const tileList = (list, empty) => {
    const shown = visibleTiles(list);
    return shown.length ? `<ul class="tiles">${shown.map(tile).join("")}</ul>` : `<p class="empty">${empty}</p>`;
  };

  return `
    <section class="block">
      <h3 class="sub-head">My PRs <span class="count">${groups.mine.length}</span></h3>
      ${pinnedList(groups.mine, false, "None of your PRs are pinned.")}
      <h3 class="sub-head">Watching <span class="count">${groups.watching.length}</span></h3>
      ${pinnedList(groups.watching, true, "Pin someone else's PR to watch it here.")}
    </section>
    <section class="block">
      <div class="block-head-row">
        <span class="head-actions">
          ${hiddenCount ? `<button class="btn-small" data-toggle-hidden>${SHOW_HIDDEN ? "Hide" : "Show"} ${hiddenCount} hidden</button>` : ""}
          <a class="merged-link" href="/merged" data-link>Merged <span class="count">${mergedCount}</span> →</a>
        </span>
      </div>
      ${tileSection("Team PRs", groups.team, "No team PRs you're tagged on.")}
      ${tileSection("Tagged PRs", groups.tagged, "Nobody else has tagged you.")}
      <div class="two-up">
        ${tileSection("Other PRs", groups.other, "Nothing else.")}
        ${tileSection("My Other PRs", groups.myOther, "All your PRs are pinned.")}
      </div>
      <div class="two-up">
        ${tileSection("Triagino", groups.triage, "No Triagino PRs.")}
        ${tileSection("Dependabot", groups.deps, "No Dependabot PRs.")}
      </div>
    </section>
    ${Owner.isOwner() ? requestBox() : ""}`;
}

function latestAt(pr) {
  const last = (pr.statusEvents || []).slice(-1)[0];
  const status = last ? last.lastAt || last.at : "";
  return [status, pr.updatedAt || ""].sort().pop();
}

function requestBox() {
  const items = Owner.requests().slice().sort((a, b) => b.at.localeCompare(a.at));
  return `<section class="block requests">
    <h2 class="block-head">Requests for the next run</h2>
    <form class="request-form" data-request-form>
      <input class="request-input" name="text" maxlength="2000" autocomplete="off"
        placeholder="Add PR 123456 · nickname 108409 'M4 integration' · more padding on the tiles">
      <button class="btn accent" type="submit">Submit</button>
    </form>
    ${Owner.error() ? `<p class="notice">${esc(Owner.error())}</p>` : ""}
    ${items.length ? `<ul class="request-list">${items.map((i) => `<li>
      <div class="request-body"><span class="request-text">${esc(i.text)}</span>
        ${i.held ? `<span class="request-held">${esc(i.held.note || "Held for an interactive run")}
          · ${esc(when(i.held.at))}</span>` : ""}</div>
      <span class="when">${esc(when(i.at))}</span>
      <button class="btn-small" data-remove-request="${esc(i.id)}">Delete</button></li>`).join("")}</ul>`
      : '<p class="empty">No requests waiting.</p>'}
  </section>`;
}

// ------------------------------------------------------------------ PR page

function renderPr(key) {
  const pr = DATA.prs.find((p) => p.key === key);
  if (!pr) {
    return `<p class="crumb"><a href="/" data-link>← All PRs</a></p><p class="empty">${esc(key)} isn't on the watcher right now.</p>`;
  }
  const status = (pr.statusEvents || []).slice().sort((a, b) => (b.lastAt || b.at).localeCompare(a.lastAt || a.at));
  const entries = DATA.entries.filter((e) => e.pr === key).sort((a, b) => b.start.localeCompare(a.start));
  return `
    <p class="crumb"><a href="/" data-link>← All PRs</a></p>
    <div class="page-head">
      <div>
        <h1>${esc(nickname(pr))}</h1>
        <p class="meta links"><a href="${esc(pr.url)}">PR ${esc(repoLabel(pr))} on GitHub</a>${ticketLinks(pr)}<span class="author">${esc(pr.author)}</span>${stateBadges(pr)}</p>
        ${pr.nickname || bareTitle(pr.title) !== pr.title ? `<p class="meta"><span>${esc(pr.title)}</span></p>` : ""}
        ${pr.headline ? `<p class="headline big">${waitingOn(pr.headline)}</p>` : ""}
      </div>
      ${pinButton(pr)}
    </div>
    <div class="columns">
      <section>
        <h2 class="col-head">Status updates</h2>
        ${status.length ? `<ol class="status-log">${status.map((e) => `<li class="st st-${esc(e.type)}">
          <span class="st-label">${e.url ? `<a href="${esc(e.url)}">${esc(e.label)}</a>` : esc(e.label)}${e.count > 1 ? ` <span class="count">×${e.count}</span>` : ""}</span>
          <span class="when">${esc(when(e.lastAt || e.at))}</span></li>`).join("")}</ol>` : '<p class="empty">No status updates yet.</p>'}
      </section>
      <section>
        <h2 class="col-head">Change log</h2>
        ${entries.length ? entries.map((e) => `<article class="entry">
          <span class="when">${esc(when(e.end || e.start))}</span>
          <h3>${inline(e.title)}</h3>
          ${(e.actors || []).length ? `<span class="actors">${esc(e.actors.join(", "))}</span>` : ""}
          <ul class="bullets">${e.bullets.map((b) => `<li>${inline(b)}</li>`).join("")}</ul>
          ${(e.links || []).length ? `<div class="entry-links">${e.links.map((l) => `<a href="${esc(l.url)}">${esc(l.label)}</a>`).join("")}</div>` : ""}
        </article>`).join("") : '<p class="empty">No change-log entries yet.</p>'}
      </section>
    </div>`;
}

// ------------------------------------------------------------------ settings

function nameList(items, empty) {
  return items.length
    ? `<ul class="names">${items.map((n) => `<li><code>${esc(n)}</code></li>`).join("")}</ul>`
    : `<p class="empty">${empty}</p>`;
}

function renderSettings() {
  const ghTeam = (t) => {
    const [org, slug] = t.split("/");
    return `<li><a href="https://github.com/orgs/${esc(org)}/teams/${esc(slug)}"><code>@${esc(t)}</code></a></li>`;
  };
  return `
    <p class="crumb"><a href="/" data-link>← All PRs</a></p>
    <h1>Settings</h1>
    <p class="note">To change any of these, use the request box${Owner.isOwner() ? " at the bottom of this page" : ""}. The next run applies it.</p>

    <section class="setting">
      <h2 class="block-head">Team members</h2>
      <p class="note">PRs by these people go in <strong>Team PRs</strong> when you're tagged on them.</p>
      ${nameList(DATA.teamMembers || [], "No team members.")}
    </section>

    <section class="setting">
      <h2 class="block-head">Team tags</h2>
      <p class="note">A review request to one of these teams counts as tagging you.</p>
      ${(DATA.teams || []).length ? `<ul class="names">${DATA.teams.map(ghTeam).join("")}</ul>` : '<p class="empty">No team tags.</p>'}
    </section>

    <section class="setting">
      <h2 class="block-head">Status change events</h2>
      <p class="note">Every change goes in a PR's change log. These are the ones also shown as status updates.</p>
      <table class="events">
      <thead><tr><th>Event</th><th>On</th><th>How it's detected</th></tr></thead>
      <tbody>${DATA.statusEvents.map((e) => `<tr class="${e.enabled ? "" : "is-off"}">
        <td><strong>${esc(e.label)}</strong><br><code>${esc(e.id)}</code></td>
        <td>${e.enabled ? "Yes" : "No"}</td><td>${esc(e.rule)}</td></tr>`).join("")}</tbody>
      </table>
    </section>
    ${Owner.isOwner() ? requestBox() : ""}`;
}

// ------------------------------------------------------------------ routing

function render() {
  if (!DATA) return;
  const path = location.pathname.replace(/\/+$/, "") || "/";
  const view = document.getElementById("view");
  const m = path.match(/^\/([\w.-]+)\/(\d+)$/);
  if (path === "/") view.innerHTML = renderHome();
  else if (path === "/merged") view.innerHTML = renderMerged();
  else if (path === "/settings" || path === "/status-change-events") view.innerHTML = renderSettings();
  else if (m) view.innerHTML = renderPr(`${m[1]}/${m[2]}`);
  else view.innerHTML = '<p class="empty">Nothing here. <a href="/" data-link>All PRs</a></p>';
  const pr = m && DATA.prs.find((p) => p.key === `${m[1]}/${m[2]}`);
  document.title = pr ? `#${pr.number} ${nickname(pr)} · PR Watcher` : "PR Watcher";
}

function go(href) {
  history.pushState(null, "", href);
  render();
  window.scrollTo(0, 0);
}

document.addEventListener("click", (ev) => {
  const link = ev.target.closest("a[data-link]");
  if (link && !ev.metaKey && !ev.ctrlKey && !ev.shiftKey && ev.button === 0) {
    ev.preventDefault();
    go(link.getAttribute("href"));
    return;
  }
  const pin = ev.target.closest("[data-pin]");
  if (pin) return Owner.setPin(pin.dataset.pin, pin.dataset.value === "1");
  const hide = ev.target.closest("[data-hide]");
  if (hide) return Owner.setHidden(hide.dataset.hide, hide.dataset.value === "1");
  if (ev.target.closest("[data-toggle-hidden]")) {
    SHOW_HIDDEN = !SHOW_HIDDEN;
    return render();
  }
  const del = ev.target.closest("[data-remove-request]");
  if (del) return Owner.removeRequest(del.dataset.removeRequest);
});

document.addEventListener("submit", (ev) => {
  const form = ev.target.closest("[data-request-form]");
  if (!form) return;
  ev.preventDefault();
  const text = form.elements.text.value.trim();
  if (!text) return;
  form.elements.text.value = "";
  Owner.addRequest(text);
});

window.addEventListener("popstate", render);
Owner.onChange(render);

fetch("/data.json", { cache: "no-store" })
  .then((r) => (r.ok ? r.json() : Promise.reject(r.status)))
  .then((d) => {
    DATA = d;
    document.getElementById("freshness").textContent = `Updated ${when(d.generatedAt)}`;
    showHealth(d.schedule);
    render();
    Owner.load();
  })
  .catch(() => {
    document.getElementById("view").innerHTML = '<p class="empty">Couldn\'t load the PR list.</p>';
  });

// ------------------------------------------------------------------ idle refresh

// Reload after 5 minutes with no mouse, key, scroll or touch activity, so a page
// left open stays current. Skipped while the request box holds unsent text.
const IDLE_RELOAD_MS = 5 * 60 * 1000;
let idleTimer = null;

function idleReload() {
  const input = document.querySelector(".request-input");
  if (input && input.value.trim()) return resetIdle();
  location.reload();
}

function resetIdle() {
  clearTimeout(idleTimer);
  idleTimer = setTimeout(idleReload, IDLE_RELOAD_MS);
}

["mousemove", "mousedown", "keydown", "scroll", "touchstart", "wheel"].forEach((type) =>
  window.addEventListener(type, resetIdle, { passive: true }));
resetIdle();
