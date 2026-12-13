// Serves the app from ./site and keeps listening progress + queue in sync across devices (KV binding STATE).
// Behind Cloudflare Access, state is kept per signed-in email address.
const key = req => "state:" + (req.headers.get("Cf-Access-Authenticated-User-Email") || "default").toLowerCase();
const json = (d, s = 200) => new Response(JSON.stringify(d), {status: s, headers: {"content-type": "application/json", "cache-control": "no-store"}});
const EMPTY = {prog: {}, queue: {ids: [], t: 0}};

function merge(a, b) {
  const out = {prog: {...(a.prog || {})}, queue: a.queue || {ids: [], t: 0}};
  for (const [id, r] of Object.entries(b.prog || {})) {
    const l = out.prog[id] || {max: 0, done: false, t: 0};
    const m = {...l, max: Math.max(l.max || 0, r.max || 0), done: !!(l.done || r.done), dur: l.dur || r.dur};
    if ((r.t || 0) > (l.t || 0)) { m.pos = r.pos; m.t = r.t; }
    out.prog[id] = m;
  }
  if (b.queue && (b.queue.t || 0) > (out.queue.t || 0)) out.queue = {ids: (b.queue.ids || []).slice(0, 200), t: b.queue.t};
  return out;
}

export default {
  async fetch(request, env) {
    const url = new URL(request.url);
    if (url.pathname.endsWith("/api/state")) {
      if (!env.STATE) return json({error: "sync storage not set up"}, 501);
      const cur = (await env.STATE.get(key(request), "json")) || EMPTY;
      if (request.method === "GET") return json(cur);
      if (request.method === "PUT") {
        let body; try { body = await request.json(); } catch { return json({error: "bad body"}, 400); }
        const next = merge(cur, body);
        await env.STATE.put(key(request), JSON.stringify(next));
        return json(next);
      }
      return json({error: "method"}, 405);
    }
    return env.ASSETS.fetch(request);
  }
};
