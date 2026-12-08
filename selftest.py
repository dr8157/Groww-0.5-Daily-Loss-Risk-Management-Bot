"""Scenario tests for groww_risk_guard against the local mock. Run:  python3 groww_risk_guard.py --selftest"""
import datetime as dt, os, shutil, sys, tempfile
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import groww_risk_guard as g, mock_groww as m

SYM, KEY = "NIFTY26DEC23000CE", "NSE_NIFTY26DEC23000CE"
IST = g.IST; FAILS = []


def check(name, cond, extra=""):
    print(("  PASS  " if cond else "  FAIL  ") + name + (f"   {extra}" if extra and not cond else "")); None if cond else FAILS.append(name)


def order(side, qty, typ="MARKET", price=0, trig=0, sym=SYM):
    return dict(trading_symbol=sym, quantity=qty, validity="DAY", exchange="NSE", segment="FNO", product="NRML", order_type=typ, transaction_type=side, price=price, trigger_price=trig, order_reference_id="USERORDER1")


def setup(live=True, now=None, ledger=None, reject_market=False):
    ex = m.Exchange(); ex.reject_market = reject_market; ex.ltp[KEY] = 100.0; srv = m.serve(ex)
    d = tempfile.mkdtemp(prefix="rg_"); cfg = g.load_config(None); cfg.update(state_dir=d, base_url=f"http://127.0.0.1:{srv.server_address[1]}", daily_cap=5000.0, monthly_cap=30000.0, segments=["FNO"])
    if ledger is not None: open(os.path.join(d, "ledger.csv"), "w").write("date,net_pnl\n" + "".join(f"{k},{v}\n" for k, v in ledger.items()))
    clock = {"t": now or dt.datetime(2026, 12, 3, 11, 0, tzinfo=IST)}; alerts = []
    api = g.Groww(cfg["base_url"], key="k", secret="s"); guard = g.Guard(cfg, api, live=live, now_fn=lambda: clock["t"], alert_fn=lambda msg: alerts.append(msg))
    return ex, guard, clock, alerts, srv, d


def move(ex, guard, px):
    ex.ltp[KEY] = px; return guard.cycle()


def s_daily():
    print("Scenario 1: daily Rs5,000 limit, short 130 qty, price runs against it, stop-loss order pending, then user re-enters")
    ex, G, clk, al, srv, d = setup()
    ex.place(order("SELL", 130)); ex.place(order("BUY", 130, "SL_M", trig=140))          # short @100 with a pending SL
    for px in (100, 110, 120, 128, 132): st = move(ex, G, px)
    check("no trip before the buffer level", not G.state.get("day_locked"), str(st))
    check("warned at 50% and 80%", any("50%" in a for a in al) and any("80%" in a for a in al), str(al))
    st = move(ex, G, 135)                                                                # loss = 35*130 = 4550 + charges > 4500 trip level
    check("trips at the limit", G.state.get("day_locked") is True)
    check("pending stop-loss order cancelled", any(c[0] == "cancel" for c in ex.calls))
    check("short bought back (account flat)", ex.net(SYM) == 0, f"net={ex.net(SYM)}")
    sq = [c[1] for c in ex.calls if c[0] == "create" and c[1]["order_reference_id"].startswith("RG")]
    check("square-off was a MARKET BUY of 130", len(sq) == 1 and sq[0]["transaction_type"] == "BUY" and sq[0]["quantity"] == 130 and sq[0]["order_type"] == "MARKET", str(sq))
    ex.place(order("SELL", 65)); ex.place(order("BUY", 65, "LIMIT", price=60))           # user sneaks a new short and a resting order
    move(ex, G, 135)
    check("new position squared off on the very next poll", ex.net(SYM) == 0, f"net={ex.net(SYM)}")
    check("new resting order cancelled", all(o["order_status"] != "OPEN" for o in ex.orders))
    loss = sum(((o["average_fill_price"] * o["filled_quantity"]) * (1 if o["transaction_type"] == "SELL" else -1)) for o in ex.orders)
    check("realised loss stays near the limit", -5400 < loss < -4300, f"loss={loss:.0f}")
    clk["t"] += dt.timedelta(days=1); ex.orders.clear(); st = move(ex, G, 135)        # Groww's order list is per day
    check("lock releases next trading day (day limit only)", not G.state.get("day_locked"))
    srv.shutdown(); shutil.rmtree(d)


# 7 Dec 2026: real fills from the day the Rs5,000 stop fired late (entry 14:00, guard exit 14:48)
REPLAY = {  # strike+type: (entry side qty, entry price, exit price at 14:48)
    "NIFTY26D0825900CE": (-130, 35.45, 53.7), "NIFTY26D0825900PE": (-130, 174.25, 142.4), "NIFTY26D0825650CE": (-130, 156.5, 206.15), "NIFTY26D0825650PE": (-130, 45.55, 34.2),
    "NIFTY26D0825850CE": (-130, 50.05, 80.55), "NIFTY26D0825850PE": (-130, 138.75, 108.35), "NIFTY26D0825700CE": (-130, 122.5, 170.8), "NIFTY26D0825700PE": (-130, 61.6, 46.58),
    "NIFTY26D0825750CE": (-65, 93.0, 137.6), "NIFTY26D0825750PE": (-65, 82.05, 61.1), "NIFTY26D0825800CE": (-65, 69.25, 107.65), "NIFTY26D0825800PE": (-65, 107.95, 80.4),
    "NIFTY26D0825400PE": (650, 9.55, 8.1), "NIFTY26D0826100CE": (650, 8.5, 14.85)}


def s_replay(big_buffer=True):
    print("Scenario: replay of 7 Dec 2026 (12 short strikes plus 2 long wings, price walks from the 14:00 entry to the 14:48 exit prices)")
    ex, G, clk, al, srv, d = setup(); G.c["segments"] = ["FNO"]; G.c["capital"] = 1_000_000.0
    if not big_buffer: G.c["big_exposure_pct"] = 10_000.0
    for sym, (q, ent, ext) in REPLAY.items(): ex.ltp["NSE_" + sym] = ent; ex.place(order("BUY" if q > 0 else "SELL", abs(q), sym=sym))
    tripped_at = None
    for i in range(0, 11):
        f = i / 10
        for sym, (q, ent, ext) in REPLAY.items(): ex.ltp["NSE_" + sym] = ent + (ext - ent) * f
        st = G.cycle()
        if G.state.get("day_locked") and tripped_at is None: tripped_at = f; break
    gross = sum((o["average_fill_price"] * o["filled_quantity"]) * (1 if o["transaction_type"] == "SELL" else -1) for o in ex.orders)
    held = sum(abs(ex.net(s)) for s in REPLAY)
    print(f"  tripped at {tripped_at} of the move, realised gross {gross:,.0f}")
    check("guard trips during the walk", tripped_at is not None)
    check("account is completely flat after the square-off", held == 0, f"left={held}")
    sq = [c[1]["transaction_type"] for c in ex.calls if c[0] == "create" and c[1]["order_reference_id"].startswith("RG")]
    check("all 14 legs closed, shorts bought back before wings are sold", len(sq) == 14 and sq == ["BUY"] * 12 + ["SELL"] * 2, str(sq))
    if big_buffer: check("big short book trips early: loss at the exit stays under the Rs5,000 limit (the real day lost 6,647 gross)", gross > -5000, f"gross={gross:.0f}")
    srv.shutdown(); shutil.rmtree(d)
    return gross


def s_positions_source():
    print("Scenario: Groww's own position records give a worse P&L than the order rebuild -> the worse one is used")
    ex, G, clk, al, srv, d = setup(); ex.place(order("SELL", 130)); G.cycle()
    real = ex.orders[0]["average_fill_price"]; orig = ex.positions
    ex.positions = lambda: [dict(p, debit_price=real - 20) for p in orig()]              # Groww books the short 20 lower than our order list says
    st = move(ex, G, 100.0)
    check("status shows the worse position-record P&L", st["net_pnl"] < st["net_pnl_orders"] - 2000, str(st))
    srv.shutdown(); shutil.rmtree(d)


def s_monthly():
    print("Scenario 2: month already -Rs27,000, so today's limit shrinks to Rs3,000 and the month locks")
    ex, G, clk, al, srv, d = setup(ledger={"2026-12-00": -27000.0})
    lim = G.limits(clk["t"].date()); check("effective limit = 3,000 (month remaining)", abs(lim["effective"] - 3000) < 1 and lim["reason"] == "month", str(lim))
    ex.place(order("SELL", 130))
    for px in (105, 112, 118): move(ex, G, px)
    move(ex, G, 121)                                                                       # 21*130 = 2730 + charges > 2700
    check("monthly-limit trip", G.state.get("day_locked") and G.state.get("lock_reason") == "month" and G.state.get("month_locked"), str(G.state))
    check("flat after trip", ex.net(SYM) == 0)
    clk["t"] += dt.timedelta(days=1); ex.place(order("SELL", 65)); move(ex, G, 121)
    check("next day still locked for the month and new trade flattened", G.state.get("day_locked") and ex.net(SYM) == 0)
    clk["t"] = dt.datetime(2027, 1, 4, 10, 0, tzinfo=IST); move(ex, G, 121)
    check("unlocks in the new month", not G.state.get("day_locked") and not G.state.get("month_locked"))
    srv.shutdown(); shutil.rmtree(d)


def s_dry():
    print("Scenario 3: dry run never touches the account")
    ex, G, clk, al, srv, d = setup(live=False)
    ex.place(order("SELL", 130)); n0 = len(ex.calls); move(ex, G, 140)
    check("breach detected and logged", G.state.get("day_locked") and any("DRY RUN" in a for a in al))
    check("no orders sent", len(ex.calls) == n0 and ex.net(SYM) == -130)
    check("dry state kept separate from live state", os.path.exists(os.path.join(d, "state.dry.json")) and not os.path.exists(os.path.join(d, "state.json")))
    srv.shutdown(); shutil.rmtree(d)


def s_token():
    print("Scenario 4: token expires mid-day")
    ex, G, clk, al, srv, d = setup()
    st = move(ex, G, 100); check("first cycle ok", st is not None); ex.valid.clear()
    st = move(ex, G, 100); check("re-authenticates after 401 and carries on", st is not None and ex.tok >= 2, f"tokens minted={ex.tok}")
    srv.shutdown(); shutil.rmtree(d)


def s_fallback():
    print("Scenario 5: exchange rejects MARKET orders -> aggressive LIMIT fallback")
    ex, G, clk, al, srv, d = setup(reject_market=True)
    ex.reject_market = False; ex.place(order("SELL", 130)); ex.reject_market = True
    move(ex, G, 140)
    lim = [c[1] for c in ex.calls if c[0] == "create" and c[1]["order_type"] == "LIMIT"]
    check("LIMIT BUY above the last price placed and filled", len(lim) >= 1 and lim[0]["price"] > 140 and ex.net(SYM) == 0, f"limit orders={lim} net={ex.net(SYM)}")
    srv.shutdown(); shutil.rmtree(d)


def s_quiet():
    print("Scenario 6: profitable day and outside market hours -> guard stays out of the way, EOD ledger written")
    ex, G, clk, al, srv, d = setup()
    ex.place(order("SELL", 130)); st = move(ex, G, 90)
    check("profit day: no lock, no orders beyond the user's", not G.state.get("day_locked") and len(ex.calls) == 1 and st["net_pnl"] > 0, str(st))
    clk["t"] = dt.datetime(2026, 12, 3, 15, 41, tzinfo=IST); G.eod(clk["t"])
    L = G.ledger(); check("EOD ledger entry recorded", "2026-12-03" in L and L["2026-12-03"] > 0, str(L))
    check("not in hours at 20:00 and on Saturday", not G.in_hours(dt.datetime(2026, 12, 3, 20, 0, tzinfo=IST)) and not G.in_hours(dt.datetime(2026, 12, 5, 11, 0, tzinfo=IST)))
    srv.shutdown(); shutil.rmtree(d)


def s_carry():
    print("Scenario 9: a long position carried over from earlier days is flattened once when locked (no flip-flop)")
    ex, G, clk, al, srv, d = setup(); ex.carry[SYM] = 130
    G.state.update(day=str(clk["t"].date()), day_locked=True, lock_reason="daily"); G.save(); move(ex, G, 100); move(ex, G, 100); move(ex, G, 100)
    sells = [c for c in ex.calls if c[0] == "create" and c[1]["transaction_type"] == "SELL"]; buys = [c for c in ex.calls if c[0] == "create" and c[1]["transaction_type"] == "BUY"]
    check("carried long sold exactly once, no re-buy", len(sells) == 1 and not buys and ex.net(SYM) == 0, f"sells={len(sells)} buys={len(buys)} net={ex.net(SYM)}")
    srv.shutdown(); shutil.rmtree(d)


def s_totp():
    print("Scenario 10: TOTP login (no daily approval) and the RFC 6238 test vector")
    check("TOTP code matches the RFC 6238 vector", g.totp_code("GEZDGNBVGY3TQOJQGEZDGNBVGY3TQOJQ", at=59) == "287082", g.totp_code("GEZDGNBVGY3TQOJQGEZDGNBVGY3TQOJQ", at=59))
    ex, G, clk, al, srv, d = setup(); G.api.totp_secret = "GEZDGNBVGY3TQOJQGEZDGNBVGY3TQOJQ"; G.api.token = None; G.cycle()
    b = ex.token_bodies[-1]; check("token requested with key_type totp and a 6-digit code", b.get("key_type") == "totp" and len(b.get("totp", "")) == 6 and "checksum" not in b, str(b))
    srv.shutdown(); shutil.rmtree(d)


def s_health():
    print("Scenario 11: heartbeat for the phone page")
    import json
    ex, G, clk, al, srv, d = setup(); G.cycle(); h = json.load(open(os.path.join(d, "health.json")))
    check("heartbeat OK after a good cycle", h["login_ok"] and h["last_ok"], str(h))
    srv.shutdown(); G.api.base = "http://127.0.0.1:1"; G.cycle(); h = json.load(open(os.path.join(d, "health.json")))
    check("heartbeat shows failure when Groww is unreachable", h["login_ok"] is False and h["error"], str(h))
    shutil.rmtree(d)


def s_backoff():
    print("Scenario 12: token endpoint refuses (429): guard backs off instead of hammering, and reuses a saved token")
    ex, G, clk, al, srv, d = setup(); ex.token_429 = True; G.api.token = None; G.api.token_file = os.path.join(d, "tok.json")
    for _ in range(30): G.cycle()
    check("at most 2 token requests in 30 cycles while refused", len(ex.token_bodies) <= 2, str(len(ex.token_bodies)))
    ex.token_429 = False; G.api.mint_after = 0; G.api.token = None; G.cycle()
    check("recovers once the endpoint accepts", G.api.token is not None)
    api2 = g.Groww(G.c["base_url"], key="k", secret="s", token_file=G.api.token_file)
    check("a restarted process reuses today's saved token (no new mint)", api2.token == G.api.token, str(api2.token))
    srv.shutdown(); shutil.rmtree(d)


def s_ipblock():
    print("Scenario 13: Groww refuses orders from an unregistered IP (the 4 Dec failure): detect it, never loop on re-login, say so")
    import json
    ex, G, clk, al, srv, d = setup(); ex.ip_blocked = True; n0 = len(ex.token_bodies); G.cycle()
    h = json.load(open(os.path.join(d, "health.json")))
    check("order gate reports blocked", h.get("orders_ok") is False, str(h))
    check("CRIT alert raised about blocked orders", any("ORDER ACCESS BLOCKED" in a for a in al), str(al))
    ex.place(order("SELL", 130)); ex.ltp[KEY] = 140.0; G.state.update(day=str(clk["t"].date()), day_locked=True, lock_reason="daily"); G.save()
    tok_before = G.api.token
    for _ in range(5): G.cycle()
    check("no token re-mint storm while the IP is blocked", len(ex.token_bodies) - n0 <= 1 and G.api.token == tok_before, f"mints={len(ex.token_bodies) - n0}")
    ex.ip_blocked = False; G._gate_at = None; G.cycle(); h = json.load(open(os.path.join(d, "health.json")))
    check("gate reports open once the IP is fixed", h.get("orders_ok") is True, str(h))
    srv.shutdown(); shutil.rmtree(d)


def s_ordercheck():
    print("Scenario 14: --ordercheck places a far-from-market limit and cancels it")
    ex, G, clk, al, srv, d = setup(); import io, contextlib
    buf = io.StringIO()
    with contextlib.redirect_stdout(buf): ok = g.ordercheck(G.api, SYM, 65, ask=False, wait=0)
    check("ordercheck reports success", ok, buf.getvalue()[-200:])
    check("test order was a BUY LIMIT at half the price and ended cancelled", any(c[0] == "cancel" for c in ex.calls) and ex.orders[-1]["order_status"] == "CANCELLED" and ex.orders[-1]["price"] == 50.0 and ex.net(SYM) == 0, str(ex.orders[-1]))
    srv.shutdown(); shutil.rmtree(d)


def s_commodity():
    print("Scenario 15: commodities (MCX): watched, evening hours covered, own charges")
    ex, G, clk, al, srv, d = setup(); T = lambda h, mi: dt.datetime(2026, 12, 3, h, mi, tzinfo=IST)
    check("FNO-only config stops watching at 15:31 and in the evening", not G.in_hours(T(15, 31)) and not G.in_hours(T(20, 0)))
    G.c["segments"] = ["FNO", "CASH", "COMMODITY"]
    check("with COMMODITY it watches through the evening", G.in_hours(T(20, 0)) and G.in_hours(T(23, 50)) and not G.in_hours(T(23, 59)) and not G.in_hours(T(9, 0)))
    o = [dict(trading_symbol="GOLDM26JANFUT", exchange="MCX", segment="COMMODITY", product="NRML", transaction_type="SELL", filled_quantity=10, average_fill_price=125290.0, order_status="EXECUTED", exchange_time="2026-12-03T12:00:00")]
    net, gross, ch, sym = g.compute_pnl(o, {"MCX_GOLDM26JANFUT": 125300.0}, dt.date(2026, 12, 3), 20.0, True)
    check("short 10 gold-mini units: P&L -100 gross, charges small (not the 0.15% options tax)", abs(gross + 100) < 1 and 20 < ch < 200, f"gross={gross} ch={ch}")
    srv.shutdown(); shutil.rmtree(d)


def s_unsupported():
    print("Scenario 16: Groww refuses orders for a segment (commodities): stop retrying, flag the position, still protect the rest")
    import json
    ex, G, clk, al, srv, d = setup(); G.unsupported = set(); ex.refuse_orders = True; ex.carry[SYM] = 10
    G.state.update(day=str(clk["t"].date()), day_locked=True, lock_reason="daily"); G.save()
    for _ in range(6): G.cycle()
    creates = [c for c in ex.calls if c[0] == "create" and not str(c[1].get("trading_symbol", "")).startswith("ZZ")]
    check("learned the segment is unsupported after the first refusal", "FNO" in G.unsupported, str(G.unsupported))
    check("did not keep hammering Groww with orders", len(creates) <= 2, str(len(creates)))
    check("CRIT alert tells the user to close it by hand", any("CANNOT close" in a for a in al), str(al)[:300])
    st = json.load(open(os.path.join(d, "status.json")))
    check("status lists the position as unprotected", SYM in st.get("unprotected", {}), str(st))
    srv.shutdown(); shutil.rmtree(d)


def s_loop():
    print("Scenario 17: 8 Dec runaway - a +200 and a -200 row that never clear, the sell is refused ('not enough shares'): bounded orders, then stop and alert")
    ex, G, clk, al, srv, d = setup(); ex.fail_sells = True; ex.ltp["NSE_DATAPATTNS"] = 2500.0; ex.ltp["BSE_OTHERSYM"] = 2500.0
    ex.fake_pos = [dict(trading_symbol="DATAPATTNS", exchange="NSE", segment="CASH", product="CNC", quantity=200, credit_quantity=200, debit_quantity=0, credit_price=2500, debit_price=0, realised_pnl=0),
                   dict(trading_symbol="OTHERSYM", exchange="BSE", segment="CASH", product="CNC", quantity=-200, credit_quantity=0, debit_quantity=200, credit_price=0, debit_price=2500, realised_pnl=0)]
    G.c["segments"] = ["FNO", "CASH"]; G.state.update(day=str(clk["t"].date()), day_locked=True, lock_reason="daily"); G.save()
    for _ in range(120): G.cycle()
    creates = [c for c in ex.calls if c[0] == "create" and not str(c[1].get("trading_symbol", "")).startswith("ZZ")]
    check("closing orders stay far below the 2,036 of 8 Dec", len(creates) <= 14, str(len(creates)))
    check("CRIT alert tells the user to close by hand", any("STOPPED closing" in a for a in al), str(al)[:300])
    n = len(creates)
    for _ in range(40): G.cycle()
    check("no further orders after the guard gave up", len([c for c in ex.calls if c[0] == "create" and not str(c[1].get("trading_symbol", "")).startswith("ZZ")]) == n)
    srv.shutdown(); shutil.rmtree(d)


def s_xnet():
    print("Scenario 18: the real 8 Dec case - bought 200 on BSE, sold 200 on NSE (same share, delivery): flat overall, the guard must send nothing")
    ex, G, clk, al, srv, d = setup(); ex.fail_sells = True; ex.ltp["NSE_DATAPATTNS"] = 4970.0; ex.ltp["BSE_DATAPATTNS"] = 4974.0
    ex.fake_pos = [dict(trading_symbol="DATAPATTNS", exchange="BSE", segment="CASH", product="CNC", quantity=200, credit_quantity=200, debit_quantity=0, credit_price=4974.61, debit_price=0, realised_pnl=-906.3),
                   dict(trading_symbol="DATAPATTNS", exchange="NSE", segment="CASH", product="CNC", quantity=-200, credit_quantity=0, debit_quantity=200, credit_price=0, debit_price=4970.08, realised_pnl=-906.3)]
    G.c["segments"] = ["FNO", "CASH"]; G.state.update(day=str(clk["t"].date()), day_locked=True, lock_reason="daily"); G.save()
    for _ in range(30): G.cycle()
    creates = [c for c in ex.calls if c[0] == "create" and not str(c[1].get("trading_symbol", "")).startswith("ZZ")]
    check("no closing orders at all for a position that nets to zero across exchanges", len(creates) == 0, str(len(creates)))
    ex.fake_pos[0]["quantity"] = 300; G.state["closing"] = dict(per={}, total=0, gaveup={})
    G.cycle(); creates = [c for c in ex.calls if c[0] == "create" and not str(c[1].get("trading_symbol", "")).startswith("ZZ")]
    check("a real net long of 100 is still closed (one SELL 100)", len(creates) >= 1 and creates[0][1]["transaction_type"] == "SELL" and creates[0][1]["quantity"] == 100, str([c[1] for c in creates][:2]))
    srv.shutdown(); shutil.rmtree(d)


def s_segfail():
    print("Scenario 17: a failing commodity read must not blind the guard for F&O")
    ex, G, clk, al, srv, d = setup(); G.c["segments"] = ["FNO", "COMMODITY"]; G.unsupported = {"COMMODITY"}; ex.fail_segment = "COMMODITY"
    ex.place(order("SELL", 130)); st = move(ex, G, 100)
    check("cycle still works and sees the F&O short", st is not None and ex.net(SYM) == -130, str(st))
    ex.fail_segment = "FNO"; G.c["segments"] = ["FNO"]; G.unsupported = set(); r = G.cycle()
    check("but a failing F&O read is still treated as blind (not hidden)", r is None)
    srv.shutdown(); shutil.rmtree(d)


def bell_setup(now, cfg_extra=None, prev_days=()):
    """guard with a real config file, so edits to it can be tested"""
    ex = m.Exchange(); ex.ltp[KEY] = 100.0; srv = m.serve(ex); d = tempfile.mkdtemp(prefix="rg_")
    cp = os.path.join(d, "config.json"); base = dict(daily_limit_inr=5000.0, monthly_limit_inr=30000.0, segments=["FNO"], state_dir=d, base_url=f"http://127.0.0.1:{srv.server_address[1]}"); base.update(cfg_extra or {})
    json_dump(cp, base); clock = {"t": now}; alerts = []

    def mk():
        cfg = g.load_config(cp); api = g.Groww(cfg["base_url"], key="k", secret="s")
        return g.Guard(cfg, api, live=True, now_fn=lambda: clock["t"], alert_fn=lambda msg: alerts.append(msg), cfg_path=cp)
    return ex, mk, cp, clock, alerts, srv, d


def json_dump(p, o):
    import json; json.dump(o, open(p, "w"))


def edit(cp, **kw):
    import json; c = json.load(open(cp)); c.update(kw); json.dump(c, open(cp, "w"))


def s_bell():
    print("Scenario 7: config editable until 09:15, then frozen; raising the limit after hitting it does nothing")
    T = lambda h, mi: dt.datetime(2026, 12, 3, h, mi, tzinfo=IST)
    ex, mk, cp, clk, al, srv, d = bell_setup(T(9, 0)); G = mk(); G.cycle()
    check("pre-bell commit written at 5,000", G.c["daily_cap"] == 5000)
    edit(cp, daily_limit_inr=8000.0); clk["t"] = T(9, 10); G = mk(); G.cycle()
    check("pre-bell edit to 8,000 accepted", G.c["daily_cap"] == 8000, str(G.c["daily_cap"]))
    edit(cp, daily_limit_inr=5000.0); clk["t"] = T(9, 14); G = mk(); G.cycle()
    check("pre-bell edit back to 5,000 accepted", G.c["daily_cap"] == 5000)
    clk["t"] = T(9, 15); G.cycle()
    check("bell alert sent", any("BELL" in a for a in al), str(al))
    ex.place(order("SELL", 130)); ex.place(order("BUY", 130, "SL_M", trig=140))
    edit(cp, daily_limit_inr=15000.0); clk["t"] = T(10, 0); ex.ltp[KEY] = 100.0; G.cycle()
    check("edit after the bell ignored (still 5,000)", G.c["daily_cap"] == 5000 and any("IGNORED" in a for a in al), str(al))
    ex.ltp[KEY] = 136.0; G.cycle()
    check("trips at the 5,000 level despite 15,000 in the config", G.state.get("day_locked") is True and ex.net(SYM) == 0)
    # restart evasion: edit config, delete the state files, restart
    for f in os.listdir(d):
        if f.startswith("state") or f.startswith("dry_state"): os.remove(os.path.join(d, f))
    clk["t"] = T(10, 30); G = mk(); G.cycle()
    check("restart + deleted state: still frozen at 5,000", G.c["daily_cap"] == 5000)
    check("restart re-locks from broker data", G.state.get("day_locked") is True, str(G.state))
    ex.place(order("SELL", 65)); G.cycle()
    check("new entry squared off after restart", ex.net(SYM) == 0, f"net={ex.net(SYM)}")
    srv.shutdown(); shutil.rmtree(d)

    print("Scenario 8: late start, commit tampering, loosening delay")
    ex, mk, cp, clk, al, srv, d = bell_setup(T(9, 0)); G = mk(); G.cycle(); clk["t"] = T(9, 16); G.cycle()
    nxt = lambda h, mi: dt.datetime(2026, 12, 4, h, mi, tzinfo=IST)
    edit(cp, daily_limit_inr=20000.0); clk["t"] = nxt(11, 0); G = mk(); G.cycle()
    check("late start next day uses yesterday's 5,000, not the config's 20,000", G.c["daily_cap"] == 5000 and any("Started after the bell" in a for a in al), str(al))
    cf = G.commit_path(dt.date(2026, 12, 4)); import json; c = json.load(open(cf)); c["daily_cap"] = 99999; json.dump(c, open(cf, "w"))
    al.clear(); G = mk(); G.cycle()
    check("tampered commit detected and ignored", any("edited or is corrupt" in a for a in al) and G.c["daily_cap"] == 5000, str(al))
    srv.shutdown(); shutil.rmtree(d)

    ex, mk, cp, clk, al, srv, d = bell_setup(T(9, 0), dict(loosen_delay_days=1)); G = mk(); G.cycle(); clk["t"] = T(9, 16); G.cycle()
    edit(cp, daily_limit_inr=8000.0); clk["t"] = nxt(8, 0); G = mk(); G.cycle()
    check("loosening delayed: next morning still 5,000", G.c["daily_cap"] == 5000, str(G.c["daily_cap"]))
    edit(cp, daily_limit_inr=3000.0); G = mk(); G.cycle()
    check("tightening applies immediately", G.c["daily_cap"] == 3000, str(G.c["daily_cap"]))
    srv.shutdown(); shutil.rmtree(d)


def main():
    real_sleep = g.time.sleep; g.time.sleep = lambda s: None
    try:
        for f in (s_daily, s_monthly, s_dry, s_token, s_fallback, s_quiet, s_bell, s_carry, s_totp, s_health, s_backoff, s_ipblock, s_ordercheck, s_commodity, s_unsupported, s_loop, s_xnet, s_segfail, s_replay, s_positions_source): f()
    finally: g.time.sleep = real_sleep
    print("\nALL PASSED" if not FAILS else f"\nFAILED: {FAILS}"); return 1 if FAILS else 0


if __name__ == "__main__":
    sys.exit(main())
