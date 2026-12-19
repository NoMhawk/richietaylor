// =========================================================================
// RichBot - Jumpable days this year (forecast/jumpable-days.js)  v1.1 (month % row)
// Shows how many days so far this year were actually jumpable, and how that
// splits by day of the week and by month, to help pick opening days.
// Data: jumpable-days/<year>.json on the forecast-data branch, written daily by
// .github/workflows/jumpable-days.yml from Exeter and Yeovilton weather reports.
// Display only: nothing here changes the forecast or the JUMP %.
// =========================================================================
(function () {
    const RAW = 'https://raw.githubusercontent.com/NoMhawk/RichieTaylor/forecast-data/jumpable-days/';
    const DAYS = ['Mon', 'Tue', 'Wed', 'Thu', 'Fri', 'Sat', 'Sun'];
    const DAY_NAMES = ['Monday', 'Tuesday', 'Wednesday', 'Thursday', 'Friday', 'Saturday', 'Sunday'];
    const MONTHS = ['Jan', 'Feb', 'Mar', 'Apr', 'May', 'Jun', 'Jul', 'Aug', 'Sep', 'Oct', 'Nov', 'Dec'];
    const OPEN = { Sat: 'Open', Sun: 'Open', Wed: 'Some', Thu: 'Some', Fri: 'Some' };
    const STORE_KEY = 'richbot-jd-min-hours';
    let data = null;
    let minHours = parseInt(localStorage.getItem(STORE_KEY), 10) || 3;

    const css = `
        .header-actions { flex-wrap: wrap; }
        .jd-chip { font-size: 0.75rem; font-weight: 600; color: #065f46; background: #ecfdf5; border: 1px solid #a7f3d0; padding: 0.375rem 0.75rem; border-radius: 0.5rem; display: flex; align-items: center; gap: 0.4rem; cursor: pointer; font-family: inherit; white-space: nowrap; }
        .jd-chip:hover { background: #d1fae5; }
        .jd-chip.jd-muted { color: var(--text-muted); background: #f8fafc; border-color: var(--border-color); }
        .jd-head { display: flex; flex-wrap: wrap; align-items: flex-end; justify-content: space-between; gap: 1rem; }
        .jd-big { font-size: 2rem; font-weight: 800; color: var(--text-main); line-height: 1.1; }
        .jd-big small { font-size: 1rem; font-weight: 600; color: var(--text-muted); }
        .jd-sub { font-size: 0.8rem; color: var(--text-muted); }
        .jd-rule { font-size: 0.75rem; color: var(--text-muted); display: flex; align-items: center; gap: 0.4rem; }
        .jd-rule select { font: inherit; font-weight: 600; color: var(--text-main); border: 1px solid var(--border-color); border-radius: 0.375rem; padding: 0.2rem 0.4rem; background: #f8fafc; }
        .jd-cols { display: grid; grid-template-columns: minmax(0, 1fr); gap: 1.5rem; }
        @media(min-width: 1024px) { .jd-cols { grid-template-columns: minmax(0, 2fr) minmax(0, 3fr); } }
        .jd-h { font-size: 0.75rem; font-weight: 700; text-transform: uppercase; letter-spacing: 0.05em; color: #334155; margin-bottom: 0.6rem; }
        .jd-row { display: grid; grid-template-columns: 5.2rem minmax(0, 1fr) 6.6rem; align-items: center; gap: 0.6rem; font-size: 0.8rem; padding: 0.2rem 0; }
        .jd-day { font-weight: 700; color: var(--text-main); }
        .jd-track { height: 0.9rem; background: #f1f5f9; border-radius: 4px; overflow: hidden; }
        .jd-bar { height: 100%; background: var(--accent-emerald); border-radius: 0 4px 4px 0; min-width: 2px; }
        .jd-bar.jd-best { background: #047857; }
        .jd-val { color: var(--text-main); font-variant-numeric: tabular-nums; text-align: right; }
        .jd-val small { color: var(--text-muted); }
        .jd-tag { font-size: 0.6rem; font-weight: 700; text-transform: uppercase; padding: 0.05rem 0.3rem; border-radius: 0.25rem; margin-left: 0.25rem; vertical-align: middle; }
        .jd-tag-open { background: rgba(2,132,199,0.12); color: #0369a1; }
        .jd-tag-some { background: #f1f5f9; color: var(--text-muted); }
        .jd-grid-wrap { overflow-x: auto; }
        .jd-grid { border-collapse: separate; border-spacing: 2px; font-size: 0.7rem; width: 100%; }
        .jd-grid th { font-weight: 700; color: var(--text-muted); padding: 0.15rem 0.25rem; text-align: center; }
        .jd-grid th.jd-rowh { text-align: left; color: var(--text-main); }
        .jd-grid th.jd-mpct { color: var(--text-main); font-size: 0.75rem; font-weight: 800; }
        .jd-grid td { text-align: center; padding: 0.3rem 0.15rem; border-radius: 4px; font-variant-numeric: tabular-nums; min-width: 2.2rem; }
        .jd-note { font-size: 0.72rem; color: var(--text-muted); line-height: 1.5; }
        .jd-legend { display: flex; align-items: center; gap: 0.35rem; font-size: 0.68rem; color: var(--text-muted); margin-top: 0.4rem; }
        .jd-legend span.sw { width: 1.1rem; height: 0.7rem; border-radius: 2px; display: inline-block; }
    `;

    function esc(s) { return String(s).replace(/[&<>"]/g, c => ({ '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;' }[c])); }
    function pct(j, n) { return n ? Math.round(100 * j / n) : 0; }
    function weekdayIdx(iso) { return (new Date(iso + 'T12:00:00Z').getUTCDay() + 6) % 7; }   // Mon = 0
    function fmtDate(iso) { return new Date(iso + 'T12:00:00Z').toLocaleDateString('en-GB', { day: 'numeric', month: 'short', timeZone: 'UTC' }); }
    // One-hue sequential scale (emerald): light = few jumpable days, dark = most.
    function shade(p) {
        const steps = ['#f1f5f9', '#d1fae5', '#a7f3d0', '#6ee7b7', '#34d399', '#10b981', '#059669', '#047857'];
        return steps[Math.min(steps.length - 1, Math.round(p / 100 * (steps.length - 1)))];
    }

    function tally() {
        const days = Object.entries(data.days || {}).filter(([, d]) => d.h >= 3).sort(([a], [b]) => a.localeCompare(b));
        const out = { n: 0, j: 0, first: days.length ? days[0][0] : null, last: days.length ? days[days.length - 1][0] : null,
                      wd: DAYS.map(() => ({ n: 0, j: 0 })), grid: {} };
        for (const [iso, d] of days) {
            const ok = d.j >= minHours ? 1 : 0;
            const w = weekdayIdx(iso), m = parseInt(iso.slice(5, 7), 10) - 1;
            out.n++; out.j += ok;
            out.wd[w].n++; out.wd[w].j += ok;
            const g = (out.grid[m] = out.grid[m] || DAYS.map(() => ({ n: 0, j: 0 })));
            g[w].n++; g[w].j += ok;
        }
        return out;
    }

    function renderChip(t) {
        const chip = document.getElementById('jd-chip');
        if (!chip) return;
        if (!t || !t.n) {
            chip.classList.add('jd-muted');
            chip.innerHTML = '<i class="fa-solid fa-calendar-check"></i> Jumpable days: counting...';
            return;
        }
        chip.classList.remove('jd-muted');
        chip.title = `Days so far in ${data.year} with at least ${minHours} jumpable daylight hour${minHours > 1 ? 's' : ''}. Click for the weekday breakdown.`;
        chip.innerHTML = `<i class="fa-solid fa-calendar-check"></i> ${data.year}: ${t.j} of ${t.n} days jumpable`;
    }

    function renderPanel(t) {
        const body = document.getElementById('jd-body');
        if (!body) return;
        if (!t || !t.n) {
            body.innerHTML = '<p class="jd-note">The tally for this year has not been worked out yet. It is updated from the Exeter and Yeovilton weather reports each morning; check back shortly.</p>';
            return;
        }
        const best = Math.max(...t.wd.map(w => pct(w.j, w.n)));
        const ranked = t.wd.map((w, i) => ({ i, p: pct(w.j, w.n) })).sort((a, b) => b.p - a.p);
        const rows = t.wd.map((w, i) => {
            const p = pct(w.j, w.n);
            const tag = OPEN[DAYS[i]] ? `<span class="jd-tag ${OPEN[DAYS[i]] === 'Open' ? 'jd-tag-open' : 'jd-tag-some'}">${OPEN[DAYS[i]]}</span>` : '';
            return `<div class="jd-row" title="${DAY_NAMES[i]}s: ${w.j} of ${w.n} jumpable (${p}%)">
                <span class="jd-day">${DAYS[i]}${tag}</span>
                <div class="jd-track"><div class="jd-bar${p === best ? ' jd-best' : ''}" style="width:${p}%"></div></div>
                <span class="jd-val">${w.j} of ${w.n} <small>${p}%</small></span></div>`;
        }).join('');

        const months = Object.keys(t.grid).map(Number).sort((a, b) => a - b);
        const monthTot = m => t.grid[m].reduce((acc, c) => ({ n: acc.n + c.n, j: acc.j + c.j }), { n: 0, j: 0 });
        const pctRow = `<tr><th class="jd-rowh" title="Share of all days in the month that were jumpable">All</th>${months.map(m => {
            const c = monthTot(m), p = pct(c.j, c.n);
            return `<th class="jd-mpct" title="${MONTHS[m]}: ${c.j} of ${c.n} days jumpable (${p}%)">${p}%</th>`;
        }).join('')}</tr>`;
        const gridHead = `${pctRow}<tr><th></th>${months.map(m => `<th>${MONTHS[m]}</th>`).join('')}</tr>`;
        const gridRows = DAYS.map((d, i) => `<tr><th class="jd-rowh">${d}</th>${months.map(m => {
            const c = t.grid[m][i];
            if (!c.n) return '<td style="background:#f8fafc;color:var(--text-muted)">-</td>';
            const p = pct(c.j, c.n);
            return `<td style="background:${shade(p)};color:${p >= 72 ? '#fff' : 'var(--text-main)'}" title="${DAY_NAMES[i]}s in ${MONTHS[m]}: ${c.j} of ${c.n} jumpable (${p}%)">${c.j}/${c.n}</td>`;
        }).join('')}</tr>`).join('');

        const sel = [1, 2, 3, 4, 5, 6].map(h => `<option value="${h}"${h === minHours ? ' selected' : ''}>${h}+ hour${h > 1 ? 's' : ''}</option>`).join('');
        body.innerHTML = `
            <div class="jd-head">
                <div>
                    <div class="jd-big">${t.j} <small>of ${t.n} days jumpable (${pct(t.j, t.n)}%)</small></div>
                    <div class="jd-sub">${fmtDate(t.first)} to ${fmtDate(t.last)} ${data.year}. Best weekdays so far: ${ranked.slice(0, 3).map(r => `${DAY_NAMES[r.i]} (${r.p}%)`).join(', ')}.</div>
                </div>
                <label class="jd-rule">A day counts if it had
                    <select id="jd-min-hours" aria-label="Jumpable hours needed for a jumpable day">${sel}</select>
                    of jumpable weather</label>
            </div>
            <div class="jd-cols">
                <div>
                    <div class="jd-h">By day of the week</div>
                    ${rows}
                </div>
                <div>
                    <div class="jd-h">By month (jumpable / days)</div>
                    <div class="jd-grid-wrap"><table class="jd-grid">${gridHead}${gridRows}</table></div>
                    <div class="jd-legend">Fewer <span class="sw" style="background:${shade(0)}"></span><span class="sw" style="background:${shade(30)}"></span><span class="sw" style="background:${shade(60)}"></span><span class="sw" style="background:${shade(100)}"></span> more jumpable</div>
                </div>
            </div>
            <p class="jd-note">From the actual weather reports at Exeter and Yeovilton, not the forecast. An hour from 08:00 to sunset (latest 18:00) counts as jumpable when both airports reported no wind or gusts over 23 mph, no rain, fog or visibility under 3 km, no cloud ceiling under 2,000 ft, and overcast only with a ceiling of 3,500 ft (2,500 ft in light wind): the same rules as the <a href="accuracy/" style="color:var(--accent-sky)">accuracy page</a>. Days with too few reports are left out. Updated each morning; today is counted tomorrow.</p>`;
        document.getElementById('jd-min-hours').addEventListener('change', e => {
            minHours = parseInt(e.target.value, 10);
            localStorage.setItem(STORE_KEY, String(minHours));
            render();
        });
    }

    function render() {
        const t = data ? tally() : null;
        renderChip(t);
        renderPanel(t);
    }

    async function load() {
        const year = new Date().getFullYear();
        for (const y of [year, year - 1]) {   // early January: show last year until this year has days
            try {
                const r = await fetch(`${RAW}${y}.json?t=${Date.now()}`);
                if (!r.ok) continue;
                const j = await r.json();
                if (j && j.days && Object.keys(j.days).length) { data = j; data.year = data.year || y; break; }
            } catch (e) { /* try the next year */ }
        }
        render();
    }

    document.head.insertAdjacentHTML('beforeend', `<style>${css}</style>`);
    window.addEventListener('DOMContentLoaded', () => {
        const chip = document.getElementById('jd-chip');
        if (chip) chip.addEventListener('click', () => document.getElementById('jd-panel').scrollIntoView({ behavior: 'smooth', block: 'start' }));
        render();
        load();
    });
})();
