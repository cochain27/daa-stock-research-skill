#!/usr/bin/env python
# -*- coding: utf-8 -*-
"""策略周报生成器（2026-09-24 新增）。

聚合三策略笔记本/台账 + 虚拟盘 + 本地K线，输出周度命中率/均值/盈亏比，对照基线看是否漂移。

数据源与口径：
- 短线/趋势：data/推荐台账_*.csv「已了结」行（虚拟建仓状态=已了结 / 状态∈{技术离场,止损出局,时间止损,止盈离场}）
  收益% 取「最高收益%」（=已实现收益%口径，含止损/离场结算）
- 初动池：data/笔记本/策略笔记本_温和放量初动池.md 每日候选流水 → 本地 K 线 T+5 重放
  口径同 warm_start_entry V2：信号日收盘基准，T+1开盘介入≈信号日收盘（近似），
  -8%硬止损 / T+2起破MA5次日离场 / 最长T+5收盘；胜率=收益>0 占比
- 基线（docs/策略台账_2026-09-20.md 快照）：短线 47.7%/+0.44%/1.34；趋势 40.5%/+1.24%/2.17；初动 59.0%/+4.20%/3.07（V2后盈亏比4.46）

用法：python weekly_review.py [--start YYYY-MM-DD] [--end YYYY-MM-DD]
默认统计最近 7 个自然日窗口（周报口径），--all 全量。
"""
import argparse
import csv
import re
import sys
from datetime import date, datetime, timedelta
from pathlib import Path

try:
    import pandas as pd
except ImportError:
    pd = None

BASE = Path(__file__).resolve().parent.parent
DATA = BASE / "data"
PUSH = BASE / "05_每日推送"
sys.path.insert(0, str(BASE / "scripts"))
try:
    from config import VIRTUAL_TRADE_AMOUNT
except Exception:      # 参数缺失时不阻塞周报，退回等权
    VIRTUAL_TRADE_AMOUNT = 10_000
NB_FILES = {
    "趋势": DATA / "笔记本" / "策略笔记本_右侧趋势池.md",
    "短线": DATA / "笔记本" / "策略笔记本_短线激进池.md",
    "初动": DATA / "笔记本" / "策略笔记本_温和放量初动池.md",
    "低位": DATA / "笔记本" / "策略笔记本_低位埋伏观察池.md",
}

# 基线（台账 2026-09-20 快照，勿手改；策略变更时在台账登记后同步此处）
BASELINE = {
    "短线": {"胜率%": 47.7, "均值%": 0.44, "盈亏比": 1.34, "样本": 1051, "说明": "长样本2024-03~09-18"},
    "趋势": {"胜率%": 40.5, "均值%": 1.24, "盈亏比": 2.17, "样本": 482, "说明": "新规则长样本"},
    "初动": {"胜率%": 59.0, "均值%": 4.20, "盈亏比": 3.07, "样本": 1366, "说明": "T5信号级（V2后盈亏比4.46）"},
}

CLOSED_STATES = {"已了结", "技术离场", "止损出局", "时间止损", "止盈离场"}
BOM = "\ufeff"


def _num(v):
    try:
        return float(str(v).replace("%", "").replace(",", ""))
    except Exception:
        return None


def load_trades():
    """读虚拟交易.csv（已了结实盘结算为准）。"""
    p = DATA / "虚拟交易.csv"
    if not p.exists():
        return []
    rows = []
    with open(p, encoding="utf-8-sig") as f:
        for r in csv.DictReader(f):
            rows.append(r)
    return rows


def load_ledger(pool):
    """读推荐台账 CSV 已了结行。"""
    p = DATA / f"推荐台账_{pool}.csv"
    if not p.exists():
        return []
    out = []
    with open(p, encoding="utf-8-sig") as f:
        for r in csv.DictReader(f):
            st = (r.get("状态") or "").strip()
            vst = (r.get("虚拟建仓状态") or "").strip()
            if vst == "已了结" or st in CLOSED_STATES:
                out.append(r)
    return out


def load_ledger_all(pool):
    """读推荐台账全部行（含持有中），供低位触发池周报用。"""
    p = DATA / f"推荐台账_{pool}.csv"
    if not p.exists():
        return []
    with open(p, encoding="utf-8-sig") as f:
        return list(csv.DictReader(f))


def _load_kline(code):
    if pd is None:
        return None
    for pfx in ("sh", "sz", "bj"):
        p = DATA / "klines" / f"{pfx}{code}.csv"
        if p.exists():
            try:
                df = pd.read_csv(p)
                df.columns = [c.strip(BOM) for c in df.columns]
                ren = {"date": "日期", "open": "开盘", "last": "收盘",
                       "high": "最高", "low": "最低", "volume": "成交量", "amount": "成交额"}
                df = df.rename(columns={k: v for k, v in ren.items() if k in df.columns})
                return df
            except Exception:
                return None
    return None


def warm_replay(sig_date, code, max_hold=5, stop=-8.0, name=""):
    """V2 出场规则本地重放，返回 dict（信号级）。

    口径（与台账 V2 固化一致）：T+1 开盘介入；-8% 硬止损（当日最低≤止损价→按止损价出）；
    T+2 收盘起收盘破 MA5 → 次日开盘离场；无固定止盈；最长 T+5 收盘强制离场。
    介入基准=信号日次日开盘价（近似 T+1 开盘介入）。
    """
    df = _load_kline(code)
    if df is None or "日期" not in df.columns:
        return None
    try:
        dates = df["日期"].astype(str).tolist()
        opens = df["开盘"].astype(float).tolist()
        closes = df["收盘"].astype(float).tolist()
        lows = df["最低"].astype(float).tolist()
    except Exception:
        return None
    i = next((k for k, d in enumerate(dates) if sig_date in d), None)
    if i is None or i + 1 >= len(dates):
        return None
    entry = opens[i + 1]
    if not entry:
        return None
    stop_price = entry * (1 + stop / 100)
    exit_px, exit_reason, exit_idx = None, None, None
    for k in range(i + 1, min(i + 1 + max_hold, len(dates))):
        # -8% 硬止损（盘中触发，近似当日最低触及）
        if lows[k] <= stop_price:
            exit_px, exit_reason, exit_idx = stop_price, "硬止损", k
            break
        # T+2（即 k>=i+2）收盘起：收盘破 MA5 → 次日开盘离场
        if k >= i + 2 and k + 1 < len(dates):
            ma5 = sum(closes[k - 4:k + 1]) / 5
            if closes[k] < ma5:
                exit_px, exit_reason, exit_idx = opens[k + 1], "破MA5离场", k + 1
                break
    if exit_px is None:
        # K 线覆盖完整 T+5 窗口（信号日索引 i，需 i+5 收盘存在）才计 T+5 到期
        if len(dates) >= i + 6:
            k = i + max_hold
            exit_px, exit_reason, exit_idx = closes[k], "T+5到期", k
        else:
            return None  # 未到期/数据不足，不计结算
    ret = (exit_px / entry - 1) * 100
    # 2026-11-06 修复跨周漏计：返回结算日，供周报按「结算日」归属窗口。
    # 原缺陷：窗口按信号日过滤，信号日在上周、T+5 到期落在本周的信号两份周报都不计
    # （博源化工 10-29 / 智飞生物 10-30 均 T+5 到期于本周，两块周报都记"未到期"）。
    return {"信号日": sig_date, "代码": code, "名称": name, "介入": entry,
            "收益%": ret, "结果": exit_reason,
            "结算日": dates[exit_idx] if exit_idx is not None and exit_idx < len(dates) else ""}


def warm_signals():
    """从初动笔记本流水表解析全部信号（日期/代码/名称/现价/止损）。"""
    p = NB_FILES["初动"]
    if not p.exists():
        return []
    txt = p.read_text(encoding="utf-8")
    m = re.search(r"## 每日候选流水\n+((?:\|[^\n]*\n)+)", txt, re.M)
    if not m:
        return []
    out = []
    for ln in m.group(1).strip().split("\n"):
        if ln.startswith("| 日期"):
            continue
        cells = [c.strip() for c in ln.strip("|").split("|")]
        if len(cells) < 9 or not re.match(r"\d{4}-\d{2}-\d{2}", cells[0]):
            continue
        out.append({"信号日": cells[0], "代码": cells[1], "名称": cells[2],
                    "现价": cells[3], "止损": cells[8], "状态": cells[9] if len(cells) > 9 else ""})
    return out


def stats_of(items):
    """items: 收益% 列表 → (n, 胜率%, 均值%, 盈亏比)。"""
    n = len(items)
    if n == 0:
        return 0, None, None, None
    wins = [x for x in items if x > 0]
    losses = [x for x in items if x <= 0]
    wr = len(wins) / n * 100
    avg = sum(items) / n
    avg_win = sum(wins) / len(wins) if wins else 0
    avg_loss = abs(sum(losses) / len(losses)) if losses else 0
    pl = avg_win / avg_loss if avg_loss else None
    return n, wr, avg, pl


def stats_weighted(events):
    """events: [(收益%, 仓位权重)] → (当量笔数, 胜率%, 加权均值%, 盈亏比)。

    2026-11-13 新增：短/趋势池此前按「结算事件」等权统计，半仓减半被当成整笔，
    与低位触发池（10-30 已改仓位当量）口径不一致 → 同一份报表两套分母。
    典型失真：宁波华翔 +6.97% 是**半仓**结算，等权计入会把 0.5 仓的收益当 1 仓。
    """
    if not events:
        return 0, None, None, None
    tw = sum(w for _, w in events)
    if tw <= 0:
        return 0, None, None, None
    wr = sum(w for r, w in events if r > 0) / tw * 100
    avg = sum(r * w for r, w in events) / tw
    _win = [(r, w) for r, w in events if r > 0]
    _los = [(r, w) for r, w in events if r <= 0]
    pl = None
    if _win and _los:
        _ww = sum(w for _, w in _win)
        _lw = sum(w for _, w in _los)
        if _ww and _lw:
            pl = (sum(r * w for r, w in _win) / _ww) / abs(sum(r * w for r, w in _los) / _lw)
    return tw, wr, avg, pl


def pos_weight(way):
    """了结方式 → 仓位当量。半仓（止盈1减半/50%仓）记 0.5，其余 1.0。"""
    w = str(way or "")
    return 0.5 if ("减半" in w or "50%仓" in w) else 1.0


def event_weight(rec):
    """结算事件的**真实仓位当量**，优先由金额反推，无法反推再按了结方式兜底。

    2026-11-13 新增：`虚拟交易.csv` 的 `已实现盈亏` 本身就是按剩余仓位折算的金额，
    所以 当量 = 已实现盈亏 / (单笔虚拟金额 × 收益率)。实测校验：
      九阳 11-09  594 / (10000×11.87%) = 0.500  ← 减半后的余仓
      华翔 11-10  349 / (10000×6.97%)  = 0.501  ← 减半
      华翔 11-12  108 / (10000×2.15%)  = 0.502  ← 余仓
    只按「方式里有没有『减半』字样」判断会漏掉**余仓那笔**（方式是"技术面破坏离场"，
    不含"减半"，但仓位只剩 0.5）。
    """
    ret = _num(rec.get("浮动盈亏%"))
    pnl = _num(rec.get("已实现盈亏"))
    if ret and pnl is not None and abs(ret) > 1e-9:
        w = abs(pnl) / (VIRTUAL_TRADE_AMOUNT * abs(ret) / 100)
        if 0.05 < w <= 1.5:      # 合理区间内才采信
            return round(w, 3)
    return pos_weight(rec.get("了结方式"))


def _trade_key(r):
    return (str(r.get("代码", "")).strip().zfill(6), (r.get("虚拟建仓日") or "")[:10])


def bundle_trades(all_recs, window_recs):
    """把一个信号的**多次分批结算**聚成「一笔完整交易」，返回整仓收益% 列表。

    2026-11-13 新增（本次口径核心）：原实现把分批止盈的每一笔当成独立事件统计，
    导致「一笔交易」被拆成 2~3 行，胜率/均值都被事件数而非交易数支配。
    例：九阳 11-06 减半 +7.59% + 11-09 到期 +11.87% → 整仓 **+9.73%**（973 元/1 万）；
        华翔 11-10 减半 +6.97% + 11-12 技术离场 +2.15% → 整仓 **+4.57%**（457 元/1 万）。
    按整仓口径，本周短线是 **2 笔**（不是 3 笔），与回测「一笔=一个信号」对齐。

    关键：**哪些交易计入**由 window_recs（窗口内有结算的信号）决定，
    但**收益聚合必须用 all_recs 的全部分批**——否则跨周的那一半会被漏掉
    （九阳 11-06 的半仓在上周窗口内，只取本周事件会算出 11.87% 而非 9.73%）。
    """
    keys, agg, order = set(), {}, []
    for r in window_recs:
        if _num(r.get("浮动盈亏%")) is not None:
            keys.add(_trade_key(r))
    for r in all_recs:
        k = _trade_key(r)
        if k not in keys:
            continue
        ret = _num(r.get("浮动盈亏%"))
        if ret is None:
            continue
        w = event_weight(r)
        if k not in agg:
            agg[k] = [0.0, 0.0]
            order.append(k)
        agg[k][0] += ret * w
        agg[k][1] += w
    return [agg[k][0] / agg[k][1] for k in order if agg[k][1] > 0]


def fmt_pct(v, nd=1):
    return "—" if v is None else f"{v:.{nd}f}%"


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--start", help="起始日 YYYY-MM-DD（默认7天前）")
    ap.add_argument("--end", default=date.today().isoformat(), help="结束日 YYYY-MM-DD")
    ap.add_argument("--all", action="store_true", help="全量（忽略窗口）")
    args = ap.parse_args()
    end = datetime.strptime(args.end, "%Y-%m-%d").date()
    start = datetime.strptime(args.start, "%Y-%m-%d").date() if args.start else end - timedelta(days=7)
    # 2026-10-30 修复（相邻两周重复计同一笔）：原窗口两端闭区间 [start, end]，
    # 而 end 恰是上一周的 end → 周五了结的交易在上周报与本週报各被统计一次。
    # 实证：金域医学 10-23 时间止损 -2.95%，10-23 周报与 10-30 周报都算了。
    # 改为左开右闭 (start, end]：任何一笔结算事件在任意时间点只归属唯一一周。
    w_lo = (start + timedelta(days=1)).isoformat() if not args.all else None

    # 1) 短线：虚拟交易.csv 已了结（台账为补充）
    trades = load_trades()
    short = [r for r in trades if r.get("策略标签") == "短线"]
    short_closed = [r for r in short if r.get("虚拟了结日")]
    if args.all:
        short_win = short_closed
    else:
        short_win = [r for r in short_closed if w_lo <= (r.get("虚拟了结日") or "") <= end.isoformat()]
    # 2026-11-13 修复（口径统一）：先按「信号」聚成整仓收益，再统计。
    # 旧实现按结算事件等权 → 半仓/余仓被当整笔（华翔 +6.97% 半仓计入整仓），
    # 且一笔分批止盈被拆成 2~3 行，笔数与胜率被事件数支配，与回测「一笔=一个信号」不符。
    short_ret = bundle_trades(short_closed, short_win) if not args.all else bundle_trades(short_closed, short_closed)
    sn, swr, savg, spl = stats_of(short_ret)

    # 2) 趋势：台账已了结（虚拟盘通常不单独记趋势）
    trend_ledger = load_ledger("右侧趋势")
    if args.all:
        trend_win = trend_ledger
    else:
        trend_win = [r for r in trend_ledger if w_lo <= (r.get("最后更新") or r.get("虚拟了结日") or "")[:10] <= end.isoformat()]
    trend_ret = [_num(r.get("最高收益%")) for r in trend_win]
    trend_ret = [x for x in trend_ret if x is not None]
    tn, twr, tavg, tpl = stats_of(trend_ret)

    # 2.5) 低位触发：台账（推荐即虚拟成交）——2026-10-23 新增
    #     旧版周报只覆盖短线/趋势/初动三池，把「唯一正收益的低位触发池」整段漏掉，
    #     导致周度汇总低估。口径：已了结按 了结收益；持仓按 最新收盘 浮动。
    low_rows = load_ledger_all("低位触发")
    low_closed, low_hold = [], []
    # 2026-10-30 修复（明细漏票）：原实现按**触发日**过滤，但本节要回答的是
    # 「本周结算了哪些票」。海正(10-19触发)/金发(10-20)/通源(10-22)/昂利康(10-20)
    # 都是本周了结、触发日却在窗口外 → 只剩航天电子 1 行，而统计表按结算日算出
    # 4 笔，明细与汇总自相矛盾。改为：已了结按「最后更新(=了结日)」落在窗口，
    # 持仓按触发日落在窗口（本周新建仓的持有票），两条口径各归其位。
    _settled_this_week = set()
    for _t in trades:
        if (_t.get("策略标签") or "").strip() != "低位触发":
            continue
        _ed = (_t.get("虚拟了结日") or "")[:10]
        if _ed and (_ed > (w_lo or "") and _ed <= end.isoformat()):
            _settled_this_week.add(str(_t.get("代码", "")).strip().zfill(6))
    for r in low_rows:
        st = (r.get("状态") or "").strip()
        is_closed = (r.get("虚拟建仓状态") or "").strip() == "已了结" or st in CLOSED_STATES
        code6 = str(r.get("代码", "")).strip().zfill(6)
        if is_closed:
            upd = (r.get("最后更新") or r.get("虚拟了结日") or "")[:10]
            if not (upd and upd > (w_lo or "") and upd <= end.isoformat()):
                continue
            low_closed.append(r)
        else:
            fired = (r.get("触发日") or r.get("虚拟建仓日") or "")[:10]
            if code6 in _settled_this_week:
                low_closed.append(r)   # 半仓已结算、余仓持有
                continue
            if fired and w_lo and not (w_lo <= fired <= end.isoformat()):
                continue
            low_hold.append(r)
    # 2026-10-23 修复：原口径用「最高收益%」(峰值) 当结算收益，把昂利康 +1.31% 的
    # 实际了结报成 +7.41%，系统性虚增该池表现。改为以「虚拟交易.csv」的真实了结为准：
    # 每笔结算事件按剩余仓位加权（分批止盈的半仓记 0.5 笔），峰值仅作展示。
    low_events = []   # [(ret%, weight)]
    vt_low = [t for t in trades if (t.get("策略标签") or "").strip() == "低位触发"]
    for t in vt_low:
        exit_day = (t.get("虚拟了结日") or "")[:10]
        if not exit_day:
            continue
        if not args.all and not (w_lo <= exit_day <= end.isoformat()):
            continue
        ret = _num(t.get("浮动盈亏%"))
        if ret is None:
            continue
        way = (t.get("了结方式") or "")
        # 2026-11-13：改用 event_weight（金额反推），原来只看方式里有没有"减半"，
        # 漏掉「减半后的余仓那笔」（麦迪 11-13 +6.30% 实为 0.5 仓，却按 1.0 计）。
        w = event_weight(t)
        low_events.append((ret, w))
    if low_events:
        _w = sum(w for _, w in low_events)
        ln = _w   # 2026-10-30 修复：笔数改为「仓位当量」合计（半仓记 0.5 笔），
                  # 原实现 ln=事件个数 却用加权和算均值，笔数/均值分母不一致 → 胜率与
                  # 盈亏比都偏乐观（海正 +15.67% 半仓被当整笔计入胜率分子）。
        lwr = sum(w for r, w in low_events if r > 0) / _w * 100 if _w else None
        lavg = sum(r * w for r, w in low_events) / _w if _w else None
        _win = [(r, w) for r, w in low_events if r > 0]
        _los = [(r, w) for r, w in low_events if r <= 0]
        if _win and _los:
            _ww = sum(w for _, w in _win)
            _lw = sum(w for _, w in _los)
            lpl = ((sum(r * w for r, w in _win) / _ww) /
                   abs(sum(r * w for r, w in _los) / _lw))
        else:
            lpl = None
    else:
        ln, lwr, lavg, lpl = 0, None, None, None

    # 3) 初动：笔记本流水 → 本地 K 线 T+5 重放
    # 2026-11-06 修复跨周漏计：口径由「信号日归属」改为「**结算日归属**」（与短线/趋势一致）。
    # 原缺陷：窗口按信号日过滤，T+5 到期落在本周但信号日在上周的信号，本周与上周两块周报
    # 都会记成「未到期」→ 永久漏计（博源化工 10-29、智飞生物 10-30 本周双双 T+5 到期 +10% 被吞）。
    sigs = warm_signals()
    _replay_cache = {}

    def _rp(s):
        key = (s["信号日"], s["代码"])
        if key not in _replay_cache:
            r = warm_replay(s["信号日"], s["代码"], name=s.get("名称", ""))
            if r:
                r["名称"] = s.get("名称", "")
            _replay_cache[key] = r
        return _replay_cache[key]

    if args.all:
        sigs_win = sigs
        wdetail = [r for r in (_rp(s) for s in sigs) if r]
        w_cross = []
    else:
        # 往前多取 15 个自然日（>= T+5 窗口 + 周末），保证跨周结算信号被算进来
        _lb = (start - timedelta(days=15)).isoformat()
        _cand = [s for s in sigs if _lb <= s["信号日"] <= end.isoformat()]
        wdetail, w_cross = [], []
        for s in _cand:
            r = _rp(s)
            if not r:
                continue
            if w_lo <= r.get("结算日", "") <= end.isoformat():
                wdetail.append(r)
                if s["信号日"] < w_lo:
                    w_cross.append(r)  # 信号日在上周、结算落在本周
        # 明细表仍按信号日列本周新信号；上周信号但本周结算的另段列出
        sigs_win = [s for s in sigs if w_lo <= s["信号日"] <= end.isoformat()]
    wn, wwr, wavg, wpl = 0, None, None, None
    wn = len(wdetail)
    if wn:
        wret = [r["收益%"] for r in wdetail]
        wn, wwr, wavg, wpl = stats_of(wret)

    # 输出
    PUSH.mkdir(exist_ok=True)
    out = PUSH / f"策略周报_{end.isoformat()}.md"
    L = []
    L.append(f"# 📊 策略周报 {end.isoformat()}")
    L.append(f"\n> 统计窗口：{w_lo or start.isoformat()} ~ {end.isoformat()}（{'全量' if args.all else '左开右闭，周与周不重叠'}）｜生成：{datetime.now():%Y-%m-%d %H:%M}")
    L.append("> 口径：短线/趋势=已了结结算（虚拟盘+台账，**一笔=一个信号**，分批止盈/半仓按仓位当量合并为整仓收益）；"
             "低位触发=结算事件按仓位当量加权（半仓记0.5笔）；初动=信号级本地K线T+5重放（V2规则，近似口径）。"
             "基线见 docs/策略台账_2026-09-20.md。")
    L.append("\n## 一、四池周度表现 vs 基线\n")
    L.append("| 池 | 本周笔数 | 胜率 | 均值 | 盈亏比 | 基线(胜率/均值/盈亏比) | 判定 |")
    L.append("|---|---|---|---|---|---|---|")

    def judge(pool, n, wr, avg, pl, bl):
        if n < 3:
            return "样本不足，暂不判定"
        if n < 5:
            return "样本偏少（参考）"
        drift = []
        if wr is not None and abs(wr - bl["胜率%"]) >= 5:
            drift.append(f"胜率{'↑' if wr > bl['胜率%'] else '↓'}{abs(wr - bl['胜率%']):.1f}pp")
        if avg is not None and bl["均值%"]:
            r = (avg - bl["均值%"]) / abs(bl["均值%"]) * 100
            if abs(r) >= 30:
                drift.append(f"均值{'↑' if r > 0 else '↓'}{abs(r):.0f}%")
        if pl is not None and bl["盈亏比"]:
            r = (pl - bl["盈亏比"]) / bl["盈亏比"] * 100
            if abs(r) >= 30:
                drift.append(f"盈亏比{'↑' if r > 0 else '↓'}{abs(r):.0f}%")
        return ("⚠️ 漂移：" + "、".join(drift)) if drift else "✅ 在基线内"

    L.append(f"| 短线激进 | {sn:g} | {fmt_pct(swr)} | {fmt_pct(savg, 2)} | {('—' if spl is None else f'{spl:.2f}')} | {BASELINE['短线']['胜率%']}%/{BASELINE['短线']['均值%']}%/{BASELINE['短线']['盈亏比']} | {judge('短线', sn, swr, savg, spl, BASELINE['短线'])} |")
    L.append(f"| 右侧趋势 | {tn} | {fmt_pct(twr)} | {fmt_pct(tavg, 2)} | {('—' if tpl is None else f'{tpl:.2f}')} | {BASELINE['趋势']['胜率%']}%/{BASELINE['趋势']['均值%']}%/{BASELINE['趋势']['盈亏比']} | {judge('趋势', tn, twr, tavg, tpl, BASELINE['趋势'])} |")
    L.append(f"| 温和放量初动 | {wn} | {fmt_pct(wwr)} | {fmt_pct(wavg, 2)} | {('—' if wpl is None else f'{wpl:.2f}')} | {BASELINE['初动']['胜率%']}%/{BASELINE['初动']['均值%']}%/{BASELINE['初动']['盈亏比']} | {judge('初动', wn, wwr, wavg, wpl, BASELINE['初动'])} |")
    # 2026-10-30 修复：低位触发池 10-08 才实盘化，**没有回测基线**。
    # 原实现硬编码 {'胜率%':50,'均值%':0,'盈亏比':1} 当"基线"并据此判"⚠️漂移"，
    # 是拿拍脑袋阈值冒充基线——均值基线 0 会让任何正/负值都触发"漂移"（0 做分母
    # 被跳过，胜率差 40-50 只差 10pp 也触发）。四池里三池有真基线，唯独此池必须
    # 显式写"无基线/样本积累中"，不做漂移判定，避免与三池判定混为一谈。
    L.append(f"| 低位触发 | {ln:g} | {fmt_pct(lwr)} | {fmt_pct(lavg, 2)} | {('—' if lpl is None else f'{lpl:.2f}')} | 无基线（10-08 起实盘化，样本积累中） | {'样本当量 '+format(ln,'g')+'，仅报真实值（无基线不判漂移）' if ln else '样本不足，仅报真实值'} |")

    L.append("\n## 二、本周已了结明细\n")
    if short_win:
        # 2026-11-13：明细与统计同口径——按「信号」一行，分批结算合并显示整仓收益。
        L.append("**短线激进**（一笔=一个信号，分批结算合并为整仓收益）")
        L.append("| 建仓日 | 代码 | 名称 | 了结日 | 分批明细 | 整仓收益% |")
        L.append("|---|---|---|---|---|---|")
        _sk, _sagg = set(), {}
        for r in short_win:
            _sk.add(_trade_key(r))
        for r in short_closed:
            _k = _trade_key(r)
            if _k in _sk:
                _sagg.setdefault(_k, []).append(r)
        for _k in list(dict.fromkeys([_trade_key(r) for r in short_win])):
            _rows = _sagg.get(_k, [])
            if not _rows:
                continue
            _parts = "；".join(f"{(_num(t.get('浮动盈亏%')) or 0):+.2f}%(w{event_weight(t):.2f}) {t.get('虚拟了结日','')}" for t in _rows)
            _num_ = sum((_num(t.get('浮动盈亏%')) or 0) * event_weight(t) for t in _rows)
            _den = sum(event_weight(t) for t in _rows)
            _whole = _num_ / _den if _den else 0
            _last = max((t.get('虚拟了结日') or '') for t in _rows)
            L.append(f"| {_rows[0].get('虚拟建仓日','')} | {_k[0]} | {_rows[0].get('名称','')} | {_last} | {_parts} | {_whole:+.2f}% |")
    else:
        L.append("短线：本周无已了结。")
    if trend_win:
        L.append("\n**右侧趋势**")
        L.append("| 推荐日 | 代码 | 名称 | 结算收益% | 状态 |")
        L.append("|---|---|---|---|---|")
        for r in trend_win:
            L.append(f"| {r.get('日期','')} | {r.get('代码','')} | {r.get('名称','')} | {r.get('最高收益%','')} | {r.get('状态','')} |")
    else:
        L.append("\n右侧趋势：本周无已了结（跟踪池仍在持有或池空）。")

    # 低位触发：已了结 + 持仓（2026-10-23 新增，旧版遗漏）
    L.append("\n**低位触发**（推荐即虚拟成交，入池↔触发分离）")
    # 真实结算收益（来自虚拟交易，分批止盈单独成行）
    _settle = {}
    for t in vt_low:
        _c = str(t.get("代码", "")).strip().zfill(6)
        _settle.setdefault(_c, []).append(t)
    if low_closed or low_hold:
        L.append("| 代码 | 名称 | 触发日 | 触发价 | 状态 | 实际结算% | 峰值% | 出场/现价 |")
        L.append("|---|---|---|---|---|---|---|---|")
        for r in low_closed:
            _c = str(r.get("代码", "")).strip().zfill(6)
            _rows_ = _settle.get(_c, [])
            _txt = "；".join(f"{(_num(t.get('浮动盈亏%')) or 0):+.1f}%"
                            f"{'（半仓）' if ('减半' in (t.get('了结方式') or '')) else ''}"
                            for t in _rows_) or "—"
            L.append(f"| {r.get('代码','')} | {r.get('名称','')} | {r.get('触发日','')} | "
                     f"{r.get('触发价','')} | {r.get('状态','')} | {_txt} | "
                     f"{r.get('最高收益%','')} | {r.get('备注','')[:32]} |")
        for r in low_hold:
            code = str(r.get("代码", "")).strip()
            cost = _num(r.get("触发价"))
            cur, flt = None, None
            df = _load_kline(code)
            if df is not None and "收盘" in df.columns and cost:
                try:
                    cur = float(df["收盘"].astype(float).iloc[-1])
                    flt = (cur / cost - 1) * 100
                except Exception:
                    pass
            # 止盈1减半的票：台账状态仍是「持有中/止盈1减半」，但半仓已结算，
            # 这里必须把半仓已实现收益透出，否则读者以为全仓都没动。
            _rows_h_ = _settle.get(code.zfill(6), [])
            _txt_h = "；".join(f"{(_num(t.get('浮动盈亏%')) or 0):+.1f}%"
                              f"{'（半仓）' if ('减半' in (t.get('了结方式') or '')) else ''}"
                              for t in _rows_h_)
            L.append(f"| {code} | {r.get('名称','')} | {r.get('触发日','')} | {r.get('触发价','')} | "
                     f"{r.get('状态','')} | {_txt_h + ' 已结算，余仓持有' if _txt_h else '持有中'} | "
                     f"{r.get('最高收益%','')} | "
                     f"{('%.2f（%+.1f%%）' % (cur, flt)) if cur else '—'} |")
    else:
        L.append("本周无触发。")

    L.append("\n## 三、初动池信号明细（本周）\n")
    if sigs_win:
        L.append("| 信号日 | 代码 | 名称 | 介入价(T+1开盘) | T+5收益% | 结果 |")
        L.append("|---|---|---|---|---|---|")
        for s in sigs_win:
            r = _rp(s)
            if r:
                _tag = r["结果"]
                if not (w_lo is None or w_lo <= r.get("结算日", "") <= end.isoformat()):
                    _tag += f"（结算日 {r.get('结算日','')}，下周计）"
                L.append(f"| {r['信号日']} | {r['代码']} | {r['名称']} | {r['介入']:.2f} | {r['收益%']:+.2f} | {_tag} |")
            else:
                L.append(f"| {s['信号日']} | {s['代码']} | {s['名称']} | {s['现价']} | — | ⏳ 未到期/持有中 |")
    else:
        L.append("本周无新信号（或窗口内信号不足）。")
    # 2026-11-06 新增：跨周结算段。信号日在上周、结算（T+5到期/破MA5/硬止损）落在本周的信号，
    # 按结算日归属计入本周统计，此处单列，避免与「本周新信号」混读。
    if w_cross:
        L.append("\n**跨周结算（信号日在上周、结算落在本周，按结算日归属计入本节统计）**\n")
        L.append("| 信号日 | 代码 | 名称 | 介入价(T+1开盘) | 结算日 | 收益% | 结果 |")
        L.append("|---|---|---|---|---|---|---|")
        for r in sorted(w_cross, key=lambda x: x["结算日"]):
            L.append(f"| {r['信号日']} | {r['代码']} | {r['名称']} | {r['介入']:.2f} | {r['结算日']} | {r['收益%']:+.2f} | {r['结果']} |")

    L.append("\n## 四、异常与提示\n")
    notes = []
    # 2026-10-23：初动「-8%硬止损」为盘中口径（当日最低触及即出），日跟踪表为收盘口径，
    #   两者在"盘中破线、收盘拉回"的日子会分叉（拉卡拉 10-23 最低13.86≤止损13.87，收盘14.99）。
    #   周报采盘中口径（与V2规则一致），此处显式标注，避免与当日复盘"持有中"打架。
    _intraday_stop = []
    for _s in sigs_win:
        _r = warm_replay(_s["信号日"], _s["代码"], name=_s.get("名称", ""))
        if _r and _r["结果"] == "硬止损":
            _df = _load_kline(_s["代码"])
            if _df is not None and "收盘" in _df.columns and len(_df) >= 1:
                _intraday_stop.append((_s["名称"], float(_df["收盘"].astype(float).iloc[-1]),
                                       (float(_df["收盘"].astype(float).iloc[-1]) / _r["介入"] - 1) * 100))
    for _nm, _c, _ret in _intraday_stop:
        if _ret > -8:
            notes.append(
                f"**{_nm} 口径分叉**：初动 -8% 为盘中口径，本周最低已破止损价（周报按止损价结算 "
                f"-8.00%），但最新收盘 {_c:.2f}（{_ret:+.1f}%）已收回线上、日跟踪表仍显示持有中。"
                f"若实际按收盘口径执行则该笔不计止损。V2 规则明定盘中硬止损，周报以规则为准。")
    if sn < 3:
        notes.append(f"短线样本仅 {sn} 笔，判定不具统计意义；继续积累。")
    if sn == 0:
        # 2026-11-20：三池同时 0 笔时，必须显式区分「闸门休战」/「漏斗收敛」/「链路故障」，
        #   否则极易被读成策略失效。此处现场读闸门状态，写进产物（结论写脚本，不手改 md）。
        _sg = "（闸门状态读取失败，需现场核对）"
        try:
            from market_analysis import shortline_gate
            _ok, _why = shortline_gate()
            _sg = f"`shortline_gate()` 当前={'开闸' if _ok else '关闸'}：{_why}"
        except Exception:
            pass
        notes.append(f"**短线池本周 0 结算、0 新开**：{_sg}。关闸即设计性休战，非筛选器故障；"
                     "样本 0 笔，不对基线做漂移判定。")
    if tn < 3:
        notes.append(f"趋势池已了结样本 {tn} 笔；趋势持仓周期 2-4 周，周报窗口内常无结算属正常。")
    # 2026-10-23：趋势池连续 2 周 0 出票已定性为筛选器 bug（head(100) 按换手率截断漏票），
    #   根因与修复见 docs/策略台账_2026-09-20.md 与踩坑日记同日条目。此处每次生成时提示，
    #   避免被历史周报的旧结论反复误读成"阈值过严/市场无标的"。
    if tn == 0:
        # 2026-11-20：原③写死「今日温度 33<55」，本周实际 27，与事实冲突。
        #   改为生成时点动态读取温度与闸门阈值；读不到则不写具体数字，避免旧文案误导。
        _gate_txt = "（生成时点温度/%s 阈值需现场核对）" % "闸门"
        try:
            from market_analysis import calc_market_temperature
            from config import TREND_TEMP_MIN as _T_MIN
            _t_now, _ = calc_market_temperature()
            _gate_txt = f"（生成时点温度 {_t_now:.0f}，闸门阈值 {_T_MIN}）"
        except Exception:
            pass
        notes.append(
            "**趋势池 0 结算已定性为筛选器两根因，均已修（非\"无合格标的\"，也非阈值过严）**："
            "① `cand = df.head(100)` 按**换手率**降序截断，合格趋势票排名 139~944 位，100% 在截断线外 → "
            "已改前置\"涨跌幅 2.5~8%\"粗筛 + `TREND_SCAN_LIMIT` 100→400（2026-10-23）。"
            "② **修①后仍连续空仓**，2026-10-30 查实第二根因：东财/新浪日K在收盘后仍只到 **T-1**，"
            "而本函数用 T 日实时涨幅做条件5、用 T-1 收盘算 pos60/量能/均线 → 日期基准错位，当日真突破的票在 "
            "T-1 那天既没突破也没放量，必然双杀。已加 `_patch_today_bar()`：用本地 `data/klines` 的 T 日行补齐 hist，"
            "使指标与当日涨幅同基准。实测 10-30 修复前 `pick_trend_stocks` 返回 []，修复后重跑出 603027 千禾味业、"
            "600763 通策医疗（均横盘突破+MA多头+MACD水上+放量2.4~2.6倍）。"
            "③ **注意区分三种 0**：线上晨报趋势池为空也可能是 `trend_gate()` 温度闸门休战"
            + _gate_txt + " 判\"低温期趋势期望为负\"，"
            "属设计行为不是 bug；排查时先看闸门状态再怀疑筛选器。"
            "→ **教训：\"截断漏票\"与\"T-1 K线错位\"是两个独立 bug，修一个不能推另一个也已修好；"
            "而\"闸门休战\"是第三种 0，三者不可混为一谈。**")
    if wn < 3:
        _cross_txt = ""
        if w_cross:
            _cross_txt = (f"其中 {len(w_cross)} 笔为跨周结算（信号日在上周、T+5 到期落在本周："
                          + "、".join(f"{r['名称']} {r['收益%']:+.2f}%" for r in w_cross)
                          + f"，合计贡献均值 {sum(r['收益%'] for r in w_cross)/len(w_cross):+.2f}%）；"
                          "按结算日归属计入本周，否则会永久漏计。")
        notes.append(f"初动池本周结算 {wn} 条（T+5 未走完的不计结算）。{_cross_txt}"
                     "初动是 09-20 才升级的正式策略，样本积累中。")
    if wn == 0:
        notes.append("**初动池本周 0 结算**：若同时「本周无新信号」，属弱市缩量下量比（1.3~2.5）与"
                     "蓄势（10日振幅/量能比）/周线上扬条件叠加的漏斗收敛，非链路故障——"
                     "排查顺序：先看日跟踪表有无信号，再看 `warm_start_entry` 漏斗卡在哪一格，最后才查 K 线/数据。"
                     "0 笔不做漂移判定。")
    if wpl is not None and wpl > 4:
        notes.append("初动盈亏比高于基线 3.07：若为小样本请忽略；连续4周高于4.0 再考虑上调基线预期。")
    # 低位触发净值（单独披露）
    # 2026-11-06 修正：原固定文案「本周唯一正收益池」是写死的，该池本周 0 笔结算时
    #   仍会输出，与本表「低位触发 0 笔」自相矛盾。改为按当周结算笔数条件化表述。
    try:
        import sys as _sys
        _sys.path.insert(0, str(BASE / "scripts"))
        from low_pos_tracker import stats as _lp_stats
        _lps = _lp_stats().get("虚拟净值", {})
        if _lps:
            _lpw = ln or 0
            _lead = ""
            if _lpw:
                _lead = "（本周有结算，四池合计口径不应只看前三池）"
            else:
                _lead = "（本周该池 0 笔结算，净值为累计口径，勿与本表当周笔数混读）"
            notes.append(
                f"低位触发虚拟净值 {_lps.get('净值')}（累计 {_lps.get('累计收益率')}%，"
                f"已实现 {_lps.get('已实现盈亏')}，浮动 {_lps.get('浮动盈亏')}，"
                f"持仓 {_lps.get('持仓笔数')} 笔）{_lead}。")
    except Exception as _e:
        notes.append(f"低位触发净值读取失败：{_e}")
    # 2026-10-23：初动池漂移归因已闭环——三个候选改进（情绪分闸门 / pos60 下限 / 市场广度闸门）
    #   在全历史回测上全部证伪，参数不动。详见 docs/策略台账_2026-09-20.md 10-23 行。
    #   只在初动池明显偏离基线时提示，避免每周重复刷屏。
    if wn >= 3 and (wpl is not None and wpl < 1.0):
        notes.append(
            "**初动池漂移归因已完成（2026-10-23）——三个候选改进全历史回测全部证伪，参数不动**："
            "① \"买在情绪高点\"证伪（信号次日跳空 vs T+5 收益 r=0.03；情绪分≥80 反而 50% 胜率 vs <80 的 19%）；"
            "② \"加 pos60 下限\"证伪（25 条小样本看似低位置拖累，20416 条全样本方向反转：pos60 0-25% 均值 +1.36% > 60-81% 的 +0.94%，"
            "实测 0.32/0.35/0.40 三档闸门全部微降）；"
            "③ \"市场广度闸门\"证伪（最优档 3157 条口径下砍掉 9.8% 信号后累计收益 +9289.6%→+9147.7%，净增量为负）。"
            "**结论：初动低胜率是弱市环境固有回撤（10 月全池 MA20 上方占比均值仅 23.8%），非参数缺陷**，"
            "维持 59.0%/4.20%/3.07 基线，等环境修复。")
    L.append("\n".join(f"- {x}" for x in notes) if notes else "- 本周无异常。")

    out.write_text("\n".join(L), encoding="utf-8")
    print(out)
    print("\n".join(L))


if __name__ == "__main__":
    main()
