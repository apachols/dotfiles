/* @codemode unwrap-mcp-results */ async () => {
  // Paste into the gateway's codemode execute tool. Set these three lines for each call.
  const USER = "USERID";
  const CHANNEL_TYPES = "public_channel"; // or "private_channel"; never omit it (the default includes DMs)
  const WINDOWS = [["YYYY-MM-DD", "YYYY-MM-DD"]]; // [after, before]; both days are excluded

  const WORKERS = 2, RETRY_MS = 6000, DEADLINE = Date.now() + 45000, MAX_CHARS = 34000;
  const sleep = (ms) => new Promise((resolve) => setTimeout(resolve, ms));
  const day = (ts) => new Date(ts * 1000).toLocaleDateString("en-CA", { timeZone: "America/New_York" });
  const threads = new Map(), status = [];

  const search = async (index) => {
    const [after, before] = WINDOWS[index];
    let cursor, last = "", count = 0;
    const stopped = (why) => { status[index] = `UNFINISHED ${after}..${before}: ${why}, got ${count}, last message ${last || "none"}`; };
    for (;;) {
      if (Date.now() > DEADLINE) return stopped("deadline");
      let result;
      try {
        result = await codemode.slack_slack_search_public_and_private({
          filters: `from:<@${USER}> after:${after} before:${before}`, channel_types: CHANNEL_TYPES,
          natural_language_query: "", sort: "timestamp", sort_dir: "asc", limit: 20, include_context: false,
          ...(cursor ? { cursor } : {}),
        });
      } catch (error) {
        if (!/429|rate.?limit/i.test(String(error))) return stopped(String(error).slice(0, 200));
        if (Date.now() + RETRY_MS > DEADLINE) return stopped("rate limited");
        await sleep(RETRY_MS);
        continue;
      }
      const body = typeof result === "string" ? result : result.results || "";
      const items = body.split(/### Result \d+[^\n]*\n/).slice(1);
      for (const item of items) {
        const [, name, channel] = item.match(/Channel:\s*#?(.+?) \(ID: (\w+)/) || [];
        const ts = (item.match(/Message_ts:\s*([\d.]+)/) || [])[1];
        if (!ts) continue;
        const parent = (item.match(/thread_ts=([\d.]+)/) || [])[1] || ts;
        const text = (item.split(/Text:\s*/)[1] || "").replace(/\n---[\s\S]*$/, "").replace(/\s+/g, " ").trim();
        const key = `${channel}/${parent}`;
        if (!threads.has(key)) threads.set(key, { key, name, channel, ts, texts: [] });
        threads.get(key).texts.push(text);
        last = day(ts);
        count += 1;
      }
      const paging = typeof result === "string" ? result : result.pagination_info || "";
      cursor = (paging.match(/cursor `([^`]+)`/) || [])[1];
      if (!cursor) { status[index] = `ok ${after}..${before}: ${count} messages`; return; }
    }
  };

  let next = 0;
  const worker = async () => { while (next < WINDOWS.length) await search(next++); };
  await Promise.all(Array.from({ length: WORKERS }, worker));

  // date, channel, link (slack:...), parent (for reading the thread), message count, text
  const lines = [...threads.values()].sort((a, b) => a.ts - b.ts)
    .filter((t) => t.texts.join(" ").length >= 90)
    .map((t) => [day(t.ts), t.name, `slack:${t.channel}/p${t.ts.replace(".", "")}`, `parent=${t.key}`,
      `x${t.texts.length}`, t.texts.join(" / ").slice(0, 300)].join(" | "));
  const shown = [];
  let size = 0;
  for (const line of lines) {
    if ((size += line.length + 1) > MAX_CHARS) break;
    shown.push(line);
  }
  if (shown.length < lines.length) {
    status.push(`OUTPUT CUT: ${lines.length - shown.length} threads not shown, from ${lines[shown.length].slice(0, 10)} on. Search those dates again.`);
  }
  return [...status, ...shown].join("\n");
}
