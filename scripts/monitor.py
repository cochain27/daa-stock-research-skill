# -*- coding: utf-8 -*-
"""盘中实时监控：持仓止损/止盈 + 今日推荐股买点/卖点触发
只在有新触发时输出告警（state文件防重复推送）；无触发输出一行状态。
"""
import json
from datetime import datetime
from pathlib import Path
import requests
from fetch_data import get_realtime_quotes

BASE = Path(__file__).resolve().parent.parent
DATA = BASE / "data"
STATE_PATH = DATA / "monitor_state.json"
PICKS_PATH = DATA / "today_picks.json"


def _load(path, default):
    try:
        return json.loads(Path(path).read_text(encoding="utf-8"))
    except Exception:
        return default


def _save(path, obj):
    Path(path).write_text(json.dumps(obj, ensure_ascii=False, indent=1), encoding="utf-8")


def _is_trading_day():
    """行情源最新时间戳日期 == 今日 → 交易日。节假日/休市时行情停在上一个交易日收盘。

    2026-10-01 修复：脚本无交易日校验，国庆假期用 09-30 收盘价触发并误推微信。
    """
    try:
        s = requests.Session()
        s.trust_env = False
        r = s.get("https://qt.gtimg.cn/q=sh000001", timeout=10)
        r.encoding = "gbk"
        f = r.text.split("~")
        ts = f[30] if len(f) > 30 else ""
        return bool(ts) and ts[:8] == datetime.now().strftime("%Y%m%d")
    except Exception:
        return True   # 取不到行情时不做拦截，交下游逻辑判断


def run_monitor():
    if not _is_trading_day():
        print("【盘中监控】非交易日（行情停留于上一交易日收盘），跳过")
        return
    today = datetime.now().strftime("%Y-%m-%d")
    picks = _load(PICKS_PATH, [])
    state = _load(STATE_PATH, {})
    today_state = state.setdefault(today, {})

    # 加载台账中未结清的推荐股（今日推荐 + 历史仍在跟踪池）
    # 2026-10-30 修复：原仅趋势+短线双池，低位触发台账（第 3 台账）持有中票完全没被监控。
    # 三池各自独立 try，任一模块异常不影响其余池。
    open_picks = []
    for _mod in ("trend_tracker", "short_tracker", "low_pos_tracker"):
        try:
            _m = __import__(_mod)
            open_picks += _m.load_open_picks()
        except Exception:
            pass

    # 合并代码：今日推荐优先用 today_picks 的 buy 数据；台账补充历史跟踪股
    track_map = {}
    for p in picks:
        track_map[str(p["symbol"])] = {
            "名称": p.get("名称", p["symbol"]),
            "buy": p.get("buy", {}),
            "策略标签": p.get("strategy_tag", "波段"),
            "展期": False,
        }
    for r in open_picks:
        code = r["代码"]
        if code not in track_map:
            track_map[code] = {
                "名称": r["名称"],
                "buy": {
                    "止损价": r.get("止损"), "止盈1": r.get("止盈1"), "止盈2": r.get("止盈2"),
                    "建议买价区间": r.get("买区"), "基准价": r.get("基准价"),
                },
                "策略标签": r.get("策略标签", "波段"),
                "展期": r.get("状态") == "展期中" or ("展期" in (r.get("备注") or "")),
            }

    codes = list(track_map.keys())
    quotes = get_realtime_quotes(list(set(codes)))
    alerts = []

    # ===== 跟踪池触发（今日新推荐 + 历史未结清） =====
    for code, info in track_map.items():
        q = quotes.get(code)
        if not q:
            continue
        price = q["现价"]
        b = info.get("buy", {})
        name = info.get("名称", code)
        seen = today_state.setdefault(f"t_{code}", [])
        base = None
        try:
            base = float(b.get("基准价")) if b.get("基准价") else None
        except (ValueError, TypeError):
            pass

        def _f(v):
            try:
                return float(v) if v not in (None, "") else None
            except (ValueError, TypeError):
                return None

        # 2026-09-11 修复：短线止损口径统一为 config.SHORT_STOP_LOSS（基准价重算），
        # 与 short_tracker.update_track / daily_report 发报前刷新一致 —— 此前台账静态止损
        # （-4% 时代写入）与盘中动态止损（-5.5%）不一致：监控报 47.32，台账 46.54。
        # 止盈档位读台账字段（update_track 的 +5% 减半 + 移动止损 MA10 清仓），展期票直接用台账止盈。
        from config import SHORT_STOP_LOSS, LOW_POS_ENTRY_FIRED_STOP
        checks = []
        stop = None
        tp1 = _f(b.get("止盈1"))
        tp2 = _f(b.get("止盈2"))
        breakout = _f(b.get("突破买点"))
        extended = info.get("展期", False)
        tag = info.get("策略标签", "波段")
        if tag == "短线" and base and base > 0:
            stop = round(base * (1 + SHORT_STOP_LOSS), 2)   # 统一 -5.5%（覆盖台账旧值）
        elif tag == "低位触发" and base and base > 0:
            # 2026-10-30：低位触发止损口径统一为 LOW_POS_ENTRY_FIRED_STOP（-8%，相对触发价），
            # 与 low_pos_tracker.update_track 一致。台账静态止损列存的是蓄势期旧值（约 -10%），口径不同。
            stop = round(base * (1 + LOW_POS_ENTRY_FIRED_STOP), 2)
        else:
            stop = _f(b.get("止损价"))

        tag_icon = ("⚡短线" if tag == "短线"
                    else "🔻低位" if tag == "低位触发"
                    else ("🟢展期" if extended else "📈波段"))
        if stop and price <= stop:
            checks.append(("止损", f"⛔ 跟踪池 {name}({code}) {tag_icon} 现价{price} 跌破止损{stop}，移除跟踪"))
        # 止盈2告警：短线策略 2026-09-20「新出场」固化后无 +8% 清仓档（台账旧值不再触发），
        # 仅展期/波段/低位触发票保留
        if tp2 and price >= tp2 and tag != "短线":
            pct = "+25%" if tag == "低位触发" else ("+15%" if extended else "+10%")
            checks.append(("止盈2", f"💰 跟踪池 {name}({code}) {tag_icon} 现价{price} 达止盈2 {tp2}（{pct}），清仓移除"))
        if tp1 and price >= tp1:
            pct = ("+15%" if tag == "低位触发"
                   else "+10%" if extended else ("+5%" if tag == "短线" else "+6%"))
            checks.append(("止盈1", f"💰 跟踪池 {name}({code}) {tag_icon} 现价{price} 达止盈1 {tp1}（{pct}），建议减半"))

        lo, hi = None, None
        rng = str(b.get("建议买价区间", ""))
        if "-" in rng:
            try:
                lo, hi = [float(x) for x in rng.split("-")]
            except ValueError:
                pass
        elif rng.strip():   # 单值区间（冰点抄底 `"{base}"`）：±1% 内视为在买区
            try:
                lo, hi = float(rng) * 0.99, float(rng) * 1.01
            except (ValueError, TypeError):
                pass
        if breakout and price >= breakout:
            checks.append(("突破买点", f"🔥 跟踪池 {name}({code}) 现价{price} 突破买点{breakout}，可按计划介入"))
        # 低位触发票=已虚拟建仓，回踩买区不应再提示「进入买区」（建仓动作已完成，只会造成噪音）
        if lo and hi and lo <= price <= hi and tag != "低位触发":
            checks.append(("进入买区", f"🎯 跟踪池 {name}({code}) 现价{price} 进入建议买区 {rng}，可挂单"))

        for level, msg in checks:
            if level not in seen:
                alerts.append(msg)
                seen.append(level)

    _save(STATE_PATH, state)
    now = datetime.now().strftime("%H:%M")
    if alerts:
        print(f"【盘中触发 {now}】")
        for a in alerts:
            print(a)
        # 微信推送告警
        try:
            from notify import push_alert
            ok, ch, msg = push_alert(f"⚡ 盘中触发 {now}", "\n".join(alerts))
            print(f"[微信推送] {'成功' if ok else '跳过/失败: '+msg}")
        except Exception:
            pass
    else:
        # 无触发也输出跟踪池现价快照
        snap = []
        for code, info in track_map.items():
            q = quotes.get(code)
            if q and info.get("buy", {}).get("基准价"):
                try:
                    pct = (q["现价"] / float(info["buy"]["基准价"]) - 1) * 100
                    snap.append(f"{info['名称']}{q['现价']}({pct:+.1f}%)")
                except (ValueError, TypeError):
                    pass
            elif q:
                snap.append(f"{info['名称']}{q['现价']}")
        print(f"【盘中监控 {now}】无触发。跟踪池：{'、'.join(snap) if snap else '无数据'}")


if __name__ == "__main__":
    # 2026-10-01 新增：休市日直接跳过（自动化 rrule 只看周一至周五，无交易日历）。
    # DAA_FORCE_RUN=1 可强制运行（手动调试用）。
    import os as _os
    if _os.environ.get("DAA_FORCE_RUN") != "1":
        try:
            from trade_calendar import is_trading_day, next_trading_day
            from datetime import date as _date
            if not is_trading_day(_date.today()):
                print(f"[盘中监控] {_date.today()} 非交易日（法定休市），跳过。"
                      f"下一个交易日 {next_trading_day(_date.today())}")
                raise SystemExit(0)
        except SystemExit:
            raise
        except Exception:
            pass
    run_monitor()
