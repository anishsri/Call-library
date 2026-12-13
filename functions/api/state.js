// Cloudflare Pages Function: stores listening progress and the queue so every device sees the same state.
// Needs a KV namespace bound to this Pages project as STATE.
// When the site is behind Cloudflare Access, state is kept per signed-in email address.

const key = req => "state:" + (req.headers.get("Cf-Access-Authenticated-User-Email") || "default").toLowerCase();
const json = (d, s = 200) => new Response(JSON.stringify(d), {status: s, headers: {"content-type": "application/json", "cache-control": "no-store"}});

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

export async function onRequestGet({request, env}) {
  if (!env.STATE) return json({error: "STATE storage not set up"}, 501);
  return json((await env.STATE.get(key(request), "json")) || {prog: {}, queue: {ids: [], t: 0}});
}

export async function onRequestPut({request, env}) {
  if (!env.STATE) return json({error: "STATE storage not set up"}, 501);
  let body;
  try { body = await request.json(); } catch { return json({error: "bad body"}, 400); }
  const cur = (await env.STATE.get(key(request), "json")) || {prog: {}, queue: {ids: [], t: 0}};
  const next = merge(cur, body);
  await env.STATE.put(key(request), JSON.stringify(next));
  return json(next);
}
