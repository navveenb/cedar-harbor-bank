"""The simulated production dashboard (V7, Part 31).

    python3 -m scripts.dashboard --url http://127.0.0.1:8000        # from a running bank
    python3 -m scripts.dashboard --json status.json                  # from a saved status
    python3 -m scripts.dashboard --url ... --terminal                # in the terminal

It reads ``GET /ops/status`` (API key from CHB_API_KEY or --api-key) and
writes one static HTML page, by default /tmp/chb-dashboard.html, that opens
in any browser with no server and no internet. ``--terminal`` prints the
same facts as text instead.

Top to bottom, the order an on-call engineer reads in: what is paging, are we
inside our SLOs, is the money right, then the technical detail. The business
checks sit next to the HTTP numbers on purpose: a green HTTP panel and a red
"accepted, then failed" panel at the same time is Part 31's key idea.
"""

from __future__ import annotations

import argparse
import html
import json
import os
import sys

import httpx

LEVEL_TEXT = {"ok": "\u2713 OK", "warn": "\u26a0 Warn", "page": "\u2716 Page"}


def fetch(url: str, api_key: str) -> dict:
    response = httpx.get(f"{url.rstrip('/')}/ops/status", headers={"X-API-Key": api_key}, timeout=10)
    response.raise_for_status()
    return response.json()


# ---------------------------------------------------------------- terminal


def terminal(status: dict) -> str:
    lines = [f"Cedar Harbor Bank (SIMULATED) - {status['generated_at']} - "
             f"{status.get('instance', '')}", ""]
    firing = [a for a in status["alerts"] if a["level"] != "ok"]
    lines.append(f"ALERTS: {sum(a['level'] == 'page' for a in firing)} page, "
                 f"{sum(a['level'] == 'warn' for a in firing)} warn")
    for a in sorted(firing, key=lambda a: a["level"] != "page"):
        lines.append(f"  {a['level'].upper():<5} {a['name']}: {_fmt(a['value'])} ({a['why']})")
        lines.append(f"        first step: {a['runbook']}")
    lines.append("")
    lines.append(f"{'SLO':<28}{'target':>9}{'SLI':>10}{'budget left':>13}{'burn':>7}  level")
    for s in status["slos"]:
        sli = "-" if s["sli_value"] is None else f"{s['sli_value'] * 100:.2f}%"
        lines.append(f"{s['name']:<28}{s['objective'] * 100:>8.2f}%{sli:>10}"
                     f"{s['budget_remaining'] * 100:>12.0f}%{s['burn_rate']:>7.1f}  {s['level']}")
    lines.append("")
    lines.append("IS THE MONEY RIGHT?")
    for c in status["business_checks"]:
        mark = "ok  " if c["ok"] else "FAIL"
        example = f"  e.g. {c['examples'][0]}" if c["examples"] else ""
        lines.append(f"  {mark} {c['name']:<22}{c['count']:>4}  {c['description']}{example}")
    lines.append("")
    req = status["requests"]
    lines.append(f"{'requests':<14}{'count':>8}{'5xx':>6}{'P50 ms':>9}{'P95 ms':>9}{'P99 ms':>9}")
    for sli in ("move_money", "balance_read", "other"):
        r = req[sli]
        lines.append(f"{sli:<14}{r['requests']:>8}{r['errors_5xx']:>6}{_fmt(r['p50_ms']):>9}"
                     f"{_fmt(r['p95_ms']):>9}{_fmt(r['p99_ms']):>9}")
    db = status["database"]
    lines.append("")
    lines.append(f"queue depth {db['queue_depth']} (oldest {db['queue_oldest_s']} s), dead letters"
                 f" {db['dead_letters']}, replica lag {db['replica_lag_s']:.2f} s, cache hit ratio"
                 f" {_fmt(req['cache_hit_ratio'])}")
    lines.append(f"AI today: {db['ai_calls_today']} calls, ${db['ai_usd_today']:.6f},"
                 f" {db['ai_failed_share'] * 100:.1f}% failed, worst budget used"
                 f" {db['ai_budget_used'] * 100:.1f}%")
    return "\n".join(lines)


def _fmt(value) -> str:
    if value is None:
        return "-"
    if isinstance(value, float):
        return f"{value:.2f}" if value < 10 else f"{value:.0f}"
    return str(value)


# ---------------------------------------------------------------- HTML

CSS = """
:root { --page:#0b0b0b; --surface:#191919; --ink:#efefef; --ink2:#9c9c9c; --grid:#303030;
        --axis:#474747; --bar:#338ced; --good:#0aac23; --warn:#fbb315; --crit:#dc3c3d; }
* { box-sizing: border-box; }
body { margin:0; background:var(--page); color:var(--ink);
       font:14px/1.45 Inter, "Segoe UI", system-ui, sans-serif; }
header { padding:20px 28px 8px; }
h1 { font-size:20px; margin:0 0 4px; } h2 { font-size:15px; margin:0 0 12px; }
.sub { color:var(--ink2); font-size:13px; }
main { padding:8px 28px 28px; display:grid; gap:16px; grid-template-columns:repeat(12, 1fr); }
section { background:var(--surface); border-radius:8px; padding:16px; }
.w12 { grid-column:span 12; } .w6 { grid-column:span 6; } .w4 { grid-column:span 4; }
.w3 { grid-column:span 3; } .w8 { grid-column:span 8; }
@media (max-width: 1000px) { .w6, .w4, .w3, .w8 { grid-column:span 12; } }
.tile .value { font-size:28px; font-weight:600; } .tile .label { color:var(--ink2); }
.badge { display:inline-block; padding:1px 8px; border-radius:10px; font-size:12px; font-weight:600; }
.badge.ok { background:var(--good); color:#fff; } .badge.warn { background:var(--warn); color:#0b0b0b; }
.badge.page { background:var(--crit); color:#fff; }
table { width:100%; border-collapse:collapse; font-size:13px; }
th { text-align:left; color:var(--ink2); font-weight:500; border-bottom:1px solid var(--axis);
     padding:6px 8px; }
td { border-bottom:1px solid var(--grid); padding:6px 8px; vertical-align:top; }
td.num, th.num { text-align:right; font-variant-numeric:tabular-nums; }
.meter { height:8px; background:var(--grid); border-radius:4px; overflow:hidden; margin-top:6px; }
.meter > div { height:100%; border-radius:4px; }
.lat { display:grid; grid-template-columns:44px 1fr 70px; gap:6px 8px; align-items:center;
       font-size:12px; color:var(--ink2); }
.track { position:relative; height:14px; }
.track .b { position:absolute; left:0; top:2px; height:10px; background:var(--bar);
            border-radius:0 4px 4px 0; }
.track .t { position:absolute; top:-2px; bottom:-2px; width:2px; background:var(--ink2); }
.lat .v { color:var(--ink); text-align:right; font-variant-numeric:tabular-nums; }
.muted { color:var(--ink2); } .ex { color:var(--ink2); font-size:12px; }
footer { color:var(--ink2); font-size:12px; padding:0 28px 24px; }
"""


def render(status: dict) -> str:
    e = html.escape
    alerts = status["alerts"]
    pages = [a for a in alerts if a["level"] == "page"]
    warns = [a for a in alerts if a["level"] == "warn"]
    req, db = status["requests"], status["database"]
    checks = status["business_checks"]
    failed_checks = [c for c in checks if not c["ok"]]
    parts = [f"""<!DOCTYPE html><html lang="en"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>Cedar Harbor Bank - production dashboard (simulated)</title><style>{CSS}</style></head><body>
<header><h1>Cedar Harbor Bank: production dashboard</h1>
<div class="sub">SIMULATED: synthetic data, educational simulator, not a bank.
Generated {e(status['generated_at'])} from instance {e(str(status.get('instance', '-')))}.
Request numbers are this instance's since it started; database numbers are shared.</div></header><main>"""]

    parts.append(_tile("Paging now", len(pages), "page" if pages else "ok", "w3"))
    parts.append(_tile("Warnings", len(warns), "warn" if warns else "ok", "w3"))
    parts.append(_tile("Money checks failing", len(failed_checks),
                       "page" if failed_checks else "ok", "w3"))
    move = req["move_money"]
    api_ok = 1 - (move["errors_5xx"] / move["requests"]) if move["requests"] else None
    parts.append(_tile("Move money API success", "-" if api_ok is None else f"{api_ok * 100:.2f}%",
                       "ok", "w3", plain=True))

    firing = sorted(pages, key=lambda a: a["name"]) + sorted(warns, key=lambda a: a["name"])
    rows = "".join(
        f"<tr><td>{_badge(a['level'])}</td><td>{e(a['name'])}</td><td class='num'>{e(_fmt(a['value']))}</td>"
        f"<td>{e(a['why'])}</td><td class='muted'>{e(a['runbook'])}</td></tr>" for a in firing)
    parts.append(f"""<section class="w12"><h2>Alerts firing</h2>{
        f'<table><tr><th>Level</th><th>Alert</th><th class="num">Value</th><th>Why it matters</th>'
        f'<th>First step</th></tr>{rows}</table>' if firing else '<div class="muted">Nothing is firing.</div>'}
</section>""")

    cards = []
    for s in status["slos"]:
        remaining = s["budget_remaining"]
        color = "var(--good)" if s["level"] == "ok" else ("var(--warn)" if s["level"] == "warn" else "var(--crit)")
        sli = "no traffic yet" if s["sli_value"] is None else f"{s['sli_value'] * 100:.3f}%"
        target = f"{s['objective'] * 100:g}%" + (f" under {s['threshold_ms']:g} ms" if s["threshold_ms"] else "")
        cards.append(f"""<section class="w3"><div class="muted">{e(s['name'])}</div>
<div style="font-size:22px;font-weight:600">{e(sli)}</div>
<div class="muted">target {e(target)} over {s['window_days']} days &middot; {s['events']} events, {s['bad']} bad</div>
<div class="meter" title="error budget remaining {remaining * 100:.0f}%"><div style="width:{remaining * 100:.0f}%;background:{color}"></div></div>
<div style="margin-top:6px">{_badge(s['level'])} budget left {remaining * 100:.0f}% &middot; burn rate {s['burn_rate']:.1f}</div>
<div class="ex">{e(s['source'])}</div></section>""")
    parts.extend(cards)

    check_rows = "".join(
        f"<tr><td>{_badge('ok' if c['ok'] else 'page')}</td><td>{e(c['name'])}</td>"
        f"<td class='num'>{c['count']}</td><td>{e(c['description'])}"
        f"{'<div class=ex>' + e('; '.join(c['examples'][:4])) + '</div>' if c['examples'] else ''}</td>"
        f"<td class='muted'>{e(c['action'])}</td></tr>" for c in checks)
    parts.append(f"""<section class="w12"><h2>Is the money right? (business checks)</h2>
<table><tr><th>State</th><th>Check</th><th class="num">Count</th><th>What it finds</th><th>Action</th></tr>
{check_rows}</table></section>""")

    for sli, title, threshold in (("move_money", "Move money latency", 2000),
                                  ("balance_read", "Balance read latency", 300)):
        parts.append(f"""<section class="w6"><h2>{title} <span class="muted">({req[sli]['requests']}
requests, {req[sli]['errors_5xx']} server errors; line = SLO threshold {threshold} ms)</span></h2>
{_latency_bars(req[sli], threshold)}</section>""")

    deps = [("Payment queue depth", db["queue_depth"], f"oldest {db['queue_oldest_s']} s"),
            ("Dead letters", db["dead_letters"], "not yet replayed"),
            ("Replica lag", f"{db['replica_lag_s']:.2f} s",
             ", ".join(f"{r['name']} {r['state']}" for r in db["replicas"]) or "no replica"),
            ("Cache hit ratio", "-" if req["cache_hit_ratio"] is None else f"{req['cache_hit_ratio'] * 100:.0f}%",
             "history pages only"),
            ("AI calls today", db["ai_calls_today"], f"{db['ai_failed_share'] * 100:.1f}% failed"),
            ("AI cost today", f"${db['ai_usd_today']:.4f}",
             f"worst use case at {db['ai_budget_used'] * 100:.1f}% of its daily budget")]
    for label, value, note in deps:
        parts.append(f"""<section class="w4 tile"><div class="label">{e(label)}</div>
<div class="value">{e(str(value))}</div><div class="ex">{e(note)}</div></section>""")

    ai_rows = "".join(
        f"<tr><td>{e(r['use_case'])}</td><td class='num'>{r['calls']}</td><td class='num'>{r['failed']}</td>"
        f"<td class='num'>${r['usd_micros'] / 1_000_000:.6f}</td><td class='num'>{r['energy_mwh']}</td></tr>"
        for r in db["ai_by_use_case"])
    parts.append(f"""<section class="w6"><h2>AI gateway today (from ai_calls)</h2>{
        f'<table><tr><th>Use case</th><th class="num">Calls</th><th class="num">Failed</th>'
        f'<th class="num">Cost</th><th class="num">Energy mWh</th></tr>{ai_rows}</table>'
        if ai_rows else '<div class="muted">No AI calls today.</div>'}</section>""")
    errors = "".join(f"<tr><td>{e(k)}</td><td class='num'>{v}</td></tr>"
                     for k, v in req["errors"].items())
    parts.append(f"""<section class="w6"><h2>Errors by kind</h2>{
        f'<table><tr><th>Where : kind</th><th class="num">Count</th></tr>{errors}</table>'
        if errors else '<div class="muted">No errors counted.</div>'}</section>""")

    rule_rows = "".join(
        f"<tr><td>{_badge(a['level'])}</td><td>{e(a['name'])}</td><td class='num'>{e(_fmt(a['value']))}</td>"
        f"<td class='num'>{'&le; ' if a['below'] else '&ge; '}{e(_fmt(a['warn']))}</td>"
        f"<td class='num'>{'-' if a['page'] is None else ('&le; ' if a['below'] else '&ge; ') + e(_fmt(a['page']))}</td></tr>"
        for a in alerts)
    parts.append(f"""<section class="w12"><h2>All alert rules</h2><table><tr><th>Level</th><th>Rule</th>
<th class="num">Value</th><th class="num">Warn at</th><th class="num">Page at</th></tr>{rule_rows}</table></section>""")
    parts.append("</main><footer>Generated by scripts/dashboard.py from GET /ops/status. "
                 "Thresholds and targets are illustrative (course Part 3 and Part 31).</footer></body></html>")
    return "\n".join(parts)


def _badge(level: str) -> str:
    return f'<span class="badge {level}">{LEVEL_TEXT[level]}</span>'


def _tile(label: str, value, level: str, width: str, plain: bool = False) -> str:
    badge = "" if plain else f" {_badge(level)}"
    return (f'<section class="{width} tile"><div class="label">{html.escape(label)}{badge}</div>'
            f'<div class="value">{html.escape(str(value))}</div></section>')


def _latency_bars(r: dict, threshold: float) -> str:
    values = [r["p50_ms"], r["p95_ms"], r["p99_ms"]]
    if all(v is None for v in values):
        return '<div class="muted">No requests yet.</div>'
    scale = max([threshold * 1.15] + [v for v in values if v is not None])
    rows = []
    for name, value in zip(("P50", "P95", "P99"), values):
        width = 0 if value is None else value / scale * 100
        rows.append(f'<div>{name}</div><div class="track" title="{name} {_fmt(value)} ms">'
                    f'<div class="b" style="width:{width:.1f}%"></div>'
                    f'<div class="t" style="left:{threshold / scale * 100:.1f}%"></div></div>'
                    f'<div class="v">{_fmt(value)} ms</div>')
    return ('<div class="lat">' + "".join(rows) + '</div><div class="ex" style="margin-top:8px">'
            "Percentiles are estimated from histogram buckets, as Prometheus does.</div>")


def main() -> None:
    parser = argparse.ArgumentParser(description="Render the simulated production dashboard")
    source = parser.add_mutually_exclusive_group(required=True)
    source.add_argument("--url", help="a running bank, e.g. http://127.0.0.1:8000")
    source.add_argument("--json", help="a saved GET /ops/status answer")
    parser.add_argument("--api-key", default=os.environ.get("CHB_API_KEY", ""))
    parser.add_argument("--out", default="/tmp/chb-dashboard.html")
    parser.add_argument("--terminal", action="store_true", help="print instead of writing HTML")
    args = parser.parse_args()
    if args.url:
        if not args.api_key:
            sys.exit("set CHB_API_KEY or pass --api-key")
        status = fetch(args.url, args.api_key)
    else:
        with open(args.json) as f:
            status = json.load(f)
    if args.terminal:
        print(terminal(status))
        return
    with open(args.out, "w") as f:
        f.write(render(status))
    print(f"dashboard written to {args.out} (open it in a browser)")


if __name__ == "__main__":
    main()
