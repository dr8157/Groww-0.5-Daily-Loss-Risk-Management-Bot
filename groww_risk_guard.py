#!/usr/bin/env python3
"""
Groww risk guard: daily and monthly loss limit with auto square-off and lock-out.   (stdlib only, Python 3.9+)

WHAT IT DOES
  * Every ~2 s it reads today's orders, positions and live prices from the Groww Trade API and computes today's net P&L (realised + open, minus estimated charges).
  * When today's loss reaches the daily limit (default Rs5,000 on Rs10L = 0.5%, minus a safety buffer) it
        1. cancels every open / pending / trigger-pending order (so no stop-loss or limit order can add exposure),
        2. buys back open short positions FIRST (unlimited risk), then sells open long positions, with MARKET orders (LIMIT fallback),
        3. verifies the account is flat and retries if not,
        4. LOCKS the day: from then on it polls every second and instantly cancels any new order and squares off any new position.
  * Monthly limit (default Rs30,000): month-to-date loss (from a ledger of previous days + today) is added in. The daily limit is automatically tightened to
    what is left of the month (e.g. 18,000 lost so far -> today's limit is 12,000 at most; 27,000 lost -> 3,000), and when the month is used up the guard stays locked until the next month.
  * Warnings (log + optional Telegram) at 50% and 80% of the limit.

WHAT IT CANNOT DO (be aware)
  * The Groww API has no "block orders" switch, so it cannot stop you pressing Buy/Sell. It detects the position and flattens it within one poll (1-2 s) plus the order latency.
  * It only protects while it is running: run it on an always-on machine with the whitelisted IP (see README.md) and let it alert you if the token cannot be created.
  * Loss is measured on last traded prices; a fast option spike can overshoot the limit before the square-off fills. That is why a trip buffer (default 10% of the limit) is built in.

MODES
    python3 groww_risk_guard.py --check              read-only report: positions, orders, P&L, limits (safe, run this first)
    python3 groww_risk_guard.py                      DRY RUN (default): logs what it would do, sends no orders
    python3 groww_risk_guard.py --live               LIVE: places cancel / square-off orders
    python3 groww_risk_guard.py --selftest           runs the scenario tests against a local mock of the Groww API

Credentials: GROWW_TOKEN (access token) or GROWW_KEY + GROWW_SECRET (the guard mints the token itself). Optional: TELEGRAM_BOT_TOKEN, TELEGRAM_CHAT_ID.
"""
import argparse, concurrent.futures, csv, datetime as dt, hashlib, hmac, json, os, re, sys, time, urllib.error, urllib.parse, urllib.request
from zoneinfo import ZoneInfo
import socket
if os.environ.get("RISK_GUARD_IPV4", "1") != "0":           # Groww's order whitelist is an IPv4 address: never let requests leave over IPv6
    _gai = socket.getaddrinfo
    socket.getaddrinfo = lambda host, port, family=0, type=0, proto=0, flags=0: _gai(host, port, socket.AF_INET, type, proto, flags)

IST = ZoneInfo("Asia/Kolkata")
DEFAULTS = dict(
    capital=1_000_000, daily_limit_inr=None, daily_limit_pct=0.5, monthly_limit_inr=None, monthly_limit_pct=3.0,
    trip_buffer_pct=10.0, warn_pcts=[50, 80], poll_seconds=1.0, locked_poll_seconds=1.0, big_exposure_pct=10.0, big_exposure_buffer_pct=40.0, positions_check=True, idle_segment_seconds=10, order_workers=8, segments=["FNO", "CASH", "COMMODITY"], order_unsupported_segments=["COMMODITY"], commodity_close="23:55", commodity_eod="23:58",
    market_open="09:15", market_close="15:30", eod_record="15:40", include_charges=True, brokerage_per_order=20.0,
    use_limit_fallback=True, max_squareoff_rounds=4, max_close_attempts=6, max_close_orders_day=60, loosen_delay_days=0, state_dir="state", base_url="https://api.groww.in", order_prefix="RG")
FROZEN_KEYS = ("daily_cap", "monthly_cap", "trip_buffer_pct", "warn_pcts")   # the limits that freeze at the bell
OPEN_STATUS = {"NEW", "ACKED", "TRIGGER_PENDING", "APPROVED", "MODIFICATION_REQUESTED", "OPEN", "PENDING"}


def load_config(path):
    c = dict(DEFAULTS)
    if path and os.path.exists(path): c.update(json.load(open(path)))
    c["daily_cap"] = float(c["daily_limit_inr"] if c["daily_limit_inr"] else c["capital"] * c["daily_limit_pct"] / 100)
    c["monthly_cap"] = float(c["monthly_limit_inr"] if c["monthly_limit_inr"] else c["capital"] * c["monthly_limit_pct"] / 100)
    return c


# ---------------------------------------------------------------------------------------------------------------- Groww API
def totp_code(secret, at=None, digits=6, step=30):
    """RFC 6238 one-time code (no extra package needed)"""
    import base64, hmac as _h, struct
    k = base64.b32decode(secret.replace(" ", "").upper() + "=" * (-len(secret.replace(" ", "")) % 8)); c = int((time.time() if at is None else at) // step)
    h = _h.new(k, struct.pack(">Q", c), hashlib.sha1).digest(); o = h[-1] & 15
    return str((struct.unpack(">I", h[o:o + 4])[0] & 0x7FFFFFFF) % 10 ** digits).zfill(digits)


class Groww:
    def __init__(self, base, token=None, key=None, secret=None, log=print, totp_secret=None, token_file=None):
        self.base, self.token, self.key, self.secret, self.log, self.totp_secret = base.rstrip("/"), token, key, secret, log, totp_secret
        self.mint_after, self.mint_fail, self.mint_err, self.token_file = 0.0, 0, "", token_file
        if not token and token_file: self.load_token()

    def load_token(self):
        """reuse the token minted earlier today (survives restarts, --check runs); Groww limits token requests, so never mint needlessly"""
        try:
            d = json.load(open(self.token_file)); day = time.strftime("%Y-%m-%d", time.gmtime(time.time() + 19800))
            if d.get("day") == day and d.get("token"): self.token = d["token"]; return True
        except Exception: pass
        return False

    def mint(self):
        now = time.time()
        if now < self.mint_after: raise RuntimeError(f"Token request failed recently ({self.mint_err}); next try in {int(self.mint_after - now)}s")      # backoff: no hammering
        try: return self._mint()
        except RuntimeError as e:
            self.mint_fail += 1; self.mint_err = str(e)[:120]; self.mint_after = time.time() + (65 if "429" in str(e) else min(60, 5 * 2 ** min(self.mint_fail, 4))); raise

    def _mint(self):
        if self.key and self.totp_secret: body = {"key_type": "totp", "totp": totp_code(self.totp_secret)}          # TOTP login: GROWW_KEY holds the TOTP token from the dashboard
        elif self.key and self.secret:
            ts = str(int(time.time())); body = {"key_type": "approval", "checksum": hashlib.sha256((self.secret + ts).encode()).hexdigest(), "timestamp": ts}
        else: raise RuntimeError("No GROWW_TOKEN and no GROWW_KEY with GROWW_SECRET (or GROWW_TOTP_SECRET): cannot authenticate")
        req = urllib.request.Request(self.base + "/v1/token/api/access", data=json.dumps(body).encode(),
                                     headers={"Authorization": "Bearer " + self.key, "Content-Type": "application/json", "Accept": "application/json", "X-API-VERSION": "1.0"}, method="POST")
        try: b = json.loads(urllib.request.urlopen(req, timeout=30).read())
        except urllib.error.HTTPError as e:
            raise RuntimeError(f"Token request failed: HTTP {e.code} {e.read().decode()[:200]}. If 403: approve today's API session in the Groww dashboard (it must be approved every day) and check the server IP is whitelisted.")
        self.token = b.get("token") or b.get("payload", {}).get("token")
        if not self.token: raise RuntimeError("Token response had no token: " + json.dumps(b)[:200])
        self.mint_fail = 0; self.mint_after = 0.0; self.mints_today = getattr(self, "mints_today", 0) + 1
        if self.token_file:
            try:
                fd = os.open(self.token_file, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600); os.write(fd, json.dumps({"day": time.strftime("%Y-%m-%d", time.gmtime(time.time() + 19800)), "token": self.token}).encode()); os.close(fd)
            except Exception: pass
        return self.token

    def call(self, method, path, params=None, body=None, tries=4):
        url = self.base + path + ("?" + urllib.parse.urlencode(params) if params else ""); last = None
        for attempt in range(tries):
            if not self.token: self.mint()
            hdr = {"Authorization": "Bearer " + self.token, "Accept": "application/json", "X-API-VERSION": "1.0"}
            data = None
            if body is not None: data = json.dumps(body).encode(); hdr["Content-Type"] = "application/json"
            try:
                return json.loads(urllib.request.urlopen(urllib.request.Request(url, data=data, headers=hdr, method=method), timeout=15).read())
            except urllib.error.HTTPError as e:
                msg = e.read().decode()[:300]; last = f"HTTP {e.code} {msg}"
                if e.code in (401, 403) and ("GA005" in msg or "unregistered IP" in msg): raise RuntimeError("IP_BLOCKED: Groww refuses requests from this server's IP (GA005 unregistered IP). Orders cannot be placed. " + msg[:120])
                if e.code == 401:                                      # token expired -> forget it (and the cached copy), mint again
                    self.token = None
                    try: os.remove(self.token_file)
                    except Exception: pass
                    continue
                if e.code == 403: raise RuntimeError("403 (IP not whitelisted or session approval missing in the Groww dashboard): " + msg)
                if e.code == 429 or e.code >= 500: time.sleep(min(8, 2 ** attempt)); continue
                raise RuntimeError(f"{path}{'?segment=' + str(params['segment']) if params and 'segment' in params else ''}: {last}")      # 4xx: a real rejection, caller decides
            except (urllib.error.URLError, TimeoutError, ConnectionError) as e:
                last = str(e); time.sleep(min(8, 2 ** attempt))
        raise RuntimeError("Groww API unreachable: " + str(last))

    def order_gate(self):
        """zero-risk check that Groww accepts ORDER requests from this server: send an order for an invalid symbol. 400 = gate open; GA005 = IP blocked."""
        try:
            r = self.call("POST", "/v1/order/create", body=dict(trading_symbol="ZZPROBEINVALID", quantity=1, price=0.05, validity="DAY", exchange="NSE", segment="FNO", product="NRML", order_type="LIMIT", transaction_type="BUY", order_reference_id="RGPROBE" + str(int(time.time()))[-8:]), tries=1)
            oid = (r.get("payload") or {}).get("groww_order_id")
            if oid:
                try: self.cancel(oid)
                except Exception: pass
            return True, "accepted an order request (probe order cancelled)"
        except RuntimeError as e:
            if "IP_BLOCKED" in str(e): return False, str(e)
            return True, "order gate open (probe rejected as invalid, as intended)"

    def orders(self, segment):
        out, page = [], 0
        while True:
            r = self.call("GET", "/v1/order/list", {"segment": segment, "page": page, "page_size": 100}).get("payload", {}).get("order_list", []) or []
            out += r
            if len(r) < 100: return out
            page += 1

    def positions(self, segment): return self.call("GET", "/v1/positions/user", {"segment": segment}).get("payload", {}).get("positions", []) or []

    def ltp(self, segment, keys):
        out = {}
        for i in range(0, len(keys), 50):
            out.update(self.call("GET", "/v1/live-data/ltp", {"segment": segment, "exchange_symbols": ",".join(keys[i:i + 50])}).get("payload", {}) or {})
        return out

    def cancel(self, order_id, segment): return self.call("POST", "/v1/order/cancel", body={"segment": segment, "groww_order_id": order_id})

    def place(self, **o): return self.call("POST", "/v1/order/create", body=o, tries=2)


# ---------------------------------------------------------------------------------------------------------------- charges and P&L
def est_charges(buy_val, sell_val, n_orders, day, brokerage):
    stt = (0.0010 if day < dt.date(2026, 4, 1) else 0.0015) * sell_val; exch = 0.0003503 * (buy_val + sell_val); sebi = 1e-6 * (buy_val + sell_val)
    stamp = 0.00003 * buy_val; bro = brokerage * n_orders
    return bro + stt + exch + sebi + stamp + 0.18 * (bro + exch + sebi)


def est_charges_mcx(buy_val, sell_val, n_orders, brokerage):
    """approximate costs on MCX futures: CTT 0.01% on sell value (commodity OPTIONS differ: 0.05% on premium, so this slightly understates them)"""
    ctt = 0.0001 * sell_val; exch = 0.000021 * (buy_val + sell_val); sebi = 1e-6 * (buy_val + sell_val); stamp = 0.00002 * buy_val; bro = brokerage * n_orders
    return bro + ctt + exch + sebi + stamp + 0.18 * (bro + exch + sebi)


def compute_pnl(orders, ltp, day, brokerage, include_charges=True):
    """Average-cost P&L from today's fills. Returns (net, gross, charges, per_symbol)."""
    fills = [o for o in orders if (o.get("filled_quantity") or 0) > 0 and str(o.get("order_status", "")).upper() not in ("REJECTED", "FAILED")]
    fills.sort(key=lambda o: str(o.get("exchange_time") or o.get("created_at") or ""))
    sym = {}; buy_val = sell_val = mbuy = msell = 0.0
    for o in fills:
        s = sym.setdefault((o["exchange"], o["trading_symbol"]), dict(qty=0, avg=0.0, realised=0.0, product=o.get("product"), segment=o.get("segment"), orders=0))
        q, px = int(o["filled_quantity"]), float(o["average_fill_price"]); sgn = 1 if str(o["transaction_type"]).upper() == "BUY" else -1; s["orders"] += 1
        if o.get("exchange") == "MCX": mbuy += px * q if sgn > 0 else 0; msell += px * q if sgn < 0 else 0
        else: buy_val += px * q if sgn > 0 else 0; sell_val += px * q if sgn < 0 else 0
        while q > 0:
            if s["qty"] == 0 or (s["qty"] > 0) == (sgn > 0):                       # opening / adding
                s["avg"] = (s["avg"] * abs(s["qty"]) + px * q) / (abs(s["qty"]) + q); s["qty"] += sgn * q; q = 0
            else:                                                                  # closing
                c = min(q, abs(s["qty"])); s["realised"] += (px - s["avg"]) * c * (1 if s["qty"] > 0 else -1); s["qty"] += sgn * c; q -= c
                if s["qty"] == 0: s["avg"] = 0.0
    gross = 0.0
    for (ex, ts), s in sym.items():
        p = ltp.get(f"{ex}_{ts}"); s["ltp"] = p
        s["unreal"] = (p - s["avg"]) * s["qty"] if (s["qty"] and p is not None) else 0.0
        gross += s["realised"] + s["unreal"]
    n_mcx = sum(s["orders"] for k, s in sym.items() if k[0] == "MCX"); n_oth = sum(s["orders"] for k, s in sym.items() if k[0] != "MCX")
    ch = ((est_charges(buy_val, sell_val, n_oth, day, brokerage) if n_oth else 0.0) + (est_charges_mcx(mbuy, msell, n_mcx, brokerage) if n_mcx else 0.0)) if include_charges and fills else 0.0
    return gross - ch, gross, ch, sym


def positions_gross(positions, ltp):
    """second opinion on today's gross P&L straight from Groww's own position records (today's credit/debit quantities and prices), independent of the order-list rebuild. Returns None if Groww gave no usable fields."""
    tot, used = 0.0, False
    for p in positions:
        cq, dq = p.get("credit_quantity"), p.get("debit_quantity")
        if cq is None or dq is None: continue
        cq, dq = int(cq or 0), int(dq or 0)
        if not (cq or dq): continue
        cp, dp = float(p.get("credit_price") or 0), float(p.get("debit_price") or 0); net = cq - dq; px = ltp.get(f"{p.get('exchange') or 'NSE'}_{p['trading_symbol']}")
        if net and px is None: continue                      # an open leg with no price: cannot value it here (the main estimate warns about it)
        tot += dq * dp - cq * cp + net * (px or 0); used = True
    return tot if used else None


# ---------------------------------------------------------------------------------------------------------------- the guard
class Guard:
    def __init__(self, cfg, api, live=False, now_fn=None, alert_fn=None, cfg_path=None):
        self.c, self.api, self.live, self.cfg_path = cfg, api, live, cfg_path
        self.now_fn = now_fn or (lambda: dt.datetime.now(IST)); self.alert_fn = alert_fn
        os.makedirs(cfg["state_dir"], exist_ok=True)
        self.state_file = os.path.join(cfg["state_dir"], "state.json" if live else "state.dry.json")
        self.ledger_file = os.path.join(cfg["state_dir"], "ledger.csv"); self.log_file = os.path.join(cfg["state_dir"], "guard.log")
        self.state = json.load(open(self.state_file)) if os.path.exists(self.state_file) else {}
        self.warned = set(); self.seq = 0; self.fail_since = None; self.last_ltp = {}; self.tamper_alerted = set(); self.unsupported = set(self.c.get("order_unsupported_segments") or []); self.stuck_alert_at = None

    # ---- plumbing
    def log(self, msg, level="INFO"):
        line = f"{self.now_fn():%Y-%m-%d %H:%M:%S} [{level}] {msg}"; print(line, flush=True)
        with open(self.log_file, "a") as f: f.write(line + "\n")

    def alert(self, msg, level="WARN"):
        self.log(msg, level)
        if self.alert_fn: return self.alert_fn(msg)
        tok, chat = os.environ.get("TELEGRAM_BOT_TOKEN"), os.environ.get("TELEGRAM_CHAT_ID")
        if tok and chat:
            try: urllib.request.urlopen(f"https://api.telegram.org/bot{tok}/sendMessage?" + urllib.parse.urlencode({"chat_id": chat, "text": "RISK GUARD: " + msg}), timeout=10).read()
            except Exception as e: self.log(f"telegram failed: {e}", "ERROR")

    def save(self):
        json.dump(self.state, open(self.state_file, "w"), indent=1)

    def ledger(self):
        if not os.path.exists(self.ledger_file): return {}
        return {r["date"]: float(r["net_pnl"]) for r in csv.DictReader(open(self.ledger_file))}

    def write_ledger(self, day, pnl):
        L = self.ledger(); L[str(day)] = round(pnl, 2)         # `day` may be a date or a 'YYYY-MM-00' seed key
        with open(self.ledger_file, "w", newline="") as f:
            w = csv.writer(f); w.writerow(["date", "net_pnl"]); [w.writerow([k, v]) for k, v in sorted(L.items())]


    # ---- the bell: limits are committed before 09:15 and frozen after it
    def seal(self, d):
        key = (os.environ.get("RISK_GUARD_SEAL") or os.environ.get("GROWW_SECRET") or "risk-guard").encode()
        return hmac.new(key, json.dumps({k: d[k] for k in sorted(d) if k != "seal"}, sort_keys=True).encode(), hashlib.sha256).hexdigest()

    def commit_path(self, day):
        return os.path.join(self.c["state_dir"], f"{'' if self.live else 'dry_'}commit_{day}.json")

    def read_commit(self, day):
        f = self.commit_path(day)
        if not os.path.exists(f): return None
        try: d = json.load(open(f))
        except ValueError: d = None
        if not d or not hmac.compare_digest(d.get("seal", ""), self.seal(d)):
            if f not in self.tamper_alerted: self.tamper_alerted.add(f); self.alert(f"Commit file {os.path.basename(f)} was edited or is corrupt - ignoring it and using the previous day's committed limits.", "CRIT")
            return None
        return d

    def last_commit_before(self, day):
        pre = "" if self.live else "dry_"
        days = sorted(fn[len(pre) + 7:-5] for fn in os.listdir(self.c["state_dir"]) if fn.startswith(pre + "commit_") and fn.endswith(".json") and (self.live or fn.startswith("dry_")) and (self.live is False or not fn.startswith("dry_")))
        for d in reversed([x for x in days if x < str(day)]):
            c = self.read_commit(d)
            if c: return c
        return None

    def config_wants(self):
        c = load_config(self.cfg_path) if self.cfg_path else self.c
        return {k: c[k] for k in FROZEN_KEYS}

    def effective_pre_bell(self, day):
        """what the config asks for, with loosening optionally delayed `loosen_delay_days` trading days; tightening is immediate."""
        want, prev = self.config_wants(), self.last_commit_before(day)
        if not prev: return want
        eff = {k: prev[k] for k in FROZEN_KEYS}; pend = self.state.setdefault("pending", {}); delay = int(self.c.get("loosen_delay_days", 0))
        for k in ("daily_cap", "monthly_cap", "trip_buffer_pct", "warn_pcts"):
            if k == "warn_pcts": eff[k] = want[k]; continue
            looser = want[k] > prev[k] if k != "trip_buffer_pct" else want[k] < prev[k]
            if not looser: eff[k] = want[k]; pend.pop(k, None); continue
            if delay <= 0: eff[k] = want[k]; continue
            p = pend.get(k)
            if not p or p["value"] != want[k]: pend[k] = p = dict(value=want[k], first_seen=str(day))
            waited = sum(1 for i in range((day - dt.date.fromisoformat(p["first_seen"])).days) if (dt.date.fromisoformat(p["first_seen"]) + dt.timedelta(days=i + 1)).weekday() < 5)
            if waited >= delay: eff[k] = want[k]
            elif f"pend_{k}_{day}" not in self.tamper_alerted:
                self.tamper_alerted.add(f"pend_{k}_{day}"); self.log(f"{k} raised to {want[k]} in the config: takes effect after {delay} trading day(s) (first seen {p['first_seen']}); today stays {prev[k]}", "WARN")
        return eff

    def write_commit(self, day, vals, frozen, note=""):
        d = dict(day=str(day), frozen=frozen, note=note, committed_at=f"{self.now_fn():%H:%M:%S}", config_sha=self.config_sha(), **{k: vals[k] for k in FROZEN_KEYS}); d["seal"] = self.seal(d)
        json.dump(d, open(self.commit_path(day), "w"), indent=1); return d

    def config_sha(self):
        return hashlib.sha256(open(self.cfg_path, "rb").read()).hexdigest()[:16] if self.cfg_path and os.path.exists(self.cfg_path) else "none"

    def apply(self, vals): self.c.update({k: vals[k] for k in FROZEN_KEYS})

    def ensure_commit(self, now):
        day = now.date()
        if now.weekday() >= 5: return
        o = [int(x) for x in self.c["market_open"].split(":")]; pre_bell = now.time() < dt.time(o[0], o[1]); com = self.read_commit(day)
        if pre_bell:
            eff = self.effective_pre_bell(day)
            if not com or any(com[k] != eff[k] for k in FROZEN_KEYS): com = self.write_commit(day, eff, False, "pre-bell"); self.log(f"limits for {day} (editable until {self.c['market_open']}): daily Rs{eff['daily_cap']:,.0f}, monthly Rs{eff['monthly_cap']:,.0f}, buffer {eff['trip_buffer_pct']}%"); self.save()
        else:
            if not com:                                                               # started after the bell with no valid commit: never trust the config file
                prev = self.last_commit_before(day); vals = {k: prev[k] for k in FROZEN_KEYS} if prev else self.config_wants()
                com = self.write_commit(day, vals, True, "late start: previous day's limits" if prev else "first run: config at start")
                self.alert(f"Started after the bell with no commit for today: using {'the previous committed limits' if prev else 'the config as found (first run)'} - Rs{vals['daily_cap']:,.0f} daily, Rs{vals['monthly_cap']:,.0f} monthly. Config edits are ignored today.", "WARN")
            elif not com.get("frozen"):
                com = self.write_commit(day, com, True, com.get("note", "") + " | frozen at the bell"); self.alert(f"BELL {self.c['market_open']}: limits frozen for the day - daily Rs{com['daily_cap']:,.0f}, monthly Rs{com['monthly_cap']:,.0f}. Editing the config will not change them until tomorrow's pre-market.", "INFO")
            if self.config_sha() != com["config_sha"] and f"cfg_{day}" not in self.tamper_alerted:
                self.tamper_alerted.add(f"cfg_{day}"); self.alert(f"Config file was edited after the bell: IGNORED. Today's limits stay daily Rs{com['daily_cap']:,.0f}, monthly Rs{com['monthly_cap']:,.0f}.", "WARN")
        self.apply(com)

    # ---- limits
    def limits(self, day, buffer_pct=None):
        L = self.ledger(); mtd = sum(v for k, v in L.items() if k[:7] == f"{day:%Y-%m}" and k != str(day))
        month_left = self.c["monthly_cap"] - max(0.0, -mtd)
        eff = max(0.0, min(self.c["daily_cap"], month_left)); reason = "month" if month_left < self.c["daily_cap"] else "day"
        return dict(mtd=mtd, month_left=month_left, effective=eff, trip_level=eff * (1 - max(self.c["trip_buffer_pct"], buffer_pct or 0) / 100), reason=reason)

    def roll_state(self, day):
        if self.state.get("day") != str(day):
            self.state.update(day=str(day), day_locked=False, lock_reason=None, tripped_at=None, closing=dict(per={}, total=0, gaveup={})); self.warned = set()
        if self.state.get("month") != f"{day:%Y-%m}": self.state.update(month=f"{day:%Y-%m}", month_locked=False)
        if self.state.get("month_locked") and not self.state.get("day_locked"): self.state.update(day_locked=True, lock_reason="month")

    # ---- data
    def snapshot(self, day):
        """read every segment at the same time (wall time = the slowest segment, not the sum); an idle segment the bot cannot trade anyway (commodities) is re-read only every idle_segment_seconds"""
        orders, positions = [], []; self.skipped = []; now = self.now_fn(); idle = getattr(self, "seg_idle", None)
        if idle is None: idle = self.seg_idle = {}

        def fetch(seg):
            try: return seg, [dict(o, segment=o.get("segment") or seg) for o in self.api.orders(seg)], [dict(p, segment=seg) for p in self.api.positions(seg)], None
            except RuntimeError as e: return seg, [], [], e
        todo = [seg for seg in self.c["segments"] if not (seg in self.unsupported and seg in idle and (now - idle[seg]).total_seconds() < self.c["idle_segment_seconds"])]
        with concurrent.futures.ThreadPoolExecutor(max_workers=max(1, len(todo))) as pool: results = list(pool.map(fetch, todo))
        for seg, so, sp, e in results:
            if e is not None:
                if seg in self.unsupported and "IP_BLOCKED" not in str(e):        # a segment the bot cannot trade anyway (commodities) must never blind it for equity / F&O
                    self.skipped.append(seg)
                    if f"readfail_{seg}" not in self.tamper_alerted: self.tamper_alerted.add(f"readfail_{seg}"); self.log(f"could not read the {seg} segment ({e}): skipping it, other segments still protected", "WARN")
                    continue
                raise e
            self.tamper_alerted.discard(f"readfail_{seg}"); orders += so; positions += sp
            if seg in self.unsupported and not so and not sp: idle[seg] = now
            else: idle.pop(seg, None)
        keys = {}
        for o in orders:
            if (o.get("filled_quantity") or 0) > 0: keys.setdefault(o.get("segment"), set()).add(f"{o['exchange']}_{o['trading_symbol']}")
        for p in positions:
            if p.get("quantity"): keys.setdefault(p["segment"], set()).add(f"{p['exchange']}_{p['trading_symbol']}")      # closed / expired contracts need no price
        ltp = dict(self.last_ltp)

        def prices(item):
            seg, ks = item
            try: return seg, ks, self.api.ltp(seg, sorted(ks)), None
            except RuntimeError as e: return seg, ks, {}, e
        if keys:
            with concurrent.futures.ThreadPoolExecutor(max_workers=len(keys)) as pool: got_all = list(pool.map(prices, keys.items()))
            for seg, ks, got_px, e in got_all:
                if e is None: ltp.update(got_px); continue
                got = 0
                for k in sorted(ks):                                      # one bad symbol must not cost us every other price
                    try: ltp.update(self.api.ltp(seg, [k])); got += 1
                    except RuntimeError: pass
                if got < len(ks) and f"ltpfail_{seg}" not in self.tamper_alerted: self.tamper_alerted.add(f"ltpfail_{seg}"); self.log(f"LTP fetch problem ({seg}): {e}; {got} of {len(ks)} prices obtained one by one", "WARN")
                if got == len(ks): self.tamper_alerted.discard(f"ltpfail_{seg}")
        self.last_ltp = ltp
        return orders, positions, ltp

    @staticmethod
    def exposure(orders, positions, sym):
        """open quantity per (exchange, symbol): from today's fills, plus carried-over positions that have no fills today."""
        exp = {}
        for k, s in sym.items():
            if s["qty"]: exp[k] = dict(qty=s["qty"], product=s["product"], segment=s["segment"])
        for p in positions:                                   # Groww's own net quantity (positive = long) is the truth; credit = BUY side, debit = SELL side
            k = (p.get("exchange") or "NSE", p["trading_symbol"]); q = p.get("quantity")
            if q is None: q = (p.get("carry_forward_credit_quantity") or 0) - (p.get("carry_forward_debit_quantity") or 0) if k not in sym else None
            if q is None: continue
            if q: exp[k] = dict(qty=q, product=p.get("product") or exp.get(k, {}).get("product"), segment=p.get("segment") or exp.get(k, {}).get("segment") or "FNO")
            else: exp.pop(k, None)
        grp = {}
        for k, v in exp.items(): grp.setdefault((k[1], v["segment"], v["product"]), []).append(k)
        for ks in grp.values():                               # the same share held long on one exchange and short on the other (8 Dec: bought BSE, sold NSE) is flat overall: never trade it back
            if len(ks) < 2: continue
            net = sum(exp[k]["qty"] for k in ks); keep = max(ks, key=lambda k: abs(exp[k]["qty"])); e = dict(exp[keep])
            for k in ks: exp.pop(k)
            if net: e["qty"] = net; exp[keep] = e
        return exp

    # ---- actions
    def cancel_open_orders(self, orders):
        n = 0
        for o in orders:
            if str(o.get("order_status", "")).upper() in OPEN_STATUS and (o.get("remaining_quantity") or o.get("quantity") or 0) > 0:
                n += 1
                if not self.live: self.log(f"[dry] would CANCEL {o['trading_symbol']} {o['transaction_type']} {o['quantity']} ({o['order_status']}) id={o['groww_order_id']}"); continue
                try: self.api.cancel(o["groww_order_id"], o["segment"]); self.log(f"cancelled {o['trading_symbol']} id={o['groww_order_id']}")
                except RuntimeError as e: self.log(f"cancel failed {o['groww_order_id']}: {e}", "ERROR")
        return n

    def _send_close(self, ex, ts, e, side, q, ref, ltp, rounds_left):
        body = dict(trading_symbol=ts, quantity=q, validity="DAY", exchange=ex, segment=e["segment"], product=e["product"] or "NRML", order_type="MARKET", transaction_type=side, order_reference_id=ref)
        if not self.live: self.log(f"[dry] would {side} {q} {ts} MARKET to flatten"); return None
        try:
            r = self.api.place(**body); pl = r.get("payload", {}); self.log(f"SQUARE-OFF {side} {q} {ts}: {pl.get('order_status')} {pl.get('remark', '')}")
            return (str(pl.get("order_status") or "").upper(), str(pl.get("remark") or ""))
        except RuntimeError as err:
            self.log(f"market order rejected for {ts}: {err}", "ERROR")
            if "not supported for" in str(err).lower() and "segment" in str(err).lower(): self.unsupported.add(e["segment"]); self.log(f"Groww does not accept orders for segment {e['segment']}: the guard will stop trying and warn you instead", "CRIT"); return None
            p = ltp.get(f"{ex}_{ts}")
            if self.c["use_limit_fallback"] and p:
                px = round(round(p * (1.05 if side == "BUY" else 0.95) / 0.05) * 0.05, 2) or 0.05
                try: self.api.place(**dict(body, order_type="LIMIT", price=px, order_reference_id=ref[:17] + "L" + str(rounds_left)))
                except RuntimeError as e2: self.log(f"limit fallback failed for {ts}: {e2}", "ERROR")

    def square_off(self, exp, ltp, rounds_left):
        """all closing orders of a wave go out at the same moment. Wave 1 buys back every short (margin is released only after that); wave 2 sells the longs."""
        jobs = []; cl = self.state.setdefault("closing", dict(per={}, total=0, gaveup={}))
        for (ex, ts), e in sorted(exp.items(), key=lambda kv: kv[1]["qty"]):
            key = f"{ex}:{ts}"
            if key in cl["gaveup"]: continue
            if cl["per"].get(key, 0) >= self.c["max_close_attempts"] or cl["total"] >= self.c["max_close_orders_day"]:
                self.give_up(key, e, f"{cl['per'].get(key, 0)} closing orders did not flatten it" if cl["total"] < self.c["max_close_orders_day"] else f"the guard already sent {cl['total']} closing orders today"); continue
            cl["per"][key] = cl["per"].get(key, 0) + 1; cl["total"] += 1
            self.seq += 1; side = "BUY" if e["qty"] < 0 else "SELL"
            jobs.append((side, ex, ts, e, abs(int(e["qty"])), f"{self.c['order_prefix']}{int(time.time())}x{self.seq}"[:20], key))
        self.save()
        for side in ("BUY", "SELL"):
            wave = [j for j in jobs if j[0] == side]
            if not wave: continue
            with concurrent.futures.ThreadPoolExecutor(max_workers=max(1, min(len(wave), self.c["order_workers"]))) as pool:
                res = list(pool.map(lambda j: self._send_close(j[1], j[2], j[3], j[0], j[4], j[5], ltp, rounds_left), wave))
            for j, r in zip(wave, res):
                if r and r[0] == "FAILED" and re.search(r"enough shares|insufficient|no (shares|holdings?)|short sell", r[1], re.I): self.give_up(j[6], j[3], f"Groww refused the {j[0]}: {r[1]}")

    def give_up(self, key, e, why):
        """a position the guard cannot close must never become an endless order loop: stop sending orders for it and tell the user"""
        cl = self.state.setdefault("closing", dict(per={}, total=0, gaveup={}))
        if key in cl["gaveup"]: return
        cl["gaveup"][key] = dict(qty=e["qty"], why=why); self.save()
        self.alert(f"STOPPED closing {key} ({e['qty']:+d}): {why}. The guard will NOT send more orders for it today. Close it by hand in the Groww app.", "CRIT")

    def trip(self, day, net, lim):
        self.state.update(day_locked=True, lock_reason=lim["reason"], tripped_at=f"{self.now_fn():%H:%M:%S}", tripped_pnl=round(net, 2))
        if lim["reason"] == "month": self.state["month_locked"] = True          # the month's allowance is used up: stay locked until the 1st
        self.save()
        self.alert(f"{'MONTHLY' if lim['reason'] == 'month' else 'DAILY'} LOSS LIMIT HIT: today Rs{net:,.0f} (limit Rs{lim['effective']:,.0f}, month-to-date before today Rs{lim['mtd']:,.0f}). "
                   f"{'Squaring off' if self.live else 'DRY RUN - would square off'} everything and locking trading for the {'rest of the month' if self.state.get('month_locked') else 'day'}.", "CRIT")

    def stuck_positions(self, positions, orders, sym):
        """open positions in segments where Groww's API does not accept orders (commodities): the guard can see them but cannot close them"""
        gv = self.state.get("closing", {}).get("gaveup", {}); return {f"{k[1]}": v["qty"] for k, v in self.exposure(orders, positions, sym).items() if v["segment"] in self.unsupported or f"{k[0]}:{k[1]}" in gv}

    def split_stuck(self, exp):
        gv = self.state.get("closing", {}).get("gaveup", {}); gone = lambda k: f"{k[0]}:{k[1]}" in gv
        ok = {k: v for k, v in exp.items() if v["segment"] not in self.unsupported and not gone(k)}; stuck = {k: v for k, v in exp.items() if v["segment"] in self.unsupported}
        if stuck:
            now = self.now_fn()
            if self.stuck_alert_at is None or (now - self.stuck_alert_at).total_seconds() > 600:
                self.stuck_alert_at = now
                self.alert("Open position(s) the bot CANNOT close because Groww does not accept API orders for that segment: " + ", ".join(f"{k[1]} {v['qty']:+d}" for k, v in stuck.items()) + ". Close them manually in the Groww app.", "CRIT")
        return ok

    def enforce(self, orders, positions, ltp, sym):
        n = self.cancel_open_orders(orders)
        exp = self.exposure(orders, positions, sym); exp = self.split_stuck(exp)
        if exp:
            found = ", ".join("%s %+d" % (k[1], v["qty"]) for k, v in exp.items())
            self.log("locked: exposure found %s -> flattening" % found, "WARN")
            for rnd in range(self.c["max_squareoff_rounds"], 0, -1):
                self.square_off(exp, ltp, rnd)
                if not self.live: break
                time.sleep(1.0)
                orders, positions, ltp = self.snapshot(self.now_fn().date())
                *_, sym = compute_pnl(orders, ltp, self.now_fn().date(), self.c["brokerage_per_order"], False)
                exp = self.split_stuck(self.exposure(orders, positions, sym))
                if not exp: self.alert("Account is flat after square-off.", "INFO"); break
            else: self.alert(f"STILL NOT FLAT after {self.c['max_squareoff_rounds']} rounds: {exp}. Close manually NOW.", "CRIT")
        return n, exp

    # ---- one monitoring cycle
    def cycle(self):
        now = self.now_fn(); day = now.date(); self.roll_state(day); self.ensure_commit(now)
        try: orders, positions, ltp = self.snapshot(day); self.fail_since = None; self.health(True); self.check_orders(now, 120)
        except RuntimeError as e:
            self.health(False, e); self.fail_since = self.fail_since or now; self.log(f"cannot read account: {e}", "ERROR")
            if (now - self.fail_since).total_seconds() > 60 and "alerted_fail" not in self.state.get("_t", {}):
                self.alert(f"GUARD BLIND for {int((now - self.fail_since).total_seconds())}s - cannot read Groww ({e}). Positions are NOT being protected.", "CRIT"); self.state.setdefault("_t", {})["alerted_fail"] = 1
            return None
        self.state.pop("_t", None)
        net, gross, ch, sym = compute_pnl(orders, ltp, day, self.c["brokerage_per_order"], self.c["include_charges"])
        for k, v in sym.items():
            if v["qty"] and v.get("ltp") is None: self.log(f"no live price for open position {k[1]}: P&L may be understated", "WARN")
        net_main = net; gross2 = positions_gross(positions, ltp) if self.c["positions_check"] else None
        if gross2 is not None:
            net2 = gross2 - ch
            if net2 < net:
                if net - net2 > 0.05 * max(1.0, self.c["daily_cap"]) and f"diverge_{day}" not in self.tamper_alerted: self.tamper_alerted.add(f"diverge_{day}"); self.log(f"Groww's position records show a worse P&L (Rs{net2:,.0f}) than the order rebuild (Rs{net:,.0f}): using the worse one", "WARN")
                net = net2
        short_prem = sum(abs(v["qty"]) * v["ltp"] for v in sym.values() if v["qty"] < 0 and v.get("ltp")); big = short_prem >= self.c["capital"] * self.c["big_exposure_pct"] / 100
        lim = self.limits(day, self.c["big_exposure_buffer_pct"] if big else None); status = dict(ts=f"{now:%Y-%m-%d %H:%M:%S}", net_pnl=round(net, 2), net_pnl_orders=round(net_main, 2), short_premium=round(short_prem), big_exposure=big, gross=round(gross, 2), charges=round(ch, 2), locked=self.state.get("day_locked", False),
                                              lock_reason=self.state.get("lock_reason"), effective_limit=lim["effective"], trip_level=round(lim["trip_level"], 2), month_to_date_before_today=round(lim["mtd"], 2),
                                              open_symbols={f"{k[1]}": v["qty"] for k, v in sym.items() if v["qty"]}, unprotected=self.stuck_positions(positions, orders, sym), skipped_segments=list(getattr(self, 'skipped', [])))
        json.dump(status, open(os.path.join(self.c["state_dir"], "status.json"), "w"), indent=1)
        if not self.state.get("day_locked"):
            if lim["effective"] <= 0 or -net >= lim["trip_level"]:
                self.trip(day, net, lim); self.enforce(orders, positions, ltp, sym)
            else:
                for w in self.c["warn_pcts"]:
                    if -net >= lim["effective"] * w / 100 and w not in self.warned:
                        self.warned.add(w); self.alert(f"Loss warning: today Rs{net:,.0f} = {w}% of the Rs{lim['effective']:,.0f} limit.", "WARN")
        else: self.enforce(orders, positions, ltp, sym)
        return status

    # ---- loop
    def in_hours(self, now):
        close = self.c["commodity_close"] if "COMMODITY" in self.c["segments"] else self.c["market_close"]      # MCX trades into the late evening
        o, c = [int(x) for x in self.c["market_open"].split(":")], [int(x) for x in close.split(":")]
        return now.weekday() < 5 and dt.time(o[0], o[1]) <= now.time() <= dt.time(c[0], c[1])

    def eod(self, now):
        e = [int(x) for x in (self.c["commodity_eod"] if "COMMODITY" in self.c["segments"] else self.c["eod_record"]).split(":")]
        day = now.date()
        if now.weekday() < 5 and now.time() >= dt.time(e[0], e[1]) and self.state.get("ledger_day") != str(day):
            try:
                orders, positions, ltp = self.snapshot(day); net, *_ = compute_pnl(orders, ltp, day, self.c["brokerage_per_order"], self.c["include_charges"])
                if orders: self.write_ledger(day, net); self.log(f"EOD ledger: {day} net Rs{net:,.0f}")
                self.state["ledger_day"] = str(day); self.save()
            except RuntimeError as e: self.log(f"EOD record failed: {e}", "ERROR")

    def check_orders(self, now, every):
        if getattr(self, "_gate_at", None) is not None and (now - self._gate_at).total_seconds() < every: return
        self._gate_at = now; ok, msg = self.api.order_gate(); self._gate_ok = ok
        if not ok and "gate_alert" not in self.tamper_alerted: self.tamper_alerted.add("gate_alert"); self.alert("ORDER ACCESS BLOCKED: " + msg + " The guard CANNOT close positions. Fix the Groww IP whitelist now.", "CRIT")
        if ok: self.tamper_alerted.discard("gate_alert")
        self.health(getattr(self, "_login_ok", True), getattr(self, "_login_err", ""))

    def health(self, ok, err=""):
        """heartbeat for the phone page: is the guard alive and can it read Groww?"""
        f = os.path.join(self.c["state_dir"], "health.json" if self.live else "health.dry.json"); h = {}
        try: h = json.load(open(f))
        except Exception: pass
        now = self.now_fn(); self._login_ok, self._login_err = ok, err; h.update(orders_ok=getattr(self, "_gate_ok", None), ts=f"{now:%Y-%m-%d %H:%M:%S}", login_ok=bool(ok), error=("" if ok else str(err)[:160]), in_hours=self.in_hours(now), live=self.live)
        if ok: h["last_ok"] = h["ts"]
        try: json.dump(h, open(f, "w"))
        except Exception: pass

    def probe(self, now):
        """outside market hours: prove every few minutes that the login still works"""
        if (getattr(self, "_probed", None) is not None) and (now - self._probed).total_seconds() < 300: return
        self._probed = now
        try: self.api.positions(self.c["segments"][0]); self.health(True); self.check_orders(now, 300)
        except Exception as e: self.health(False, e)

    def run(self):
        self.log(f"guard started: {'LIVE' if self.live else 'DRY RUN'} daily cap Rs{self.c['daily_cap']:,.0f}, monthly cap Rs{self.c['monthly_cap']:,.0f}, trip buffer {self.c['trip_buffer_pct']}%")
        while True:
            now = self.now_fn()
            if self.in_hours(now):
                try: self.cycle()
                except Exception as e: self.log(f"cycle error: {e!r}", "ERROR")
                time.sleep(self.c["locked_poll_seconds"] if self.state.get("day_locked") else self.c["poll_seconds"])
            else:
                self.ensure_commit(now); self.eod(now); self.probe(now); time.sleep(20)


def ordercheck(api, sym, qty, ask=True, wait=2.0):
    """REAL order test with no real risk: a BUY LIMIT at half the current price (cannot fill), then cancel it. Proves create + cancel work from this server/IP."""
    key = "NSE_" + sym; r = api.ltp("FNO", [key]).get(key); px = r.get("ltp") if isinstance(r, dict) else r
    if not px or float(px) < 0.5: print("No usable price (or too cheap to test safely). Pick an option trading above Rs0.50."); return False
    price = round(int(float(px) * 0.5 / 0.05) * 0.05, 2)
    print(f"Will place: BUY {qty} {sym} LIMIT @ Rs{price} (market Rs{float(px):.2f}, so it cannot fill), then cancel it.")
    if ask and input("Type y to place the test order: ").strip().lower() != "y": print("cancelled by you"); return False
    ref = "RGCHK" + str(int(time.time()))[-8:]
    try: o = api.place(trading_symbol=sym, quantity=qty, price=price, validity="DAY", exchange="NSE", segment="FNO", product="NRML", order_type="LIMIT", transaction_type="BUY", order_reference_id=ref)
    except RuntimeError as e: print("ORDER FAILED:", str(e)[:300]); return False
    oid = (o.get("payload") or o).get("groww_order_id"); print("order accepted by Groww, id", oid)
    time.sleep(wait)
    def status():
        for x in api.orders("FNO"):
            if x.get("groww_order_id") == oid: return str(x.get("order_status", "")).upper(), x
        return "NOT LISTED", {}
    st, x = status(); print("status after placing:", st)
    if st in ("EXECUTED", "COMPLETED") or (x.get("filled_quantity") or 0) > 0: print("WARNING: the test order FILLED. You now hold", sym, "- close it manually."); return False
    try: api.cancel(oid, "FNO"); print("cancel sent")
    except RuntimeError as e: print("cancel call returned:", str(e)[:160])
    time.sleep(wait); st, _ = status(); print("final status:", st)
    ok = st in ("CANCELLED", "CANCELED"); print("RESULT:", "ORDER PLACE + CANCEL WORK from this server" if ok else "not confirmed - check the Orders tab in Groww and cancel manually"); return ok


# ---------------------------------------------------------------------------------------------------------------- read-only report
def check(cfg, api):
    day = dt.datetime.now(IST).date(); g = Guard(cfg, api, live=False)
    orders, positions, ltp = g.snapshot(day); net, gross, ch, sym = compute_pnl(orders, ltp, day, cfg["brokerage_per_order"], cfg["include_charges"]); lim = g.limits(day)
    print(f"Account check {day}: {len(orders)} orders today, {len(positions)} positions")
    print(f"  net P&L today Rs{net:,.0f} (gross {gross:,.0f}, est. charges {ch:,.0f})")
    print(f"  daily cap Rs{cfg['daily_cap']:,.0f}, monthly cap Rs{cfg['monthly_cap']:,.0f}, month-to-date before today Rs{lim['mtd']:,.0f}, effective limit today Rs{lim['effective']:,.0f}, trips at -Rs{lim['trip_level']:,.0f}")
    for k, s in sym.items(): print(f"  {k[1]:<28} open {s['qty']:+d} avg {s['avg']:.2f} ltp {s['ltp']} realised {s['realised']:.0f} unreal {s['unreal']:.0f}")
    print("Groww positions as returned (verify these match the open quantities above):")
    for p in positions: print("  ", {k: p.get(k) for k in ("trading_symbol", "quantity", "credit_quantity", "credit_price", "debit_quantity", "debit_price", "net_price", "realised_pnl", "product")})


def main():
    ap = argparse.ArgumentParser(); ap.add_argument("--config", default="config.json"); ap.add_argument("--live", action="store_true"); ap.add_argument("--yes", action="store_true", help="skip the LIVE confirmation prompt (for a service)"); ap.add_argument("--check", action="store_true"); ap.add_argument("--selftest", action="store_true")
    ap.add_argument("--ordercheck", metavar="SYMBOL", help="place a far-from-market BUY LIMIT for 1 lot of SYMBOL (e.g. NIFTY26D0826100CE) and cancel it: proves real orders work"); ap.add_argument("--qty", type=int, default=65); ap.add_argument("--preflight", action="store_true", help="exit 0 only if the token can be created and the account is readable (run from cron before 09:15 and alert on failure)")
    ap.add_argument("--seed-month", type=float, help="set this month's P&L so far (negative = loss) before today, e.g. --seed-month -12000")
    a = ap.parse_args()
    if a.selftest:
        sys.path.insert(0, os.path.dirname(os.path.abspath(__file__))); import selftest; sys.exit(selftest.main())
    cfg = load_config(a.config)
    api = Groww(cfg["base_url"], os.environ.get("GROWW_TOKEN"), os.environ.get("GROWW_KEY"), os.environ.get("GROWW_SECRET"), totp_secret=os.environ.get("GROWW_TOTP_SECRET"), token_file=os.path.join(cfg["state_dir"], "token.live.json" if a.live else "token.dry.json"))
    if a.seed_month is not None:
        g = Guard(cfg, api, live=a.live); today = dt.datetime.now(IST).date(); g.write_ledger(f"{today:%Y-%m}-00", a.seed_month)
        print(f"seeded {today:%Y-%m} month-to-date at Rs{a.seed_month:,.0f}"); return
    if a.preflight:
        try: api.mint(); api.positions("FNO"); print("PREFLIGHT OK: token created, account readable"); return
        except RuntimeError as e:
            Guard(cfg, api, cfg_path=a.config).alert(f"PREFLIGHT FAILED - the risk guard is NOT protecting your account today: {e}", "CRIT"); sys.exit(1)
    if a.ordercheck: sys.exit(0 if ordercheck(api, a.ordercheck, a.qty) else 1)
    if a.check: return check(cfg, api)
    if a.live and not a.yes and input("LIVE mode places real cancel/square-off orders on your Groww account. Type YES to continue: ").strip() != "YES": sys.exit("aborted")
    Guard(cfg, api, live=a.live, cfg_path=a.config).run()


if __name__ == "__main__":
    main()
