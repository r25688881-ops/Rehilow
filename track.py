"""長期追蹤與驗證：把每日『偏多/偏空』名單變成可驗證的紙上交易，輸出 track_state.json（程式用）與 track.json（網頁用）。

兩件事，互相獨立：
 A. 紙上交易（回答「照著做會賺多少」）—— 同時跑兩組，方便對照：
      「過濾」組：大盤（加權指數）收盤在季線(60 日均線)下方時，暫停買進新股票；持股照常管理。
      「不過濾」組：不看大盤，名單出現就買。
    - 收盤後出訊號，隔日『開盤價』成交。含手續費 0.1425%×2 + 證交稅 0.3%。
    - 最多同時持有 MAX_POS 檔，等權；只做多（偏空名單用來當賣出訊號與反向驗證）。
 B. 前瞻記分卡（回答「建議準不準」）
    - 名單上每一檔，記下隔日開盤進場後 1/5/10/20 日的報酬，並扣掉同期『母體等權平均』得到超額報酬。
    - 另外依『當天大盤在季線上或下』分開統計，看訊號在哪種行情有效。
    - 第一次執行會用歷史資料『重播』（標記為回補）；之後每天新增的才是『實盤前瞻』。兩者分開統計。

用法：python track.py        # 增量
      python track.py --reset # 砍掉重來
"""
import bisect
import csv
import datetime as dt
import json
import os
import sys

from common import ROOT, write_json
import stock_signals as ss

try:
    import backtest as bt
except ImportError:
    import importlib
    bt = importlib.import_module("回測")

STATE = os.path.join(ROOT, "track_state.json")   # 完整狀態（每筆名單與前瞻報酬），程式自己讀
UIFILE = os.path.join(ROOT, "track.json")        # 精簡版，網頁讀
TAIEX = os.path.join(ROOT, "taiex.csv")
VERSION = 3
MAX_POS = 10          # 同時最多持股檔數（每檔 1/MAX_POS 資金）
STOP = 0.08           # 停損：收盤跌破成本 8%
TRAIL = 0.10          # 移動停利：自持有期間最高收盤回落 10%
MAX_HOLD = 20         # 最長持有交易日
COOLDOWN = 5          # 賣出後 5 日內不再買回同一檔
FEE = 0.001425        # 買、賣各一次（未計券商折讓，偏保守）
TAX = 0.003           # 賣出證交稅
REGIME_MA = 60        # 大盤季線
WINDOWS = (1, 5, 10, 20)
BM_MIN_VALUE = 1e8    # 母體基準：前一日成交值 ≥ 1 億的股票
PRIMARY = "filter"
SIMS = ("filter", "base", "mom", "momb")   # 反轉+濾網／反轉不濾／動能+濾網／動能不濾
FILTERED = ("filter", "mom")
MOM_SIMS = ("mom", "momb")
BLOCK_MSG = "大盤在季線下方，暫停買進新股票"


def new_sim():
    return {"pending": {"buy": [], "sell": []}, "open": [], "trades": [], "eq": []}


def fresh():
    return {"version": VERSION,
            "params": {"max_pos": MAX_POS, "stop": STOP, "trail": TRAIL, "max_hold": MAX_HOLD, "fee": FEE, "tax": TAX,
                       "cooldown": COOLDOWN, "regime_ma": REGIME_MA},
            "last": None, "start": None, "sims": {k: new_sim() for k in SIMS},
            "picks": [], "bm": {}, "beq": [], "advice": None, "advice_mom": None}


def load_state():
    if os.path.exists(STATE) and "--reset" not in sys.argv:
        with open(STATE, encoding="utf-8") as f:
            s = json.load(f)
        if s.get("version") == VERSION:
            return s
    return fresh()


# ---------- 大盤狀態（加權指數 vs 季線）----------
def load_taiex():
    if not os.path.exists(TAIEX):
        return None
    ds, cs = [], []
    with open(TAIEX, encoding="utf-8") as f:
        for r in csv.DictReader(f):
            try:
                ds.append(r["date"])
                cs.append(float(r["close"]))
            except (KeyError, ValueError):
                continue
    if len(cs) < REGIME_MA + 5:
        return None
    return ds, cs, bt.sma(cs, REGIME_MA)


def regime_at(tx, D):
    """D 當天收盤後已知的大盤狀態。找不到或資料太舊就回 None（此時不過濾）。"""
    if tx is None:
        return None
    ds, cs, ma = tx
    k = bisect.bisect_right(ds, D) - 1
    if k < 0 or ma[k] is None:
        return None
    if (dt.date.fromisoformat(D) - dt.date.fromisoformat(ds[k])).days > 7:
        return None
    return {"ok": cs[k] > ma[k], "close": cs[k], "ma": round(ma[k], 2), "bias": round((cs[k] / ma[k] - 1) * 100, 2), "date": ds[k]}


# ---------- 基準：母體等權平均 ----------
def bm_day(hist, dates, i):
    """回傳 [開盤→收盤報酬, 昨收→收盤報酬]（等權、前一日成交值≥1億的股票）。"""
    d, p = hist["d"][dates[i]], hist["d"][dates[i - 1]]
    oc, cc = [], []
    for code, rp in p.items():
        r = d.get(code)
        if r is None or rp[5] < BM_MIN_VALUE or rp[3] <= 0 or r[0] <= 0:
            continue
        oc.append(r[3] / r[0] - 1)
        cc.append(r[3] / rp[3] - 1)
    if len(cc) < 20:
        return [0.0, 0.0]
    clip = lambda x: max(-0.11, min(0.11, x))
    return [round(sum(map(clip, oc)) / len(oc), 5), round(sum(map(clip, cc)) / len(cc), 5)]


def bm_window(st, dates, idx, n):
    """從 dates[idx] 開盤進場、持有到 dates[idx+n-1] 收盤的母體報酬。"""
    bm, v = st["bm"], 1.0
    for k in range(n):
        j = idx + k
        if dates[j] not in bm:
            return None
        v *= 1 + bm[dates[j]][0 if k == 0 else 1]
    return v - 1


def locked(r, prev_close, up):
    """漲跌停鎖死（一價到底）視為成交不了。"""
    o, h, l = r[0], r[1], r[2]
    if h != l or not prev_close:
        return False
    return o >= prev_close * 1.09 if up else o <= prev_close * 0.91


# ---------- 一組紙上交易 ----------
def advise(sim, i, buys, sells, closes, allow_buy, sell_why="偏空訊號出現", buy_why="偏多訊號"):
    """收盤後決定：持股要賣/續買/抱；名單上沒持有的列為買進。回傳 (advice_rows, pend_sell, pend_buy)。"""
    bset = {b["code"] for b in buys}
    sset = {s["code"] for s in sells}
    rows, pend_sell = [], []
    for p in sim["open"]:
        c = closes.get(p["code"], p["last_close"])
        ret = c * (1 - FEE - TAX) / (p["entry"] * (1 + FEE)) - 1
        act, why = "抱", "沒有出場訊號，續抱"
        if p["code"] in sset:
            act, why = "賣出", sell_why
        elif c <= p["entry"] * (1 - STOP):
            act, why = "賣出", f"停損（跌破成本 {STOP * 100:.0f}%）"
        elif p["peak"] > p["entry"] and c <= p["peak"] * (1 - TRAIL):
            act, why = "賣出", f"移動停利（自高點回落 {TRAIL * 100:.0f}%）"
        elif p["age"] >= MAX_HOLD:
            act, why = "賣出", f"持有滿 {MAX_HOLD} 個交易日"
        elif p["code"] in bset:
            act, why = "續買", buy_why + "再度出現"
        if act == "賣出":
            pend_sell.append(p["code"])
        rows.append({"code": p["code"], "name": p["name"], "act": act, "why": why, "entry_date": p["entry_date"],
                     "entry": p["entry"], "close": c, "ret": round(ret, 4), "age": p["age"]})
    held = {p["code"] for p in sim["open"]}
    free = MAX_POS - len(sim["open"]) + len(pend_sell)
    exited = {t["code"]: t["exit_i"] for t in sim["trades"][-60:]}
    pend_buy = []
    for b in buys:
        if b["code"] in held:
            continue
        base = {"code": b["code"], "name": b["name"], "close": b["close"], "score": b["score"], "reasons": b["reasons"]}
        if not allow_buy:
            rows.append(dict(base, act="觀望", why=BLOCK_MSG))
        elif i - exited.get(b["code"], -999) < COOLDOWN:
            rows.append(dict(base, act="觀望", why=f"近 {COOLDOWN} 日剛賣出，暫不買回"))
        elif len(pend_buy) < free:
            pend_buy.append(b["code"])
            rows.append(dict(base, act="買進", why=buy_why + "，明日開盤買進"))
        else:
            rows.append(dict(base, act="候補", why="持股已滿，暫列觀察"))
    return rows, pend_sell, pend_buy


def sim_day(st, sim, hist, dates, i, live):
    """開盤先執行昨天決定的賣出、再買進；收盤更新淨值。"""
    D = dates[i]
    day, prev = hist["d"][D], hist["d"][dates[i - 1]]
    r_day = 0.0

    keep_sell = []
    for code in sim["pending"]["sell"]:
        p = next((x for x in sim["open"] if x["code"] == code), None)
        if p is None:
            continue
        r = day.get(code)
        if r is None or r[0] <= 0 or locked(r, prev.get(code, [0] * 6)[3], up=False):
            keep_sell.append(code)  # 停牌或跌停鎖死，延到下一天
            continue
        px = r[0]
        r_day += (px * (1 - FEE - TAX) / p["last_close"] - 1) / MAX_POS
        ret = px * (1 - FEE - TAX) / (p["entry"] * (1 + FEE)) - 1
        ei = dates.index(p["entry_date"]) if p["entry_date"] in dates else i - p["age"]
        bmv = bm_window(st, dates, ei, max(1, i - ei)) if i - ei >= 1 else None
        sim["trades"].append({"code": code, "name": p["name"], "entry_date": p["entry_date"], "entry": p["entry"],
                              "exit_date": D, "exit": px, "exit_i": i, "ret": round(ret, 4), "days": i - ei,
                              "bm": None if bmv is None else round(bmv, 4), "why": p["why"], "live": p["live"]})
        sim["open"].remove(p)
    sim["pending"]["sell"] = keep_sell

    for code in sim["pending"]["buy"]:
        r = day.get(code)
        if r is None or len(sim["open"]) >= MAX_POS or any(x["code"] == code for x in sim["open"]):
            continue
        if r[0] <= 0 or locked(r, prev.get(code, [0] * 6)[3], up=True):
            continue  # 漲停鎖死買不到
        px = r[0]
        r_day += (r[3] / (px * (1 + FEE)) - 1) / MAX_POS
        sim["open"].append({"code": code, "name": hist["names"].get(code, ""), "entry_date": D, "entry": px,
                            "last_close": r[3], "peak": r[3], "age": 1, "why": "", "live": live})
    sim["pending"]["buy"] = []

    for p in sim["open"]:
        r = day.get(p["code"])
        if r is None or p["entry_date"] == D:
            continue
        r_day += (r[3] / p["last_close"] - 1) / MAX_POS
        p["last_close"] = r[3]
        p["peak"] = max(p["peak"], r[3])
        p["age"] += 1

    e = sim["eq"][-1][1] * (1 + r_day) if sim["eq"] else 1.0
    sim["eq"].append([D, round(e, 5)])


def process_day(st, hist, dates, i, live, tx):
    D = dates[i]
    day = hist["d"][D]
    st["bm"][D] = bm_day(hist, dates, i)
    st["beq"].append([D, round(st["beq"][-1][1] * (1 + st["bm"][D][1]), 5) if st["beq"] else 1.0])
    reg = regime_at(tx, D)
    g = None if reg is None else int(reg["ok"])

    for sim in st["sims"].values():
        sim_day(st, sim, hist, dates, i, live)

    buys, sells, _ = ss.pick(hist, dates, i)
    mbuys, mexits = ss.pick_mom(hist, dates, i)
    for side, lst in (("B", buys), ("S", sells), ("M", mbuys)):
        for x in lst:
            st["picks"].append({"d": D, "s": side, "c": x["code"], "sc": x["score"], "id": x["ids"], "l": int(live), "g": g,
                                "r": [None] * len(WINDOWS), "b": [None] * len(WINDOWS)})
    closes = {c: r[3] for c, r in day.items()}
    for name, sim in st["sims"].items():
        allow = not (name in FILTERED and reg is not None and not reg["ok"])
        mom = name in MOM_SIMS
        rows, pend_sell, pend_buy = advise(sim, i, mbuys if mom else buys, mexits if mom else sells, closes, allow,
                                           *(("跌破 20 日均線（趨勢轉弱）", "動能訊號") if mom else ()))
        why = {r_["code"]: r_["why"] for r_ in rows if r_["act"] == "賣出"}
        for p in sim["open"]:
            p["why"] = why.get(p["code"], p["why"])
        sim["pending"] = {"buy": pend_buy, "sell": pend_sell}
        if name == "mom":
            st["advice_mom"] = {"date": D, "rows": rows, "regime": reg}
        if name == PRIMARY:
            st["advice"] = {"date": D, "rows": rows, "regime": reg,
                            "sell_list": [{"code": s["code"], "name": s["name"], "score": s["score"], "reasons": s["reasons"]} for s in sells]}
    st["last"] = D


# ---------- 前瞻報酬與統計 ----------
def fill_forward(st, hist, dates):
    pos = {d: k for k, d in enumerate(dates)}
    for pk in st["picks"]:
        if None not in pk["r"]:
            continue
        k = pos.get(pk["d"])
        if k is None:
            continue
        for wi, n in enumerate(WINDOWS):
            if pk["r"][wi] is not None or k + n >= len(dates):
                continue
            a, b = hist["d"][dates[k + 1]].get(pk["c"]), hist["d"][dates[k + n]].get(pk["c"])
            bw = bm_window(st, dates, k + 1, n)
            if a is None or b is None or a[0] <= 0 or bw is None:
                continue
            pk["r"][wi] = round(b[3] / a[0] - 1, 4)
            pk["b"][wi] = round(bw, 4)


def wilson_lb(k, n, z=1.64):
    return bt.wilson_lb(k, n, z) if n else 0.0


def _cell(xs, side):
    m = len(xs)
    if not m:
        return {"n": 0}
    hit = sum(1 for r, b in xs if r > 0 and r > b) if side != "S" else sum(1 for r, _ in xs if r < 0)
    return {"n": m, "avg": round(sum(r for r, _ in xs) / m, 4), "excess": round(sum(r - b for r, b in xs) / m, 4),
            "hit": hit, "rate": round(hit / m, 3), "lb": round(wilson_lb(hit, m), 3)}


def _xs(picks, side, wi):
    return [(p["r"][wi], p["b"][wi]) for p in picks if p["s"] == side and p["r"][wi] is not None]


def score_card(picks, live):
    sel = [p for p in picks if bool(p["l"]) == live]
    return {side: {str(n): _cell(_xs(sel, side, wi), side) for wi, n in enumerate(WINDOWS)} for side in ("B", "S", "M")}


def regime_card(picks):
    """偏多名單：大盤在季線上 / 下 時，之後 5/10/20 日的表現。"""
    out = {}
    for g, label in ((1, "up"), (0, "down")):
        sel = [p for p in picks if p["g"] == g]
        out[label] = {str(n): _cell(_xs(sel, "B", WINDOWS.index(n)), "B") for n in (5, 10, 20)}
    return out


def by_signal(picks, side, n=10):
    wi = WINDOWS.index(n)
    g = {}
    for p in picks:
        if p["s"] != side or p["r"][wi] is None:
            continue
        for sid in p["id"]:
            g.setdefault(sid, []).append(p["r"][wi] - p["b"][wi])
    rows = [{"id": k, "n": len(v), "excess": round(sum(v) / len(v), 4)} for k, v in g.items() if len(v) >= 5]
    return sorted(rows, key=lambda x: -x["excess"])


def trade_stats(trades, live=None):
    ts = [t for t in trades if live is None or (t["live"] if live else not t["live"])]
    if not ts:
        return {"n": 0}
    wins = sum(1 for t in ts if t["ret"] > 0)
    ex = [t["ret"] - t["bm"] for t in ts if t["bm"] is not None]
    return {"n": len(ts), "win": wins, "rate": round(wins / len(ts), 3), "avg": round(sum(t["ret"] for t in ts) / len(ts), 4),
            "best": max(t["ret"] for t in ts), "worst": min(t["ret"] for t in ts),
            "days": round(sum(t["days"] for t in ts) / len(ts), 1),
            "excess": round(sum(ex) / len(ex), 4) if ex else None}


def verdict(card_live, card_back, rc):
    def judge(c, label):
        b = c["B"].get("10", {"n": 0})
        if b["n"] < 30:
            return f"{label}：樣本不足（偏多名單 10 日結果 {b['n']} 筆，至少需 30 筆）"
        if b["excess"] > 0 and b["lb"] > 0.5:
            return f"{label}：目前看起來有效（平均超額 {b['excess'] * 100:+.2f}%，命中率 {b['rate'] * 100:.0f}%）"
        if b["excess"] < 0:
            return f"{label}：目前沒有贏過大盤（平均超額 {b['excess'] * 100:+.2f}%），不建議照單操作"
        return f"{label}：結果不明確（平均超額 {b['excess'] * 100:+.2f}%，命中率 {b['rate'] * 100:.0f}%，統計上還不能下結論）"
    out = [judge(card_live, "實盤前瞻"), judge(card_back, "歷史重播")]
    for c, label in ((card_live, "動能選股・實盤前瞻"), (card_back, "動能選股・歷史重播")):
        m = c["M"].get("10", {"n": 0})
        if m["n"] < 30:
            out.append(f"{label}：樣本不足（{m['n']} 筆）")
        else:
            out.append(f"{label}：10 日平均超額 {m['excess'] * 100:+.2f}%，命中率 {m['rate'] * 100:.0f}%（{m['n']} 筆）")
    up, dn = rc["up"]["10"], rc["down"]["10"]
    if up["n"] >= 30 and dn["n"] >= 30:
        out.append(f"大盤分組（偏多名單 10 日超額）：季線上 {up['excess'] * 100:+.2f}%（{up['n']} 筆）／季線下 {dn['excess'] * 100:+.2f}%（{dn['n']} 筆）")
    return out


def eq_stats(vals):
    peak, mdd = 0.0, 0.0
    for v in vals:
        peak = max(peak, v)
        mdd = min(mdd, v / peak - 1)
    return {"total": round(vals[-1] - 1, 4), "mdd": round(mdd, 4)}


def compare_rows(st, ms):
    names = {"filter": "反轉訊號＋大盤濾網", "base": "反轉訊號（不濾）", "mom": "動能選股＋大盤濾網", "momb": "動能選股（不濾）"}
    rows = []
    for k in SIMS:
        sim = st["sims"][k]
        e = eq_stats([x[1] for x in sim["eq"]])
        t = trade_stats(sim["trades"])
        rows.append({"id": k, "name": names[k], "total": e["total"], "mdd": e["mdd"], "n": t.get("n", 0),
                     "rate": t.get("rate"), "avg": t.get("avg"), "excess": t.get("excess"), "open": len(sim["open"])})
    rows.append({"id": "bench", "name": "母體等權（買進持有）", "total": ms["total"], "mdd": ms["mdd"], "n": None, "rate": None,
                 "avg": None, "excess": None, "open": None})
    return rows


def build_outputs(st, hist, dates):
    fill_forward(st, hist, dates)
    prim, base = st["sims"][PRIMARY], st["sims"]["base"]
    beq = st["beq"]
    n = len(beq)
    step = max(1, n // 200)
    cl, cb = score_card(st["picks"], True), score_card(st["picks"], False)
    rc = regime_card(st["picks"])
    live_total = None
    if st["start"]:
        idx = next((k for k, x in enumerate(prim["eq"]) if x[0] == st["start"]), None)
        if idx is not None and idx < len(prim["eq"]) - 1:
            live_total = round(prim["eq"][-1][1] / prim["eq"][idx][1] - 1, 4)
    opens = [{"code": p["code"], "name": p["name"], "entry_date": p["entry_date"], "entry": p["entry"], "close": p["last_close"],
              "ret": round(p["last_close"] * (1 - FEE - TAX) / (p["entry"] * (1 + FEE)) - 1, 4), "age": p["age"]} for p in prim["open"]]
    ps, bs = eq_stats([x[1] for x in prim["eq"]]), eq_stats([x[1] for x in base["eq"]])
    ms = eq_stats([x[1] for x in beq])
    regime_now = (st["advice"] or {}).get("regime")
    stats = {
        "live": {"card": cl, "trades": trade_stats(prim["trades"], True)},
        "backfill": {"card": cb, "trades": trade_stats(prim["trades"], False)},
        "regime_card": rc, "regime_now": regime_now, "regime_known": regime_now is not None,
        "verdict": verdict(cl, cb, rc),
        "by_signal": by_signal(st["picks"], "B"), "by_signal_sell": by_signal(st["picks"], "S"),
        "equity": {"dates": [x[0] for x in beq][::step], "strategy": [x[1] for x in prim["eq"]][::step],
                   "base": [x[1] for x in base["eq"]][::step], "mom": [x[1] for x in st["sims"]["mom"]["eq"]][::step],
                   "momb": [x[1] for x in st["sims"]["momb"]["eq"]][::step], "bench": [x[1] for x in beq][::step],
                   "total": ps["total"], "mdd": ps["mdd"], "base_total": bs["total"], "base_mdd": bs["mdd"],
                   "bench_total": ms["total"], "live_total": live_total},
        "base_trades": trade_stats(base["trades"]),
        "compare": compare_rows(st, ms),
        "open_n": len(opens), "unrealized": round(sum(o["ret"] for o in opens) / MAX_POS, 4),
        "live_start": st["start"], "sig_names": bt.SIG_NAMES,
    }
    st["stats"] = stats
    ui = {"version": VERSION, "generated": dt.datetime.now().isoformat(timespec="seconds"), "params": st["params"],
          "advice": st["advice"], "advice_mom": st.get("advice_mom"), "trades": prim["trades"], "open": opens,
          "mom_trades": st["sims"]["mom"]["trades"], "stats": stats}
    return ui


def run():
    with open(os.path.join(ROOT, "stocks_hist.json"), encoding="utf-8") as f:
        hist = json.load(f)
    dates = sorted(hist["d"])
    if len(dates) < ss.MIN_BARS:
        raise SystemExit("資料不足，請先執行 fetch_stocks.py")
    tx = load_taiex()
    if tx is None:
        print("[track] 找不到 taiex.csv 或資料不足：大盤過濾暫停（兩組結果會相同）")
    st = load_state()
    first_run = st["last"] is None
    todo = [i for i, d in enumerate(dates) if (st["last"] is None or d > st["last"]) and i >= ss.MIN_BARS - 1]
    if first_run and todo:
        for j in range(1, todo[0]):               # 先補齊開始日之前的基準
            st["bm"][dates[j]] = bm_day(hist, dates, j)
    for i in todo:
        process_day(st, hist, dates, i, live=not first_run, tx=tx)
    if first_run and todo:
        st["start"] = st["last"]                  # 此日（含）以前＝回補；之後新增的＝實盤前瞻
    keep = set(dates)
    st["bm"] = {d: v for d, v in st["bm"].items() if d in keep or d >= (st["start"] or "")}
    ui = build_outputs(st, hist, dates)
    write_json(STATE, st)
    write_json(UIFILE, ui)
    s = st["stats"]["equity"]
    print(f"[track] 處理 {len(todo)} 日｜最新 {st['last']}｜持股 {len(st['sims'][PRIMARY]['open'])}｜"
          f"累計：反轉過濾 {s['total'] * 100:+.1f}%／反轉不濾 {s['base_total'] * 100:+.1f}%／"
          f"動能過濾 {st['stats']['compare'][2]['total'] * 100:+.1f}%／動能不濾 {st['stats']['compare'][3]['total'] * 100:+.1f}%／母體 {s['bench_total'] * 100:+.1f}%")
    for line in st["stats"]["verdict"]:
        print("[track]", line)


if __name__ == "__main__":
    run()
