# -*- coding: utf-8 -*-
"""Streamlit Community Cloud 入口（v3）。

升级要点：
· 顶部「连接状态」红绿灯：真实探测 Supabase 读+写权限（15 秒缓存）
· 持仓 / 账本每次保存立刻写云端，打开页面优先从云端读取
· 分时图 / 日K图 合并进 st.tabs 标签页
· streamlit-autorefresh 每 3 秒自动刷新（带可记忆开关，录入表单时可关闭）
· 05 资讯与外围 / 06 规则状态与监控日志 前端隐藏（后台仍计算）
· 行情看板新增紧凑「方向闸门」状态条（资金流否决器 + 日线方向）
状态由 bot.StateStore 持久化，路径全部相对推导，无本机绝对路径。
"""
from __future__ import annotations
import datetime as dt, html, threading
import plotly.graph_objects as go
import streamlit as st
from plotly.subplots import make_subplots
import bot
import signal_rules as rules

CN_TZ = dt.timezone(dt.timedelta(hours=8))
st.set_page_config(page_title="ETF 智能监控台", page_icon="📡", layout="wide",
                   initial_sidebar_state="collapsed")

CSS = """<style>
:root{--bg:#0A0D13;--panel:#11151D;--panel2:#151A24;--line:#1E2430;--txt:#E8ECF4;
--muted:#8B93A7;--red:#FF5C5C;--green:#22C58B;--gold:#FFC94D;--blue:#5B8CFF}
html,body,.stApp{background:var(--bg)!important;color:var(--txt)!important}
[data-testid="stHeader"]{background:transparent!important}[data-testid="stToolbar"]{display:none!important}
.main .block-container{max-width:1180px;padding:18px 20px 60px}
h1,h2,h3,h4,p,div,span,label{color:var(--txt)}
.brand{display:flex;align-items:baseline;gap:12px;flex-wrap:wrap;margin-bottom:6px}
.brand h1{font-size:22px;font-weight:650;margin:0}.brand .sub{font-size:12px;color:var(--muted);letter-spacing:1.5px}
.badges{display:flex;gap:8px;flex-wrap:wrap;margin:10px 0 14px}
.badge{font-size:11px;padding:5px 11px;border:1px solid var(--line);border-radius:999px;
color:var(--muted);background:var(--panel)}.badge b{color:var(--txt);font-weight:550}
.badge.on{border-color:rgba(34,197,139,.5);color:var(--green)}
.badge.off{border-color:rgba(255,92,92,.45);color:var(--red)}
.conn{display:flex;align-items:center;gap:14px;border-radius:12px;padding:14px 18px;margin:6px 0 18px;border:1px solid}
.conn.ok{background:linear-gradient(90deg,rgba(34,197,139,.13),rgba(34,197,139,.02));border-color:rgba(34,197,139,.45)}
.conn.bad{background:linear-gradient(90deg,rgba(255,92,92,.15),rgba(255,92,92,.02));border-color:rgba(255,92,92,.5)}
.conn .pulse{width:14px;height:14px;border-radius:50%;flex:0 0 14px}
.conn.ok .pulse{background:var(--green);box-shadow:0 0 0 4px rgba(34,197,139,.16),0 0 16px rgba(34,197,139,.8);animation:bp 1.9s ease-in-out infinite}
.conn.bad .pulse{background:var(--red);box-shadow:0 0 0 4px rgba(255,92,92,.16),0 0 16px rgba(255,92,92,.8);animation:br 1s ease-in-out infinite}
@keyframes bp{0%,100%{box-shadow:0 0 0 4px rgba(34,197,139,.16),0 0 12px rgba(34,197,139,.6)}50%{box-shadow:0 0 0 8px rgba(34,197,139,.06),0 0 22px rgba(34,197,139,.95)}}
@keyframes br{0%,100%{opacity:1}50%{opacity:.45}}
.conn-txt{display:flex;flex-direction:column;gap:3px;flex:1;min-width:0}
.conn-txt b{font-size:14px;letter-spacing:.6px}
.conn.ok .conn-txt b{color:var(--green)}.conn.bad .conn-txt b{color:var(--red)}
.conn-txt span{font-size:11px;color:var(--muted);line-height:1.5}
.conn-tag{font-size:11px;color:var(--muted);border:1px solid var(--line);border-radius:999px;
padding:4px 10px;white-space:nowrap;background:var(--panel)}
.regime{display:flex;align-items:center;gap:16px;border-radius:12px;padding:14px 18px;margin:6px 0 12px;border:1px solid}
.regime.up{background:linear-gradient(90deg,rgba(255,92,92,.14),rgba(255,92,92,.02));border-color:rgba(255,92,92,.45)}
.regime.down{background:linear-gradient(90deg,rgba(34,197,139,.13),rgba(34,197,139,.02));border-color:rgba(34,197,139,.45)}
.regime.flat{background:linear-gradient(90deg,rgba(139,147,167,.13),rgba(139,147,167,.02));border-color:rgba(139,147,167,.35)}
.regime .tag{font-size:13px;font-weight:600;padding:6px 14px;border-radius:999px;white-space:nowrap}
.regime.up .tag{background:rgba(255,92,92,.18);color:var(--red)}
.regime.down .tag{background:rgba(34,197,139,.18);color:var(--green)}
.regime.flat .tag{background:rgba(139,147,167,.18);color:var(--muted)}
.regime .ritem{display:flex;flex-direction:column;gap:3px;flex:1;min-width:0}
.regime .rk{font-size:11px;color:var(--muted)}
.regime .rv{font-size:14px;font-weight:550}
.regime .rnote{font-size:11px;color:var(--muted);line-height:1.5}
.regime .rlock{margin-left:auto;align-self:center;font-size:11px;font-weight:500;
color:var(--muted);white-space:nowrap;opacity:.9;letter-spacing:.2px}
.section{font-size:11px;letter-spacing:2px;color:var(--muted);margin:28px 0 12px;
border-left:2px solid var(--gold);padding-left:10px}
.grid{display:grid;grid-template-columns:repeat(4,1fr);gap:12px}
.stat{background:var(--panel);border:1px solid var(--line);border-radius:12px;padding:16px 18px;min-height:104px}
.stat .label{font-size:11px;color:var(--muted);margin-bottom:10px}
.stat .value{font-size:26px;font-weight:600;line-height:1.15;font-variant-numeric:tabular-nums}
.stat .sub{font-size:11px;color:var(--muted);margin-top:7px}
.up{color:var(--red)!important}.down{color:var(--green)!important}.flat{color:var(--txt)!important}.gold{color:var(--gold)!important}
.pnl{background:linear-gradient(135deg,#151A24,#10141C);border:1px solid var(--line);
border-radius:14px;padding:20px 22px;margin:12px 0 4px}
.pnl .label{font-size:11px;color:var(--muted);letter-spacing:1px}
.pnl .value{font-size:38px;font-weight:650;margin:6px 0 2px;font-variant-numeric:tabular-nums}
.pnl .sub{font-size:13px;color:var(--muted)}
.levels{display:grid;grid-template-columns:1fr 1fr;gap:12px;margin-top:12px}
.level{background:var(--panel);border:1px solid var(--line);border-radius:10px;padding:13px 16px}
.level .k{font-size:11px;color:var(--muted)}.level .v{font-size:18px;font-weight:600;margin-top:6px}
.gate{display:grid;grid-template-columns:1fr 1fr auto;gap:12px;align-items:stretch;margin-top:12px}
.g-item{background:var(--panel);border:1px solid var(--line);border-radius:10px;padding:12px 14px;
display:flex;flex-direction:column;gap:6px}
.g-item .g-k{font-size:11px;color:var(--muted)}.g-item .g-v{font-size:13px;font-weight:550;line-height:1.5}
.g-verdict{background:var(--panel2);border:1px solid var(--line);border-radius:10px;padding:12px 18px;
display:flex;align-items:center;font-size:13px;font-weight:600;white-space:nowrap}
.g-verdict.ok{color:var(--green);border-color:rgba(34,197,139,.4)}
.g-verdict.bad{color:var(--red);border-color:rgba(255,92,92,.45)}
.chart-hint{font-size:11px;color:var(--muted);margin:6px 0 2px}
.logs{font-size:12px;color:var(--muted);line-height:1.9}.logs b{color:var(--txt);font-weight:500}
.note{background:var(--panel2);border:1px solid var(--line);border-radius:10px;padding:12px 16px;
font-size:12px;color:var(--muted);line-height:1.85;margin-top:10px}
.foot{color:#4E5566;font-size:11px;text-align:center;margin-top:44px;line-height:1.8}
/* 统一提示条：替代 Streamlit 原生 st.warning/error/info/success，避免浅黄底 + 近白字看不清 */
.alertbar{display:flex;align-items:center;gap:12px;border-radius:12px;padding:14px 18px;
margin:10px 0;border:1px solid;font-size:14px;font-weight:600;line-height:1.65;
letter-spacing:.2px;color:#FFFFFF!important}
.alertbar *{color:#FFFFFF!important}
.alertbar .wi{font-size:17px;line-height:1;flex:0 0 auto;filter:drop-shadow(0 1px 2px rgba(0,0,0,.28))}
.alertbar.warn{background:linear-gradient(90deg,#C23A32,#8E2622);border-color:rgba(255,92,92,.6);
box-shadow:0 3px 16px rgba(255,92,92,.18)}
.alertbar.err{background:linear-gradient(90deg,#B3242C,#7A1A20);border-color:rgba(255,92,92,.6);
box-shadow:0 3px 16px rgba(255,92,92,.16)}
.alertbar.ok{background:linear-gradient(90deg,#158A5E,#0E6042);border-color:rgba(34,197,139,.55);
box-shadow:0 3px 16px rgba(34,197,139,.14)}
.alertbar.info{background:linear-gradient(90deg,#2E4C7E,#1E3358);border-color:rgba(91,140,255,.5);
box-shadow:0 3px 16px rgba(91,140,255,.12)}
div[data-testid="stFormSubmitButton"]>button,div[data-testid="stButton"]>button{
background:var(--panel2)!important;border:1px solid var(--line)!important;color:var(--txt)!important;border-radius:8px!important}
div[data-testid="stTabs"] button{font-size:13px!important;font-weight:550!important}
@media (max-width:820px){.grid{grid-template-columns:repeat(2,1fr);gap:10px}
.levels,.gate{grid-template-columns:1fr}.g-verdict{justify-content:center}
.regime{flex-wrap:wrap;gap:10px}.regime .ritem{flex:1 1 42%}
.stat{min-height:92px;padding:13px}.stat .value{font-size:21px}
.pnl .value{font-size:31px}.main .block-container{padding:12px 12px 48px}.brand h1{font-size:19px}}
/* ── v12 三大红绿灯卡片 / 总控横幅 / 外围数据看板（01 行情看板） ── */
.lights{display:grid;grid-template-columns:repeat(3,1fr);gap:14px;margin:18px 0 12px}
.light-card{background:var(--panel);border:1px solid var(--line);border-radius:14px;
padding:16px 18px;box-shadow:0 6px 22px rgba(0,0,0,.28);display:flex;flex-direction:column;
gap:9px;min-height:136px}
.light-card.red{background:linear-gradient(150deg,rgba(255,92,92,.17),var(--panel) 64%);
border-color:rgba(255,92,92,.5);box-shadow:0 6px 24px rgba(255,92,92,.10)}
.light-card.yellow{background:linear-gradient(150deg,rgba(255,201,77,.16),var(--panel) 64%);
border-color:rgba(255,201,77,.45);box-shadow:0 6px 24px rgba(255,201,77,.08)}
.light-card.green{background:linear-gradient(150deg,rgba(34,197,139,.14),var(--panel) 64%);
border-color:rgba(34,197,139,.4)}
.lc-head{display:flex;align-items:center;gap:9px}
.lc-ico{font-size:17px;line-height:1;flex:0 0 auto}
.lc-title{font-size:14px;font-weight:650;letter-spacing:.3px}
.lc-badge{margin-left:auto;font-size:11px;font-weight:600;padding:4px 10px;
border-radius:999px;white-space:nowrap}
.light-card.red .lc-badge{background:rgba(255,92,92,.2);color:#FF8A8A}
.light-card.yellow .lc-badge{background:rgba(255,201,77,.18);color:#FFD77A}
.light-card.green .lc-badge{background:rgba(34,197,139,.18);color:#4BDCAA}
.lc-reason{font-size:12px;line-height:1.6;color:var(--txt)}
.lc-lines{font-size:11px;color:var(--muted);line-height:1.75;border-top:1px solid var(--line);
padding-top:8px;margin-top:auto}
.lc-lines span{color:inherit}
/* v12.2：总控横幅压缩成细长提示条，不遮挡核心数据 */
.master-banner{border-radius:10px;padding:8px 16px;margin:4px 0 8px;text-align:center;
font-size:15px;font-weight:650;letter-spacing:.3px;line-height:1.2;color:#FFFFFF!important;
box-shadow:0 2px 10px rgba(0,0,0,.22)}
.master-banner *{color:#FFFFFF!important}
.master-banner.red{background:linear-gradient(90deg,#C23A32,#8E2622);border:1px solid rgba(255,92,92,.6)}
.master-banner.yellow{background:linear-gradient(90deg,#B9871F,#876018);border:1px solid rgba(255,201,77,.55)}
.master-banner.green{background:linear-gradient(90deg,#158A5E,#0E6042);border:1px solid rgba(34,197,139,.55)}
.light-trans{display:flex;align-items:baseline;gap:8px;flex-wrap:wrap;font-size:12px;
padding:6px 12px;margin:0 0 8px;border:1px solid var(--line);border-radius:8px;
background:var(--panel);color:var(--muted)}
.light-trans b{color:var(--gold);font-weight:600}
.light-trans .lt-hint{color:var(--blue);font-weight:600;white-space:nowrap}
.locline{font-size:12px;color:var(--muted);margin:2px 0 8px;letter-spacing:.3px;
display:flex;flex-wrap:wrap;gap:4px 10px;align-items:baseline}
.locline b{font-weight:600;color:var(--gold)}
.locline.high b{color:var(--red)}.locline.low b{color:var(--green)}
.locline .lt-note{font-size:11px;color:var(--muted)}
.ovboard{display:flex;flex-wrap:wrap;align-items:baseline;gap:4px 20px;padding:4px 2px 8px;
font-size:13px;color:var(--muted);line-height:2}
.ovboard .ov-item{white-space:nowrap}
.ovboard .ov-num{font-size:24px;font-weight:700;font-variant-numeric:tabular-nums;
letter-spacing:.2px;margin-left:2px}
.ovboard .ov-num.up{color:var(--red)!important}
.ovboard .ov-num.down{color:var(--green)!important}
.ovboard .ov-num.flat{color:var(--muted)!important}
.ovboard .ov-fail{color:var(--muted);font-size:13px;font-weight:500;letter-spacing:.2px}
/* v12.3 折叠面板：紧凑分块 HTML 卡片，取代后台日志式纯文字堆砌 */
.trackcards{display:flex;flex-wrap:wrap;gap:10px;margin:4px 0 10px}
.track-card{border:1px solid var(--line);border-radius:14px;background:var(--panel);
padding:12px 14px;flex:1 1 320px;min-width:280px}
.track-card.green{border-color:rgba(34,197,139,.45)}
.track-card.yellow{border-color:rgba(255,201,77,.4)}
.track-card .tc-head{display:flex;align-items:center;gap:8px;margin-bottom:6px;flex-wrap:wrap}
.track-card .tc-title{font-size:13px;font-weight:650}
.track-card .tc-badge{margin-left:auto;font-size:10px;color:var(--muted);
border:1px solid var(--line);border-radius:999px;padding:3px 8px}
.track-card .tc-reason{font-size:12px;line-height:1.5;color:var(--txt)}
.track-card .tc-lines{font-size:11px;line-height:1.7;color:var(--muted);margin-top:6px}
.logcards{display:flex;flex-direction:column;gap:10px;margin:2px 0 4px}
.logcard{border:1px solid var(--line);border-radius:12px;background:var(--panel2);
padding:10px 14px 12px;box-shadow:0 2px 12px rgba(0,0,0,.16)}
.logcard .lc-h{display:flex;align-items:center;gap:8px;margin:0 0 6px;
font-size:13px;font-weight:700;letter-spacing:.3px;color:var(--txt)}
.logcard .lc-h .lc-no{display:inline-flex;align-items:center;justify-content:center;
width:20px;height:20px;border-radius:6px;background:rgba(91,140,255,.16);
color:var(--blue);font-size:11px;font-weight:700}
.logcard .lc-h .lc-tag{margin-left:auto;font-size:10px;font-weight:500;color:var(--muted);
border:1px solid var(--line);border-radius:999px;padding:2px 9px;white-space:nowrap}
.logrow{display:flex;flex-wrap:wrap;align-items:baseline;gap:2px 10px;padding:5px 0;
border-top:1px dashed var(--line);font-size:12px;line-height:1.75}
.logrow:first-of-type{border-top:none}
.logrow .k{flex:0 0 132px;color:var(--muted);font-size:11px}
.logrow .v{color:var(--txt);font-weight:500;flex:1 1 220px}
.logrow .v .ov-num{font-size:24px}
.logrow .mini{font-size:11px;color:var(--muted);font-weight:400}
.logrow .ok{color:var(--green)!important;font-weight:600}
.logrow .bad{color:var(--red)!important;font-weight:600}
.logrow .warn{color:var(--gold)!important;font-weight:600}
@media (max-width:820px){.lights{grid-template-columns:1fr;gap:10px}
.light-card{min-height:0;padding:14px}.master-banner{font-size:14px;padding:8px 12px;margin:4px 0 6px}
.ovboard{gap:2px 14px}.ovboard .ov-num{font-size:20px}.logrow .k{flex-basis:100%}}
</style>"""
st.markdown(CSS, unsafe_allow_html=True)


def _kw(widget):
    try:
        import inspect
        if "width" in inspect.signature(widget).parameters:
            return {"width": "stretch"}
    except Exception:
        pass
    return {"use_container_width": True}


_btn = lambda: _kw(st.button)
_sub = lambda: _kw(st.form_submit_button)
_cht = lambda: _kw(st.plotly_chart)
esc = lambda v: html.escape(str(v if v is not None else ""), quote=True)


def _alert(kind, msg, icon="⚠️"):
    """统一高对比提示条（红/绿/蓝实底 + 纯白字），不依赖 Streamlit 主题的浅色 alert。"""
    s = str(msg if msg is not None else "").strip()
    for p in ("⚠️ ", "✅ ", "⛔ ", "ℹ️ ", "⚠️", "✅"):
        if s.startswith(p):
            s = s[len(p):].lstrip()
            break
    st.markdown('<div class="alertbar %s"><span class="wi">%s</span><span>%s</span></div>'
                % (kind, icon, esc(s)), unsafe_allow_html=True)


_warn = lambda m: _alert("warn", m, "⚠️")
_err = lambda m: _alert("err", m, "⛔")
_ok = lambda m: _alert("ok", m, "✅")
_info = lambda m: _alert("info", m, "ℹ️")


def tone(v):
    try:
        x = float(v)
    except Exception:
        return "flat"
    return "up" if x > 0 else "down" if x < 0 else "flat"


def fm(v):
    try:
        return "{:,.2f}".format(float(v))
    except Exception:
        return "--"


def fp(v):
    try:
        return "%+.2f%%" % float(v)
    except Exception:
        return "--"


def _qp_get(name, default="1"):
    """读取 URL 参数（整页 reload 后仍保留，用于记住自动刷新开关）。"""
    try:
        return str(st.query_params.get(name, default))
    except Exception:
        try:
            return str(st.experimental_get_query_params().get(name, [default])[0])
        except Exception:
            return default


def _qp_set(name, value):
    try:
        st.query_params[name] = str(value)
        return
    except Exception:
        pass
    try:
        st.experimental_set_query_params(**{name: str(value)})
    except Exception:
        pass


PLOT_CONFIG = {"displayModeBar": True, "scrollZoom": True, "responsive": True,
               "displaylogo": False, "modeBarButtonsToRemove": ["lasso2d", "select2d", "autoScale2d"]}
BG, GRID, TXT, MUTED = "#0A0D13", "#1E2430", "#E8ECF4", "#8B93A7"
RED, GREEN, GOLD, BLUE = "#FF5C5C", "#22C58B", "#FFC94D", "#5B8CFF"


def _style(fig, h, left, right=""):
    fig.update_layout(template="plotly_dark", paper_bgcolor=BG, plot_bgcolor=BG,
        font=dict(family="system-ui, sans-serif", color=TXT, size=11), height=h,
        margin=dict(l=6, r=12, t=44, b=6), hovermode="x unified",
        hoverlabel=dict(bgcolor="#151A24", bordercolor=GRID, font=dict(color=TXT, size=11)),
        dragmode="pan", showlegend=True, bargap=0.25, xaxis_rangeslider_visible=False,
        legend=dict(orientation="h", yanchor="bottom", y=1.0, xanchor="left", x=0,
                    bgcolor="rgba(0,0,0,0)", font=dict(size=10), itemclick=False, itemdoubleclick=False))
    fig.add_annotation(xref="paper", yref="paper", x=0, y=1.06, text=left, showarrow=False,
                       font=dict(size=10, color=MUTED), xanchor="left")
    if right:
        fig.add_annotation(xref="paper", yref="paper", x=1, y=1.06, text=right, showarrow=False,
                           font=dict(size=10, color=MUTED), xanchor="right")


def _axes(fig, xs):
    c = dict(showgrid=True, gridcolor=GRID, gridwidth=1, zeroline=False, linecolor=GRID,
             tickfont=dict(color=MUTED, size=10), showline=True, linewidth=1, nticks=8)
    cat = dict(type="category", categoryorder="array", categoryarray=xs)
    for r in (1, 2):
        fig.update_xaxes(**cat, **c, row=r, col=1)
        fig.update_yaxes(showgrid=True, gridcolor=GRID, gridwidth=1, zeroline=False,
                         linecolor=GRID, tickfont=dict(color=MUTED, size=10), row=r, col=1)


def _near(xs, hhmm):
    try:
        target = int(str(hhmm)[:2]) * 60 + int(str(hhmm)[3:5])
    except Exception:
        return None
    best, idx = 10 ** 9, None
    for i, t in enumerate(xs):
        try:
            d = abs(int(str(t)[:2]) * 60 + int(str(t)[3:5]) - target)
        except Exception:
            continue
        if d < best:
            best, idx = d, i
    return idx


def _marks(state, today):
    out = []
    log = state.get("signal_log") or []
    if not isinstance(log, list):
        return out
    for i in log:
        if not isinstance(i, dict) or i.get("date") != today:
            continue
        at, t = str(i.get("at") or ""), str(i.get("type") or "")
        if len(at) < 16 or t not in ("buy_point", "take_profit", "stop_loss", "t_sell", "t_buy"):
            continue
        out.append({"time": at[11:16], "type": t, "label": rules.SIGNAL_LABELS.get(t, t),
                    "price": i.get("price"), "buy": t in ("buy_point", "t_buy")})
    return out[-30:]


def build_intraday(minutes, state, today):
    rows = (minutes or {}).get("rows") or []
    if len(rows) < 2:
        return None
    xs = [r.get("time") for r in rows]
    p = [bot.safe_float(r.get("price")) for r in rows]
    v = bot.normalize_volumes(rows)
    w, sp, sv = [], 0.0, 0.0
    for a, b in zip(p, v):
        sp += a * b
        sv += b
        w.append(sp / sv if sv > 0 else a)
    colors = [RED if i == 0 or p[i] >= p[i - 1] else GREEN for i in range(len(p))]
    fig = make_subplots(rows=2, cols=1, shared_xaxes=True, vertical_spacing=0.06,
                        row_heights=[0.72, 0.28])
    fig.add_trace(go.Scatter(x=xs, y=p, name="价格", mode="lines",
                             line=dict(color="#F2F5FA", width=1.7)), row=1, col=1)
    fig.add_trace(go.Scatter(x=xs, y=w, name="VWAP 均价", mode="lines",
                             line=dict(color=GOLD, width=1.6)), row=1, col=1)
    fig.add_trace(go.Bar(x=xs, y=v, name="成交量",
                         marker=dict(color=colors, line=dict(width=0))), row=2, col=1)
    bx, by, sx, sy = [], [], [], []
    for mk in _marks(state, today):
        i = _near(xs, mk["time"])
        if i is None:
            continue
        y = bot.safe_float(mk.get("price")) or p[i]
        (bx if mk["buy"] else sx).append(xs[i])
        (by if mk["buy"] else sy).append(y)
    if bx:
        fig.add_trace(go.Scatter(x=bx, y=by, name="买点/低吸", mode="markers",
            marker=dict(symbol="triangle-up", size=15, color=RED,
                        line=dict(color="#FFF", width=1))), row=1, col=1)
    if sx:
        fig.add_trace(go.Scatter(x=sx, y=sy, name="卖点/高抛", mode="markers",
            marker=dict(symbol="triangle-down", size=15, color=GREEN,
                        line=dict(color="#FFF", width=1))), row=1, col=1)
    _axes(fig, xs)
    _style(fig, 450, "分时 · 白线价格 / 黄线 VWAP", "共 %d 条 · 双指缩放" % len(rows))
    return fig


def _ma(vals, n):
    out, s = [None] * len(vals), 0.0
    for i, v in enumerate(vals):
        s += v
        if i >= n:
            s -= vals[i - n]
        if i >= n - 1:
            out[i] = s / n
    return out


def build_daily(bars):
    if not bars or len(bars) < 2:
        return None
    xs = [str(b.get("date"))[-5:] for b in bars]
    o = [bot.safe_float(b.get("open")) for b in bars]
    h = [bot.safe_float(b.get("high")) for b in bars]
    l = [bot.safe_float(b.get("low")) for b in bars]
    c = [bot.safe_float(b.get("close")) for b in bars]
    v = [bot.safe_float(b.get("volume")) for b in bars]
    colors = [RED if c[i] >= o[i] else GREEN for i in range(len(bars))]
    fig = make_subplots(rows=2, cols=1, shared_xaxes=True, vertical_spacing=0.06,
                        row_heights=[0.72, 0.28])
    fig.add_trace(go.Candlestick(x=xs, open=o, high=h, low=l, close=c, name="日K",
        increasing=dict(line=dict(color=RED, width=1), fillcolor=RED),
        decreasing=dict(line=dict(color=GREEN, width=1), fillcolor=GREEN),
        whiskerwidth=0.4), row=1, col=1)
    for n, col in ((5, GOLD), (10, BLUE), (20, "#C08CFF")):
        fig.add_trace(go.Scatter(x=xs, y=_ma(c, n), name="MA%d" % n, mode="lines",
                                 line=dict(color=col, width=1.3), connectgaps=True), row=1, col=1)
    fig.add_trace(go.Bar(x=xs, y=v, name="成交量",
                         marker=dict(color=colors, line=dict(width=0))), row=2, col=1)
    _axes(fig, xs)
    _style(fig, 470, "日K · MA5 / MA10 / MA20", "近 %d 个交易日 · 双指缩放" % len(bars))
    return fig


def summarize_ledger(entries, base_qty, base_cost, fee=12.0):
    sell, buy, rounds = [], [], []
    gross = ftot = 0.0
    for e in (entries or []):
        if not isinstance(e, dict) or e.get("settled"):
            continue
        q, p = int(bot.safe_float(e.get("qty"))), bot.safe_float(e.get("price"))
        if q <= 0 or p <= 0:
            continue
        rec = {"qty": q, "price": p}
        (sell if str(e.get("side") or "") in ("高抛", "sell", "t_sell") else buy).append(rec)
    def pair(q):
        nonlocal gross, ftot
        n = min(q, sell[0]["qty"], buy[0]["qty"])
        d = (sell[0]["price"] - buy[0]["price"]) * n
        gross += d
        ftot += fee
        rounds.append({"qty": n, "sell": sell[0]["price"], "buy": buy[0]["price"],
                       "gross": round(d, 2), "net": round(d - fee, 2)})
        sell[0]["qty"] -= n
        buy[0]["qty"] -= n
        if sell[0]["qty"] <= 0:
            sell.pop(0)
        if buy[0]["qty"] <= 0:
            buy.pop(0)
        return q - n
    while sell and buy:
        pair(min(sell[0]["qty"], buy[0]["qty"]))
    net = gross - ftot
    bq, bc = int(bot.safe_float(base_qty)), bot.safe_float(base_cost)
    return {"rounds": rounds, "gross": round(gross, 2), "fee": round(ftot, 2),
            "net": round(net, 2),
            "new_cost": round(max(0.0001, (bc * bq - net) / bq) if bq > 0 else bc, 4),
            "pending_sell": sell, "pending_buy": buy}


@st.cache_resource(show_spinner=False)
def _engine():
    c = bot.load_config()
    s = bot.start_scheduler(c)
    try:
        hb = bot.StateStore(c).get("heartbeat", {}) or {}
        last = hb.get("at") if isinstance(hb, dict) else None
        stale = True
        if last:
            try:
                t = dt.datetime.strptime(str(last), "%Y-%m-%d %H:%M:%S").replace(tzinfo=CN_TZ)
                stale = (dt.datetime.now(CN_TZ) - t).total_seconds() > 600
            except Exception:
                pass
        if stale:
            threading.Thread(target=lambda: bot.run_once(cfg=c, trigger="wakeup"), daemon=True).start()
    except Exception:
        pass
    return {"scheduler": s is not None, "at": bot.iso_cn()}


@st.cache_data(ttl=15, show_spinner=False)
def _db_health():
    """真实探测 Supabase 读+写权限；结果缓存 15 秒，配合 3 秒刷新不压库。"""
    try:
        return bot.StateStore(bot.load_config()).health_check()
    except Exception as e:
        return False, "探测异常：" + str(e)[:120]


@st.cache_data(ttl=60, show_spinner=False)
def _macro_info():
    """情绪扫描结果与盘前日报缓存（只读持久化层，不联网、不被 3 秒刷新打爆）。"""
    try:
        s = bot.StateStore(bot.load_config())
        return (s.get(bot.SENTIMENT_KEY, {}) or {},
                s.get(bot.MACRO_DAILY_KEY, {}) or {})
    except Exception:
        return {}, {}


@st.cache_data(ttl=60, show_spinner=False)
def _market(symbol):
    """行情缓存 60 秒：页面每 3 秒重绘，但不会每 3 秒打一次接口。"""
    c = bot.load_config()
    def safe(fn, *args):
        try:
            return fn(*args)
        except Exception:
            return None
    snap = safe(bot.fetch_snapshot, c) or {}
    minutes = safe(bot.fetch_minutes, c, snap) or {"rows": [], "vwap": None}
    bars = safe(bot.fetch_daily, c) or []
    aux = safe(bot.fetch_aux, c) or {"sox_change": None, "news": [], "stale": True}
    ff = safe(bot.fetch_fundflow, c) or {"available": False, "main_net": None,
                                        "main_net_daily": None, "reason": "资金流接口异常"}
    # v12.8：60 日动态阈值（按天缓存，页面重绘不打爆接口）
    ff = bot.attach_fund_history(
        ff, safe(bot.fetch_fund_history, c, bot.StateStore(c)) or {}, c)
    ov = safe(bot.fetch_overseas, c) or {}
    # v14：动态共振 / 量价估算 / 数据新鲜度 / 折溢价 / 唯一轨道裁决，同样受 60 秒缓存保护
    try:
        _s13, _d13 = _macro_info()
    except Exception:
        _s13 = {}
    _st13 = bot.StateStore(c)
    _v13 = safe(lambda: bot.build_v13_context(
        c, snap=snap, minutes=minutes, bars=bars, ov=ov, sent=_s13, store=_st13,
        extra={"regime": bot.resolve_regime(c, bars, store=_st13),
               "position": (_st13.get("position", {}) or {})})) or {}
    return snap, minutes, bars, aux, ff, ov, _v13


cfg = bot.load_config()
store = bot.StateStore(cfg)
state = store.snapshot() or {}          # 云端优先读取
db_ok, db_msg = _db_health()            # 红绿指示灯（真实读写探测）
today = rules.today_key()
pos = state.get("position") or {}
pos = pos if isinstance(pos, dict) else {}
qty, cost, cash = int(bot.safe_float(pos.get("qty"))), bot.safe_float(pos.get("cost")), bot.safe_float(pos.get("cash"))
eng = _engine()
snap, minutes, bars, aux, ff, ov, v13ctx = _market(str(cfg.get("symbol")))
if not snap:
    cached = state.get("last_snapshot") or {}
    if isinstance(cached, dict) and cached.get("price"):
        snap = dict(cached, stale=True)
price = bot.safe_float(snap.get("price"))
pct = bot.safe_float(snap.get("pct"))
vwap = bot.safe_float((minutes or {}).get("vwap")) or bot._vwap_from_snapshot(snap) or price
pnl = (price - cost) * qty if qty > 0 and cost > 0 and price > 0 else 0.0
pp = (price / cost - 1) * 100 if qty > 0 and cost > 0 and price > 0 else None
# v10.2：场景状态缓存 —— 每 3 秒重绘直接读当日锁定状态，不再重算日K场景
reg = bot.resolve_regime(cfg, bars, store=store)
sp = bot.build_structure_plan(snap, bars, cfg, pos, regime=reg)
struct = state.get(bot.STRUCTURE_KEY) or {}
struct = struct if isinstance(struct, dict) else {}
tp = float(bot.safe_float(reg.get("take_profit_pct"), float(cfg.get("take_profit_pct", 3) or 3)))
sl = float(cfg.get("stop_loss_pct", -2))
tp_price, sl_price = (cost * (1 + tp / 100) if cost else None), (cost * (1 + sl / 100) if cost else None)
to_tp = (tp_price / price - 1) * 100 if tp_price and price else None
to_sl = (sl_price / price - 1) * 100 if sl_price and price else None
ovvol = bot.overseas_volume_shrink(cfg, snap, bars, minutes)
mctx = bot.build_market_context(cfg, snap, bars, ff, vwap=vwap)   # 方向闸门（后台计算）
mctx = dict(mctx, overseas_vol=ovvol)
# v8 跳空战术：只读当天后台落库的战术结果，纯后台应对，不弹任何 UI 警告
gap = state.get(bot.GAP_KEY_PREFIX + today) or {}
gap = gap if isinstance(gap, dict) else {}
mctx = dict(mctx, regime=reg, gap=gap)
sent_u, daily_u = _macro_info()                          # 情绪扫描 + 盘前日报（缓存）
macro = bot.build_macro_risk(cfg, snap, sent_u, overseas=ov)
mctx = dict(mctx, macro_risk=macro)
# v13 完整升级上下文：与后台 run_once 共用 build_v13_context，UI / 裁决同源
mctx = dict(mctx, **(v13ctx if isinstance(v13ctx, dict) else {}))
ev = bot.evaluate(snap if price > 0 else None, minutes, pos, cfg,
                  rules.decide_phase(state, cfg), market_context=mctx)
# v8：把「最终建议买入金额」注入买点，供规则层做 3000 元最小金额裁决与界面提示
for _s in ev["signals"]:
    if isinstance(_s, dict) and str(_s.get("type")) == "buy_point":
        _m = _s.get("metrics")
        _s["metrics"] = dict(_m) if isinstance(_m, dict) else {}
        _s["metrics"].setdefault("suggest_amount", sp["plan"].get("suggest_amount"))
        _s["metrics"].setdefault("final_amount", sp["plan"].get("final_amount"))
ruled = rules.apply_rules(ev["signals"], ev["t_signals"], state, cfg,
                          pnl_pct=pp, market_context=mctx,
                          session={"snap": snap, "minutes": minutes,
                                   "position": pos, "gap": gap})  # 后台计算，前端不展示
# ── v12.6 位置感知：UI 与微信推送共用同一份减半 / 30% 限仓结果 ──
# 中位区（含数据不足）amount_factor=1.0，完全不干预原有仓位精算。
_loc = ruled["market_context"].get("location") or {}
_loc_bet = ruled["market_context"].get("low_bet") or {}
_loc_factor = bot.safe_float(_loc.get("amount_factor"), 1.0)
if 0 < _loc_factor < 1.0:
    sp = dict(sp)
    sp["plan"] = bot.apply_location_to_plan(sp["plan"], _loc, cfg)
    _pol = dict(sp.get("policy") or {})
    _pol["label"] = ("低位博弈30%" if _loc_bet.get("enabled") else
                     "高位减半" if _loc.get("high") else _pol.get("label") or "半仓")
    _pol["ratio"] = _loc_factor
    sp["policy"] = _pol

st.markdown('<div class="brand"><h1>ETF 智能监控台</h1><span class="sub">%s · %s · @YHX Design</span></div>'
            % (esc(cfg.get("symbol")), esc(cfg.get("symbol_name"))), unsafe_allow_html=True)

# ── 顶部显眼「连接状态」指示灯（绿=Supabase 读写正常 / 红=未连接或不可写） ──
read_src = "本次读取：Supabase 云端" if store.last_snapshot_source == "supabase" else "本次读取：本地 JSON 降级"
conn_html = ('<div class="conn %s"><span class="pulse"></span><div class="conn-txt">'
             '<b>%s</b><span>%s</span></div><span class="conn-tag">%s</span></div>') % (
    "ok" if db_ok else "bad",
    "● 数据库连接正常 · 持仓已云端持久化" if db_ok else "● 数据库未连接 · 持仓可能丢失",
    esc(db_msg), esc(read_src))
st.markdown(conn_html, unsafe_allow_html=True)
if not db_ok:
    _override = bot._secret("SUPABASE_KEY", "SUPABASE_ANON_KEY")
    st.caption("🔑 自检 · 当前生效 KEY：" + (store._key_hint() if hasattr(store, "_key_hint") else "未知")
               + ("　｜ ⚠️ 检测到 Streamlit Secrets / 环境变量里的 SUPABASE_KEY，"
                  "它会覆盖 config.json；请改 Secrets 后 Reboot App" if _override
                  else "　｜ 未检测到 Secrets 覆盖，改 config.json 即可"))

# ── 顶部「市场场景」显眼状态栏（红=上涨期 / 绿=下跌期 / 灰=震荡期） ──
ex = reg.get("exhaustion") if isinstance(reg.get("exhaustion"), dict) else {}
scene = reg.get("regime") or "shock"
scene_cls = {"uptrend": "up", "downtrend": "down", "shock": "flat"}.get(scene, "flat")
scene_tag = {"uptrend": "📈 上涨期", "downtrend": "📉 下跌期", "shock": "〰 震荡期"}.get(scene, "〰 震荡期")
allow = bool(reg.get("allow_buy"))
allow_txt = ("🌟 衰竭豁免 · 允许买入" if ex.get("enabled")
             else "✅ 允许买入" if allow else "⛔ 禁止买入（右侧防守）")
allow_color = "var(--green)" if allow else "var(--red)"
tp_extra = "（上涨期放宽）" if tp > float(cfg.get("take_profit_pct", 3) or 3) else "（标准）"
ma_txt = "收盘 %s / MA20 %s · MA 连升 %s 天 / 连降 %s 天" % (
    esc(reg.get("close") or "—"), esc(reg.get("ma20") or "—"),
    esc(reg.get("ma20_up_days") or 0), esc(reg.get("ma20_down_days") or 0))
_lock_tag = ""
if reg.get("cache_locked"):
    _lock_tag = ('<span class="rlock">🔒 %s · 锁定于 %s（%d 根日K）</span>'
                 % (esc(bot.REGIME_LOCK_UI),
                    esc(str(reg.get("cache_at") or "今日")),
                    int(bot.safe_float(reg.get("cache_bars")))))
st.markdown('<div class="regime %s"><span class="tag">%s</span>'
            '<div class="ritem"><span class="rk">当前止盈比例</span><span class="rv">%+.1f%% %s</span></div>'
            '<div class="ritem"><span class="rk">是否允许买入</span><span class="rv" style="color:%s">%s</span></div>'
            '<div class="ritem"><span class="rk">MA20 判定</span><span class="rnote">%s</span></div>%s</div>'
            % (scene_cls, scene_tag, tp, tp_extra, allow_color, allow_txt, ma_txt, _lock_tag),
            unsafe_allow_html=True)
_st_caption = str(reg.get("reason") or "")
if reg.get("cache_locked"):
    _st_caption += " ｜ 本次仅取到 %d 根日K，按当日锁定状态执行，不再重算" % (
        int(bot.safe_float(reg.get("bars_used_now"))))
if ex.get("reason"):
    _st_caption += " ｜ 衰竭豁免 A/B/C：" + str(ex.get("reason"))
st.caption(_st_caption[:420])

trade_ok, trade_why = rules.in_monitor_window(cfg)
hb = state.get("heartbeat") or {}
cloud = bool(cfg.get("supabase_url") and cfg.get("supabase_key"))
send = bool(cfg.get("sendkey")) and not str(cfg.get("sendkey")).startswith("YOUR_")
badges = [("on" if trade_ok else "off", "交易时段 <b>%s</b>" % ("在线" if trade_ok else esc(trade_why))),
          ("on" if eng["scheduler"] else "off", "后台监控 <b>%s</b>" % ("运行中" if eng["scheduler"] else "降级唤醒")),
          ("on" if cloud and db_ok else "off", "云端数据库 <b>%s</b>" % ("Supabase" if cloud and db_ok else "未连接")),
          ("on" if send else "off", "微信推送 <b>%s</b>" % ("已配置" if send else "未配置")),
          ("", "心跳 <b>%s</b>" % esc((hb.get("at") if isinstance(hb, dict) else "") or "—")[-8:])]
st.markdown('<div class="badges">%s</div>' % "".join(
    '<span class="badge %s">%s</span>' % (c, t) for c, t in badges), unsafe_allow_html=True)

c1, c2, c3 = st.columns([1, 1, 4])
with c1:
    if st.button("🔄 刷新行情", **_btn()):
        st.cache_data.clear()
        st.rerun()
with c2:
    if st.button("⚡ 立即巡检", **_btn()):
        try:
            r = bot.run_once(cfg=cfg, force=True, trigger="manual")
            if r.get("ok"):
                _m = r.get("macro") or {}
                _sc = _m.get("score")
                if isinstance(_sc, (int, float)):
                    _mtxt = "情绪 %+.2f（%s，%d 条新闻）" % (
                        _sc, esc(str(_m.get("engine") or "—")),
                        int(bot.safe_float(_m.get("news_count"))))
                else:
                    _mtxt = "情绪扫描未生成：" + esc(str(
                        _m.get("scan_reason") or "本轮未执行到扫描（行情接口可能全挂）")[:100])
                _ok("巡检完成，推送 %d 条信号 ｜ " % len(
                    [x for x in r.get("signals", []) if x.get("pushed")]) + _mtxt)
            else:
                _err("巡检异常已兜底：" + esc(r.get("error")))
        except Exception as e:
            _err("巡检失败：" + esc(e))
with c3:
    auto_default = _qp_get("auto", "1") != "0"
    auto_on = st.toggle("⏱ 自动刷新（3 秒）", value=auto_default, key="auto_refresh_toggle",
                        help="录入持仓时建议先关闭，避免未提交的输入被自动刷新重置")
    if auto_on != auto_default:
        _qp_set("auto", "1" if auto_on else "0")
        st.rerun()
    if auto_on:
        try:
            from streamlit_autorefresh import st_autorefresh
            try:
                st_autorefresh(interval=3000, limit=None, debounce=True, key="etf_autorefresh")
            except TypeError:
                st_autorefresh(interval=3000, limit=None, key="etf_autorefresh")
        except Exception as e:
            st.caption("自动刷新组件未就绪，请手动点「🔄 刷新行情」。（%s）" % esc(str(e)[:60]))
st.caption("⚡ 立即巡检会忽略交易时段并可能真实推送微信；页面每 3 秒重绘，行情缓存 60 秒保护接口；录入持仓前可关闭自动刷新。")

st.markdown('<div class="section">01 / 行情看板</div>', unsafe_allow_html=True)
cards = [("现价", "%.4f" % price if price else "—", tone(pct),
          esc(cfg.get("symbol")) + (" · 缓存快照" if snap.get("stale") else " · " + esc(snap.get("source") or "—"))),
         ("涨跌幅", fp(pct), tone(pct), "昨收 %.4f" % bot.safe_float(snap.get("pre_close"))),
         ("VWAP 均价", "%.4f" % vwap if vwap else "—", "gold",
          "偏离 %s" % fp((price / vwap - 1) * 100 if vwap else None)),
         ("数据源", esc(snap.get("source") or "离线"), "flat",
          "分钟 %d 条 · 日K %d 条" % (len((minutes or {}).get("rows") or []), len(bars)))]
st.markdown('<div class="grid">%s</div>' % "".join(
    '<div class="stat"><div class="label">%s</div><div class="value %s">%s</div><div class="sub">%s</div></div>'
    % (esc(k), c, esc(v), esc(s)) for k, v, c, s in cards), unsafe_allow_html=True)
st.markdown('<div class="pnl"><div class="label">当前浮动盈亏 · 底仓 %s 份 × 成本 %.4f</div>'
            '<div class="value %s">%s 元</div><div class="sub">%s ｜ 可用资金 %s 元</div></div>'
            % (format(qty, ","), cost, tone(pnl), ("+" if pnl > 0 else "") + fm(pnl),
               fp(pp) if pp is not None else "未录入持仓", fm(cash)), unsafe_allow_html=True)
st.markdown('<div class="levels"><div class="level"><div class="k">距止盈线 %+.1f%%（%.4f）</div>'
            '<div class="v up">%s</div></div><div class="level"><div class="k">距止损线 %+.1f%%（%.4f）</div>'
            '<div class="v down">%s</div></div></div>'
            % (tp, tp_price or 0, ("还需 " + fp(to_tp)) if to_tp is not None else "未录入成本",
               sl, sl_price or 0, ("尚有 " + fp(to_sl)) if to_sl is not None else "未录入成本"),
            unsafe_allow_html=True)
# v12.6 位置感知：第三排基础卡片旁一行小字，边界（数据不足）明示「数据不足，按中位处理」
_loc_zone = str(_loc.get("zone") or "mid")
_loc_txt = str(_loc.get("ui_text") or ("当前历史分位：" + rules.LOC_NO_DATA_NOTE))
_loc_note = ("高位区：买点金额强制 ×0.5，推送附高位警告" if _loc.get("high") else
             "低位博弈豁免已成立：仓位限制 30%" if _loc_bet.get("enabled") else
             "低位区：下跌期封印可豁免（跌幅>2% + 尾盘极度缩量）" if _loc.get("low") else
             "中位区：不做特殊干预，按原有正常逻辑执行")
st.markdown('<div class="locline %s"><span>📍 <b>%s</b></span>'
            '<span class="lt-note">%s</span></div>'
            % (_loc_zone, esc(_loc_txt), esc(_loc_note)), unsafe_allow_html=True)

# ══════════════════════════════════════════════════════════════════════════
# v12 / 01 行情看板极简重构：三大红绿灯卡片 + 总控横幅 + 外围数据看板
# 与 apply_rules 共用同一份 rules.traffic_lights 裁决结果，杜绝「显示绿灯却静默」。
# ══════════════════════════════════════════════════════════════════════════
_tr = ruled["market_context"].get("traffic")
if not isinstance(_tr, dict):
    _tr = rules.traffic_lights(cfg, market_context=mctx, macro_risk=macro, overseas=ov,
                               fundflow=ff, overseas_vol=ovvol,
                               sess=rules.session_snapshot({"snap": snap, "minutes": minutes}, mctx))
_lc = '<div class="lights">'
for _c in _tr["cards"]:
    _lc += ('<div class="light-card %s"><div class="lc-head"><span class="lc-ico">%s</span>'
            '<span class="lc-title">%s</span><span class="lc-badge">%s</span></div>'
            '<div class="lc-reason">%s</div><div class="lc-lines">%s</div></div>'
            % (_c["level"], _c["icon"], esc(_c["title"]), esc(_c["label"]),
               esc(_c["reason"]), "<br>".join(esc(x) for x in _c["lines"])))
_lc += '</div>'
st.markdown(_lc, unsafe_allow_html=True)
st.markdown('<div class="master-banner %s">%s</div>'
            % (_tr["overall"], esc(_tr["banner"]["text"])), unsafe_allow_html=True)
# ── v12.5 全天实时动态刷新：每轮重绘都按本轮最新数据重算灯态，并同步状态切换日志 ──
# 与后台 run_once 共用 bot.sync_macro_light() 与同一份 MACRO_LIGHT_KEY，
# 页面每 3 秒重绘只在「灯态真正切换」时写一次库，绝不记住早盘的旧红灯。
_light = bot.sync_macro_light(cfg, store, _tr,
                              prev=state.get(bot.MACRO_LIGHT_KEY), now=rules.now_cn())
_lt_log = [str(x) for x in (_light.get("log") or []) if isinstance(x, str)]
if _lt_log:
    st.markdown('<div class="light-trans"><span class="lt-hint">🔄 全天动态风控</span>'
                '<b>%s</b></div>' % esc(_lt_log[-1]), unsafe_allow_html=True)


# v12.3：外围涨跌幅一律用字面色值 + 24px + 加粗的 HTML span 渲染。
# 不用 CSS 变量（避免作用域/覆盖问题），内联 !important 压制全局 span{color:var(--txt)}
# 及 .ovboard .ov-num 规则；看板与折叠面板卡片共用同一个函数，杜绝灰色小字数字。
_OV_RED = "#FF5C5C"      # 涨 → 红（A 股习惯）
_OV_GREEN = "#22C58B"    # 跌 → 绿
_OV_MUTED = "#8B93A7"


def _ov_num(v, size=24):
    """说明文字普通大小；涨跌幅数字严格红涨绿跌 + 放大加粗（HTML 内联渲染）。"""
    _t = rules.overseas_pct_text(v)
    _x = float(v) if isinstance(v, (int, float)) and not isinstance(v, bool) else None
    if _x is not None and _x > 0:
        _cls, _color = "up", _OV_RED
    elif _x is not None and _x < 0:
        _cls, _color = "down", _OV_GREEN
    else:
        _cls, _color = "flat", _OV_MUTED
    return ('<span class="ov-num %s" style="color:%s!important;'
            'font-size:%dpx!important;font-weight:700!important;'
            'line-height:1.1;font-variant-numeric:tabular-nums;letter-spacing:.2px;">%s</span>'
            % (_cls, _color, size, esc(_t)))


_ovv = _tr["overseas_view"]
_ovstatus = _tr.get("overseas_status") or {}
_ovitems = [("🌍 隔夜SOX", "sox_pct"), ("🇺🇸 纳指期指", "nq_pct"),
            ("🇺🇸 英伟达", "nvda_pct"), ("🇯🇵 日经", "nikkei_pct"),
            ("🇰🇷 韩国KOSPI", "kospi_pct")]


def _ov_num_small(v, size=18):
    """折叠日志阈值明细专用：同样放大加粗 + 红涨绿跌，但独立 class 不与看板数字混计。"""
    return _ov_num(v, size).replace('class="ov-num ', 'class="ov-thr-num ')


def _ovitem(label, key):
    """获取失败或无数值时只显示灰色「获取失败」，绝不显示缓存/错误数值。"""
    if str(_ovstatus.get(key) or "") == "failed" or _ovv.get(key) is None:
        return '<span class="ov-item ov-fail">%s：获取失败</span>' % esc(label)
    _lab = ('<span style="font-size:13px!important;color:var(--muted)!important;'
            'font-weight:400!important;">%s：</span>' % esc(label))
    return '<span class="ov-item">%s%s</span>' % (_lab, _ov_num(_ovv.get(key)))


st.markdown('<div class="ovboard">%s</div>' %
            "".join(_ovitem(k, v) for k, v in _ovitems), unsafe_allow_html=True)

# ── 底层计算流水（新闻扫描 / 防线取数 / 资金流明细）默认收起 ──
with st.expander("🔍 点击查看底层计算日志", expanded=False):
    # v12.3：折叠面板改造成三块紧凑 HTML 卡片，取代后台日志式纯文字堆砌。
    # 所有外围涨跌幅数字一律经 _ov_num() 渲染（红涨绿跌 + 24px 加粗），绝不灰色小字。
    def _row(k, v):
        """一行紧凑 K/V；k 一律转义，v 允许带 HTML（外围数字 / 状态色）。"""
        return ('<div class="logrow"><span class="k">%s</span>'
                '<span class="v">%s</span></div>' % (esc(k), v))

    def _card(no, title, tag, rows):
        return ('<div class="logcard"><div class="lc-h">'
                '<span class="lc-no">%s</span>%s<span class="lc-tag">%s</span></div>%s</div>'
                % (no, esc(title), esc(tag), "".join(rows)))

    ff = ff if isinstance(ff, dict) else {}
    _main_net = bot._num(ff.get("main_net"))
    _fund_closed = bool(ff.get("closed")) or str(ff.get("market_phase") or "") in (
        "closed", "offday", "preopen", "lunch")
    _rt = bot.safe_float(ff.get("fund_red_threshold"), 0)
    _yt = bot.safe_float(ff.get("fund_yellow_threshold"), 0)
    _thr_line = ("当前红灯阈值：%.2f亿 | 黄灯阈值：%.2f亿（60日日均净流出额 %.2f亿 ×250%%/×150%%）"
                 % (_rt / 1e8, _yt / 1e8, bot.safe_float(ff.get("hist_avg_outflow"), 0) / 1e8)
                 if _rt > 0 else "动态阈值不可得（60日历史缺失）→ 已降级黄灯")
    if not ff.get("available") or _main_net is None:
        fund_txt = ("主力数据缺失 / 非交易时段 → 卡片降级黄灯，不静默；"
                    "需极度缩量 + 结构脱离今日前低才可交易 · " + _thr_line)
    else:
        _thr = bot.safe_float(cfg.get("fundflow_veto_outflow"), 150000000.0)
        fund_txt = "主力净额 %s%s 元 · %s · 否决线 流出>%s 且破VWAP(%.4f) · %s · %s" % (
            "+" if _main_net > 0 else "", fm(_main_net),
            str(ff.get("scope") or "东方财富"), fm(_thr), vwap,
            "双条件成立，否决买点" if mctx.get("fundflow_veto") else
            ("价格强硬站上 VWAP，放行" if _main_net < -_thr else "未达否决线，放行"),
            _thr_line)
    if mctx.get("prev_avg"):
        daily_txt = "昨均价 %.4f / 现价 %s · %s · 资金%s" % (
            mctx["prev_avg"], ("%.4f" % price) if price else "—",
            "已跌破" if mctx.get("below_prev_vwap") else "未跌破",
            "偏空" if mctx.get("daily_fund_bearish") else "偏多")
    else:
        daily_txt = "昨日均价不可得 · 方向过滤跳过"
    gate_ok = not (mctx.get("fundflow_veto") or mctx.get("daily_block_long")
                   or (reg.get("allow_buy") is False and not ex.get("enabled")))
    _frows = [
        _row("资金流否决器（东方财富）", esc(fund_txt)),
        _row("主力资金动态阈值（60日分位口径）", esc(_thr_line)),
        _row("日线方向过滤", esc(daily_txt)),
        _row("方向闸门结论",
             '<span class="ok">买点 / 低吸放行</span>' if gate_ok else
             '<span class="bad">买点 / 低吸强制静默</span>'),
        _row("时段确认", '<span class="mini">%s</span>' % esc(
            str(ff.get("phase_label") or "连续竞价（接口开放）"))),
    ]
    if ruled["market_context"].get("min_amount_block"):
        _frows.append(_row("最小买入金额", '<span class="bad">%s</span>' % esc(rules.MIN_AMOUNT_UI)))
    if ruled["market_context"].get("stop_check_block"):
        _frows.append(_row("结构防线最终校验", '<span class="bad">%s</span>' % esc(rules.STOP_CHECK_UI)))
    if ruled["market_context"].get("chase_guard_block"):
        _frows.append(_row("防动态追跌", '<span class="bad">%s</span>' % esc(rules.CHASE_GUARD_UI)))

    # ── 卡片1：数据源抓取结果（外围数字全部走 _ov_num HTML 红绿放大） ──
    _ms = sent_u if isinstance(sent_u, dict) else {}
    _md = daily_u if isinstance(daily_u, dict) else {}
    _on = ov.get("night") if isinstance(ov, dict) and isinstance(ov.get("night"), dict) else {}
    _ol = ov.get("live") if isinstance(ov, dict) and isinstance(ov.get("live"), dict) else {}
    _hl = state.get(bot.OVERSEAS_HIGH_KEY) or {}
    _hlocked = bool(isinstance(_hl, dict) and _hl.get("date") == today and _hl.get("triggered"))
    # v12.4：折叠面板与顶部卡片 / 总控横幅读同一份「极值+共振」裁决结果，
    # 不再用带 10:00-14:50 时间窗口的 overseas_tier（收盘后一律 off，会与界面脱节）。
    _cons = (_tr.get("overseas_consensus") if isinstance(_tr, dict) else {}) or {}
    _cons_lv = str(_cons.get("level") or "green")
    _cons_label = {"red": "🔴 红灯·极值/共振强制静默",
                   "yellow": "🟡 黄灯·降级提门槛（苛刻放行）",
                   "green": "🟢 绿灯·正常放行"}.get(_cons_lv, "—")
    _cons_reason = str(_cons.get("reason") or "")
    _ost = (_tr.get("overseas_status") if isinstance(_tr, dict) else {}) or {}
    _lsrc = _ol.get("sources") if isinstance(_ol.get("sources"), dict) else {}
    _ovlabels = [("🌍 隔夜 SOX", "sox_pct"), ("🇺🇸 纳指期指", "nq_pct"),
                 ("🇺🇸 英伟达", "nvda_pct"), ("🇯🇵 日经225", "nikkei_pct"),
                 ("🇰🇷 韩国 KOSPI", "kospi_pct")]
    _ovrows = []
    for _lab, _k in _ovlabels:
        _stt = str(_ost.get(_k) or "")
        _val = _ovv.get(_k)
        if _stt == "failed" or _val is None:
            _num = '<span class="mini">获取失败</span>'
            _src = "新浪 / 腾讯均不可用"
        else:
            _num = _ov_num(_val)
            _src = (str(_on.get("sox_source") or "—") if _k == "sox_pct"
                    else str(_lsrc.get(_k) or "—"))
            if _stt == "last_close":
                _src += " · 最后一笔收盘价"
        _ovrows.append(_row(_lab, '%s <span class="mini">%s</span>' % (_num, esc(_src))))
    _ovrows.append(_row("请求策略", '<span class="mini">浏览器 User-Agent 伪装 + rn 随机参数 + 二次重试；'
                        '新浪 hq.sinajs.cn 主源 → 腾讯 qt.gtimg.cn 兜底</span>'))
    _ovrows.append(_row("数据自检", '<span class="mini">空 / 0 / 绝对值 &gt; 15% / 格式不符 / 名称含 ETF 一律判失败；'
                        '非交易时段用「现价 vs 昨收」推算最后一笔收盘价，全源失败才显示「获取失败」</span>'))
    _ovrows.append(_row("外围风控结论（极值+共振）", esc(_cons_label + " ｜ " + _cons_reason)))
    _ovrows.append(_row("触发来源 / 判定", esc(
        "、".join(_cons.get("trigger_labels") or []) or "无") + " ｜ " + esc(_cons_label)))
    if _cons.get("tail_unlocked"):
        _ovrows.append(_row("尾盘解锁", '<span class="mini">' + esc(
            str(_cons.get("tail_window") or "14:15-14:50") +
            " 外围已脱离极值/共振区间，红灯降级为黄灯（苛刻放行）") + '</span>'))
    if _tr.get("overseas_failed"):
        _ovrows.append(_row("获取失败项", '<span class="bad">%s</span>' %
                            esc("、".join(_tr["overseas_failed"]) + " → 数据盲区防守，强制静默（不显示旧缓存数字）")))
    _mv = macro.get("score")
    if isinstance(_mv, (int, float)):
        _sent_txt = "AI 情绪 %+.2f · 引擎 %s · %d 条新闻%s · 扫描 %s" % (
            bot.safe_float(_mv), str(macro.get("engine") or "—"),
            int(bot.safe_float(macro.get("news_count"))),
            " · 含新闻联播" if macro.get("cctv") else "", str(_ms.get("at") or "—")[-8:])
    else:
        _sent_txt = "情绪评分暂不可用（%s）· 等待后台扫描（每 30 分钟自动扫描）" % str(
            macro.get("engine") or "—")
    _daily_txt = "盘前宏观情绪日报 %s · 阈值 情绪 %+.2f / 当日跌幅 %+.1f%%" % (
        str(_md.get("at") or "未生成")[:16],
        bot.safe_float(cfg.get("sentiment_block_threshold"), -0.8),
        bot.safe_float(cfg.get("market_crash_pct"), -5.0))
    _ovrows.append(_row("宏观与新闻风控", esc(_sent_txt)))
    _ovrows.append(_row("盘前日报 / 阈值", esc(_daily_txt)))
    _ovrows.append(_row("总控联动结论", esc(
        "外围红灯 / 今日买入信号已暂停" if _cons_lv == "red" else
        "宏观刹车中 / 今日静默全部买入" if macro.get("brake") else
        "外围黄灯 / 建仓需极度地量 + 站上VWAP + 主力净流入" if _cons_lv == "yellow" else
        "未触发 / 买入信号按场景执行")))
    # v12.5 全天动态刷新：本轮判定依据 + 带时间戳的灯态切换日志（最新在前）
    _ovrows.append(_row("本轮实时裁决", '<span class="mini">%s ｜ 判定依据 %s ｜ 每轮按最新外围数据重算，'
                        '不沿用早盘旧红灯；仅数据全盲区才保守沿用上一次红灯</span>'
                        % (esc(_cons_label),
                           "实时/收盘价数值" if str(_cons.get("decision_basis") or "live") == "live"
                           else "数据全盲区")))
    if _lt_log:
        _ovrows.append(_row("状态切换日志（时间戳）",
                            '<span class="mini">' + "<br>".join(esc(x) for x in _lt_log[-8:][::-1])
                            + '</span>'))
    else:
        _ovrows.append(_row("状态切换日志（时间戳）",
                            '<span class="mini">今日暂无灯态切换；每轮按最新外围数据实时重判</span>'))
    _ovrows.append(_row("当日高危通知", '<span class="mini">%s</span>' % esc(
        ("当天曾触发红灯（%s），现已按最新数据动态解锁，通知当天不重复"
         % str(_hl.get("at") or "")[-8:]) if _hlocked else "当天未触发过外围红灯")))
    _ovrows.append(_row("位置感知（250日分位）", '<span class="mini">%s ｜ %s ｜ 仓位系数 ×%.1f%s</span>'
                        % (esc(_loc_txt), esc(_loc_note), _loc_factor,
                           "（低位博弈当日一次）" if _loc_bet.get("enabled") else "")))
    # ── v12.7 微信推送极端精简：额度 / 白名单 / 连续失败计数（仅 UI 展示） ──
    _budget = bot.push_budget_state(store, cfg, rules.now_cn())
    _plimit = int(bot.safe_float(cfg.get("push_daily_limit"), 5))
    _ovrows.append(_row("微信推送额度（硬性白名单）",
                        '<span class="mini">今日已发 %d/%d 条 ｜ 同一买卖信号 30 分钟冷却 ｜ '
                        '满额后所有类型不再调用 API（止损仅留本地记录）</span>'
                        % (_budget["count"], _plimit)))
    _ovrows.append(_row("定时推送开关（v12.9 已全禁）",
                        '<span class="mini">enable_daily_report / morning_report / macro_push / status_push '
                        '= false ｜ 8:30 盘前日报 cron 已删除 ｜ 调度器仅保留纯数据抓取（不推送）</span>'))
    _ovrows.append(_row("推送白名单 / 取消项", '<span class="mini">%s</span>' % esc(bot.PUSH_NOTE)))
    _pitems = _budget.get("items") or []
    _ovrows.append(_row("最近推送明细", '<span class="mini">%s</span>' % esc(
        "；".join("[%s] %s" % (x.get("time"), x.get("label")) for x in _pitems[-6:])
        or "今日尚无微信推送")))
    _blind = store.get(bot.PUSH_BLIND_KEY, {}) or {}
    _ovrows.append(_row("接口连续失败计数", '<span class="mini">%d / %d 次（连续达阈值才发盲区告警）</span>'
                        % (int(bot.safe_float(_blind.get("streak"), 0)),
                           int(bot.safe_float(cfg.get("push_blind_fail_threshold"), 3)))))
    # v12.7 被取消推送的提醒：数据源降级 / 盘前宏观日报 / 新闻情绪扫描，全部改为 UI 展示
    _deglog = store.get(bot.SOURCE_DEGRADED_LOG_KEY, {}) or {}
    if _deglog.get("active"):
        _ovrows.append(_row("数据源降级（仅 UI）", '<span class="mini">腾讯主源失败，已切换 %s ｜ %s</span>'
                            % (esc(str(_deglog.get("active") or "")),
                               esc(str(_deglog.get("at") or "")))))
    _daily = store.get(bot.MACRO_DAILY_KEY, {}) or {}
    if _daily.get("ui_only"):
        _ovrows.append(_row("盘前宏观日报（仅 UI）", '<span class="mini">%s 生成 ｜ 情绪评分 %s ｜ '
                            '已取消微信推送，定时生成已禁用</span>'
                            % (esc(str(_daily.get("at") or "")),
                               esc(str(_daily.get("score") if _daily.get("score") is not None else "—")))))
    _hs = store.get(bot.HIGH_SILENCE_KEY, {}) or {}
    if _hs.get("ui_only"):
        _ovrows.append(_row("高危风控静默（仅 UI）", '<span class="mini">%s 触发 ｜ '
                            '红灯/黄灯/风控静默/禁止买入已彻底取消微信推送，仅网页 UI 与折叠日志展示，不占额度</span>'
                            % esc(str(_hs.get("at") or ""))))
    # ── v13：动态共振阈值明细（每品种：今日动态阈值 / 固定极值 / 当前值 / 是否参与共振） ──
    _m13 = _tr.get("v13_macro") if isinstance(_tr, dict) else None
    if isinstance(_m13, dict) and _m13:
        _ovrows.append(_row("动态共振口径（v13）", '<span class="mini">%s</span>' % esc(
            "20日波动率 × %.1f，钳制 %.1f%%~%.1f%%；样本不足回退保守固定阈值；"
            "隔夜SOX 10:00 后不参与共振与盘中降级"
            % (bot.safe_float((_m13.get("dyn") or {}).get("multiplier"), 2.5),
               bot.safe_float((_m13.get("dyn") or {}).get("min"), 1.5),
               bot.safe_float((_m13.get("dyn") or {}).get("max"), 5.0)))))
        for _d in (_m13.get("details") or []):
            _ovrows.append(_row("　%s" % _d["label"],
                '%s <span class="mini">动态共振 -%.2f%% ｜ 极值 %s ｜ %s%s ｜ 样本 %d/%d ｜ %s</span>'
                % (_ov_num_small(_d["current"], 18),
                   abs(bot.safe_float(_d["dyn_threshold"])),
                   ("%.1f%%" % _d["extreme_threshold"]) if _d.get("extreme_threshold") else "—",
                   "参与共振" if _d["participate"] else "不参与共振",
                   "（已触发）" if _d["resonance"] else "",
                   int(bot.safe_float(_d.get("samples"))), int(bot.safe_float(_d.get("window"), 20)),
                   esc(_d.get("note") or ""))))
        if (_m13.get("dyn") or {}).get("fallback"):
            _ovrows.append(_row("阈值回退提示", '<span class="warn">%s</span>' % esc(
                rules.V13_SAMPLE_NOTE + "：" + "、".join(
                    rules.V13_LABELS[k] for k in (_m13["dyn"].get("fallback_keys") or [])))))
        _ovrows.append(_row("外围风控结论（v13 动态）", esc(
            "%s ｜ %s" % (_cons_label, str(_m13.get("reason") or ""))[:260])))
        _ovrows.append(_row("　最终黄灯/红灯触发原因", '<span class="%s">%s</span>' % (
            "warn" if _m13.get("level") != "green" else "ok",
            esc(str(_m13.get("final_cause") or _m13.get("reason") or "无降级命中")[:300]))))
        if _m13.get("news_reason"):
            _ovrows.append(_row("　新闻情绪新鲜度", '<span class="mini">%s</span>'
                                % esc(str(_m13["news_reason"]))))
    # ── v13：量价估算口径 + 数据新鲜度 ──
    _vp13 = _tr.get("v13_volprice") if isinstance(_tr, dict) else None
    if isinstance(_vp13, dict) and _vp13:
        _ovrows.append(_row("量价估算口径（v13）", '<span class="mini">%s</span>' % esc(
            str(_vp13.get("basis") or rules.V13_BASIS_CUM))))
        for _n in ((_vp13.get("same_period") or {}).get("notes") or []):
            _ovrows.append(_row("　同时段比较明细", '<span class="mini">%s</span>' % esc(str(_n))))
        _ovrows.append(_row("量价三态 / 红灯计时", '<span class="mini">%s ｜ 红灯已连续 %.0f/%.0f 分钟 ｜ %s</span>'
            % (esc(str(_vp13.get("level") or "")), bot.safe_float(_vp13.get("red_minutes")),
               bot.safe_float(_vp13.get("persist"), 10), esc(rules.V13_VP_NOTE))))
        _ovrows.append(_row("　量比状态", '<span class="%s">%s</span>' % (
            "warn" if _vp13.get("not_ready") else "ok",
            esc("数据未就绪，等待同时段比较口径；现价/VWAP 正常，不因量比暂缺暂停空仓建仓"
                if _vp13.get("not_ready") else
                "已就绪（同时段比较口径）%.2f" % bot.safe_float(_vp13.get("vol_ratio"))))))
        _ovrows.append(_row("　量价最终触发原因", '<span class="mini">%s</span>'
                            % esc(str(_vp13.get("final_cause") or "；".join(_vp13.get("hits") or []) or "")[:300])))
    _fr13 = _tr.get("v13_freshness") if isinstance(_tr, dict) else None
    if isinstance(_fr13, dict) and _fr13:
        for _n in (_fr13.get("notes") or []):
            _ovrows.append(_row("　数据新鲜度", '<span class="mini">%s</span>' % esc(str(_n))))
        if _fr13.get("news_reason"):
            _ovrows.append(_row("　新闻情绪缓存口径", '<span class="mini">%s ｜ 非交易时段不因新闻未更新亮黄灯；'
                                '只有接口失败/返回空/异常才按未知处理</span>'
                                % esc(str(_fr13["news_reason"]))))
    _t13 = (ruled["market_context"].get("v13_tracks") or {}) if isinstance(ruled, dict) else {}
    if _t13:
        _ovrows.append(_row("唯一轨道时间", '<span class="mini">%s</span>' % esc(
            str((_t13.get("windows") or {}).get("label") or ""))))
        for _key, _lab in (("track1", "轨道一·缩量回踩（唯一轨道）"),):
            _t = _t13.get(_key) or {}
            _ovrows.append(_row("　%s" % _lab,
                '<span class="%s">%s</span> <span class="mini">%s</span>'
                % ("ok" if _t.get("allowed") else "warn",
                   "可执行" if _t.get("allowed") else "静默", esc(str(_t.get("reason") or "")[:220]))))
            _bad = [c["name"] for c in (_t.get("checks") or []) if not c.get("ok")]
            if _bad:
                _ovrows.append(_row("　未满足条件", '<span class="mini">%s</span>' % esc("、".join(_bad)[:240])))
        _lk = _t13.get("lock") or {}
        _ovrows.append(_row("当日确认状态", '<span class="mini">%s</span>' % esc(str(_lk.get("reason") or ""))))
        _pl1 = (_t13.get("track1") or {}).get("plan") or {}
        _ovrows.append(_row("　位置过滤（离今日低点涨幅）", '<span class="mini">当前 +%.2f%% ｜ '
            '早段 0.5%%~1.5%%（当日涨幅<3%%）｜ 尾盘 >0.5%%~2.0%% ｜ 超过上限不追；窗口 %s</span>'
            % (bot.safe_float(_pl1.get("bounce_pct")), esc(str(_pl1.get("window") or "未进入")))))
        _ovrows.append(_row("　同时段量价口径", '<span class="mini">%s ｜ 严禁用当天累计成交量 / 20日全天均量直接比较</span>'
            % esc(str(_pl1.get("basis") or rules.V13_BASIS_CUM))))
    _ovrows.append(_row("Server酱额度守护（v15）",
        '<span class="mini">仅实际可执行买入信号 / 做T信号 / 止盈止损清仓 / 连续断连告警（每日最多 1 次）；'
        '空仓建仓 13:30-14:50、做T首动作 10:00-11:30、闭环 13:00-14:50；'
        '已过 14:50 且空仓关闭当日信号引擎；30 分钟冷却、每日 ≤5 条、达上限仅本地记录；'
        '红灯/黄灯/高危风控静默/今日禁止买入/日报/新闻扫描一律不推微信</span>'))
    _ovrows.append(_row("新闻情绪扫描结果（仅 UI）",
                        '<span class="mini">%s ｜ 刹车 %s ｜ 已取消微信推送</span>'
                        % (esc(str((macro or {}).get("scan_reason") or (macro or {}).get("reason") or "本轮无重大利空")),
                           "已触发" if (macro or {}).get("brake") else "未触发")))

    # ── 卡片2：结构计算过程 ──
    _s, _p = sp["support"], sp["plan"]
    _pol = sp.get("policy") or {}
    _break_min = reg.get("break_buffer_min")
    _break_min = float(_break_min if _break_min is not None else (cfg.get("break_confirm_minutes", 10) or 10))
    if _s.get("valid"):
        struct_left = ("今低 %s / 昨低 %s → 基准取%s %.4f · 绝对止损线 %.4f（-%d × %.4f）"
                       " · 最终校验通过（止损线 < 现价 %.4f）") % (
            str(_s.get("today_low") or "—"), str(_s.get("prev_low") or "—"),
            str(_s.get("basis_label") or "支撑基准"), bot.safe_float(_s.get("support")),
            bot.safe_float(_s.get("abs_stop")),
            int(bot.safe_float(_s.get("ticks"), 2)), bot.safe_float(_s.get("tick"), 0.001),
            bot.safe_float(_s.get("price")))
    else:
        struct_left = "结构防线不可得：" + str(_s.get("reason") or "")
    if _p.get("valid"):
        struct_mid = "%s(%.0f%%) · 建议买入 %s 元（%s 份整手）· 若破位最大亏损 %s 元 · 理论金额 %s 元" % (
            str(_pol.get("label") or "半仓"), bot.safe_float(_pol.get("ratio"), 0.5) * 100,
            fm(_p.get("suggest_amount")), format(int(bot.safe_float(_p.get("suggest_qty"))), ","),
            fm(_p.get("actual_max_loss")), fm(_p.get("raw_amount")))
    else:
        struct_mid = "以损定量不可用：" + str(_p.get("reason") or "")
    _buf_txt = "下跌期零缓冲" if _break_min <= 0 else "%.0f 分钟确认" % _break_min
    if struct.get("active") and not struct.get("closed"):
        _st_txt = "持仓中 · %s 建仓 · 破位计时 %s · %s%s" % (
            str(struct.get("buy_date") or "—"), str(struct.get("break_since") or "未破位"), _buf_txt,
            " · 防线已冻结" if struct.get("frozen") else "")
    else:
        _st_txt = "暂无结构持仓 · " + _buf_txt
    _srows = [
        _row("结构防线", esc(struct_left)),
        _row("以损定量仓位精算", esc(struct_mid)),
        _row("结构持仓状态", esc(_st_txt)),
    ]
    if _s.get("stop_override"):
        _srows.append(_row("底部衰竭反转", esc(
            "止损位已强制设为最近 3 天最低点 %.4f，买入金额已据此重算；绝对底线 %+.1f%% 不受场景影响"
            % (bot.safe_float(_s.get("abs_stop")), float(cfg.get("absolute_stop_pct", -3.0) or -3.0)))))
    _chase = _s.get("chase") or {}
    if _chase.get("checked"):
        _srows.append(_row("防动态追跌校验", esc(
            "今低 %.4f / 现价 %.4f / 反弹 %+.3f%%（阈值 > %.1f%%）→ %s"
            % (bot.safe_float(_chase.get("today_low")), bot.safe_float(_chase.get("price")),
               bot.safe_float(_chase.get("bounce_pct")), bot.safe_float(_chase.get("threshold_pct")),
               "通过" if not _chase.get("blocked") else "已静默买入信号"))))
    if struct.get("active") and not struct.get("closed") and struct.get("frozen"):
        _srows.append(_row("防线已冻结", esc(
            "%s：止损线 %.4f 来自基准 %s，随持仓记录存入数据库；后续结构止损只比这条线，不随实时今低变化"
            % (str(struct.get("frozen_at") or "建仓时"),
               bot.safe_float(struct.get("frozen_abs_stop")),
               str(struct.get("frozen_basis_label") or "支撑基准")))))
    _fc = str(_s.get("final_check") or "")
    if _fc.startswith("FAIL chase_guard") and not ruled["market_context"].get("chase_guard_block"):
        _srows.append(_row("计算层最终校验", '<span class="bad">防动态追跌未通过 → %s</span>'
                           % esc(str(_s.get("reason") or ""))))
    elif _fc.startswith("FAIL") and not ruled["market_context"].get("stop_check_block"):
        _srows.append(_row("计算层最终校验", '<span class="bad">止损线未通过 → %s</span>'
                           % esc(str(_s.get("reason") or ""))))

    # 三块紧凑 HTML 卡片一次性渲染：数据源抓取结果 / 结构计算过程 / 资金流计算过程。
    # 不含任何旧版 .gate 卡片、红绿灯组件或横幅，避免与上方三态总控自相矛盾。
    st.markdown('<div class="logcards">%s</div>' % (
        _card("1", "数据源抓取结果", "外围水温 · 红涨绿跌", _ovrows) +
        _card("2", "结构计算过程", "止损 / 仓位 / 防追跌", _srows) +
        _card("3", "资金流计算过程", "否决器 / 方向闸门", _frows) +
        _card("4", "v15 风控明细", "动态共振 / 量价 / 唯一轨道 / 新鲜度",
              [_row("量价估算（非真实主力资金）", '<span class="mini">%s</span>' % esc(rules.V13_VP_NOTE)),
               _row("折叠日志说明", '<span class="mini">每个品种的今日动态共振阈值 / 固定极值阈值 / 当前值 / '
                    '是否参与共振见上方「数据源抓取结果」卡片；日志明确标注同时段比较口径</span>')])),
        unsafe_allow_html=True)

st.markdown('<div class="section">02 / 交互式图表</div>', unsafe_allow_html=True)
tab1, tab2 = st.tabs(["分时图", "日K图"])
with tab1:
    st.markdown('<div class="chart-hint">白线价格 / 黄线 VWAP 均价 / 分钟量（红涨绿跌）/ 今日买卖点旗标</div>',
                unsafe_allow_html=True)
    fi = build_intraday(minutes, state, today)
    if fi is not None:
        st.plotly_chart(fi, config=PLOT_CONFIG, **_cht())
    else:
        _info("分时数据暂不可用（非交易时段或行情接口降级），其余功能不受影响。")
with tab2:
    st.markdown('<div class="chart-hint">日K（红涨绿跌）+ MA5 / MA10 / MA20 + 成交量</div>',
                unsafe_allow_html=True)
    fd = build_daily(bars)
    if fd is not None:
        st.plotly_chart(fd, config=PLOT_CONFIG, **_cht())
    else:
        _info("日K 数据暂不可用，程序已降级运行，不会崩溃。")
st.caption("📌 手机双指缩放 / 拖动查看细节，双击复位；红色 ▲ 买点·低吸，绿色 ▼ 卖点·高抛。")

st.markdown('<div class="section">03 / 持仓与资金（保存即写云端）</div>', unsafe_allow_html=True)
_pv = sp["plan"]
st.markdown('<div class="gate">'
            '<div class="g-item"><span class="g-k">📊 建议仓位策略（按场景与信号动态分配）</span>'
            '<span class="g-v">当前建议：%s (%.0f%%) · %s · %s</span></div>'
            '<div class="g-item"><span class="g-k">💵 策略限额 / 最终建议金额</span>'
            '<span class="g-v">固定风险敞口 %s 元 · 策略限额 %s 元 · 建议买入 %s 元 · 破位最大亏损约 %s 元 · 最小买入 %s 元</span></div>'
            '<div class="g-verdict %s">%s</div></div>'
            % (esc(_pol.get("label") or "半仓"), bot.safe_float(_pol.get("ratio"), 0.5) * 100,
               esc(_pol.get("regime") or "震荡期"), esc(_pol.get("signal") or "缩量买点"),
               fm(cfg.get("max_loss_per_trade", 200.0)),
               fm(_pv.get("strategy_cap")), fm(_pv.get("suggest_amount")),
               fm(_pv.get("actual_max_loss")), fm(cfg.get("min_buy_amount", 3000.0)),
               "bad" if _pv.get("silent") else "ok",
               esc("静默不推送" if _pv.get("silent") else
                   {"全仓": "全仓出击", "轻仓": "轻仓试错"}.get(_pol.get("label"), "半仓防御"))),
            unsafe_allow_html=True)
with st.form("position_form", border=False):
    a, b, c = st.columns(3)
    with a:
        nq = st.number_input("可用底仓数量（份）", 0, 100_000_000, int(qty), 100, "%d",
                             help="今日可卖的昨日以前原有底仓；填 0 则禁止一切高抛/卖出提醒")
    with b:
        nc = st.number_input("持仓成本价（元）", 0.0, 100000.0, float(cost), 0.001, "%.4f")
    with c:
        nk = st.number_input("可用资金（元）", 0.0, 100_000_000.0, float(cash), 1000.0, "%.2f",
                             help="波段买点用新资金；做T仅限原有底仓，不鼓励加仓")
    if st.form_submit_button("💾 保存至云端", **_sub()):
        try:
            payload = {"qty": int(nq), "cost": float(nc), "cash": float(nk),
                       "updated_at": bot.iso_cn()}
            ok = store.set("position", payload)
            qty, cost, cash, pos = int(nq), float(nc), float(nk), payload
            _db_health.clear()
            if ok:
                _ok("✅ 已写入 Supabase 云端，休眠 / 重新部署后不会丢失。")
            else:
                _warn("⚠️ 云端写入失败（%s）：已降级写入 data/state.json，恢复后请重新保存一次。"
                           % esc(store.last_error or "未配置 Supabase 或 RLS 拒绝写入"))
            st.rerun()
        except Exception as e:
            _err("保存失败：" + esc(e))
st.caption("⚙️ 以损定量的「允许单笔最大亏损金额」固定读取 config.json 的 max_loss_per_trade（当前 %s 元），界面不提供该输入框；改风险参数请编辑配置文件或 Streamlit Secrets。"
           % fm(bot.safe_float(cfg.get("max_loss_per_trade"), 100.0)))

# ─────────────────────────────────────────────────────────────────────────
# 03-B / 唯一轨道交易计划与信号—持仓绑定（所有买卖仍由人工在券商APP确认）
# ─────────────────────────────────────────────────────────────────────────
st.markdown('<div class="section">03-B / 唯一轨道「缩量回踩低吸」交易计划与持仓绑定（人工确认，系统绝不自动下单）</div>',
            unsafe_allow_html=True)
_t13 = ruled["market_context"].get("v13_tracks") or {}
_t13 = _t13 if isinstance(_t13, dict) else {}
_w13 = _t13.get("windows") or {}
_lk13 = _t13.get("lock") or {}
st.caption("⏱ " + esc(str(_w13.get("label") or "唯一轨道时间未就绪")) + " ｜ 当日确认状态：" +
           esc(str(_lk13.get("reason") or "未确认")))
_cards13 = []
for _k, _lab, _tag in (("track1", "轨道一 · 缩量回踩低吸（唯一轨道）", rules.TRACK1_TAG),):
    _t = _t13.get(_k) or {}
    _pl = _t.get("plan") or {}
    _bad = [c["name"] for c in (_t.get("checks") or []) if not c.get("ok")]
    _cards13.append(
        '<div class="track-card %s"><div class="tc-head"><span class="tc-ico">%s</span>'
        '<span class="tc-title">%s</span><span class="tc-badge">%s</span></div>'
        '<div class="tc-reason">%s</div><div class="tc-lines">%s</div></div>'
        % ("green" if _t.get("allowed") else "yellow", "🟢" if _t.get("allowed") else "⏸",
           esc(_lab), esc(str(_t.get("tag") or _tag)),
           esc(str(_t.get("reason") or "")[:260]),
           "<br>".join(esc(x) for x in [
               "建议金额 %s 元 ｜ 触发价 %.4f ｜ VWAP %.4f" % (
                   fm(bot.safe_float(_pl.get("amount"))), bot.safe_float(_pl.get("price")),
                   bot.safe_float(_pl.get("vwap"))),
               "冻结结构止损线 %.4f ｜ 止损空间 %.2f%% ｜ 止盈线 %.4f（%+.1f%%）"
               % (bot.safe_float(_pl.get("frozen_stop_line")),
                  bot.safe_float(_pl.get("stop_space_pct")),
                  bot.safe_float(_pl.get("take_profit_line")),
                  bot.safe_float(_pl.get("take_profit_pct"))),
               "离今日低点 +%.2f%% ｜ 窗口 %s ｜ 早段 0.5%%~1.5%% / 尾盘 >0.5%%~2.0%%（超过上限不追）"
               % (bot.safe_float(_pl.get("bounce_pct")), str(_pl.get("window") or "未进入")),
               "未满足条件：" + ("、".join(_bad)[:220] if _bad else "无"),
           ])))
st.markdown('<div class="trackcards">%s</div>' % "".join(_cards13), unsafe_allow_html=True)

# 待确认交易计划（信号触发时只生成计划，等待人工在券商APP确认）
_ps13 = bot.trade_plan_state(store, rules.now_cn(), cfg)
_pending13 = [x for x in (_ps13.get("plans") or []) if x.get("status") in ("pending", "pushed")]
st.markdown('<div class="pnl"><div class="label">待确认交易计划（%d）｜ 写入 Supabase，等待人工确认</div>'
            '<div class="sub">信号仅生成待确认计划；【确认已买入】后绑定持仓并当天不再重复建仓；【忽略/放弃】可解锁</div></div>'
            % len(_pending13), unsafe_allow_html=True)
if _pending13:
    st.markdown("".join(
        '<div class="logs"><b>%s</b> · %s ｜ %s ｜ 建议 %s 元 ｜ 触发价 %.4f ｜ 冻结止损 %.4f ｜ 止盈 %.4f ｜ %s</div>'
        % (esc(str(x.get("at") or "")[5:19]), esc(str(x.get("tag") or "")),
           esc(str(x.get("status") or "")), fm(bot.safe_float(x.get("amount"))),
           bot.safe_float(x.get("trigger_price")), bot.safe_float(x.get("frozen_stop_line")),
           bot.safe_float(x.get("take_profit_line")), esc(str(x.get("plan_id") or "")))
        for x in _pending13[-6:]), unsafe_allow_html=True)
    with st.form("v13_confirm_form", border=False):
        _a13, _b13, _c13 = st.columns([2, 1, 1])
        with _a13:
            _pid13 = st.selectbox("选择待确认交易计划",
                                  [x["plan_id"] for x in _pending13])
        with _b13:
            _fp13 = st.number_input("实际成交价（元）", 0.0, 100000.0,
                                    float(price or 1.0), 0.001, "%.4f")
        with _c13:
            _fq13 = st.number_input("实际买入份数", 0, 100_000_000, 100, 100, "%d")
        _force13 = st.checkbox("人工强制记录（实际成交价导致风控不达标时仍记录为人工强制单）", value=False)
        _x13, _y13 = st.columns(2)
        with _x13:
            _go13 = st.form_submit_button("✅ 确认已买入", **_sub())
        with _y13:
            _skip13 = st.form_submit_button("↩ 忽略 / 放弃本次", **_btn())
    if _go13:
        _r13 = bot.confirm_trade_plan(cfg, store, _pid13, _fp13, _fq13, force=_force13)
        if _r13.get("ok"):
            _ok("✅ " + esc(str(_r13.get("message"))) + " ｜ " + esc(str(_r13.get("note") or "")))
            st.rerun()
        else:
            _warn("⚠️ " + esc(str(_r13.get("message"))))
    if _skip13:
        _r13 = bot.ignore_trade_plan(cfg, store, _pid13)
        (_ok if _r13.get("ok") else _warn)("↩ " + esc(str(_r13.get("message"))))
        st.rerun()
else:
    st.caption("当前无待确认交易计划。信号触发后在此显示，需人工在券商APP成交并点击【确认已买入】。")

# 持仓卡片：轨道标签 / 成本 / 份数 / 冻结止损 / 止盈 / 可用底仓 / 今日冻结份数
_bv13 = bot.bound_position_view(store, pos, cfg)
st.markdown('<div class="gate">'
            '<div class="g-item"><span class="g-k">🏷 轨道标签 / 成本 / 份数</span>'
            '<span class="g-v">%s ｜ 成本 %.4f ｜ 总份数 %s ｜ 波段仓 %s ｜ 人工强制 %s</span></div>'
            '<div class="g-item"><span class="g-k">🧱 冻结结构止损线 / 当前对应止盈线</span>'
            '<span class="g-v">%.4f ｜ %.4f（%+.1f%%）｜ 绝对底线 %+.1f%%</span></div>'
            '<div class="g-item"><span class="g-k">🔒 可用做T底仓 / 今日冻结份数</span>'
            '<span class="g-v">%s 份 ｜ %s 份（T+1 冻结，不能拿来平T）</span></div>'
            '<div class="g-verdict ok">%s</div></div>'
            % (esc(str(_bv13["label"])), bot.safe_float(_bv13["cost"]),
               format(int(_bv13["qty"]), ","), format(int(_bv13["band_qty"]), ","),
               "是" if _bv13["forced"] else "否",
               bot.safe_float(_bv13["frozen_stop_line"]),
               bot.safe_float(_bv13["take_profit_line"]),
               bot.safe_float(_bv13["take_profit_pct"]),
               bot.safe_float(_bv13["abs_stop_pct"]),
               format(int(_bv13["available_t_base_qty"]), ","),
               format(int(_bv13["frozen_today_qty"]), ","),
               esc(str(_bv13["sell_rules"]["label"]) + " 卖出规则")),
            unsafe_allow_html=True)
st.caption("📌 卖出提醒严格按绑定轨道：" + esc("；".join(_bv13["notes"])) +
           " ｜ " + esc(str(_bv13["split_note"])) + " ｜ " + esc(str(_bv13["t_plus_one_note"])))
if st.button("🔓 清仓 / 止损后解绑（恢复空仓状态）", **_btn()):
    _u13 = bot.release_binding(cfg, store, reason="人工清仓")
    _ok("🔓 " + esc(str(_u13.get("message"))))
    st.rerun()

st.markdown('<div class="section">04 / 做T账本（今日差价精算）</div>', unsafe_allow_html=True)
ledger = state.get("t_ledger") or []
ledger = ledger if isinstance(ledger, list) else []
fee = float(cfg.get("t_fee_fixed", 12))
sm = summarize_ledger(ledger, qty, cost, fee)
m1, m2, m3 = st.columns(3)
m1.metric("已配对回合", len(sm["rounds"]))
m2.metric("毛差价 / 手续费", "%s / %s 元" % (fm(sm["gross"]), fm(sm["fee"])))
m3.metric("净差价", "%s 元" % fm(sm["net"]))
st.caption("每配对回合扣 %.0f 元双边手续费；结算后记录打「已结算」标记，重复点击不会重复下调成本。" % fee)
with st.form("ledger_form", border=False):
    d1, d2, d3 = st.columns(3)
    with d1:
        side = st.selectbox("动作", ["高抛", "接回"])
    with d2:
        eq = st.number_input("份数", 100, 100_000_000, 100, 100, "%d")
    with d3:
        ep = st.number_input("成交价（元）", 0.0, 100000.0, float(price or 1.0), 0.001, "%.4f")
    if st.form_submit_button("➕ 记一笔", **_sub()):
        ledger.append({"side": side, "qty": int(eq), "price": float(ep),
                       "at": bot.iso_cn(), "settled": False})
        store.set("t_ledger", ledger)
        _ok("已记录（同步写入云端），净差价已更新。")
        st.rerun()
if ledger:
    st.markdown("".join(
        '<div class="logs"><b>%s</b> · %s %s 份 @ %.4f <span style="color:%s">%s</span></div>'
        % (esc(str(e.get("at", ""))[5:19]), esc(e.get("side", "")),
           format(int(bot.safe_float(e.get("qty"))), ","), bot.safe_float(e.get("price")),
           GREEN if e.get("settled") else MUTED, "已结算" if e.get("settled") else "待结算")
        for e in ledger[-8:]), unsafe_allow_html=True)
else:
    st.caption("今天还没有做T记录。")
b1, b2, b3 = st.columns([1, 1, 2])
with b1:
    if st.button("✅ 一键结算并摊薄成本", **_btn()):
        if not sm["rounds"]:
            _warn("暂无可配对的回合，成本未改动。")
        elif qty <= 0 or cost <= 0:
            _warn("请先录入底仓数量与成本价。")
        else:
            try:
                nc2 = sm["new_cost"]
                store.set("position", {"qty": qty, "cost": nc2, "cash": cash, "updated_at": bot.iso_cn()})
                store.set("t_ledger", [dict(e, settled=True) for e in ledger])
                _ok("已结算：净差价 %s 元，底仓成本 %.4f → %.4f" % (fm(sm["net"]), cost, nc2))
                st.rerun()
            except Exception as e:
                _err("结算失败：" + esc(e))
with b2:
    if st.button("🗑 清空今日账本", **_btn()):
        store.set("t_ledger", [])
        _ok("账本已清空。")
        st.rerun()
with b3:
    st.caption("⚠️ 提示：今日买入的份额需 T+1 冻结，请卖出原有底仓平T；"
               "仅限动用昨日以前的原有底仓，不得用新资金盲目加仓。")

# ─────────────────────────────────────────────────────────────────────────
# 按要求隐藏的前端面板（后台仍在计算，界面不展示）：
#   · 05 / 资讯与外围：aux = fetch_aux(...) 仍在 _market() 中取数，供微信文案使用
#   · 06 / 规则状态与监控日志：ruled / rules.describe() / ev["notes"] 仍参与
#     信号裁决、last_check 落库与 run_once 巡检，只是不再 st.markdown 输出
# 原展示代码已整体移除，避免占用首屏空间；需要恢复时从版本历史取回即可。
# ─────────────────────────────────────────────────────────────────────────

_foot_lock = ('<br>🔒 ' + esc(bot.REGIME_LOCK_UI)) if reg.get("cache_locked") else ""
st.markdown('<div class="foot">波段窗口 %s-%s ｜ 做T首动作 %s-%s ｜ 闭环 %s-%s ｜ 冷却 %s 分钟 ｜ 巡检 %s 秒<br>'
            '数据源：腾讯直连 → 东方财富 → akshare（主源失败自动切换并微信告警）<br>'
            '方向闸门：主力资金净流出否决买点 · 日线向下时日内不做多<br>'
            '持久化：Supabase REST（优先）/ data/state.json（降级）｜ 凭据：Streamlit Secrets 或环境变量<br>'
            '页面每 3 秒自动重绘（行情缓存 60 秒）｜ 程序信号仅为量化提示，非投资建议。%s</div>'
            % (esc(cfg.get("band_signal_open")), esc(cfg.get("band_signal_close")),
               esc(cfg.get("t_first_start")), esc(cfg.get("t_first_end")),
               esc(cfg.get("t_close_start")), esc(cfg.get("t_close_end")),
               esc(cfg.get("cooldown_minutes")), esc(cfg.get("check_interval_seconds")),
               _foot_lock),
            unsafe_allow_html=True)
