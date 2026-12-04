"""Phone-friendly control page for the risk guard (standard library only).
  RISK_UI_PASSWORD=...  python3 webui.py --config config.json [--port 8787] [--live]
Shows today's limits and status; lets you change the limits ONLY before the bell (server-side check, same IST clock the guard uses).
After 09:15 the form disappears and the server refuses edits. Put it behind HTTPS (see deploy/Caddyfile)."""
import argparse, datetime as dt, hmac, html, json, os, secrets, sys, time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import groww_risk_guard as g

A = {}; SESSIONS = {}; FAILS = {}


def now(): return dt.datetime.now(g.IST)


def pre_bell(n=None):
    n = n or now(); o = [int(x) for x in A["cfg"]["market_open"].split(":")]
    return n.weekday() >= 5 or n.time() < dt.time(o[0], o[1])      # weekends: edits allowed (the next commit is Monday pre-bell)


def read_json(p):
    try: return json.load(open(p))
    except Exception: return None


def status():
    c = g.load_config(A["path"]); d = now().date(); pre = "" if A["live"] else "dry_"
    com = read_json(os.path.join(c["state_dir"], f"{pre}commit_{d}.json")); st = read_json(os.path.join(c["state_dir"], "state.json" if A["live"] else "state.dry.json")) or {}
    return c, com, st


def health_line(c):
    h = read_json(os.path.join(c["state_dir"], "health.json" if A["live"] else "health.dry.json"))
    if not h: return "<p class=bad>&#9888; Guard status: no heartbeat yet. Is the guard service running?</p>"
    try: age = (now().replace(tzinfo=None) - dt.datetime.strptime(h["ts"], "%Y-%m-%d %H:%M:%S")).total_seconds()
    except Exception: age = 1e9
    limit = 60 if h.get("in_hours") else 900
    if age > limit: return f"<p class=bad>&#9888; Guard status: STALE, last heartbeat {int(age // 60)} min ago. The guard may be stopped.</p>"
    if not h.get("login_ok"): return f"<p class=bad>&#9888; Groww login FAILED: {html.escape(h.get('error', ''))[:140]}<br>The guard is NOT protecting you. Last OK: {h.get('last_ok', 'never')}</p>"
    if h.get("orders_ok") is False: return "<p class=bad>&#9888; ORDER ACCESS BLOCKED (Groww says this server's IP is not registered). The guard can read your account but CANNOT close positions. Do not trade.</p>"
    return f"<p class=ok>&#10003; Guard running &middot; Groww login OK &middot; order access {'OK' if h.get('orders_ok') else 'not yet checked'} &middot; checked {int(age)}s ago ({'market hours' if h.get('in_hours') else 'outside market hours'})</p>"


def month_view(c, com):
    """this month's P&L for the page: saved days from the guard's ledger + today's live figure from status.json"""
    import csv
    d = now().date(); mk = f"{d:%Y-%m}"; rows = {}
    try:
        for r in csv.DictReader(open(os.path.join(c["state_dir"], "ledger.csv"))):
            if r["date"][:7] == mk and r["date"] != str(d): rows[r["date"]] = float(r["net_pnl"])
    except Exception: pass
    st = read_json(os.path.join(c["state_dir"], "status.json" if A["live"] else "status.dry.json")) or {}
    today = st.get("net_pnl") if str(st.get("ts", ""))[:10] == str(d) else None
    before = sum(rows.values()); total = before + (today or 0.0)
    cap = (com or {}).get("monthly_cap", c["monthly_cap"]); room = cap - max(0.0, -total)
    money = lambda v: ("&#8722;" if v < 0 else "+") + f"&#8377;{abs(v):,.0f}"
    cls = lambda v: "neg" if v < 0 else "pos"
    out = f"<h3>This month</h3><p class=big><span class={cls(total)}>{money(total)}</span> <span class=s>month to date (net of estimated charges)</span></p>"
    out += f"<p>Monthly loss limit &#8377;{cap:,.0f} &middot; room left &#8377;{room:,.0f}" + (" &middot; <b>MONTH LIMIT REACHED</b>" if room <= 0 else "") + "</p>"
    out += f"<p class=s>Saved days {money(before)}" + (f" + today so far {money(today)}" if today is not None else " (today not recorded yet)") + "</p>"
    seed = rows.pop(f"{mk}-00", None); days = sorted(rows.items(), reverse=True)
    body = "".join(f"<tr><td>{k}</td><td class={cls(v)}>{money(v)}</td></tr>" for k, v in days[:15])
    if today is not None: body = f"<tr><td>{d} (today)</td><td class={cls(today)}>{money(today)}</td></tr>" + body
    if seed is not None: body += f"<tr><td>before the bot started</td><td class={cls(seed)}>{money(seed)}</td></tr>"
    return out + (f"<table>{body}</table>" if body else "")


def page(msg=""):
    c, com, st = status(); editable = pre_bell(); n = now()
    lock = "DAY LOCKED (limit hit)" if st.get("day_locked") else ("MONTH LOCKED" if st.get("month_locked") else "armed")
    frozen = bool(com and com.get("frozen"))
    stx = read_json(os.path.join(c["state_dir"], "status.json" if A["live"] else "status.dry.json")) or {}
    unp = stx.get("unprotected") or {}
    warn = ("<p class=bad>&#9888; OPEN POSITION THE BOT CANNOT CLOSE: " + html.escape(", ".join(f"{k} {v:+d}" for k, v in unp.items())) + ".<br>Groww does not accept API orders for commodities. If you hit your limit, close this one yourself in the Groww app.</p>") if unp else ""
    if stx.get("skipped_segments"): warn += "<p class=bad>&#9888; Could not read " + html.escape(", ".join(stx["skipped_segments"])) + " just now: its profit or loss is NOT in the totals below until it can be read.</p>"
    rows = health_line(c) + warn + f"<p><b>{lock}</b> &middot; {n:%a %d %b %H:%M} IST &middot; {'LIVE' if A['live'] else 'DRY RUN'}</p>"
    if com: rows += f"<p>Today's limits: daily &#8377;{com['daily_cap']:,.0f}, monthly &#8377;{com['monthly_cap']:,.0f}, trip buffer {com['trip_buffer_pct']}%<br>{'FROZEN since the bell' if frozen else 'editable until ' + c['market_open']}</p>"
    form = ""
    if editable:
        form = (f"<form method=post action=/set><h3>Set limits (until {c['market_open']})</h3>"
                f"Daily loss limit &#8377;<input name=daily type=number step=500 min=500 value={int(c['daily_cap'])}>"
                f"Monthly loss limit &#8377;<input name=monthly type=number step=1000 min=1000 value={int(c['monthly_cap'])}>"
                f"Trip buffer %<input name=buffer type=number step=1 min=0 max=30 value={c['trip_buffer_pct']}>"
                f"<button>Save</button></form><p class=s>Raising a limit may take effect after your loosening delay ({c['loosen_delay_days']} day(s)); lowering is immediate.</p>")
    else: form = f"<p class=s>Limits are frozen after {c['market_open']}. They can be changed again from tomorrow's pre-market (or this weekend).</p>"
    form += month_view(c, com)
    log = ""
    try: log = html.escape("".join(open(os.path.join(c["state_dir"], "guard.log")).readlines()[-15:]))
    except Exception: pass
    return ("<!doctype html><meta name=viewport content='width=device-width,initial-scale=1'><title>Risk guard</title>"
            "<style>body{font:16px system-ui;margin:16px;max-width:520px}input{display:block;width:100%;font-size:18px;padding:8px;margin:4px 0 12px;box-sizing:border-box}button{font-size:18px;padding:10px 20px}.s{color:#666;font-size:13px}pre{font-size:11px;overflow:auto;background:#f4f4f4;padding:8px}.m{background:#fff3cd;padding:8px}.big{font-size:26px;margin:4px 0}.pos{color:#0a7a3d}.neg{color:#c62828}table{border-collapse:collapse;width:100%;font-size:14px}td{padding:4px 6px;border-bottom:1px solid #eee}td+td{text-align:right}.ok{background:#e6f4ea;padding:8px;border-radius:6px}.bad{background:#fde7e9;padding:8px;border-radius:6px;font-weight:600}</style>"
            f"<h2>Risk guard</h2>{'<p class=m>' + html.escape(msg) + '</p>' if msg else ''}{rows}{form}<h3>Recent log</h3><pre>{log}</pre>").encode()


def login_page(msg=""): return f"<!doctype html><meta name=viewport content='width=device-width,initial-scale=1'><body style='font:18px system-ui;margin:24px'><h2>Risk guard</h2>{msg}<form method=post action=/login><input type=password name=p placeholder=password style='font-size:18px;padding:8px;width:100%'><button style='font-size:18px;padding:10px;margin-top:10px'>Log in</button></form>".encode()


class H(BaseHTTPRequestHandler):
    def log_message(self, *a): pass

    def out(self, body, code=200, cookie=None, loc=None):
        self.send_response(code)
        if loc: self.send_header("Location", loc)
        if cookie: self.send_header("Set-Cookie", cookie)
        self.send_header("Content-Type", "text/html; charset=utf-8"); self.send_header("Cache-Control", "no-store"); self.end_headers(); self.wfile.write(body)

    def authed(self):
        t = dict(x.strip().split("=", 1) for x in self.headers.get("Cookie", "").split(";") if "=" in x).get("rg", "")
        return SESSIONS.get(t, 0) > time.time()

    def form(self):
        return {k: v[0] for k, v in parse_qs(self.rfile.read(int(self.headers.get("Content-Length", 0))).decode()).items()}

    def do_GET(self):
        self.out(page() if self.authed() else login_page())

    def do_POST(self):
        f = self.form(); ip = self.client_address[0]
        if self.path == "/login":
            if FAILS.get(ip, (0, 0))[0] >= 5 and time.time() < FAILS[ip][1]: return self.out(login_page("Too many tries, wait 10 minutes."), 429)
            if hmac.compare_digest(f.get("p", ""), A["password"]):
                t = secrets.token_hex(24); SESSIONS[t] = time.time() + 12 * 3600; FAILS.pop(ip, None)
                return self.out(b"", 303, f"rg={t}; HttpOnly; Secure; SameSite=Strict; Max-Age=43200", "/")
            n = FAILS.get(ip, (0, 0))[0] + 1; FAILS[ip] = (n, time.time() + 600); return self.out(login_page("Wrong password."), 401)
        if not self.authed(): return self.out(login_page(), 303, loc="/")
        if self.path == "/set":
            if not pre_bell(): return self.out(page("REFUSED: the bell has rung, limits are frozen for today."), 403)
            try: d, m, b = float(f["daily"]), float(f["monthly"]), float(f["buffer"])
            except Exception: return self.out(page("Bad numbers."), 400)
            if not (500 <= d <= m and 0 <= b <= 30): return self.out(page("Daily must be >= 500 and <= monthly; buffer 0-30."), 400)
            c = read_json(A["path"]) or {}; c.update(daily_limit_inr=d, monthly_limit_inr=m, trip_buffer_pct=b); open(A["path"], "w").write(json.dumps(c, indent=1))     # in place: the service user can write the file but not its (root-owned) folder
            return self.out(page(f"Saved: daily {d:,.0f}, monthly {m:,.0f}, buffer {b:g}%. The guard picks it up within seconds."))
        self.out(b"", 404)


def main():
    ap = argparse.ArgumentParser(); ap.add_argument("--config", required=True); ap.add_argument("--port", type=int, default=8787); ap.add_argument("--host", default="127.0.0.1"); ap.add_argument("--live", action="store_true"); a = ap.parse_args()
    pw = os.environ.get("RISK_UI_PASSWORD", "")
    if len(pw) < 10: sys.exit("Set RISK_UI_PASSWORD (at least 10 characters)")
    A.update(path=a.config, live=a.live, password=pw, cfg=g.load_config(a.config)); print(f"risk UI on http://{a.host}:{a.port} (put HTTPS in front)"); ThreadingHTTPServer((a.host, a.port), H).serve_forever()


if __name__ == "__main__": main()
