# -*- coding: utf-8 -*-
"""信号互斥 / 做T时间铁律 / 止盈止损绝对防线 / 方向闸门（纯规则层，仅标准库）。

优先级：P0 止盈止损清仓 > 做T；P0.5 资金流否决 + 日线方向过滤（v3 新增）；
P1 安全区间开区间；P2 当日任一波段信号全天禁做T；P3 单日动作锁；
P4 波段窗口 10:00-14:50；P5 做T首动作仅上午、闭环仅下午；
P6 正T/反T每日各 1 次。状态由调用方以 dict 传入，本模块不读写文件、不联网。

market_context 由 bot.build_market_context() 传入（已联网取数），本模块只做裁决：
  fundflow_veto    : 主力资金净流出 → 强制静默买点 / 正T低吸
  daily_block_long : 现价跌破昨日均价且日线资金偏空 → 日内不做多（block）
  daily_downweight : 同上但采用降权模式（收紧量能与利润门槛，不直接屏蔽）
  block_close      : 是否连下午闭环接回也屏蔽（默认 0，闭环配对豁免）

状态约定：signal_log=[{date,type,at,...}]，t_session:<日期>={first_action,
first_price,first_qty,closed}。
"""
from __future__ import annotations
import datetime as dt

CN_TZ = dt.timezone(dt.timedelta(hours=8))
BAND_SIGNALS = ("buy_point", "take_profit", "stop_loss")
T_SIGNALS = ("t_sell", "t_buy")
LONG_SIGNALS = ("buy_point", "t_buy")  # v3：做多方向，受方向闸门约束
SIGNAL_LABELS = {"buy_point": "缩量买点", "take_profit": "波段止盈",
                 "stop_loss": "波段止损", "t_sell": "反T高抛",
                 "t_buy": "正T低吸", "interface_error": "接口异常",
                 "runtime_error": "程序异常", "source_degraded": "数据源降级"}
TITLE_PREFIX = {"band": "🚨【波段信号】", "t": "🔁【做T信号】",
                "error": "⚠️ ETF监控异常"}
T_PLUS_ONE = "⚠️ 提示：今日买入的份额需T+1冻结，请卖出原有底仓平T。"
CAPITAL_ISOLATION = "🔒 仓位隔离：仅限动用昨日以前的原有底仓平T，不得使用新资金盲目加仓。"
BAND_CAPITAL = "💵 波段买点：使用「可用资金」建仓/加仓，与做T底仓严格分开记账。"
FUND_VETO_NOTE = "🛡️ 资金流否决器：主力净流出时，即使缩量、不破前低等技术条件全部满足，也强制静默买点/低吸。"
DAILY_FILTER_NOTE = "📉 日线方向向下（跌破昨日均价 + 日线资金偏空）时，日内不做多。"


def now_cn():
    return dt.datetime.now(CN_TZ)


def today_key(now=None):
    return (now or now_cn()).strftime("%Y-%m-%d")


def _hhmm(value, default="00:00"):
    try:
        h, m = str(value or default).split(":")[:2]
        return max(0, min(1440, int(h) * 60 + int(m)))
    except Exception:
        h, m = default.split(":")
        return int(h) * 60 + int(m)


def _as_float(v, d=0.0):
    try:
        return float(v)
    except Exception:
        return d


def minutes_of(now=None):
    n = now or now_cn()
    return n.hour * 60 + n.minute


def is_trading_day(now=None):
    d = (now or now_cn()).date()
    try:
        import chinese_calendar
        if chinese_calendar.is_workday(d):
            return (False, "周末（调休工作日，A股休市）") if d.weekday() >= 5 else (True, "交易日")
        return False, "非交易日（节假日）"
    except Exception:
        return (False, "周末（降级判断）") if d.weekday() >= 5 else (True, "交易日（已降级为周一~周五）")


def market_phase(now=None):
    m = minutes_of(now)
    return "pre" if m < 570 else "morning" if m < 690 else "lunch" if m < 780 else "afternoon" if m < 900 else "closed"


def in_monitor_window(cfg, now=None):
    ok, why = is_trading_day(now)
    if not ok:
        return False, why
    p = market_phase(now)
    if p in ("pre", "closed"):
        return False, "非连续竞价时段（10:00-15:00 之外）"
    if p == "lunch":
        return False, "午休 11:30-13:00"
    return True, "交易时段"


def band_window_ok(cfg, now=None):
    a = _hhmm(cfg.get("band_signal_open", "10:00"))
    b = _hhmm(cfg.get("band_signal_close", "14:50"))
    m = minutes_of(now)
    return (True, "波段窗口内") if a <= m <= b else (False, "波段窗口之外")


def _t_session(state, today):
    v = state.get("t_session:" + today) or {}
    return v if isinstance(v, dict) else {}


def _today_signals(state, today):
    out = set()
    log = state.get("signal_log") or []
    if isinstance(log, list):
        for i in log:
            if isinstance(i, dict) and i.get("date") == today and i.get("type"):
                out.add(str(i["type"]))
    return out


def classify(sig_type):
    return "band" if sig_type in BAND_SIGNALS else "t" if sig_type in T_SIGNALS else "error"


def decide_phase(state, cfg, now=None):
    """first=上午首动作；close=下午配对闭环；silent=强制静默。"""
    now = now or now_cn()
    today = today_key(now)
    m = minutes_of(now)
    s = _t_session(state, today)
    first, closed = s.get("first_action") or None, bool(s.get("closed"))
    ctx = {"phase": "silent", "reason": "", "first_action": first,
           "first_price": s.get("first_price"), "first_qty": s.get("first_qty"),
           "close_action": None, "today": today,
           "close_deviation_pct": float(cfg.get("t_close_deviation_pct", 0.3) or 0.3)}
    a, b = _hhmm(cfg.get("t_first_start", "10:00")), _hhmm(cfg.get("t_first_end", "11:30"))
    c, d = _hhmm(cfg.get("t_close_start", "13:00")), _hhmm(cfg.get("t_close_end", "14:45"))
    if a <= m <= b:
        ctx["phase"] = "first" if not first else "silent"
        ctx["reason"] = "上午首动作窗口，尚无首动作" if not first else "上午已有首动作，等待下午闭环"
        return ctx
    if c <= m <= d:
        if not first:
            ctx["reason"] = "下午闭环窗口：上午无做T首动作，禁止发起任何做T提醒"
        elif closed:
            ctx["reason"] = "下午闭环已完成，当日做T结束"
        else:
            ctx["phase"] = "close"
            ctx["close_action"] = "t_buy" if first == "t_sell" else "t_sell"
            ctx["reason"] = ("上午反T高抛 → 下午价格回归 VWAP 附近提醒低吸接回"
                             if first == "t_sell" else
                             "上午正T低吸 → 下午价格回归 VWAP 附近提醒高抛平T")
        return ctx
    ctx["reason"] = "非做T时段（首动作 10:00-11:30 / 闭环 13:00-14:45）"
    return ctx


def safety_gate(pnl_pct, cfg):
    if pnl_pct is None:
        return False, "浮动盈亏未知（缺现价或成本价），做T静默"
    try:
        p = float(pnl_pct)
    except Exception:
        return False, "浮动盈亏数据异常，做T静默"
    sl = float(cfg.get("stop_loss_pct", -2.0) or -2.0)
    tp = float(cfg.get("take_profit_pct", 3.0) or 3.0)
    if p >= tp:
        return False, "浮盈 %+.2f%% 已达止盈线 %+.2f%%，止盈清仓优先，全天禁做T" % (p, tp)
    if p <= sl:
        return False, "浮亏 %+.2f%% 已达止损线 %+.2f%%，破位下跌严禁做T" % (p, sl)
    return True, "安全区间内（%+.2f%% < %+.2f%% < %+.2f%%）" % (sl, p, tp)


def direction_gate(market_context, cfg, phase_ctx=None):
    """把 bot 取数层的结果翻译成规则层可直接使用的闸门布尔值（不联网）。"""
    mc = market_context if isinstance(market_context, dict) else {}
    ph = phase_ctx if isinstance(phase_ctx, dict) else {}
    return {
        "enabled": bool(mc),
        "fundflow_veto": bool(mc.get("fundflow_veto")),
        "daily_block_long": bool(mc.get("daily_block_long")),
        "daily_downweight": bool(mc.get("daily_downweight")),
        "daily_down": bool(mc.get("daily_down")),
        "block_close": bool(mc.get("block_close")),
        "close_action": ph.get("close_action"),
        "phase": ph.get("phase"),
        "notes": [str(x) for x in (mc.get("notes") or [])],
    }


def _veto_reason(g):
    parts = []
    if g["fundflow_veto"]:
        parts.append("主力资金净流出（资金流否决器）")
    if g["daily_block_long"]:
        parts.append("日线方向向下：现价跌破昨日均价且日线资金偏空")
    return " + ".join(parts) if parts else "方向闸门"


def apply_rules(band_signals, t_signals, state, cfg, *, pnl_pct=None, now=None, market_context=None):
    now = now or now_cn()
    today = today_key(now)
    notes, sent, vetoes = [], _today_signals(state, today), []
    ph = decide_phase(state, cfg, now)
    t_context = {k: ph[k] for k in ("phase", "first_action", "first_price",
                                    "first_qty", "close_action", "close_deviation_pct")}
    g = direction_gate(market_context, cfg, ph)
    band = [dict(s) for s in (band_signals or []) if isinstance(s, dict)]
    out_t = []

    # ── P0.5 方向闸门摘要（后台计算，界面可选择性展示） ──
    if g["enabled"]:
        for n in g["notes"][:2]:
            notes.append("方向闸门：" + n)

    # ── P0.5-A 资金流否决器 / 日线向下：屏蔽「缩量买点」 ──
    if g["fundflow_veto"] or g["daily_block_long"]:
        kept = []
        for s in band:
            if str(s.get("type")) == "buy_point":
                reason = _veto_reason(g)
                notes.append("P0.5 方向否决：缩量买点被强制静默 — " + reason)
                vetoes.append({"type": "buy_point", "by": "direction_gate", "reason": reason})
            else:
                kept.append(s)
        band = kept
    elif g["daily_downweight"]:
        notes.append("P0.5 日线向下（降权模式）：买点缩量门槛已收紧 0.6×，正T低吸利润门槛提高 2×")

    # ── P4 波段窗口 ──
    ok, why = band_window_ok(cfg, now)
    if not ok and band:
        notes.append("波段信号静默：" + why)
        band = []
    hit_now = {str(s.get("type")) for s in band} & set(BAND_SIGNALS)
    hist_band = sent & set(BAND_SIGNALS)
    if hit_now:
        notes.append("P0 绝对防线：本轮触发" + "、".join(SIGNAL_LABELS.get(x, x) for x in sorted(hit_now)) + "，当天强制禁用全部做T提醒")
    if hist_band:
        notes.append("P2 日线级别优先：今日已推送" + "、".join(SIGNAL_LABELS.get(x, x) for x in sorted(hist_band)) + "，全天禁用做T")
    extreme = float(cfg.get("extreme_defense_pct", -5.0) or -5.0)
    kept = []
    for s in band:
        t = str(s.get("type"))
        if t == "buy_point" and "t_sell" in sent:
            notes.append("P3 单日动作锁：今日已反T高抛，不再触发波段加仓买点")
            continue
        if t == "stop_loss" and "t_buy" in sent:
            broken = pnl_pct is not None and float(pnl_pct) <= extreme
            notes.append("P3 例外：已跌破极限防守线，放行波段止损" if broken else "P3 单日动作锁：今日已正T低吸，波段止损静默（未跌破极限防守线）")
            if not broken:
                continue
        kept.append(s)
    band = kept
    allowed = not (hit_now or hist_band)
    safe_ok, safe_why = safety_gate(pnl_pct, cfg)
    notes.append("P1 安全区间：" + safe_why)
    if not safe_ok:
        allowed = False
    if ph["phase"] == "silent":
        if t_signals:
            notes.append("P5 时间铁律：" + (ph["reason"] or "非做T时段，强制静默"))
        allowed = False

    # ── P0.5-B 方向闸门：屏蔽「正T低吸」（闭环配对可豁免） ──
    need_gross = float(cfg.get("t_min_gross_profit", 15.0)) * 2
    need_net = float(cfg.get("t_min_net_profit", 0.0)) * 2 + 1.0
    for s in (t_signals or []):
        if not isinstance(s, dict):
            continue
        t = str(s.get("type"))
        if t not in T_SIGNALS:
            continue
        is_close_pair = (ph["phase"] == "close" and t == ph["close_action"])
        close_exempt = is_close_pair and not g["block_close"]
        if t == "t_buy" and (g["fundflow_veto"] or g["daily_block_long"]) and not close_exempt:
            reason = _veto_reason(g)
            notes.append("P0.5 方向否决：正T低吸被强制静默 — " + reason)
            vetoes.append({"type": "t_buy", "by": "direction_gate", "reason": reason})
            continue
        if t == "t_buy" and g["daily_downweight"] and not close_exempt:
            met = s.get("metrics") if isinstance(s.get("metrics"), dict) else {}
            gross, net = _as_float(met.get("gross")), _as_float(met.get("net"))
            if gross < need_gross or net < need_net:
                notes.append("P0.5 日线向下（降权）：正T低吸毛/净利 %.2f/%.2f 元未达降权门槛 %.0f/%.0f 元，静默"
                             % (gross, net, need_gross, need_net))
                vetoes.append({"type": "t_buy", "by": "downweight", "reason": "利润门槛未达"})
                continue
        if is_close_pair and t == "t_buy" and (g["fundflow_veto"] or g["daily_block_long"]) and close_exempt:
            notes.append("方向闸门：下午闭环接回为配对必需动作，按配置豁免日线/资金流拦截（请人工确认）")
        if not allowed:
            notes.append("做T静默：%s 被绝对防线 / 安全区间 / 时间铁律拦截" % SIGNAL_LABELS.get(t, t))
            continue
        if t in sent:
            notes.append("P6 每日各1次：今日已推送 %s，冷却至次日" % SIGNAL_LABELS.get(t, t))
            continue
        if ph["phase"] == "close":
            if t != ph["close_action"]:
                notes.append("做T静默：闭环方向不匹配")
                continue
            if s.get("t_phase") not in (None, "close"):
                continue
        elif ph["phase"] == "first" and s.get("t_phase") not in (None, "first"):
            continue
        item = dict(s)
        item["t_phase"], item["t_context"] = ph["phase"], t_context
        out_t.append(item)
    if not out_t and t_signals and allowed:
        notes.append("做T未产生信号：指标或利润门槛未达标")
    return {"band": band, "t": out_t, "notes": notes, "phase": ph["phase"],
            "phase_reason": ph["reason"], "t_context": t_context,
            "today": today, "sent_today": sorted(sent), "safe_zone": safe_ok,
            "vetoes": vetoes,
            "market_context": {"fundflow_veto": g["fundflow_veto"],
                               "daily_block_long": g["daily_block_long"],
                               "daily_downweight": g["daily_downweight"],
                               "daily_down": g["daily_down"]}}


def record_signal(state, sig_type, *, now=None, extra=None):
    now = now or now_cn()
    log = state.get("signal_log")
    if not isinstance(log, list):
        log = []
    entry = {"date": today_key(now), "type": sig_type,
             "at": now.strftime("%Y-%m-%d %H:%M:%S")}
    if isinstance(extra, dict):
        for k, v in extra.items():
            if k not in ("date", "type"):
                entry[k] = v
    log.append(entry)
    state["signal_log"] = log[-200:]
    if sig_type in T_SIGNALS:
        key = "t_session:" + today_key(now)
        s = state.get(key)
        if not isinstance(s, dict):
            s = {}
        e = extra or {}
        if not s.get("first_action"):
            s.update({"first_action": sig_type, "first_price": e.get("price"),
                      "first_qty": e.get("qty"), "first_at": entry["at"], "closed": False})
        else:
            s["closed"], s["close_at"] = True, entry["at"]
        state[key] = s
    return state


def describe(state, cfg, *, pnl_pct=None, now=None, market_context=None):
    now = now or now_cn()
    ph = decide_phase(state, cfg, now)
    sent = _today_signals(state, now and today_key(now))
    ok, why = safety_gate(pnl_pct, cfg)
    g = direction_gate(market_context, cfg, ph)
    cn = {"first": "上午首动作窗口", "close": "下午闭环窗口", "silent": "做T静默"}.get(ph["phase"], ph["phase"])
    lines = ["当前阶段：%s — %s" % (cn, ph["reason"]),
             "今日已推送：%s" % ("、".join(SIGNAL_LABELS.get(x, x) for x in sorted(sent)) if sent else "无"),
             "🛡️ 绝对防线：%s — %s" % ("允许做T" if ok else "禁止做T", why),
             "🧭 方向闸门：%s" % ("买点/低吸已否决 — " + _veto_reason(g)
                                if (g["fundflow_veto"] or g["daily_block_long"])
                                else "降权模式" if g["daily_downweight"] else "放行"),
             FUND_VETO_NOTE, DAILY_FILTER_NOTE,
             "波段窗口 %s-%s；做T首动作 %s-%s；闭环 %s-%s" % (
                 cfg.get("band_signal_open", "10:00"), cfg.get("band_signal_close", "14:50"),
                 cfg.get("t_first_start", "10:00"), cfg.get("t_first_end", "11:30"),
                 cfg.get("t_close_start", "13:00"), cfg.get("t_close_end", "14:45"))]
    return lines
