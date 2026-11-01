# -*- coding: utf-8 -*-
"""日报生成：完整日报 + 精简版推送文本"""
import os as _os
import sys
from datetime import datetime
import pandas as pd

# 2026-10-10 补跑支持：外部注入报告日期（DAA_REPORT_DATE=YYYY-MM-DD），
# 否则凌晨/补跑时 now() 会把「次日名 + 前日数据」错配（10-09 复盘误用 10-08 数据的根因）。
TODAY = _os.environ.get("DAA_REPORT_DATE") or datetime.now().strftime("%Y-%m-%d")
from market_analysis import calc_market_temperature, safe_market_temperature, decide_position, single_stock_position, judge_market_env
from stock_screener import (top_industry_boards, pick_top_stocks, value_screen, pick_quality,
                            pick_shortline_stocks, pick_trend_stocks, bottom_fishing_picks,
                            _is_trend, _is_short)
from fetch_data import get_market_snapshot, get_industry_boards, get_realtime_quotes
from trend_tracker import log_picks as trend_log, analyze_track_pool as trend_analyze
from short_tracker import log_picks as short_log, analyze_track_pool as short_analyze, roll_backtest
from skill_bridge import get_sector_rps, get_stock_score, get_value_decision
from config import (PUSH_DIR, REVIEW_DIR,
                    SHORT_STOP_LOSS, SHORT_TAKE_PROFIT_1, SHORT_TAKE_PROFIT_2,
                    TREND_STOP_LOSS,
                    TREND_ENABLED, TREND_MAX_PICKS, BOTTOM_FISHING_TEMP_MAX)

# 低位埋伏候选（观察池）：收盘后扫描 T-1 蓄势候选，不作为买入推荐
try:
    from low_pos_entry import pick_low_pos_entry
    LOW_POS_ENTRY_ENABLED_REPORT = True
except Exception:
    LOW_POS_ENTRY_ENABLED_REPORT = False

# 温和放量初动池（第三策略）：只读缓存选股，K线更新由独立步骤负责
try:
    from warm_start_entry import pick_warm_start
    WARM_START_ENABLED_REPORT = True
except Exception:
    WARM_START_ENABLED_REPORT = False

# 低位观察池连续追踪（近10天在册票）：与收盘复盘共用同一数据源（watch_history.csv）
# 2026-09-24 修复：晨报 (2) 段此前错接趋势/短线推荐跟踪池，改为低位池自身追踪，
#   与复盘 _track_watch_pool 完全一致，消除两报展示差异。
try:
    from close_review import _track_watch_pool
    from industry_heat_tool import industry_heat_status as _ind_heat_status
    LOW_POS_TRACK_ENABLED = True
except Exception:
    LOW_POS_TRACK_ENABLED = False

# 低位触发台账（2026-10-20 第 3 台账）：已触发票「推荐即虚拟成交」，计入虚拟净值；T+30 自动离场
try:
    from low_pos_tracker import stats as lowpos_stats
    LOWPOS_STATS_ENABLED = True
except Exception:
    LOWPOS_STATS_ENABLED = False


def generate_full_report(temp, details, pos_advice, boards, picks, rps_rows=None, track_rows=None, track_overview=None,
                         market_env=None, env_desc=None, env_reason=None,
                         low_pos_picks=None, warm_picks=None):
    """生成完整日报 markdown"""
    today = TODAY
    lines = []
    # 四池分组（速览与推荐个股共用；短线激进/右侧趋势为正式策略1、2，初动池为第3策略，
    #   低位启动观察池为第4池——触发后进「低位触发」台账，与前三池并列计入虚拟净值。
    #   2026-10-23：原文案与口径都还是"三池"，实际已有四本台账，全文案统一改四池。）
    short_list = [p for p in picks if _is_short(p)]
    trend_list = [p for p in picks if _is_trend(p)]
    band_list = [p for p in picks if p.get("strategy_tag") not in ("短线", "趋势")]  # 旧波段兼容
    trend_all = trend_list or band_list
    lines.append(f"# 大A每日投研日报 {today}\n")

    # —— 00 今日速览（首屏：温度+仓位+今日机会分池导读）——
    lines.append("## 00 · 今日速览\n")
    env_s = f"环境【{market_env}】｜ " if market_env else ""
    lines.append(f"**市场温度：{temp:.0f}/100** ｜ {env_s}**仓位建议：{pos_advice[0]}**")
    lines.append(f"{pos_advice[1]}\n")
    lines.append("**今日机会**（四池分开列，均无推荐时合并提示）")
    if picks:
        if trend_all:
            names = "、".join(f"{p['名称']}({p['symbol']})" for p in trend_all[:4])
            lines.append(f"- 📈右侧趋势池 {len(trend_all)} 只：{names}（详情见 03）")
        if short_list:
            names = "、".join(f"{p['名称']}" for p in short_list[:4])
            lines.append(f"- ⚡短线激进池 {len(short_list)} 只：{names}（详情见 03）")
    if warm_picks:
        names = "、".join(f"{w['名称']}" for w in warm_picks[:4])
        more = f" 等{len(warm_picks)}只" if len(warm_picks) > 4 else ""
        lines.append(f"- 🔥初动池（第3策略）{len(warm_picks)} 只候选：{names}{more}（详情见 03）")
    if not picks and not warm_picks:
        lines.append("- 今日四池均无推荐/候选，观望为主")
    lines.append("")

    # —— 01 市场环境（温度/仓位已在速览，此处只放判定依据与维度明细）——
    lines.append("## 01 · 市场环境\n")
    if market_env:
        lines.append(f"**环境判定：{market_env}（{env_desc}）**")
        lines.append(f"**判定依据：{env_reason}**\n")
    # 维度表：数据不足的维度折叠为一行，避免占位噪音
    _valid = {k: v for k, v in details.items()
              if "数据不足" not in str(v.get("说明", "")) and "待补" not in str(v.get("说明", ""))}
    _missing = [k for k in details if k not in _valid]
    if _valid:
        lines.append("| 维度 | 分值 | 说明 |")
        lines.append("|------|------|------|")
        for k, v in _valid.items():
            lines.append(f"| {k} | {v['分']:.0f} | {v['说明']} |")
        lines.append("")
    if _missing:
        lines.append(f"> 维度数据待补：{'、'.join(_missing)}（数据源暂缺，不影响温度主判定）\n")

    # 板块
    lines.append("## 02 · 强势板块\n")
    boards_preopen = boards is not None and not boards.empty and \
        pd.to_numeric(boards.get("涨跌幅"), errors="coerce").fillna(0).abs().sum() == 0
    if boards is not None and not boards.empty:
        if boards_preopen:
            lines.append("> 盘前模式：集合竞价阶段板块无涨跌数据，下表仅供参考，开盘后以盘中为准\n")
        lines.append("| 板块 | 涨跌幅% | 换手率% | 领涨股 |")
        lines.append("|------|--------|---------|--------|")
        for _, b in boards.head(6).iterrows():
            name = b.get("板块名称", "")
            chg = b.get("涨跌幅", "")
            hs = b.get("换手率", "")
            lead = b.get("领涨股票", "")
            chg = f"{chg:.2f}" if pd.notna(chg) else "-"
            hs = f"{hs:.2f}" if pd.notna(hs) else "-"
            lead = str(lead) if pd.notna(lead) else "-"
            lines.append(f"| {name} | {chg} | {hs} | {lead} |")
    else:
        lines.append("> 今日板块数据缺失（数据源未返回），以盘中实际板块行情为准\n")
    lines.append("")

    # RPS中期相对强度（stock-researcher 交叉维度）
    if rps_rows:
        lines.append("### 中期相对强度（RPS，申万口径，周级别）\n")
        lines.append("| 排名 | 板块 | RPS | 百分位 | 20日 | 60日 | 趋势 |")
        lines.append("|------|------|-----|--------|------|------|------|")
        for i, r in enumerate(rps_rows[:8], 1):
            lines.append(f"| {i} | {r['板块']} | {r['RPS']:+.1f} | {r['百分位']}% | {r['20d']:+.1f}% | {r['60d']:+.1f}% | {r['趋势']} |")
        lines.append("> 当日涨幅榜看脉冲，RPS榜看中期主线——两者共振的板块优先级最高")
        lines.append("")

    # 推荐个股（分池列出：右侧趋势池 / 短线激进池 / 温和放量初动池；编号连续）
    # 2026-10-30 修复：标题只数 picks(趋势+短线)，把同段渲染的初动候选漏在计数外 →
    #   出现「推荐个股(0只) + 今日无合格推荐」却紧接着列出 2 只初动候选的自相矛盾版面。
    _warm_n = len(warm_picks or [])
    lines.append(f"## 03 · 推荐个股（{len(picks) + _warm_n}只）\n")
    if not picks and not _warm_n:
        lines.append("> ⚠️ **今日无合格推荐**：涨停剔除+行业去重后无达标标的，建议空仓观望或等待回调\n")
    elif not picks:
        lines.append(f"> 趋势/短线通道今日无票（闸门休战或未达标），仅初动池 {_warm_n} 只候选，见下方分池\n")
    else:
        # 质量评估提示（波段通道用 pick_quality；短线通道独立判断）
        band_healthy, band_q = pick_quality(band_list, min_score=60)
        if band_list and not band_healthy:
            lines.append(f"> ⚠️ **波段通道质量提示**：{band_q}")
        short_low = [p for p in short_list if p["total"] < 60]
        if short_list and len(short_low) == len(short_list):
            lines.append(f"> ⚠️ **短线通道质量提示**：全部情绪分<60，短线情绪不足，谨慎参与")
        if lines[-1].startswith("> ⚠️"):
            lines.append("")
    # ============================================================
    # 2026-10-17 版面重构：03 段参考收盘复盘骨架——三池分列（📈趋势/⚡短线/🔥初动），
    #   每池 = 新增推荐 + 持有中跟踪（若有）；去掉 (1)-(4) 数字编号改小符号；
    #   趋势/短线持仓跟踪并入各自池后（原独立 (4) 推荐跟踪池已删除）。
    # ============================================================
    def _render_picks(plist):
        """渲染单个策略池的新增推荐详情（池内序号从 1 开始）"""
        out = []
        for i, p in enumerate(plist, 1):
            tag = p.get("strategy_tag", "波段")
            price = p.get("现价")
            chg = p.get("涨跌幅")
            ind = p.get("行业")
            tag_icon = "⚡短线" if tag == "短线" else ("📈趋势" if tag == "趋势" else "📈波段")
            out.append(f"### {i}. {p['名称']}（{p['symbol']}） {tag_icon}")
            ind_s = f" ｜ 行业：{ind}" if ind else ""
            zt_s = ""
            if p.get("近涨停"):
                zt_s = f" ｜ ⚠️近涨停/连板{p.get('连板数', 0)}"
            # 可展期标签（波段票专属，短线票不显示）
            ext_s = ""
            if tag == "波段" and p.get("可展期分") is not None:
                ext_s = f" ｜ {'🟢 可展期' if p['可展期分'] >= 12 else '🟡 纯波段'} {p['可展期分']}/20"
            if tag == "短线" and p.get("连板数") is not None:
                ext_s = f" ｜ 连板{p.get('连板数', 0)} 炸{p.get('炸板次数', 0)}次"
            out.append(f"- 现价：{price if price is not None else '-'} ｜ 当日涨跌：{chg if chg is not None else '-'}%{ind_s}{zt_s}{ext_s} ｜ **评分：{p['total']:.0f}/100**")
            if tag == "短线":
                # 短线通道：情绪评分维度
                tech_note = p.get("tech", {}).get("说明", "")
                out.append(f"- 情绪评分：{p['total']:.0f}/100（{tech_note}）")
                src = p.get("来源", "")
                if src:
                    out.append(f"- 候选来源：{src}（炸板池/涨停梯队/冲高强势票，只推未封死可成交的票）")
            else:
                out.append(f"- 价值面：{p['value']}/30（{p.get('说明','')}）｜ 技术面：{p['tech']['分']}/30 ｜ 资金面：{p['capital']}/25 ｜ 题材：{p['theme']}/15")
                out.append(f"- 技术说明：{p['tech']['说明']}")
            if tag == "波段" and p.get("可展期分") and p["可展期分"] >= 12 and p.get("可展期理由"):
                out.append(f"- 🟢 可展期依据：{'、'.join(p['可展期理由'])}（满28天趋势+量能 intact 可申请展期，最长60天；展期后无固定止盈，继续 MA10 跟踪）")
            cv = p.get("交叉验证")
            if cv and cv.get("score") is not None:
                conf = f"{cv['confidence']*100:.0f}%" if isinstance(cv.get("confidence"), (int, float)) else "-"
                out.append(f"- 🔁 交叉验证（stock-researcher）：{cv['score']:.0f}/100 {cv.get('signal','')} 置信{conf}")
            vd = p.get("价值投资")
            if vd and vd.get("verdict"):
                vscore = vd.get("score")
                vv = vd.get("verdict")
                vpart = " / ".join(f"{k}:{v:.0f}" for k, v in (vd.get("breakdown") or {}).items() if v is not None)
                out.append(f"- 💎 价值投资交叉验证：**{vv}**（{vscore}/100）{'｜数据不足' if vd.get('insufficient') else ''}" + (f" ｜ {vpart}" if vpart else ""))
            if p.get("近涨停"):
                out.append("- ⚠️ **不可追高**：已近涨停/连板，买不进或次日溢价风险高，请等回踩企稳或次日竞价再评估")
            if "当日已大涨" in str(p.get("tech", {}).get("说明", "")):
                out.append("- ⚠️ **追高风险提示**：该股当日已大涨，不宜追高，等待回踩企稳或次日竞价再评估")
            if p.get("buy"):
                b = p["buy"]
                # 差异化止损止盈文案
                if tag == "短线":
                    sl_note = "-4%止损（短线紧止损）"
                    tp_note = "+5%减半仓 / +8%清仓"
                    period_note = "目标3-5天，极限5天强制离场"
                else:
                    sl_note = "-6%止损"
                    tp_note = "无固定止盈：破MA10移动止盈 / 破MA20结构止损（让利润奔跑）"
                    period_note = "满28天触发展期评估（趋势+量能 intact 可展期≤2只，最长60天）"
                out.append("- 条件单建议：")
                out.append(f"  - 突破买入（右侧优先）：≥ {b.get('突破买点','-')}")
                out.append(f"  - 回踩买入（备用）：≤ {b.get('回踩买点','-')}")
                out.append(f"  - 建议买价区间：{b.get('建议买价区间','-')}（**推荐即虚拟成交：按推荐时实时价入账**）")
                out.append(f"  - 止损：{b.get('止损价','-')}（{sl_note}）")
                tp1_val = b.get('止盈1', '-')
                tp_display = f"{tp1_val}（{tp_note}）" if tp1_val else tp_note
                out.append(f"  - 止盈：{tp_display}")
                out.append(f"  - 周期：{period_note}")
                if tag == "波段" and p.get("可展期分") is not None and p["可展期分"] >= 12:
                    out.append(f"  - 展期后备选：满28天趋势+量能 intact 可展期 → 无固定止盈，继续 MA10 跟踪，最长60天")
            out.append("")
        return out

    def _track_nav(sub):
        """跟踪块标题净值后缀（仅非空净值显示；与复盘「短线净值 x（y%）」同口径）"""
        nav = ((sub or {}).get("虚拟净值") or {})
        if nav:
            return f"（净值 {nav.get('净值', 0):.0f}，累计 {nav.get('累计收益率', 0):+.2f}%）"
        return ""

    def _track_table(rows):
        """持仓跟踪表（列对齐收盘复盘，去掉策略列——池名已定策略）"""
        out = []
        out.append("| 名称 | 推荐日 | 现价 | 累计% | 最高% | 止损 | 止盈1 | 止盈2 | 操作建议 |")
        out.append("|------|--------|------|-------|-------|------|-------|-------|----------|")

        def _px2(v):
            if v is None or v == "" or v == "-":
                return "-"
            try:
                return f"{float(v):.2f}"
            except (ValueError, TypeError):
                return str(v)

        for r in rows:
            sl = _px2(r.get("更新止损") or r.get("止损价"))
            tp1 = _px2(r.get("更新止盈1") or r.get("止盈1"))
            tp2 = _px2(r.get("更新止盈2") or r.get("止盈2"))
            out.append(f"| {r['名称']} | {r['推荐日']} | {r['现价']} | {r['累计盈亏%']:+.1f}% | {r['最高收益%']:+.1f}% | {sl} | {tp1} | {tp2} | {r['建议']} |")
        return out

    # 拆分持仓跟踪：短线行入短线池，其余（趋势/展期/波段）入趋势池
    _track_rows_all = track_rows or []
    trend_rows = [r for r in _track_rows_all if (r.get("策略标签") or "趋势") != "短线"]
    short_rows = [r for r in _track_rows_all if r.get("策略标签") == "短线"]
    trend_sub = (track_overview or {}).get("趋势") or {}
    short_sub = (track_overview or {}).get("短线") or {}

    # ---- 📈 右侧趋势池（2-4周波段）：新增推荐 + 持有中跟踪 ----
    lines.append("### 📈 右侧趋势池\n")
    if trend_all:
        lines.extend(_render_picks(trend_all))
    if trend_rows:
        lines.append(f"**▎持有中跟踪**{_track_nav(trend_sub)}\n")
        lines.extend(_track_table(trend_rows))
        lines.append("")
    if not trend_all and not trend_rows:
        lines.append("> 今日无新推荐，趋势跟踪池为空。\n")
    elif not trend_all:
        lines.append("> 今日无新推荐。\n")
    elif not trend_rows:
        lines.append("> 趋势跟踪池为空。\n")

    # ---- ⚡ 短线激进池（3天快进快出）：新增推荐 + 持有中跟踪 ----
    lines.append("### ⚡ 短线激进池\n")
    if short_list:
        lines.extend(_render_picks(short_list))
    if short_rows:
        lines.append(f"**▎持有中跟踪**{_track_nav(short_sub)}\n")
        lines.extend(_track_table(short_rows))
        lines.append("")
    if not short_list and not short_rows:
        lines.append("> 今日无新推荐，短线跟踪池为空。\n")
    elif not short_list:
        lines.append("> 今日无新推荐。\n")
    elif not short_rows:
        lines.append("> 短线跟踪池为空。\n")
    # 组合分散提示
    inds = [p.get("行业") for p in picks if p.get("行业")]
    if inds:
        dup = {x for x in inds if inds.count(x) > 1}
        if dup:
            lines.append(f"> ⚠️ 组合提示：推荐中出现同行业扎堆（{'、'.join(dup)}），已按行业去重规则控制。若仍有重复，注意板块联动回撤风险")
        else:
            lines.append(f"> ✅ 组合分散：推荐覆盖 {len(set(inds))} 个不同行业（{'、'.join(dict.fromkeys(inds))}），板块联动风险较低")

    # 温和放量初动池（第3正式策略）—— 2026-09-20 升级：观察→正式策略，固化 V2 破MA5离场
    # 2026-10-17 版面重构：与收盘复盘对齐，标题改为复盘同款「🔥 温和放量初动池」
    lines.append("### 🔥 温和放量初动池\n")
    lines.append("> 第3策略 · T+1 开盘介入 · 无固定止盈最长 T+5\n")
    if not warm_picks:
        lines.append("> 今日无满足最优档画像的初动票（缩量调整日量比普遍<1.3，属正常），可关注明日更新。\n")
    else:
        # 2026-09-23 晚版面调整（用户拍板）：删「前10振幅」「量能比」列（蓄势证据列，筛选口径不变见脚注），加「行业热度」列
        lines.append("| 股票 | 行业热度 | 现价 | 量比 | 5日涨幅 | 60日位置 | 成交额 | 硬止损 |")
        lines.append("|------|----------|------|------|---------|----------|--------|--------|")
        try:
            from industry_heat_tool import prefetch_industries as _pf, stock_heat as _sh
            _pf([w["代码"] for w in warm_picks[:8]])
        except Exception:
            _sh = None
        for w in warm_picks[:8]:
            try:
                heat_s, _ = _sh(w["代码"], today)
            except Exception:
                heat_s = "—"
            lines.append(f"| {w['名称']} | {heat_s} | {w['现价']:.2f} | {w['量比']:.2f}x | {w['5日涨幅%']:+.1f}% | {w['60日位置']:.0%} | {w['成交额亿']:.1f}亿 | {w['止损价']:.2f} |")
        lines.append("")
    # 持有中跟踪（跨日）—— 2026-09-23 与收盘复盘版面对齐：新增该子表 + 行业热度列
    trows = []
    try:
        from strategy_notebook import warm_tracking_rows
        from industry_heat_tool import stock_heat
        trows = warm_tracking_rows(today)
        if trows:
            lines.append("**▎持有中跟踪**（-8%硬止损 · 破MA5次日离场 · 最长T+5）\n")
            # 2026-09-23 晚版面调整：加「最高浮盈」（T+1以来最高价相对信号日收盘，让利润奔跑的回吐可视化）与「硬止损」列
            lines.append("| 股票 | 行业热度 | 信号日 | 天数 | 现价 | 距信号 | 最高浮盈 | 破<br/>MA5 | 硬止损 | 建议 |")
            lines.append("|------|----------|--------|------|------|--------|----------|-------|--------|------|")
            for r in trows:
                last_s = f"{r['现价']:.2f}" if r["现价"] is not None else "—"
                dist_s = f"{r['距信号%']:+.1f}%" if r["距信号%"] is not None else "—"
                peak_s = f"{r['最高浮盈%']:+.1f}%" if r.get("最高浮盈%") is not None else "—"
                days_s = f"T+{r['天数']}" if r["天数"] is not None else "—"
                below_s = ("是" if r["破MA5"] else "否") if r["破MA5"] is not None else "—"
                try:
                    stop_s = f"{float(r['止损']):.2f}"
                except Exception:
                    stop_s = str(r.get("止损") or "—")
                try:
                    heat_s, _ = stock_heat(r["代码"], today)
                except Exception:
                    heat_s = "—"
                lines.append(f"| {r['名称']} | {heat_s} | {r['信号日'][5:]} | {days_s} | {last_s} | {dist_s} | {peak_s} | {below_s} | {stop_s} | {r['建议']} |")
            lines.append("")
    except Exception as e:
        print(f"[初动跟踪] 失败 {e}")
    # 2026-09-23 晚版面调整（用户拍板）：交易规则+口径脚注整体移出推送（操作信息已由表格列覆盖，口径入台账）

    # ============================================================
    # 2026-10-17 版面重构：原 (4) 📋 推荐跟踪池（趋势/短线合并表）已删除——
    #   趋势/短线持仓已并入各自池「▎持有中跟踪」，与收盘复盘骨架一致。
    # ============================================================

    # 低位埋伏候选池（观察池）—— 2026-09-12 新增
    # ⚠️ 本池为研究观察工具，非买入推荐。2026-09-30 起单路径（近期超卖路径已停用），仅供盘后研究参考。
    # 2026-09-21 版面重构：低位候选/连续追踪/风控提醒合并为「04 · 低位启动观察」三子段
    lines.append("## 04 · 低位启动观察\n")
    lines.append("### ▎今日低位埋伏候选\n")
    if not low_pos_picks:
        lines.append("> 今日无低位埋伏候选（T-1 蓄势形态扫描结果）。\n")
    else:
        lines.append("> ⚠️ **研究观察池**，**非买入推荐**，仅供盘后研究参考。\n")
        lines.append("| # | 名称 | MA20 | 现价 | 60日位置 | 距高% | 量比 | 成交额亿 | 止损 |")
        lines.append("|---|------|------|------|----------|-------|------|----------|------|")
        for i, p in enumerate(low_pos_picks, 1):
            # 2026-09-30 方案C：MA20 上行作排序优先键（软排序），展示「▲上行/—」供人工参考
            ma_icon = "▲上行" if p.get("MA20上行") else "—"
            close = p.get("现价", "-")
            pos60 = p.get("60日位置", "-")
            dist60 = p.get("dist60%", "-")
            lb = p.get("量比", "-")
            amt = p.get("成交额亿", "-")
            sl = p.get("止损价", "-")
            try: close = f"{float(close):.2f}"
            except: pass
            try: pos60 = f"{float(pos60):.1%}"
            except: pass
            try: dist60 = f"{float(dist60):+.0f}%"
            except: pass
            try: lb = f"{float(lb):.2f}x"
            except: pass
            try: amt = f"{float(amt):.1f}亿"
            except: pass
            try: sl = f"{float(sl):.2f}"
            except: pass
            lines.append(f"| {i} | {p['名称']} | {ma_icon} | {close} | {pos60} | {dist60} | {lb} | {amt} | {sl} |")
        lines.append("")
        lines.append("> 明日关注：若量比≥1.5x + 涨幅9-15% + 成交额4-16亿 + 突破MA20 → 可能触发买入信号（届时再做决策）\n")

    # ===== 连续追踪 =====
    # 2026-09-24 修复：低位观察池在册票（watch_history）为主体。
    # 2026-10-17 版面重构：趋势/短线持仓已并入 03 各自策略池，本段只保留低位观察池在册票。
    lines.append("### ▎连续追踪\n")
    # --- 低位观察池在册票（与收盘复盘 _track_watch_pool 同源）---
    low_tracked = []
    if LOW_POS_TRACK_ENABLED:
        try:
            low_tracked = _track_watch_pool(TODAY, lookback_days=10)
        except Exception as e:
            print(f"[低位追踪] 失败 {e}")
    low_old = [t for t in low_tracked if t["first_date"] != today]  # 当日新入池已在 (1) 候选表，不重复
    if low_old:
        lines.append("**低位观察池在册**（近10天持续关注）\n")
        lines.append("| 股票 | 行业热度 | 首现日 | 天数 | 现价 | 买点区间 | 止损 | 状态 |")
        lines.append("|------|----------|--------|------|------|----------|------|-------|")
        for t in low_old:
            cur = f"{t['cur_price']:.2f}" if t["cur_price"] else "—"
            sl = f"{t['stop_loss']:.2f}" if t["stop_loss"] else "—"
            chg = f"{t['chg_since_first']:+.1f}%" if t["chg_since_first"] is not None else "—"
            bz = t.get("buy_zone") or "—"
            heat_tag = "—"
            try:
                if _ind_heat_status:
                    heat_tag, rd, td, _ = _ind_heat_status(t.get("industry", ""), today)
                    heat_tag = heat_tag + (f"{rd}/{td}日" if rd else "")
            except Exception:
                pass
            act = t.get("action") or ""
            if act and act != "观察":
                status_merged = f"{t['status_tag']}·{act}"
            else:
                status_merged = t["status_tag"]
            # 2026-09-30：已触发票转持仓跟踪，不再按"临近止损"告警（改按止盈规则跟踪）
            _fired = bool(t.get("fired"))
            danger = (not _fired) and (t["status_tag"] in ("🚨触及止损",) or (t["stop_loss"] and t["cur_price"] and (t["cur_price"] - t["stop_loss"]) / t["cur_price"] <= 0.02))
            if _fired:
                flag = "🚀"
            else:
                flag = "🚨" if danger else ("⚠️" if t["status_tag"].startswith("📈连续") else "🆕")
            lines.append(f"| {flag} {t['name']} | {heat_tag} | {t['first_date']} | **{t['days_count']}** | {cur} {chg} | {bz} | {sl} | {status_merged} |")
        lines.append("")
        urgent = [t for t in low_old if not t.get("fired") and (t["days_count"] >= 3 or t["status_tag"] == "🚨触及止损" or (t["stop_loss"] and t["cur_price"] and (t["cur_price"] - t["stop_loss"]) / t["cur_price"] <= 0.02))]
        if urgent:
            lines.append(f"> ⚠️ 其中 **{len(urgent)} 只**已连续≥3天或临近止损，见上表 🚨/⚠️ 行，需人工优先决策。")
            lines.append("")
    else:
        lines.append("> 当前低位观察池无在册存量。今日新推荐将自动入池，收盘后启动连续追踪。\n")

    # ===== 低位触发台账（2026-10-20 第 3 台账）：已触发票计入推荐台账累计表现+虚拟净值 =====
    try:
        if LOWPOS_STATS_ENABLED:
            lst = lowpos_stats()
            if lst.get("累计推荐"):
                nav = lst.get("虚拟净值") or {}
                nav_s = f" · 虚拟净值 {nav.get('净值', 0):.0f}（累计 {nav.get('累计收益率', 0):+.2f}%）" if nav else ""
                lines.append(f"### ▎低位触发台账\n")
                lines.append(f"> 📊 累计触发 {lst['累计推荐']} 只 · 持有中 {lst['持有中']} · 已结清 {lst['已结清']} · 胜率 {lst['胜率']}{nav_s}\n")
                lines.append("> ⚙️ 已触发启动票自动入账跟踪：+15% 减半 · +25% 清仓 · 破MA5 离场 · -8% 止损 · 最长 T+30 自动离场\n")
    except Exception as _e:
        print(f"[低位触发台账] 展示失败 {_e}")

    lines.append("### ▎风控速查")
    lines.append("- 趋势票：-6% 止损 · 破MA20 离场 · 破MA10 移动止盈")
    lines.append("- 短线票：-5.5% 止损 · +5% 减半 · 破MA10 清仓 · 最长5天")
    lines.append("- 初动票：-8% 硬止损 · 破MA5 次日离场 · 最长T+5")
    lines.append("- 低位触发：-8% 止损 · +15% 减半 · +25% 清仓 · 破MA5 离场 · 最长T+30 自动离场")
    lines.append("")
    lines.append("---")
    lines.append("*免责声明：本报告为个人研究记录，不构成任何投资建议；市场有风险，据此操作风险自负。*")
    lines.append("*数据说明：K线为腾讯前复权口径，盘前/节假日部分维度数据缺失时以已得数据为准；推荐即虚拟成交（按推荐时实时价入账）。*")
    lines.append(f"*生成时间：{TODAY} {datetime.now().strftime('%H:%M')} ｜ 大A每日投研系统（三正式策略+一观察池）｜ Rachael*")
    return "\n".join(lines)


def generate_brief(temp, pos_advice, boards, picks, track_rows=None, track_overview=None, market_env=None,
                   low_pos_picks=None, warm_picks=None):
    """精简版推送文本"""
    today = TODAY[5:]
    regime = pos_advice[1].split('：')[0] if '：' in pos_advice[1] else pos_advice[1]
    env_s = f"[{market_env}] " if market_env else ""
    lines = [f"【大A投研 {today}】"]
    lines.append(f"{env_s}温度 {temp:.0f}/100 → 仓位 {pos_advice[0]}（{regime}）")
    if boards is not None and not boards.empty:
        top3 = "、".join(boards["板块名称"].astype(str).head(3).tolist())
        lines.append(f"强势板块：{top3}")
    lines.append(f"推荐{len(picks)}只：")
    for i, p in enumerate(picks, 1):
        b = p.get("buy", {})
        tag = p.get("strategy_tag", "波段")
        tag_s = "⚡短线" if tag == "短线" else "📈波段"
        price = p.get("现价")
        cv = p.get("交叉验证") or {}
        cv_score = f" 验{cv['score']:.0f}" if cv and cv.get('score') is not None else ""
        ext_s = ""
        if tag == "波段" and p.get("可展期分") is not None:
            ext_s = " 🟢" if p["可展期分"] >= 12 else " 🟡"
        # 止盈展示：趋势票无固定止盈，短线段显示两档目标价
        if tag == "短线":
            tp_disp = f"止盈{b.get('止盈1','-')}/{b.get('止盈2','-')}"
        else:
            tp_disp = "止盈MA10跟踪/MA20结构止损"
        lines.append(f"{i}. {p['名称']}({p['symbol']}) {tag_s} 评分{p['total']:.0f}{cv_score}{ext_s} "
                     f"突破≥{b.get('突破买点','-')} 回踩≤{b.get('回踩买点','-')} "
                     f"止损{b.get('止损价','-')} {tp_disp}")
    if track_rows:
        lines.append("跟踪池：")
        for r in track_rows:
            tag = "展期" if r.get("展期") else (r.get("策略标签") or "波段")
            tag_icon = "⚡" if tag == "短线" else ("🟢" if r.get("展期") else "📈")
            lines.append(f"- {r['名称']} {tag_icon}{tag} 持有{r['持有天数']}天 累计{r['累计盈亏%']:+.1f}% 最高{r['最高收益%']:+.1f}% → {r['建议']}")
        if track_overview:
            trend_nav = track_overview.get("趋势", {}).get("虚拟净值")
            short_nav = track_overview.get("短线", {}).get("虚拟净值")
            nav_parts = []
            if trend_nav:
                nav_parts.append(f"趋势净值{trend_nav.get('净值', 0):.0f}({trend_nav.get('累计收益率', 0):+.2f}%)")
            if short_nav:
                nav_parts.append(f"短线净值{short_nav.get('净值', 0):.0f}({short_nav.get('累计收益率', 0):+.2f}%)")
            nav_s = ("  " + " / ".join(nav_parts)) if nav_parts else ""
            lines.append(f"汇总：{track_overview['总只数']}只 平均{track_overview['平均盈亏']:+.1f}%{nav_s}｜{track_overview['建议']}")
    # 低位埋伏候选池（观察）—— 精简提示
    if low_pos_picks:
        names = "、".join(f"{p['名称']}({p['代码']})" for p in low_pos_picks[:3])
        suffix = "…" if len(low_pos_picks) > 3 else ""
        lines.append(f"📍低位埋伏（观察）{len(low_pos_picks)}只：{names}{suffix}（⚠️研究工具非推荐）")
    # 温和放量初动池（观察）—— 精简提示
    if warm_picks:
        wnames = "、".join(f"{w['名称']}" for w in warm_picks[:3])
        wsuffix = "…" if len(warm_picks) > 3 else ""
        lines.append(f"🔥初动池（观察）{len(warm_picks)}只：{wnames}{wsuffix}（⚠️研究工具非推荐）")
    return "\n".join(lines)


def run_daily():
    """主流程：分析→双通道选股（短线激进+右侧波段）→生成日报→虚拟盘建仓校验"""
    temp, details, _temp_ok = safe_market_temperature()
    pos_advice = decide_position(temp)
    snapshot = get_market_snapshot()
    industry, _src = get_industry_boards()
    boards = top_industry_boards(industry)

    # 市场环境判定（强势市→波段为主 / 弱势市→短线为主）
    from market_analysis import judge_market_env, shortline_gate, trend_gate
    from fetch_data import get_index_daily
    idx_df = get_index_daily("sh000001")
    market_env, env_desc, env_reason = judge_market_env(idx_df, temp, snapshot)

    # ===== 双策略选股（2026-09-05 架构：短线激进 + 右侧趋势） =====
    # ① 右侧趋势通道：横盘放量突破，2-4周持仓
    trend_picks = []
    if TREND_ENABLED:
        tg_open, tg_reason = trend_gate()
        if not tg_open:
            print(f"[右侧趋势] 休战：{tg_reason}")
        else:
            try:
                trend_picks = pick_trend_stocks(snapshot, boards=boards, n=TREND_MAX_PICKS)
                for p in trend_picks:
                    p["strategy_tag"] = "趋势"
                print(f"[右侧趋势] 推荐 {len(trend_picks)} 只: {', '.join(p['名称'] for p in trend_picks)}")
            except Exception as e:
                print(f"[右侧趋势] 出票异常 {e}")
    trend_codes = {p["symbol"] for p in trend_picks}

    # ② 短线激进通道：情绪驱动 or 冰点抄底
    short_picks = []
    gate_open, gate_reason = shortline_gate()
    if gate_open:
        try:
            short_picks = pick_shortline_stocks(snapshot, n=2, exclude_codes=trend_codes)
            for p in short_picks:
                p["strategy_tag"] = "短线"
        except Exception as e:
            print(f"[短线通道] 出票异常 {e}")
    else:
        print(f"[短线通道] 休战：{gate_reason}")
        # 冰点抄底：温度≤35时，即使短线休战也尝试冰点抄底
        # 2026-09-11 修复：temp_min 默认=SHORTLINE_TEMP_MIN(50)，温度<50 不出新短线票
        # （此前 temp≤35 直接开闸，与仓位档位 0% 避险冲突，弱势期出票期望为负）
        if temp <= BOTTOM_FISHING_TEMP_MAX:
            try:
                short_picks = bottom_fishing_picks(snapshot, temp=temp, exclude_codes=trend_codes, n=2)
                for p in short_picks:
                    p["strategy_tag"] = "短线"
                if short_picks:
                    print(f"[冰点抄底] 入选 {len(short_picks)} 只: {', '.join(p['名称'] for p in short_picks)}")
            except Exception as e:
                print(f"[冰点抄底] 出票异常 {e}")
    picks = trend_picks + short_picks

    # ===== stock-researcher 技能增强：RPS中期强度 + 入选股交叉验证 =====
    rps_rows = get_sector_rps()
    for p in picks:
        try:
            p["交叉验证"] = get_stock_score(p["symbol"])
        except Exception:
            p["交叉验证"] = None
        try:
            p["价值投资"] = get_value_decision(p["symbol"])
        except Exception:
            p["价值投资"] = None

    # ===== 低位埋伏候选池扫描（收盘后观察池）—— 2026-09-12 新增 =====
    low_pos_picks = []
    if LOW_POS_ENTRY_ENABLED_REPORT:
        try:
            low_pos_picks = pick_low_pos_entry(top=600, quiet=True)
            # 2026-09-21 修低位池膨胀：剔除已在池（观察中）的老票，只保留今日新信号
            from low_pos_entry import filter_active_pool
            low_pos_picks = filter_active_pool(low_pos_picks)
            print(f"[低位埋伏] 候选 {len(low_pos_picks)} 只: {', '.join(p['名称'] for p in low_pos_picks[:5])}"
                  + (f"…等" if len(low_pos_picks) > 5 else ""))
        except Exception as e:
            print(f"[低位埋伏] 扫描失败（{e}），跳过")

    # ===== 温和放量初动池扫描（第三策略观察池）—— 2026-09-20 新增，与收盘复盘一致 =====
    warm_picks = []
    if WARM_START_ENABLED_REPORT:
        try:
            warm_picks = pick_warm_start(top=600, update=False, quiet=True)
            if warm_picks:
                print(f"[初动池] 候选 {len(warm_picks)} 只: {', '.join(w['名称'] for w in warm_picks[:5])}"
                      + ("…等" if len(warm_picks) > 5 else ""))
            else:
                print("[初动池] 今日无候选")
        except Exception as e:
            print(f"[初动池] 扫描失败（{e}），跳过")

    # ===== 发报前最后一步：强制刷新最新实时行情（推荐股现价/涨跌幅） =====
    refresh_codes = [p["symbol"] for p in picks if p.get("symbol")]
    if refresh_codes:
        rt = get_realtime_quotes(refresh_codes)
        for p in picks:
            q = rt.get(str(p["symbol"]))
            if q:
                p["现价"] = q["现价"]
                p["涨跌幅"] = q["涨跌幅"]
                b = p.get("buy") or {}
                if b.get("基准价"):
                    base = q["现价"]
                    is_short = p.get("strategy_tag") == "短线"
                    b["突破买点"] = round(base * 1.02, 2)
                    b["回踩买点"] = round(min(base, base * 0.97), 2)
                    b["建议买价区间"] = f"{round(base * 0.97, 2)}-{round(base * 1.02, 2)}"
                    if is_short:
                        b["止损价"] = round(base * (1 + SHORT_STOP_LOSS), 2)
                        b["止盈1"] = round(base * (1 + SHORT_TAKE_PROFIT_1), 2)
                        # 新出场（2026-09-20 固化）：无 +8% 止盈2，减半后 MA10 移动止盈
                        b["止盈2"] = ""
                    else:
                        # 右侧趋势：变体B 去固定止盈，仅 -6% 止损 + MA10/MA20 跟踪（原误复用 +6% 通用止盈）
                        b["止损价"] = round(base * (1 + TREND_STOP_LOSS), 2)
                        b["止盈1"] = ""
                        b["止盈2"] = ""

    # 双策略分别落账（趋势入趋势台账，短线入短线台账；推荐即虚拟成交）
    try:
        trend_logged = trend_log(trend_picks, market_env) if trend_picks else 0
        short_logged = short_log(short_picks, market_env) if short_picks else 0
        print(f"[台账] 趋势新登记 {trend_logged} 条，短线新登记 {short_logged} 条")
    except Exception as e:
        print(f"[台账] 登记失败 {e}")

    # 落盘今日推荐股，供盘中监控脚本使用
    import json as _json
    _picks_path = PUSH_DIR.parent / "data" / "today_picks.json"
    try:
        _picks_path.write_text(_json.dumps(
            [{"symbol": p["symbol"], "名称": p["名称"], "buy": p.get("buy", {}),
              "strategy_tag": p.get("strategy_tag", "波段")} for p in picks],
            ensure_ascii=False, indent=1), encoding="utf-8")
    except Exception:
        pass

    # 双策略跟踪池分别分析
    trend_rows, trend_overview = trend_analyze()
    short_rows, short_overview = short_analyze()
    # 构建兼容层（同时满足 generate_brief 和 generate_full_report 的字段访问）
    total = trend_overview.get("总只数", 0) + short_overview.get("总只数", 0)
    total_pnl = (trend_overview.get("总盈亏", 0) + short_overview.get("总盈亏", 0))
    avg_pnl = round(total_pnl / total, 1) if total else 0
    track_rows = trend_rows + short_rows

    def _tag_advice(prefix, msg):
        # 追踪器消息已自带策略前缀（如"趋势跟踪池为空"），避免重复拼接"趋势趋势"
        msg = msg or "-"
        return msg if msg.startswith(prefix) else f"{prefix}{msg}"

    track_overview = {
        # 兼容 generate_brief / generate_full_report 直接访问字段
        "总只数": total,
        "总盈亏": round(total_pnl, 1),
        "平均盈亏": avg_pnl,
        "建议": f"{_tag_advice('趋势', trend_overview.get('建议', '-'))}；{_tag_advice('短线', short_overview.get('建议', '-'))}",
        # 嵌套结构供 generate_full_report 双净值展示
        "趋势": trend_overview,
        "短线": short_overview,
    }

    full = generate_full_report(temp, details, pos_advice, boards, picks, rps_rows, track_rows, track_overview,
                                 market_env=market_env, env_desc=env_desc, env_reason=env_reason,
                                 low_pos_picks=low_pos_picks, warm_picks=warm_picks)
    brief = generate_brief(temp, pos_advice, boards, picks, track_rows, track_overview,
                           market_env=market_env, low_pos_picks=low_pos_picks, warm_picks=warm_picks)

    # 风险日历排雷（2026-09-07 新增）：只提示不自动剔除，交由人工决策
    try:
        from risk_calendar import check as _rc_check, render_md as _rc_render
        _codes = [p.get("symbol") for p in picks if p.get("symbol")]
        _rows = _rc_check(_codes)
        if _rows:
            _name_of = {str(p.get("symbol")): p.get("名称", "") for p in picks}
            for r in _rows:
                r["name"] = _name_of.get(r["code"], "")
            full = full + _rc_render(_rows)
            _hi = [r for r in _rows if r["level"] == "高"]
            brief = brief + f"\n⚠️ 排雷：{len(_rows)} 只触发" + (
                f"（高危 {len(_hi)} 只：" + "、".join(
                    f"{r['name'] or r['code']}" for r in _hi) + "）" if _hi else "")
    except Exception as _e:
        print(f"[排雷] 跳过（{_e}）")

    today = TODAY
    path = PUSH_DIR / f"推送_{today}.md"
    path.write_text(full, encoding="utf-8")
    print(brief)
    print(f"\n[完整日报已保存] {path}")
    # 微信推送完整日报（--no-push 模式：仅选股登记，不推送——收盘复盘合一时用）
    if "--no-push" not in sys.argv:
        try:
            from notify import push_report
            ok, ch, msg = push_report(f"大A投研晨报 {today}", full)
            print(f"[微信推送] {'成功' if ok else '跳过/失败: '+msg}")
        except Exception:
            pass
    else:
        print("[微信推送] 跳过（--no-push 模式，仅选股登记）")
    return full, brief


if __name__ == "__main__":
    run_daily()
