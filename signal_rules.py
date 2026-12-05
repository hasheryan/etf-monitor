# -*- coding: utf-8 -*-
"""信号互斥 / 做T时间铁律 / 止盈止损绝对防线（纯规则层，仅标准库）。

优先级：P0 止盈止损清仓 > 做T；P1 安全区间开区间；P2 日线级别优先；
P3 单日动作锁；P4 波段窗口 10:00-14:50；P5 做T首动作仅上午、闭环仅下午；
P6 正T/反T每日各 1 次。状态由调用方以 dict 传入，本模块不读写文件、不联网。
状态约定：signal_log=[{date,type,at,...}]，t_session:<日期>={first_action,
first_price,first_qty,closed}。
"""
from __future__ import annotations
import datetime as dt

CN_TZ = dt.timezone(dt.timedelta(hours=8))
BAND_SIGNALS = ("buy_point", "take_profit", "stop_loss")
T_SIGNALS = ("t_sell", "t_buy")
SIGNAL_LABELS = {"buy_point": "缩量买点", "take_profit": "波段止盈",
                 "stop_loss": "波段止损", "t_sell": "反T高抛",
                 "t_buy": "正T低吸", "interface_error": "接口异常",
                 "runtime_error": "程序异常"}
TITLE_PREFIX = {"band": "🚨【波段信号】", "t": "🔁【做T信号】",
                "error": "⚠️ ETF监控异常"}
T_PLUS_ONE = "⚠️ 提示：今日买入的份额需T+1冻结，请卖出原有底仓平T。"
CAPITAL_ISOLATION = "🔒 仓位隔离：仅限动用昨日以前的原有底仓平T，不得使用新资金盲目加仓。"
BAND_CAPITAL = "💵 波段买点：使用「可用资金」建仓/加仓，与做T底仓严格分开记账。"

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

def apply_rules(band_signals, t_signals, state, cfg, *, pnl_pct=None, now=None):
    now = now or now_cn()
    today = today_key(now)
    notes, sent = [], _today_signals(state, today)
    ph = decide_phase(state, cfg, now)
    t_context = {k: ph[k] for k in ("phase", "first_action", "first_price",
                                    "first_qty", "close_action", "close_deviation_pct")}
    band = [dict(s) for s in (band_signals or []) if isinstance(s, dict)]
    out_t = []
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
    for s in (t_signals or []):
        if not isinstance(s, dict):
            continue
        t = str(s.get("type"))
        if t not in T_SIGNALS:
            continue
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
            "today": today, "sent_today": sorted(sent), "safe_zone": safe_ok}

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

def describe(state, cfg, *, pnl_pct=None, now=None):
    now = now or now_cn()
    ph = decide_phase(state, cfg, now)
    sent = _today_signals(state, now and today_key(now))
    ok, why = safety_gate(pnl_pct, cfg)
    cn = {"first": "上午首动作窗口", "close": "下午闭环窗口", "silent": "做T静默"}.get(ph["phase"], ph["phase"])
    return ["当前阶段：%s — %s" % (cn, ph["reason"]),
            "今日已推送：%s" % ("、".join(SIGNAL_LABELS.get(x, x) for x in sorted(sent)) if sent else "无"),
            "🛡️ 绝对防线：%s — %s" % ("允许做T" if ok else "禁止做T", why),
            "波段窗口 %s-%s；做T首动作 %s-%s；闭环 %s-%s" % (
                cfg.get("band_signal_open", "10:00"), cfg.get("band_signal_close", "14:50"),
                cfg.get("t_first_start", "10:00"), cfg.get("t_first_end", "11:30"),
                cfg.get("t_close_start", "13:00"), cfg.get("t_close_end", "14:45"))]
