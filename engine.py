"""指標、買賣規則與歷史回測。純計算，不碰網路。

bar = [日期字串, 開, 高, 低, 收, 成交量]
"""
BUY_AT, SELL_AT = 3, -3      # 五項條件總分的門檻（-5 ~ +5）。想改靈敏度就改這裡
WARMUP = 60                  # 前 60 根用來算 MA60，不產生訊號

RULES = ["收盤價在 20 日均線之上", "20 日均線在 60 日均線之上",
         "MACD 柱狀體大於 0", "KD：K 值大於 D 值", "RSI(14) 大於 50"]


def sma(v, n):
    out, s = [], 0.0
    for i, x in enumerate(v):
        s += x
        if i >= n:
            s -= v[i - n]
        out.append(s / n if i >= n - 1 else None)
    return out


def ema(v, n):
    k, out = 2 / (n + 1), []
    for x in v:
        out.append(x if not out else out[-1] + k * (x - out[-1]))
    return out


def rsi(c, n=14):
    out, up, dn = [None] * len(c), 0.0, 0.0
    for i in range(1, len(c)):
        g, l = max(c[i] - c[i - 1], 0), max(c[i - 1] - c[i], 0)
        if i <= n:
            up += g / n
            dn += l / n
        else:
            up, dn = (up * (n - 1) + g) / n, (dn * (n - 1) + l) / n
        if i >= n:
            out[i] = 50.0 if up + dn == 0 else 100 * up / (up + dn)
    return out


def kd(bars, n=9):
    k = d = 50.0
    ks, ds = [], []
    for i, b in enumerate(bars):
        if i >= n - 1:
            w = bars[i - n + 1:i + 1]
            hi, lo = max(x[2] for x in w), min(x[3] for x in w)
            rsv = 50.0 if hi == lo else (b[4] - lo) / (hi - lo) * 100
            k = k * 2 / 3 + rsv / 3
            d = d * 2 / 3 + k / 3
        ks.append(k)
        ds.append(d)
    return ks, ds


def atr(bars, n=14):
    """近 n 日平均每日震幅。"""
    if len(bars) < n + 1:
        return None
    t = [max(b[2], p[4]) - min(b[3], p[4]) for p, b in zip(bars[-n - 1:], bars[-n:])]
    return sum(t) / n


def analyze(bars):
    """回傳每根 K 棒的條件、分數、多空狀態，以及訊號點。"""
    c = [b[4] for b in bars]
    m20, m60 = sma(c, 20), sma(c, 60)
    dif = [a - b for a, b in zip(ema(c, 12), ema(c, 26))]
    dea = ema(dif, 9)
    hist = [a - b for a, b in zip(dif, dea)]
    r, (ks, ds) = rsi(c), kd(bars)
    state, states, scores, conds, signals = 0, [], [], [], []
    for i in range(len(bars)):
        if i < WARMUP:
            states.append(0); scores.append(None); conds.append(None)
            continue
        cond = [c[i] > m20[i], m20[i] > m60[i], hist[i] > 0, ks[i] > ds[i], r[i] > 50]
        sc = sum(1 if x else -1 for x in cond)
        new = 1 if sc >= BUY_AT else -1 if sc <= SELL_AT else state
        if new != state:
            signals.append({"i": i, "date": bars[i][0], "side": new, "price": c[i]})
        state = new
        states.append(state); scores.append(sc); conds.append(cond)
    vals = None
    if len(bars) > WARMUP:
        vals = {"ma20": m20[-1], "ma60": m60[-1], "macd": hist[-1],
                "k": ks[-1], "d": ds[-1], "rsi": r[-1], "atr": atr(bars)}
    m5, m10 = sma(c, 5), sma(c, 10)
    return {"ma5": m5, "ma10": m10, "k": ks, "d": ds, "dif": dif, "dea": dea, "hist": hist,
            "vma5": sma([b[5] for b in bars], 5), "duck": duck(bars, m5, m10, m60), "ma20": m20, "ma60": m60, "states": states, "scores": scores,
            "conds": conds, "signals": signals, "values": vals}


NOSE_MIN, NOSE_MAX = 2, 20   # 5 日線落在 10 日線之下的天數範圍（鴨鼻孔）
HOLD = 20                    # 統計鴨嘴出現後幾個交易日的漲跌


def duck(bars, m5, m10, m60):
    """老鴨頭：5、10 日線站上 60 日線（鴨頸）→ 5 日線跌破 10 日線但都守在 60 日線之上（鴨頭、鼻孔）
    → 5 日線重新站上 10 日線，且 5、10、60 日線都向上（鴨嘴張開）。"""
    events, neck, down, cross = [], None, None, None
    for i in range(65, len(bars)):
        if not (m5[i] > m60[i] and m10[i] > m60[i]):
            neck = down = cross = None
            continue
        if neck is None:
            neck = i
        if m5[i] < m10[i]:
            cross = None
            if down is None:
                down = i
            continue
        if down is not None:
            if down > neck and NOSE_MIN <= i - down <= NOSE_MAX:
                cross = (down, i)
            down = None
        if cross:
            if i - cross[1] > 3:                     # 交叉後 3 天內均線沒有轉為向上就不算
                cross = None
            elif m5[i] > m5[i - 1] and m10[i] > m10[i - 1] and m60[i] > m60[i - 5]:
                a, v = cross[0], [b[5] for b in bars]
                nose, before = v[a:cross[1]], v[max(neck, a - 10):a]
                events.append({"i": i, "from": a, "date": bars[i][0], "price": bars[i][4],
                               "dry": sum(nose) / len(nose) < sum(before) / len(before)})
                cross = None
    n = len(bars)
    stage = ("open" if events and n - 1 - events[-1]["i"] <= 2 and neck is not None and down is None else
             "nose" if down is not None and down > neck else "cross" if cross else "neck" if neck is not None else "none")
    gain = lambda i: bars[i + HOLD][4] / bars[i + 1][1] - 1
    past = [gain(e["i"]) for e in events if e["i"] + HOLD < n]
    base = [gain(i) for i in range(65, n - HOLD)]
    return {"events": events, "stage": stage, "count": len(past), "up": sum(x > 0 for x in past),
            "avg": sum(past) / len(past) if past else None, "base": sum(base) / len(base) if base else None}


def backtest(bars, signals, cost):
    """訊號隔天開盤成交、只做多、全進全出；cost = 一買一賣的總成本比例。"""
    if len(bars) <= WARMUP + 1:
        return None
    start = WARMUP + 1
    eq, peak, mdd, entry, trades = 1.0, 1.0, 0.0, None, []
    act = {s["i"] + 1: s["side"] for s in signals}
    for i in range(start, len(bars)):
        o, c = bars[i][1], bars[i][4]
        side = act.get(i)
        if side == 1 and entry is None:
            entry = o
        elif side == -1 and entry is not None:
            r = o / entry * (1 - cost) - 1
            eq *= 1 + r
            trades.append(r)
            entry = None
        now = eq * (c / entry if entry else 1)
        peak = max(peak, now)
        mdd = max(mdd, 1 - now / peak)
    total = eq * (bars[-1][4] / entry if entry else 1) - 1
    base, bpeak, bmdd = bars[start][1], 0.0, 0.0
    for b in bars[start:]:
        bpeak = max(bpeak, b[4])
        bmdd = max(bmdd, 1 - b[4] / bpeak)
    return {"from": bars[start][0], "to": bars[-1][0], "trades": len(trades),
            "wins": sum(t > 0 for t in trades), "total": total, "mdd": mdd,
            "hold": bars[-1][4] / base - 1, "hold_mdd": bmdd, "open": entry is not None}
