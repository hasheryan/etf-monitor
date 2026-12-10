# -*- coding: utf-8 -*-
"""信号互斥 / 做T时间铁律 / 止盈止损绝对防线 / 方向闸门（纯规则层，仅标准库）。

优先级：P0 止盈止损清仓 > 做T；P0.5 资金流否决 + 日线方向过滤（v3 新增）；
P0.4 宏观与新闻风控双刹车（v6）；P0.4-B 买点分级窗口（v7：空仓建仓 / 底仓做T）；
P0.4-C 单边逼空屏蔽；P1 安全区间开区间；P2 当日任一波段信号全天禁做T；
P3 单日动作锁；P4 波段窗口 10:00-14:50；P5 做T首动作仅上午、闭环仅下午；
P6 正T/反T每日各 1 次。状态由调用方以 dict 传入，本模块不读写文件、不联网。

v7 买点分级（严格按「可用底仓数量」分流，两套窗口互斥）：
  底仓 == 0 → 空仓建仓（只做隔夜）：仅 14:15-14:50，且尾盘需站上当日绝对最低点。
  底仓 >  0 → 底仓做T（日内闭环）：新发起的正T低吸仅 10:00-11:30；
               下午「闭环配对接回」属配对必需动作，不算新发起，仍按 P5 放行。
  指数涨幅 > +3% 且价格一直运行在 VWAP 上方 → 全天屏蔽空仓建仓，防踏空追高。

market_context 由 bot.build_market_context() 传入（已联网取数），本模块只做裁决：
  fundflow_veto    : 主力资金净流出 → 强制静默买点 / 正T低吸
  daily_block_long : 现价跌破昨日均价且日线资金偏空 → 日内不做多（block）
  daily_downweight : 同上但采用降权模式（收紧量能与利润门槛，不直接屏蔽）
  block_close      : 是否连下午闭环接回也屏蔽（默认 0，闭环配对豁免）
  regime           : MA20 场景（上涨/下跌/震荡）与衰竭豁免
  macro_risk       : 新闻情绪评分 + 当日跌幅；brake=True 时当天静默全部买入信号

状态约定：signal_log=[{date,type,at,...}]，t_session:<日期>={first_action,
first_price,first_qty,closed}。
"""
from __future__ import annotations
import datetime as dt

CN_TZ = dt.timezone(dt.timedelta(hours=8))
BAND_SIGNALS = ("buy_point", "take_profit", "stop_loss",
                "structure_stop", "time_stop", "absolute_stop")  # v4 新增三类结构卖出
T_SIGNALS = ("t_sell", "t_buy")
STOP_SIGNALS = ("take_profit", "stop_loss", "structure_stop", "time_stop", "absolute_stop")
FORCED_STOP_SIGNALS = ("structure_stop", "absolute_stop")  # 破位/绝对底线：豁免波段窗口
LONG_SIGNALS = ("buy_point", "t_buy")  # v3：做多方向，受方向闸门约束
SIGNAL_LABELS = {"buy_point": "缩量买点", "take_profit": "波段止盈",
                 "stop_loss": "波段止损", "structure_stop": "结构破位止损",
                 "time_stop": "时间止损", "absolute_stop": "绝对底线止损",
                 "t_sell": "反T高抛",
                 "t_buy": "正T低吸", "interface_error": "接口异常",
                 "runtime_error": "程序异常", "source_degraded": "数据源降级"}
TITLE_PREFIX = {"band": "🚨【波段信号】", "t": "🔁【做T信号】",
                "error": "⚠️ ETF监控异常"}
T_PLUS_ONE = "⚠️ 提示：今日买入的份额需T+1冻结，请卖出原有底仓平T。"
CAPITAL_ISOLATION = "🔒 仓位隔离：仅限动用昨日以前的原有底仓平T，不得使用新资金盲目加仓。"
BAND_CAPITAL = "💵 波段买点：使用「可用资金」建仓/加仓，与做T底仓严格分开记账。"
FUND_VETO_NOTE = "🛡️ 资金流否决器：主力净流出时，即使缩量、不破前低等技术条件全部满足，也强制静默买点/低吸。"
DAILY_FILTER_NOTE = "📉 日线方向向下（跌破昨日均价 + 日线资金偏空）时，日内不做多。"
STRUCTURE_NOTE = ("🧱 结构止损：支撑位取今日低/昨日低较高者，绝对止损线 = 支撑位 - 2 个最小变动价位；"
                  "以损定量反推仓位，破位 10 分钟未收回 / 次日 14:45 未达止盈 / 浮亏 -3% 触发清仓（T+1 可卖）。")
REGIME_NOTE = ("🎛️ 场景自适应：MA20 连续 3 天向上且收盘在其上 = 上涨期（止盈 +5%、买点放宽）；"
               "连续 3 天向下且收盘在其下 = 下跌期（禁止做多、破位零缓冲，仅衰竭豁免可解除封印）；其余 = 震荡期。")
MACRO_NOTE = ("📰 宏观与新闻风控：akshare 财经新闻/新闻联播 → 大模型情绪评分（-1~+1）；"
              "评分 < -0.8 或当日跌幅超过 5% → 当天强制静默全部买入信号（止损清仓不受影响）。")
WINDOW_NOTE = ("⏰ 买点分级：底仓=0 仅 14:15-14:50 尾盘建仓（做隔夜）；"
               "底仓>0 新正T低吸仅 10:00-11:30（日内闭环），下午闭环接回不受此限。")
SQUEEZE_NOTE = ("🚫 防踏空：指数涨幅 > +3% 且价格一直运行在 VWAP 上方（单边逼空）"
                "→ 全天静默空仓建仓，避免高位追涨。")
TAIL_ENTRY_MSG = ("【尾盘建仓】现价%.4f，满足尾盘企稳条件。"
                  "今日买入需T+1过夜，目标次日早盘冲高止盈，请确认是否买入。")
T_BUY_CLOSE_MSG = ("【正T低吸】建议买入%s份。⏰ 注意：今日买入的份额T+1冻结，"
                   "若下午拉升，请务必卖出等量原有底仓完成平T。")


def tail_entry_message(price):
    return TAIL_ENTRY_MSG % _as_float(price)


def t_buy_close_message(qty):
    return T_BUY_CLOSE_MSG % format(int(_as_float(qty)), ",")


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


# ══════════════════════════════════════════════════════════════════
# v7：买点分级（空仓建仓 / 底仓做T） + 尾盘企稳 + 防踏空屏蔽
#     全部纯计算，只依赖调用方以 session / market_context 传入的行情
# ══════════════════════════════════════════════════════════════════
def _clock(m):
    return "%02d:%02d" % (int(m) // 60, int(m) % 60)


def position_mode(state, session=None, market_context=None):
    """可用底仓数量 == 0 → empty（空仓建仓）；> 0 → base（底仓做T）。"""
    st = state if isinstance(state, dict) else {}
    se = session if isinstance(session, dict) else {}
    mc = market_context if isinstance(market_context, dict) else {}
    pos = st.get("position")
    pos = pos if isinstance(pos, dict) else {}
    if isinstance(se.get("position"), dict):
        pos = se["position"]
    q = _as_float(pos.get("qty"), 0.0)
    if q <= 0 and mc.get("position_qty") is not None:
        q = _as_float(mc.get("position_qty"), 0.0)
    return "base" if q > 0 else "empty"


def entry_window(mode, cfg, now=None):
    """两套互斥窗口：空仓建仓 14:15-14:50；底仓做T新低吸 10:00-11:30。"""
    if mode == "empty":
        a = _hhmm(cfg.get("empty_entry_open", "14:15"))
        b = _hhmm(cfg.get("empty_entry_close", "14:50"))
        label = "空仓建仓（波段建仓/只做隔夜）"
    else:
        a = _hhmm(cfg.get("t_first_start", "10:00"))
        b = _hhmm(cfg.get("t_first_end", "11:30"))
        label = "底仓做T新低吸（日内闭环）"
    m = minutes_of(now)
    rng = "%s-%s" % (_clock(a), _clock(b))
    if a <= m <= b:
        return True, "%s窗口 %s 内" % (label, rng)
    return False, "%s仅允许 %s，当前 %s 强制静默" % (label, rng, _clock(m))


def session_snapshot(session=None, market_context=None):
    """从 session={snap, minutes, index_pct?} 提取窗口/逼空判定所需的行情字段。"""
    se = session if isinstance(session, dict) else {}
    mc = market_context if isinstance(market_context, dict) else {}
    snap = se.get("snap") if isinstance(se.get("snap"), dict) else {}
    mins = se.get("minutes") if isinstance(se.get("minutes"), dict) else {}
    rows = [r for r in (mins.get("rows") or []) if isinstance(r, dict)]
    price = _as_float(snap.get("price"), 0.0)
    vwap = (_as_float(mins.get("vwap")) or _as_float(snap.get("vwap"))
            or _as_float(mc.get("vwap")) or price)
    day_low = (_as_float(snap.get("low")) or _as_float(snap.get("day_low"))
               or _as_float(mc.get("day_low")))
    if day_low <= 0:
        lows = [_as_float(r.get("low")) or _as_float(r.get("price")) for r in rows]
        lows = [x for x in lows if x > 0]
        day_low = min(lows) if lows else 0.0
    idx = se.get("index_pct")
    if idx is None:
        idx = mc.get("index_pct")
    if idx is None:
        idx = snap.get("pct")
    index_pct = _as_float(idx, 0.0)
    prices = [_as_float(r.get("price")) for r in rows]
    prices = [x for x in prices if x > 0]
    if prices and vwap > 0:
        above = all(x >= vwap for x in prices) and price >= vwap
        proxy = False
    else:
        above = bool(price > 0 and vwap > 0 and price >= vwap)
        proxy = True
    return {"price": price, "vwap": vwap, "day_low": day_low,
            "index_pct": index_pct, "above_vwap_always": above,
            "vwap_proxy": proxy, "minute_rows": len(prices)}


def squeeze_check(sess, cfg):
    """指数涨幅 > +3% 且价格一直运行在 VWAP 上方 = 单边逼空，屏蔽空仓建仓。"""
    s = sess if isinstance(sess, dict) else session_snapshot()
    thr = _as_float(cfg.get("squeeze_index_pct", 3.0), 3.0)
    enabled = int(_as_float(cfg.get("squeeze_enabled", 1), 1)) == 1
    up, above = s["index_pct"] > thr, bool(s["above_vwap_always"])
    reason = ("指数涨幅 %+.2f%% > +%.1f%% 且价格%s运行在 VWAP %.4f 上方（单边逼空）"
              % (s["index_pct"], thr, "一直" if not s["vwap_proxy"] else "按现价代理判定",
                 s["vwap"]))
    return {"enabled": enabled, "index_pct": s["index_pct"], "threshold": thr,
            "index_up": up, "above_vwap_always": above,
            "vwap_proxy": s["vwap_proxy"],
            "blocked": bool(enabled and up and above), "reason": reason}


def tail_confirm(sess, cfg, metrics=None):
    """尾盘企稳：除基础缩量/不破前低外，现价必须未跌破当日绝对最低点。"""
    s = sess if isinstance(sess, dict) else session_snapshot()
    price, low = s["price"], s["day_low"]
    if price <= 0 or low <= 0:
        return False, "当日绝对最低点不可得，尾盘确认不通过（保守静默）"
    if price < low:
        return False, "现价 %.4f 已跌破当日绝对最低点 %.4f" % (price, low)
    if int(_as_float(cfg.get("tail_require_above_low", 1), 1)) == 1 and price <= low:
        return False, "现价 %.4f 正处当日绝对最低点 %.4f，尚未企稳（未站上低点）" % (price, low)
    m = metrics if isinstance(metrics, dict) else {}
    for k in ("不破前30分钟低点", "5分钟缩量至50%以下"):
        if k in m and isinstance(m[k], bool) and not m[k]:
            return False, "基础条件「%s」未满足，尾盘确认不通过" % k
    return True, "现价 %.4f 未跌破当日绝对最低点 %.4f，尾盘企稳确认通过" % (price, low)


def next_trading_day(date_str, max_span=12):
    """返回 date_str 之后的首个交易日（YYYY-MM-DD），用于时间止损的 T+1 日判定。"""
    try:
        d = dt.date.fromisoformat(str(date_str)[:10])
    except Exception:
        return None
    for _ in range(max_span):
        d += dt.timedelta(days=1)
        ok, _ = is_trading_day(dt.datetime(d.year, d.month, d.day, 12, 0, tzinfo=CN_TZ))
        if ok:
            return d.isoformat()
    return None


# ══════════════════════════════════════════════════════════════════
# v5：市场场景自适应（MA20 判定） + 下跌期衰竭豁免
#     纯计算、仅标准库；bars 由 bot.fetch_daily() 提供
# ══════════════════════════════════════════════════════════════════
def _ma(vals, n):
    out, s = [None] * len(vals), 0.0
    for i, v in enumerate(vals):
        s += v
        if i >= n:
            s -= vals[i - n]
        if i >= n - 1:
            out[i] = s / n
    return out


def _trading_bars(bars, now=None):
    """排除当日未收盘 K 线：每日开盘时只用已收盘日K判定场景，避免盘中漂移。"""
    today = today_key(now)
    return [b for b in (bars or []) if isinstance(b, dict)
            and str(b.get("date") or "")[:10] < today
            and _as_float(b.get("close")) > 0]


def exhaustion_exemption(bars, cfg, now=None):
    """下跌期解除封印：A 连续3天不创新低 / B 连续3天量 < VOL_MA20×50% / C 最近3天振幅 < 2%。"""
    b = _trading_bars(bars, now)
    ratio = _as_float(cfg.get("exhaustion_vol_ratio", 0.5), 0.5)
    amp_cap = _as_float(cfg.get("exhaustion_amplitude_pct", 2.0), 2.0) / 100.0
    out = {"enabled": False, "a": False, "b": False, "c": False, "stop_override": None,
           "vol_ma20": None, "lows": [], "amplitudes": [], "volumes": [],
           "reason": "", "title_tag": "", "bars_used": len(b)}
    if len(b) < 23:
        out["reason"] = "已收盘日K不足 23 根，衰竭判定跳过"
        return out
    last3 = b[-3:]
    out["lows"] = [round(_as_float(x.get("low")), 4) for x in last3]
    out["volumes"] = [round(_as_float(x.get("volume")), 0) for x in last3]
    out["amplitudes"] = []
    for x in last3:
        lo, hi = _as_float(x.get("low")), _as_float(x.get("high"))
        out["amplitudes"].append(round((hi - lo) / lo * 100, 3) if lo > 0 else 99.0)
    # A：最近 3 天最低价均不低于各自前一交易日的最低点
    out["a"] = all(_as_float(last3[i].get("low")) >= _as_float(b[-4 + i].get("low"))
                   for i in range(3))
    # B：VOL_MA20（最近 20 日均量）的 50%
    vols = [_as_float(x.get("volume")) for x in b[-20:]]
    vma = sum(vols) / 20.0
    out["vol_ma20"] = round(vma, 0)
    out["b"] = vma > 0 and all(_as_float(x.get("volume")) < vma * ratio for x in last3)
    # C：最近 3 天振幅 < 阈值
    out["c"] = all(a < amp_cap * 100 for a in out["amplitudes"])
    out["enabled"] = bool(out["a"] and out["b"] and out["c"])
    if out["enabled"]:
        out["stop_override"] = round(min(_as_float(x.get("low")) for x in last3), 4)
        out["title_tag"] = "【底部衰竭反转信号】"
        out["reason"] = "下跌期衰竭豁免成立：3 天不创新低 + 量能 < VOL_MA20×%.0f%% + 振幅 < %.1f%%，止损位强制设为 3 天最低点 %.4f" % (
            ratio * 100, amp_cap * 100, out["stop_override"])
    else:
        out["reason"] = "衰竭豁免未成立：A(不创新低)=%s B(极度缩量)=%s C(振幅<%.1f%%)=%s" % (
            "✓" if out["a"] else "✗", "✓" if out["b"] else "✗", amp_cap * 100,
            "✓" if out["c"] else "✗")
    return out


def detect_regime(bars, cfg, now=None):
    """每日基于已收盘日K识别 MA20 场景并给出当日策略参数。"""
    now = now or now_cn()
    n = max(5, int(_as_float(cfg.get("regime_ma_period", 20), 20)))
    slope_days = max(1, int(_as_float(cfg.get("regime_slope_days", 3), 3)))
    out = {"regime": "shock", "label": "震荡期", "ma20": None, "close": None,
           "ma20_up_days": 0, "ma20_down_days": 0, "bars_used": 0,
           "take_profit_pct": _as_float(cfg.get("take_profit_pct", 3.0), 3.0),
           "allow_buy": True, "buy_relaxed": False, "break_buffer_min": None,
           "exhaustion": {"enabled": False, "reason": "非下跌期，无需判定"},
           "reason": "", "date": today_key(now)}
    b = _trading_bars(bars, now)
    out["bars_used"] = len(b)
    if len(b) < n + slope_days:
        out["reason"] = "已收盘日K不足 %d 根，MA20 场景无法判定，按震荡期标准逻辑执行" % (n + slope_days)
        return out
    closes = [_as_float(x.get("close")) for x in b]
    ma = _ma(closes, n)
    c, m = closes[-1], ma[-1]
    up = down = 0
    for i in range(len(ma) - 1, n - 1, -1):
        if ma[i] is not None and ma[i - 1] is not None and ma[i] > ma[i - 1]:
            up += 1
        else:
            break
    for i in range(len(ma) - 1, n - 1, -1):
        if ma[i] is not None and ma[i - 1] is not None and ma[i] < ma[i - 1]:
            down += 1
        else:
            break
    out.update({"ma20": round(m, 4) if m else None, "close": round(c, 4),
                "ma20_up_days": up, "ma20_down_days": down})
    if c > m and up >= slope_days:
        tp_up = _as_float(cfg.get("uptrend_take_profit_pct", 5.0), 5.0)
        out.update({"regime": "uptrend", "label": "上涨期",
                    "take_profit_pct": tp_up, "buy_relaxed": True})
        out["reason"] = ("收盘 %.4f > MA%d %.4f 且 MA%d 连续 %d 天向上 → 上涨期：止盈放宽至 %+.1f%%，买入条件放宽为缩量回踩"
                         % (c, n, m, n, up, tp_up))
    elif c < m and down >= slope_days:
        ex = exhaustion_exemption(bars, cfg, now)
        out.update({"regime": "downtrend", "label": "下跌期", "allow_buy": False,
                    "break_buffer_min": 0.0, "exhaustion": ex,
                    "reason": "收盘 %.4f < MA%d %.4f 且 MA%d 连续 %d 天向下 → 下跌期：禁止做多，破位零缓冲" %
                              (c, n, m, n, down)})
        if ex["enabled"]:
            out["allow_buy"] = True
            out["reason"] += "；但" + ex["reason"] + " → 当日解除封印，恢复正常买点判定"
        else:
            out["reason"] += "；衰竭豁免未成立（%s）" % ex["reason"]
    else:
        out["reason"] = "收盘 %.4f / MA%d %.4f，MA 未连续 %d 天同向（上 %d / 下 %d）→ 震荡期标准逻辑" % (
            c, n, m, slope_days, up, down)
    return out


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
    reg = mc.get("regime") if isinstance(mc.get("regime"), dict) else {}
    ex = reg.get("exhaustion") if isinstance(reg.get("exhaustion"), dict) else {}
    mr = mc.get("macro_risk") if isinstance(mc.get("macro_risk"), dict) else {}
    return {
        "enabled": bool(mc),
        "fundflow_veto": bool(mc.get("fundflow_veto")),
        "daily_block_long": bool(mc.get("daily_block_long")),
        "daily_downweight": bool(mc.get("daily_downweight")),
        "daily_down": bool(mc.get("daily_down")),
        "block_close": bool(mc.get("block_close")),
        "regime": reg.get("regime", "shock"),
        "regime_label": reg.get("label", "震荡期"),
        "regime_block_long": bool(reg.get("allow_buy") is False and not ex.get("enabled")),
        "exhaustion": bool(ex.get("enabled")),
        "take_profit_pct": reg.get("take_profit_pct"),
        "macro_brake": bool(mr.get("brake")),
        "macro_news_brake": bool(mr.get("news_brake")),
        "macro_crash_brake": bool(mr.get("crash_brake")),
        "macro_reason": str(mr.get("reason") or ""),
        "close_action": ph.get("close_action"),
        "phase": ph.get("phase"),
        "notes": [str(x) for x in (mc.get("notes") or [])] +
                 [str(x) for x in (mr.get("notes") or [])],
    }


def _veto_reason(g):
    parts = []
    if g.get("macro_brake"):
        parts.append("宏观与新闻风控刹车（" + (g.get("macro_reason") or "重大利空/市场异常") + "）")
    if g.get("regime_block_long"):
        parts.append("下跌期禁止做多（MA20 连续向下，衰竭豁免未成立）")
    if g["fundflow_veto"]:
        parts.append("主力资金净流出（资金流否决器）")
    if g["daily_block_long"]:
        parts.append("日线方向向下：现价跌破昨日均价且日线资金偏空")
    return " + ".join(parts) if parts else "方向闸门"


def apply_rules(band_signals, t_signals, state, cfg, *, pnl_pct=None, now=None,
                market_context=None, session=None):
    now = now or now_cn()
    today = today_key(now)
    notes, sent, vetoes = [], _today_signals(state, today), []
    ph = decide_phase(state, cfg, now)
    t_context = {k: ph[k] for k in ("phase", "first_action", "first_price",
                                    "first_qty", "close_action", "close_deviation_pct")}
    g = direction_gate(market_context, cfg, ph)
    band = [dict(s) for s in (band_signals or []) if isinstance(s, dict)]
    out_t = []
    # ── v7 买点分级上下文 ──
    mode = position_mode(state, session, market_context)
    sess = session_snapshot(session, market_context)
    sq = squeeze_check(sess, cfg)
    win_ok, win_why = entry_window(mode, cfg, now)
    notes.append("买点分级：%s → %s" % (
        "空仓建仓（底仓=0，只做隔夜）" if mode == "empty" else "底仓做T（底仓>0，日内闭环）",
        win_why))
    if sq["blocked"]:
        notes.append("防踏空屏蔽生效：" + sq["reason"])

    # ── P0.5 方向闸门摘要（后台计算，界面可选择性展示） ──
    if g["enabled"]:
        for n in g["notes"][:2]:
            notes.append("方向闸门：" + n)

    # ── P0.5-A 宏观刹车 / 资金流否决器 / 日线向下 / 下跌期禁多：屏蔽「缩量买点」 ──
    if g["fundflow_veto"] or g["daily_block_long"] or g["regime_block_long"] or g["macro_brake"]:
        kept = []
        for s in band:
            if str(s.get("type")) == "buy_point":
                reason = _veto_reason(g)
                notes.append("P0.5 前置闸门否决：缩量买点被强制静默 — " + reason)
                vetoes.append({"type": "buy_point",
                               "by": "macro_brake" if g["macro_brake"] else "direction_gate",
                               "reason": reason})
            else:
                kept.append(s)
        band = kept
    elif g["daily_downweight"]:
        notes.append("P0.5 日线向下（降权模式）：买点缩量门槛已收紧 0.6×，正T低吸利润门槛提高 2×")

    # ── P0.4-B/C 买点分级：空仓建仓窗口 + 尾盘企稳 + 防踏空屏蔽 ──
    kept = []
    for s in band:
        if str(s.get("type")) != "buy_point":
            kept.append(s)
            continue
        if mode != "empty":
            notes.append("P0.4-B 买点分级：当前底仓 > 0，波段建仓买点不适用（归底仓做T窗口裁决）")
            vetoes.append({"type": "buy_point", "by": "entry_window",
                           "reason": "底仓 > 0，仅走底仓做T买点"})
            continue
        if not win_ok:
            notes.append("P0.4-B 空仓建仓强制静默：" + win_why)
            vetoes.append({"type": "buy_point", "by": "entry_window", "reason": win_why})
            continue
        tail_ok, tail_why = tail_confirm(sess, cfg, s.get("metrics"))
        if not tail_ok:
            notes.append("P0.4-B 尾盘确认未通过：" + tail_why)
            vetoes.append({"type": "buy_point", "by": "tail_confirm", "reason": tail_why})
            continue
        if sq["blocked"]:
            notes.append("P0.4-C 单边逼空：空仓建仓全天静默 — " + sq["reason"])
            vetoes.append({"type": "buy_point", "by": "squeeze_block", "reason": sq["reason"]})
            continue
        notes.append("P0.4-B 尾盘建仓放行：" + tail_why + "；" + win_why)
        kept.append(s)
    band = kept

    # ── P4 波段窗口（v4：强制清仓信号豁免） ──
    ok, why = band_window_ok(cfg, now)
    if not ok and band:
        forced = [s for s in band if str(s.get("type")) in FORCED_STOP_SIGNALS]
        rest = [s for s in band if str(s.get("type")) not in FORCED_STOP_SIGNALS]
        if rest:
            notes.append("波段信号静默：" + why)
        if forced:
            notes.append("P4 例外：结构破位 / 绝对底线止损属强制清仓，豁免波段窗口")
        band = forced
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
        if t in STOP_SIGNALS and "t_buy" in sent and t not in FORCED_STOP_SIGNALS:
            broken = pnl_pct is not None and float(pnl_pct) <= extreme
            notes.append("P3 例外：已跌破极限防守线，放行%s" % SIGNAL_LABELS.get(t, t) if broken
                         else "P3 单日动作锁：今日已正T低吸，%s静默（未跌破极限防守线）" % SIGNAL_LABELS.get(t, t))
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
        close_exempt = is_close_pair and not g["block_close"] and not g["macro_brake"]
        # ── v7 P0.4-B：新发起的正T低吸仅 10:00-11:30；下午闭环配对接回豁免 ──
        if t == "t_buy" and not is_close_pair:
            if mode != "base":
                notes.append("P0.4-B 底仓做T前提不满足：当前底仓数量 == 0，禁止发起正T低吸")
                vetoes.append({"type": "t_buy", "by": "entry_window",
                               "reason": "底仓数量 == 0"})
                continue
            if not win_ok:
                notes.append("P0.4-B 底仓做T时间铁律：" + win_why)
                vetoes.append({"type": "t_buy", "by": "entry_window", "reason": win_why})
                continue
        elif t == "t_buy" and is_close_pair:
            notes.append("P0.4-B 下午闭环接回属配对必需动作，不算「新发起做T低吸」，按 P5 放行")
        if t == "t_buy" and (g["fundflow_veto"] or g["daily_block_long"] or
                             g["regime_block_long"] or g["macro_brake"]) and not close_exempt:
            reason = _veto_reason(g)
            notes.append("P0.5 前置闸门否决：正T低吸被强制静默 — " + reason)
            vetoes.append({"type": "t_buy",
                           "by": "macro_brake" if g["macro_brake"] else "direction_gate",
                           "reason": reason})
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
                           "daily_down": g["daily_down"],
                           "regime": g["regime"], "regime_block_long": g["regime_block_long"],
                           "exhaustion": g["exhaustion"], "take_profit_pct": g["take_profit_pct"],
                           "macro_brake": g["macro_brake"],
                           "macro_news_brake": g["macro_news_brake"],
                           "macro_crash_brake": g["macro_crash_brake"],
                           "entry_mode": mode, "entry_window_ok": win_ok,
                           "entry_window_reason": win_why, "tail_day_low": sess["day_low"],
                           "squeeze_block": sq["blocked"], "index_pct": sq["index_pct"]}}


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
                                if (g["fundflow_veto"] or g["daily_block_long"] or
                                    g["regime_block_long"] or g["macro_brake"])
                                else "降权模式" if g["daily_downweight"] else "放行"),
             "📰 宏观风控：%s" % ("⛔ 刹车中 — " + (g["macro_reason"] or "重大利空/市场异常")
                                if g["macro_brake"] else "✅ 未触发（情绪与跌幅正常）"),
             "🎛️ 市场场景：%s（止盈 %+.1f%% / %s%s）" % (
                 g["regime_label"], _as_float(g["take_profit_pct"], 3.0),
                 "允许买入" if not g["regime_block_long"] else "禁止买入",
                 " · 衰竭豁免已解除封印" if g["exhaustion"] else ""),
             "⏰ 买点分级：%s → %s" % (
                 "空仓建仓（底仓=0，只做隔夜）" if position_mode(state) == "empty"
                 else "底仓做T（底仓>0，日内闭环）",
                 entry_window(position_mode(state), cfg, now)[1]),
             FUND_VETO_NOTE, DAILY_FILTER_NOTE,
             REGIME_NOTE, STRUCTURE_NOTE, MACRO_NOTE, WINDOW_NOTE, SQUEEZE_NOTE,
             "波段窗口 %s-%s；做T首动作 %s-%s；闭环 %s-%s" % (
                 cfg.get("band_signal_open", "10:00"), cfg.get("band_signal_close", "14:50"),
                 cfg.get("t_first_start", "10:00"), cfg.get("t_first_end", "11:30"),
                 cfg.get("t_close_start", "13:00"), cfg.get("t_close_end", "14:45"))]
    return lines
