"""穩健性檢查：動能選股在『各種參數』下是否仍贏過母體？（一次只改一個參數，其餘維持預設）
目的：分辨目前的好成績是『策略本身有效』還是『剛好這組參數湊巧』。不會改動網站使用的預設設定。
輸出 sensitivity.json。只用 stocks_hist.json 與 taiex.csv，不看未來（選股名單與大盤狀態都是逐日重算）。"""
import datetime as dt
import json
import os

from common import ROOT, write_json
import stock_signals as ss
import track as T

BASE = {"MAX_POS": 10, "STOP": 0.08, "TRAIL": 0.10, "MAX_HOLD": 20, "REGIME_MA": 60, "FILTER": True}
CONFIGS = [("預設（目前網站用的）", {}),
           ("大盤濾網：不使用", {"FILTER": False}), ("大盤濾網：40 日線", {"REGIME_MA": 40}), ("大盤濾網：120 日線", {"REGIME_MA": 120}),
           ("停損 5%", {"STOP": 0.05}), ("停損 12%", {"STOP": 0.12}), ("不設停損", {"STOP": 0.99}),
           ("停利回落 7%", {"TRAIL": 0.07}), ("停利回落 15%", {"TRAIL": 0.15}), ("不設移動停利", {"TRAIL": 0.99}),
           ("最長持有 10 日", {"MAX_HOLD": 10}), ("最長持有 40 日", {"MAX_HOLD": 40}),
           ("同時持股 5 檔", {"MAX_POS": 5}), ("同時持股 20 檔", {"MAX_POS": 20})]


def run_cfg(hist, dates, picks, exits, bm, cfg, start):
    p = dict(BASE, **cfg)
    T.MAX_POS, T.STOP, T.TRAIL, T.MAX_HOLD, T.REGIME_MA = p["MAX_POS"], p["STOP"], p["TRAIL"], p["MAX_HOLD"], p["REGIME_MA"]
    tx = T.load_taiex()
    st = {"bm": bm}
    sim = T.new_sim()
    for i in range(start, len(dates)):
        D = dates[i]
        T.sim_day(st, sim, hist, dates, i, True)
        reg = T.regime_at(tx, D)
        allow = not (p["FILTER"] and reg is not None and not reg["ok"])
        closes = {c: r[3] for c, r in hist["d"][D].items()}
        rows, ps, pb = T.advise(sim, i, picks[i], exits[i], closes, allow, "跌破 20 日均線", "動能訊號")
        why = {r["code"]: r["why"] for r in rows if r["act"] == "賣出"}
        for q in sim["open"]:
            q["why"] = why.get(q["code"], q["why"])
        sim["pending"] = {"buy": pb, "sell": ps}
    e = T.eq_stats([x[1] for x in sim["eq"]])
    t = T.trade_stats(sim["trades"])
    return {"total": e["total"], "mdd": e["mdd"], "n": t.get("n", 0), "rate": t.get("rate"), "avg": t.get("avg")}


def main():
    with open(os.path.join(ROOT, "stocks_hist.json"), encoding="utf-8") as f:
        hist = json.load(f)
    dates = sorted(hist["d"])
    start = ss.MIN_BARS - 1
    if len(dates) < start + 60:
        raise SystemExit("資料不足")
    picks, exits, bm = {}, {}, {}
    for j in range(1, start):
        bm[dates[j]] = T.bm_day(hist, dates, j)
    for i in range(start, len(dates)):
        picks[i], exits[i] = ss.pick_mom(hist, dates, i)
        bm[dates[i]] = T.bm_day(hist, dates, i)
    v = 1.0
    for i in range(start, len(dates)):
        v *= 1 + bm[dates[i]][1]
    bench = round(v - 1, 4)
    rows = []
    for name, cfg in CONFIGS:
        r = run_cfg(hist, dates, picks, exits, bm, cfg, start)
        rows.append(dict(r, name=name, win=r["total"] > bench))
        print(f"[sens] {name}: {r['total'] * 100:+.1f}%（母體 {bench * 100:+.1f}%）", flush=True)
    wins = sum(1 for r in rows if r["win"])
    n = len(rows)
    if wins >= n * 0.75:
        verdict = f"{n} 組設定中有 {wins} 組贏過母體：結果相當穩健，不是只有某組參數湊巧。"
    elif wins >= n * 0.5:
        verdict = f"{n} 組設定中有 {wins} 組贏過母體：大致有效，但對參數有些敏感，請以保守心態看待。"
    else:
        verdict = f"{n} 組設定中只有 {wins} 組贏過母體：結果對參數很敏感（或根本沒有優勢），不建議採信。"
    write_json(os.path.join(ROOT, "sensitivity.json"), {
        "generated": dt.datetime.now().isoformat(timespec="seconds"), "start": dates[start], "end": dates[-1],
        "bench": bench, "rows": rows, "wins": wins, "verdict": verdict})
    print("[sens]", verdict)


if __name__ == "__main__":
    main()
