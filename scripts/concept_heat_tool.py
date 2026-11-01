# -*- coding: utf-8 -*-
"""概念板块热度：THS 概念指数日K → data/concept_heat.csv + 主线判定。

为什么需要它（2026-10-29 新增）：
  industry_heat.csv 只有同花顺 90 个二级**行业**，机器人这类「跨行业主题」被拆散
  到电机/通用设备/自动化设备/汽车零部件多个行业里，复盘「持续主线行业」只能拿
  电机当代餐，识别不出「人形机器人 5/5 日」这种真正的主线。本模块补概念维度。

设计取舍：
  - 只盯白名单（WATCH_CONCEPTS，约 40 个主流概念），不做 375 个全量。
    THS 概念指数是逐个 symbol 拉 K 线，全量 375 个要 4 分钟以上且失败重试更慢；
    白名单覆盖当下绝大多数主线题材，成本约 30-60 秒。
  - 落盘列与 industry_heat.csv 完全一致：日期, 板块, 涨跌幅，便于复用同一套
    「近 N 日排名进前 top_n」的主线判定逻辑。
  - 失败容错：单个概念拉不到只跳过，不阻断；覆盖率不足 60% 时不覆盖已有当日行，
    避免半截数据把完整快照削掉（与 close_review._refresh_heat_today 同策略）。
"""
import csv
import os
import sys
import time
from pathlib import Path

BASE = Path(__file__).resolve().parent.parent
CONCEPT_HEAT_FILE = BASE / "data" / "concept_heat.csv"

# 白名单：当下主流题材概念（THS 命名，须与 stock_board_concept_name_ths 一致）
WATCH_CONCEPTS = [
    # 机器人 / 具身智能产业链
    "人形机器人", "机器人概念", "减速器",
    # AI 算力硬件
    "共封装光学(CPO)", "PCB概念", "存储芯片", "芯片概念", "算力租赁",
    "数据中心(AIDC)", "东数西算(算力)", "AI应用", "AI智能体", "AI眼镜",
    # 新能源 / 电力
    "固态电池", "锂电池概念", "光伏概念", "储能", "智能电网", "可控核聚变", "稀土永磁",
    # 医药
    "创新药",
    # 军工 / 航天 / 低空
    "军工", "商业航天", "卫星导航", "低空经济",
    # 前沿题材
    "量子科技", "脑机接口", "短剧游戏", "数据要素",
]

# 概念 → 语义分组（供归因/展示时合并同类项，可留空）
CONCEPT_GROUP = {
    "人形机器人": "机器人", "机器人概念": "机器人", "减速器": "机器人",
    "共封装光学(CPO)": "算力", "PCB概念": "算力", "存储芯片": "算力",
    "芯片概念": "算力", "算力租赁": "算力", "数据中心(AIDC)": "算力",
    "东数西算(算力)": "算力", "AI应用": "AI", "AI智能体": "AI", "AI眼镜": "AI",
    "固态电池": "新能源", "锂电池概念": "新能源", "光伏概念": "新能源",
    "储能": "新能源", "智能电网": "新能源", "可控核聚变": "新能源",
    "稀土永磁": "上游材料",
    "创新药": "医药",
    "军工": "军工航天", "商业航天": "军工航天", "卫星导航": "军工航天",
    "低空经济": "低空",
    "量子科技": "前沿", "脑机接口": "前沿", "短剧游戏": "传媒", "数据要素": "数据",
}


def load_concept_heat():
    """读 concept_heat.csv → (rows, days)。rows 为 DictReader 行列表。"""
    if not CONCEPT_HEAT_FILE.exists():
        return [], []
    with CONCEPT_HEAT_FILE.open(encoding="utf-8") as f:
        rows = list(csv.DictReader(f))
    days = sorted({str(r.get("日期", "")) for r in rows if r.get("日期")})
    return rows, days


def _fetch_concept_daily(symbol, start, end):
    """THS 概念指数日K → [(日期, 涨跌幅%)]。涨跌幅=收盘价环比。"""
    import akshare as ak
    df = ak.stock_board_concept_index_ths(symbol=symbol, start_date=start, end_date=end)
    if df is None or df.empty or "收盘价" not in df.columns:
        return []
    df = df.copy()
    df["日期"] = df["日期"].astype(str)
    closes = df["收盘价"].astype(float).tolist()
    res = []
    for i in range(1, len(df)):
        if not closes[i - 1]:
            continue
        res.append((df.iloc[i]["日期"], round((closes[i] / closes[i - 1] - 1) * 100, 2)))
    return res


def refresh(today, concepts=None, lookback_days=45, quiet=False):
    """拉取白名单概念近 lookback_days 日涨幅，增量合并落盘。

    today 为报告日（YYYY-MM-DD）；只保留 <= today 的记录。返回落盘的概念数。
    失败不抛异常（顶层 try 包住），保证不阻断复盘主流程。
    """
    concepts = concepts or WATCH_CONCEPTS
    try:
        import pandas as pd
        start = (pd.Timestamp(today) - pd.Timedelta(days=lookback_days)).strftime("%Y%m%d")
        end = (pd.Timestamp(today) + pd.Timedelta(days=2)).strftime("%Y%m%d")
    except Exception:
        start, end = "20260101", str(today).replace("-", "")

    existing = {}
    if CONCEPT_HEAT_FILE.exists():
        with CONCEPT_HEAT_FILE.open(encoding="utf-8") as f:
            for r in csv.DictReader(f):
                if r.get("日期") and r.get("板块"):
                    existing[(r["日期"], r["板块"])] = r["涨跌幅"]

    got, failed = 0, []
    for i, name in enumerate(concepts, 1):
        try:
            daily = _fetch_concept_daily(name, start, end)
        except Exception:
            failed.append(name)
            continue
        if not daily:
            failed.append(name)
            continue
        for d, pct in daily:
            if d <= today:
                existing[(d, name)] = f"{pct:.2f}"
                got += 1
        if not quiet and i % 10 == 0:
            print(f"[概念热度] 进度 {i}/{len(concepts)}")

    if not got:
        print("[概念热度] ⚠️ 全部概念拉取失败，跳过落盘")
        return 0

    rows = [{"日期": d, "板块": b, "涨跌幅": v} for (d, b), v in existing.items()]
    rows.sort(key=lambda x: (x["日期"], x["板块"]))
    tmp = CONCEPT_HEAT_FILE.with_suffix(".csv.tmp")
    with tmp.open("w", newline="", encoding="utf-8") as f:
        w = csv.DictWriter(f, fieldnames=["日期", "板块", "涨跌幅"])
        w.writeheader()
        w.writerows(rows)
    os.replace(tmp, CONCEPT_HEAT_FILE)
    if not quiet:
        print(f"[概念热度] {len(concepts) - len(failed)}/{len(concepts)} 概念写入 {got} 条"
              + (f"，失败: {','.join(failed[:5])}" if failed else ""))
    return len(concepts) - len(failed)


def concept_status(name, today, window=5, top_n=10, rows=None):
    """概念近 window 个交易日的排名热度。

    统计该概念涨跌幅在当日全部概念中的排名进入前 top_n 的天数：
        >= ceil(window*0.6) → 🔥主线
        >= 1                → 🌤升温
        0                   → ❄️冷门
    返回 (tag, rank_days, total_days, last_rank)
    """
    if rows is None:
        rows, _ = load_concept_heat()
    if not rows:
        return "❄️冷门", 0, 0, None
    rows_today = [r for r in rows if str(r.get("日期", "")) <= today]
    days = sorted({str(r["日期"]) for r in rows_today})[-window:]
    if not days:
        return "❄️冷门", 0, 0, None
    rank_days, last_rank = 0, None
    for d in days:
        day_rows = [r for r in rows_today if r["日期"] == d
                    and str(r.get("涨跌幅", "")).replace("-", "").replace(".", "").isdigit()]
        if not day_rows:
            continue
        day_rows.sort(key=lambda x: float(x["涨跌幅"]), reverse=True)
        for i, r in enumerate(day_rows, 1):
            if str(r["板块"]).strip() == name:
                last_rank = i
                if i <= top_n:
                    rank_days += 1
                break
    total = len(days)
    if rank_days >= max(1, int(total * 0.6)):
        return "🔥主线", rank_days, total, last_rank
    if rank_days >= 1:
        return "🌤升温", rank_days, total, last_rank
    return "❄️冷门", rank_days, total, last_rank


def mainline_concepts(today, window=5, top_n=10, rows=None, min_cum=0.0):
    """返回 [(概念, 上榜天数, 总天数, 今日涨幅, 5日累计)]，按上榜天数降序。

    min_cum：5 日累计涨幅下限（默认 0）。纯排名法在普跌日会把「跌得少」的概念
    也算主线（如 10-28 短剧游戏 5 日 -1.75% 仍上榜 4/5 日），加绝对门槛后
    只留真正上涨的概念。传 None 关闭该过滤。
    """
    if rows is None:
        rows, _ = load_concept_heat()
    if not rows:
        return []
    days = sorted({str(r["日期"]) for r in rows if str(r.get("日期", "")) <= today})[-window:]
    out = []
    for name in sorted({r["板块"] for r in rows}):
        tag, rd, td, _ = concept_status(name, today, window=window, top_n=top_n, rows=rows)
        if tag != "🔥主线":
            continue
        pcts = [float(r["涨跌幅"]) for d in days for r in rows
                if r["日期"] == d and r["板块"] == name
                and str(r.get("涨跌幅", "")).replace("-", "").replace(".", "").isdigit()]
        cum = round(sum(pcts), 2) if pcts else 0.0
        if min_cum is not None and cum < min_cum:
            continue
        today_pct = None
        for r in rows:
            if r["日期"] == (days[-1] if days else "") and r["板块"] == name:
                today_pct = r["涨跌幅"]
        out.append((name, rd, td, today_pct, cum))
    out.sort(key=lambda x: (-x[1], -x[4]))
    return out


if __name__ == "__main__":
    sys.path.insert(0, str(BASE / "scripts"))
    import fetch_data  # noqa: F401  直连 patch
    t = sys.argv[1] if len(sys.argv) > 1 else time.strftime("%Y-%m-%d")
    n = refresh(t)
    print(f"覆盖概念 {n} 个 → {CONCEPT_HEAT_FILE}")
    for row in mainline_concepts(t):
        print(f"  🔥 {row[0]:12s} {row[1]}/{row[2]}日 今日{row[3]}% 5日累计{row[4]:+.2f}%")
