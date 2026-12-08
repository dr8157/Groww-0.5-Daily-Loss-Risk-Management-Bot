"""Minimal in-process mock of the Groww Trade API endpoints the risk guard uses (orders, positions, LTP, token). For selftest only."""
import json, threading, urllib.parse
from http.server import BaseHTTPRequestHandler, HTTPServer


class Exchange:
    def __init__(self):
        self.orders, self.ltp, self.n, self.tok, self.valid = [], {}, 0, 0, set(); self.reject_market = False; self.calls = []; self.carry = {}; self.token_bodies = []

    def place(self, b):
        self.n += 1; key = f"{b['exchange']}_{b['trading_symbol']}"; px = self.ltp[key]
        o = dict(groww_order_id=f"GM{self.n:06d}", trading_symbol=b["trading_symbol"], order_status="OPEN", quantity=b["quantity"], price=b.get("price", 0), trigger_price=b.get("trigger_price", 0),
                 filled_quantity=0, remaining_quantity=b["quantity"], average_fill_price=0, exchange=b["exchange"], order_type=b["order_type"], transaction_type=b["transaction_type"],
                 segment=b["segment"], product=b["product"], created_at=f"2026-12-03T11:00:{self.n % 60:02d}", exchange_time=f"2026-12-03T11:00:{self.n % 60:02d}", order_reference_id=b.get("order_reference_id"))
        if b["order_type"] == "MARKET" and self.reject_market: raise ValueError("market orders not allowed in this contract")
        buy = b["transaction_type"] == "BUY"
        if getattr(self, "fail_sells", False) and not buy: o.update(order_status="FAILED", remaining_quantity=0, remark="You don’t have enough shares in your account to sell"); self.orders.append(o); self.calls.append(("create", b)); return o
        if b["order_type"] == "MARKET" or (b["order_type"] == "LIMIT" and ((buy and b["price"] >= px) or (not buy and b["price"] <= px))):
            o.update(order_status="EXECUTED", filled_quantity=b["quantity"], remaining_quantity=0, average_fill_price=px)
        self.orders.append(o); self.calls.append(("create", b)); return o

    def cancel(self, oid):
        for o in self.orders:
            if o["groww_order_id"] == oid and o["order_status"] == "OPEN": o["order_status"] = "CANCELLED"; self.calls.append(("cancel", oid)); return o
        raise ValueError("cannot cancel")

    def net(self, sym):
        return self.carry.get(sym, 0) + sum((o["filled_quantity"] if o["transaction_type"] == "BUY" else -o["filled_quantity"]) for o in self.orders if o["trading_symbol"] == sym)

    def positions(self):
        out = {}
        for o in self.orders:
            if o["filled_quantity"]:
                p = out.setdefault(o["trading_symbol"], dict(trading_symbol=o["trading_symbol"], exchange=o["exchange"], product=o["product"], credit_quantity=0, debit_quantity=0, credit_price=0, debit_price=0, quantity=0, realised_pnl=0))
                if o["transaction_type"] == "BUY": p["credit_price"] = (p["credit_price"] * p["credit_quantity"] + o["average_fill_price"] * o["filled_quantity"]) / (p["credit_quantity"] + o["filled_quantity"]); p["credit_quantity"] += o["filled_quantity"]      # Groww: credit = BUY side, price = average
                else: p["debit_price"] = (p["debit_price"] * p["debit_quantity"] + o["average_fill_price"] * o["filled_quantity"]) / (p["debit_quantity"] + o["filled_quantity"]); p["debit_quantity"] += o["filled_quantity"]
                p["quantity"] = p["credit_quantity"] - p["debit_quantity"]
        for sym, q in self.carry.items():                                                                                    # positions carried over from earlier days
            p = out.setdefault(sym, dict(trading_symbol=sym, exchange="NSE", segment="FNO", product="NRML", credit_quantity=0, debit_quantity=0, credit_price=0, debit_price=0, quantity=0, realised_pnl=0))
            p["quantity"] += q
        return list(out.values()) + list(getattr(self, "fake_pos", []))


def serve(ex):
    class H(BaseHTTPRequestHandler):
        def log_message(self, *a): pass
        def _send(self, code, obj): b = json.dumps(obj).encode(); self.send_response(code); self.send_header("Content-Type", "application/json"); self.send_header("Content-Length", str(len(b))); self.end_headers(); self.wfile.write(b)
        def _auth(self): return self.headers.get("Authorization", "").replace("Bearer ", "") in ex.valid
        def do_POST(self):
            n = int(self.headers.get("Content-Length", 0)); body = json.loads(self.rfile.read(n) or b"{}"); path = self.path.split("?")[0]
            if path.endswith("/token/api/access") and getattr(ex, "token_429", False): ex.token_bodies.append(body); return self._send(429, {"status": "FAILURE", "error": "rate limited"})
            if path.endswith("/token/api/access"): ex.tok += 1; ex.token_bodies.append(body); t = f"TOK{ex.tok}"; ex.valid.add(t); return self._send(200, {"token": t})
            if not self._auth(): return self._send(401, {"status": "FAILURE"})
            try:
                if path.endswith("/order/create") and getattr(ex, "ip_blocked", False): return self._send(401, {"status": "FAILURE", "error": {"code": "GA005", "message": "Request from unregistered IP address.", "metadata": None}})
                if path.endswith("/order/create") and getattr(ex, "refuse_orders", False) and not str(body.get("trading_symbol", "")).startswith("ZZ"): return self._send(400, {"status": "FAILURE", "error": {"code": "GA001", "message": "Orders are currently not supported for commodity segment.", "metadata": None}})
                if path.endswith("/order/create") and str(body.get("trading_symbol", "")).startswith("ZZ"): return self._send(400, {"status": "FAILURE", "error": {"code": "GA001", "message": "invalid symbol"}})
                if path.endswith("/order/create"): o = ex.place(body); return self._send(200, {"status": "SUCCESS", "payload": {"groww_order_id": o["groww_order_id"], "order_status": o["order_status"], "remark": o.get("remark", "ok")}})
                if path.endswith("/order/cancel"): o = ex.cancel(body["groww_order_id"]); return self._send(200, {"status": "SUCCESS", "payload": {"groww_order_id": o["groww_order_id"], "order_status": "CANCELLED"}})
            except ValueError as e: return self._send(400, {"status": "FAILURE", "error": str(e)})
            self._send(404, {})
        def do_GET(self):
            u = urllib.parse.urlparse(self.path); q = urllib.parse.parse_qs(u.query)
            if not self._auth(): return self._send(401, {"status": "FAILURE"})
            seg = q.get("segment", [""])[0]
            if seg and seg == getattr(ex, "fail_segment", None) and not u.path.endswith("/live-data/ltp"): return self._send(400, {"status": "FAILURE", "error": {"code": "GA001", "message": "Bad Request. Please check your request parameters"}})
            if u.path.endswith("/order/list"): return self._send(200, {"status": "SUCCESS", "payload": {"order_list": [o for o in ex.orders if o["segment"] == seg] if int(q.get("page", ["0"])[0]) == 0 else []}})
            if u.path.endswith("/positions/user"): return self._send(200, {"status": "SUCCESS", "payload": {"positions": ex.positions() if seg == "FNO" else []}})
            if u.path.endswith("/live-data/ltp"): ks = q["exchange_symbols"][0].split(","); return self._send(200, {"status": "SUCCESS", "payload": {k: ex.ltp[k] for k in ks if k in ex.ltp}})
            self._send(404, {})
    srv = HTTPServer(("127.0.0.1", 0), H); threading.Thread(target=srv.serve_forever, daemon=True).start(); return srv
