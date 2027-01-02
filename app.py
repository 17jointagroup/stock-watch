"""自選看盤：0050、台積電、台指期、美股、匯率。執行 python app.py 後會自動開啟瀏覽器。"""
import gzip, hashlib, hmac, json, math, os, re, secrets, socket, ssl, sys, threading, time
import urllib.error, urllib.parse, urllib.request, webbrowser
from datetime import datetime, timedelta, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import engine
import stream

PORT = int(os.environ.get("PORT", 8765))
PUBLIC = "--public" in sys.argv       # 雲端模式：固定網址，用通行碼登入
PHONE = "--phone" in sys.argv         # 手機模式：同網路的裝置可用含金鑰的連結開啟
HERE = os.path.dirname(os.path.abspath(__file__))
SAVE = os.path.join(HERE, "settings.json")
TPE = timezone(timedelta(hours=8))
UA = {"User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 Chrome/140 Safari/537.36"}

# cost：回測用的一買一賣總成本（手續費＋交易稅），請依自己的券商調整
SYMBOLS = {
    "0050": {"name": "元大台灣50", "yahoo": "0050.TW", "dp": 2, "cost": 0.00385},
    "2330": {"name": "台積電", "yahoo": "2330.TW", "dp": 0, "cost": 0.00585},
    "TX": {"name": "台指期近月", "yahoo": None, "dp": 0, "cost": 0.0002},
    "NVDA": {"name": "輝達", "yahoo": "NVDA", "dp": 2, "cost": 0.002, "every": 10},
    "MU": {"name": "美光", "yahoo": "MU", "dp": 2, "cost": 0.002, "every": 20},
    "SMCI": {"name": "美超微", "yahoo": "SMCI", "dp": 2, "cost": 0.002, "every": 20},
    "TSLA": {"name": "特斯拉", "yahoo": "TSLA", "dp": 2, "cost": 0.002, "every": 20},
    "AMZN": {"name": "亞馬遜", "yahoo": "AMZN", "dp": 2, "cost": 0.002, "every": 20},
    "AAPL": {"name": "蘋果", "yahoo": "AAPL", "dp": 2, "cost": 0.002, "every": 20},
    "GOOGL": {"name": "Google", "yahoo": "GOOGL", "dp": 2, "cost": 0.002, "every": 20},
    "META": {"name": "Meta（臉書）", "yahoo": "META", "dp": 2, "cost": 0.002, "every": 20},
    "USDTWD": {"name": "美元／台幣", "yahoo": "TWD=X", "dp": 3, "cost": 0.003, "fx": True, "every": 20},
    "USDJPY": {"name": "美元／日圓", "yahoo": "JPY=X", "dp": 2, "cost": 0.003, "fx": True, "every": 20},
    # 台幣／日圓的報價來源更新很慢，盤中改用「美元／日圓 ÷ 美元／台幣」換算
    "TWDJPY": {"name": "台幣／日圓", "yahoo": "TWDJPY=X", "dp": 4, "cost": 0.003, "fx": True, "every": 20, "cross": True},
}

# 仍完整驗證憑證；只關掉 Python 3.13 新增的額外格式檢查，台灣部分官方網站憑證過不了那一項
CTX = ssl.create_default_context()
CTX.verify_flags &= ~getattr(ssl, "VERIFY_X509_STRICT", 0)

lock = threading.RLock()
history = {s: {} for s in SYMBOLS}   # 歷史日線 {日期: bar}
live = {s: {} for s in SYMBOLS}      # 盤中累積的日線
quotes, errors, results = {}, {}, {}
settings = {"above": {}, "below": {}, "ntfy": "", "state": {}, "fired": [], "log": [], "key": ""}


def now():
    return datetime.now(TPE)


def http_json(url, body=None, timeout=20, headers=None):
    data = json.dumps(body).encode() if body is not None else None
    head = dict(UA, **({"Content-Type": "application/json"} if data else {}), **(headers or {}))
    with urllib.request.urlopen(urllib.request.Request(url, data, head), timeout=timeout, context=CTX) as r:
        return json.loads(r.read().decode("utf-8"))


def http_text(url, timeout=20):
    req = urllib.request.Request(url, headers=dict(UA, **{"Accept-Encoding": "gzip"}))
    with urllib.request.urlopen(req, timeout=timeout, context=CTX) as r:
        raw = r.read()
        return (gzip.decompress(raw) if r.headers.get("Content-Encoding") == "gzip" else raw).decode("utf-8")


class Paused(Exception):
    """FinMind 額度用完，暫停一段時間再試。"""


FINMIND_TOKEN = os.environ.get("FINMIND_TOKEN", "").strip()
finmind_until = 0.0


def finmind(dataset, sym, start, timeout=60):
    """所有 FinMind 請求都走這裡。額度用完就整體暫停 30 分鐘，不連續重試，以免被封鎖。"""
    global finmind_until
    if time.time() >= finmind_until:
        url = f"https://api.finmindtrade.com/api/v4/data?dataset={dataset}&data_id={sym}&start_date={start}"
        try:
            if FINMIND_TOKEN:
                return http_json(url, timeout=timeout, headers={"Authorization": f"Bearer {FINMIND_TOKEN}"})["data"]
            return http_json(url, timeout=timeout)["data"]
        except urllib.error.HTTPError as e:
            if e.code not in (401, 402, 403, 429):
                raise
            finmind_until = time.time() + 1800
            print(f"[資料] FinMind 回應 {e.code}，暫停 30 分鐘")
    at = datetime.fromtimestamp(finmind_until, TPE).strftime("%H:%M")
    raise Paused(f"資料來源 FinMind 的免費額度暫時用完，台灣時間 {at} 後自動重試")


def num(x):
    try:
        v = float(x)
        return v if math.isfinite(v) and v > 0 else None
    except (TypeError, ValueError):
        return None


def iso(d):
    return f"{d[:4]}-{d[4:6]}-{d[6:8]}"


# ---------- 資料來源 ----------
def yahoo(sym, rng):
    r = http_json(f"https://query1.finance.yahoo.com/v8/finance/chart/{sym}?interval=1d&range={rng}")["chart"]["result"][0]
    q, off, bars = r["indicators"]["quote"][0], r["meta"].get("gmtoffset", 0), {}
    adj = (r["indicators"].get("adjclose") or [{}])[0].get("adjclose") or q["close"]
    fx = sym.endswith("=X")
    if fx:
        off += 7200                                  # 匯率以倫敦午夜換日，加 2 小時避開夏令時間造成的日期偏移
    unit = 1000 if sym.endswith(".TW") else 1        # 台股換算成張
    for t, o, h, l, c, a, v in zip(r["timestamp"], q["open"], q["high"], q["low"], q["close"], adj, q["volume"]):
        if None in (o, h, l, c) or not a:
            continue
        d = datetime.fromtimestamp(t + off, timezone.utc).strftime("%Y-%m-%d")
        if fx and datetime.strptime(d, "%Y-%m-%d").weekday() > 4:
            continue
        f = a / c                                    # 還原除權息，避免除息日被誤判為下跌
        bars[d] = [d, o * f, h * f, l * f, c * f, (v or 0) / unit]
    return r["meta"], bars


def load_tx_history():
    start = (now() - timedelta(days=1120)).strftime("%Y-%m-%d")
    rows = finmind("TaiwanFuturesDaily", "TX", start, 90)
    best, night = {}, {}
    for r in rows:
        if r["trading_session"] == "after_market":
            night[r["date"], r["contract_date"]] = r["volume"]
    for r in rows:                                   # 每天取日盤成交量最大的月份 = 近月
        if r["trading_session"] != "position" or "/" in r["contract_date"] or not r["close"] or not r["min"]:
            continue
        if r["date"] not in best or r["volume"] > best[r["date"]]["volume"]:
            best[r["date"]] = r
    # 成交量 = 前一晚夜盤 + 日盤，和期交所即時報價的累計口徑一致
    return {d: [d, r["open"], r["max"], r["min"], r["close"], r["volume"] + night.get((d, r["contract_date"]), 0)]
            for d, r in best.items()}


unchecked = set()                                    # 還沒核對過交易日的台股


def fix_tw_days(sym, bars):
    """Yahoo 的台股日線偶爾缺一天，或多出休市日；用 FinMind 的交易日補正。"""
    first = min(bars)
    try:
        rows = finmind("TaiwanStockPrice", sym, first)
    except Exception as e:
        print(f"[資料] {sym} 交易日核對失敗，先用 Yahoo 原始資料：{e}")
        unchecked.add(sym)
        return bars
    unchecked.discard(sym)
    real = {r["date"]: r for r in rows if r["close"] and r["min"]}
    if len(real) < 0.9 * len(bars):
        return bars
    last = max(real)
    out = {d: b for d, b in bars.items() if d in real or d > last}
    days = sorted(out)
    for d, r in real.items():
        if d in out:
            continue
        near = [x for x in days if x > d][:1] or days[-1:]
        ref = real.get(near[0])
        f = out[near[0]][4] / ref["close"] if ref else 1   # 套用相鄰交易日的還原比例
        out[d] = [d, r["open"] * f, r["max"] * f, r["min"] * f, r["close"] * f, r["Trading_Volume"] / 1000]
    return out


def load_history(sym):
    y = SYMBOLS[sym]["yahoo"]
    bars = yahoo(y, "3y")[1] if y else load_tx_history()
    if y and y.endswith(".TW"):
        bars = fix_tw_days(sym, bars)
    if len(bars) < 80:
        raise ValueError("歷史資料不足")
    with lock:
        history[sym] = bars


def poll_twse():
    j = http_json("https://mis.twse.com.tw/stock/api/getStockInfo.jsp?ex_ch=tse_0050.tw%7Ctse_2330.tw&json=1&delay=0")
    seen = set()
    for m in j.get("msgArray", []):
        s = m.get("c")
        if s not in ("0050", "2330"):
            continue
        seen.add(s)
        prev = num(m.get("y"))
        price = num(m.get("z")) or num((m.get("trade") or {}).get("z")) or num(m.get("pz"))
        old = quotes.get(s)
        day = iso(m["d"])
        if not price and old and old["day"] == day:
            price = old["price"]                     # 兩次撮合之間交易所會回傳 "-"，沿用上一筆
        o, h, l = num(m.get("o")), num(m.get("h")), num(m.get("l"))
        n = now()
        is_today = day == n.strftime("%Y-%m-%d")
        hm = n.strftime("%H%M")
        if price and o and h and l:
            with lock:
                live[s][day] = [day, o, max(h, price), min(l, price), price, num(m.get("v")) or 0]
        opened = is_today and "0900" <= hm < "1330"
        put(s, price or prev, prev, o, h, l, day, f"{day} {m.get('t', '')}",
            "盤中" if opened else "收盤", opened, is_today and hm < "1335")
    if seen != {"0050", "2330"}:
        raise ValueError("證交所未回傳完整報價")


def tx_quote(market):
    j = http_json("https://mis.taifex.com.tw/futures/api/getQuoteList",
                  {"MarketType": market, "SymbolType": "F", "KindID": "1", "CID": "TXF", "ExpireMonth": "",
                   "RowSize": "全部", "PageNo": "", "SortColumn": "", "AscDesc": "A"})
    rows = [r for r in j["RtData"]["QuoteList"]
            if r["SymbolID"].startswith("TXF") and r["SymbolID"][-2:] in ("-F", "-M")
            and len(r["SymbolID"]) == 7 and num(r["CLastPrice"]) and r["CDate"] and r["CTime"]]
    if not rows:
        return None
    r = max(rows, key=lambda x: num(x["CTotalVolume"]) or 0)
    t = datetime.strptime(r["CDate"] + r["CTime"].zfill(6), "%Y%m%d%H%M%S").replace(tzinfo=TPE)
    if market == "1" and t.hour < 8:
        t += timedelta(days=1)                       # 夜盤過午夜後，CDate 仍是開盤那天
    return r, t


tx_seen = {}


def poll_tx():
    n = now()
    busy = "0" if "0830" <= n.strftime("%H%M") < "1455" else "1"
    for m in ("0", "1"):                             # 沒在交易的時段每分鐘問一次就好，減少請求
        if m == busy or time.time() - tx_seen.get(m, (0, None))[0] > 60:
            tx_seen[m] = (time.time(), tx_quote(m))
    day, night = tx_seen["0"][1], tx_seen["1"][1]
    if not day and not night:
        raise ValueError("期交所未回傳報價")
    is_night = bool(night and (not day or night[1] > day[1]))
    r, t = night if is_night else day
    p, o, h, l = (num(r[k]) for k in ("CLastPrice", "COpenPrice", "CHighPrice", "CLowPrice"))
    o, h, l = o or p, max(h or p, p), min(l or p, p)
    n = now()
    with lock:
        live["TX"] = {k: v for k, v in live["TX"].items() if not k.endswith("夜")}
        if day:
            d, dt = day
            v = [num(d[k]) for k in ("COpenPrice", "CHighPrice", "CLowPrice", "CLastPrice")]
            if all(v):
                live["TX"][iso(d["CDate"])] = [iso(d["CDate"])] + v + [num(d["CTotalVolume"]) or 0]
        if is_night:
            key = iso(r["CDate"]) + " 夜"
            live["TX"][key] = [key, o, h, l, p, num(r["CTotalVolume"]) or 0]
    opened = (n - t) < timedelta(minutes=10)
    forming = is_night or (t.date() == n.date() and n.strftime("%H%M") < "1350")
    put("TX", p, num(r["CRefPrice"]), o, h, l, iso(r["CDate"]), t.strftime("%Y-%m-%d %H:%M:%S"),
        ("夜盤" if is_night else "日盤") + ("" if opened else "已收"), opened, forming,
        r["DispCName"] + ("（夜盤）" if is_night else ""))


ticked = {}                                          # {標的: 最後一次收到推送的時間}
spans = {}                                           # {標的: (當天交易開始, 結束)}，推送只收這段時間的價格
checked = {}                                         # {標的: 最後一次重算指標的時間}


def streaming(sym):
    return time.time() - ticked.get(sym, 0) < 20


def on_tick(m):
    """收到一則推送：更新價格與當天 K 棒；指標每 10 秒重算一次就好。"""
    sym = next((s for s, c in SYMBOLS.items() if c["yahoo"] == m.get(1) and not c.get("cross")), None)
    price, ms = num(m.get(2)), m.get(3)
    if not sym or not price or not ms or m.get(7, 0) != 1:       # 盤前盤後的價格不混進正常交易
        return
    t = datetime.fromtimestamp(ms / 1000, TPE).strftime("%Y-%m-%d %H:%M:%S")
    price = round(price, 4)
    start, end = spans.get(sym, (0, 0))
    if not start <= ms / 1000 <= end:                # 換日時先等一般查詢建立新的 K 棒
        return
    with lock:
        q = quotes.get(sym)
        bar = live[sym].get(q["day"]) if q else None
        if not bar or not q["forming"] or t < q["time"]:         # 新的交易日要先由一般查詢建立
            return
        ticked[sym] = time.time()
        q.update(price=price, time=t, opened=True, fetched=time.time(),
                 session="交易中" if SYMBOLS[sym].get("fx") else "盤中")
        hi, lo = num(m.get(10)) or price, num(m.get(11)) or price
        bar[4], bar[2], bar[3] = price, max(bar[2], hi, price), min(bar[3], lo, price)
        q["high"], q["low"] = bar[2], bar[3]
        if m.get(9, 0) > 0:
            bar[5] = m[9] / (1000 if m[1].endswith(".TW") else 1)
        check_price(sym)
        if time.time() - checked.get(sym, 0) > 10:
            checked[sym] = time.time()
            evaluate(sym)
        if sym in ("USDJPY", "USDTWD"):
            cross_tick()


def cross_rate():
    """由兩個美元匯率換算台幣／日圓：(價格, 昨收, 開盤, 時間, 日期)。兩邊不是同一天時不換算。"""
    j, t = quotes.get("USDJPY"), quotes.get("USDTWD")
    if not j or not t or j["day"] != t["day"] or not all(x[k] for x in (j, t) for k in ("price", "prev", "open")):
        return None
    return (round(j["price"] / t["price"], 5), j["prev"] / t["prev"], j["open"] / t["open"],
            max(j["time"], t["time"]), j["day"])


def cross_note(price):
    return f"1 日圓＝{1 / price:.4f} 台幣"


def cross_tick():
    c, q = cross_rate(), quotes.get("TWDJPY")
    bar = live["TWDJPY"].get(q["day"]) if q else None
    if not c or not bar or c[4] != q["day"] or not q["forming"]:
        return
    price = c[0]
    ticked["TWDJPY"] = time.time()
    q.update(price=price, time=c[3], opened=True, session="交易中", fetched=time.time(), note=cross_note(price))
    bar[4], bar[2], bar[3] = price, max(bar[2], price), min(bar[3], price)
    q["high"], q["low"] = bar[2], bar[3]
    check_price("TWDJPY")
    if time.time() - checked.get("TWDJPY", 0) > 10:
        checked["TWDJPY"] = time.time()
        evaluate("TWDJPY")


def poll_cross():
    """日線與當天高低取自 Yahoo，價格與昨收用換算值。"""
    sym = "TWDJPY"
    meta, bars = yahoo(SYMBOLS[sym]["yahoo"], "5d")
    with lock:
        c = cross_rate()
        if not c:
            raise OSError("等待美元匯率")
        price, prev, o, stamp, day = c
        b = bars.get(day)
        seen = live[sym].get(day) or [day, o, price, price, price, 0]
        h = max(o, price, seen[2], b[2] if b else 0)
        l = min(o, price, seen[3], b[3] if b else price)
        bars[day] = [day, o, h, l, price, 0]
        live[sym].update(bars)
        legs = quotes["USDJPY"], quotes["USDTWD"]
        opened = any(x["opened"] for x in legs)
        put(sym, price, prev, o, h, l, day, stamp, "交易中" if opened else "休市", opened,
            all(x["forming"] for x in legs), cross_note(price))


def stream_loop():
    """維持推送連線。斷線或無法使用時，一般查詢會自動恢復原本的頻率。"""
    names = [c["yahoo"] for s, c in SYMBOLS.items() if c["yahoo"] and not c.get("cross") and (PUBLIC or not c["yahoo"].endswith(".TW"))]
    wait = 5
    while True:
        ws = None
        try:
            ws = stream.Stream(CTX, names)
            sent, quiet = time.time(), 0
            while True:
                try:
                    m = ws.read()
                    quiet = 0
                    if m:
                        wait = 5
                        on_tick(m)
                except TimeoutError:                 # 休市時沒有報價是正常的，久一點再重連
                    quiet += 1
                    if quiet > 20:
                        raise OSError("推送長時間沒有資料")
                if time.time() - sent > 30:
                    ws.subscribe()
                    sent = time.time()
        except Exception as e:
            print(f"[推送] {type(e).__name__}: {e}，{wait} 秒後重連")
        finally:
            if ws:
                ws.close()
        time.sleep(wait)
        wait = min(wait * 2, 300)


def poll_yahoo(sym):
    fx = SYMBOLS[sym].get("fx")
    meta, bars = yahoo(SYMBOLS[sym]["yahoo"], "5d")
    days = sorted(bars)
    reg = meta["currentTradingPeriod"]["regular"]
    ts, off = time.time(), meta["gmtoffset"] + (7200 if fx else 0)
    today = datetime.fromtimestamp(reg["start"] + off, timezone.utc).strftime("%Y-%m-%d")
    opened = ts - meta["regularMarketTime"] < 900 if fx else reg["start"] <= ts < reg["end"]
    d = days[-1]
    spans[sym] = (reg["start"], reg["end"])
    price = meta["regularMarketPrice"]
    with lock:
        live[sym].update(bars)
    label = ("交易中" if opened else "休市") if fx else ("盤中" if opened else "收盤")
    ext = meta.get("fulldayPrice")
    note = None
    if not fx and not opened and ext and abs(ext - price) > 0.005:
        note = f"盤前／盤後 {ext:.2f}"
    b = bars[d]
    prev = bars[days[-2]][4] if len(days) > 1 else None
    pct = meta.get("regularMarketChangePercent")
    if isinstance(pct, (int, float)):
        prev = price / (1 + pct / 100)
    stamp = datetime.fromtimestamp(meta["regularMarketTime"], TPE).strftime("%Y-%m-%d %H:%M:%S")
    put(sym, price, prev, b[1], meta.get("regularMarketDayHigh") or b[2],
        meta.get("regularMarketDayLow") or b[3], d, stamp, label, opened, d == today and ts < reg["end"], note)


def poll_tw_cloud(sym):
    """雲端版：證交所不接受雲端主機連線，改用 Yahoo 的台股報價。"""
    r = http_json(f"https://query1.finance.yahoo.com/v8/finance/chart/{SYMBOLS[sym]['yahoo']}?interval=1d&range=5d")
    r = r["chart"]["result"][0]
    m, q = r["meta"], r["indicators"]["quote"][0]
    date = lambda t: datetime.fromtimestamp(t, TPE).strftime("%Y-%m-%d")
    price, t = m["regularMarketPrice"], m["regularMarketTime"]
    day, ts, reg = date(t), time.time(), m["currentTradingPeriod"]["regular"]
    spans[sym] = (reg["start"], reg["end"])
    prev = price / (1 + (m.get("regularMarketChangePercent") or 0) / 100)
    h, l = m.get("regularMarketDayHigh") or price, m.get("regularMarketDayLow") or price
    o = next((x for x, k in zip(q["open"], r["timestamp"]) if x and date(k) == day), None)
    with lock:                                       # 當天收盤價偶爾是空的，用最新成交價補上
        live[sym][day] = [day, o or min(max(prev, l), h), max(h, price), min(l, price), price,
                          (m.get("regularMarketVolume") or 0) / 1000]
    opened = reg["start"] <= ts < reg["end"] + 1500 and ts - t < 2400
    put(sym, price, prev, o, h, l, day, datetime.fromtimestamp(t, TPE).strftime("%Y-%m-%d %H:%M:%S"),
        "盤中" if opened else "收盤", opened, day == date(ts) and ts < reg["end"] + 1500, "報價可能延遲")


def poll_tx_cloud():
    """雲端版：期交所不接受雲端主機連線，改用 FinMind 的每日行情，只有收盤資料。"""
    start = (now() - timedelta(days=20)).strftime("%Y-%m-%d")
    rows = [r for r in finmind("TaiwanFuturesDaily", "TX", start)
            if "/" not in r["contract_date"] and r["close"] and r["min"]]
    days = [r for r in rows if r["trading_session"] == "position"]
    if not days:
        raise ValueError("沒有台指期資料")
    last = max(r["date"] for r in days)
    d = max((r for r in days if r["date"] == last), key=lambda r: r["volume"])
    after = [r for r in rows if r["trading_session"] == "after_market" and r["date"] > last]
    before = [r["volume"] for r in rows if r["trading_session"] == "after_market"
              and (r["date"], r["contract_date"]) == (last, d["contract_date"])]
    bars = {last: [last, d["open"], d["max"], d["min"], d["close"], d["volume"] + sum(before)]}
    r = d
    if after:                                        # 夜盤的日期是下一個交易日
        r = max(after, key=lambda x: x["volume"])
        key = last + " 夜"
        bars[key] = [key, r["open"], r["max"], r["min"], r["close"], r["volume"]]
    with lock:
        live["TX"] = {k: v for k, v in live["TX"].items() if not k.endswith("夜")}
        live["TX"].update(bars)
    put("TX", r["close"], r["close"] - r["spread"], r["open"], r["max"], r["min"], last,
        last + (" 夜盤" if after else " 13:45"), "收盤", False, bool(after), "只有收盤資料，沒有即時報價")


def parse_yahoo_tx(html):
    """從 Yahoo 奇摩台指期近一的公開頁面取出報價。"""
    i = html.find('"symbolName":"台指期近一"')
    if i < 0:
        raise ValueError("Yahoo 奇摩頁面格式改變")
    before, after = html[max(0, i - 3000):i], html[i:i + 600]

    def raw(key):
        m = re.findall(rf'"{key}":\{{"raw":"(-?[\d.]+)"', before)
        return num(m[-1]) if m else None
    v = {k: raw(n) for k, n in (("price", "price"), ("open", "regularMarketOpen"), ("high", "regularMarketDayHigh"),
                                ("low", "regularMarketDayLow"), ("prev", "regularMarketPreviousClose"))}
    t = re.findall(r'"regularMarketTime":"([\d-]+T[\d:]+)(?:\.\d+)?Z"', before)
    vol = re.search(r'"volume":"(\d+)"', after)
    if not v["price"] or not t:
        raise ValueError("Yahoo 奇摩沒有台指期報價")
    v["time"] = datetime.strptime(t[-1], "%Y-%m-%dT%H:%M:%S").replace(tzinfo=timezone.utc).astimezone(TPE)
    v["volume"] = num(vol.group(1)) if vol else 0
    return v


def poll_tx_yahoo():
    """雲端版台指期：Yahoo 奇摩公開頁面（日盤、夜盤）；讀不到時退回 FinMind 收盤資料。"""
    try:
        v = parse_yahoo_tx(http_text("https://tw.stock.yahoo.com/future/WTX&"))
    except Exception as e:
        print(f"[資料] Yahoo 奇摩台指期讀取失敗，改用收盤資料：{type(e).__name__}: {e}")
        return poll_tx_cloud()
    t, p = v["time"], v["price"]
    o, h, l = v["open"] or p, max(v["high"] or p, p), min(v["low"] or p, p)
    is_night = t.hour >= 15 or t.hour < 8
    day = (t - timedelta(days=1) if t.hour < 8 else t).strftime("%Y-%m-%d")
    key = day + (" 夜" if is_night else "")
    n = now()
    with lock:                                       # 已有正式日線的日子以歷史資料為準
        live["TX"] = {k: b for k, b in live["TX"].items() if not k.endswith("夜") and k not in history["TX"]}
        if key not in history["TX"]:
            live["TX"][key] = [key, o, h, l, p, v["volume"] or 0]
    opened = (n - t) < timedelta(minutes=10)
    put("TX", p, v["prev"], o, h, l, day, t.strftime("%Y-%m-%d %H:%M:%S"),
        ("夜盤" if is_night else "日盤") + ("" if opened else "已收"), opened,
        is_night or (t.date() == n.date() and n.strftime("%H%M") < "1350"), "報價來源 Yahoo 奇摩")


def put(sym, price, prev, o, h, l, day, stamp, session, opened, forming, note=None):
    if not price:
        return
    with lock:
        old = quotes.get(sym)
        if old and streaming(sym) and old["day"] == day and old["time"] > stamp:   # 推送比查詢新，保留推送的價格
            price, stamp, opened, session = old["price"], old["time"], True, old["session"]
            bar = live[sym].get(day)
            if bar:
                bar[4], bar[2], bar[3] = price, max(bar[2], price), min(bar[3], price)
        checked[sym] = time.time()
        quotes[sym] = {"price": price, "prev": prev, "open": o, "high": h, "low": l, "day": day,
                       "time": stamp, "session": session, "opened": opened, "forming": forming, "note": note,
                       "fetched": time.time()}
    evaluate(sym)


# ---------- 訊號與提醒 ----------
def merged(sym):
    d = dict(history[sym])
    d.update(live[sym])
    return [d[k] for k in sorted(d)]


def check_price(sym):
    with lock:
        q, name = quotes[sym], SYMBOLS[sym]["name"]
        for kind, hit in (("above", lambda p, x: p >= x), ("below", lambda p, x: p <= x)):
            x = settings[kind].get(sym)
            if x and hit(q["price"], x):
                settings[kind].pop(sym)              # 每個到價提醒只響一次
                alert(sym, "price", f"{name} {'漲到' if kind == 'above' else '跌到'} {fmt(sym, q['price'])}",
                      f"你設定的{'上限' if kind == 'above' else '下限'}是 {fmt(sym, x)}")


def evaluate(sym):
    check_price(sym)
    with lock:
        q, name = quotes[sym], SYMBOLS[sym]["name"]
        if not history[sym]:
            return
        bars = merged(sym)
        full = engine.analyze(bars)
        forming = q["forming"] and bars[-1][0][:10] == q["day"]   # 開盤前當天還沒有 K 棒
        done_n = len(bars) - (1 if forming else 0)
        done = engine.analyze(bars[:done_n]) if forming else full
        closed, cur = done["states"][-1], full["states"][-1]
        results[sym] = {"bars": bars, "a": full, "forming": forming, "closed": closed,
                        "bt": engine.backtest(bars[:done_n], done["signals"], SYMBOLS[sym]["cost"])}
        why = "、".join(r for r, ok in zip(engine.RULES, full["conds"][-1]) if ok == (cur == 1))
        if forming and cur != closed:
            key = f"{sym}|{bars[-1][0]}|{cur}"
            if key not in settings["fired"]:
                settings["fired"] = settings["fired"][-200:] + [key]
                alert(sym, "buy" if cur == 1 else "sell",
                      f"{name} 盤中出現{side(cur)}訊號 {fmt(sym, q['price'])}",
                      f"{'符合' if cur == 1 else '不符'}：{why}。尚未收盤，訊號可能消失")
        last = settings["state"].get(sym)
        if last != closed:
            settings["state"][sym] = closed
            if last is not None and done["signals"]:
                s = done["signals"][-1]
                alert(sym, "buy" if closed == 1 else "sell", f"{name} {side(closed)}訊號確認 {fmt(sym, s['price'])}",
                      f"以 {s['date']} 收盤價計算，五項條件已達門檻")
            save()
        for e in full["duck"]["events"]:             # 鴨嘴：盤中先提醒，收盤仍成立再提醒一次
            if e["i"] < len(bars) - 4:
                continue
            open_bar = forming and e["i"] == len(bars) - 1
            key = f"{sym}|{e['date']}|duck|{'live' if open_bar else 'close'}"
            if key in settings["fired"]:
                continue
            settings["fired"] = settings["fired"][-200:] + [key]
            alert(sym, "duck", f"{name} {'盤中出現' if open_bar else '確認'}鴨嘴型態 {fmt(sym, e['price'])}",
                  f"{e['date']}：5 日線重新站上 10 日線，5、10、60 日線都向上" + ("" if SYMBOLS[sym].get("fx") else "，")
                  + ("" if SYMBOLS[sym].get("fx") else f"回檔期間{'量縮' if e['dry'] else '沒有量縮'}") + ("。尚未收盤，型態可能消失" if open_bar else ""))


def side(s):
    return "買進" if s == 1 else "賣出"


def fmt(sym, v):
    return f"{v:,.{SYMBOLS[sym]['dp']}f}"


def alert(sym, kind, title, body):
    with lock:
        n = settings["log"][-1]["id"] + 1 if settings["log"] else 1
        settings["log"] = settings["log"][-199:] + [
            {"id": n, "sym": sym, "kind": kind, "title": title, "body": body, "time": now().strftime("%m/%d %H:%M:%S")}]
        save()
    print(f"[提醒] {title}｜{body}")
    if settings["ntfy"]:
        threading.Thread(target=push, args=(settings["ntfy"], title, body), daemon=True).start()


def push(topic, title, body):
    try:
        http_json("https://ntfy.sh/", {"topic": topic, "title": title, "message": body})
        errors.pop("手機推播", None)
    except Exception as e:
        errors["手機推播"] = str(e)


def save():
    with lock:
        tmp = SAVE + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(settings, f, ensure_ascii=False, indent=1)
        os.replace(tmp, SAVE)


# 正在看的那一檔優先更新（秒）。證交所網站本身 5 秒才更新，不加快；Yahoo 台指期要讀整個網頁，最快 10 秒
QUICK = dict({s: 2 for s, c in SYMBOLS.items() if "every" in c},
             **({"TX": 10, "0050": 3, "2330": 3} if PUBLIC else {"TX": 2}))
OPENING = {"0844", "0845", "0859", "0900", "1459", "1500", "2129", "2130", "2229", "2230"}
viewing = {}                                         # {標的: 最後一次有人在看的時間}
calm_until = {}                                      # 出錯後先恢復一般速度的期限


def interval(label, syms, slow, fast):
    if not any(quotes.get(s, {}).get("opened") for s in syms):
        return min(slow, 10) if now().strftime("%H%M") in OPENING else slow
    if all(streaming(s) for s in syms):              # 推送正常時，查詢只用來核對開高低與成交量
        return 60
    t = time.time()
    if t >= calm_until.get(label, 0):
        for s in syms:
            if s in QUICK and t - viewing.get(s, 0) < 12:
                fast = min(fast, QUICK[s])
    return fast


def loop(label, fn, syms, slow=60, fast=5):
    fails = 0
    while True:
        try:
            fn()
            errors.pop(label, None)
            fails = 0
            t = time.time()
            while time.time() - t < interval(label, syms, slow, fast):
                time.sleep(0.4)
            continue
        except Paused as e:
            errors[label] = str(e)
            wait = max(finmind_until - time.time(), 0) + 5
        except Exception as e:
            fails += 1
            errors[label] = f"{type(e).__name__}: {e}"
            calm_until[label] = time.time() + 900
            wait = min(10 * 2 ** min(fails, 5), 300)
        time.sleep(wait)


def start_later(sec, fn, *args):
    t = threading.Timer(sec, fn, args)
    t.daemon = True
    t.start()


def history_loop(sym):
    while True:
        try:
            load_history(sym)
            errors.pop(f"{SYMBOLS[sym]['name']}歷史資料", None)
            if sym in quotes:
                evaluate(sym)
            wait = 3600 if sym in unchecked else 6 * 3600
        except Paused as e:
            if not history[sym]:                     # 已由瀏覽器補上時就不必再顯示錯誤
                errors[f"{SYMBOLS[sym]['name']}歷史資料"] = str(e)
            wait = max(finmind_until - time.time(), 0) + 5
        except Exception as e:
            errors[f"{SYMBOLS[sym]['name']}歷史資料"] = f"{type(e).__name__}: {e}"
            wait = 120
        time.sleep(wait)


# ---------- 網頁 ----------
def need_tx():
    """雲端版缺台指期日線時，告訴瀏覽器要補哪一天（"any" = 全部都缺）。"""
    if not PUBLIC:
        return None
    if not history["TX"]:
        return "any"
    q = quotes.get("TX")
    if q and not (q["forming"] and q["session"].startswith("日盤")):
        if q["day"] not in history["TX"] and q["day"] not in live["TX"]:
            return q["day"]
    return None


def accept_tx(rows):
    """接收使用者自己的瀏覽器抓來的台指期日線，逐筆檢查後才採用。"""
    if not isinstance(rows, list) or not 80 <= len(rows) <= 1200:
        raise ValueError("筆數不正確")
    bars = {}
    for r in rows:
        d, v = r[0], [float(x) for x in r[1:6]]
        datetime.strptime(d, "%Y-%m-%d")
        o, h, l, c, vol = v
        if not all(math.isfinite(x) for x in v) or not (0 < l <= min(o, c) <= max(o, c) <= h < 1e6) or vol < 0:
            raise ValueError("資料內容不正確")
        bars[d] = [d, o, h, l, c, vol]
    with lock:
        if history["TX"] and max(bars) <= max(history["TX"]):
            return
        history["TX"] = bars
        errors.pop("台指期近月歷史資料", None)
        if "TX" in quotes:
            evaluate("TX")


def state_json():
    with lock:
        out = []
        for s, cfg in SYMBOLS.items():
            q, r = quotes.get(s), results.get(s)
            item = {"sym": s, "name": cfg["name"], "dp": cfg["dp"], "fx": bool(cfg.get("fx")), "quote": q,
                    "above": settings["above"].get(s), "below": settings["below"].get(s)}
            if q:
                item["age"] = time.time() - q["fetched"]
                item["stream"] = streaming(s)
            if r:
                a = r["a"]
                item.update(state=a["states"][-1], score=a["scores"][-1], conds=a["conds"][-1], values=a["values"],
                            duck={k: v for k, v in a["duck"].items() if k != "events"},
                            duck_last=a["duck"]["events"][-1] if a["duck"]["events"] else None,
                            closed=r["closed"], forming=r["forming"], signal=a["signals"][-1] if a["signals"] else None)
            out.append(item)
        return {"now": now().strftime("%H:%M:%S"), "items": out, "rules": engine.RULES, "log": settings["log"][-50:],
                "ntfy": settings["ntfy"], "errors": dict(errors), "need_tx": need_tx()}


def short(v):
    """數字留 6 位有效數字以上即可，減少傳輸量。"""
    if isinstance(v, float):
        return round(v, 2 if abs(v) >= 1000 else 4)
    return [short(x) for x in v] if isinstance(v, (list, tuple)) else v


def bars_json(sym):
    with lock:
        r = results.get(sym)
        if not r:
            return {}
        a = r["a"]
        lines = {k: short(a[k]) for k in ("ma5", "ma10", "ma20", "ma60", "vma5", "k", "d", "dif", "dea", "hist")}
        return {"bars": short(r["bars"]), **lines, "signals": a["signals"], "duck": a["duck"]["events"],
                "backtest": r["bt"], "cost": SYMBOLS[sym]["cost"]}


def update_settings(b):
    with lock:
        if b.get("sym") in SYMBOLS:
            for k in ("above", "below"):
                v = num(b.get(k))
                settings[k].pop(b["sym"], None)
                if v:
                    settings[k][b["sym"]] = v
        if "ntfy" in b:
            t = str(b["ntfy"]).strip()
            if t and not (len(t) <= 64 and all(c.isascii() and (c.isalnum() or c in "-_") for c in t)):
                raise ValueError("推播代號只能用英文、數字、- 和 _")
            settings["ntfy"] = t
        save()
    if b.get("test"):
        alert("", "test", "測試提醒", "看得到這則就代表提醒正常")


CODE = os.environ.get("ACCESS_CODE", "").strip()
login_fails = []
LOGIN = """<!doctype html><html lang="zh-Hant"><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">
<meta name="robots" content="noindex"><title>看盤</title><style>:root{color-scheme:light dark}body{font:17px/1.6 "PingFang TC","Microsoft JhengHei UI",sans-serif;max-width:320px;margin:18vh auto 0;padding:0 20px}
input,button{font:inherit;width:100%;box-sizing:border-box;padding:10px;margin-top:10px;border-radius:8px;border:1px solid #888}</style>
<form method="post" action="/login"><label for="c">通行碼</label><input id="c" name="code" type="password" autocomplete="current-password" required autofocus>
<button>進入看盤</button><p role="alert">{msg}</p></form></html>"""


def session():
    return hmac.new(CODE.encode(), b"stock-watch-session", hashlib.sha256).hexdigest()


class Web(BaseHTTPRequestHandler):
    def log_message(self, *a):
        pass

    def reply(self, code, body, kind="application/json"):
        self.send_response(code)
        if len(body) > 1000 and "gzip" in self.headers.get("Accept-Encoding", ""):
            body = gzip.compress(body, 4)            # 省手機流量
            self.send_header("Content-Encoding", "gzip")
        self.send_header("Content-Type", kind + "; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("Referrer-Policy", "no-referrer")
        if getattr(self, "new_key", False):
            self.send_header("Set-Cookie", f"k={settings['key']}; Max-Age=31536000; Path=/; HttpOnly; SameSite=Lax")
        self.end_headers()
        self.wfile.write(body)

    def is_local(self):
        return (self.client_address[0] == "127.0.0.1"
                and self.headers.get("Host") in (f"127.0.0.1:{PORT}", f"localhost:{PORT}"))

    def ok_host(self):                               # 本機直接放行；其他裝置必須帶正確金鑰
        self.new_key = False
        path, _, query = self.path.partition("?")
        self.path, self.query = path, query
        if PUBLIC:
            if path == "/healthz" or self.logged_in():
                return True
            if self.command == "GET" and path == "/":
                self.reply(200, LOGIN.replace("{msg}", "").encode(), "text/html")
            else:
                self.reply(401, b"{}")
            return False
        if self.is_local():
            return True
        key = settings["key"]
        if PHONE and key:
            given = query[2:] if query.startswith("k=") else ""
            if hmac.compare_digest(given.encode(), key.encode()):
                self.new_key = True
                return True
            for c in self.headers.get("Cookie", "").split(";"):
                if hmac.compare_digest(c.strip().encode(), f"k={key}".encode()):
                    return True
        self.reply(403, "連結不正確或已失效，請重新掃描電腦畫面上的 QR code。".encode(), "text/plain")

    def logged_in(self):
        return any(hmac.compare_digest(c.strip().encode(), f"s={session()}".encode())
                   for c in self.headers.get("Cookie", "").split(";"))

    def login(self):
        global login_fails
        t = time.time()
        with lock:
            login_fails = [x for x in login_fails if t - x < 600]
            blocked = len(login_fails) >= 10
        n = min(int(self.headers.get("Content-Length") or 0), 1000)
        code = urllib.parse.parse_qs(self.rfile.read(n).decode("utf-8", "replace")).get("code", [""])[0]
        if not blocked and hmac.compare_digest(code.strip().encode(), CODE.encode()):
            self.send_response(303)
            self.send_header("Location", "/")
            self.send_header("Set-Cookie", f"s={session()}; Max-Age=31536000; Path=/; HttpOnly; Secure; SameSite=Lax")
            self.send_header("Content-Length", "0")
            return self.end_headers()
        if not blocked:
            with lock:
                login_fails.append(t)
        self.reply(429 if blocked else 401, LOGIN.replace(
            "{msg}", "錯誤次數過多，請 10 分鐘後再試" if blocked else "通行碼不正確").encode(), "text/html")

    def do_HEAD(self):
        self.send_response(200)
        self.end_headers()

    def do_GET(self):
        if not self.ok_host():
            return
        p = self.path
        if p == "/":
            with open(os.path.join(HERE, "index.html"), "rb") as f:
                return self.reply(200, f.read(), "text/html")
        if p == "/healthz":
            return self.reply(200, f"ok 版本 15 推送中 {sum(map(streaming, SYMBOLS))} 檔".encode(), "text/plain")
        if p == "/qrcode.js":
            with open(os.path.join(HERE, "qrcode.js"), "rb") as f:
                return self.reply(200, f.read(), "text/javascript")
        if p == "/api/phone":                        # 金鑰只給電腦本機的畫面
            links = phone_links() if PHONE and self.is_local() else []
            return self.reply(200, json.dumps({"on": PHONE, "local": self.is_local() and not PUBLIC,
                                               "links": links}).encode())
        if p == "/api/state":
            if self.query[2:] in SYMBOLS:
                viewing[self.query[2:]] = time.time()
            return self.reply(200, json.dumps(state_json()).encode())
        if p.startswith("/api/bars/") and p[10:] in SYMBOLS:
            return self.reply(200, json.dumps(bars_json(p[10:])).encode())
        self.reply(404, b"{}")

    def do_POST(self):
        if PUBLIC and self.path == "/login":
            return self.login()
        if not self.ok_host():
            return
        if self.path not in ("/api/settings", "/api/tx-history") or self.headers.get("Content-Type") != "application/json":
            return self.reply(404, b"{}")
        try:
            big = self.path == "/api/tx-history" and PUBLIC
            body = json.loads(self.rfile.read(min(int(self.headers["Content-Length"]), 200000 if big else 10000)))
            accept_tx(body) if big else update_settings(body)
            self.reply(200, json.dumps(state_json()).encode())
        except Exception as e:
            self.reply(400, json.dumps({"error": str(e)}).encode())


class Server(ThreadingHTTPServer):
    allow_reuse_address = os.name != "nt"
    daemon_threads = True

    def server_bind(self):
        if os.name == "nt":                          # Windows 上避免重複啟動兩份
            self.socket.setsockopt(socket.SOL_SOCKET, socket.SO_EXCLUSIVEADDRUSE, 1)
        super().server_bind()


def phone_links():
    """家中 Wi-Fi 的位址，以及 Tailscale 的位址（若有安裝）。"""
    ips = []
    for target in ("8.8.8.8", "100.100.100.100"):    # 只查詢會走哪張網卡，不會送出資料
        try:
            with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as k:
                k.connect((target, 53))
                ips.append(k.getsockname()[0])
        except OSError:
            pass
    try:
        ips += socket.gethostbyname_ex(socket.gethostname())[2]
    except OSError:
        pass
    out = {}
    for ip in ips:
        a, b = (int(x) for x in ip.split(".")[:2])
        kind = "away" if a == 100 and 64 <= b < 128 else "home"
        if a not in (0, 127, 169):
            out.setdefault(kind, f"http://{ip}:{PORT}/?k={settings['key']}")
    return [{"kind": k, "url": out[k]} for k in ("home", "away") if k in out]


def running():
    try:
        socket.create_connection(("127.0.0.1", PORT), 1).close()
        return True
    except OSError:
        return False


def main():
    url = f"http://127.0.0.1:{PORT}/"
    if not PUBLIC and running():
        print("看盤程式已經在執行。要切換一般／手機模式，請先關掉另一個黑色視窗再重新啟動。")
        return webbrowser.open(url)
    srv = Server(("0.0.0.0" if PHONE or PUBLIC else "127.0.0.1", PORT), Web)
    if os.path.exists(SAVE):
        try:
            with open(SAVE, encoding="utf-8") as f:
                settings.update(json.load(f))
        except ValueError:
            os.replace(SAVE, SAVE + ".bad")
            print("settings.json 損壞，已改名保留並使用預設值。")
    if PUBLIC:
        if len(CODE) < 8:
            sys.exit("請設定環境變數 ACCESS_CODE（至少 8 個字元）作為登入通行碼。")
        settings["ntfy"] = os.environ.get("NTFY_TOPIC", "") or settings["ntfy"]
    if PHONE and not settings["key"]:
        settings["key"] = secrets.token_urlsafe(12)
        save()
    for i, s in enumerate(SYMBOLS):                  # 錯開啟動，避免同時對同一來源送出大量請求
        start_later(i * 0.7, history_loop, s)
    taiwan = (("元大台灣50報價", lambda: poll_tw_cloud("0050"), ("0050",), 60, 10),
              ("台積電報價", lambda: poll_tw_cloud("2330"), ("2330",), 60, 10),
              ("台指期報價", poll_tx_yahoo, ("TX",), 300, 30)) if PUBLIC else (
              ("證交所", poll_twse, ("0050", "2330")), ("期交所", poll_tx, ("TX",), 60, 3))
    for a in taiwan:
        threading.Thread(target=loop, args=a, daemon=True).start()
    for i, (s, cfg) in enumerate((k, v) for k, v in SYMBOLS.items() if "every" in v):
        start_later(i * 0.7 + (1.5 if cfg.get("cross") else 0), loop, cfg["name"] + "報價", poll_cross if cfg.get("cross") else lambda s=s: poll_yahoo(s), (s,), 60, cfg["every"])
    threading.Thread(target=stream_loop, daemon=True).start()
    print(f"看盤程式執行中：{url}\n關閉這個視窗就會停止報價與提醒。")
    if PHONE:
        print("手機模式已開啟。用 iPhone 相機掃描電腦畫面右側的 QR code。")
    if not PUBLIC and "--no-browser" not in sys.argv:
        webbrowser.open(url)
    try:
        srv.serve_forever()
    except KeyboardInterrupt:
        pass


if __name__ == "__main__":
    main()
