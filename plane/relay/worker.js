// Cloudflare Worker: a tiny relay between the plane page and the public flight feeds.
// The feeds don't allow web pages on other sites to read them directly, so this
// fetches them on the page's behalf, adds the header browsers need, and caches the
// answer for a few seconds so many viewers only cost one request to the feeds.
//
//   GET /live?hex=407986   latest position   -> { source, now, ac: [...] }
//   GET /trace?hex=407986  today's track     -> tar1090 trace JSON
//
// Only the hex codes listed below are served, so the relay can't be used for anything else.

const ALLOWED_HEX = ["407986"]; // G-SVAN
const LIVE_CACHE_SECONDS = 4;
const TRACE_CACHE_SECONDS = 60;

const LIVE_FEEDS = [
  { name: "adsb.lol", url: (h) => `https://api.adsb.lol/v2/hex/${h}` },
  { name: "adsb.fi", url: (h) => `https://opendata.adsb.fi/api/v2/hex/${h}` },
];
const TRACE_FEEDS = [
  { name: "adsb.lol", url: (h) => `https://globe.adsb.lol/data/traces/${h.slice(-2)}/trace_full_${h}.json` },
  { name: "adsb.fi", url: (h) => `https://globe.adsb.fi/data/traces/${h.slice(-2)}/trace_full_${h}.json` },
];

const CORS = {
  "Access-Control-Allow-Origin": "*",
  "Access-Control-Allow-Methods": "GET, OPTIONS",
};

export default {
  async fetch(request, env, ctx) {
    if (request.method === "OPTIONS") return new Response(null, { headers: CORS });
    const url = new URL(request.url);
    const hex = (url.searchParams.get("hex") || "").toLowerCase();
    if (!ALLOWED_HEX.includes(hex)) return json({ error: "unknown aircraft" }, 404, 300);

    const cache = caches.default;
    const key = new Request(`https://relay.cache${url.pathname}?hex=${hex}`);
    const hit = await cache.match(key);
    if (hit) return hit;

    let res;
    if (url.pathname === "/live") res = await live(hex);
    else if (url.pathname === "/trace") res = await trace(hex);
    else return json({ error: "not found" }, 404, 300);

    ctx.waitUntil(cache.put(key, res.clone()));
    return res;
  },
};

// Ask every feed at once and keep the freshest position.
async function live(hex) {
  const results = await Promise.allSettled(LIVE_FEEDS.map(async (f) => {
    const r = await fetch(f.url(hex), { headers: { "User-Agent": "plane-tracker-relay" }, cf: { cacheTtl: 0 } });
    if (!r.ok) throw new Error(f.name + " " + r.status);
    const j = await r.json();
    const ac = (j.ac || []).filter((a) => typeof a.lat === "number");
    return { name: f.name, now: j.now || Date.now(), ac };
  }));
  const ok = results.filter((r) => r.status === "fulfilled").map((r) => r.value);
  if (!ok.length) return json({ source: "none", now: Date.now(), ac: [], error: "feeds unavailable" }, 200, 2);
  // freshest = smallest seen_pos, adjusted for each feed's own clock
  let best = { name: ok.map((o) => o.name).join(" + "), now: Date.now(), ac: [] };
  let bestT = -Infinity;
  for (const o of ok) for (const a of o.ac) {
    const t = o.now - (a.seen_pos || 0) * 1000;
    if (t > bestT) { bestT = t; best = { name: o.name, now: o.now, ac: [a] }; }
  }
  return json({ source: best.name, now: best.now, ac: best.ac }, 200, LIVE_CACHE_SECONDS);
}

async function trace(hex) {
  for (const f of TRACE_FEEDS) {
    try {
      const r = await fetch(f.url(hex), { headers: { "User-Agent": "plane-tracker-relay" } });
      if (!r.ok) continue;
      const j = await r.json();
      // only today's flying is useful
      if (Date.now() / 1000 - (j.timestamp || 0) > 36 * 3600) continue;
      return json(Object.assign({ source: f.name }, j), 200, TRACE_CACHE_SECONDS);
    } catch (e) { /* try the next feed */ }
  }
  return json({ trace: [] }, 200, TRACE_CACHE_SECONDS);
}

function json(body, status, maxAge) {
  return new Response(JSON.stringify(body), {
    status,
    headers: Object.assign({ "Content-Type": "application/json", "Cache-Control": `public, max-age=${maxAge}` }, CORS),
  });
}
