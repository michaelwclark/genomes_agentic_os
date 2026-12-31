"""Self-contained responsive fleet view. All inputs come from the fleet reader."""

from __future__ import annotations

import base64
import hashlib
from html import escape
from typing import Any

from .fleet import DEFAULT_STALE, _links

_CSS = """
*{box-sizing:border-box}
:root{color-scheme:light;--ink:#192f3c;--note:#536975;--edge:#d4dfdf;--green:#146b54;--amber:#8f500c}
body{margin:0;background:#f1f5f4;color:var(--ink);font:15px/1.5 system-ui,sans-serif}
main{max-width:1260px;padding:32px 4vw 50px;margin:auto}
header,.bar,.actions,.title,.line{display:flex;align-items:center;gap:12px;justify-content:space-between;flex-wrap:wrap}
.brand,.badge,.pill{display:inline-flex;align-items:center;gap:8px;font-size:12px;font-weight:650}
.brand{letter-spacing:.14em;text-transform:uppercase;color:var(--green)}
.logo{width:6px;height:17px;background:currentColor;box-shadow:9px -5px,18px 2px;transform:skew(-15deg);margin:4px 22px 4px 4px}
.pill,.badge{border-radius:20px;padding:4px 11px;background:#dce8e7;color:#384f5b}
.badge:before{content:'';height:7px;width:7px;border-radius:50%;background:currentColor}
.fresh{color:var(--green);background:#e2f3e9}
.stale{color:var(--amber);background:#fff0d8}
h1{font-size:clamp(27px,4vw,40px);margin:10px 0 0;letter-spacing:-.045em;line-height:1.2}
p{margin:5px 0;color:var(--note)}
.summary{display:grid;grid-template-columns:repeat(4,1fr);background:#173846;border-radius:16px;padding:20px 0;margin:24px 0;color:#eaf3f6}
.summary div{padding:0 22px;border-left:1px solid #ffffff2f;font-size:13px}
.summary div:first-child{border:none}
b.count{font-size:32px;display:block;line-height:1.15;font-variant-numeric:tabular-nums;color:white}
#fresh{color:#9beacb}#stale{color:#ffce8f}
input,select{border:1px solid #9fb5b8;border-radius:9px;background:white;color:inherit;padding:10px 12px;min-width:0;font:inherit}
input{flex:1}select{max-width:100%}
#items{display:grid;grid-template-columns:repeat(auto-fit,minmax(min(100%,360px),1fr));gap:18px;margin:14px 0}
article{background:white;border-radius:15px;border:1px solid var(--edge);padding:20px;min-width:0;overflow-wrap:anywhere}
h2{font-size:20px;line-height:1.3;margin:14px 0 4px;letter-spacing:-.018em}
h3{font-size:14px;margin:0}
code{font:12px/1.4 ui-monospace,monospace}
.bar{color:var(--note);gap:6px}
.line{margin:18px 0 6px;font-size:13px}
progress{accent-color:var(--green);width:100%;height:9px;display:block;border:0;background:#e1eae8;border-radius:6px;overflow:hidden}
progress::-webkit-progress-bar{background:#e1eae8}progress::-webkit-progress-value{background:#168265}
dl{display:grid;grid-template-columns:minmax(88px,28%) minmax(0,1fr);font-size:13px;gap:7px;margin:16px 0}
dt{color:var(--note)}dd{margin:0;font-weight:500}
details{border-top:1px solid var(--edge);padding-top:10px;margin-top:12px}summary{font-size:14px;font-weight:650;cursor:pointer}
a{color:#095b73;text-underline-offset:3px}
.alert,.next{padding:10px 12px;border-radius:8px;font-size:14px}
.alert{background:#fff2e6;color:#863d14;margin-bottom:6px}
.next{background:#edf4f3;color:#214d48}
footer,#matches,small{font-size:13px;color:var(--note)}
#empty{background:white;border:1px dashed var(--edge);padding:26px;text-align:center;border-radius:12px}
[hidden]{display:none!important}
@media(max-width:620px){
main{padding:22px 14px}.summary{grid-template-columns:1fr 1fr;row-gap:15px;padding:15px 0;margin:18px 0}
.summary div{padding:0 16px}.summary div:nth-child(odd){border:0}b.count{font-size:27px}
input{flex-basis:100%}article{padding:16px}.actions{gap:8px}.title{gap:0}.brand{font-size:11px}
}
"""

_SCRIPT = """
const byId = id => document.getElementById(id);
const cards = Array.from(document.querySelectorAll('article'));
const query = byId('query'), choice = byId('filter');
function filter() {
  let shown = 0;
  const term = query.value.trim().toLowerCase();
  for (const card of cards) {
    const matches = !choice.value || card.dataset[choice.value] === 'yes';
    card.hidden = !matches || !card.textContent.toLowerCase().includes(term);
    if (!card.hidden) shown++;
  }
  byId('matches').textContent = shown + ' of ' + cards.length + ' shown';
  byId('empty').hidden = shown > 0;
}
function update() {
  const now = Date.now();
  let stale = 0;
  for (const time of document.querySelectorAll('time.age')) {
    const seconds = Math.floor((now - Date.parse(time.dateTime)) / 1000);
    time.textContent = seconds < 0 ? 'Clock mismatch' : seconds < 60 ? 'Under a minute ago'
      : seconds < 3600 ? Math.floor(seconds/60) + ' min ago'
      : seconds < 86400 ? Math.floor(seconds/3600) + ' h ago' : Math.floor(seconds/86400) + ' d ago';
  }
  for (const card of cards) {
    const beat = card.querySelector('.heartbeat time');
    const elapsed = beat ? now - Date.parse(beat.dateTime) : NaN;
    if (!Number.isFinite(elapsed) || elapsed < 0 || elapsed >= Number(byId('items').dataset.ttl)) {
      card.dataset.stale = 'yes';
      card.dataset.fresh = 'no';
      const badge = card.querySelector('.badge');
      badge.textContent = beat ? 'Stale' : 'No heartbeat';
      badge.className = 'badge stale';
    }
    if (card.dataset.stale === 'yes') stale++;
  }
  byId('stale').textContent = stale;
  byId('fresh').textContent = cards.length - stale;
  filter();
}
query.addEventListener('input', filter);
choice.addEventListener('change', filter);
update();
setInterval(update, 60000);
"""


def _time(value: str | None) -> str:
    """Keep absolute timestamps accessible even when relative ages refresh."""
    if not value:
        return "Unknown"
    stamp = escape(value)
    return f'<time class="age" datetime="{stamp}" title="{stamp}">{stamp}</time>'


def _link(row: dict[str, Any], key: str, label: str) -> str:
    """Permit only canonical destinations. No prefetch, script, or provider API."""
    url = row.get(key)
    if not url or not _links()[key].fullmatch(url):
        return escape(label)
    return f'<a href="{escape(url)}" rel="noreferrer noopener" target="_blank">{escape(label)}</a>'


def _card(row: dict[str, Any]) -> str:
    """Render one work item, keeping inferred and unknown values distinct."""
    def label(key: str, default: str = "Unknown") -> str:
        return escape(row.get(key, default))

    stale = row["stale"]
    freshness = "stale" if stale else "fresh"
    badge = ("Stale" if row.get("heartbeat_at") else "No heartbeat") if stale else "Recent"
    done, total = row.get("completed"), row.get("total")
    progress = f"{done} done · remaining unknown" if done is not None else "Progress unknown"
    meter = ""
    if done is not None and total is not None:
        progress = f'{done} done · {total-done} left'
        meter = f'<progress aria-label="Work complete" value="{done}" max="{total}"></progress>'
    blocked = row.get('blocker') or row.get('stage', '').lower() == 'blocked'
    blocker = f'<div class="alert"><strong>Blocked</strong> · {label("blocker")}</div>' if blocked else ""
    artifacts = " · ".join(escape(item) for item in row.get("artifacts", [])) or "None reported"
    tracker = _link(row, "tracker_url", row.get("tracker_id", ""))
    pr = _link(row, "pr_url", "#" + row["pr_url"].rstrip("/").split("/")[-1] if "pr_url" in row else "")
    tracker = " · ".join(filter(None, (tracker, label("tracker_state", "")))) or "Unknown"
    pr = " · ".join(filter(None, (pr, label("pr_state", "")))) or "Unknown"
    return f"""
<article data-stale="{'yes' if stale else 'no'}" data-fresh="{'no' if stale else 'yes'}" data-blocked="{'yes' if blocker else 'no'}">
 <div class="bar"><code>{label('work_id')} · v{row['version']}</code><span class="badge {freshness}">{badge}</span></div>
 <h2>{label('assignment', 'Assignment not reported')}</h2>
 <p>{label('agent', 'Agent unknown')} · {label('host', 'Host unknown')}</p>
 <div class="line"><h3>{label('stage', 'Stage unknown')}</h3><span>{progress}</span></div>{meter}
 <dl>
  <dt>Heartbeat</dt><dd class="heartbeat">{_time(row.get('heartbeat_at'))}</dd>
  <dt>Last sync</dt><dd>{_time(row.get('last_sync_at'))}</dd>
  <dt>Linear</dt><dd>{tracker}</dd>
  <dt>Pull request</dt><dd>{pr}</dd>
 </dl>
 {blocker}
 <div class="next"><strong>Next</strong> · {label('next_action', 'Not reported')}</div>
 <details><summary>Checkout and artifacts</summary>
  <dl>
   <dt>Worktree</dt><dd>{label('worktree')}</dd>
   <dt>Branch</dt><dd><code>{label('branch')}</code></dd>
   <dt>Commit</dt><dd><code>{label('commit')}</code></dd>
   <dt>Artifacts</dt><dd>{artifacts}</dd>
  </dl>
 </details>
</article>"""


def render(snapshot: dict[str, Any]) -> str:
    """Produce an offline HTML report with no external scripts, fonts or requests."""
    rows = snapshot["items"]
    stale = sum(row["stale"] for row in rows)
    blocked = sum(bool(row.get("blocker")) or row.get("stage", "").lower() == "blocked" for row in rows)
    digest = base64.b64encode(hashlib.sha256(_SCRIPT.encode()).digest()).decode()
    return f"""<!doctype html>
<html lang="en"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<meta http-equiv="Content-Security-Policy" content="default-src 'none'; style-src 'unsafe-inline'; script-src 'sha256-{digest}'; base-uri 'none'; form-action 'none'">
<meta name="referrer" content="no-referrer"><title>Fleet overview · Agentic OS</title>
<style>{_CSS}</style></head><body><main>
<header><div class="brand"><span class="logo" aria-hidden="true"></span>Agentic OS</div><span class="pill">Offline snapshot</span></header>
<h1>Fleet overview</h1>
<p>Captured {escape(snapshot['captured_at'].replace('T', ' ').replace('Z', ' UTC'))} · Rebuild this report for new data.</p>
<section class="summary" aria-label="All work">
<div><b class="count">{len(rows)}</b>Assignments</div>
<div><b class="count" id="fresh">{len(rows)-stale}</b>Recent heartbeat</div>
<div><b class="count" id="stale">{stale}</b>Stale or unknown</div>
<div><b class="count">{blocked}</b>Blocked</div>
</section>
<div class="actions">
<input id="query" type="search" aria-label="Search fleet" placeholder="Search work, agent, host or branch">
<select id="filter" aria-label="Show work"><option value="">All assignments</option><option value="fresh">Recent</option>
<option value="stale">Stale or unknown</option><option value="blocked">Blocked</option></select>
<span id="matches" aria-live="polite"></span></div>
<section id="items" data-ttl="{DEFAULT_STALE * 1000}" aria-label="Work items">{''.join(_card(row) for row in rows)}</section>
<p id="empty" {'hidden' if rows else ''}>{'No matching assignments.' if rows else 'No assignments in this snapshot.'}</p>
<footer>Heartbeats expire after {DEFAULT_STALE//60} minutes. A recent heartbeat alone does not confirm a running assignment or a successful sync.</footer>
</main><script>{_SCRIPT}</script></body></html>"""
