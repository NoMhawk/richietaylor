/* Where's the plane? Live skydive aircraft tracker.
 * Reads the plane's position from public ADS-B/MLAT feeds (through a small relay),
 * or replays a recorded day with ?demo. No build step, no server of our own. */
(function () {
  "use strict";

  const C = window.PLANE_CONFIG;
  const params = new URLSearchParams(location.search);
  const DEMO = params.has("demo");
  const DEMO_SPEED = Number(params.get("speed")) || 20;

  const KT_TO_MPH = 1.15078;
  const GAP_NEW_LOAD_MS = 5 * 60 * 1000;
  const TRAIL_MS = 30 * 60 * 1000;

  // ---------- state ----------
  const samples = [];        // {t, lat, lon, alt, gs, vr, track}
  const loads = [];          // {start, peak, peakT, exitT, exitAlt, end}
  let follow = true;
  let sourceName = "–";
  let lastFetchOk = 0;

  // ---------- helpers ----------
  const $ = (id) => document.getElementById(id);
  const fmtInt = (n) => (n == null || isNaN(n) ? "–" : Math.round(n).toLocaleString("en-GB"));
  const fmtTime = (ms) => new Date(ms).toLocaleTimeString("en-GB", { hour: "2-digit", minute: "2-digit", timeZone: "Europe/London" });
  const nowMs = () => (DEMO ? demo.clock : Date.now());

  function ago(ms) {
    const s = Math.max(0, Math.round(ms / 1000));
    if (s < 5) return "just now";
    if (s < 60) return s + " seconds ago";
    const m = Math.round(s / 60);
    if (m < 60) return m + (m === 1 ? " minute ago" : " minutes ago");
    const h = Math.round(m / 60);
    return h + (h === 1 ? " hour ago" : " hours ago");
  }

  function miles(lat1, lon1, lat2, lon2) {
    const R = 3958.8, toR = Math.PI / 180;
    const dLat = (lat2 - lat1) * toR, dLon = (lon2 - lon1) * toR;
    const a = Math.sin(dLat / 2) ** 2 + Math.cos(lat1 * toR) * Math.cos(lat2 * toR) * Math.sin(dLon / 2) ** 2;
    return 2 * R * Math.asin(Math.sqrt(a));
  }

  function bearing(a, b) {
    const toR = Math.PI / 180;
    const y = Math.sin((b.lon - a.lon) * toR) * Math.cos(b.lat * toR);
    const x = Math.cos(a.lat * toR) * Math.sin(b.lat * toR) - Math.sin(a.lat * toR) * Math.cos(b.lat * toR) * Math.cos((b.lon - a.lon) * toR);
    return (Math.atan2(y, x) / toR + 360) % 360;
  }

  // ---------- map ----------
  const map = L.map("map", { zoomControl: false, attributionControl: true }).setView([C.airfield.lat, C.airfield.lon], 11);
  L.control.zoom({ position: "bottomright" }).addTo(map);
  L.tileLayer("https://{s}.tile.openstreetmap.org/{z}/{x}/{y}.png", {
    maxZoom: 17,
    attribution: '&copy; <a href="https://www.openstreetmap.org/copyright">OpenStreetMap</a>'
  }).addTo(map);

  L.marker([C.airfield.lat, C.airfield.lon], {
    icon: L.divIcon({ className: "airfield-icon", html: "<span>🪂</span>", iconSize: [34, 34], iconAnchor: [17, 17] }),
    title: C.airfield.name + " drop zone"
  }).addTo(map).bindTooltip(C.airfield.name + " drop zone", { direction: "top", offset: [0, -14] });

  const oldTrail = L.polyline([], { color: "#7a8ca3", weight: 2, opacity: 0.45, dashArray: "4 6" }).addTo(map);
  const trail = L.polyline([], { color: "#e8590c", weight: 4, opacity: 0.9 }).addTo(map);
  const planeIcon = L.divIcon({ className: "plane-icon", html: '<div class="plane-glyph">✈</div>', iconSize: [40, 40], iconAnchor: [20, 20] });
  const planeMarker = L.marker([C.airfield.lat, C.airfield.lon], { icon: planeIcon, zIndexOffset: 1000 });
  let planeShown = false;

  map.on("dragstart", () => setFollow(false));
  $("followBtn").addEventListener("click", () => setFollow(!follow, true));
  function setFollow(on, recenter) {
    follow = on;
    $("followBtn").setAttribute("aria-pressed", String(on));
    $("followBtn").textContent = on ? "Following plane" : "Follow plane";
    if (on && recenter) recenterMap();
  }
  function recenterMap() {
    const s = samples[samples.length - 1];
    if (s && nowMs() - s.t < C.lostAfterSeconds * 1000) map.panTo([s.lat, s.lon]);
    else map.panTo([C.airfield.lat, C.airfield.lon]);
  }


  // ---------- find the plane from where you are ----------
  const finder = { pos: null, heading: null, locNote: "", compassNote: "", started: false, plane: null, raf: 0 };
  let youMarker = null;
  const youLine = L.polyline([], { color: "#1c7ed6", weight: 2, opacity: 0.7, dashArray: "2 6" }).addTo(map);
  const DIRS = ["north", "north-east", "east", "south-east", "south", "south-west", "west", "north-west"];
  const dirName = (b) => DIRS[Math.round(b / 45) % 8];

  function lookUpWords(e) {
    if (e >= 70) return "Almost straight overhead";
    if (e >= 45) return "High in the sky";
    if (e >= 25) return "About a third of the way up the sky";
    if (e >= 10) return "Low in the sky";
    return "Just above the horizon";
  }

  // Where the person is looking from: their phone's position, or the landing area.
  function viewpoint() {
    if (finder.pos) {
      const far = miles(finder.pos.lat, finder.pos.lon, C.airfield.lat, C.airfield.lon) > 30;
      if (!(DEMO && far)) return { lat: finder.pos.lat, lon: finder.pos.lon, mine: true };
      finder.locNote = "You're a long way from " + C.airfield.name + ", so the demo shows the view from the landing area.";
    }
    return { lat: C.airfield.lat, lon: C.airfield.lon, mine: false };
  }

  function onOrient(e) {
    let h = null;
    if (typeof e.webkitCompassHeading === "number") h = e.webkitCompassHeading;          // iPhone
    else if (e.absolute && typeof e.alpha === "number") h = 360 - e.alpha;               // Android
    if (h == null) return;
    const so = (screen.orientation && screen.orientation.angle) || window.orientation || 0;
    finder.heading = (h + so + 360) % 360;
    finder.compassNote = "";
    if (!finder.raf) finder.raf = requestAnimationFrame(() => { finder.raf = 0; renderFinder(); });
  }

  async function startFinding() {
    finder.started = true;
    $("findBtn").hidden = true;
    // iPhones only allow the compass after asking, and the ask must come straight from a tap.
    if (typeof DeviceOrientationEvent !== "undefined" && typeof DeviceOrientationEvent.requestPermission === "function") {
      try {
        if ((await DeviceOrientationEvent.requestPermission()) !== "granted") finder.compassNote = "Compass access was turned down, so use the compass directions instead.";
      } catch (e) { /* not supported here: listen anyway and fall back after a few seconds */ }
    }
    window.addEventListener("deviceorientationabsolute", onOrient, true);
    window.addEventListener("deviceorientation", onOrient, true);
    setTimeout(() => { if (finder.heading == null && !finder.compassNote) { finder.compassNote = "No compass found on this device, so use the compass directions."; renderFinder(); } }, 4000);

    if (!navigator.geolocation) { finder.locNote = "This browser can't share your location, so this shows the view from the landing area."; renderFinder(); return; }
    finder.locNote = "Finding your location…";
    renderFinder();
    navigator.geolocation.watchPosition((p) => {
      finder.pos = { lat: p.coords.latitude, lon: p.coords.longitude };
      finder.locNote = "";
      if (!youMarker) {
        youMarker = L.marker([finder.pos.lat, finder.pos.lon], {
          icon: L.divIcon({ className: "you-icon", html: '<div class="you-dot"></div>', iconSize: [18, 18], iconAnchor: [9, 9] }),
          title: "You", zIndexOffset: 900
        }).addTo(map).bindTooltip("You", { direction: "top", offset: [0, -8] });
      } else youMarker.setLatLng([finder.pos.lat, finder.pos.lon]);
      renderFinder();
    }, (err) => {
      finder.locNote = err.code === 1
        ? "Location access was turned down, so this shows the view from the landing area."
        : "Couldn't find your location, so this shows the view from the landing area.";
      renderFinder();
    }, { enableHighAccuracy: true, maximumAge: 5000, timeout: 30000 });
  }
  $("findBtn").addEventListener("click", startFinding);

  function renderFinder() {
    const s = finder.plane;
    const v = viewpoint();
    const arrow = $("dialArrow");
    const compass = finder.heading != null;
    $("dialRing").style.transform = "rotate(" + (compass ? -finder.heading : 0) + "deg)";
    $("finderTitle").textContent = v.mine ? "Where to look from where you are" : "Where to look from the landing area";
    youLine.setLatLngs(s && v.mine ? [[v.lat, v.lon], [s.lat, s.lon]] : []);

    if (!s) {
      arrow.classList.remove("on", "ahead");
      $("finderMain").textContent = "The pointer appears when the plane is in range.";
      $("finderSub").textContent = finder.locNote || finder.compassNote || (finder.started ? "Keep this page open." : "Tap below to point from where you're standing.");
      return;
    }

    const b = bearing(v, s);
    const groundM = miles(v.lat, v.lon, s.lat, s.lon) * 1609.34;
    const upM = Math.max(0, (s.alt - C.airfield.elevationFt) * 0.3048);
    const elev = Math.atan2(upM, groundM) * 180 / Math.PI;
    const up = Math.round(elev) + "° up";
    const dist = (groundM / 1609.34).toFixed(1) + " miles away";

    arrow.classList.add("on");
    if (compass) {
      const rel = (b - finder.heading + 360) % 360;
      const turn = Math.round(Math.min(rel, 360 - rel));
      const ahead = turn <= 15;
      arrow.classList.toggle("ahead", ahead);
      arrow.style.transform = "rotate(" + rel + "deg)";
      $("finderMain").textContent = ahead ? "Straight ahead, look " + up : "Turn " + (rel < 180 ? "right" : "left") + " " + turn + "°, then look " + up;
      $("finderSub").textContent = lookUpWords(elev) + ", to the " + dirName(b) + ", " + dist + ". Hold your phone flat with the top pointing ahead." + (finder.locNote ? " " + finder.locNote : "");
    } else {
      arrow.classList.remove("ahead");
      arrow.style.transform = "rotate(" + b + "deg)";
      $("finderMain").textContent = "Look " + dirName(b) + ", " + up;
      $("finderSub").textContent = lookUpWords(elev) + ", " + dist + "." + (finder.locNote ? " " + finder.locNote : finder.compassNote ? " " + finder.compassNote : "");
    }
  }

  // ---------- ingest ----------
  function addSample(s) {
    const prev = samples[samples.length - 1];
    if (prev && s.t <= prev.t) return; // old or duplicate
    if (s.track == null && prev && s.t - prev.t < 60000) s.track = bearing(prev, s);
    if (s.vr == null && prev && s.t - prev.t < 60000 && s.t > prev.t) s.vr = ((s.alt - prev.alt) / (s.t - prev.t)) * 60000;
    samples.push(s);
    trackLoads(s, prev);
    // keep memory small: a day's worth is plenty
    while (samples.length > 5000) samples.shift();
  }

  function trackLoads(s, prev) {
    let load = loads[loads.length - 1];
    const startsNew = !load || !prev || s.t - prev.t > GAP_NEW_LOAD_MS ||
      (load.exitT && s.vr > 500 && s.alt < 6000); // climbing again after a drop
    if (startsNew) {
      if (load && !load.end) load.end = prev ? prev.t : s.t;
      load = { start: s.t, peak: s.alt, peakT: s.t, exitT: null, exitAlt: null, end: null };
      loads.push(load);
    }
    if (s.alt >= load.peak) { load.peak = s.alt; load.peakT = s.t; }
    if (!load.exitT && load.peak >= C.exitMinAltitudeFt && s.vr != null && s.vr < -1500 && load.peak - s.alt >= 300) {
      load.exitT = load.peakT;
      load.exitAlt = load.peak;
    }
  }

  // ---------- phase ----------
  function currentPhase() {
    const s = samples[samples.length - 1];
    const now = nowMs();
    if (!s) return { phase: lastFetchOk ? "away" : "unknown" };
    const age = now - s.t;
    const load = loads[loads.length - 1];
    if (age > C.lostAfterSeconds * 1000) {
      if (load && load.exitT && s.alt < 6000 && age < 45 * 60 * 1000) return { phase: "landed", s, load, age };
      return { phase: "away", s, load, age };
    }
    const vr = s.vr || 0;
    if (load && load.exitT && vr < -300) return { phase: "descending", s, load };
    if (vr > 300) return { phase: "climbing", s, load };
    if (s.alt > 8000 && Math.abs(vr) <= 300) return { phase: "jumprun", s, load };
    if (vr < -300) return { phase: "down", s, load };
    return { phase: "flying", s, load };
  }

  const PHASES = {
    unknown: { icon: "⏳", title: "Looking for the plane…" },
    away: { icon: "🅿️", title: "Plane not in the air right now" },
    landed: { icon: "🛬", title: "Plane is back on the ground" },
    climbing: { icon: "⬆️", title: "Climbing to jump height" },
    jumprun: { icon: "🎯", title: "On jump run: jumpers getting ready" },
    descending: { icon: "🪂", title: "Jumpers are away!" },
    down: { icon: "⬇️", title: "Coming down" },
    flying: { icon: "✈️", title: "In the air" }
  };

  function landingWindow(load) {
    const [a, b] = C.canopyMinutes;
    return fmtTime(load.exitT + a * 60000) + "–" + fmtTime(load.exitT + b * 60000);
  }

  function phaseDetail(p) {
    const s = p.s;
    switch (p.phase) {
      case "unknown":
        return "Checking the public flight feeds.";
      case "away":
        return s ? "Last seen " + ago(p.age) + " at " + fmtInt(s.alt) + " ft. It shows up here once it climbs above about 1,500 ft." :
          "Nothing in the air yet. It shows up here once it climbs above about 1,500 ft.";
      case "landed":
        return "Last load's jumpers left at about " + fmtInt(p.load.exitAlt) + " ft at " + fmtTime(p.load.exitT) +
          ". They should be landing " + landingWindow(p.load) + ".";
      case "climbing": {
        const vr = s.vr || 0;
        const left = C.jumpAltitudeFt - s.alt;
        if (left > 300 && vr > 300) {
          const mins = Math.max(1, Math.round(left / vr));
          return "About " + mins + (mins === 1 ? " minute" : " minutes") + " until it reaches " + fmtInt(C.jumpAltitudeFt) + " ft (around " + fmtTime(nowMs() + mins * 60000) + ").";
        }
        return "Nearly at jump height. Keep an eye on the sky!";
      }
      case "jumprun":
        return "The plane has levelled off at " + fmtInt(s.alt) + " ft. Jumpers will leave any moment now.";
      case "descending":
        return p.load && p.load.exitT
          ? "They left at about " + fmtInt(p.load.exitAlt) + " ft at " + fmtTime(p.load.exitT) + ". Look up! Expect them landing " + landingWindow(p.load) + "."
          : "The plane is coming down.";
      case "down":
        return "The plane is descending through " + fmtInt(s.alt) + " ft. If jumpers have just left, they'll be under canopy in about a minute.";
      default:
        return "At " + fmtInt(s.alt) + " ft.";
    }
  }

  // ---------- render ----------
  function render() {
    const p = currentPhase();
    const s = p.s;
    const now = nowMs();
    const fresh = s && now - s.t <= C.lostAfterSeconds * 1000;

    const meta = PHASES[p.phase];
    $("status").dataset.phase = p.phase;
    $("statusIcon").textContent = meta.icon;
    $("statusTitle").textContent = meta.title;
    $("statusDetail").textContent = phaseDetail(p);
    $("liveDot").classList.toggle("on", !!fresh);
    if (!DEMO && !C.relayUrl) {
      $("statusTitle").textContent = "Live tracking isn't switched on yet";
      $("statusDetail").innerHTML = 'The data relay hasn\'t been set up. <a href="?demo">Watch a demo</a> in the meantime.';
    }

    if (fresh) {
      $("alt").textContent = fmtInt(s.alt);
      $("altHint").textContent = "≈ " + fmtInt(s.alt - C.airfield.elevationFt) + " ft above the airfield";
      const vr = s.vr || 0;
      $("vrateLabel").textContent = vr > 100 ? "Climbing" : vr < -100 ? "Descending" : "Level";
      $("vrate").textContent = fmtInt(Math.abs(vr));
      $("speed").textContent = s.gs == null ? "–" : fmtInt(s.gs * KT_TO_MPH);
      $("dist").textContent = miles(s.lat, s.lon, C.airfield.lat, C.airfield.lon).toFixed(1);
    } else {
      ["alt", "vrate", "speed", "dist"].forEach((id) => ($(id).textContent = "–"));
      $("altHint").innerHTML = "&nbsp;";
      $("vrateLabel").textContent = "Climbing";
    }

    const pct = fresh ? Math.max(0, Math.min(1, s.alt / C.jumpAltitudeFt)) : 0;
    $("gaugeFill").style.height = pct * 100 + "%";
    $("gaugePlane").style.bottom = "calc(" + pct * 100 + "% - 10px)";
    $("gaugePlane").style.opacity = fresh ? 1 : 0.25;

    // map
    if (fresh) {
      planeMarker.setLatLng([s.lat, s.lon]);
      if (!planeShown) { planeMarker.addTo(map); planeShown = true; }
      const glyph = planeMarker.getElement() && planeMarker.getElement().querySelector(".plane-glyph");
      if (glyph) glyph.style.transform = "rotate(" + ((s.track || 0) - 45) + "deg)"; // ✈ glyph points north-east
      if (follow) map.panTo([s.lat, s.lon], { animate: true, duration: 0.8 });
    } else if (planeShown) {
      map.removeLayer(planeMarker); planeShown = false;
    }
    const cutoff = now - TRAIL_MS;
    const load = loads[loads.length - 1];
    const cur = [], old = [];
    for (const x of samples) {
      if (x.t > now) break;
      if (load && x.t >= load.start) cur.push([x.lat, x.lon]);
      else if (x.t >= cutoff) old.push([x.lat, x.lon]);
    }
    trail.setLatLngs(fresh || (p.phase === "landed") ? cur : []);
    oldTrail.setLatLngs(old);

    renderLoads();
    finder.plane = fresh ? s : null;
    renderFinder();

    const ageTxt = lastFetchOk ? "Updated " + ago(Date.now() - lastFetchOk) : "Not updated yet";
    $("updated").textContent = DEMO ? "Demo time " + fmtTime(now) : ageTxt;
    $("source").textContent = sourceName;
  }

  function renderLoads() {
    const today = new Date(nowMs()).toDateString();
    const list = loads.filter((l) => new Date(l.start).toDateString() === today && l.peak >= 2500);
    $("loadCount").textContent = list.length ? list.length + (list.length === 1 ? " load" : " loads") : "";
    const el = $("loads");
    if (!list.length) { el.innerHTML = '<li class="muted">No loads spotted yet today.</li>'; return; }
    el.innerHTML = list.slice().reverse().map((l, i) => {
      const n = list.length - i;
      const what = l.exitT
        ? "Jumpers away at " + fmtTime(l.exitT) + " from " + fmtInt(l.exitAlt) + " ft"
        : "Spotted at " + fmtTime(l.start) + ", up to " + fmtInt(l.peak) + " ft so far";
      return '<li><span class="load-n">' + n + "</span>" + what + "</li>";
    }).join("");
  }

  // ---------- live data ----------
  function relay(path) {
    return C.relayUrl.replace(/\/$/, "") + path.replace("{hex}", C.hex);
  }

  async function pollLive() {
    if (!C.relayUrl) return render();
    try {
      const r = await fetch(relay("/live?hex={hex}"), { cache: "no-store" });
      if (!r.ok) throw new Error("HTTP " + r.status);
      const j = await r.json();
      lastFetchOk = Date.now();
      sourceName = j.source || "public feeds";
      const ac = (j.ac || []).find((a) => (a.hex || "").toLowerCase() === C.hex);
      if (ac && typeof ac.lat === "number" && ac.seen_pos != null) {
        const now = j.now || Date.now();
        addSample({
          t: now - ac.seen_pos * 1000,
          lat: ac.lat, lon: ac.lon,
          alt: typeof ac.alt_baro === "number" ? ac.alt_baro : (ac.alt_geom || 0),
          gs: ac.gs, vr: ac.baro_rate != null ? ac.baro_rate : ac.geom_rate,
          track: ac.track
        });
      }
    } catch (e) {
      sourceName = "feed unavailable, retrying";
    }
    render();
  }

  // Earlier positions from today, so the trail and load list aren't empty on first open.
  async function loadHistory() {
    if (!C.relayUrl) return;
    try {
      const r = await fetch(relay("/trace?hex={hex}"), { cache: "no-store" });
      if (!r.ok) return;
      const j = await r.json();
      ingestTrace(j);
    } catch (e) { /* history is a nice-to-have */ }
  }

  // readsb/tar1090 trace format: {timestamp, trace:[[secs, lat, lon, alt|"ground", gs, track, flags, vrate, ...]]}
  function ingestTrace(j) {
    if (!j || !Array.isArray(j.trace)) return;
    for (const p of j.trace) {
      if (typeof p[3] !== "number") continue;
      addSample({ t: (j.timestamp + p[0]) * 1000, lat: p[1], lon: p[2], alt: p[3], gs: p[4], track: p[5], vr: p[7] });
    }
  }

  // ---------- demo ----------
  const demo = { clock: 0, pts: [], i: 0 };

  async function startDemo() {
    $("demoBanner").hidden = false;
    sourceName = "recorded flight (demo)";
    const j = await (await fetch("demo-flight.json")).json();
    // demo-flight.json: {ts, pts:[[secs, lat, lon, alt, gs, vrate]]}
    demo.pts = j.pts.map((p) => ({ t: (j.ts + p[0]) * 1000, lat: p[1], lon: p[2], alt: p[3], gs: p[4], vr: p[5] }));
    demo.clock = demo.pts[0].t - 20000;
    demo.i = 0;
    const tickMs = 250;
    setInterval(() => {
      const next = demo.pts[demo.i];
      if (!next) { // loop
        samples.length = 0; loads.length = 0; demo.i = 0; demo.clock = demo.pts[0].t - 20000; return;
      }
      // skip quickly through long gaps between loads (plane on the ground)
      const gap = next.t - demo.clock;
      if (gap > 3 * 60000) demo.clock = next.t - 3 * 60000;
      demo.clock += tickMs * DEMO_SPEED;
      while (demo.pts[demo.i] && demo.pts[demo.i].t <= demo.clock) addSample(Object.assign({}, demo.pts[demo.i++]));
      render();
    }, tickMs);
  }

  // ---------- start ----------
  if (DEMO) {
    startDemo();
  } else {
    loadHistory().then(() => { render(); pollLive(); });
    setInterval(pollLive, C.pollSeconds * 1000);
    setInterval(render, 1000);
    document.addEventListener("visibilitychange", () => { if (!document.hidden) pollLive(); });
  }
  render();
})();
