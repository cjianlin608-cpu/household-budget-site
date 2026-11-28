#!/usr/bin/env python3
# futures_agent.py — 币安 USDⓈ-M 合约探针服务器执行器（单文件、仅标准库）
#
# 架构：沙盒端把「信号文件」(JSON) 发布到 ntfy 信号主题；本 agent 在服务器上
# 每 5 秒轮询该主题取最新一份信号文件，按内嵌硬风控校验后才下单；所有动作
# 事件 POST 到 ntfy 事件主题，沙盒端轮询读取。
#
# 安全边界（写死在本文件内，信号文件改不了）：
#   单笔风险 <= $0.35（按止损距离反推数量） / 单笔名义 <= $20 / 同时持仓 <= 1
#   当日已实现亏损 >= $1 全停（本地停机标记，次日 UTC 自动解除）
#   下单必须同时挂 STOP_MARKET + TAKE_PROFIT_MARKET（closePosition）
#   方向核验关证据必须七项齐全且全 pass（口径与 futures-paper 的
#   direction_gate 一致：1_trigger/2_crowding/3_price_confirm/4_price_panel/
#   5_market_state/6_sentiment/7_funds）
#   kill=true / 信号过期 / signal_id 重复 / 信号文件过期(>10min) 一律不下单
#
# 密钥只从 ~/.binance-futures.env 读，永不出现在信号/事件/日志里（只记指纹）。

import hashlib
import hmac
import json
import os
import time
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime, timezone
from decimal import Decimal, ROUND_DOWN

# ---------------- 配置常量（部署时写死） ----------------
NTFY_BASE = "https://ntfy.envs.net"
SIGNAL_TOPIC = "fagent-sig-9d27c4b18e5a03f6d1c8"   # 下行：信号文件
EVENT_TOPIC = "fagent-evt-76f0a06501ef2d463788"    # 上行：事件回传
FAPI = "https://fapi.binance.com"
ENV_PATH = os.path.expanduser("~/.binance-futures.env")
LOG_PATH = os.path.expanduser("~/futures-agent.log")
STATE_PATH = os.path.expanduser("~/futures-agent-state.json")

POLL_SEC = 5
MAX_RISK_USD = Decimal("0.35")        # 单笔风险帽（先紧后松定版，前 20 笔）
MAX_NOTIONAL_USD = Decimal("20")      # 单笔名义帽
MAX_OPEN_POSITIONS = 1                # 一仓制
DAILY_LOSS_LIMIT_USD = Decimal("1.0") # 当日已实现亏损全停线
DOC_STALE_MS = 10 * 60 * 1000         # 信号文件超过 10 分钟视为过期
TEST_NOTIONAL_USD = Decimal("5")      # test_roundtrip 固定名义
GATE_ITEMS = ["1_trigger", "2_crowding", "3_price_confirm", "4_price_panel",
              "5_market_state", "6_sentiment", "7_funds"]

# ---------------- 基础工具 ----------------

def now_ms():
    return int(time.time() * 1000)


def ts_str(ms=None):
    dt = datetime.fromtimestamp((ms or now_ms()) / 1000.0, tz=timezone.utc)
    return dt.strftime("%Y-%m-%dT%H:%M:%S.") + f"{dt.microsecond // 1000:03d}Z"


def log(msg):
    line = f"{ts_str()} {msg}"
    try:
        with open(LOG_PATH, "a", encoding="utf-8") as f:
            f.write(line + "\n")
    except Exception:
        pass
    print(line, flush=True)


def http(url, method="GET", data=None, headers=None, timeout=15):
    req = urllib.request.Request(url, data=data, method=method,
                                 headers=headers or {})
    try:
        with urllib.request.urlopen(req, timeout=timeout) as r:
            return r.status, r.read().decode("utf-8", "replace")
    except urllib.error.HTTPError as e:
        return e.code, e.read().decode("utf-8", "replace")


def emit(event_type, **fields):
    """事件回传：POST 到 ntfy 事件主题（沙盒端 poll_events.py 读取）。"""
    payload = {"type": event_type, "ts_ms": now_ms(), **fields}
    body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
    for attempt in range(2):
        try:
            status, _ = http(f"{NTFY_BASE}/{EVENT_TOPIC}", method="POST",
                             data=body, headers={"Title": event_type}, timeout=10)
            if status == 200:
                break
        except Exception:
            pass
        time.sleep(1)
    log(f"EVENT {event_type} {json.dumps(fields, ensure_ascii=False)[:400]}")


# ---------------- 状态 ----------------

def load_state():
    try:
        with open(STATE_PATH, encoding="utf-8") as f:
            return json.load(f)
    except Exception:
        return {}


def save_state(st):
    tmp = STATE_PATH + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(st, f, ensure_ascii=False)
    os.replace(tmp, STATE_PATH)


# ---------------- 币安签名客户端 ----------------

class Binance:
    def __init__(self):
        env = {}
        with open(ENV_PATH, encoding="utf-8") as f:
            for line in f:
                line = line.strip()
                if "=" in line and not line.startswith("#"):
                    k, v = line.split("=", 1)
                    env[k.strip()] = v.strip()
        self.key = env["BINANCE_API_KEY"]
        self.secret = env["BINANCE_API_SECRET"].encode("utf-8")
        self.offset_ms = 0
        self.sync_time()
        fp = f"{self.key[:4]}…{self.key[-4:]} len={len(self.key)}"
        log(f"keys loaded fingerprint={fp} time_offset_ms={self.offset_ms}")

    def sync_time(self):
        status, body = http(f"{FAPI}/fapi/v1/time", timeout=10)
        if status == 200:
            server = json.loads(body)["serverTime"]
            self.offset_ms = server - now_ms()

    def _sign(self, params):
        params["timestamp"] = now_ms() + self.offset_ms
        params.setdefault("recvWindow", 5000)
        qs = urllib.parse.urlencode(params)
        sig = hmac.new(self.secret, qs.encode("utf-8"), hashlib.sha256).hexdigest()
        return qs + "&signature=" + sig

    def signed(self, method, path, params=None):
        qs = self._sign(dict(params or {}))
        return http(f"{FAPI}{path}?{qs}", method=method,
                    headers={"X-MBX-APIKEY": self.key}, timeout=15)

    def public(self, path, params=None):
        qs = urllib.parse.urlencode(params or {})
        return http(f"{FAPI}{path}" + (f"?{qs}" if qs else ""), timeout=15)


# ---------------- 交易所规则 ----------------

class SymbolRules:
    def __init__(self, bn):
        self.bn = bn
        self.cache = {}

    def get(self, symbol):
        if symbol in self.cache:
            return self.cache[symbol]
        status, body = self.bn.public("/fapi/v1/exchangeInfo")
        if status != 200:
            raise RuntimeError(f"exchangeInfo HTTP {status}")
        info = json.loads(body)
        for s in info["symbols"]:
            if s["symbol"] == symbol:
                r = {"status": s["status"]}
                for flt in s["filters"]:
                    if flt["filterType"] == "LOT_SIZE":
                        r["step"] = Decimal(flt["stepSize"])
                        r["min_qty"] = Decimal(flt["minQty"])
                    elif flt["filterType"] == "MIN_NOTIONAL":
                        r["min_notional"] = Decimal(flt["notional"])
                    elif flt["filterType"] == "PRICE_FILTER":
                        r["tick"] = Decimal(flt["tickSize"])
                self.cache[symbol] = r
                return r
        raise RuntimeError(f"symbol {symbol} not in exchangeInfo")


def floor_step(qty, step):
    if step == 0:
        return qty
    return (qty / step).to_integral_value(rounding=ROUND_DOWN) * step


def fmt_dec(d, step):
    """按 step 的小数位格式化 Decimal，避免科学计数法。"""
    exp = -step.as_tuple().exponent if step else 8
    exp = max(0, exp)
    q = Decimal(1).scaleb(-exp)
    return format(d.quantize(q), "f")


# ---------------- 信号文件 ----------------

def fetch_latest_doc(state):
    """从 ntfy 信号主题取最新一份信号文件（消息体即信号 JSON）。"""
    since = state.get("sig_since_ts") or (int(time.time()) - 12 * 3600)
    url = f"{NTFY_BASE}/{SIGNAL_TOPIC}/json?poll=1&since={since}"
    status, body = http(url, timeout=15)
    if status != 200:
        log(f"signal poll HTTP {status}")
        return None
    latest = None
    for line in body.splitlines():
        line = line.strip()
        if not line:
            continue
        try:
            msg = json.loads(line)
        except Exception:
            continue
        if msg.get("event") != "message":
            continue
        state["sig_since_ts"] = max(state.get("sig_since_ts", 0), int(msg["time"]))
        try:
            doc = json.loads(msg.get("message") or "")
        except Exception:
            continue
        if isinstance(doc, dict) and "kill" in doc:
            if latest is None or msg["time"] >= latest[0]:
                latest = (msg["time"], msg.get("id"), doc)
    if latest:
        state["current_doc"] = latest[2]
        state["current_doc_id"] = latest[1]
        return latest[2]
    return state.get("current_doc")


# ---------------- 风控与执行 ----------------

def utc_day_start_ms():
    dt = datetime.now(timezone.utc)
    return int(dt.replace(hour=0, minute=0, second=0, microsecond=0).timestamp() * 1000)


def daily_realized_pnl(bn):
    status, body = bn.signed("GET", "/fapi/v1/income", {
        "incomeType": "REALIZED_PNL", "startTime": utc_day_start_ms(), "limit": 1000})
    if status != 200:
        raise RuntimeError(f"income HTTP {status}: {body[:200]}")
    total = Decimal("0")
    for row in json.loads(body):
        total += Decimal(str(row["income"]))
    return total


def open_positions(bn):
    status, body = bn.signed("GET", "/fapi/v2/positionRisk")
    if status != 200:
        raise RuntimeError(f"positionRisk HTTP {status}: {body[:200]}")
    return [p for p in json.loads(body) if Decimal(str(p["positionAmt"])) != 0]


def gate_ok(sig):
    ev = sig.get("gate_evidence")
    if not isinstance(ev, dict) or ev.get("all_pass") is not True:
        return False, "gate_evidence.all_pass != true"
    for item in GATE_ITEMS:
        sub = ev.get(item)
        if not isinstance(sub, dict) or sub.get("pass") is not True:
            return False, f"gate item {item} missing/not pass"
    return True, ""


def reject(sig_id, symbol, reason):
    emit("signal_rejected", signal_id=sig_id, symbol=symbol, reason=reason)


def mark_price(bn, symbol):
    status, body = bn.public("/fapi/v1/premiumIndex", {"symbol": symbol})
    if status != 200:
        raise RuntimeError(f"premiumIndex HTTP {status}")
    return Decimal(str(json.loads(body)["markPrice"]))


def set_leverage_for_stop(bn, symbol, stop_frac):
    """杠杆由止损反推：强平距离(≈1/lev) 须 >= 2×止损距离。"""
    if stop_frac <= 0:
        lev = 1
    else:
        lev = int(Decimal("0.45") / stop_frac)
        lev = max(1, min(20, lev))
    bn.signed("POST", "/fapi/v1/marginType",
              {"symbol": symbol, "marginType": "ISOLATED"})
    status, body = bn.signed("POST", "/fapi/v1/leverage",
                             {"symbol": symbol, "leverage": lev})
    if status != 200:
        raise RuntimeError(f"leverage HTTP {status}: {body[:200]}")
    return lev


def place_order(bn, params):
    status, body = bn.signed("POST", "/fapi/v1/order", params)
    try:
        parsed = json.loads(body)
    except Exception:
        parsed = {"raw": body[:300]}
    return status, parsed


def execute_signal(bn, rules, sig):
    sid = sig.get("signal_id")
    symbol = sig.get("symbol")
    side = sig.get("side")
    if not sid or not symbol or side not in ("BUY", "SELL"):
        reject(sid, symbol, "malformed signal (signal_id/symbol/side)")
        return
    ok, why = gate_ok(sig)
    if not ok:
        reject(sid, symbol, why)
        return
    entry_spec = sig.get("entry") or {"type": "market"}
    stop_price = Decimal(str(sig.get("stop_price", "0")))
    tp_price = Decimal(str(sig.get("take_profit_price", "0")))
    if stop_price <= 0 or tp_price <= 0:
        reject(sid, symbol, "stop_price/take_profit_price required")
        return
    try:
        rule = rules.get(symbol)
    except Exception as e:
        reject(sid, symbol, f"rules: {e}")
        return
    if rule.get("status") != "TRADING":
        reject(sid, symbol, f"symbol status={rule.get('status')}")
        return
    # 参考入场价：limit 用信号价，market 用标记价
    if entry_spec.get("type") == "limit" and entry_spec.get("price"):
        entry_price = Decimal(str(entry_spec["price"]))
    else:
        try:
            entry_price = mark_price(bn, symbol)
        except Exception as e:
            reject(sid, symbol, f"mark price: {e}")
            return
    # 止损/止盈方向 sanity
    if side == "BUY" and not (stop_price < entry_price < tp_price):
        reject(sid, symbol, "BUY requires stop < entry < take_profit")
        return
    if side == "SELL" and not (tp_price < entry_price < stop_price):
        reject(sid, symbol, "SELL requires take_profit < entry < stop")
        return
    stop_dist = abs(entry_price - stop_price)
    stop_frac = stop_dist / entry_price
    # 数量：风险反推，再被名义帽夹住（二者取严）
    cap = Decimal(str(sig.get("notional_cap_usd") or MAX_NOTIONAL_USD))
    cap = min(cap, MAX_NOTIONAL_USD)
    qty = min(MAX_RISK_USD / stop_dist, cap / entry_price)
    qty = floor_step(qty, rule["step"])
    if qty < rule["min_qty"]:
        reject(sid, symbol, f"qty {qty} < minQty {rule['min_qty']} (risk cap too small)")
        return
    notional = qty * entry_price
    if notional < rule["min_notional"]:
        reject(sid, symbol,
               f"notional {notional} < minNotional {rule['min_notional']} (never bump above caps)")
        return
    risk = qty * stop_dist
    # 一仓制
    try:
        positions = open_positions(bn)
    except Exception as e:
        reject(sid, symbol, f"positionRisk: {e}")
        return
    if len(positions) >= MAX_OPEN_POSITIONS:
        reject(sid, symbol, f"one-position rule: {len(positions)} open")
        return
    # 下单
    try:
        lev = set_leverage_for_stop(bn, symbol, stop_frac)
    except Exception as e:
        reject(sid, symbol, f"leverage: {e}")
        return
    qty_s = fmt_dec(qty, rule["step"])
    if entry_spec.get("type") == "limit":
        params = {"symbol": symbol, "side": side, "type": "LIMIT",
                  "timeInForce": "GTC", "quantity": qty_s,
                  "price": fmt_dec(entry_price, rule["tick"]),
                  "newClientOrderId": f"fa-{sid}"[:36]}
    else:
        params = {"symbol": symbol, "side": side, "type": "MARKET",
                  "quantity": qty_s, "newClientOrderId": f"fa-{sid}"[:36]}
    status, resp = place_order(bn, params)
    if status != 200:
        reject(sid, symbol, f"entry order HTTP {status}: {json.dumps(resp)[:200]}")
        return
    order_id = resp.get("orderId")
    emit("order_placed", signal_id=sid, symbol=symbol, side=side,
         qty=qty_s, notional=str(notional), risk_usd=str(risk), leverage=lev,
         order_id=order_id, book=sig.get("book"))
    # 等成交（市价应即时；限价最多等 60 秒）
    filled = resp.get("status") == "FILLED"
    avg_price = Decimal(str(resp.get("avgPrice") or "0"))
    deadline = time.time() + 60
    while not filled and time.time() < deadline:
        time.sleep(2)
        st2, body2 = bn.signed("GET", "/fapi/v1/order",
                               {"symbol": symbol, "orderId": order_id})
        if st2 != 200:
            continue
        o = json.loads(body2)
        if o["status"] == "FILLED":
            filled = True
            avg_price = Decimal(str(o.get("avgPrice") or "0"))
        elif o["status"] in ("CANCELED", "EXPIRED", "REJECTED"):
            break
    if not filled:
        bn.signed("DELETE", "/fapi/v1/order", {"symbol": symbol, "orderId": order_id})
        emit("order_unfilled_cancelled", signal_id=sid, symbol=symbol, order_id=order_id)
        return
    emit("order_filled", signal_id=sid, symbol=symbol, order_id=order_id,
         avg_price=str(avg_price))
    # bracket：止损 + 止盈（closePosition，MARK_PRICE 触发）
    close_side = "SELL" if side == "BUY" else "BUY"
    for otype, price, tag in (("STOP_MARKET", stop_price, "sl"),
                              ("TAKE_PROFIT_MARKET", tp_price, "tp")):
        p = {"symbol": symbol, "side": close_side, "type": otype,
             "stopPrice": fmt_dec(price, rule["tick"]), "closePosition": "true",
             "workingType": "MARK_PRICE",
             "newClientOrderId": f"fa-{sid}-{tag}"[:36]}
        st3, resp3 = place_order(bn, p)
        if st3 != 200:
            emit("bracket_failed", signal_id=sid, symbol=symbol, kind=tag,
                 detail=json.dumps(resp3)[:200])
        else:
            emit("bracket_placed", signal_id=sid, symbol=symbol, kind=tag,
                 stop_price=str(price), order_id=resp3.get("orderId"))


def execute_test_roundtrip(bn, rules, doc, state):
    """三控验收第一关：$5 名义市价买入→立即市价平仓，只测往返损耗，不留仓。"""
    test = doc.get("test") or {}
    sid = test.get("signal_id")
    symbol = test.get("symbol")
    if not sid or not symbol:
        return
    if sid in state.get("processed_ids", []):
        return
    state.setdefault("processed_ids", []).append(sid)
    save_state(state)
    try:
        rule = rules.get(symbol)
        notional = Decimal(str(test.get("notional_usd") or TEST_NOTIONAL_USD))
        if notional > TEST_NOTIONAL_USD:
            notional = TEST_NOTIONAL_USD
        if rule["min_notional"] > notional:
            emit("test_roundtrip_rejected", signal_id=sid, symbol=symbol,
                 reason=f"minNotional {rule['min_notional']} > test notional {notional}")
            return
        status, buy = place_order(bn, {
            "symbol": symbol, "side": "BUY", "type": "MARKET",
            "quoteOrderQty": fmt_dec(notional, Decimal("0.01")),
            "newClientOrderId": f"fa-test-{sid}"[:36]})
        if status != 200:
            emit("test_roundtrip_failed", signal_id=sid, symbol=symbol,
                 stage="buy", detail=json.dumps(buy)[:200])
            return
        qty = Decimal(str(buy.get("executedQty") or "0"))
        entry_avg = Decimal(str(buy.get("avgPrice") or "0"))
        status, sell = place_order(bn, {
            "symbol": symbol, "side": "SELL", "type": "MARKET",
            "quantity": fmt_dec(qty, rule["step"]), "reduceOnly": "true",
            "newClientOrderId": f"fa-test-{sid}-x"[:36]})
        if status != 200:
            emit("test_roundtrip_failed", signal_id=sid, symbol=symbol,
                 stage="sell", detail=json.dumps(sell)[:200])
            return
        exit_avg = Decimal(str(sell.get("avgPrice") or "0"))
        # 手续费：逐单查 userTrades 汇总
        fees = []
        total_fee = Decimal("0")
        for oid in (buy.get("orderId"), sell.get("orderId")):
            st4, body4 = bn.signed("GET", "/fapi/v1/userTrades",
                                   {"symbol": symbol, "orderId": oid})
            if st4 == 200:
                for tr in json.loads(body4):
                    fees.append({"order": oid, "commission": tr["commission"],
                                 "asset": tr["commissionAsset"]})
                    if tr["commissionAsset"] == "USDT":
                        total_fee += Decimal(str(tr["commission"]))
        gross = (exit_avg - entry_avg) * qty
        emit("test_roundtrip_done", signal_id=sid, symbol=symbol, qty=str(qty),
             entry_avg=str(entry_avg), exit_avg=str(exit_avg),
             gross_pnl=str(gross), fee_usdt=str(total_fee),
             net_pnl=str(gross - total_fee),
             roundtrip_loss_usd=str(-(gross - total_fee)), fees=fees)
    except Exception as e:
        emit("test_roundtrip_failed", signal_id=sid, symbol=symbol,
             stage="exception", detail=str(e)[:200])


# ---------------- 主循环 ----------------

def check_position_closed(bn, state):
    """跟踪的持仓消失 => 止损/止盈已触发（或被平），回传已实现盈亏。"""
    tracked = state.get("open_position")
    if not tracked:
        return
    try:
        positions = open_positions(bn)
    except Exception:
        return
    if any(p["symbol"] == tracked["symbol"] for p in positions):
        return
    pnl = None
    try:
        status, body = bn.signed("GET", "/fapi/v1/income", {
            "incomeType": "REALIZED_PNL", "symbol": tracked["symbol"],
            "startTime": tracked.get("since_ms", utc_day_start_ms()), "limit": 100})
        if status == 200:
            pnl = str(sum(Decimal(str(r["income"])) for r in json.loads(body)))
    except Exception:
        pass
    emit("position_closed", symbol=tracked["symbol"],
         signal_id=tracked.get("signal_id"), realized_pnl_since_open=pnl)
    state["open_position"] = None
    save_state(state)


def cycle(bn, rules, state):
    doc = fetch_latest_doc(state)
    save_state(state)
    if not doc:
        return
    # 当日亏损停机检查（每次有新信号文件时先算一次；停机标记落盘）
    today = datetime.now(timezone.utc).strftime("%Y-%m-%d")
    if state.get("halted_date") == today:
        return
    # 持仓关闭跟踪
    check_position_closed(bn, state)
    if doc.get("kill") is True:
        if state.get("kill_seen") != state.get("current_doc_id"):
            state["kill_seen"] = state.get("current_doc_id")
            save_state(state)
            emit("kill_switch_on", doc_id=state.get("current_doc_id"))
        return
    published = int(doc.get("published_at_ms") or 0)
    if published and now_ms() - published > DOC_STALE_MS:
        log("signal doc stale, ignoring")
        return
    # 先过当日亏损线
    try:
        pnl = daily_realized_pnl(bn)
    except Exception as e:
        log(f"daily pnl check failed: {e}")
        return
    if pnl <= -DAILY_LOSS_LIMIT_USD:
        state["halted_date"] = today
        save_state(state)
        emit("halt_daily_loss", date=today, realized_pnl=str(pnl),
             limit=str(DAILY_LOSS_LIMIT_USD))
        return
    if doc.get("mode") == "test_roundtrip":
        execute_test_roundtrip(bn, rules, doc, state)
        return
    processed = state.setdefault("processed_ids", [])
    for sig in doc.get("signals") or []:
        sid = sig.get("signal_id")
        if not sid or sid in processed:
            continue
        exp = int(sig.get("expires_at_ms") or 0)
        if exp and now_ms() > exp:
            processed.append(sid)
            save_state(state)
            reject(sid, sig.get("symbol"), "signal expired")
            continue
        processed.append(sid)
        save_state(state)
        try:
            execute_signal(bn, rules, sig)
        except Exception as e:
            emit("execution_error", signal_id=sid, symbol=sig.get("symbol"),
                 detail=str(e)[:200])
        # 记录持仓跟踪
        try:
            positions = open_positions(bn)
            if positions:
                p = positions[0]
                state["open_position"] = {
                    "symbol": p["symbol"], "signal_id": sid,
                    "since_ms": now_ms()}
                save_state(state)
        except Exception:
            pass
        break  # 一仓制：一轮最多处理一条新信号


def main():
    bn = Binance()
    rules = SymbolRules(bn)
    state = load_state()
    state.setdefault("processed_ids", [])
    emit("agent_started", pid=os.getpid(),
         caps={"max_risk_usd": str(MAX_RISK_USD),
               "max_notional_usd": str(MAX_NOTIONAL_USD),
               "max_positions": MAX_OPEN_POSITIONS,
               "daily_loss_limit_usd": str(DAILY_LOSS_LIMIT_USD)})
    while True:
        try:
            cycle(bn, rules, state)
        except Exception as e:
            log(f"cycle error: {e}")
        time.sleep(POLL_SEC)


if __name__ == "__main__":
    main()
