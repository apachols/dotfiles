"use strict";

// The owner's choices live in their own Yard kv store (per signed-in user), so only the
// owner's clicks ever reach the watcher script, which reads them with the owner's login:
//   choices  = { pins: { <key>: bool }, hidden: { <key>: bool } }
//   requests = { items: [ { id, text, at, held?: { at, note } } ] }  (held is set by the watcher)
// Every write is compare-and-set with If-Match, so two tabs both keep their change.

const KV = (() => {
  async function read(key, fallback) {
    const r = await fetch(`/_yard/v1/kv/${key}`, { cache: "no-store" });
    if (r.status === 404) return { value: fallback(), version: null };
    if (!r.ok) throw new Error(`could not read ${key} (${r.status})`);
    const env = await r.json();
    let value = null;
    try {
      value = JSON.parse(env.value);
    } catch (e) {
      value = null;
    }
    return { value: value && typeof value === "object" ? value : fallback(), version: env.version };
  }

  async function update(key, fallback, patch) {
    for (let attempt = 0; attempt < 4; attempt++) {
      const latest = await read(key, fallback);
      patch(latest.value);
      const r = await fetch(`/_yard/v1/kv/${key}`, {
        method: "PUT",
        headers: {
          "Content-Type": "application/json",
          "If-Match": latest.version == null ? "*" : `"${latest.version}"`,
        },
        body: JSON.stringify(latest.value),
      });
      if (r.status === 412) continue;
      if (!r.ok) throw new Error(`could not save ${key} (${r.status})`);
      return latest.value;
    }
    throw new Error(`${key} kept changing in another tab; reload and try again`);
  }

  return { read, update };
})();

const Owner = (() => {
  let me = null;
  const choicesDefault = () => ({ pins: {}, hidden: {} });
  const requestsDefault = () => ({ items: [] });
  let choices = choicesDefault();
  let requests = requestsDefault();
  let error = null;
  const listeners = [];
  const notify = () => listeners.forEach((fn) => fn());

  async function load() {
    try {
      const r = await fetch("/_yard/v1/whoami", { cache: "no-store" });
      me = r.ok ? await r.json() : null;
    } catch (e) {
      me = null;
    }
    if (!isOwner()) return notify();
    try {
      choices = (await KV.read("choices", choicesDefault)).value;
      choices.pins = choices.pins || {};
      choices.hidden = choices.hidden || {};
      requests = (await KV.read("requests", requestsDefault)).value;
      requests.items = requests.items || [];
    } catch (e) {
      error = e.message;
    }
    notify();
  }

  // Only the site's admin gets the controls. Anyone else sees the board read-only.
  function isOwner() {
    return !!me && me.role === "admin";
  }

  async function save(key, fallback, patch, local) {
    patch(local);
    notify();
    try {
      const saved = await KV.update(key, fallback, patch);
      if (key === "choices") choices = saved;
      else requests = saved;
      error = null;
    } catch (e) {
      error = e.message;
    }
    notify();
  }

  return {
    load,
    isOwner,
    error: () => error,
    onChange: (fn) => listeners.push(fn),
    pinned: (pr) => (pr.key in choices.pins ? !!choices.pins[pr.key] : !!pr.pinned),
    hidden: (pr) => (pr.key in choices.hidden ? !!choices.hidden[pr.key] : !!pr.hidden),
    setPin: (key, value) =>
      save("choices", choicesDefault, (v) => {
        v.pins = v.pins || {};
        v.hidden = v.hidden || {};
        v.pins[key] = value;
        if (value) v.hidden[key] = false;
      }, choices),
    setHidden: (key, value) =>
      save("choices", choicesDefault, (v) => {
        v.hidden = v.hidden || {};
        v.hidden[key] = value;
      }, choices),
    requests: () => requests.items,
    addRequest: (text) => {
      const item = { id: Math.random().toString(36).slice(2, 10), text, at: new Date().toISOString() };
      return save("requests", requestsDefault, (v) => {
        v.items = (v.items || []).concat([item]);
      }, requests);
    },
    removeRequest: (id) =>
      save("requests", requestsDefault, (v) => {
        v.items = (v.items || []).filter((i) => i.id !== id);
      }, requests),
  };
})();
