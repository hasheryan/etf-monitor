# -*- coding: utf-8 -*-
"""ETF 监控后台主程序（v3 升级版）。

数据链路：腾讯直连（主） -> 东方财富（备） -> akshare（兜底），主源失败/超时
自动降级并推送微信告警（30 分钟冷却，不刷屏）。
持久化：Supabase REST KV（优先）/ data/state.json（降级），带真实读写健康探测。
信号前置闸门：东方财富分时资金流否决器 + 日线方向过滤，判定结果作为
market_context 传给 signal_rules.apply_rules 统一裁决。
路径全部由 Path(__file__).parent 推导，不含任何带盘符的本机绝对路径。

运行：python bot.py --once --force / --loop --interval 300 /
或由 app.py 的 APScheduler 调用 run_once()。
"""
from __future__ import annotations
import argparse, datetime as dt, json, logging, math, os, pathlib, random, re, threading, time, uuid
import requests
import signal_rules as rules

BASE_DIR = pathlib.Path(__file__).resolve().parent
DATA_DIR, STATE_FILE, CONFIG_FILE = BASE_DIR / "data", BASE_DIR / "data" / "state.json", BASE_DIR / "config.json"
CN_TZ = dt.timezone(dt.timedelta(hours=8))
try:
    import pandas as pd
except Exception:
    pd = None
try:
    import akshare as ak
except Exception:
    ak = None
logging.basicConfig(level=logging.INFO, format="%(asctime)s [%(levelname)s] %(message)s")
LOG = logging.getLogger("etf_bot")
# v12.3：Streamlit Cloud 出口 IP 常被 hq.sinajs.cn 判为爬虫而返回空/403，
# 因此统一使用完整浏览器 UA，禁止再暴露 ETFMonitor 这类爬虫标识。
OV_BROWSER_UA = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
                 "AppleWebKit/537.36 (KHTML, like Gecko) "
                 "Chrome/122.0.0.0 Safari/537.36")
UA = {"User-Agent": OV_BROWSER_UA}
EM_REF = {"Referer": "https://quote.eastmoney.com/"}
EM_DATA_REF = {"Referer": "https://data.eastmoney.com/"}

DEFAULTS = {
    "symbol": "159516", "symbol_name": "半导体设备ETF", "sendkey": "YOUR_SERVERCHAN_SENDKEY",
    "take_profit_pct": 3.0, "stop_loss_pct": -2.0, "extreme_defense_pct": -5.0,
    "market_open": "10:00", "market_close": "15:00",
    "band_signal_open": "10:00", "band_signal_close": "14:50",
    "t_first_start": "10:00", "t_first_end": "11:30", "t_close_start": "13:00", "t_close_end": "14:45",
    "t_sell_deviation_pct": 1.5, "t_buy_deviation_pct": -1.5, "t_close_deviation_pct": 0.3,
    "t_sell_volume_ratio": 1.5, "t_buy_volume_ratio": 0.5,
    "t_fee_fixed": 12.0, "t_min_gross_profit": 15.0, "t_min_net_profit": 0.0, "t_require_volume": 1,
    "volume_shrink_ratio": 0.5, "first_minutes": 30, "recent_minutes": 5,
    "cooldown_minutes": 30, "check_interval_seconds": 300,
    "supabase_url": "", "supabase_key": "", "supabase_table": "etf_state",
    # ── v3 新增：资金流否决器 / 日线方向过滤 / 数据源降级告警 ──
    "fundflow_veto_enabled": 1,          # 1=启用资金流否决器
    "fundflow_veto_threshold": 0.0,      # 旧版阈值（v8 起弃用，保留仅为兼容旧 config.json）
    "fundflow_on_unavailable": "pass",   # 资金流接口拿不到时：pass=放行并标注 / veto=强制静默
    "fundflow_big_order_amount": 200000.0,  # 逐笔明细兜底：单笔成交额 ≥ 此值视为主力大单（元）
    "daily_filter_enabled": 1,
    "daily_filter_mode": "block",        # block=直接屏蔽 / downweight=降权（收紧量能与利润门槛）
    "daily_filter_block_close": 0,       # 1=连下午闭环接回也屏蔽；0=闭环配对豁免
    "daily_bearish_days": 3,             # 日线资金偏空的观察天数
    "source_alert_enabled": 1,           # 兼容旧配置；v12.7 起主源降级恒不推微信，仅 UI/日志
    # ── v4 新增：结构止损 + 以损定量仓位精算 ──
    "structure_enabled": 1,              # 1=启用结构止损模型（关闭则回到旧百分比止损）
    "tick_size": 0.001,                  # ETF 最小变动价位（元）
    "structure_stop_ticks": 2,           # 绝对止损线 = 支撑位 - N 个最小变动价位
    "break_confirm_minutes": 10,         # 跌破绝对止损线后需持续 N 分钟未收回
    "time_stop_clock": "14:45",          # 买入次日此钟点未达止盈且未破位 → 时间止损
    "absolute_stop_pct": -3.0,           # 防跳空绝对底线：浮亏达到此值强制清仓
    "max_loss_per_trade": 200.0,         # 固定风险敞口：允许单笔最大亏损金额（元）
    "max_buy_amount": 5000.0,            # 单笔最大买入限制（元）
    # ── v5 新增：市场场景自适应 + 下跌期衰竭豁免 ──
    "regime_enabled": 1,
    "regime_ma_period": 20,
    "regime_slope_days": 3,
    # ── v10.2 新增：场景状态缓存（防日K不足 23 根导致场景高频横跳） ──
    "regime_cache_enabled": 1,          # 当日场景锁定开关（1=启用）
    "regime_min_bars": 23,              # 判定「日K抓全」的已收盘日K根数门槛
    "uptrend_take_profit_pct": 5.0,      # 上涨期放宽止盈（防卖飞）
    "exhaustion_vol_ratio": 0.5,         # 条件B：量 < VOL_MA20 × 此值
    "exhaustion_amplitude_pct": 2.0,     # 条件C：振幅 < 此百分比
    "news_keywords": "半导体,芯片,费半,SOX,光刻,晶圆,存储", "sox_symbol": "int_sox",
    # ── v6 新增：宏观与新闻风控（akshare 新闻 + 大模型情绪 + 双刹车 + 盘前日报） ──
    "macro_enabled": 1,
    "news_focus_keywords": "半导体,半导体设备,芯片,晶圆,光刻,刻蚀,存储,费半,SOX,集成电路,封装,光刻胶,制程,代工",
    "news_max_items": 12,               # 送进情绪评分的最大新闻条数
    "news_scan_interval_minutes": 30,   # 情绪扫描缓存（避免每轮巡检都调大模型）
    "llm_api_url": "",                  # OpenAI 兼容 /chat/completions 完整地址；留空用默认 DeepSeek
    "llm_api_key": "",                  # 建议放 Streamlit Secrets：LLM_API_KEY
    "llm_model": "deepseek-chat",
    "llm_timeout": 12,
    "sentiment_block_threshold": -0.8,  # 评分低于此值 → 当天强制静默全部买入信号
    "market_crash_pct": -5.0,           # 当日跌幅超过此值（更负）→ 强制静默全部买入信号
    "macro_scan_clock": "08:30",        # 盘前宏观扫描时点
    "macro_daily_window_minutes": 90,   # 该时点后 N 分钟内允许补发日报（应对云端休眠）
    # ── v7 新增：买点分级窗口（空仓建仓 / 底仓做T）+ 尾盘企稳 + 防踏空屏蔽 ──
    "empty_entry_open": "14:15",        # 空仓建仓（只做隔夜）窗口起点
    "empty_entry_close": "14:50",       # 空仓建仓窗口终点
    "tail_require_above_low": 1,        # 1=尾盘需严格站上当日绝对最低点（非正在创新低）
    "squeeze_enabled": 1,               # 1=启用单边逼空屏蔽
    "squeeze_index_pct": 3.0,           # 指数涨幅 > +3% 且价格一直在 VWAP 上方 → 屏蔽空仓建仓
    # ── v8 新增：手续费陷阱 / 跳空全自动防守 / 极值反转豁免 / 资金流机械盲区 ──
    "min_buy_amount": 3000.0,           # 最终建议买入金额 < 此值 → 强制静默（利润无法覆盖手续费）
    "gap_enabled": 1,                   # 1=启用跳空自动战术应对（纯后台，无 UI 警告）
    "gap_scan_clock": "09:25",          # 集合竞价后首个有效开盘价确定当日战术
    "gap_up_pct": 2.0,                  # 跳空高开 > +2% → 防追高模式
    "gap_down_pct": -2.0,               # 跳空低开 < -2% → 防接飞刀模式
    "gap_anti_knife_vol_ratio": 0.35,   # 防接飞刀：5 分钟量能需 < 均量 × 此值（极度缩量企稳）
    "reversal_amplitude_pct": 5.0,      # 极值反转豁免：当日振幅 > 5%
    "reversal_bounce_pct": 3.0,         # 极值反转豁免：最新价自当日最低点反弹 > 3%
    "fundflow_veto_outflow": 150000000.0,  # 主力净流出额 > 1.5 亿元才可能否决
    "fundflow_require_below_vwap": 1,   # 且现价必须跌破当日 VWAP 才否决
    # ── v9.1 防动态追跌 + 止损线冻结 ──
    "chase_guard_enabled": 1,           # 1=启用防动态追跌（今低实时变化，禁止贴着最低点接飞刀）
    "chase_bounce_pct": 0.5,            # 现价需严格 > Today_Low ×(1+0.5%) 才允许买入
    "chase_guard_scope": "all",         # all=所有买入信号 / entry_only=仅空仓建仓买点
    # ── v10 外围分级联动风控（全天候动态） ──
    "overseas_enabled": 1,
    "overseas_night_scan_clock": "09:00",    # 每日 9:00 抓隔夜 SOX 常规收盘涨跌幅（当天只刷一次）
    "overseas_live_ttl_seconds": 30,         # v12.5：盘中外围缓存缩短到 30 秒，全天动态刷新更实时
    "overseas_market_open": "09:30",
    "overseas_morning_end": "10:00",         # 分级风控起始
    "overseas_intraday_end": "14:50",        # 分级风控结束
    "overseas_high_nq_pct": -2.5,            # 高危：纳指期指跌幅 > 2.5%
    "overseas_high_us_pct": -5.0,            # 高危：费半期指 / 英伟达跌幅 > 5.0%
    "overseas_high_asia_pct": -3.0,          # 高危：日韩核心半导体跌幅 > 3.0%
    "overseas_degrade_nq_pct": -1.5,         # 降级：纳指期指 1.5%~2.5%
    "overseas_degrade_us_pct": -3.0,         # 降级：费半期指 / 英伟达 3.0%~5.0%
    "overseas_degrade_asia_pct": -2.0,       # 降级：日韩核心半导体 2.0%~3.0%
    "overseas_degrade_vol_ratio": 0.4,       # 降级放行：极度地量 < 20 日均量 40%
    "overseas_degrade_require_vol": 1,
    "overseas_degrade_require_above_vwap": 1,
    "overseas_degrade_require_fund_inflow": 1,
    "overseas_vol_ma_period": 20,
    "overseas_news_focus_keywords": "半导体设备,晶圆厂,晶圆,国产替代,出口管制,光刻,刻蚀,存储,集成电路,封装,制程,代工,产能,设备,材料,补贴,制裁,关税,费半,SOX,芯片",
    "overseas_news_block_micro": 1,          # 过滤单一个股/微观异动新闻
    "overseas_news_block_clickbait": 1,      # 过滤纯标题党
    # ── v12.4/12.5 极值 + 共振双机制 / 尾盘解锁 / 全天动态刷新 ──
    "consensus_extreme_us_pct": -6.0,        # 极值红灯：费半期指/英伟达/隔夜SOX
    "consensus_extreme_asia_pct": -5.0,      # 极值红灯：日经225/韩国KOSPI
    "consensus_high_sox_pct": -3.0,          # 共振高危线（≥2 项同时跌破 → 红灯）
    "consensus_high_nq_pct": -2.0,
    "consensus_high_nvda_pct": -3.5,
    "consensus_high_nikkei_pct": -2.5,
    "consensus_high_kospi_pct": -2.5,
    "consensus_mid_hi": -5.0,                # 黄灯中等跌幅区间
    "consensus_mid_lo": -3.0,
    "consensus_resonance_min": 2,            # 共振最少触发项数
    "overseas_tail_unlock_enabled": 1,       # 尾盘解锁：红灯脱离极值/共振 → 黄灯苛刻放行
    "overseas_tail_unlock_open": "14:15",
    "overseas_tail_unlock_close": "14:50",
    # ── v12.6 历史分位位置感知 ──
    "location_enabled": 1,               # 关闭则一律按中位区处理（不干预）
    "location_window_days": 250,         # 过去 250 个交易日
    "location_high_pct": 80.0,           # ≥80% → 高位区
    "location_low_pct": 20.0,            # ≤20% → 低位区
    "location_high_factor": 0.5,         # 高位区买入金额 × 0.5
    "location_low_bet_ratio": 0.3,       # 低位博弈仓位限制 30%
    "location_bet_drop_pct": -2.0,       # 低位博弈：单日跌幅 > 2%
    "location_bet_tail_open": "14:15",   # 低位博弈尾盘窗口
    "location_bet_tail_close": "14:50",
    # ── v12.7 微信推送极端精简（Server酱每日仅 5 条免费额度） ──
    "push_daily_limit": 5,               # 当日已发达到此值 → 非止损类强制静默
    "push_cooldown_minutes": 30,         # 同一触发条件 30 分钟冷却（防尾盘阈值边缘连发）
    "push_blind_fail_threshold": 3,      # 行情/外围接口连续失败 3 次才发 1 次盲区告警
    # ── v12.8 主力资金动态阈值（取代固定 1.0亿/3.0亿） ──
    "fund_hist_days": 60,                # 过去 60 个交易日
    "fund_hist_red_multiple": 2.5,       # 红灯：日均净流出额 × 250% 且破 VWAP
    "fund_hist_yellow_multiple": 1.5,    # 黄灯：日均净流出额 × 150% 且破 VWAP
    "fund_hist_fallback_avg": 120000000.0,  # 历史接口抽风时的日均净流出额兜底基数（1.2亿）
    # ── v12.9 定时推送总开关（全部默认关闭：网页能看到的数据一律不推微信） ──
    "enable_daily_report": False,        # 盘前宏观情绪日报
    "morning_report": False,             # 早盘播报
    "macro_push": False,                 # 宏观/新闻/情绪扫描推送
    "status_push": False,                # 盘中状态同步 / 风控状态变化（亮红灯黄灯）
    "push_whitelist_enabled": 1,         # 发送入口硬白名单（不可关闭）
    # ── v14.0 完整升级：动态共振 / 量价估算 / 唯一轨道 / 绑定 / 新鲜度 ──
    # 一、宏观与外围动态共振阈值
    "macro_vol_multiplier": 2.5,         # 动态共振阈值 = 20 日日波动率(标准差) × 此倍数
    "macro_vol_window": 20,              # 完整交易日日收益率样本数
    "macro_dynamic_min": 0.015,          # 阈值下限钳制 1.5%（百分点 1.5）
    "macro_dynamic_max": 0.05,           # 阈值上限钳制 5.0%
    "extreme_us": 0.06,                  # 固定极值：费半期指/英伟达夜盘 跌幅 > 6.0%
    "extreme_asia": 0.05,                # 固定极值：日经225/KOSPI 跌幅 > 5.0%
    "macro_fallback_fixed": {"sox": 0.03, "nq": 0.02, "nvda": 0.035,
                             "nikkei": 0.025, "kospi": 0.025},
    "sox_overnight_end": "10:00",        # 隔夜SOX 仅 9:30-10:00 参与判定
    # 二、量价估算（放弃不稳定的 ETF 主力资金流接口）
    "red_vol_ratio": 1.5,                # 价格<VWAP 且 量比≥1.5 → 红灯（连续 N 分钟）
    "green_vol_ratio": 0.8,              # 缩量回踩参考线（绿灯/防追高辅助）
    "red_persist_minutes": 10,           # 红灯连续确认分钟数
    "vp_same_period_days": 5,            # 同时段比较基准天数
    "vp_rolling_minutes": 20,            # 滚动窗口分钟数
    "vp_warmup_minutes": 5,              # 开盘量比未就绪宽限（9:30 起 N 分钟）
    "vp_shrink_ratio": 0.4,              # 轨道一：同时段缩量至基准 40% 以下
    # 三、时间 / 唯一轨道（缩量回踩低吸）
    "track1_entry_open": "13:30", "track1_entry_close": "14:50",
    "track1_early_open": "13:30", "track1_early_close": "14:15",
    "track1_late_open": "14:15", "track1_late_close": "14:50",
    "t_entry_open": "10:00", "t_entry_close": "11:30",
    "t_close_open": "13:00", "t_close_close": "14:50",
    # 位置过滤（离今日低点涨幅）
    "track1_min_bounce": 0.005, "track1_early_max_bounce": 0.015,
    "track1_late_max_bounce": 0.02,
    # 仓位 / 折溢价 / 推送
    "track1_min_amount": 3000.0, "track1_abs_stop_loss": -0.03,
    "premium_block": 0.015,
    "serverchan_daily_limit": 5,
    # 五、数据新鲜度
    "freshness_quote_seconds": 60, "freshness_overseas_seconds": 300,
    "freshness_news_seconds": 10800,
    # 唯一轨道总开关
    "track_mode_enabled": 1,
}
NUMERIC_KEYS = tuple(k for k in DEFAULTS if isinstance(DEFAULTS[k], (int, float)) and not isinstance(DEFAULTS[k], bool))


def now_cn():
    return dt.datetime.now(CN_TZ)


def iso_cn(now=None):
    return (now or now_cn()).strftime("%Y-%m-%d %H:%M:%S")


def safe_float(v, d=0.0):
    try:
        if v is None or v == "":
            return d
        f = float(v)
        return d if f != f or f in (float("inf"), float("-inf")) else f
    except Exception:
        return d


def _num(v):
    """与 safe_float 不同：无数据返回 None，用于区分「0」和「取不到」。"""
    try:
        if v is None or v == "":
            return None
        f = float(v)
        if f != f or f in (float("inf"), float("-inf")):
            return None
        return f
    except Exception:
        return None


def fmt_money(v, digits=2):
    try:
        return ("{:,.%df}" % int(digits)).format(float(v))
    except Exception:
        return "--"


def fmt_pct(v):
    try:
        return "%+.2f%%" % float(v)
    except Exception:
        return "--"


def _secret(*names):
    vs = []
    for n in names:
        vs += [n, n.upper(), n.lower()]
    for k in vs:
        try:
            if os.environ.get(k):
                return str(os.environ[k]).strip()
        except Exception:
            pass
    try:
        import streamlit as st
        for k in vs:
            try:
                if k in st.secrets and st.secrets[k]:
                    return str(st.secrets[k]).strip()
            except Exception:
                continue
    except Exception:
        pass
    return ""


def load_config(path=None):
    cfg = dict(DEFAULTS)
    try:
        p = pathlib.Path(path) if path else CONFIG_FILE
        if p.exists():
            raw = json.loads(p.read_text(encoding="utf-8"))
            if isinstance(raw, dict):
                cfg.update(raw)
    except Exception as e:
        LOG.warning("config.json 读取失败，用默认值：%s", e)
    for key, names in {
        "sendkey": ("SERVERCHAN_SENDKEY", "SENDKEY", "SERVERCHAN_KEY"),
        "supabase_url": ("SUPABASE_URL",), "supabase_key": ("SUPABASE_KEY", "SUPABASE_ANON_KEY"),
        "supabase_table": ("SUPABASE_TABLE",), "symbol": ("ETF_SYMBOL", "SYMBOL"),
        "llm_api_url": ("LLM_API_URL", "OPENAI_BASE_URL"),
        "llm_api_key": ("LLM_API_KEY", "OPENAI_API_KEY", "DEEPSEEK_API_KEY"),
        "llm_model": ("LLM_MODEL", "OPENAI_MODEL"),
    }.items():
        v = _secret(*names)
        if v:
            cfg[key] = v
    for k in NUMERIC_KEYS:
        cfg[k] = safe_float(cfg.get(k), DEFAULTS[k])
    sym = re.sub(r"^(sh|sz|bj)", "", str(cfg.get("symbol") or "159516").strip().lower())
    cfg["symbol"] = re.sub(r"[^0-9A-Za-z]", "", sym) or "159516"
    for k in ("symbol_name", "sendkey", "supabase_url", "supabase_key", "supabase_table",
              "fundflow_on_unavailable", "daily_filter_mode",
              "llm_api_url", "llm_api_key", "llm_model", "news_focus_keywords", "macro_scan_clock"):
        cfg[k] = str(cfg.get(k) or "").strip()
    cfg["supabase_url"] = cfg["supabase_url"].rstrip("/")
    return cfg


# ══════════════════════════════════════════════════════════════════
# 一、持久化：Supabase REST KV（优先） + 本地 JSON（降级）
#     SQL（在 Supabase SQL Editor 里【整段全选】执行一次）：
#     create table if not exists etf_state (
#       key text primary key, payload jsonb,
#       updated_at timestamptz default now()
#     );
#     alter table etf_state enable row level security;
#     grant select, insert, update, delete on public.etf_state to anon;
#     drop policy if exists "anon full access" on etf_state;
#     create policy "anon full access" on etf_state for all to anon
#       using (true) with check (true);
#     缺 grant 会报 401/42501 + "Grant the required privileges ... TO anon"；
#     缺 policy 会报「可连但写入被拒」。
# ══════════════════════════════════════════════════════════════════
class StateStore:
    """KV 存储。云端优先读取 / 写入；任何一步失败都自动降级本地且不抛异常。

    health_check() 会真实探测「读 + 写」权限，供界面顶部红绿指示灯使用，
    避免「看起来连上了、其实 RLS 没放开导致持仓根本没存进云端」。
    """
    def __init__(self, cfg):
        self.url, self.key = str(cfg.get("supabase_url") or ""), str(cfg.get("supabase_key") or "")
        self.table = str(cfg.get("supabase_table") or "etf_state")
        self._cloud = bool(self.url and self.key)
        self._lock, self._fail = threading.RLock(), set()
        self.cloud_ok = False
        self.last_error = ""
        self.last_snapshot_source = "local"

    def _h(self):
        return {"apikey": self.key, "Authorization": "Bearer " + self.key,
                "Content-Type": "application/json",
                "Prefer": "resolution=merge-duplicates,return=minimal", **UA}

    def _hg(self):
        return {"apikey": self.key, "Authorization": "Bearer " + self.key, **UA}

    def _endpoint(self):
        return self.url + "/rest/v1/" + self.table

    def _cg(self, k):
        r = requests.get(self._endpoint(), params={"key": "eq." + k, "select": "payload"},
                         headers=self._hg(), timeout=6)
        r.raise_for_status()
        rows = r.json()
        return rows[0].get("payload") if isinstance(rows, list) and rows else None

    def _cs(self, k, v):
        body = {"key": k, "payload": v,
                "updated_at": dt.datetime.now(dt.timezone.utc).isoformat()}
        r = requests.post(self._endpoint(), headers=self._h(), json=body, timeout=8)
        r.raise_for_status()
        return True

    def _ca(self):
        r = requests.get(self._endpoint(), params={"select": "key,payload"},
                         headers=self._hg(), timeout=8)
        r.raise_for_status()
        return {str(x["key"]): x.get("payload") for x in (r.json() or [])
                if isinstance(x, dict) and x.get("key")}

    def _key_hint(self):
        """只暴露 KEY 的前缀/类型/长度，不泄露密钥，供界面自检「到底用了哪把钥匙」。"""
        k = self.key or ""
        if not k:
            return "未配置"
        kind = ("publishable 公钥（正确）" if k.startswith("sb_publishable_")
                else "secret 私钥（请改用公钥）" if k.startswith("sb_secret_")
                else "旧版 JWT（若已 Rotate 会失效）" if k.startswith("eyJ")
                else "格式不明（可能复制错字段）")
        return "%s…（%s，长度 %d）" % (k[:10], kind, len(k))

    def _key_override(self):
        """Streamlit Secrets / 环境变量会覆盖 config.json，是排查 401 时最容易漏掉的一层。"""
        return _secret("SUPABASE_KEY", "SUPABASE_ANON_KEY")

    def _explain_http_error(self, r):
        """把 PostgREST / 网关的原始 JSON 翻译成可操作的中文修复指引。"""
        code, body = r.status_code, (r.text or "")
        low = body.lower()
        src = ("当前 KEY 来自 Streamlit Secrets / 环境变量，会覆盖 config.json，请去 Secrets 里改并 Reboot App"
               if self._key_override() else "当前 KEY 来自 config.json")
        if code in (401, 403) and ("invalid api key" in low or "invalid jwt" in low
                                   or "no api key found" in low or "api key" in low):
            return ("HTTP %d：API Key 无效（网关直接拒绝，尚未进到数据库，不用再改 SQL）。"
                    "请到 Supabase → Project Settings → API Keys 复制 anon public / sb_publishable_... 公钥；"
                    "不要填 sb_secret_ / service_role 私钥；若刚 Rotate 过密钥，旧值立即作废。%s ｜ KEY %s"
                    % (code, src, self._key_hint()))
        if code in (401, 403, 42501) or "permission denied" in low or "row-level security" in low:
            return ("HTTP %d：已连上但数据库权限不足，请在 SQL Editor 重新执行 "
                    "grant select, insert, update, delete on public.etf_state to anon; "
                    "及 anon full access 策略。原始：%s" % (code, body[:120]))
        if code == 404:
            return ("HTTP 404：表或项目地址不存在，检查 supabase_url 是否为 "
                    "https://<项目ID>.supabase.co、supabase_table 是否为 etf_state。原始：%s" % body[:120])
        return "读取 HTTP %s %s ｜ KEY %s" % (code, body[:140], self._key_hint())

    def health_check(self, verify_write=True):
        """真实探测：未配置 / KEY 无效 / 读失败 / 写被拒（RLS）分别给出具体原因。"""
        if not self._cloud:
            self.cloud_ok, self.last_error = False, "未配置 Supabase URL / KEY"
            return False, "未配置 Supabase：当前使用本地 JSON，云端休眠重启后持仓会丢失"
        try:
            r = requests.get(self._endpoint(), params={"select": "key", "limit": 1},
                             headers=self._hg(), timeout=6)
            if r.status_code not in (200, 206):
                self.cloud_ok, self.last_error = False, "读取 HTTP %s %s" % (r.status_code, r.text[:140])
                return False, "Supabase 读取失败：" + self._explain_http_error(r)
        except Exception as e:
            self.cloud_ok, self.last_error = False, str(e)
            return False, "Supabase 连接失败：" + str(e)[:140]
        if verify_write:
            try:
                self._cs("__health__", {"at": iso_cn()})
            except Exception as e:
                self.cloud_ok, self.last_error = False, str(e)
                return False, ("Supabase 可连但写入被拒（检查 RLS 策略）：" + str(e)[:140]
                               + " ｜ 请在 SQL Editor 执行 grant select, insert, update, delete "
                                 "on public.etf_state to anon; ｜ KEY " + self._key_hint())
        self.cloud_ok, self.last_error = True, ""
        return True, "Supabase 读写正常 · 表 %s" % self.table

    def _la(self):
        try:
            if STATE_FILE.exists():
                d = json.loads(STATE_FILE.read_text(encoding="utf-8"))
                return d if isinstance(d, dict) else {}
        except Exception as e:
            LOG.warning("本地读失败：%s", e)
        return {}

    def _lw(self, d):
        try:
            DATA_DIR.mkdir(parents=True, exist_ok=True)
            tmp = STATE_FILE.with_suffix(".json.tmp")
            tmp.write_text(json.dumps(d, ensure_ascii=False, indent=1), encoding="utf-8")
            os.replace(str(tmp), str(STATE_FILE))
            return True
        except Exception as e:
            LOG.warning("本地写失败：%s", e)
            return False

    def get(self, k, default=None):
        """单键读取：云端优先，失败再回落本地。"""
        if self._cloud and k not in self._fail:
            try:
                v = self._cg(k)
                return v if v is not None else default
            except Exception as e:
                LOG.warning("Supabase 读失败，降级本地：%s", e)
                self._fail.add(k)
        with self._lock:
            return self._la().get(k, default)

    def set(self, k, v):
        """写入：先落本地（永不丢），再写云端；返回值表示「云端是否写入成功」。"""
        with self._lock:
            d = self._la()
            d[k] = v
            self._lw(d)
        if not self._cloud:
            self.cloud_ok, self.last_error = False, "未配置 Supabase，仅写本地"
            return False
        try:
            ok = self._cs(k, v)
            if ok:
                self._fail.discard(k)
                self.cloud_ok, self.last_error = True, ""
            return ok
        except Exception as e:
            LOG.warning("Supabase 写失败，降级本地：%s", e)
            self._fail.add(k)
            self.cloud_ok, self.last_error = False, str(e)
            return False

    def snapshot(self):
        """全量读取：云端优先；仅当云端缺失某键时才用本地补齐。"""
        d, cloud_ok = {}, False
        if self._cloud:
            try:
                d = self._ca()
                cloud_ok = True
            except Exception as e:
                LOG.warning("Supabase 全量读失败：%s", e)
                self.last_error = str(e)
        self.last_snapshot_source = "supabase" if cloud_ok else "local"
        with self._lock:
            loc = self._la()
        for k in self._fail:
            if k in loc:
                d[k] = loc[k]
        for k, v in loc.items():
            d.setdefault(k, v)
        return d


# ══════════════════════════════════════════════════════════════════
# 二、行情数据源：腾讯（主） -> 东方财富（备） -> akshare（兜底）
# ══════════════════════════════════════════════════════════════════
def _get(url, params=None, headers=None, timeout=5, encoding=None):
    r = requests.get(url, params=params, headers={**UA, **(headers or {})}, timeout=timeout)
    r.raise_for_status()
    if encoding:
        r.encoding = encoding
    return r.text


def _jget(url, params=None, headers=None, timeout=5):
    return json.loads(_get(url, params=params, headers=headers, timeout=timeout))


def _code(sym):
    s = str(sym or "159516").strip()
    if s.lower().startswith(("sh", "sz", "bj")):
        return s.lower()
    return ("sh" if s.startswith(("5", "6", "9", "11", "13", "51", "56", "58", "68")) else "sz") + s


def _em_secid(code):
    """东方财富 secid：沪市 1.xxxxxx / 深市 0.xxxxxx。"""
    s = str(code or "sz159516")
    num = re.sub(r"^(sh|sz|bj)", "", s)
    return ("1." if s.startswith("sh") else "0.") + num


def _f(a, i, d=0.0):
    try:
        return float(a[i])
    except Exception:
        return d


def _q_tencent(code, cfg):
    m = re.search(r'="([^"]+)"', _get("https://qt.gtimg.cn/q=" + code, encoding="gbk", timeout=4) or "")
    if not m:
        return None
    f = m.group(1).split("~")
    p = _f(f, 3)
    if p <= 0:
        return None
    pre = _f(f, 4) or p
    pct = _f(f, 32) or ((p / pre - 1) * 100 if pre else 0)
    return {"price": p, "pre_close": pre, "pct": pct, "high": _f(f, 33) or p,
            "low": _f(f, 34) or p, "open": _f(f, 5) or p,
            "volume": _f(f, 36) * 100, "amount": _f(f, 37) * 10000,
            "name": f[1] if len(f) > 1 else cfg.get("symbol_name"), "source": "tencent"}


def _q_eastmoney(code, cfg):
    """东方财富 push2 实时快照。f59 为价格小数位（ETF 通常 3）。"""
    js = _jget("https://push2.eastmoney.com/api/qt/stock/get",
               params={"secid": _em_secid(code),
                       "fields": "f43,f44,f45,f46,f47,f48,f57,f58,f59,f60,f169,f170"},
               headers=EM_REF, timeout=4)
    d = (js or {}).get("data") or {}
    dec = _num(d.get("f59"))
    scale = 10 ** int(dec) if dec is not None and 0 <= int(dec) <= 4 else 1000
    p = safe_float(d.get("f43")) / scale
    if p <= 0:
        return None
    pre = safe_float(d.get("f60")) / scale or p
    return {"price": p, "pre_close": pre, "pct": (p / pre - 1) * 100 if pre else 0,
            "high": safe_float(d.get("f44")) / scale or p,
            "low": safe_float(d.get("f45")) / scale or p,
            "open": safe_float(d.get("f46")) / scale or p,
            "volume": safe_float(d.get("f47")) * 100, "amount": safe_float(d.get("f48")),
            "name": d.get("f58") or cfg.get("symbol_name"), "source": "eastmoney"}


def _col(row, *names):
    for n in names:
        try:
            if n in row.index:
                return safe_float(row[n])
        except Exception:
            pass
    return 0.0


def _q_ak(code, cfg):
    if ak is None or pd is None:
        return None
    df = ak.fund_etf_spot_em()
    hit = df[df["代码"].astype(str) == str(cfg.get("symbol"))]
    if hit.empty:
        return None
    r = hit.iloc[0]
    p = _col(r, "最新价", "现价", "收盘价")
    if p <= 0:
        return None
    pre = _col(r, "昨收", "昨日收盘") or p
    return {"price": p, "pre_close": pre, "pct": _col(r, "涨跌幅") or (p / pre - 1) * 100,
            "high": _col(r, "最高", "最高价") or p, "low": _col(r, "最低", "最低价") or p,
            "open": _col(r, "开盘价", "今开") or p,
            "volume": _col(r, "成交量"), "amount": _col(r, "成交额"),
            "name": cfg.get("symbol_name"), "source": "akshare"}


SNAPSHOT_SOURCES = (("tencent", _q_tencent), ("eastmoney", _q_eastmoney), ("akshare", _q_ak))


def fetch_snapshot(cfg, *, on_degrade=None):
    """优先级链：腾讯 -> 东方财富 -> akshare。

    主源（腾讯）失败/超时而备用源顶上时调用 on_degrade(info) 回调，
    由 run_once 负责推送微信告警（带 30 分钟冷却）。全部挂掉时 active=None，
    交给既有的 interface_error 告警，避免重复推送。
    """
    code = _code(cfg.get("symbol"))
    errs = []
    for i, (name, fn) in enumerate(SNAPSHOT_SOURCES):
        try:
            s = fn(code, cfg)
            if s and s.get("price", 0) > 0:
                if i > 0 and on_degrade:
                    try:
                        on_degrade({"primary": "tencent", "active": name,
                                    "failed": list(errs), "symbol": cfg.get("symbol")})
                    except Exception:
                        pass
                return s
            errs.append("%s=空数据" % name)
        except Exception as e:
            errs.append("%s=%s" % (name, str(e)[:80]))
            LOG.warning("行情源 %s 异常：%s", name, e)
    LOG.error("全部行情接口不可用：%s", "；".join(errs))
    if on_degrade:
        try:
            on_degrade({"primary": "tencent", "active": None,
                        "failed": errs, "symbol": cfg.get("symbol")})
        except Exception:
            pass
    return None


def _vwap_from_snapshot(s):
    v, a = safe_float((s or {}).get("volume")), safe_float((s or {}).get("amount"))
    if v > 0 and a > 0:
        x = a / v
        lo, hi, p = safe_float(s.get("low")) or x, safe_float(s.get("high")) or x, safe_float(s.get("price")) or x
        if lo * 0.9 <= x <= hi * 1.1 and p * 0.85 <= x <= p * 1.15:
            return x
    return None


def normalize_volumes(rows):
    v = [max(0.0, safe_float(r.get("volume"))) for r in (rows or [])]
    if len(v) >= 3 and v[-1] > v[0] * 1.5 and all(v[i] >= v[i - 1] - 1e-6 for i in range(1, len(v))):
        return [v[0]] + [max(0.0, v[i] - v[i - 1]) for i in range(1, len(v))]
    return v


def _min_tencent(js, code):
    try:
        n = js["data"][code]
        b = n.get("data") or {}
        arr = b.get("data") if isinstance(b, dict) else n.get("data")
    except Exception:
        return []
    out = []
    for line in (arr or []):
        p = str(line).split()
        if len(p) < 3 or safe_float(p[1]) <= 0:
            continue
        t = p[0]
        out.append({"time": (t[:2] + ":" + t[2:4]) if len(t) >= 4 and ":" not in t else t[:5],
                    "price": safe_float(p[1]), "volume": max(0.0, safe_float(p[2]))})
    return out


def _min_em(cfg):
    """东方财富 trends2 分时（时间,价,均价,量,额,...）。"""
    js = _jget("https://push2his.eastmoney.com/api/qt/stock/trends2/get",
               params={"secid": _em_secid(_code(cfg.get("symbol"))), "ndays": "1",
                       "iscr": "0", "iscca": "0",
                       "fields1": "f1,f2,f3,f4,f5,f6,f7,f8",
                       "fields2": "f51,f52,f53,f54,f55,f56,f57,f58"},
               headers=EM_REF, timeout=5)
    arr = ((js or {}).get("data") or {}).get("trends") or []
    out = []
    for line in arr:
        p = str(line).split(",")
        if len(p) < 4:
            continue
        pr = _num(p[1])
        if pr is None or pr <= 0:
            continue
        out.append({"time": str(p[0])[-5:], "price": pr,
                    "volume": max(0.0, safe_float(p[3]))})
    return out


def _min_sina(js):
    try:
        arr = js["result"]["data"]
    except Exception:
        return []
    out = []
    for d in (arr or []):
        try:
            if isinstance(d, dict):
                t, p, v = str(d.get("minute") or d.get("time") or "")[-5:], \
                          safe_float(d.get("price") or d.get("current")), safe_float(d.get("volume") or d.get("vol"))
            else:
                q = str(d).split()
                if len(q) < 3:
                    continue
                t, p, v = q[0][-5:], safe_float(q[1]), safe_float(q[2])
            if p > 0:
                out.append({"time": t, "price": p, "volume": max(0.0, v)})
        except Exception:
            continue
    return out


def _min_ak(cfg):
    if ak is None or pd is None:
        return []
    try:
        df = ak.fund_etf_hist_min_em(symbol=str(cfg.get("symbol")), period="1", adjust="")
        return [{"time": str(r.get("时间"))[-5:], "price": safe_float(r.get("收盘")),
                 "volume": max(0.0, safe_float(r.get("成交量")))}
                for _, r in df.tail(240).iterrows() if safe_float(r.get("收盘")) > 0]
    except Exception:
        return []


def _with_vwap(rows, snap):
    v = normalize_volumes(rows)
    tv = sum(v)
    w = sum(safe_float(r["price"]) * x for r, x in zip(rows, v)) / tv if tv > 0 else None
    if not w or w <= 0:
        w = _vwap_from_snapshot(snap) or (sum(safe_float(r["price"]) for r in rows) / len(rows))
    return {"rows": rows, "vwap": w, "source": "minutes"}


def fetch_minutes(cfg, snap=None):
    """分时链：腾讯 -> 东方财富 -> 新浪 -> akshare。snap 可复用已取快照，少打一次接口。"""
    code = _code(cfg.get("symbol"))
    ref = snap if isinstance(snap, dict) and snap.get("price") else fetch_snapshot(cfg)
    for fn in (lambda: _min_tencent(_jget("https://web.ifzq.gtimg.cn/appstock/app/minute/query",
                                           params={"code": code}, timeout=5), code),
               lambda: _min_em(cfg),
               lambda: _min_sina(_jget("https://quotes.sina.cn/cn/api/openapi.php/CN_MinlineService.getMinlineData",
                                       params={"symbol": code}, timeout=5)),
               lambda: _min_ak(cfg)):
        try:
            rows = fn()
            if len(rows) >= 10:
                return _with_vwap(rows, ref)
        except Exception as e:
            LOG.warning("分时源异常：%s", e)
    return {"rows": [], "vwap": None, "source": None}


def _day_em(cfg, limit):
    """东方财富日K，带成交额（可精算昨日均价 = 额 / 量）。"""
    js = _jget("https://push2his.eastmoney.com/api/qt/stock/kline/get",
               params={"secid": _em_secid(_code(cfg.get("symbol"))), "klt": "101", "fqt": "1",
                       "lmt": str(limit), "end": "20500101",
                       "fields1": "f1,f2,f3,f4,f5,f6",
                       "fields2": "f51,f52,f53,f54,f55,f56,f57,f58,f59,f60,f61"},
               headers=EM_REF, timeout=6)
    arr = ((js or {}).get("data") or {}).get("klines") or []
    bars = []
    for line in arr:
        p = str(line).split(",")
        if len(p) < 6:
            continue
        bars.append({"date": p[0], "open": safe_float(p[1]), "close": safe_float(p[2]),
                     "high": safe_float(p[3]), "low": safe_float(p[4]),
                     "volume": safe_float(p[5]) * 100,
                     "amount": safe_float(p[6]) if len(p) > 6 else 0.0})
    return bars


def fetch_daily(cfg, limit=260):
    """日K链：腾讯 -> 东方财富 -> akshare。v12.6 默认取 260 根以支撑 250 日历史分位。"""
    code = _code(cfg.get("symbol"))
    try:
        js = _jget("https://web.ifzq.gtimg.cn/appstock/app/fqkline/get",
                   params={"param": "%s,day,,,%d,qfq" % (code, limit)}, timeout=6)
        n = js["data"][code]
        arr = n.get("qfqday") or n.get("day") or []
        bars = [{"date": str(r[0]), "open": safe_float(r[1]), "close": safe_float(r[2]),
                 "high": safe_float(r[3]), "low": safe_float(r[4]),
                 "volume": safe_float(r[5]), "amount": 0.0}
                for r in arr if len(r) >= 6]
        if len(bars) >= 10:
            return bars
    except Exception as e:
        LOG.warning("腾讯日K异常：%s", e)
    try:
        bars = _day_em(cfg, limit)
        if len(bars) >= 10:
            return bars
    except Exception as e:
        LOG.warning("东方财富日K异常：%s", e)
    if ak is not None and pd is not None:
        try:
            df = ak.fund_etf_hist_em(symbol=str(cfg.get("symbol")),
                                     period="daily", adjust="qfq").tail(limit)
            bars = [{"date": str(r.get("日期") or ""), "open": safe_float(r.get("开盘")),
                     "close": safe_float(r.get("收盘")), "high": safe_float(r.get("最高")),
                     "low": safe_float(r.get("最低")), "volume": safe_float(r.get("成交量")),
                     "amount": safe_float(r.get("成交额"))}
                    for _, r in df.iterrows()]
            if len(bars) >= 10:
                return bars
        except Exception as e:
            LOG.warning("akshare 日K异常：%s", e)
    return []


# ══════════════════════════════════════════════════════════════════
# 三、资金流否决器 + 日线方向过滤（数据获取层，判定在 signal_rules）
# ══════════════════════════════════════════════════════════════════
def _em_fundflow_snapshot(cfg):
    """实时主力净流入（f62）。注意：ETF 的 f62 恒为 0，视为无效，继续走其他口径。"""
    js = _jget("https://push2.eastmoney.com/api/qt/stock/get",
               params={"secid": _em_secid(_code(cfg.get("symbol"))),
                       "fields": "f57,f58,f62,f184,f66,f69,f72,f75,f78,f81,f84,f87"},
               headers=EM_DATA_REF, timeout=4)
    v = _num(((js or {}).get("data") or {}).get("f62"))
    if v is None or abs(v) < 1e-9:
        return None, "stock/get f62 无有效值（ETF 通常返回 0）"
    return v, "stock/get.f62"


def _em_fundflow_min(cfg):
    """首选：分时累计主力净流入。实测 ETF 有效，klines 每行
    「时间, 主力净流入, 小单, 中单, 大单, 超大单」，取最后一行即当前累计值。"""
    js = _jget("https://push2.eastmoney.com/api/qt/stock/fflow/kline/get",
               params={"secid": _em_secid(_code(cfg.get("symbol"))), "klt": "1", "lmt": "0",
                       "fields1": "f1,f2,f3,f7",
                       "fields2": "f51,f52,f53,f54,f55,f56,f57,f58,f59,f60,f61,f62,f63"},
               headers=EM_DATA_REF, timeout=4)
    arr = ((js or {}).get("data") or {}).get("klines") or []
    for line in reversed(arr):
        p = str(line).split(",")
        if len(p) >= 2:
            v = _num(p[1])
            if v is not None:
                return v, "fflow/kline.1m"
    return None, "fflow/kline 无有效数据"


def _em_fundflow_details(cfg):
    """三级兜底：逐笔成交明细按主动买卖方向估算大单净额。
    details 每行「时间, 价格, 成交量(手), 笔数, 方向(1=主卖 / 2=主买)」。
    该接口对 ETF 同样有效，用于 push2 资金流接口整体不可用时兜底。"""
    js = _jget("https://push2.eastmoney.com/api/qt/stock/details/get",
               params={"secid": _em_secid(_code(cfg.get("symbol"))),
                       "fields1": "f1,f2,f3,f4", "fields2": "f51,f52,f53,f54,f55",
                       "pos": "-240"},
               headers=EM_DATA_REF, timeout=5)
    arr = ((js or {}).get("data") or {}).get("details") or []
    big = abs(float(cfg.get("fundflow_big_order_amount", 200000.0)))
    net, used = 0.0, 0
    for line in arr:
        p = str(line).split(",")
        if len(p) < 5:
            continue
        price, vol, side = _num(p[1]), _num(p[2]), _num(p[4])
        if price is None or vol is None or side is None or price <= 0 or vol <= 0:
            continue
        amt = price * vol * 100.0
        if amt < big:
            continue
        net += amt if int(side) == 2 else -amt
        used += 1
    if used == 0:
        return None, "details 无大单样本"
    return net, "details.bigorder"


def _em_fundflow_daily(cfg, days=3):
    """近 N 日主力净流入合计（日线资金方向）。"""
    js = _jget("https://push2.eastmoney.com/api/qt/stock/fflow/kline/get",
               params={"secid": _em_secid(_code(cfg.get("symbol"))), "klt": "101",
                       "lmt": str(max(3, days + 1)),
                       "fields1": "f1,f2,f3,f7",
                       "fields2": "f51,f52,f53,f54,f55,f56,f57,f58,f59,f60,f61,f62,f63"},
               headers=EM_DATA_REF, timeout=4)
    arr = ((js or {}).get("data") or {}).get("klines") or []
    series = []
    for line in arr:
        p = str(line).split(",")
        if len(p) >= 2:
            v = _num(p[1])
            if v is not None:
                series.append(v)
    if not series:
        return None, []
    return sum(series[-days:]), series[-days:]


PHASE_LABEL = {"intraday": "连续竞价（9:30-11:30 / 13:00-15:00）",
               "preopen": "盘前（9:30 前）", "lunch": "午间休市（11:30-13:00）",
               "closed": "已收盘（15:00 后）", "offday": "非交易日（周末/节假日）"}


def market_phase(cfg=None, now=None):
    """确认当前是否处于 A 股连续竞价时段，用于区分「接口正常关闭」与「盘中数据盲区」。"""
    now = now or now_cn()
    cfg = cfg if isinstance(cfg, dict) else {}
    try:
        ok, _ = rules.is_trading_day(now)
    except Exception:
        ok = now.weekday() < 5
    m = now.hour * 60 + now.minute
    if not ok:
        return "offday"
    if m >= rules._hhmm(cfg.get("market_close", "15:00")):
        return "closed"
    if m < 9 * 60 + 30:
        return "preopen"
    if 11 * 60 + 30 <= m < 13 * 60:
        return "lunch"
    return "intraday"


def fetch_fundflow(cfg, now=None):
    """东方财富资金流，三级口径：分时累计主力净流入 -> 实时 f62 -> 逐笔大单净额。

    实测 ETF 的 f62 恒为 0（无个股主力资金流字段），因此把 fflow/kline 放首位，
    并把 f62=0 判为无效，避免「拿到 0 就以为资金平衡」导致否决器假放行。
    v12.3：收盘后 / 非交易日拿不到资金流是接口按时段关闭的正常现象，
    明确写入 market_phase / closed，规则层据此不再盲目亮红灯。
    """
    now = now or now_cn()
    phase = market_phase(cfg, now)
    closed = phase != "intraday"
    out = {"available": False, "main_net": None, "main_net_daily": None,
           "daily_series": [], "source": None, "scope": "", "reason": "",
           "market_phase": phase, "phase_label": PHASE_LABEL.get(phase, phase),
           "closed": closed, "updated_at": iso_cn(now)}
    errs = []
    for fn in (_em_fundflow_min, _em_fundflow_snapshot, _em_fundflow_details):
        try:
            v, src = fn(cfg)
            if v is not None:
                out.update({"available": True, "main_net": float(v),
                            "source": "eastmoney/" + src,
                            "scope": "近 240 笔大单净额" if "details" in src else "今日累计主力净流入"})
                break
            errs.append(src)
        except Exception as e:
            errs.append(str(e)[:60])
    try:
        d, series = _em_fundflow_daily(cfg, int(cfg.get("daily_bearish_days", 3) or 3))
        if d is not None:
            out["main_net_daily"], out["daily_series"] = float(d), series
    except Exception as e:
        errs.append("daily:" + str(e)[:60])
    if not out["available"]:
        if closed:
            out["reason"] = ("已确认：%s，东方财富资金流接口按时段正常关闭，"
                             "非盘中数据盲区" % PHASE_LABEL.get(phase, phase))
        else:
            out["reason"] = "；".join([x for x in errs if x][:3]) or "东方财富资金流接口未返回有效数据"
    return out


# ── v12.8 主力资金动态阈值：60 日日均净流出额取代 1.0亿/3.0亿 固定金额 ──
FUND_HIST_KEY = "fund_hist_60"


def fetch_fund_history(cfg, store=None, now=None, force=False):
    """每日一次抓过去 60 个交易日主力净额，取绝对值求「日均净流出额」。

    阈值基数动态化：红灯线 = 日均 × 250%，黄灯线 = 日均 × 150%。
    按天缓存到 Supabase KV，页面每 3 秒重绘 / 后台每轮巡检都不会打爆接口。
    """
    now = now or now_cn()
    today = rules.today_key(now)
    if store is not None and not force:
        try:
            cached = store.get(FUND_HIST_KEY, {}) or {}
        except Exception:
            cached = {}
        if isinstance(cached, dict) and cached.get("date") == today:
            hit = (safe_float(cached.get("avg_abs_outflow"), 0) > 0
                   or time.time() - safe_float(cached.get("at_ts"), 0) < 600)
            if hit:
                return dict(cached)
    days = int(safe_float(cfg.get("fund_hist_days", 60), 60))
    series = []
    try:
        _, series = _em_fundflow_daily(cfg, days)
    except Exception as e:
        LOG.warning("60日资金流历史抓取失败：%s", str(e)[:120])
    vals = [abs(float(v)) for v in series if isinstance(v, (int, float))]
    avg = sum(vals) / len(vals) if vals else 0.0
    payload = {"date": today, "at": iso_cn(now), "at_ts": time.time(),
               "days": days, "samples": len(vals), "avg_abs_outflow": avg,
               "source": "eastmoney/fflow/kline.101", "available": bool(vals)}
    if store is not None:
        try:
            store.set(FUND_HIST_KEY, payload)
        except Exception:
            pass
    return payload


def attach_fund_history(ff, hist, cfg=None):
    """把 60 日动态阈值写进资金流上下文，规则层 / UI 共用同一份数字。"""
    ff = dict(ff) if isinstance(ff, dict) else {}
    hist = hist if isinstance(hist, dict) else {}
    cfg = cfg or {}
    avg = safe_float(hist.get("avg_abs_outflow"), 0)
    red_m = safe_float(cfg.get("fund_hist_red_multiple", 2.5), 2.5)
    yel_m = safe_float(cfg.get("fund_hist_yellow_multiple", 1.5), 1.5)
    ok = avg > 0 and bool(hist.get("available"))
    if not ok:
        # 历史接口抽风：用兜底日均基数（阈值仍按 ×250%/×150% 动态计算，非固定金额）
        avg = abs(safe_float(cfg.get("fund_hist_fallback_avg", 120000000.0), 120000000.0))
        ok = avg > 0
        ff["hist_source"] = "fallback"
    ff["hist_avg_outflow"] = avg if ok else None
    ff["hist_samples"] = int(safe_float(hist.get("samples"), 0))
    ff["hist_days"] = int(safe_float(hist.get("days"), 60))
    ff["hist_available"] = ok
    ff["fund_red_threshold"] = avg * red_m if ok else None
    ff["fund_yellow_threshold"] = avg * yel_m if ok else None
    ff["fund_red_multiple"] = red_m
    ff["fund_yellow_multiple"] = yel_m
    return ff


def _bar_avg(b):
    """昨日均价：优先 成交额/成交量，退化用 (开+高+低+收)/4 典型价。"""
    amt, vol = safe_float(b.get("amount")), safe_float(b.get("volume"))
    if amt > 0 and vol > 0:
        x = amt / vol
        hi, lo = safe_float(b.get("high")) or x, safe_float(b.get("low")) or x
        if lo * 0.5 <= x <= hi * 1.5:
            return x
    vals = [safe_float(b.get(k)) for k in ("open", "high", "low", "close")]
    vals = [v for v in vals if v > 0]
    return sum(vals) / len(vals) if vals else None


# ── v10.2：场景状态缓存（State Caching）────────────────────────────────
# 免费日K接口偶尔只返回不足 23 根，detect_regime() 会直接退回「震荡期」，
# 而页面每 3 秒重绘都会重算场景，于是【上涨期】↔【震荡期】高频横跳。
# 方案：每个交易日第一次抓全日K并算出场景后，把完整结果写入 StateStore
# （Supabase 当日状态 / 本地 JSON）；当天后续刷新一律读缓存、不再重算；
# 日K不足时维持上一次成功场景，绝不降级为默认震荡期。
REGIME_CACHE_KEY = "regime_state"
REGIME_LOCK_UI = "场景判定：已锁定今日状态"


def _plain_regime(cfg):
    """场景自适应未启用时的固定标准逻辑（不缓存、不锁定）。"""
    return {"regime": "shock", "label": "震荡期", "allow_buy": True,
            "take_profit_pct": safe_float(cfg.get("take_profit_pct"), 3.0),
            "exhaustion": {"enabled": False},
            "reason": "场景自适应未启用，按震荡期执行",
            "from_cache": False, "cache_locked": False}


def resolve_regime(cfg, bars, store=None, now=None):
    """带当日状态缓存的场景判定，返回与 detect_regime() 同构的 dict + 缓存标记。

    · 当日已锁定 → 直接返回缓存场景（from_cache=True），不重算、不受本次日K抖动影响
    · 新交易日 / 首次且日K完整（≥ regime_min_bars）→ 计算并写入当日缓存
    · 日K不足 → 沿用上一次成功场景（跨日同样保留），严禁降级为震荡期
    · 首次且无任何历史缓存 + 日K不足 → 仅此一次按标准逻辑执行，标记「未锁定」
    """
    now = now or now_cn()
    store = store or StateStore(cfg)
    today = rules.today_key(now)
    if int(safe_float(cfg.get("regime_enabled"), 1)) != 1:
        return _plain_regime(cfg)
    if int(safe_float(cfg.get("regime_cache_enabled"), 1)) != 1:
        return dict(rules.detect_regime(bars, cfg, now),
                    from_cache=False, cache_locked=False)
    min_bars = max(23, int(safe_float(cfg.get("regime_min_bars"), 23)))
    try:
        c = store.get(REGIME_CACHE_KEY, {}) or {}
    except Exception:
        c = {}
    c = c if isinstance(c, dict) else {}
    saved = c.get("regime") if isinstance(c.get("regime"), dict) else {}
    has_saved = bool(saved.get("regime"))
    same_day = (str(c.get("date") or "") == today)
    try:
        n_bars = len(rules._trading_bars(bars, now))
    except Exception:
        n_bars = len([b for b in (bars or []) if isinstance(b, dict)])
    complete = n_bars >= min_bars

    # 1) 当天已锁定：本次日K无论抓到几根，都直接复用，不再重新判定场景
    if same_day and has_saved:
        r = dict(saved)
        r.update({"from_cache": True, "cache_locked": True,
                  "cache_date": str(c.get("date") or ""),
                  "cache_at": str(c.get("at") or ""),
                  "cache_bars": int(safe_float(c.get("bars_count"), 0)),
                  "bars_used_now": n_bars,
                  "reason": str(saved.get("reason") or "") + " ｜ 🔒 " + REGIME_LOCK_UI})
        return r

    # 2) 新交易日 / 首次：只有日K抓全才计算并锁定当日状态
    if complete:
        r = dict(rules.detect_regime(bars, cfg, now))
        clean = {k: v for k, v in r.items()
                 if not str(k).startswith(("from_cache", "cache_", "bars_used_now",
                                          "data_insufficient"))}
        payload = {"date": today, "at": iso_cn(now), "at_ts": now.timestamp(),
                   "bars_count": n_bars, "min_bars": min_bars, "regime": clean}
        try:
            store.set(REGIME_CACHE_KEY, payload)
        except Exception as e:
            LOG.warning("场景状态落库失败（本轮仍可用）：%s", str(e)[:120])
        r.update({"from_cache": False, "cache_locked": False,
                  "cache_date": today, "cache_at": iso_cn(now),
                  "cache_bars": n_bars, "bars_used_now": n_bars,
                  "cache_written": True})
        return r

    # 3) 日K不足：维持上一次成功场景，绝不降级为默认震荡期
    if has_saved:
        r = dict(saved)
        r.update({"from_cache": True, "cache_locked": True,
                  "cache_date": str(c.get("date") or ""),
                  "cache_at": str(c.get("at") or ""),
                  "cache_bars": int(safe_float(c.get("bars_count"), 0)),
                  "bars_used_now": n_bars, "data_insufficient": True,
                  "reason": (str(saved.get("reason") or "") +
                             " ｜ ⚠️ 本次仅取到 %d 根已收盘日K（需 ≥%d 根），"
                             "维持上一次成功场景，不降级为震荡期；待日K抓全后自动更新"
                             % (n_bars, min_bars))})
        return r

    # 4) 首次部署且日K始终抓不全：无历史可沿用，明确标记「未锁定」
    r = dict(rules.detect_regime(bars, cfg, now))
    r.update({"from_cache": False, "cache_locked": False,
              "data_insufficient": True, "bars_used_now": n_bars,
              "cache_date": "", "cache_at": "", "cache_bars": 0,
              "reason": (str(r.get("reason") or "") +
                         " ｜ ⚠️ 首次运行且已收盘日K仅 %d 根（需 ≥%d 根），"
                         "暂无历史场景可沿用，抓全后即刻锁定" % (n_bars, min_bars))})
    return r


# ══════════════════════════════════════════════════════════════════
# v12.6 基于历史分位的位置感知（Location Awareness）
#   取过去 250 个交易日的收盘价，算「低于当前价的收盘价占比」= 当前历史分位。
#   数据不足 250 根 → available=False，规则层按中位区处理并显示「数据不足，按中位处理」。
# ══════════════════════════════════════════════════════════════════
LOC_WINDOW_DAYS = 250


def price_percentile(bars, price, cfg=None, window=None):
    """当前价在过去 N 个交易日收盘价序列中的百分位（纯计算、不联网）。"""
    cfg = cfg if isinstance(cfg, dict) else {}
    w = max(2, int(safe_float(window or cfg.get("location_window_days", LOC_WINDOW_DAYS),
                              LOC_WINDOW_DAYS)))
    closes = []
    for b in (bars or []):
        if isinstance(b, dict):
            c = safe_float(b.get("close"))
            if c > 0:
                closes.append(c)
    closes = closes[-w:]
    price = safe_float(price)
    if price <= 0 or len(closes) < w:
        return {"available": False, "pct": None, "zone": "mid", "label": "中位",
                "note": rules.LOC_NO_DATA_NOTE, "bars": len(closes), "window": w,
                "below": 0, "high": False, "low": False, "price": price}
    below = sum(1 for c in closes if c < price)
    pct = round(below * 100.0 / len(closes), 1)
    hi = float(safe_float(cfg.get("location_high_pct", rules.LOC_HIGH_PCT), rules.LOC_HIGH_PCT))
    lo = float(safe_float(cfg.get("location_low_pct", rules.LOC_LOW_PCT), rules.LOC_LOW_PCT))
    zone = "high" if pct >= hi else "low" if pct <= lo else "mid"
    return {"available": True, "pct": pct, "zone": zone,
            "label": {"high": "高位", "mid": "中位", "low": "低位"}[zone],
            "note": "", "bars": len(closes), "window": w, "below": below,
            "high": zone == "high", "low": zone == "low", "price": price}


def apply_location_to_plan(plan, loc, cfg=None):
    """把位置感知裁决落到仓位精算结果（UI 与微信推送共用同一份减半/限仓结果）。"""
    out = dict(plan or {})
    loc = loc if isinstance(loc, dict) else {}
    factor = safe_float(loc.get("amount_factor"), 1.0)
    if not out.get("valid") or factor >= 1.0 or factor <= 0:
        return out
    price, amt = safe_float(out.get("price")), safe_float(out.get("suggest_amount"))
    if price <= 0 or amt <= 0:
        return out
    na = round(amt * factor, 2)
    qty = int(math.floor(na / (price * 100))) * 100
    out["location_factor"] = factor
    out["location_original_amount"] = amt
    out["suggest_amount"] = na
    out["final_amount"] = na
    out["suggest_qty"] = qty
    out["actual_amount"] = round(qty * price, 2)
    out["actual_max_loss"] = round(qty * (price - safe_float(out.get("abs_stop"))), 2)
    out["valid"] = qty >= 100
    out["silent"] = qty < 100
    if qty < 100:
        out["reason"] = ("位置感知：金额 × %.1f 后 %s 元按整手折算不足 100 份，建议不建仓"
                         % (factor, fmt_money(na)))
    else:
        out["reason"] = (str(out.get("reason") or "") +
                         "；【位置感知】金额 × %.1f = %s 元（折 %s 份）"
                         % (factor, fmt_money(na), format(qty, ",")))
    return out


def build_market_context(cfg, snap=None, bars=None, fundflow=None, vwap=None):
    """组装方向闸门上下文，供 signal_rules.apply_rules 做最终否决。

    v8 资金流否决器（防错杀逼空）：只有「主力净流出额 > fundflow_veto_outflow
    （默认 1.5 亿元）」且「现价跌破当日 VWAP」双条件成立才屏蔽买点/低吸。
    小额流出、或大额流出但价格仍强硬站在 VWAP 上方，一律放行。
    daily_block_long: 现价跌破昨日均价 且 日线资金偏空 → 日线向下，日内不做多
    """
    ff = fundflow if isinstance(fundflow, dict) else fetch_fundflow(cfg)
    price = safe_float((snap or {}).get("price"))
    w = (safe_float(vwap) or _vwap_from_snapshot(snap)
         or safe_float((snap or {}).get("vwap")))
    notes = []
    # ── v8 资金流否决器（1.5 亿 + 破 VWAP 双条件） ──
    veto, veto_reason, below_vwap = False, "", False
    thr = abs(safe_float(cfg.get("fundflow_veto_outflow"), 150000000.0))
    if int(cfg.get("fundflow_veto_enabled", 1)) != 1:
        notes.append("资金流否决器：已按配置关闭")
    elif not ff.get("available"):
        policy = str(cfg.get("fundflow_on_unavailable") or "pass").lower()
        veto = (policy == "veto")
        veto_reason = "资金流接口不可用，按配置 %s" % ("强制静默" if veto else "放行")
        notes.append("资金流不可用（%s）→ %s" %
                     (str(ff.get("reason") or "接口无数据")[:60],
                      "买点/低吸强制静默" if veto else "按配置放行并标注"))
    else:
        fc = rules.fundflow_veto_check(ff.get("main_net"), price, w, cfg)
        veto, veto_reason, below_vwap = fc["veto"], fc["reason"], fc["below_vwap"]
        notes.append("主力净流入 %s 元（口径 %s / %s；否决线 流出 > %s 元 且 破 VWAP %.4f）→ %s" %
                     (fmt_money(safe_float(ff.get("main_net")), 0),
                      str(ff.get("source") or "eastmoney"),
                      str(ff.get("scope") or "今日累计"), fmt_money(thr, 0), w,
                      "双条件成立，否决买点/低吸" if veto else "买点放行（%s）" % fc["reason"]))
    # ── 日线方向 ──
    bars = bars if isinstance(bars, list) else []
    today_str = rules.today_key()
    prev_bar = None
    for b in reversed(bars):
        if isinstance(b, dict) and not str(b.get("date") or "").startswith(today_str):
            prev_bar = b
            break
    if prev_bar is None and len(bars) >= 2 and isinstance(bars[-2], dict):
        prev_bar = bars[-2]
    prev_avg = _bar_avg(prev_bar) if prev_bar else None
    below = bool(price > 0 and prev_avg and price < prev_avg)
    fund_bear, proxy = None, False
    if ff.get("main_net_daily") is not None:
        fund_bear = safe_float(ff.get("main_net_daily")) < 0
    if fund_bear is None and prev_bar:
        fund_bear = safe_float(prev_bar.get("close")) < safe_float(prev_bar.get("open"))
        proxy = True
    daily_down = bool(below and fund_bear)
    enabled = int(cfg.get("daily_filter_enabled", 1)) == 1
    mode = str(cfg.get("daily_filter_mode") or "block").lower()
    block_long = bool(enabled and daily_down and mode == "block")
    downweight = bool(enabled and daily_down and mode == "downweight")
    if prev_avg:
        notes.append("日线：昨均价 %.4f，现价 %.4f（%s）；日线资金%s%s → %s" %
                     (prev_avg, price, "跌破" if below else "未跌破",
                      "偏空" if fund_bear else "偏多",
                      "（以昨K阴线代理）" if proxy else "",
                      "日内不做多" if daily_down else "方向未向下"))
    else:
        notes.append("日线：昨日均价不可得，方向过滤跳过（不额外否决）")
    # ── v12.6 位置感知：250 日历史分位 + 当日涨跌幅（供低位博弈豁免） ──
    loc = price_percentile(bars, price, cfg)
    loc["day_pct"] = safe_float((snap or {}).get("pct"))
    return {
        "location": loc,
        "fundflow": ff, "fundflow_veto": veto,
        "fundflow_veto_reason": veto_reason,
        "fundflow_veto_threshold": thr,
        "fundflow_below_vwap": below_vwap, "vwap": w,
        "prev_bar_date": str((prev_bar or {}).get("date") or ""),
        "prev_avg": round(prev_avg, 4) if prev_avg else None,
        "below_prev_vwap": below, "daily_fund_bearish": fund_bear,
        "daily_down": daily_down, "daily_block_long": block_long,
        "daily_downweight": downweight, "daily_filter_mode": mode,
        "block_close": int(cfg.get("daily_filter_block_close", 0)) == 1,
        "notes": notes, "updated_at": iso_cn(),
    }


GAP_KEY_PREFIX = "gap:"


def build_gap_plan(cfg, snap, bars=None, store=None, now=None):
    """9:25 集合竞价后确定当日跳空战术；当天只算一次并落库。

    全自动后台应对：不弹 UI 警告、不需要人工确认，仅把战术传给规则层，
    并在当天所有微信推送末尾附带【跳空应对】说明。
    """
    now = now or now_cn()
    key = GAP_KEY_PREFIX + rules.today_key(now)
    cached = store.get(key) if store is not None else None
    if isinstance(cached, dict) and cached.get("date") == rules.today_key(now):
        return cached
    g = rules.gap_plan(snap, cfg, bars=bars, now=now)
    g["decided_at"] = iso_cn(now)
    if store is not None:
        try:
            store.set(key, g)
        except Exception as e:
            LOG.warning("跳空战术落库失败（本轮仍生效）：%s", e)
    return g


def render_degrade(info):
    body = ["### ⚠️ ETF监控告警：主数据源降级（%s）" % iso_cn(), "",
            "**腾讯直连请求失败或超时，已自动切换至备用数据源「%s」，监控继续运行。**"
            % esc_plain(str(info.get("active") or "")), "",
            "标的：`%s`" % esc_plain(str(info.get("symbol") or "")), "",
            "失败详情：", ""]
    for x in (info.get("failed") or [])[:4]:
        body.append("- `%s`" % esc_plain(str(x)[:160]))
    body += ["", "> 优先级链：腾讯直连（主） → 东方财富（备） → akshare（兜底）。",
             "> 该告警 30 分钟内最多 1 条；主源恢复后自动回归，请人工留意行情源质量。"]
    title = rules.TITLE_PREFIX["error"] + "数据源降级（%s）" % iso_cn()
    return title, "\n".join(body)


def esc_plain(v):
    return str(v).replace("`", "'").replace("\n", " ")[:200]


SOURCE_DEGRADED_LOG_KEY = "source_degraded_log"


def _push_source_alert(cfg, store, info):
    """v12.7：主数据源降级不再占用微信额度，只落库供 UI / 日志展示。

    保留函数名与返回值语义（True 表示「已推送」，现在恒为 False），
    便于旧调用点与测试桩兼容；降级文案 render_degrade() 仍供 UI 复用。
    """
    if not info.get("active"):
        return False
    try:
        store.set(SOURCE_DEGRADED_LOG_KEY,
                  {"at": iso_cn(), "active": info.get("active"),
                   "failed": [esc_plain(str(x)[:160]) for x in (info.get("failed") or [])[:4]],
                   "note": "仅 UI/日志展示，已取消微信推送（v12.7 极端精简）"})
    except Exception:
        pass
    return False


# ══════════════════════════════════════════════════════════════════
# 四、辅助信息（后台仍计算：微信文案用，前端 05 面板已隐藏）
# ══════════════════════════════════════════════════════════════════
# ══════════════════════════════════════════════════════════════════
# 四-A / 外围行情底层（v12.1 datasource 层重写）
#   · 只走新浪 / 腾讯原生行情接口，抛弃 akshare 聚合接口
#   · 实测代码校准（2026-12-11 北京时间盘中）：
#       日经225 现货   b_NKY / znb_NKY     57564.56  -3.76%
#       KOSPI  现货    b_KOSPI / znb_KOSPI 5064.32  -5.36%
#       纳指期指       hf_NQ（纳斯达克指数期货，昨结算在 [7]）
#       费半现货指数   gb_$sox / gb_sox（费交所半导体股指数）
#       英伟达夜盘     gb_nvda / 腾讯 usNVDA
#     int_nikkei 返回的是过时口径（44946.64 / -0.90%），gb_kospi 无数据；
#     gb_soxx 是「半导体板块 ETF」—— 严禁当作指数或期货使用。
#   · Sanity Check：空 / 0 / |涨跌幅|>15% / 格式不符 / 价量不自洽 → 获取失败
#   · 新浪失败或自检未通过 → 自动切腾讯接口重试；全失败 → failed 静默降级
#   · 旧 _gb_pct 曾把 [22]（实为价格 124.4400）当盘后涨跌幅复合，
#     会算出 +112% 这类极端错误值，本次一并废弃。
# ══════════════════════════════════════════════════════════════════
OV_SINA_URL = "https://hq.sinajs.cn/list="
OV_TENCENT_URL = "https://qt.gtimg.cn/q="
# v12.3 防封 IP：外围请求必须带完整浏览器头（UA / Accept / Accept-Language / Referer）。
# 云端被新浪屏蔽或命中缓存时，用随机 rn 参数 + 二次重试绕开；仍失败才走腾讯。
OV_SINA_HEADERS = {
    "User-Agent": OV_BROWSER_UA, "Accept": "*/*",
    "Accept-Language": "zh-CN,zh;q=0.9,en;q=0.8",
    "Referer": "https://finance.sina.com.cn/",
}
OV_TENCENT_HEADERS = {
    "User-Agent": OV_BROWSER_UA, "Accept": "*/*",
    "Accept-Language": "zh-CN,zh;q=0.9,en;q=0.8",
    "Referer": "https://gu.qq.com/",
}
OV_MAX_ABS_PCT = 15.0
# 抓到 ETF / 杠杆 / 反向等衍生品一律拒绝，绝不冒充现货指数涨跌幅
OV_FORBIDDEN_WORDS = ("ETF", "etf", "基金", "做多", "做空", "倍做", "反向", "杠杆", "ADR")
# 指标 -> 新浪代码候选 / 解析类型 / 腾讯代码候选 / 名称校验关键词
OV_INDEX_SPECS = {
    "nikkei_pct": {"label": "日经225", "sina": ["b_NKY", "znb_NKY"], "kind": "idx",
                   "tencent": ["jpN225"], "name": ("日经",)},
    "kospi_pct": {"label": "韩国KOSPI", "sina": ["b_KOSPI", "znb_KOSPI"], "kind": "idx",
                  "tencent": ["krKOSPI"], "name": ("KOSPI", "韩国", "首尔")},
    "nq_pct": {"label": "纳指期指", "sina": ["hf_NQ"], "kind": "hf",
               "tencent": [], "name": ("纳斯达克",)},
    "sox_pct": {"label": "隔夜SOX", "sina": ["gb_$sox", "gb_sox"], "kind": "gb",
                "tencent": [], "name": ("半导体",)},
    "sox_fut_pct": {"label": "费半期指", "sina": [], "tencent": [], "kind": "gb",
                    "name": ("半导体",)},
    "ndx_pct": {"label": "纳斯达克100", "sina": ["gb_$ndx"], "kind": "gb",
                "tencent": [], "name": ("纳斯达克",)},
    "nvda_pct": {"label": "英伟达", "sina": ["gb_nvda"], "kind": "gb",
                 "tencent": ["usNVDA"], "name": ("英伟达",)},
}


def ov_sanity_pct(v):
    """涨跌幅合理性自检：返回 (ok, pct, why)。空/0/>15%/格式不符一律判获取失败。"""
    if v is None or v == "":
        return False, None, "涨跌幅为空"
    try:
        x = float(v)
    except Exception:
        return False, None, "涨跌幅格式不符"
    if x != x or abs(x) < 1e-9:
        return False, None, "涨跌幅为 0"
    if abs(x) > OV_MAX_ABS_PCT:
        return False, None, "涨跌幅绝对值 > %.0f%%（极端异常）" % OV_MAX_ABS_PCT
    return True, round(x, 3), ""


def _ov_consistent(price, chg, pct):
    """价 / 涨跌额 / 涨跌幅三者自洽校验（防抓错标的或字段错位）。"""
    base = price - chg
    if price <= 0 or base <= 0:
        return False
    implied = chg / base * 100.0
    return abs(implied - pct) <= 0.15


def _ov_name_ok(name, keys):
    n = str(name or "")
    if any(w in n for w in OV_FORBIDDEN_WORDS):
        return False
    return (not keys) or any(k in n for k in keys)


def _ovf(x, default=0.0):
    """昨收等可选字段可能是 '--' / 空串，安全转 float，绝不因此判整条数据失败。"""
    try:
        return float(x)
    except (ValueError, TypeError):
        return default


def _ov_close_pct(price, prev_close, chg=0.0):
    """由「最后一笔成交价 / 昨收」推算收盘涨跌幅。

    非交易时段新浪常把涨跌幅字段清零或留空，但现价与昨收仍在；
    此时用 (price/prev_close-1)*100 得到真实的最后一笔收盘涨跌幅。
    只信任明确的昨收字段（gb_[26] / b_[9] / 腾讯[4]）：chg 若与 pct 不自洽，
    绝不用它反推昨收，避免把字段错乱的数据算成看似合理的错误数值。
    """
    if price and price > 0 and prev_close and prev_close > 0:
        return (price / prev_close - 1) * 100.0
    return None


def _ov_parse_sina(f, kind, keys, with_meta=False):
    """解析新浪原生字段 → (pct|None, why[, via_close])。

    with_meta=True 时返回三元组，第三位表示是否由「最后一笔收盘价」推算而来
    （供 ov_collect 标记 status=last_close）。默认仍返回二元组，兼容旧调用。
    """
    def _ret(v, w, via=False):
        return (v, w, via) if with_meta else (v, w)
    if not isinstance(f, (list, tuple)) or len(f) < 4:
        return _ret(None, "返回格式不符（字段不足）")
    name = str(f[0] or "")
    # hf_ 外盘期货的 [0] 是现价（数字），标的名称在末尾字段，留到 hf 分支单独校验
    if kind != "hf" and not _ov_name_ok(name, keys):
        return _ret(None, "标的类型不符或为 ETF/衍生品（%s）" % name[:24])
    try:
        prev_close, via_close = 0.0, False
        if kind == "idx":       # b_ / znb_：名称,现价,涨跌额,涨跌幅,...,昨收[9],...
            price, chg, pct = float(f[1]), float(f[2]), float(f[3])
            prev_close = _ovf(f[9]) if len(f) > 9 else 0.0
        elif kind == "gb":      # gb_：名称,现价,涨跌幅,时间,涨跌额,...,昨收[26],...
            if len(f) < 5:
                return _ret(None, "美股/指数 gb_ 字段不足")
            price, pct, chg = float(f[1]), float(f[2]), float(f[4])
            prev_close = _ovf(f[26]) if len(f) > 26 else 0.0
        elif kind == "hf":      # hf_：现价,,买,卖,高,低,时间,昨结算,今开,...,名称
            if len(f) < 9:
                return _ret(None, "外盘期货字段不足")
            cur, prev = float(f[0]), float(f[7])
            if cur <= 0 or prev <= 0:
                return _ret(None, "期货现价/昨结算无效")
            tail = " ".join(str(x) for x in f[10:])
            if "期货" not in tail:
                return _ret(None, "非期货标的（名称校验未通过）")
            if keys and not any(k in tail for k in keys):
                return _ret(None, "期货标的名称不符（%s）" % tail[:24])
            if any(w in tail for w in OV_FORBIDDEN_WORDS):
                return _ret(None, "抓到衍生品替代，拒绝采用")
            ok, val, why = ov_sanity_pct((cur / prev - 1) * 100.0)
            return _ret(val if ok else None, "" if ok else why)
        else:
            return _ret(None, "未知解析类型")
        # 涨跌幅字段可信（非空/非0/与价量自洽）才直接用；
        # 否则用「现价 vs 昨收」推算最后一笔收盘涨跌幅（非交易时段兜底）。
        ok_pct, _, _ = ov_sanity_pct(pct)
        if not (ok_pct and _ov_consistent(price, chg, pct)):
            pct = _ov_close_pct(price, prev_close, chg)
            if pct is None:
                return _ret(None, "涨跌幅字段与价量不自洽，且无昨收可推算最后一笔收盘价")
            via_close = True
        ok, val, why = ov_sanity_pct(pct)
        if not ok:
            return _ret(None, why)
        return _ret(val, "", via_close)
    except (ValueError, TypeError, IndexError) as e:
        return _ret(None, "返回格式不符（%s）" % str(e)[:40])


def _ov_parse_tencent(f, keys, with_meta=False):
    """解析腾讯 qt.gtimg.cn 字段（~ 分隔）→ (pct|None, why[, via_close])。"""
    def _ret(v, w, via=False):
        return (v, w, via) if with_meta else (v, w)
    if not isinstance(f, (list, tuple)) or len(f) < 33:
        return _ret(None, "腾讯返回格式不符")
    if not _ov_name_ok(f[1], keys):
        return _ret(None, "腾讯标的类型不符或为 ETF/衍生品（%s）" % str(f[1])[:24])
    try:
        price, prev_close, chg, pct = float(f[3]), _ovf(f[4]), float(f[31]), float(f[32])
        via_close = False
        ok_pct, _, _ = ov_sanity_pct(pct)
        if not (ok_pct and _ov_consistent(price, chg, pct)):
            pct = _ov_close_pct(price, prev_close, chg)
            if pct is None:
                return _ret(None, "腾讯涨跌幅字段与价量不自洽，且无昨收可推算最后一笔收盘价")
            via_close = True
        ok, val, why = ov_sanity_pct(pct)
        return _ret(val if ok else None, "" if ok else why, via_close and ok)
    except (ValueError, TypeError, IndexError) as e:
        return _ret(None, "腾讯返回格式不符（%s）" % str(e)[:40])


def _sina_quote(symbols):
    """新浪批量外围行情（gbk）→ {symbol: [字段...]}；接口异常返回 {}。

    v12.3：浏览器头 + rn 随机参数 + 二次重试，降低云端 IP 被风控 / 命中空缓存的概率。
    """
    if not symbols:
        return {}
    for attempt in range(2):
        try:
            txt = _get(OV_SINA_URL + ",".join(symbols), headers=OV_SINA_HEADERS,
                       params={"rn": str(random.randint(10 ** 7, 10 ** 8))},
                       encoding="gbk", timeout=6) or ""
            out = {}
            for line in txt.splitlines():
                m = re.search(r'var\s+hq_str_([^=]+)="([^"]*)"', line)
                if m and m.group(2).strip():
                    out[m.group(1).strip()] = m.group(2).split(",")
            if out or attempt:
                return out
        except Exception as e:
            LOG.warning("新浪外围行情异常(第%d次)：%s", attempt + 1, str(e)[:120])
    return {}


def _ov_tencent_quote(codes):
    """腾讯批量行情（gbk）→ {code: [字段...]}；接口异常或无对应标的返回 {}。"""
    if not codes:
        return {}
    for attempt in range(2):
        try:
            txt = _get(OV_TENCENT_URL + ",".join(codes), headers=OV_TENCENT_HEADERS,
                       params={"rn": str(random.randint(10 ** 7, 10 ** 8))},
                       encoding="gbk", timeout=6) or ""
            out = {}
            for line in txt.splitlines():
                m = re.search(r'v_([^=]+)="([^"]*)"', line)
                if m and m.group(2).strip() and "none_match" not in m.group(2):
                    out[m.group(1).strip()] = m.group(2).split("~")
            if out or attempt:
                return out
        except Exception as e:
            LOG.warning("腾讯外围行情异常(第%d次)：%s", attempt + 1, str(e)[:120])
    return {}


def ov_collect(keys, fallback=None):
    """按 OV_INDEX_SPECS 取数：新浪优先 → 自检不过自动切腾讯 → 最后收盘价兜底 → failed。

    返回 (pcts, status, sources, reasons)：
      status=ok         实时/最新有效
      status=last_close 由「最后一笔收盘价」推算或沿用上轮成功收盘价（非错误缓存，正常显示数值）
      status=failed     所有源都拿不到，UI 才显示「获取失败」
    fallback 为上一轮成功快照 {key: pct}，仅在实时源全失败时启用，确保非交易时段 /
    云端 IP 被封时尽量仍有真实的收盘涨跌幅可用。
    """
    keys = [k for k in keys if k in OV_INDEX_SPECS]
    fallback = fallback if isinstance(fallback, dict) else {}
    sina_syms = sorted({s for k in keys for s in OV_INDEX_SPECS[k]["sina"]})
    tq = _sina_quote(sina_syms)
    pcts, status, sources, reasons = {}, {}, {}, {}
    pending = []
    for k in keys:
        sp = OV_INDEX_SPECS[k]
        why = []
        got = False
        for sym in sp["sina"]:
            v, w, via = _ov_parse_sina(tq.get(sym), sp["kind"], sp["name"], with_meta=True)
            if v is not None:
                pcts[k] = v
                status[k] = "last_close" if via else "ok"
                sources[k] = ("close:" if via else "") + "sina:" + sym
                reasons[k] = "由最后一笔收盘价推算（涨跌幅字段清零/休市）" if via else ""
                got = True
                break
            why.append("%s %s" % (sym, w))
        if not got:
            pcts[k], status[k], sources[k], reasons[k] = None, "pending", "", "；".join(why) or "新浪无原生代码"
            pending.append(k)
    tcodes = sorted({c for k in pending for c in OV_INDEX_SPECS[k]["tencent"]})
    if tcodes:
        tq2 = _ov_tencent_quote(tcodes)
        for k in pending:
            sp = OV_INDEX_SPECS[k]
            why = [reasons[k]]
            got = False
            for code in sp["tencent"]:
                v, w, via = _ov_parse_tencent(tq2.get(code), sp["name"], with_meta=True)
                if v is not None:
                    pcts[k] = v
                    status[k] = "last_close" if via else "ok"
                    sources[k] = ("close:" if via else "") + "tencent:" + code
                    reasons[k] = "腾讯兜底/最后一笔收盘价" if via else "腾讯兜底成功"
                    got = True
                    break
                why.append("%s %s" % (code, w))
            if not got:
                reasons[k] = "；".join(x for x in why if x)[:220]
    # ── v12.3 最后一层：实时与兜底源全失败时，沿用「最后一笔成功收盘价」 ──
    # 这是带明确收盘口径的真实数值，不是冒充当前行情的错误缓存；UI 会标注来源。
    for k in pending:
        if status[k] in ("pending", "failed"):
            fv = fallback.get(k)
            if isinstance(fv, (int, float)) and fv == fv:
                ok, val, _ = ov_sanity_pct(fv)
                if ok:
                    pcts[k], status[k] = val, "last_close"
                    sources[k] = "close:last_snapshot"
                    reasons[k] = "实时/兜底源均不可用，采用最后一笔成功收盘价（非错误缓存）"
                    continue
            status[k], pcts[k] = "failed", None
    return pcts, status, sources, reasons


# ── 兼容旧调用（_sox / fetch_aux），内部统一走新的自检链路 ──
def _gb_pct(f):
    v, _ = _ov_parse_sina(f, "gb", ())
    return v


def _hf_pct(f):
    v, _ = _ov_parse_sina(f, "hf", ("纳斯达克",))
    return v


def _index_pct(f):
    v, _ = _ov_parse_sina(f, "idx", ())
    return v


def _sox(cfg):
    """隔夜 SOX 常规收盘涨跌幅：新浪 gb_$sox → akshare 新版日线兜底。

    注：akshare 1.20.45 起 index_us_stock_sina 已更名 index_us_daily_sina。
    """
    sym = str(cfg.get("sox_symbol") or "gb_$sox").strip()
    q = _sina_quote([sym, "gb_sox"])
    v = _gb_pct(q.get(sym) or q.get("gb_sox"))
    if v is not None:
        return v
    if ak is not None:
        for name in ("index_us_daily_sina", "index_us_stock_sina"):
            fn = getattr(ak, name, None)
            if fn is None:
                continue
            try:
                rows = _df_rows(fn(symbol=".SOX"), 5)
                a = safe_float(rows[-1].get("close")) if rows else 0.0
                b = safe_float(rows[-2].get("close")) if len(rows) >= 2 else 0.0
                if a and b:
                    return round((a / b - 1) * 100, 3)
            except Exception:
                pass
    return None


def _news(cfg):
    kws = [x.strip() for x in str(cfg.get("news_keywords") or "").split(",") if x.strip()]
    items = []
    try:
        js = _jget("https://np-listapi.eastmoney.com/comm/web/getFastNewsList",
                   params={"client": "web", "biz": "web_724", "fastColumn": "102",
                           "sortEnd": "", "pageSize": "30", "req_trace": "1"}, timeout=5)
        for n in (js.get("data") or {}).get("fastNewsList") or []:
            t = str(n.get("title") or n.get("summary") or "").strip()
            if t:
                items.append({"title": t, "time": str(n.get("showTime") or "")[-8:-3]})
    except Exception as e:
        LOG.warning("新闻接口异常：%s", e)
    if kws:
        hit = [n for n in items if any(k in n["title"] for k in kws)]
        if hit:
            items = hit + [n for n in items if n not in hit]
    return (items[:5] or [{"title": "资讯接口暂不可用，请人工看盘", "time": ""}])


def fetch_aux(cfg):
    try:
        return {"sox_change": _sox(cfg), "news": _news(cfg), "updated_at": iso_cn(), "stale": False}
    except Exception as e:
        LOG.warning("辅助信息异常：%s", e)
        return {"sox_change": None, "news": [], "updated_at": iso_cn(), "stale": True}


# ══════════════════════════════════════════════════════════════════
# 四-B、宏观与新闻风控（v6）
#   akshare 财经快讯 / 新闻联播 → 大模型情绪评分（-1 ~ +1） → 双刹车
#   利空刹车：评分 < -0.8 → 当天强制静默全部买入信号 + 微信提醒
#   市场异常刹车：当日跌幅超过 5% → 同样强制静默全部买入信号
#   盘前扫描：每日 08:30 抓隔夜新闻，生成「宏观情绪日报」推微信
#   情绪结果缓存于 StateStore（默认 30 分钟），避免每轮巡检重复调用大模型
# ══════════════════════════════════════════════════════════════════
SENTIMENT_KEY = "news_sentiment"
MACRO_DAILY_KEY = "macro_daily"
MACRO_BRAKE_TYPE = "macro_brake"
MACRO_DAILY_TYPE = "macro_daily"
LLM_DEFAULT_URL = "https://api.deepseek.com/v1/chat/completions"
MACRO_KEYWORDS = ("美联储", "加息", "降息", "关税", "出口管制", "制裁", "A股", "美股", "汇率",
                  "通胀", "PMI", "GDP", "芯片", "半导体", "人工智能", "算力", "英伟达")

SENTIMENT_SYSTEM = (
    "你是 A 股半导体设备 ETF 的宏观与新闻情绪分析师。只依据给定的新闻标题与摘要，"
    "判断它们对半导体/半导体设备板块未来 1-3 个交易日的情绪影响。"
    "输出严格 JSON：{\"score\": -1到1之间的小数, \"reason\": \"不超过60字的中文理由\"}。"
    "-1=极度利空（重大制裁/出口管制/断供/崩盘），-0.8=重大利空，0=中性，"
    "+0.8=显著利好，+1=极度利好。不要输出 JSON 以外的任何内容。")
NEG_WORDS = {"制裁": 2.0, "禁令": 2.0, "出口管制": 2.5, "实体清单": 2.5, "断供": 2.5,
             "封锁": 2.0, "加征关税": 2.0, "反倾销": 1.5, "限制出口": 2.0, "利空": 2.0,
             "暴跌": 2.0, "跳水": 1.8, "大跌": 1.5, "衰退": 2.0, "亏损": 1.5,
             "下调": 1.5, "下滑": 1.2, "疲软": 1.2, "减产": 1.2, "调查": 1.2,
             "限制": 1.0, "风险": 0.8, "暂停": 1.0, "<｜hy_place▁holder▁no▁813｜>": 1.5}
POS_WORDS = {"突破": 1.8, "创新高": 1.8, "超预期": 1.8, "大涨": 1.8, "利好": 2.0,
             "国产替代": 1.8, "扩产": 1.5, "涨价": 1.5, "补贴": 1.5, "扶持": 1.5,
             "减税": 1.5, "回暖": 1.5, "投产": 1.2, "订单": 1.2, "中标": 1.2,
             "增长": 1.2, "放量": 1.0, "复苏": 1.5}


# ══════════════════════════════════════════════════════════════════
# 四-C、外围联动风控（v10 全天候动态，取代死板隔夜判定）
#   隔夜底色：每日一次抓 SOX 常规收盘涨跌幅；
#   盘中实时：日经225 / KOSPI / 纳指期指 NQ / 费半期指(以 SOXX ETF 代理)
#             / 英伟达 NVDA，60 秒缓存，逐项独立容错。
#   原则：任一指标取不到 → None 并跳过该项判定，绝不因缺数据误触发防守。
# ══════════════════════════════════════════════════════════════════
OVERSEAS_KEY = "overseas_market"
OVERSEAS_HIGH_KEY = "overseas_high_lock"
OVERSEAS_HIGH_TYPE = "overseas_high_notice"
# v12.5 全天动态风控状态 + 带时间戳的状态切换日志（Supabase KV / 本地 JSON）
MACRO_LIGHT_KEY = "macro_light_state"
MACRO_LIGHT_LOG_MAX = 40


OV_CORE_KEYS = ("nikkei_pct", "kospi_pct", "nq_pct", "nvda_pct", "ndx_pct")


def fetch_overseas_night(cfg, now=None, fallback=None):
    """隔夜 SOX 常规收盘涨跌幅：新浪原生 gb_$sox / gb_sox（费交所半导体股指数）。

    已废弃 akshare 聚合接口与 SOXX ETF 代理；自检不过 → 腾讯重试 →
    最后一笔收盘价兜底 → failed（sox_pct=None）。
    """
    now = now or now_cn()
    pcts, status, sources, reasons = ov_collect(["sox_pct"], fallback=fallback)
    sox = pcts.get("sox_pct")
    return {"sox_pct": sox,
            "sox_source": sources.get("sox_pct") or "unavailable",
            "sox_at": iso_cn(now),
            "status": status.get("sox_pct", "failed"),
            "reason": reasons.get("sox_pct", ""),
            "date": rules.today_key(now), "at": iso_cn(now), "at_ts": now.timestamp(),
            "available": sox is not None}


def fetch_overseas_live(cfg, now=None, fallback=None):
    """盘中实时外围水温：现货指数 + 真实期货/个股代码，逐项 Sanity Check。

    日经225=b_NKY/znb_NKY、KOSPI=b_KOSPI/znb_KOSPI、纳指期指=hf_NQ、
    英伟达=gb_nvda（腾讯 usNVDA 兜底）。非交易时段用最后一笔收盘价，
    真的一项都拿不到才 failed；费半期指无真实免费原生源，标 unsupported 静默降级。
    """
    now = now or now_cn()
    pcts, status, sources, reasons = ov_collect(list(OV_CORE_KEYS), fallback=fallback)
    live = {k: pcts.get(k) for k in OV_CORE_KEYS}
    live.update({
        "sox_fut_pct": None,          # 无真实费半期指免费源，不用 ETF 冒充
        "hynix_pct": None,            # 日韩核心半导体个股无稳定免费源
        "tokyo_electron_pct": None,
        "fetch_status": dict(status),
        "sources": dict(sources),
        "reasons": dict(reasons),
        "at": iso_cn(now), "at_ts": now.timestamp(),
    })
    live["sources"]["sox_fut_pct"] = "unsupported:无费半期指原生免费源"
    live["fetch_status"]["sox_fut_pct"] = "unsupported"
    live["sources"]["hynix_pct"] = "KOSPI代理(个股源不可用)"
    live["available"] = any(live[k] is not None for k in
                            ("nikkei_pct", "kospi_pct", "nq_pct", "nvda_pct"))
    return live


def fetch_overseas(cfg, store=None, now=None, force=False, force_night=False):
    """带 StateStore 缓存的外围快照：隔夜按天刷一次，盘中实时按 TTL 刷。

    云端休眠导致 08:30 cron 漏跑时，当日首轮巡检会自动补抓（need_night）。
    """
    now = now or now_cn()
    store = store or StateStore(cfg)
    ttl = max(15, int(safe_float(cfg.get("overseas_live_ttl_seconds"), 60)))
    try:
        c = store.get(OVERSEAS_KEY, {}) or {}
    except Exception:
        c = {}
    c = c if isinstance(c, dict) else {}
    night = c.get("night") if isinstance(c.get("night"), dict) else {}
    live = c.get("live") if isinstance(c.get("live"), dict) else {}
    # v12.3：跨轮保存「最后一笔成功收盘价」，供非交易时段 / 云端被封时兜底
    last_close = c.get("last_close") if isinstance(c.get("last_close"), dict) else {}
    today = rules.today_key(now)
    need_night = bool(force or force_night or night.get("date") != today
                      or (night.get("sox_pct") is None and
                          now.timestamp() - safe_float(night.get("at_ts")) > 300))
    m = now.hour * 60 + now.minute
    in_live_window = (rules._hhmm(cfg.get("overseas_market_open", "09:30")) <= m <=
                       rules._hhmm(cfg.get("overseas_intraday_end", "14:50")))
    # v12.3：非交易时段不再「完全跳过」外围抓取，否则盘后 live 为空会被判 failed
    # 并触发数据盲区红灯。窗口外改为低频抓「最后一笔收盘价」（TTL 放大到 600 秒），
    # 既拿到真实收盘涨跌幅，又不会随页面每 3 秒重绘反复打接口。
    live_ttl = ttl if in_live_window else max(ttl, 600)
    need_live = bool(force or (now.timestamp() - safe_float(live.get("at_ts")) > live_ttl))
    if need_night:
        try:
            night = fetch_overseas_night(cfg, now, fallback=last_close)
        except Exception as e:
            LOG.warning("隔夜 SOX 抓取异常：%s", str(e)[:120])
            # 绝不复用旧缓存 / 错误数值
            night = {"sox_pct": None, "sox_source": "unavailable", "status": "failed",
                     "reason": "抓取异常", "date": today, "at": iso_cn(now),
                     "at_ts": now.timestamp(), "available": False}
    if need_live:
        try:
            live = fetch_overseas_live(cfg, now, fallback=last_close)
        except Exception as e:
            LOG.warning("外围实时抓取异常：%s", str(e)[:120])
            live = {k: None for k in OV_CORE_KEYS}
            live.update({"sox_fut_pct": None, "hynix_pct": None,
                         "tokyo_electron_pct": None,
                         "fetch_status": {k: "failed" for k in OV_CORE_KEYS},
                         "sources": {}, "reasons": {}, "at": iso_cn(now),
                         "at_ts": now.timestamp(), "available": False})
    # ── v12.3 最后收盘价兜底：真实源 failed 时沿用最后一笔成功收盘价 ──
    # 明确标注 status=last_close（非错误缓存、非冒充实时），UI 正常显示数值并注明来源；
    # 连收盘价都没有的历史，才保持 failed → 显示「获取失败」。
    lfs0 = live.setdefault("fetch_status", {})
    for k in OV_CORE_KEYS:
        if str(lfs0.get(k) or "failed") == "failed":
            fv = last_close.get(k)
            if isinstance(fv, (int, float)) and fv == fv:
                live[k] = fv
                lfs0[k] = "last_close"
                live.setdefault("sources", {})[k] = "close:last_snapshot"
                live.setdefault("reasons", {})[k] = "实时源不可用，采用最后一笔成功收盘价（非错误缓存）"
    if str(night.get("status") or "failed") == "failed":
        fv = last_close.get("sox_pct")
        if isinstance(fv, (int, float)) and fv == fv:
            night["sox_pct"] = fv
            night["status"] = "last_close"
            night["sox_source"] = "close:last_snapshot"
            night["available"] = True
    # 刷新成功收盘价池（只记录本轮真实有效的数值）
    for k in OV_CORE_KEYS:
        v = live.get(k)
        if isinstance(v, (int, float)) and v == v:
            last_close[k] = v
    sv = night.get("sox_pct")
    if isinstance(sv, (int, float)) and sv == sv:
        last_close["sox_pct"] = sv
    if any(live.get(k) is not None for k in ("nikkei_pct", "kospi_pct", "nq_pct", "nvda_pct")):
        live["available"] = True
    # 统一 fetch_status：UI 灰字与规则层防守共用，failed 项不允许显示旧值
    fetch_status = {}
    lfs = live.get("fetch_status") if isinstance(live.get("fetch_status"), dict) else {}
    for k in OV_CORE_KEYS:
        fetch_status[k] = str(lfs.get(k) or "failed")
    fetch_status["sox_pct"] = str(night.get("status") or "failed")
    fetch_status["sox_fut_pct"] = str(lfs.get("sox_fut_pct") or "unsupported")
    out = {"enabled": int(safe_float(cfg.get("overseas_enabled"), 1)) == 1,
           "night": night, "live": live, "date": today,
           "fetch_status": fetch_status,
           "last_close": dict(last_close), "last_close_at": iso_cn(now),
           "at": iso_cn(now), "at_ts": now.timestamp(),
           "note": ("浏览器头伪装 + rn 重试：新浪 hq.sinajs.cn（b_NKY/b_KOSPI/hf_NQ/"
                    "gb_$sox/gb_nvda）→ 腾讯 qt.gtimg.cn 兜底；空/0/>15%/格式不符一律判失败；"
                    "非交易时段用「现价 vs 昨收」推算最后一笔收盘价，全源失败才显示获取失败。")}
    if need_night or need_live:
        try:
            store.set(OVERSEAS_KEY, out)
        except Exception as e:
            LOG.warning("外围快照落库失败（本轮仍可用）：%s", str(e)[:120])
    return out


def overseas_volume_shrink(cfg, snap, bars, minutes, now=None):
    """今日量能 / 20 日均量（按交易时间进度折算），判定「极度缩量」。

    腾讯日K用「手」、快照用「股」，单位不一致时自动做 100 倍归一；
    仍异常则退化为分时 5min/前30min 等效口径并标注 proxy。
    数据不足时保守判定为「未极度缩量」（不放行）。
    """
    now = now or now_cn()
    n = max(3, int(safe_float(cfg.get("overseas_vol_ma_period"), 20)))
    thr = safe_float(cfg.get("overseas_degrade_vol_ratio"), 0.4)
    vols = [safe_float(b.get("volume")) for b in (bars or []) if isinstance(b, dict)]
    vols = [v for v in vols if v > 0]
    ma = sum(vols[-n:]) / len(vols[-n:]) if len(vols) >= max(3, n // 2) else None
    today_vol = safe_float((snap or {}).get("volume"))
    rows = (minutes or {}).get("rows") or []
    cvols = [safe_float(r.get("volume")) for r in rows if isinstance(r, dict)]
    cvols = [v for v in cvols if v > 0]
    if len(cvols) >= 3 and cvols[-1] > cvols[0] * 1.5 and all(
            cvols[i] >= cvols[i - 1] - 1e-6 for i in range(1, len(cvols))):
        cvols = [cvols[0]] + [max(0.0, cvols[i] - cvols[i - 1])
                              for i in range(1, len(cvols))]
    if today_vol <= 0 and cvols:
        today_vol = sum(cvols)
    m = now.hour * 60 + now.minute
    if m <= 690:
        elapsed = max(0, min(120, m - 570))
    elif m < 780:
        elapsed = 120
    else:
        elapsed = 120 + max(0, min(120, m - 780))
    progress = max(0.08, min(1.0, elapsed / 240.0))
    ratio, proxy = None, False
    if ma and ma > 0 and today_vol > 0:
        raw = (today_vol / progress) / ma
        for cand in (raw, raw / 100.0, raw * 100.0):
            if 0.01 <= cand <= 20:
                ratio, proxy = cand, False
                break
    if ratio is None and len(cvols) >= 35:
        a = sum(cvols[:30]) / 30.0
        if a > 0:
            ratio, proxy = (sum(cvols[-5:]) / 5.0) / a, True
    shrink = bool(ratio is not None and ratio < thr)
    reason = ("今日量能/20日均量 = %.2f（%s，阈值 %.2f）→ %s"
              % (ratio, "分时等效口径" if proxy else "按时间进度折算", thr,
                 "极度地量成立" if shrink else "未达极度地量")) if ratio is not None else \
             "量能数据不足，保守判定为未达极度地量（不放行）"
    return {"ratio": round(ratio, 4) if ratio is not None else None,
            "threshold": thr, "shrink": shrink, "shrink_40": shrink,
            "shrink_50": bool(ratio is not None and ratio < 0.5), "proxy": proxy,
            "ma20": round(ma, 0) if ma else None, "today_vol": today_vol,
            "progress": round(progress, 3), "reason": reason}


def apply_overseas_high(cfg, store, ov, now, guard=None):
    """v12.5 高危状态「全天动态刷新」：每轮按本轮最新外围数据重算，绝不死锁。

    OVERSEAS_HIGH_KEY 现在只承担两件事：
      ① 当日「真实跌幅红灯」微信纯事实通知去重（当天最多推一次）；
      ② 数据全盲区时保守沿用上一轮红灯（防瞎眼交易），数据恢复即刻重判。
    红灯判定改用与时间窗口解耦的 overseas_consensus()（极值 + 共振），
    不再使用带 10:00-14:50 窗口的 overseas_tier() 的 high 作为锁定依据。
    """
    now = now or now_cn()
    ov = dict(ov or {})
    today = rules.today_key(now)
    try:
        prev = store.get(OVERSEAS_HIGH_KEY, {}) or {}
    except Exception:
        prev = {}
    prev = prev if isinstance(prev, dict) else {}
    triggered = bool(prev.get("date") == today and prev.get("triggered"))
    fstat = ov.get("fetch_status") if isinstance(ov.get("fetch_status"), dict) else {}
    if not fstat:
        live0 = ov.get("live") if isinstance(ov.get("live"), dict) else {}
        fstat = live0.get("fetch_status") if isinstance(live0.get("fetch_status"), dict) else {}
    cons = rules.overseas_consensus(ov, cfg, fstat=fstat, locked=False, now=now)
    # 只有「本轮有有效数据且真实跌幅触发红灯」才算当天首次触发，避免盲区误推送
    red_now = bool(cons["red"] and cons["data_ok"] and
                   any(("极值触发" in str(h) or "共振下跌" in str(h)) for h in cons["red_hits"]))
    fired = bool(red_now and not triggered)
    tier = rules.overseas_tier(ov, cfg, now=now, locked=False)  # 兼容字段 / 微信正文，不参与锁定
    payload = {"date": today, "triggered": bool(triggered or red_now),
               "level": cons["level"], "at": iso_cn(now),
               "reasons": cons["hits"], "reason": cons["reason"]}
    try:
        store.set(OVERSEAS_HIGH_KEY, payload)
    except Exception as e:
        LOG.warning("外围高危状态落库失败（本轮仍可用）：%s", str(e)[:120])
    # 语义已变：True 仅代表「当天曾触发过红灯」，规则层只在数据全盲区时沿用，不是当日死锁
    ov["high_locked"] = bool(payload["triggered"])
    ov["overseas_level"] = cons["level"]
    ov["overseas_reasons"] = cons["hits"]
    return ov, {"fired": fired, "locked": ov["high_locked"], "tier": tier,
                "consensus": cons}


def sync_macro_light(cfg, store, traffic, prev=None, now=None):
    """v12.5 全天实时动态刷新：对比上一轮与「本轮」卡片1 灯态，切换即写时间戳日志。

    只在状态变化 / 首次 / 跨天时写库，页面每 3 秒重绘也不会反复打 Supabase；
    日志按天分组（跨天自动清空），最多保留 MACRO_LIGHT_LOG_MAX 行。
    纯状态同步，不产生任何「记住旧红灯」的锁定：裁决由 traffic_lights() 每轮重算。
    """
    now = now or now_cn()
    today = rules.today_key(now)
    tr = traffic if isinstance(traffic, dict) else {}
    card1 = tr.get("card1") if isinstance(tr.get("card1"), dict) else {}
    cur = str(card1.get("level") or rules.LIGHT_GREEN)
    if cur not in rules.LIGHT_RANK:
        cur = rules.LIGHT_GREEN
    cons = tr.get("overseas_consensus") if isinstance(tr.get("overseas_consensus"), dict) else {}
    # v15：状态切换日志与卡片1 同源，优先取 v13_macro 的「最终触发原因」，
    # 避免卡片标题说新闻超时、底部状态切换日志却写「外围风险恶化」。
    _m13 = tr.get("v13_macro") if isinstance(tr.get("v13_macro"), dict) else {}
    reason = str((_m13.get("final_cause") if _m13 else "")
                 or card1.get("reason") or cons.get("reason") or "")
    if prev is None:
        try:
            prev = store.get(MACRO_LIGHT_KEY, {}) or {}
        except Exception:
            prev = {}
    prev = prev if isinstance(prev, dict) else {}
    same_day = bool(prev.get("date") == today)
    prev_level = str(prev.get("level") or "") if same_day else ""
    log = [str(x) for x in (prev.get("log") or []) if isinstance(x, str)] if same_day else []
    line = rules.light_transition_text(prev_level, cur, now=now, reason=reason) if prev_level else ""
    changed = bool(line)
    if changed:
        log.append(line)
    log = log[-MACRO_LIGHT_LOG_MAX:]
    need_write = bool(changed or not same_day or not prev)
    if need_write:
        payload = {"date": today, "level": cur, "at": iso_cn(now),
                   "reason": reason, "log": log}
        try:
            store.set(MACRO_LIGHT_KEY, payload)
        except Exception as e:
            LOG.warning("风控状态日志落库失败（本轮仍可用）：%s", str(e)[:120])
    else:
        payload = dict(prev)
        payload["log"] = log
    return {"changed": changed, "from": prev_level, "to": cur, "line": line,
            "level": cur, "at": iso_cn(now), "log": log, "state": payload}


def render_overseas_high(cfg, ov, tier, now=None):
    """高危通知微信正文（标题严格使用用户指定原文，只陈述事实与影响）。"""
    now = now or now_cn()
    ov = ov if isinstance(ov, dict) else {}
    tier = tier if isinstance(tier, dict) else {}
    night = ov.get("night") if isinstance(ov.get("night"), dict) else {}
    live = ov.get("live") if isinstance(ov.get("live"), dict) else {}
    p = rules.overseas_pct_text
    title = rules.OVERSEAS_HIGH_MSG % p(live.get("nq_pct") or tier.get("nq_pct"))
    L = ["### " + title, "",
         "🕐 触发时刻：%s（分级窗口 %s）" % (iso_cn(now), tier.get("window") or "10:00-14:50"),
         "", "**触发条件**："]
    for i, r in enumerate(tier.get("high_hits") or [], 1):
        L.append("%d. %s" % (i, r))
    if not tier.get("high_hits"):
        L.append("（今日高危已锁定）")
    L += ["", "**外围实时水温**：",
          "- 🌍 隔夜 SOX 收盘：%s" % p(night.get("sox_pct")),
          "- 🇺🇸 纳指期指 %s ｜ 费半期指 %s ｜ 英伟达 %s" %
          (p(live.get("nq_pct")), p(live.get("sox_fut_pct")), p(live.get("nvda_pct"))),
          "- 🇯🇵 日经 %s ｜ 韩国KOSPI %s" %
          (p(live.get("nikkei_pct")), p(live.get("kospi_pct"))),
          "", "🔒 **影响**：当天全部买入信号（波段建仓 / 正T低吸）已暂停；止损与清仓信号不受影响。",
          "", "> 程序信号仅为量化风控提示，非投资建议。"]
    return title, "\n".join(L)


def _df_rows(df, limit=80):
    """把 akshare DataFrame 安全转成 dict 列表（列名以实测 1.20.76 为准）。"""
    if df is None:
        return []
    try:
        if hasattr(df, "head") and hasattr(df, "to_dict"):
            return [dict(r) for r in df.head(limit).to_dict("records")]
    except Exception:
        pass
    try:
        return [dict(r) for r in list(df)[:limit] if isinstance(r, dict)]
    except Exception:
        return []


def _ak_call(name, *args):
    if ak is None:
        return None
    fn = getattr(ak, name, None)
    if fn is None:
        return None
    try:
        return fn(*args)
    except Exception as e:
        LOG.warning("akshare %s 异常：%s", name, str(e)[:120])
        return None


def _news_item(title, summary, when, source):
    t = re.sub(r"\s+", " ", str(title or "").strip())
    s = re.sub(r"\s+", " ", str(summary or "").strip())
    if not t and not s:
        return None
    return {"title": (t or s)[:120], "summary": s[:300], "time": str(when or "")[:19],
            "source": source}


_NEWS_MICRO_PAT = re.compile(
    r"(?<!\d)(?:60|68|00|30|83|87|43|92)\d{4}(?!\d)|[（(]\s*\d{6}\s*[)）]")
_MICRO_WORDS = ("涨停", "跌停", "龙虎榜", "游资", "个股", "股价", "盘中异动", "换手率",
                "连板", "打板", "机构席位", "振幅", "龙虎榜数据")
_CLICKBAIT = ("重磅", "突发", "震惊", "惊天", "炸了", "沸腾", "狂飙", "血洗", "史诗级",
              "惊人", "罕见", "刷屏", "十倍", "翻倍", "暴涨", "疯涨", "崩了", "要变天", "紧急")


def _news_focus_score(it, focus, cfg):
    """新闻分层：2=半导体设备/晶圆厂/国产替代/出口管制等板块核心 / 1=一般宏观 / 0=其他。

    同时标记「单一个股微观异动」与「纯标题党」，避免局部新闻污染情绪评分。
    """
    title = str(it.get("title") or "")
    text = title + " " + str(it.get("summary") or "")
    tier = (2 if any(k in text for k in focus) else
            1 if any(k in text for k in MACRO_KEYWORDS) else 0)
    micro = bool(_NEWS_MICRO_PAT.search(title)) or any(w in title for w in _MICRO_WORDS)
    click = sum(1 for w in _CLICKBAIT if w in title)
    blocked = False
    if int(safe_float(cfg.get("overseas_news_block_micro"), 1)) == 1 and micro and tier < 2:
        blocked = True
    if int(safe_float(cfg.get("overseas_news_block_clickbait"), 1)) == 1 and click >= 2 and tier < 2:
        blocked = True
    return tier, blocked


def fetch_news_ak(cfg, now=None, limit=None):
    """akshare 抓取半导体相关财经新闻 + 新闻联播要点，逐源独立容错。"""
    now = now or now_cn()
    cap = max(3, int(safe_float(cfg.get("news_max_items"), 12)))
    focus = [x.strip() for x in str(cfg.get("news_focus_keywords") or "").split(",") if x.strip()]
    if not focus:
        focus = [x.strip() for x in str(cfg.get("news_keywords") or "").split(",") if x.strip()]
    items, used = [], []

    def take(name, args, title_col, body_col, time_col, source, per=60):
        df = _ak_call(name, *args)
        rows = _df_rows(df, per)
        if not rows:
            return
        used.append(source)
        for r in rows:
            it = _news_item(r.get(title_col), r.get(body_col), r.get(time_col), source)
            if it:
                items.append(it)

    take("stock_news_global_em", (), "标题", "摘要", "发布时间", "东方财富全球财经快讯", 200)
    take("stock_news_cjzc_em", (), "标题", "摘要", "发布时间", "东方财富财经要闻", 120)
    take("stock_news_global_cls", ("全部",), "标题", "内容", "发布时间", "财联社电报", 60)
    take("stock_news_global_ths", (), "标题", "内容", "发布时间", "同花顺快讯", 60)
    take("stock_news_global_sina", (), "", "内容", "时间", "新浪财经快讯", 60)
    # 新闻联播要点：抓当日/前一日文字稿，取标题+正文开头
    d = now.date()
    for back in (1, 0, 2):
        day = (d - dt.timedelta(days=back)).strftime("%Y%m%d")
        df = _ak_call("alternative_news_cctv", day)
        rows = _df_rows(df, 20)
        if not rows:
            continue
        used.append("新闻联播")
        for r in rows:
            it = _news_item(r.get("title"), r.get("content"), r.get("date"), "新闻联播")
            if it:
                items.append(it)
        break
    # ETF/个股相关新闻（可选源）
    take("stock_news_em", (str(cfg.get("symbol") or "159516"),), "新闻标题", "新闻内容",
         "发布时间", "个股新闻", 10)

    # 去重
    seen, uniq = set(), []
    for it in items:
        k = it["title"][:60]
        if k and k not in seen:
            seen.add(k)
            uniq.append(it)
    items = uniq
    # ── 新闻过滤：优先板块核心（半导体设备/晶圆厂/国产替代/出口管制），
    #    过滤单一个股微观异动与纯标题党，避免局部新闻导致情绪误判 ──
    scored, dropped = [], 0
    for idx, it in enumerate(items):
        tier, blocked = _news_focus_score(it, focus, cfg)
        if blocked:
            dropped += 1
            continue
        scored.append((tier, idx, it))
    scored.sort(key=lambda z: (-z[0], z[1]))
    ranked = [z[2] for z in scored] or items
    out = {"items": ranked[:cap], "sources": used, "total": len(items),
           "focus_hits": sum(1 for z in scored if z[0] >= 2),
           "filtered_micro": dropped,
           "cctv": "新闻联播" in used, "akshare": bool(used), "fallback": False,
           "updated_at": iso_cn(now),
           "reason": ("已过滤 %d 条单一个股/标题党新闻，聚焦板块核心" % dropped) if dropped else ""}
    if not used:
        # akshare 全挂：退回原有东财快讯接口，保证链路不断
        out["fallback"] = True
        out["reason"] = "akshare 新闻接口全部不可用，已降级为东财快讯"
        out["items"] = [{"title": str(n.get("title") or ""), "summary": "",
                         "time": str(n.get("time") or ""), "source": "东财快讯(降级)"}
                        for n in (_news(cfg) or [])][:cap]
    elif not out["items"]:
        out["reason"] = "新闻源可连但无有效条目"
    return out


def keyword_sentiment(items):
    """无大模型 Key / 大模型失败时的离线词典降级打分（永不抛异常）。"""
    pos = neg = 0.0
    hits = []
    for it in (items or []):
        if not isinstance(it, dict):
            continue
        txt = str(it.get("title") or "") + " " + str(it.get("summary") or "")
        for w, v in NEG_WORDS.items():
            if w in txt:
                neg += v
                hits.append("-" + w)
        for w, v in POS_WORDS.items():
            if w in txt:
                pos += v
                hits.append("+" + w)
    score = max(-1.0, min(1.0, (pos - neg) / 6.0))
    return {"score": round(score, 3), "engine": "keyword",
            "reason": "关键词词典降级评分：利好词权重 %.1f / 利空词权重 %.1f" % (pos, neg),
            "hits": hits[:12]}


def score_sentiment_llm(cfg, items):
    """OpenAI 兼容 /chat/completions 情绪评分；失败自动降级为关键词词典。"""
    key = str(cfg.get("llm_api_key") or "").strip()
    if not key or not items:
        r = keyword_sentiment(items)
        r["reason"] = ("未配置大模型 Key，已启用关键词词典降级：" + r["reason"]) if not key else "无新闻条目，词典降级"
        return r
    url = str(cfg.get("llm_api_url") or LLM_DEFAULT_URL).strip().rstrip("/")
    model = str(cfg.get("llm_model") or "deepseek-chat").strip()
    lines = []
    for i, it in enumerate(items[:12], 1):
        lines.append("%d. [%s] %s ｜ %s" % (i, it.get("source") or "新闻",
                                            str(it.get("title") or "")[:100],
                                            str(it.get("summary") or "")[:160]))
    body = ("以下是今日抓取的与半导体/半导体设备相关的财经新闻与新闻联播要点，"
            "请给出对半导体设备板块的综合情绪评分：\n\n" + "\n".join(lines))
    try:
        r = requests.post(url,
                          headers={"Authorization": "Bearer " + key,
                                   "Content-Type": "application/json", **UA},
                          json={"model": model, "temperature": 0, "max_tokens": 300,
                                "messages": [{"role": "system", "content": SENTIMENT_SYSTEM},
                                             {"role": "user", "content": body}]},
                          timeout=max(3, int(safe_float(cfg.get("llm_timeout"), 12))))
        r.raise_for_status()
        content = str(((r.json().get("choices") or [{}])[0].get("message") or {}).get("content") or "")
        m = re.search(r"\{[\s\S]*?\}", content)
        obj = json.loads(m.group(0)) if m else {}
        score = safe_float(obj.get("score"), None)
        if score is None:
            n = re.search(r"-?\d+(?:\.\d+)?", content)
            score = safe_float(n.group(0), None) if n else None
        if score is None:
            raise ValueError("大模型返回中无可用评分：" + content[:100])
        return {"score": round(max(-1.0, min(1.0, score)), 3), "engine": "llm/" + model,
                "reason": str(obj.get("reason") or "大模型情绪评分")[:120], "hits": []}
    except Exception as e:
        LOG.warning("大模型情绪评分失败，降级词典：%s", str(e)[:140])
        r = keyword_sentiment(items)
        r["reason"] = "大模型不可用（%s），%s" % (str(e)[:60], r["reason"])
        return r


def fetch_sentiment(cfg, store=None, now=None, force=False):
    """带 StateStore 缓存的情绪扫描；任何异常都不抛，返回 engine=unavailable。"""
    now = now or now_cn()
    store = store or StateStore(cfg)
    gap = max(1, int(safe_float(cfg.get("news_scan_interval_minutes"), 30))) * 60
    ts = now.timestamp()
    if not force:
        try:
            c = store.get(SENTIMENT_KEY, {}) or {}
            if isinstance(c, dict) and c.get("date") == rules.today_key(now) and \
                    ts - safe_float(c.get("at_ts")) < gap and c.get("items") is not None:
                return c
        except Exception:
            pass
    try:
        news = fetch_news_ak(cfg, now)
        sc = score_sentiment_llm(cfg, news["items"])
        sent = {"score": sc["score"], "engine": sc["engine"], "reason": sc["reason"],
                "items": news["items"], "headlines": [x["title"] for x in news["items"][:6]],
                "sources": news["sources"], "news_count": len(news["items"]),
                "cctv": news["cctv"], "fallback": news["fallback"],
                "news_reason": news["reason"], "hits": sc.get("hits", []),
                "at": iso_cn(now), "at_ts": ts, "date": rules.today_key(now)}
        store.set(SENTIMENT_KEY, sent)
        return sent
    except Exception as e:
        LOG.warning("情绪扫描异常：%s", str(e)[:140])
        return {"score": None, "engine": "unavailable", "reason": "情绪扫描异常：" + str(e)[:100],
                "items": [], "headlines": [], "sources": [], "news_count": 0,
                "cctv": False, "fallback": True, "at": iso_cn(now), "at_ts": 0,
                "date": rules.today_key(now)}


def build_macro_risk(cfg, snap, sentiment, now=None, overseas=None):
    """把情绪评分、实时涨跌幅与外围分级快照翻译成规则层可用的刹车开关（不联网）。"""
    now = now or now_cn()
    sent = sentiment if isinstance(sentiment, dict) else {}
    snap = snap if isinstance(snap, dict) else {}
    enabled = bool(cfg.get("macro_enabled", 1))
    score = sent.get("score")
    score = score if isinstance(score, (int, float)) and score == score else None
    thr = float(cfg.get("sentiment_block_threshold", -0.8) or -0.8)
    crash = float(cfg.get("market_crash_pct", -5.0) or -5.0)
    pct = snap.get("pct")
    pct = pct if isinstance(pct, (int, float)) and pct == pct else None
    news_brake = bool(enabled and score is not None and score < thr)
    crash_brake = bool(enabled and pct is not None and pct < crash)
    reasons = []
    if news_brake:
        reasons.append("新闻情绪 %+.2f < 极度利空阈值 %+.2f（%s）" % (score, thr, sent.get("engine") or "未知引擎"))
    if crash_brake:
        reasons.append("当日跌幅 %+.2f%% 超过 %+.1f%% 市场异常线" % (pct, crash))
    out = {"enabled": enabled, "score": score, "engine": sent.get("engine") or "unavailable",
           "threshold": thr, "crash_pct": crash, "pct": pct,
           "news_brake": news_brake, "crash_brake": crash_brake,
           "brake": news_brake or crash_brake, "allow_buy": not (news_brake or crash_brake),
           "reasons": reasons, "reason": " + ".join(reasons) if reasons else "宏观风控未触发",
           "headlines": sent.get("headlines") or [], "news_count": sent.get("news_count") or 0,
           "cctv": bool(sent.get("cctv")), "at": sent.get("at") or "", "date": rules.today_key(now),
           "notes": ["宏观风控：" + x for x in reasons] if reasons else
                    ["宏观风控：情绪 %s（%s），未触发刹车" % (
                        ("%+.2f" % score) if score is not None else "不可用", out_engine(sent))]}
    ov = overseas if isinstance(overseas, dict) else {}
    out["overseas"] = ov
    if ov.get("enabled"):
        n = ov.get("night") if isinstance(ov.get("night"), dict) else {}
        l = ov.get("live") if isinstance(ov.get("live"), dict) else {}
        p = rules.overseas_pct_text
        out["notes"].append(
            "外围分级：%s ｜ 隔夜 SOX %s ｜ 纳指期指 %s ｜ 费半期指 %s ｜ 英伟达 %s ｜ 日经 %s ｜ KOSPI %s%s"
            % (str(ov.get("overseas_level") or "—"), p(n.get("sox_pct")),
               p(l.get("nq_pct")), p(l.get("sox_fut_pct")), p(l.get("nvda_pct")),
               p(l.get("nikkei_pct")), p(l.get("kospi_pct")),
               " ｜ 高危已锁定" if ov.get("high_locked") else ""))
    return out


def out_engine(sent):
    return str((sent or {}).get("engine") or "unavailable")


def macro_brake_message(cfg, risk):
    """双刹车的微信文案；利空刹车严格使用用户指定标题。"""
    risk = risk if isinstance(risk, dict) else {}
    lines = []
    if risk.get("news_brake"):
        lines += ["**⚠️ 监控到重大利空新闻，已暂停买入信号，请人工核查。**", "",
                  "📉 **AI 情绪评分**：%+.2f（阈值 %+.2f，引擎 %s）" %
                  (safe_float(risk.get("score")), safe_float(risk.get("threshold"), -0.8),
                   risk.get("engine") or "—"),
                  "", "📰 **相关新闻要点**："]
        for i, h in enumerate((risk.get("headlines") or [])[:5], 1):
            lines.append("%d. %s" % (i, h))
        if not risk.get("headlines"):
            lines.append("（新闻列表暂不可用）")
    if risk.get("crash_brake"):
        lines += ["", "🚨 **市场异常刹车**：%s 当日跌幅 %+.2f%%，已超过 %+.1f%% 异常线。" %
                  (str(cfg.get("symbol") or "159516"), safe_float(risk.get("pct")),
                   safe_float(risk.get("crash_pct"), -5.0))]
    lines += ["", "🔒 **影响**：当天强制静默全部买入信号（波段买点 / 正T低吸），止损与清仓信号不受影响。",
              "", "> 程序信号仅为量化风控提示，请人工核查新闻真实性后决策。"]
    title = ("⚠️ 监控到重大利空新闻，已暂停买入信号，请人工核查。" if risk.get("news_brake") else
             "⚠️ 市场异常：当日跌幅超 5%，已暂停买入信号")
    return title, "\n".join(lines)


def render_macro_daily(cfg, sentiment, risk, snap=None, now=None):
    """盘前「宏观情绪日报」微信正文。"""
    now = now or now_cn()
    sent = sentiment if isinstance(sentiment, dict) else {}
    risk = risk if isinstance(risk, dict) else {}
    score = sent.get("score")
    stxt = ("%+.2f" % score) if isinstance(score, (int, float)) else "不可用"
    mood = ("极度利空" if isinstance(score, (int, float)) and score <= -0.8 else
            "偏空" if isinstance(score, (int, float)) and score < -0.2 else
            "偏多" if isinstance(score, (int, float)) and score > 0.2 else
            "极度利好" if isinstance(score, (int, float)) and score >= 0.8 else "中性")
    L = ["### 📰 盘前宏观情绪日报（%s）" % iso_cn(now), "",
         "**AI 情绪评分**：%s / 判定：%s / 引擎：%s" % (stxt, mood, sent.get("engine") or "—"),
         "", "**评分依据**：%s" % (sent.get("reason") or "—"),
         "", "**抓取概况**：%d 条 · 来源 %s%s" %
         (int(safe_float(sent.get("news_count"))), "、".join(sent.get("sources") or []) or "—",
          " · 含新闻联播要点" if sent.get("cctv") else ""),
         "", "**隔夜要点**（半导体 / 半导体设备 / 宏观）："]
    heads = sent.get("headlines") or []
    for i, h in enumerate(heads[:6], 1):
        L.append("%d. %s" % (i, h))
    if not heads:
        L.append("（隔夜新闻接口暂不可用，请人工看盘）")
    L += ["", "**风控状态**：%s" %
          ("⛔ 已触发利空/市场异常刹车，今日暂停买入信号" if risk.get("brake") else "✅ 未触发刹车，按场景策略正常执行"),
          "情绪日更：%s ｜ 阈值 %+.2f ｜ 市场异常线 %+.1f%%" %
          (sent.get("at") or "—", safe_float(cfg.get("sentiment_block_threshold"), -0.8),
           safe_float(cfg.get("market_crash_pct"), -5.0)),
          "", "> 每日 %s 开盘前自动推送；仅为程序信号，非投资建议。" % str(cfg.get("macro_scan_clock") or "08:30")]
    return "📰 盘前宏观情绪日报（%s）" % now.strftime("%Y-%m-%d"), "\n".join(L)


def scheduled_push_enabled(cfg=None):
    """v12.9：定时推送总开关的实际读取。config.json 中 4 个开关默认全 false，
    表示盘前日报/早盘播报/宏观情绪/状态同步一律不推送微信（仅 UI 展示）。
    """
    cfg = cfg or {}
    return any(bool(cfg.get(k)) for k in
               ("enable_daily_report", "morning_report", "macro_push", "status_push"))


def _premarket_due(cfg, store, now=None):
    """日报补发判定：处于盘前扫描时间窗内且今日未发过（应对云端休眠导致 cron 漏跑）。"""
    now = now or now_cn()
    if not cfg.get("macro_enabled", 1):
        return False
    a = rules._hhmm(cfg.get("macro_scan_clock", "08:30"))
    win = max(1, int(safe_float(cfg.get("macro_daily_window_minutes"), 90)))
    m = now.hour * 60 + now.minute
    if not (a <= m <= a + win):
        return False
    try:
        last = store.get(MACRO_DAILY_KEY, {}) or {}
        if isinstance(last, dict) and last.get("date") == rules.today_key(now):
            return False
    except Exception:
        pass
    ok, _ = rules.is_trading_day(now)
    return ok


def premarket_scan(cfg=None, store=None, now=None, force=False, check_window=True):
    """盘前宏观扫描：抓隔夜新闻 → 情绪评分 → 生成日报 → 仅落库供 UI 展示。

    v12.7：日报已取消微信推送（白名单外），不占用 Server酱每日 5 条额度。
    """
    cfg = cfg or load_config()
    store = store or StateStore(cfg)
    now = now or now_cn()
    out = {"pushed": False, "reason": "", "score": None, "at": iso_cn(now),
           "scheduled_push": scheduled_push_enabled(cfg)}
    if not cfg.get("macro_enabled", 1):
        out["reason"] = "宏观风控未启用"
        return out
    if check_window and not _premarket_due(cfg, store, now):
        out["reason"] = "不在盘前扫描窗口或今日已发"
        return out
    try:
        sent = fetch_sentiment(cfg, store, now, force=True)
        risk = build_macro_risk(cfg, {"pct": None}, sent, now)
        out["score"] = sent.get("score")
        title, desp = render_macro_daily(cfg, sent, risk, None, now)
        # v12.7：仅落库供 01 看板 / 折叠面板展示，绝不调用 push()
        store.set(MACRO_DAILY_KEY, {"date": rules.today_key(now), "at": iso_cn(now),
                                    "score": sent.get("score"), "engine": sent.get("engine"),
                                    "headlines": sent.get("headlines") or [],
                                    "ui_only": True, "title": title, "desp": desp})
        out["pushed"] = False
        out["ui_only"] = True
        out["reason"] = "盘前宏观情绪日报已生成（仅 UI 展示，已取消微信推送）"
    except Exception as e:
        LOG.warning("盘前宏观扫描异常：%s", str(e)[:140])
        out["reason"] = "扫描异常已兜底：" + str(e)[:100]
    return out


# ══════════════════════════════════════════════════════════════════
# 五、策略评估（候选信号；最终否决在 signal_rules.apply_rules）
# ══════════════════════════════════════════════════════════════════
def _vctx(minutes, snap, cfg):
    rows = (minutes or {}).get("rows") or []
    n1, n2 = int(cfg.get("first_minutes", 30)), int(cfg.get("recent_minutes", 5))
    if len(rows) < n1 + n2:
        return False, "分钟数据不足（需至少 %d 条）" % (n1 + n2), {}
    v = normalize_volumes(rows)
    a = sum(v[:n1]) / n1
    b = sum(v[-n2:]) / n2
    p = [safe_float(r["price"]) for r in rows]
    w = safe_float((minutes or {}).get("vwap")) or _vwap_from_snapshot(snap) or sum(p) / len(p)
    return True, "", {"rows": rows, "vols": v, "vwap": w, "ratio": b / a if a > 0 else 0,
                      "first_avg": a, "recent_avg": b, "first_low": min(p[:n1]),
                      "last_bar": rows[-1].get("time", "")}


def _t_check(snap, ctx, pos, cfg, tc):
    sig, notes, m = [], [], {"enabled": False, "ready": False}
    bq, cost, cash = int(safe_float(pos.get("qty"))), safe_float(pos.get("cost")), safe_float(pos.get("cash"))
    if bq <= 0 or cost <= 0:
        m["silent_reason"] = "未录入可用底仓与成本价"
        notes.append("做T静默：请先录入底仓数量与成本价")
        return sig, m, notes
    m.update({"enabled": True, "base_qty": bq, "cash": round(cash, 2)})
    price, w, ratio = safe_float(snap.get("price")), safe_float(ctx.get("vwap")) or safe_float(snap.get("price")), safe_float(ctx.get("ratio"))
    if price <= 0 or w <= 0:
        m["silent_reason"] = "现价 / VWAP 缺失"
        return sig, m, notes
    dev = (price / w - 1) * 100
    fee, mg, mn = float(cfg.get("t_fee_fixed", 12)), float(cfg.get("t_min_gross_profit", 15)), float(cfg.get("t_min_net_profit", 0))
    phase = (tc or {}).get("phase", "first")
    m.update({"ready": True, "price": round(price, 4), "vwap": round(w, 4),
              "deviation_pct": round(dev, 3), "vol_ratio": round(ratio, 3),
              "fee": fee, "min_gross": mg, "min_net": mn, "t_phase": phase,
              "last_bar": ctx.get("last_bar", "")})
    if phase == "silent":
        m["silent_reason"] = "时间铁律：当前非做T时段"
        return sig, m, notes

    def emit(t, q, gross, desc, fp=None, fq=None):
        net = gross - fee
        m.update({"side": "sell" if t == "t_sell" else "buy", "suggest_qty": int(q),
                  "amount": round(price * int(q), 2), "gross": round(gross, 2),
                  "net": round(net, 2), "trigger_desc": desc, "first_price": fp, "first_qty": fq})
        if gross <= mg or net <= mn:
            m["silent_reason"] = "预估毛差价 %.2f 元 / 扣 %.0f 元手续费后净利 %.2f 元未过门槛（毛需 >%.0f、净需 >%.0f）" % (gross, fee, net, mg, mn)
            notes.append("做T静默：" + m["silent_reason"])
            return
        sig.append({"type": t, "metrics": dict(m), "t_phase": phase})
        notes.append("%s：建议 %d 份，预估净利 %.2f 元" % (rules.SIGNAL_LABELS.get(t, t), int(q), net))

    if phase == "close":
        fp = safe_float((tc or {}).get("first_price"))
        fq = int(safe_float((tc or {}).get("first_qty")))
        act = (tc or {}).get("close_action")
        cd = float(cfg.get("t_close_deviation_pct", 0.3) or 0.3)
        if act not in ("t_sell", "t_buy"):
            m["silent_reason"] = "闭环方向缺失"
            return sig, m, notes
        near = dev <= cd if act == "t_buy" else dev >= -cd
        if not near:
            m["silent_reason"] = "价格未回归 VWAP 附近（偏离 %+.2f%%，阈值 ±%.2f%%）" % (dev, cd)
            notes.append("闭环静默：" + m["silent_reason"])
            return sig, m, notes
        if fp <= 0 or fq < 100:
            m["silent_reason"] = "上午首动作价量未记录，无法计算真实差价"
            return sig, m, notes
        q = min(fq, (bq // 100) * 100) if act == "t_sell" else fq
        if q < 100:
            m["silent_reason"] = "可用底仓不足 1 手（100 份）"
            return sig, m, notes
        gross = ((fp - price) if act == "t_buy" else (price - fp)) * q
        emit(act, q, gross, "上午首动作价 %.4f × %d 份 vs 现价 %.4f 的真实差价" % (fp, q, price), fp, fq)
        return sig, m, notes

    sd, bd = float(cfg.get("t_sell_deviation_pct", 1.5)), float(cfg.get("t_buy_deviation_pct", -1.5))
    sv, bv = float(cfg.get("t_sell_volume_ratio", 1.5)), float(cfg.get("t_buy_volume_ratio", 0.5))
    rv = int(cfg.get("t_require_volume", 1)) == 1
    m["sell_conditions"] = {"偏离≥+%.1f%%" % sd: dev >= sd, "放量>%.1f×" % sv: ratio > sv}
    m["buy_conditions"] = {"深跌≤%.1f%%" % bd: dev <= bd, "缩量<%.0f%%" % (bv * 100): ratio < bv}
    if dev >= sd and (not rv or ratio > sv):
        q = (bq // 100) * 100
        if q < 100:
            m["silent_reason"] = "可用底仓不足 1 手（100 份）"
            notes.append("反T高抛静默：" + m["silent_reason"])
            return sig, m, notes
        emit("t_sell", q, (price - w) * q, "较 VWAP 偏离 %+.2f%%（≥+%.1f%%）且近 5 分钟量比 %.2f（>%.1f×）" % (dev, sd, ratio, sv))
    elif dev <= bd and (not rv or ratio < bv):
        q = int(cash // (price * 100)) * 100 if price > 0 else 0
        if q < 100:
            m["silent_reason"] = "可用资金不足买入 1 手（100 份），禁止推送"
            notes.append("正T低吸静默：" + m["silent_reason"])
            return sig, m, notes
        emit("t_buy", q, (w - price) * q, "较 VWAP 偏离 %+.2f%%（≤%.1f%%）且近 5 分钟量比 %.2f（<%.0f%%）" % (dev, bd, ratio, bv * 100))
    else:
        m["silent_reason"] = "偏离 %+.2f%% / 量比 %.2f 未达首动作触发线" % (dev, ratio)
        notes.append("做T未触发：" + m["silent_reason"])
    return sig, m, notes


def evaluate(snap, minutes, position, cfg, t_context=None, now=None, market_context=None):
    out = {"signals": [], "t_signals": [], "pnl": {}, "buy_metrics": {}, "t_metrics": {}, "notes": []}
    if not snap:
        out["notes"].append("行情快照为空，策略跳过")
        return out
    mc = market_context if isinstance(market_context, dict) else {}
    reg = mc.get("regime") if isinstance(mc.get("regime"), dict) else {}
    pos = position if isinstance(position, dict) else {}
    q, cost, cash = int(safe_float(pos.get("qty"))), safe_float(pos.get("cost")), safe_float(pos.get("cash"))
    price, pct = safe_float(snap.get("price")), safe_float(snap.get("pct"))
    tp = float(safe_float(reg.get("take_profit_pct"), float(cfg.get("take_profit_pct", 3))))
    sl = float(cfg.get("stop_loss_pct", -2))
    pp = (price / cost - 1) * 100 if q > 0 and cost > 0 else None
    out["pnl"] = {"qty": q, "cost": cost, "cash": cash, "price": price, "pct": pct,
                  "pnl": round((price - cost) * q, 2) if q > 0 and cost > 0 else 0,
                  "pnl_pct": round(pp, 3) if pp is not None else None}
    for n in (mc.get("notes") or [])[:2]:
        out["notes"].append("方向闸门：" + str(n))
    ok, why, ctx = _vctx(minutes, snap, cfg)
    if not ok:
        out["notes"].append("量能/VWAP 判定跳过：" + why)
    if pp is not None:
        if pp >= tp:
            out["signals"].append({"type": "take_profit", "metrics": {"pnl_pct": pp}})
            out["notes"].append("浮盈 %+.2f%% 已达止盈线 %+.2f%%" % (pp, tp))
        elif pp <= sl:
            out["signals"].append({"type": "stop_loss", "metrics": {"pnl_pct": pp}})
            out["notes"].append("浮亏 %+.2f%% 已达止损线 %+.2f%%" % (pp, sl))
    if q <= 0:
        bm = {"ready": bool(ok)}
        if ok:
            sh = float(cfg.get("volume_shrink_ratio", 0.5))
            if mc.get("daily_downweight"):
                sh *= 0.6
                out["notes"].append("日线向下（降权）：缩量买点门槛收紧至 %.2f" % sh)
            c1, c2, c3 = price >= ctx["first_low"] * 0.999, ctx["ratio"] <= sh, price < ctx["vwap"]
            relaxed = bool(reg.get("buy_relaxed"))
            if relaxed:
                c1, c3 = True, True
                out["notes"].append("上涨期买入放宽：仅保留「5分钟缩量回踩 + 10:00 后」，不再要求不破前低/价<VWAP")
            n = now or now_cn()
            c4 = n.hour * 60 + n.minute >= rules._hhmm(cfg.get("band_signal_open", "10:00"))
            bm.update({"vwap": round(ctx["vwap"], 4), "first_low": round(ctx["first_low"], 4),
                       "vol_ratio": round(ctx["ratio"], 3), "不破前30分钟低点": c1,
                       "5分钟缩量至50%以下": c2, "现价<VWAP": c3,
                       "上涨期放宽买入条件": relaxed and c2,
                       "regime": reg.get("label") or cfg.get("regime_label") or "震荡期",
                       "direction": "资金流/日线放行" if not (mc.get("fundflow_veto") or mc.get("daily_block_long"))
                       else "方向否决（规则层将拦截）"})
            if c1 and c2 and c3 and c4:
                out["signals"].append({"type": "buy_point", "metrics": bm})
            else:
                out["notes"].append("买点未满足：不破前低=%s 缩量=%s 价<VWAP=%s 10:00后=%s"
                                    % tuple("✓" if x else "✗" for x in (c1, c2, c3, c4)))
        out["buy_metrics"] = bm
    if ok:
        s, m, n = _t_check(snap, ctx, pos, cfg, t_context)
        out["t_signals"], out["t_metrics"] = s, m
        out["notes"] += n
    else:
        out["t_metrics"] = {"enabled": q > 0, "ready": False, "silent_reason": why}
    return out


# ══════════════════════════════════════════════════════════════════
# 五·B、结构止损 + 以损定量仓位精算（v4 → v9 修复极端行情 Bug）
#     1) 支撑基准（v9）：今低 < 昨低 → 昨撑已破，只准用今低，严禁昨低；
#                        今低 >= 昨低 → 今日撑住，用昨低更安全。
#        绝对止损线 = 支撑基准 - N 个最小变动价位（默认 2 × 0.001）
#        最终校验（强制）：绝对止损线 < 现价，否则买点强制静默（禁止接飞刀）
#        ※ 旧口径 max(今低, 昨低) 在单边下跌时会让止损线高于现价，已废弃
#     2) 建议买入金额 = 允许单笔最大亏损 / ((买入价 - 绝对止损线) / 买入价)
#        超过「单笔最大买入限制」或可用资金则按上限提示，并按 100 份整手取整
#     3) 卖出（T+1 才可卖）：破位 10 分钟未收回 / 次日 14:45 时间止损 / 浮亏 -3% 绝对底线
#     状态持久化在 StateStore 的 structure_position 键，休眠重启不丢
# ══════════════════════════════════════════════════════════════════
STRUCTURE_KEY = "structure_position"


def compute_support(snap, bars, cfg, now=None):
    """v9 结构防线：取今日/昨日最低价，计算支撑基准与绝对止损线（纯计算，不联网）。

    修复极端行情 Bug（今日不断创出新低、今低 < 昨低时取 max 会令止损线高于现价）：
      · Today_Low <  Yesterday_Low → 昨日支撑已破、处于单边下跌，
        **只允许 Today_Low 作为支撑基准，严禁使用 Yesterday_Low**。
      · Today_Low >= Yesterday_Low → 今日撑住（今低尚未探到底），
        取 Yesterday_Low 作为支撑基准更安全。
    绝对止损线 = 支撑基准 - structure_stop_ticks × tick_size。
    最终校验（强制）：绝对止损线必须严格 < 当前现价；否则 valid=False，
    上游 run_once 会静默该买点（下跌动能极强、结构已破坏，禁止接飞刀）。
    """
    now = now or now_cn()
    today = rules.today_key(now)
    snap = snap if isinstance(snap, dict) else {}
    bars = [b for b in (bars or []) if isinstance(b, dict) and safe_float(b.get("low")) > 0]
    out = {"valid": False, "date": today, "today_low": None, "prev_low": None,
           "support": None, "abs_stop": None, "tick": 0.001, "ticks": 2, "reason": "",
           "basis": "", "basis_label": "", "yesterday_broken": False,
           "price": None, "final_check": ""}
    today_low = safe_float(snap.get("low"))
    today_bar_low, prev_low = 0.0, 0.0
    for b in bars:
        d, lo = str(b.get("date") or "")[:10], safe_float(b.get("low"))
        if d == today:
            today_bar_low = lo
        elif d < today:
            prev_low = lo
    if today_low <= 0:
        today_low = today_bar_low
    if prev_low <= 0 and len(bars) >= 2:
        prev_low = safe_float(bars[-2].get("low"))
    out["today_low"] = round(today_low, 4) if today_low > 0 else None
    out["prev_low"] = round(prev_low, 4) if prev_low > 0 else None
    if today_low <= 0 or prev_low <= 0:
        out["reason"] = "今日/昨日最低价不可得，结构止损失效，买点强制静默"
        return out
    tick = safe_float(cfg.get("tick_size"), 0.001)
    tick = tick if tick > 0 else 0.001
    ticks = max(0, int(safe_float(cfg.get("structure_stop_ticks"), 2)))

    # ── v9 支撑基准：今低破昨低时严禁使用昨低 ──
    if today_low < prev_low:
        support = today_low
        out["basis"], out["basis_label"] = "today_low", "今低（昨撑已破，单边下跌）"
        out["yesterday_broken"] = True
    else:
        support = prev_low
        out["basis"], out["basis_label"] = "prev_low", "昨低（今日撑住，昨低更安全）"
    abs_stop = round(support - tick * ticks, 4)
    price = safe_float(snap.get("price"))
    out["price"] = round(price, 4) if price > 0 else None
    out.update({"tick": tick, "ticks": ticks,
                "support": round(support, 4), "abs_stop": abs_stop})
    if abs_stop <= 0:
        out["reason"] = "绝对止损线计算异常（≤0），买点强制静默"
        return out

    # ── v9 最终校验（极重要）：绝对止损线必须严格小于现价 ──
    if price <= 0:
        out["final_check"] = "FAIL 现价不可得"
        out["reason"] = "现价不可得，无法完成「绝对止损线 < 现价」最终校验，买点强制静默"
        return out
    # ── v9.1 防动态追跌（Today_Low 盘中实时下移，禁止贴着最低点接飞刀） ──
    chase = chase_guard_check(price, today_low, cfg)
    out["chase"] = chase
    if chase["blocked"]:
        out["final_check"] = "FAIL chase_guard"
        out["reason"] = "%s（%s）" % (CHASE_LOG, chase["reason"])
        return out
    if abs_stop >= price:
        out["final_check"] = "FAIL abs_stop %.4f >= price %.4f" % (abs_stop, price)
        out["reason"] = ("绝对止损线 %.4f ≥ 现价 %.4f，下跌动能极强、结构已破坏，"
                         "买点强制静默（禁止接飞刀）" % (abs_stop, price))
        return out
    out["final_check"] = "PASS abs_stop %.4f < price %.4f" % (abs_stop, price)
    out["valid"] = True
    out["reason"] = ("支撑基准取%s %.4f（今低 %.4f / 昨低 %.4f），减 %d × %.4f → "
                     "绝对止损线 %.4f < 现价 %.4f，最终校验通过"
                     % (out["basis_label"], support, today_low, prev_low,
                        ticks, tick, abs_stop, price))
    return out


def final_stop_check(s, price):
    """v9 最终校验（供 build_structure_plan 在衰竭豁免 override 之后复查）。

    绝对止损线必须严格小于现价；不满足则 valid=False 并写明原因。
    """
    s = s if isinstance(s, dict) else {}
    # 前置校验（如 v9.1 防动态追跌）已判失败时保持原原因，不覆盖成 PASS
    if s.get("valid") is False and str(s.get("final_check") or "").startswith("FAIL"):
        return s
    a, p = safe_float(s.get("abs_stop")), safe_float(price)
    if p <= 0:
        s["valid"] = False
        s["final_check"] = "FAIL 现价不可得"
        s["reason"] = (str(s.get("reason") or "") +
                       "；现价不可得，无法完成最终校验，买点强制静默").lstrip("；")
        return s
    if a <= 0 or a >= p:
        s["valid"] = False
        s["final_check"] = ("FAIL abs_stop %.4f >= price %.4f" % (a, p)) if a > 0 else "FAIL abs_stop ≤ 0"
        why = ("绝对止损线 %.4f ≥ 现价 %.4f，结构已破坏，买点强制静默（禁止接飞刀）" % (a, p)
               if a > 0 else "绝对止损线无效，买点强制静默")
        s["reason"] = (str(s.get("reason") or "") + "；" + why).lstrip("；")
        return s
    s["final_check"] = "PASS abs_stop %.4f < price %.4f" % (a, p)
    return s


CHASE_LOG = "防范单边下跌，现价距今日低点过近，已静默信号"


def chase_guard_check(price, today_low, cfg):
    """v9.1 防动态追跌：现价必须严格站上 Today_Low，且自今低反弹 > chase_bounce_pct%。

    Today_Low 是盘中实时下移的动态值。若现价正处于/刚跌破今日最低点，说明仍在
    单边下坠，必须静默任何买入信号（绝对不准接飞刀）。
    """
    p, lo = safe_float(price), safe_float(today_low)
    thr = safe_float(cfg.get("chase_bounce_pct"), 0.5)
    enabled = int(safe_float(cfg.get("chase_guard_enabled", 1), 1)) == 1
    out = {"enabled": enabled, "blocked": False, "checked": False,
           "price": round(p, 4) if p > 0 else None,
           "today_low": round(lo, 4) if lo > 0 else None,
           "need": 0.0, "bounce_pct": 0.0, "threshold_pct": thr, "reason": ""}
    if not enabled:
        out["reason"] = "防动态追跌已按配置关闭"
        return out
    if p <= 0 or lo <= 0:
        out["blocked"], out["checked"] = True, False
        out["reason"] = "现价或今日最低价不可得，无法完成防追跌校验，保守静默"
        return out
    need = round(lo * (1.0 + thr / 100.0), 4)
    bounce = (p / lo - 1.0) * 100.0
    out.update({"checked": True, "need": need, "bounce_pct": round(bounce, 4)})
    # 整数化到 0.0001 元再比较，避免浮点误差把「正好 0.5%」误判为达标（必须严格 >）
    p_i, lo_i, need_i = (int(round(x * 10000)) for x in (p, lo, need))
    if p_i <= lo_i:
        out["blocked"] = True
        out["reason"] = "现价 %.4f ≤ 今日最低点 %.4f（仍在下坠/刚跌破）" % (p, lo)
    elif p_i <= need_i:
        out["blocked"] = True
        out["reason"] = ("现价 %.4f 距今低 %.4f 仅反弹 %+.3f%%，需 > %.1f%%（即 > %.4f）"
                         % (p, lo, bounce, thr, need))
    else:
        out["reason"] = ("现价 %.4f 距今低 %.4f 反弹 %+.3f%% > %.1f%%，防追跌校验通过"
                         % (p, lo, bounce, thr))
    return out


def position_policy(regime):
    """信号分级 → 基础仓位比例（智能动态仓位分配）。

    底部衰竭反转信号 100% 全仓 / 震荡期缩量买点 50% 半仓 / 上涨期回踩买点 30% 轻仓。
    """
    reg = regime if isinstance(regime, dict) else {}
    ex = reg.get("exhaustion") if isinstance(reg.get("exhaustion"), dict) else {}
    if ex.get("enabled"):
        return {"key": "exhaustion", "ratio": 1.0, "label": "全仓",
                "signal": "底部衰竭反转信号", "regime": reg.get("label") or "下跌期"}
    if reg.get("regime") == "uptrend":
        return {"key": "uptrend", "ratio": 0.3, "label": "轻仓",
                "signal": "上涨期回踩买点", "regime": "上涨期"}
    return {"key": "shock", "ratio": 0.5, "label": "半仓",
            "signal": "震荡期缩量买点", "regime": reg.get("label") or "震荡期"}


def plan_position(cfg, price, abs_stop, pos, regime=None):
    """智能动态仓位分配：理论金额 / 策略限额 / 可用资金 三者取最小。

    理论金额 = 最大可容忍亏损额 / ((现价 - 结构止损价) / 现价)
    策略限额 = 可用资金 × 基础仓位比例（按信号分级）
    最终建议买入金额 = min(理论金额, 策略限额, 可用资金)，< 100 元静默不推送。
    界面不设「单笔买入限额」与「允许亏损额」输入框，风险参数统一读取
    config.json 的 max_loss_per_trade（v8 固定 200 元风险敞口，可用 Secrets/环境变量覆盖）。
    最小买入金额 3000 元的最终裁决在 signal_rules.apply_rules（P0.4-D）。
    """
    pol = position_policy(regime)
    pos = pos if isinstance(pos, dict) else {}
    max_loss = safe_float(cfg.get("max_loss_per_trade"), 200.0)
    cash = safe_float(pos.get("cash"), 0.0)
    out = {"valid": False, "reason": "", "price": round(price, 4), "abs_stop": abs_stop,
           "max_loss": max_loss, "cash": cash,
           "regime": pol["regime"], "signal": pol["signal"], "position_label": pol["label"],
           "base_ratio": pol["ratio"], "strategy_cap": 0.0,
           "risk_pct": 0.0, "raw_amount": 0.0, "cap_amount": 0.0, "capped_by": "",
           "suggest_amount": 0.0, "final_amount": 0.0, "suggest_qty": 0,
           "actual_amount": 0.0, "actual_max_loss": 0.0, "silent": True}
    if price <= 0 or abs_stop <= 0:
        out["reason"] = "现价或结构止损价无效，无法以损定量"
        return out
    risk_pct = (price - abs_stop) / price
    out["risk_pct"] = round(risk_pct, 6)
    if risk_pct <= 0:
        out["reason"] = "结构止损价不低于现价（%.4f ≤ %.4f），风险距离为零，买点强制静默" % (abs_stop, price)
        return out
    if max_loss <= 0:
        out["reason"] = "最大可容忍亏损额未正确设置"
        return out
    theoretical = max_loss / risk_pct
    strategy_cap = cash * pol["ratio"] if cash > 0 else 0.0
    out["raw_amount"] = round(theoretical, 2)
    out["strategy_cap"] = round(strategy_cap, 2)
    out["cap_amount"] = round(min(strategy_cap, cash if cash > 0 else strategy_cap), 2)
    final = min(theoretical, strategy_cap, cash) if cash > 0 else 0.0
    out["suggest_amount"] = round(final, 2)
    out["final_amount"] = round(final, 2)
    if theoretical > final + 0.005:
        if cash > 0 and abs(final - cash) < 0.01 and cash < strategy_cap:
            out["capped_by"] = "可用资金"
        else:
            out["capped_by"] = "策略限额（%s %.0f%%）" % (pol["label"], pol["ratio"] * 100)
    if final < 100.0:
        out["silent"] = True
        out["reason"] = "最终建议金额 %s 元 < 100 元，静默不推送" % fmt_money(final)
        return out
    qty = int(math.floor(final / (price * 100))) * 100
    out["suggest_qty"] = qty
    out["actual_amount"] = round(qty * price, 2)
    out["actual_max_loss"] = round(qty * (price - abs_stop), 2)
    out["silent"] = qty < 100
    out["valid"] = qty >= 100
    if not out["valid"]:
        out["reason"] = "最终金额 %s 元按整手折算不足 100 份，建议不建仓" % fmt_money(final)
    else:
        out["reason"] = ("%s %s（%.0f%%）：理论 %s 元 / 策略限额 %s 元 / 可用资金 %s 元 → 取最小 %s 元%s，折 %s 份"
                         % (pol["regime"], pol["signal"], pol["ratio"] * 100,
                            fmt_money(theoretical), fmt_money(strategy_cap), fmt_money(cash),
                            fmt_money(final), ("（受%s约束）" % out["capped_by"]) if out["capped_by"] else "",
                            format(qty, ",")))
    return out


def build_structure_plan(snap, bars, cfg, pos, now=None, regime=None):
    """给 app 展示与 run_once 推送共用的结构计划快照。

    v5：衰竭豁免成立时，止损位强制设为最近 3 天最低点，并据此重算买入金额。
    """
    reg = regime if isinstance(regime, dict) else {}
    s = compute_support(snap, bars, cfg, now)
    ex = reg.get("exhaustion") if isinstance(reg.get("exhaustion"), dict) else {}
    override = safe_float(ex.get("stop_override")) if ex.get("enabled") else 0.0
    if s["valid"] and override > 0:
        s["original_support"] = s["support"]
        s["original_abs_stop"] = s["abs_stop"]
        s["support"] = round(override, 4)
        s["abs_stop"] = round(override, 4)
        s["stop_override"] = True
        s["reason"] += "；【底部衰竭反转信号】止损位强制设为 3 天最低点 %.4f，已据此重算买入金额" % override
    price = safe_float((snap or {}).get("price"))
    # v9：衰竭豁免 override 可能抬高止损线，统一做一次「止损线 < 现价」最终校验
    s = final_stop_check(s, price)
    p = (plan_position(cfg, price, s.get("abs_stop") or 0, pos, reg) if s["valid"]
         else plan_position(cfg, price, 0, pos, reg))
    return {"enabled": bool(cfg.get("structure_enabled", 1)), "support": s, "plan": p,
            "regime": reg, "policy": p and {"label": p["position_label"], "ratio": p["base_ratio"],
                                            "signal": p["signal"], "regime": p["regime"]},
            "title_tag": ex.get("title_tag") or "",
            "exhaustion_reason": ex.get("reason") or ""}


def open_structure(cfg, snap, bars, pos, now, sp):
    """买点推送成功后建立结构持仓档案，并立刻冻结那一刻的支撑基准与止损线。

    v9.1：Today_Low 盘中会实时下移，防线必须在建仓瞬间冻结并写入 StateStore
    （Supabase 的 structure_position 记录）。后续所有结构止损判断只与 frozen_*
    字段对比，严禁再用实时刷新的 Today_Low；只有清仓后开启新一轮才重新冻结。
    """
    s, p = sp["support"], sp["plan"]
    frozen_support, frozen_abs_stop = s.get("support"), s.get("abs_stop")
    return {"active": True, "closed": False, "buy_date": rules.today_key(now),
            "opened_at": iso_cn(now), "buy_price": p["price"],
            "today_low": s.get("today_low"), "prev_low": s.get("prev_low"),
            "support": frozen_support, "abs_stop": frozen_abs_stop,
            # ── v9.1 冻结防线（建仓瞬间快照，后续永不随行情刷新） ──
            "frozen": True, "frozen_at": iso_cn(now), "frozen_price": p["price"],
            "frozen_basis": s.get("basis"), "frozen_basis_label": s.get("basis_label"),
            "frozen_today_low": s.get("today_low"), "frozen_prev_low": s.get("prev_low"),
            "frozen_support": frozen_support, "frozen_abs_stop": frozen_abs_stop,
            "frozen_tick": s.get("tick"), "frozen_ticks": s.get("ticks"),
            "frozen_final_check": s.get("final_check"),
            "tick": s.get("tick"), "ticks": s.get("ticks"),
            "suggest_amount": p.get("suggest_amount"), "suggest_qty": p.get("suggest_qty"),
            "actual_amount": p.get("actual_amount"), "actual_max_loss": p.get("actual_max_loss"),
            "max_loss": p.get("max_loss"), "position_label": p.get("position_label"),
            "base_ratio": p.get("base_ratio"), "strategy_cap": p.get("strategy_cap"),
            "stop_override": bool(s.get("stop_override")),
            "regime": sp.get("regime", {}).get("regime") if isinstance(sp.get("regime"), dict) else "shock",
            "break_since": None, "time_stop_done": False,
            "close_reason": None, "closed_at": None}


def _parse_cn(s, default=None):
    try:
        return dt.datetime.strptime(str(s)[:19], "%Y-%m-%d %H:%M:%S").replace(tzinfo=CN_TZ)
    except Exception:
        return default


def step_structure(struct, cfg, snap, bars, pos, now=None, regime=None):
    """结构持仓状态机：返回 (新状态, 卖出信号列表, 备注)。纯函数，不读写存储。

    优先级：绝对底线(-3%) > 结构破位(确认 N 分钟；下跌期 N=0 立即报警) > 时间止损(次日 14:45)。
    T+1 冻结：建仓当日不产生任何卖出信号。
    """
    now = now or now_cn()
    today = rules.today_key(now)
    st = dict(struct) if isinstance(struct, dict) else {}
    sigs, notes = [], []
    if not cfg.get("structure_enabled", 1):
        return st, sigs, ["结构止损模型未启用"]
    if not st.get("active") or st.get("closed"):
        return st, sigs, notes
    buy_date = str(st.get("buy_date") or "")
    if not buy_date:
        return st, sigs, ["结构持仓缺 buy_date，跳过卖出判定"]
    price = safe_float((snap or {}).get("price"))
    cost = safe_float((pos or {}).get("cost")) or safe_float(st.get("buy_price"))
    pp = (price / cost - 1) * 100 if price > 0 and cost > 0 else None
    # ── v9.1 防线冻结：只读建仓瞬间落库的 frozen_* 值，严禁用实时 Today_Low 重算 ──
    # 旧档案（v9.1 前建仓）无 frozen 字段时回退到档案内的 abs_stop/support，
    # 它们同样是建仓时写入的静态快照，不是实时行情。除非清仓开启新一轮，否则永不改变。
    frozen = bool(st.get("frozen"))
    abs_stop = ((safe_float(st.get("frozen_abs_stop")) if frozen else 0.0)
                or safe_float(st.get("abs_stop")))
    support = ((safe_float(st.get("frozen_support")) if frozen else 0.0)
               or safe_float(st.get("support")))
    if frozen and abs_stop > 0:
        notes.append("防线已冻结（%s）：止损线 %.4f 不随实时今低变化"
                     % (str(st.get("frozen_at") or "建仓时"), abs_stop))
    if today <= buy_date:
        notes.append("T+1 冻结：%s 买入的份额今日不可卖出，结构卖出信号静默" % buy_date)
        return st, sigs, notes
    base_metrics = {"pnl_pct": pp, "support": support, "abs_stop": abs_stop,
                    "buy_price": st.get("buy_price"), "buy_date": buy_date,
                    "price": price}
    def _close(reason):
        st["closed"] = True
        st["close_reason"] = reason
        st["closed_at"] = iso_cn(now)

    # ① 绝对底线（防跳空，最高优先，无需 10 分钟确认）
    absp = float(cfg.get("absolute_stop_pct", -3.0) or -3.0)
    if pp is not None and pp <= absp:
        notes.append("浮亏 %s 已达绝对底线 %s，强制清仓" % (fmt_pct(pp), fmt_pct(absp)))
        sigs.append({"type": "absolute_stop", "metrics": dict(base_metrics, abs_line_pct=absp)})
        _close("absolute_stop")
        return st, sigs, notes

    # ② 结构破位：跌破绝对止损线且 N 分钟未收回（下跌期 N=0，立即报警）
    reg = regime if isinstance(regime, dict) else {}
    need = reg.get("break_buffer_min")
    need = float(need if need is not None else (cfg.get("break_confirm_minutes", 10) or 10))
    if abs_stop > 0 and price > 0 and price < abs_stop:
        since = st.get("break_since")
        if not since:
            st["break_since"] = iso_cn(now)
            if need <= 0:
                notes.append("下跌期右侧防守：跌破绝对止损线 %.4f，零缓冲立即报警" % abs_stop)
                sigs.append({"type": "structure_stop", "metrics": dict(base_metrics, waited_min=0.0)})
                _close("structure_stop")
                return st, sigs, notes
            notes.append("现价 %.4f 跌破绝对止损线 %.4f，开始 %.0f 分钟确认计时" % (price, abs_stop, need))
        else:
            waited = (now - _parse_cn(since, now)).total_seconds() / 60.0
            if waited >= need:
                notes.append("破位持续 %.1f 分钟未收回（≥ %.0f），触发结构破位止损" % (waited, need))
                sigs.append({"type": "structure_stop", "metrics": dict(base_metrics, waited_min=round(waited, 1))})
                _close("structure_stop")
                return st, sigs, notes
            notes.append("破位确认中：已 %.1f / %.0f 分钟，价格未收回" % (waited, need))
    elif st.get("break_since"):
        st["break_since"] = None
        notes.append("价格收回绝对止损线 %.4f 上方，破位计时清零" % abs_stop)

    # ③ 时间止损：T+1 日 14:45 后，未达止盈且未破位
    clock = rules._hhmm(cfg.get("time_stop_clock", "14:45"))
    t1 = rules.next_trading_day(buy_date)
    tp = float(safe_float(reg.get("take_profit_pct"), float(cfg.get("take_profit_pct", 3) or 3)))
    if (t1 is None or today == t1) and (now.hour * 60 + now.minute) >= clock and not st.get("time_stop_done"):
        if not st.get("break_since") and (pp is None or pp < tp):
            notes.append("次日 %s 后未达止盈线 %s 且未破位，触发时间止损" %
                         (cfg.get("time_stop_clock", "14:45"), fmt_pct(tp)))
            sigs.append({"type": "time_stop", "metrics": dict(base_metrics, take_profit_pct=tp)})
            st["time_stop_done"] = True
            _close("time_stop")
        else:
            notes.append("时间止损窗口：已达止盈或正处于破位确认，跳过时间止损")
    return st, sigs, notes


# ══════════════════════════════════════════════════════════════════
# 六、推送 / 文案 / 冷却锁
# ══════════════════════════════════════════════════════════════════
def push(cfg, title, desp):
    """Server酱发送入口。v12.9 硬性白名单：白名单外一律在此拦截，绝不发出。

    这是最后一道防线——即使任何模块绕过 push_guarded() 闸门直接调用本函数，
    日报 / 盘前情绪 / 新闻扫描 / 早盘播报 / 风控状态变化（亮红灯黄灯）等
    也只会写日志，不会消耗 Server酱每日 5 条免费额度。
    """
    if not push_whitelist_allows(title):
        LOG.warning("微信推送已被白名单硬拦截（仅交易信号/断连告警可发，不占额度）：%s", title)
        return False
    key = str(cfg.get("sendkey") or "").strip()
    if not key or key.startswith("YOUR_"):
        LOG.warning("SendKey 未配置，跳过推送：%s", title)
        return False
    try:
        if key.lower().startswith("sctp"):
            mm = re.match(r"sctp(\d+)t", key, re.I)
            url = ("https://%s.push.ft07.com" % mm.group(1) if mm else "https://sctapi.ftqq.com") + "/send/" + key + ".send"
        else:
            url = "https://sctapi.ftqq.com/%s.send" % key
        r = requests.post(url, data={"title": title, "desp": desp}, headers=UA, timeout=8)
        r.raise_for_status()
        try:
            b = r.json()
            if isinstance(b, dict) and b.get("code") not in (0, None, "0"):
                LOG.warning("Server酱返回异常：%s", b)
                return False
        except Exception:
            pass
        return True
    except Exception as e:
        LOG.warning("推送失败：%s", e)
        return False


def render_error(t, detail):
    label = rules.SIGNAL_LABELS.get(t, "监控异常")
    body = ["### ⚠️ ETF监控异常：%s（%s）" % (label, iso_cn()), "",
            "**接口异常，请人工看盘。**" if t == "interface_error" else "**程序发生未预期异常，已兜底，进程未退出。**",
            "", "详情：`%s`" % str(detail)[:300], "",
            "> 数据源全挂或程序异常时不会崩溃退出，恢复后下一轮巡检自动继续。"]
    return "⚠️ ETF监控异常：" + label, "\n".join(body)


def render_message(cfg, sig_type, snap, position, aux, metrics, phase=None):
    metrics = metrics if isinstance(metrics, dict) else {}
    aux = aux if isinstance(aux, dict) else {}
    position = position if isinstance(position, dict) else {}
    snap = snap if isinstance(snap, dict) else {}
    kind = rules.classify(sig_type)
    if kind == "error":
        return render_error(sig_type, metrics.get("detail", ""))
    prefix = rules.TITLE_PREFIX[kind]
    label = rules.SIGNAL_LABELS.get(sig_type, sig_type)
    tag = str(metrics.get("title_tag") or "")
    rev_tag = str(metrics.get("reversal_tag") or "")
    if rev_tag and rev_tag not in tag:
        tag += rev_tag
    # v12.6 位置感知：低位博弈「推送标签改为」指定文案；高位警告在正文附带
    loc_tag = str(metrics.get("location_tag") or "")
    if loc_tag:
        tag = loc_tag
    title = "%s%s%s（%s）" % (prefix, tag, label, iso_cn())
    price, pct = safe_float(snap.get("price")), safe_float(snap.get("pct"))
    w = safe_float(metrics.get("vwap")) or safe_float(snap.get("vwap")) or price
    q, cost, cash = int(safe_float(position.get("qty"))), safe_float(position.get("cost")), safe_float(position.get("cash"))
    pnl = (price - cost) * q if q > 0 and cost > 0 else 0
    pp = (price / cost - 1) * 100 if q > 0 and cost > 0 else None
    sox = aux.get("sox_change")
    news = aux.get("news") or []
    nt = str(news[0].get("title")) if news and isinstance(news[0], dict) else "暂无相关新闻"
    _ov = aux.get("overseas") if isinstance(aux.get("overseas"), dict) else {}
    _on = _ov.get("night") if isinstance(_ov.get("night"), dict) else {}
    _ol = _ov.get("live") if isinstance(_ov.get("live"), dict) else {}
    _p = rules.overseas_pct_text
    L = ["### %s【%s】(%s)" % (prefix, label, iso_cn()), "",
         "📊 **盘面**：现价 %.4f，涨跌 %s，VWAP %.4f。" % (price, fmt_pct(pct), w), "",
         "💰 **持仓**：可用底仓 %s 份，成本 %.4f，可用资金 %s 元，当前浮动盈亏：%s 元（%s）。"
         % (format(q, ","), cost, fmt_money(cash), fmt_money(pnl), fmt_pct(pp) if pp is not None else "—"), "",
         "🌍 **外围水温（触发时刻 %s）**：" % iso_cn(),
         "- 🇺🇸 纳指期指 %s ｜ 费半期指 %s ｜ 英伟达 %s" %
         (_p(_ol.get("nq_pct")), _p(_ol.get("sox_fut_pct")), _p(_ol.get("nvda_pct"))),
         "- 🇯🇵 日经 %s ｜ 韩国KOSPI %s ｜ SK海力士 %s" %
         (_p(_ol.get("nikkei_pct")), _p(_ol.get("kospi_pct")), _p(_ol.get("hynix_pct"))),
         "- 🌙 隔夜 SOX 收盘 %s" % _p(_on.get("sox_pct")), "",
         "📰 **辅助**：费半涨跌 %s。[%s]" % (fmt_pct(sox) if sox is not None else "—", nt)]
    # ── v12.6 位置感知：高位区微信推送必须附带警告 ──
    if str(metrics.get("location_warn") or ""):
        L += ["", "⚠️ " + str(metrics["location_warn"]),
              "📍 位置感知：%s；建议买入金额已强制 × %.1f（仓位减半）。"
              % (str(metrics.get("location_ui_text") or "历史高位区"),
                 safe_float(metrics.get("location_factor"), 0.5))]
    # ── v10：降级放行标签（逆势独立三条件已满足） ──
    if str(metrics.get("overseas_tag") or ""):
        L += ["", "🌍 " + str(metrics["overseas_tag"]) +
              " 外围承压：已满足极度地量 + 价格严格站上 VWAP + 主力资金净流入，按逆势独立放行。"]
    # ── v8：跳空自动战术（纯后台）+ 极值反转豁免，微信文案附带说明 ──
    if str(metrics.get("gap_note") or ""):
        L += ["", "🕘 " + str(metrics["gap_note"])]
    if rev_tag:
        L += ["", "🔄 " + rev_tag + " " +
              str(metrics.get("reversal_reason") or "短期极值反转豁免成立，下跌期封印已临时解除，仅允许 14:15 后建仓。")]
    if kind == "band":
        if sig_type == "buy_point" and q <= 0:
            L += ["", "🚨 " + rules.tail_entry_message(price)]
        sup = safe_float(metrics.get("support"))
        a_stop = safe_float(metrics.get("abs_stop"))
        scene_tp = float(safe_float(metrics.get("take_profit_pct"),
                                    float(cfg.get("take_profit_pct", 3) or 3)))
        if sig_type == "buy_point" and safe_float(metrics.get("suggest_amount")) > 0:
            L += ["", "🚨 **【波段买点】现价 %.4f，建议买入 %s 元（基于结构支撑 %.4f 计算）。若破位最大亏损 %s 元。**"
                  % (price, fmt_money(metrics.get("suggest_amount")), sup,
                     fmt_money(metrics.get("actual_max_loss"))),
                  "", "🧱 **结构止损**：今日低 %.4f / 昨日低 %.4f 取高者 %.4f，减 %d × %.4f 最小变动价位 → 绝对止损线 %.4f。"
                  % (safe_float(metrics.get("today_low")), safe_float(metrics.get("prev_low")), sup,
                     int(safe_float(metrics.get("ticks"), 2)), safe_float(metrics.get("tick"), 0.001), a_stop),
                  "💵 **动态仓位**：理论金额 %s 元 · 策略限额 %s 元（%s %.0f%%）· 可用资金 %s 元 → 取最小 %s 元；按整手折 %s 份（实际投入 %s 元）。"
                  % (fmt_money(metrics.get("raw_amount")), fmt_money(metrics.get("strategy_cap")),
                     str(metrics.get("position_label") or "半仓"),
                     safe_float(metrics.get("base_ratio"), 0.5) * 100,
                     fmt_money(metrics.get("cash")), fmt_money(metrics.get("suggest_amount")),
                     format(int(safe_float(metrics.get("suggest_qty"))), ","),
                     fmt_money(metrics.get("actual_amount"))),
                  "", "📊 **【仓位建议】基于当前%s及%s，建议动用%s资金，买入 %s 元。（若触发结构止损，最大亏损约 %s 元）**"
                  % (str(metrics.get("regime") or "震荡期"), str(metrics.get("signal") or "缩量买点"),
                     str(metrics.get("position_label") or "半仓"),
                     fmt_money(metrics.get("suggest_amount")), fmt_money(metrics.get("actual_max_loss"))),
                  "", rules.T_PLUS_ONE]
            if tag:
                L += ["", "🌟 **%s 下跌期封印已解除**：%s" %
                      (tag, str(metrics.get("exhaustion_reason") or "衰竭豁免成立，当日恢复正常买点判定")),
                      "🧱 止损位已强制设为最近 3 天最低点 %.4f，并据此重新以损定量。" % sup]
        if sig_type == "take_profit":
            L += ["", "🎯 **动作**：浮盈已达%s止盈线 %+.2f%%，按波段计划清仓/减仓。" %
                  ("上涨期放宽" if scene_tp > float(cfg.get("take_profit_pct", 3) or 3) else "", scene_tp),
                  "", "🔒 止盈触发后当天强制禁用全部做T提醒（清仓优先）。"]
        elif sig_type == "stop_loss":
            L += ["", "🎯 **动作**：浮亏已达止损线 %+.2f%%，按波段计划止损离场。" % float(cfg.get("stop_loss_pct", -2)),
                  "", "🔒 破位下跌严禁提示做T，当天强制禁用全部做T提醒。"]
        elif sig_type == "structure_stop":
            L += ["", "🚨 **【结构止损】现价 %.4f，已跌破支撑位 %.4f，建议立即清仓！**" % (price, sup),
                  "", "🧱 绝对止损线 %.4f，破位已持续 %s 分钟未收回（确认阈值 %.0f 分钟），结构已破，不再等待。"
                  % (a_stop, fmt_money(metrics.get("waited_min"), 1),
                     float(cfg.get("break_confirm_minutes", 10) or 10)),
                  "", "🔒 结构清仓触发后当天强制禁用全部做T提醒。"]
        elif sig_type == "time_stop":
            L += ["", "⏰ **【时间止损】现价 %.4f，买入次日 %s 仍未达止盈线 %+.2f%%，且未跌破支撑位 %.4f，建议平价或微亏出局。**"
                  % (price, cfg.get("time_stop_clock", "14:45"), scene_tp, sup),
                  "", "🧱 绝对止损线 %.4f；持有时间已满，按计划释放资金。" % a_stop,
                  "", "🔒 清仓触发后当天强制禁用全部做T提醒。"]
        elif sig_type == "absolute_stop":
            L += ["", "🛑 **【绝对底线止损】现价 %.4f，浮亏 %s 已达 %+.2f%%，防跳空预案强制触发，建议立即清仓！**"
                  % (price, fmt_pct(safe_float(metrics.get("pnl_pct"))),
                     float(cfg.get("absolute_stop_pct", -3.0) or -3.0)),
                  "", "🧱 结构支撑 %.4f / 绝对止损线 %.4f 已失守或跳空穿越，绝对底线优先于 10 分钟确认。" % (sup, a_stop),
                  "", "🔒 强制清仓后当天禁用全部做T提醒。"]
        else:
            conds = "、".join("%s %s" % (k, "✓" if v else "✗") for k, v in metrics.items() if isinstance(v, bool))
            L += ["", "**买点依据**：" + (conds or "不破前30分钟低点 + 5分钟缩量 + 现价<VWAP"), "",
                  "🧭 **方向闸门**：" + str(metrics.get("direction") or "未获取资金流/日线状态"), "", rules.BAND_CAPITAL]
        return title, "\n".join(L + ["", "> 以上为程序信号，非投资建议，请人工确认后操作。"])
    is_sell = sig_type == "t_sell"
    q2, amt = int(safe_float(metrics.get("suggest_qty"))), safe_float(metrics.get("amount"))
    if sig_type == "t_buy":
        L += ["", rules.t_buy_close_message(q2)]
    gross, net, fee = safe_float(metrics.get("gross")), safe_float(metrics.get("net")), safe_float(metrics.get("fee"), 12) or 12
    dev, trig = safe_float(metrics.get("deviation_pct")), str(metrics.get("trigger_desc") or "")
    close = (phase or metrics.get("t_phase")) == "close"
    L += ["", ("🔁 **闭环动作**：" + ("上午已完成反T高抛，价格回落至 VWAP 附近，提醒低吸接回等额份额。" if not is_sell
          else "上午已完成正T低吸，价格反弹至 VWAP 附近，卖出昨日以前的原有底仓完成平T。")) if close else
          ("📈 **首动作**：" + ("现价正向偏离均价较大且放量滞涨，可考虑高抛部分底仓，下午回落接回。" if is_sell
          else "现价大幅低于均价且缩量企稳，可考虑买入份额，下午反弹平T。"))]
    L += ["", "**触发**：" + trig, "",
          ("🎯 **建议卖出份数**：%s 份（不超过可用底仓 %s 份，按 100 份整手）" % (format(q2, ","), format(int(safe_float(metrics.get("base_qty"), q)), ",")))
          if is_sell else
          ("🎯 **建议买入份数**：%s 份（floor(可用资金 %s / (现价 %.4f × 100)) × 100）" % (format(q2, ","), fmt_money(cash), price)),
          "", ("💵 **预估回笼资金**：%s 元" if is_sell else "💵 **预估花费**：%s 元") % fmt_money(amt), "",
          "📐 **预估差价利润**：%s 元%s" % (fmt_money(gross), "（按上午首动作真实差价计算）" if close else "（按价格回归 VWAP 估算）"), "",
          "🧾 **预估扣除 %.0f 元双边手续费后的净利**：%s 元" % (fee, fmt_money(net)), "",
          "📊 当前较 VWAP 偏离 %s。" % fmt_pct(dev), "", rules.T_PLUS_ONE, "", rules.CAPITAL_ISOLATION, "",
          "> 今日%s提醒仅此 1 次，冷却至次日；毛差价需 >%.0f 元且净利需 >%.0f 元，否则保持静默。" %
          ("反T" if is_sell else "正T", float(cfg.get("t_min_gross_profit", 15)), float(cfg.get("t_min_net_profit", 0))),
          "> 以上为程序信号，非投资建议，请人工确认后操作。"]
    return title, "\n".join(L)


# ── v12.7：实际微信推送使用「极度精简」正文；render_message 保留完整文案供 UI/日志/兼容 ──
COMPACT_LABELS = {
    "buy_point": "尾盘建仓", "t_buy": "正T低吸", "t_sell": "反T高抛",
    "take_profit": "波段止盈", "stop_loss": "波段止损",
    "structure_stop": "结构止损", "time_stop": "时间止损",
    "absolute_stop": "绝对底线止损",
}


def render_compact(cfg, sig_type, snap, position, metrics, phase=None):
    """极度精简：只保留 信号类型 / 现价+VWAP / 操作指令 / 核心辅助 四块。

    完整版 render_message() 仍保留供 UI 与日志使用，但不再占用微信额度。
    """
    metrics = metrics if isinstance(metrics, dict) else {}
    snap = snap if isinstance(snap, dict) else {}
    label = COMPACT_LABELS.get(sig_type, rules.SIGNAL_LABELS.get(sig_type, sig_type))
    tag = str(metrics.get("track_tag") or "")
    title = (tag + "【%s】" % label) if tag else "【%s】" % label
    price = safe_float(snap.get("price"))
    w = safe_float(metrics.get("vwap")) or safe_float(snap.get("vwap")) or price
    L = ["### " + title, "现价 %.4f ｜ VWAP %.4f" % (price, w)]
    if sig_type in PUSH_STOP_TYPES or sig_type == "take_profit":
        L.append("操作指令：建议清仓")
    elif sig_type == "buy_point":
        amt = safe_float(metrics.get("suggest_amount")) or safe_float(metrics.get("final_amount"))
        L.append("操作指令：建议买入金额 %s 元" % fmt_money(amt))
    elif sig_type == "t_buy":
        q2 = int(safe_float(metrics.get("suggest_qty")))
        L.append("操作指令：建议买入 %s 份（做T闭环：今日买入T+1冻结，下午拉升卖出等量原有底仓平T）"
                 % format(q2, ","))
    elif sig_type == "t_sell":
        q2 = int(safe_float(metrics.get("suggest_qty")))
        L.append("操作指令：建议卖出 %s 份（做T闭环：下午回落至 VWAP 附近接回等额份额）"
                 % format(q2, ","))
    # 核心辅助：位置感知 + 外围状态，最多 3 条压成一行
    aux = []
    if str(metrics.get("location_warn") or ""):
        aux.append(str(metrics["location_warn"]))
    if str(metrics.get("location_tag") or ""):
        aux.append(str(metrics["location_tag"]) + " 历史低位区")
    else:
        _loc = str(metrics.get("location_ui_text") or "")
        if _loc and ("高位" in _loc or "低位" in _loc):
            aux.append(_loc)
    for x in (metrics.get("push_aux") or []):
        if str(x) and str(x) not in aux:
            aux.append(str(x))
    for x in (str(metrics.get("vp_tag") or ""), str(metrics.get("env_tag") or "")):
        if x and x not in aux:
            aux.append(x)
    if aux:
        L.append("核心辅助：" + " / ".join(aux[:3]))
    return title, "\n".join(L)


class SignalGuard:
    def __init__(self, store, cfg):
        self.store, self.cfg, self.symbol = store, cfg, str(cfg.get("symbol") or "159516")

    def _k(self, daily, t):
        return ("daily:" if daily else "cool:") + self.symbol + ":" + t

    def _acquire(self, t, daily):
        k, cur = self._k(daily, t), self.store.get(self._k(daily, t), {}) or {}
        cur = cur if isinstance(cur, dict) else {}
        if daily:
            if cur.get("sent_date") == rules.today_key():
                return None, "今日已推送，冷却至次日"
        elif cur.get("sent_at_ts") and time.time() - safe_float(cur.get("sent_at_ts")) < float(self.cfg.get("cooldown_minutes", 30)) * 60:
            return None, "冷却中"
        if cur.get("pending") and time.time() - safe_float(cur.get("pending_at")) < 600:
            return None, "另一实例正在推送"
        token = uuid.uuid4().hex
        self.store.set(k, {"pending": token, "pending_at": time.time(),
                           **({"sent_at_ts": cur.get("sent_at_ts")} if not daily else {})})
        return token, ""

    def _mark(self, t, token, extra, daily):
        k, cur = self._k(daily, t), self.store.get(self._k(daily, t), {}) or {}
        if isinstance(cur, dict) and cur.get("pending") not in (None, token):
            return
        v = {"sent_at": iso_cn(), **({"sent_date": rules.today_key()} if daily else {"sent_at_ts": time.time()})}
        if isinstance(extra, dict):
            v.update(extra)
        self.store.set(k, v)

    def _release(self, t, token, daily):
        k = self._k(daily, t)
        cur = self.store.get(k, {}) or {}
        if isinstance(cur, dict) and cur.get("pending") == token:
            cur.pop("pending", None)
            cur.pop("pending_at", None)
            self.store.set(k, cur)

    def try_acquire(self, t):
        return self._acquire(t, False)

    def mark_sent(self, t, token, extra=None):
        self._mark(t, token, extra, False)

    def release(self, t, token):
        self._release(t, token, False)

    def try_acquire_daily(self, t):
        return self._acquire(t, True)

    def mark_daily_sent(self, t, token, extra=None):
        self._mark(t, token, extra, True)

    def release_daily(self, t, token):
        self._release(t, token, True)


# ══════════════════════════════════════════════════════════════════
# 六-B、v12.7 微信推送极端精简：白名单 + 30 分钟冷却 + 每日 5 条额度守护
#   Server酱免费额度每日仅 5 条。除「核心交易信号 / 保命警告」外一律不推送，
#   改为网页 UI 展示或写日志。所有推送统一经过 push_guarded() 一道闸门，
#   严禁任何模块绕过闸门直接调用 push()。
# ══════════════════════════════════════════════════════════════════
PUSH_BUDGET_KEY = "push_budget"          # Supabase KV：按天记录已发条数 / 冷却 / 明细
PUSH_BLIND_KEY = "push_blind_streak"     # Supabase KV：接口连续失败轮数
HIGH_SILENCE_KEY = "high_silence_ui"     # 高危风控静默：仅 UI 展示，不推送微信
PUSH_DAILY_LIMIT = 5
PUSH_COOLDOWN_MINUTES = 30
PUSH_BLIND_FAILS = 3

# 交易信号类白名单（4 类：波段建仓 / 正T低吸·反T高抛·做T平仓 / 止损 / 波段止盈）
PUSH_SIGNAL_TYPES = frozenset({
    "buy_point", "t_buy", "t_sell", "take_profit",
    "stop_loss", "structure_stop", "time_stop", "absolute_stop",
})
PUSH_STOP_TYPES = frozenset({"stop_loss", "structure_stop", "time_stop", "absolute_stop"})
# v15：按用户最新口径，风控「状态变化」与「高危风控静默 / 今日禁止买入」彻底不推微信；
#   白名单仅【实际可执行的买卖信号】+【系统连续断连告警（每日最多 1 次）】。
#   红黄绿灯、风控静默、状态切换一律只在网页 UI 与折叠日志展示。
PUSH_ALLOWED = frozenset(
    {"signal:" + t for t in PUSH_SIGNAL_TYPES} | {"system:blind"})
PUSH_DAILY_ONCE = frozenset({"system:blind"})
PUSH_CATEGORY_LABEL = {"system:blind": "系统断连/数据盲区"}

# 发送入口硬白名单（title 关键词）：闸门之外再加一道，防止任何模块绕过 push_guarded()
PUSH_TITLE_KEYWORDS = frozenset({
    "尾盘建仓", "波段建仓", "正T低吸", "反T高抛", "做T平仓", "波段止盈",
    "波段止损", "结构止损", "结构破位止损", "时间止损",
    "绝对底线止损", "绝对止损", "系统断连/数据盲区",
    # v14 唯一轨道标签
    "轨道一", "缩量回踩", "早段窗口", "尾盘窗口", "量价弱势",
})
# 明确禁止的关键词：命中即拒绝（日报 / 播报 / 扫描 / 风控状态变化 / 降级等）
PUSH_TITLE_DENY = frozenset({
    "盘前宏观", "日报", "早盘播报", "新闻扫描", "情绪扫描", "盘中状态",
    "静默通知", "状态同步", "风控状态变化", "状态变化", "红灯", "黄灯",
    "数据源降级", "宏观情绪", "场景切换", "降级告警",
    # v15：风控静默 / 禁止买入类通知彻底不推微信，仅网页 UI 与折叠日志
    "高危风控静默", "高危静默", "风控静默", "今日禁止买入", "禁止买入",
})


def push_whitelist_allows(title, category=None):
    """v12.9 发送入口硬白名单校验（push() 与 notifier.push() 共用口径）。

    category 由闸门显式传入时以 PUSH_ALLOWED 为准；否则按 title 关键词兜底，
    保证「绕过闸门直接调 push()」也发不出任何非交易/保命提示。
    """
    if category is not None:
        return category in PUSH_ALLOWED
    t = str(title or "")
    if any(k in t for k in PUSH_TITLE_DENY):
        return False
    return any(k in t for k in PUSH_TITLE_KEYWORDS)


PUSH_NOTE = (
    "📵 微信推送硬性白名单（v15）：Server酱每日仅 5 条免费额度，"
    "仅【实际可执行的买入信号（空仓建仓）】【做T信号（正T低吸/反T高抛/闭环平T）】"
    "【止盈/止损/清仓信号】与【系统连续断连告警（连续 3 次，每日最多 1 次）】允许推送；"
    "所有信号必须校验有效决策时间：空仓建仓 13:30-14:50、做T首动作 10:00-11:30、"
    "闭环动作 13:00-14:50；14:50 后 / 午休 / 盘前 / 非交易日一律不推买入或禁止买入类通知；"
    "已过 14:50 且空仓直接关闭当日信号引擎；同一信号 30 分钟冷却，每日 ≤5 条；"
    "红灯/黄灯/高危风控静默/风控状态变化/盘前日报/新闻扫描一律仅写网页 UI 或日志，"
    "严禁调用微信推送。"
)


def push_budget_state(store, cfg=None, now=None):
    """读取当日推送额度状态（跨天自动归零），闸门与 UI 共用同一份数据。"""
    now = now or now_cn()
    today = rules.today_key(now)
    try:
        v = store.get(PUSH_BUDGET_KEY, {}) or {}
    except Exception:
        v = {}
    v = v if isinstance(v, dict) else {}
    if v.get("date") != today:
        return {"date": today, "count": 0, "items": [], "cooldown": {}, "at": ""}
    return {"date": today,
            "count": int(safe_float(v.get("count"), 0)),
            "items": [x for x in (v.get("items") or []) if isinstance(x, dict)][-16:],
            "cooldown": dict(v.get("cooldown") or {}) if isinstance(v.get("cooldown"), dict) else {},
            "at": str(v.get("at") or "")}


def push_guarded(cfg, store, category, title, desp, *, now=None, is_stop=False,
                 cooldown_key=None, daily_once=None, enforce_time=False,
                 empty_position=None):
    """唯一推送闸门：白名单 → 有效决策时间 → 30 分钟冷却 → 当日 5 条额度 → push()。

    返回 (ok, reason)。ok=False 时调用方必须释放 SignalGuard 的 pending 锁。
    额度/冷却持久化到 Supabase KV，云端休眠、多实例、页面每 3 秒重绘都绕不过。
    enforce_time=True（run_once 产品链路）时强制按 signal_push_window() 校验决策时间。
    """
    now = now or now_cn()
    cfg = cfg or {}
    if category not in PUSH_ALLOWED:
        return False, "白名单外，仅 UI/日志（不占微信额度）"
    if enforce_time:
        if empty_position is None:
            try:
                _pos = store.get("position", {}) or {}
                empty_position = not (safe_float((_pos or {}).get("qty"), 0) > 0)
            except Exception:
                empty_position = True
        _win = rules.signal_push_window(cfg, category, now=now,
                                        empty_position=bool(empty_position))
        if not _win["allowed"]:
            return False, "非有效决策时间（%s）：仅 UI/日志，不占微信额度" % _win["reason"]
    if category.startswith("signal:") and category[7:] in PUSH_STOP_TYPES:
        is_stop = True
    if daily_once is None:
        daily_once = category in PUSH_DAILY_ONCE
    key = str(cooldown_key or category)
    st = push_budget_state(store, cfg, now)
    cd_min = float(safe_float(cfg.get("push_cooldown_minutes", PUSH_COOLDOWN_MINUTES),
                              PUSH_COOLDOWN_MINUTES))
    try:
        ts = now.timestamp()
    except Exception:
        ts = time.time()
    last = safe_float(st["cooldown"].get(key), 0)
    if last and ts - last < cd_min * 60:
        return False, "同一触发条件 %g 分钟冷却中" % cd_min
    if daily_once and any(str(x.get("category")) == category for x in st["items"]):
        return False, "当日已推送过该告警（红灯持续不重复发送）"
    limit = int(safe_float(cfg.get("push_daily_limit", PUSH_DAILY_LIMIT), PUSH_DAILY_LIMIT))
    if st["count"] >= limit:
        # v12.9：达到 5 条上限后一律不再调用 API（严禁超发）；
        # 止损类仅保留本地记录（网页 UI / 日志），不占额度、不发微信。
        if is_stop:
            st["items"].append({"at": iso_cn(now), "time": now.strftime("%H:%M"),
                                "category": category,
                                "label": PUSH_CATEGORY_LABEL.get(category)
                                         or rules.SIGNAL_LABELS.get(category[7:], category),
                                "title": str(title)[:100], "stop": True,
                                "local_only": True,
                                "note": "额度用尽，仅本地记录，未调用 API"})
            st["items"] = st["items"][-16:]
            try:
                store.set(PUSH_BUDGET_KEY, st)
            except Exception:
                pass
            return False, "当日额度已用尽（%d/%d），止损类仅保留本地记录，不再调用 API" % (st["count"], limit)
        return False, "当日额度已用尽（%d/%d），强制静默（不调用 API）" % (st["count"], limit)
    if not push(cfg, title, desp):
        return False, "推送失败（SendKey 未配置或网络异常）"
    st["count"] += 1
    st["cooldown"][key] = ts
    _lab = PUSH_CATEGORY_LABEL.get(category)
    if not _lab:
        _lab = rules.SIGNAL_LABELS.get(category[7:], category) if category.startswith("signal:") else category
    st["items"].append({"at": iso_cn(now), "time": now.strftime("%H:%M"),
                        "category": category, "label": _lab,
                        "title": str(title)[:100], "stop": bool(is_stop)})
    st["items"] = st["items"][-16:]
    st["at"] = iso_cn(now)
    try:
        store.set(PUSH_BUDGET_KEY, st)
    except Exception as e:
        LOG.warning("推送额度落库失败（本轮已推送）：%s", str(e)[:120])
    return True, ""


def note_blind_streak(store, blind, now=None):
    """记录「行情 / 外围接口连续失败导致系统无法正常判断」的连续轮数。"""
    now = now or now_cn()
    today = rules.today_key(now)
    try:
        v = store.get(PUSH_BLIND_KEY, {}) or {}
    except Exception:
        v = {}
    v = v if isinstance(v, dict) else {}
    streak = int(safe_float(v.get("streak"), 0)) if v.get("date") == today else 0
    streak = streak + 1 if blind else 0
    try:
        store.set(PUSH_BLIND_KEY, {"date": today, "streak": streak,
                                  "at": iso_cn(now), "blind": bool(blind)})
    except Exception:
        pass
    return streak


def render_blind_alert(streak, detail="", now=None):
    """【系统断连/数据盲区】极简正文：信号类型 / 盘面价格 / 操作指令 / 核心辅助。"""
    now = now or now_cn()
    L = ["### 系统断连/数据盲区（%s）" % iso_cn(now),
         "现价 / VWAP：不可用",
         "操作指令：暂停交易，人工看盘（今日买入信号已强制静默）",
         "核心辅助：行情或外围接口连续失败 %d 次" % int(streak)]
    if detail:
        L.append(str(detail)[:100])
    return "⚠️【系统断连/数据盲区】连续 %d 次失败" % int(streak), "\n".join(L)


def render_high_silence(cfg, traffic, snap=None, now=None):
    """【高危风控静默】极简正文；红灯来源只认「外围极值」或「资金大额出逃」。"""
    now = now or now_cn()
    snap = snap if isinstance(snap, dict) else {}
    tr = traffic if isinstance(traffic, dict) else {}
    cards = tr.get("cards") if isinstance(tr.get("cards"), list) else []
    cons = tr.get("overseas_consensus") if isinstance(tr.get("overseas_consensus"), dict) else {}
    hits = [str(h) for h in (cons.get("red_hits") or [])]
    for c in cards:
        if isinstance(c, dict) and c.get("key") == "fund":
            hits += [str(h) for h in (c.get("hits") or [])]
    src = ("外围极值 / 共振暴跌" if any(("极值触发" in h or "共振下跌" in h) for h in hits)
           else "主力资金大额出逃" if any(("净流出" in h or "出逃" in h) for h in hits)
           else "红灯禁止买入")
    price = safe_float(snap.get("price"))
    w = safe_float(snap.get("vwap")) or price
    L = ["### 高危风控静默（%s）" % iso_cn(now),
         "现价 %.4f ｜ VWAP %.4f" % (price, w),
         "操作指令：今日禁止买入（波段建仓 / 正T低吸全部静默，止损清仓不受限）",
         "核心辅助：%s，当天仅此 1 次提醒" % src]
    return "🚫【高危风控静默】今日禁止买入", "\n".join(L)


def maybe_push_blind(cfg, store, blind, now=None, res=None, detail=""):
    """连续失败 3 次才发 1 次盲区告警；未达阈值只写日志（不占微信额度）。"""
    now = now or now_cn()
    cfg = cfg or {}
    streak = note_blind_streak(store, blind, now)
    thr = int(safe_float(cfg.get("push_blind_fail_threshold", PUSH_BLIND_FAILS),
                         PUSH_BLIND_FAILS))
    if blind and streak >= thr:
        title, desp = render_blind_alert(streak, detail, now)
        ok, why = push_guarded(cfg, store, "system:blind", title, desp, now=now)
        line = ("接口连续失败 %d/%d 次，" % (streak, thr) +
                ("已推送【系统断连/数据盲区】告警 1 次" if ok else "告警未推送（%s）" % why))
    elif blind:
        line = "接口连续失败 %d/%d 次，仅记录日志，未达阈值不推送" % (streak, thr)
    else:
        line = "接口恢复，连续失败计数已清零"
    if isinstance(res, dict):
        res["messages"].append(line)
        res["blind_streak"] = streak
    return streak


# ══════════════════════════════════════════════════════════════════
# 七、单轮巡检
# ══════════════════════════════════════════════════════════════════
def run_once(cfg=None, force=False, trigger="scheduler", *, store=None, now=None):
    cfg = cfg or load_config()
    store = store or StateStore(cfg)
    now = now or now_cn()
    res = {"ok": True, "at": iso_cn(now), "trigger": trigger, "signals": [],
           "messages": [], "notes": [], "skipped": "", "source": None, "pnl": {},
           "degraded": None, "direction": {}}
    g = SignalGuard(store, cfg)
    try:
        if not force:
            ok, why = rules.in_monitor_window(cfg, now)
            if not ok:
                res["skipped"] = why
                store.set("heartbeat", {"at": iso_cn(now), "reason": why, "trigger": trigger})
                res["messages"].append("非交易时段，跳过巡检：" + why)
                return res
        degrade = {}

        def _on_degrade(info):
            degrade.update(info)

        snap = fetch_snapshot(cfg, on_degrade=_on_degrade)
        if not snap:
            # v12.7：行情全挂不再立即推微信，连续失败 3 次才发 1 次【系统断连/数据盲区】
            maybe_push_blind(cfg, store, True, now=now, res=res,
                             detail="腾讯/东方财富/akshare 行情接口全部不可用")
            res["messages"].append("全部行情接口异常：仅记录日志，程序未退出")
            store.set("heartbeat", {"at": iso_cn(now), "reason": "行情接口全挂", "trigger": trigger})
            return res
        res["source"] = snap.get("source")
        if degrade.get("active"):
            res["degraded"] = degrade
            try:
                _push_source_alert(cfg, store, degrade)
                res["messages"].append("腾讯主源失败，已切换 %s；数据源降级仅 UI/日志，不占微信额度"
                                       % degrade["active"])
            except Exception as e:
                LOG.warning("数据源降级日志异常：%s", e)
        minutes = fetch_minutes(cfg, snap)
        bars = fetch_daily(cfg)
        aux = fetch_aux(cfg)
        ff = fetch_fundflow(cfg)
        # v12.8：60 日动态阈值（按天缓存；失败 10 分钟内不重试，避免打爆接口）
        try:
            ff = attach_fund_history(ff, fetch_fund_history(cfg, store=store, now=now), cfg)
        except Exception as e:
            LOG.warning("资金流动态阈值附加失败（按降级黄灯处理）：%s", str(e)[:100])
        # ── v10：外围快照（隔夜按天缓存 + 盘中实时按 TTL 缓存） ──
        ov = fetch_overseas(cfg, store=store, now=now)
        aux = dict(aux, overseas=ov)
        mctx = build_market_context(cfg, snap, bars, ff, vwap=minutes.get("vwap"))
        # ── v10：极度地量（20 日均量 40%）供降级级别裁决 ──
        ovvol = overseas_volume_shrink(cfg, snap, bars, minutes, now)
        mctx = dict(mctx, overseas_vol=ovvol)
        res["overseas_vol"] = ovvol
        gap = build_gap_plan(cfg, snap, bars=bars, store=store, now=now)
        # v10.2：场景状态缓存（当日锁定 / 日K不足沿用上次成功场景，防高频横跳）
        reg = resolve_regime(cfg, bars, store=store, now=now)
        mctx = dict(mctx, regime=reg, gap=gap)
        res["regime_cache"] = {"locked": bool(reg.get("cache_locked")),
                               "from_cache": bool(reg.get("from_cache")),
                               "date": reg.get("cache_date"),
                               "at": reg.get("cache_at"),
                               "bars": reg.get("cache_bars"),
                               "bars_now": reg.get("bars_used_now"),
                               "regime": reg.get("regime")}
        res["gap"] = {"mode": gap.get("mode"), "gap_pct": gap.get("gap_pct"),
                      "label": gap.get("label"), "triggered": gap.get("triggered"),
                      "message": gap.get("message"), "reason": gap.get("reason")}
        # ── v6 + v10：宏观与新闻风控（akshare 新闻 + 大模型情绪 + 双刹车 + 外围分级） ──
        sent = fetch_sentiment(cfg, store, now)
        # v10：高危当天锁定并推送一次纯事实通知（不含主观盯盘建议）
        ov, ohigh = apply_overseas_high(cfg, store, ov, now, guard=g)
        aux = dict(aux, overseas=ov)
        macro = build_macro_risk(cfg, snap, sent, now, overseas=ov)
        mctx = dict(mctx, macro_risk=macro)
        # ── v14 完整升级：动态共振 / 量价估算 / 新鲜度 / 折溢价 / 唯一轨道 / 当日确认状态 ──
        # 与 app.py 共用 build_v13_context()，UI 与后台裁决同源。
        # track_mode_enabled=0 时回到 v12.9 旧链路（仅供旧回归测试脚手架使用）。
        if int(safe_float(cfg.get("track_mode_enabled", 1), 1)) == 1:
            _pos0 = store.get("position", {}) or {}
            _pos0 = _pos0 if isinstance(_pos0, dict) else {}
            _loc0 = rules.location_gate(mctx, cfg)
            _v13 = build_v13_context(
                cfg, snap=snap, minutes=minutes, bars=bars, ov=ov, sent=sent,
                store=store, now=now, score=macro.get("score"),
                extra={"regime": reg, "location": _loc0, "position": _pos0,
                       "gap_up_block": gap.get("mode") == "gap_up",
                       "gap_down_block": gap.get("mode") == "gap_down"})
            mctx = dict(mctx, **_v13)
            res["v13"] = {
                "macro_level": _v13["macro13"]["level"], "vp_level": _v13["vp13"]["level"],
                "vol_ratio": _v13["vp13"]["vol_ratio"], "basis": _v13["vp13"]["basis"],
                "basis_key": _v13["vp13"]["basis_key"],
                "dyn_thresholds": _v13["dyn"]["thresholds"],
                "dyn_fallback": _v13["dyn"]["fallback_keys"],
                "sox_active": _v13["macro13"]["sox_active"],
                "track1": (_v13["v13_tracks"].get("track1") or {}).get("allowed"),
                "window": (_v13["v13_tracks"].get("track1") or {}).get("window"),
                "lock": _v13["v13_tracks"].get("lock"),
                "freshness": _v13["freshness"],
                "premium": _v13["premium"].get("premium"),
                "notes": _v13["v13_notes"],
            }
        else:
            _v13 = {}
        if ohigh["fired"]:
            # v15：不再单独推「外围极端暴跌」/「高危风控静默」通知，
            # 红灯与静默状态统一只写网页 UI 与折叠日志，绝不占用微信额度。
            res["messages"].append("外围红灯首次触发：仅写网页 UI / 折叠日志，已取消微信推送")
        res["overseas"] = {"level": ohigh["tier"]["level"], "label": ohigh["tier"]["label"],
                           "reason": ohigh["tier"]["reason"], "high": ohigh["tier"]["high"],
                           "degrade": ohigh["tier"]["degrade"], "locked": ohigh["locked"],
                           "consensus_level": ohigh["consensus"]["level"],
                           "consensus_reason": ohigh["consensus"]["reason"],
                           "night": ov.get("night") or {}, "live": ov.get("live") or {},
                           "vol": ovvol}
        res["macro"] = {"score": macro.get("score"), "engine": macro.get("engine"),
                        "news_brake": macro["news_brake"], "crash_brake": macro["crash_brake"],
                        "brake": macro["brake"], "reason": macro["reason"],
                        "pct": macro.get("pct"), "news_count": macro["news_count"],
                        "cctv": macro["cctv"], "scan_reason": str(sent.get("reason") or "")[:140],
                        "scanned": bool(sent.get("items")) or sent.get("score") is not None,
                        "overseas_level": ohigh["tier"]["level"]}
        if macro["brake"]:
            # v12.7：新闻情绪扫描结果 / 宏观刹车属白名单外，仅 UI 展示 + 日志
            res["messages"].append("宏观风控刹车（新闻情绪扫描结果）：仅 UI/日志展示，已取消微信推送；今日买入信号仍全部静默")
        res["direction"] = {"fundflow_veto": mctx.get("fundflow_veto"),
                            "fundflow_below_vwap": mctx.get("fundflow_below_vwap"),
                            "fundflow_veto_outflow": mctx.get("fundflow_veto_threshold"),
                            "fundflow_veto_reason": mctx.get("fundflow_veto_reason"),
                            "vwap": mctx.get("vwap"),
                            "gap_mode": gap.get("mode"), "gap_pct": gap.get("gap_pct"),
                            "min_buy_amount": cfg.get("min_buy_amount", 3000.0),
                            "daily_block_long": mctx.get("daily_block_long"),
                            "main_net": (mctx.get("fundflow") or {}).get("main_net"),
                            "prev_avg": mctx.get("prev_avg"),
                            "daily_down": mctx.get("daily_down"),
                            "regime": reg.get("regime"), "regime_label": reg.get("label"),
                            "take_profit_pct": reg.get("take_profit_pct"),
                            "allow_buy": bool(reg.get("allow_buy")),
                            "exhaustion": bool((reg.get("exhaustion") or {}).get("enabled")),
                            "macro_brake": macro["brake"], "macro_score": macro.get("score"),
                            "macro_engine": macro.get("engine"),
                            "macro_news_brake": macro["news_brake"],
                            "macro_crash_brake": macro["crash_brake"],
                            "overseas_level": ohigh["tier"]["level"],
                            "overseas_label": ohigh["tier"]["label"],
                            "overseas_high": ohigh["tier"]["high"],
                            "overseas_degrade": ohigh["tier"]["degrade"],
                            "overseas_reason": ohigh["tier"]["reason"]}
        pos = store.get("position", {}) or {}
        pos = pos if isinstance(pos, dict) else {}
        # ── v15：已过 14:50 且空仓 → 当日信号引擎关闭，禁止再发任何交易提醒 ──
        _empty_pos = not (safe_float(pos.get("qty"), 0) > 0)
        _engine = rules.signal_push_window(cfg, "signal:buy_point", now=now,
                                           empty_position=_empty_pos)
        _engine_closed = bool(_engine["engine_closed"])
        res["signal_engine"] = {"closed": _engine_closed, "empty_position": _empty_pos,
                                "reason": _engine["reason"], "window": _engine["window"]}
        if _engine_closed:
            res["messages"].append("当日信号引擎已关闭：" + _engine["reason"] +
                                   "；红黄绿灯与静默状态仅网页 UI / 折叠日志展示")
        state = store.snapshot()
        ev = evaluate(snap, minutes, pos, cfg, rules.decide_phase(state, cfg, now), now,
                      market_context=mctx)
        res["pnl"] = ev["pnl"]
        # ── v4：结构止损状态机 + 以损定量计划 ──
        struct0 = store.get(STRUCTURE_KEY, {}) or {}
        struct0 = struct0 if isinstance(struct0, dict) else {}
        struct, struct_sigs, snotes = step_structure(struct0, cfg, snap, bars, pos, now, regime=reg)
        band_sigs = list(ev["signals"])
        if cfg.get("structure_enabled", 1) and struct0.get("active") and not struct0.get("closed"):
            band_sigs = [x for x in band_sigs if x.get("type") != "stop_loss"]
            snotes.append("结构模型已接管止损：旧百分比止损静默，避免重复/冲突")
        band_sigs += struct_sigs
        sp = build_structure_plan(snap, bars, cfg, pos, now, regime=reg)
        # ── v8：把「最终建议买入金额」注入买点，供规则层做 3000 元最小金额裁决 ──
        for _s in band_sigs:
            if str(_s.get("type")) == "buy_point":
                _m = _s.get("metrics")
                _s["metrics"] = dict(_m) if isinstance(_m, dict) else {}
                _s["metrics"].setdefault("suggest_amount", sp["plan"].get("suggest_amount"))
                _s["metrics"].setdefault("final_amount", sp["plan"].get("final_amount"))
        res["structure"] = {"support": sp["support"], "plan": sp["plan"],
                            "state": struct, "regime": reg}
        # 计时状态（破位起算时间）每轮落库；closed 只在信号推送成功后落库
        tick_state = {k: v for k, v in struct.items()
                      if k not in ("closed", "close_reason", "closed_at", "time_stop_done")}
        for k in ("closed", "close_reason", "closed_at", "time_stop_done"):
            if k in struct0:
                tick_state[k] = struct0[k]
        if tick_state != struct0:
            store.set(STRUCTURE_KEY, tick_state)
        r = rules.apply_rules(band_sigs, ev["t_signals"], state, cfg,
                              pnl_pct=ev["pnl"].get("pnl_pct"), now=now, market_context=mctx,
                              session={"snap": snap, "minutes": minutes,
                                       "position": pos, "gap": gap})
        # v12.5 全天动态刷新：后台每轮也同步一次风控状态，云端休眠 / 无人访问页面时
        # 状态切换日志同样不丢；与 app.py 每 3 秒重绘共用同一个裁决与同一份日志键。
        _light = sync_macro_light(cfg, store, r["market_context"].get("traffic"), now=now)
        res["macro_light"] = {"level": _light["level"], "changed": _light["changed"],
                              "line": _light["line"]}
        # ── v12.7 微信推送极端精简：统一在总控裁决后判定两条保命告警 ──
        _tr0 = r["market_context"].get("traffic") or {}
        _cons0 = _tr0.get("overseas_consensus") or {}
        _fund_hits = []
        for _c in (_tr0.get("cards") or []):
            if isinstance(_c, dict) and _c.get("key") == "fund" and _c.get("red"):
                _fund_hits += [str(h) for h in (_c.get("hits") or [])]
        _ov_extreme = (bool(_cons0.get("red_hits")) or
                       bool((_tr0.get("v13_macro") or {}).get("red_hits")))
        _fund_outflow = (bool((_tr0.get("v13_volprice") or {}).get("red")) or
                         any(("净流出" in h or "坚决出逃" in h) for h in _fund_hits))
        _blocked = bool((_tr0.get("control") or {}).get("block_buy_point"))
        # ①【高危风控静默】v15：彻底删除微信推送，仅落库供网页 UI / 折叠日志只读展示
        if _blocked and (_ov_extreme or _fund_outflow):
            t_h, d_h = render_high_silence(cfg, _tr0, snap, now)
            try:
                store.set(HIGH_SILENCE_KEY, {"date": rules.today_key(now), "at": iso_cn(now),
                                             "title": t_h, "desp": d_h, "ui_only": True})
            except Exception:
                pass
            res["messages"].append("【高危风控静默 / 今日禁止买入】仅网页 UI 与折叠日志展示，"
                                   "已彻底取消微信推送（不占 Server酱 5 条额度）")
        # ②【系统断连/数据盲区】：外围/资金流接口连续失败 3 次才发 1 次（每日最多 1 次）
        maybe_push_blind(cfg, store, bool(_tr0.get("data_blind")), now=now, res=res,
                         detail=str(_tr0.get("overseas_failed") or "")[:100])
        # 精简正文的「核心辅助」：外围红灯状态（用户示例：外围红灯已解除）
        _push_aux_global = ("外围红灯已解除，恢复买点判定"
                            if ohigh["locked"] and _cons0.get("level") != "red"
                            else "外围红灯中，仅止损清仓放行" if _tr0.get("any_red")
                            else "外围无极值/共振")
        # v12.6：位置感知裁决回传后台结果，便于日志/自省与前端同一份口径核对
        _lo = r["market_context"].get("location") or {}
        _lb2 = r["market_context"].get("low_bet") or {}
        res["location"] = {"pct": _lo.get("pct"), "zone": _lo.get("zone"),
                           "label": _lo.get("label"), "ui_text": _lo.get("ui_text"),
                           "note": _lo.get("note"), "amount_factor": _lo.get("amount_factor"),
                           "high": bool(_lo.get("high")), "low": bool(_lo.get("low")),
                           "mid": bool(_lo.get("mid")), "low_bet": bool(_lb2.get("enabled"))}
        if _light["changed"]:
            res["messages"].append("风控状态切换：" + _light["line"])
        res["notes"] = ev["notes"] + snotes + r["notes"]
        res["phase"], res["safe_zone"], res["vetoes"] = r["phase"], r["safe_zone"], r.get("vetoes", [])
        # v9.1：规则层防追跌静默也写进后台日志（notes 会随 last_check 落库）
        if any(str(v.get("by")) == "chase_guard" for v in res["vetoes"]):
            res["messages"].append(CHASE_LOG + "（规则层 P0.4-G 已静默买入信号）")
        res["messages"].append("规则判定：" + (r["phase_reason"] or ""))
        for s in r["band"] + r["t"]:
            t = str(s.get("type") or "")
            if _engine_closed:
                res["messages"].append("%s 跳过：已过 14:50 且空仓，当日信号引擎已关闭" % t)
                continue
            is_t = t in rules.T_SIGNALS
            # v12.6 低位博弈：当日仅允许触发一次（专用 daily 锁）
            _low_bet = bool(s.get("low_bet"))
            tk, why = (g.try_acquire_daily("low_bet") if _low_bet else
                       (g.try_acquire_daily(t) if is_t else g.try_acquire(t)))
            if not tk:
                res["messages"].append("%s 跳过：%s" % (t, why))
                continue
            met = (ev["buy_metrics"] or s.get("metrics") or {}) if t == "buy_point" else (s.get("metrics") or {})
            met = dict(met)
            met["push_aux"] = [_push_aux_global]
            # ── v14 唯一轨道 / 环境承压 / 量价弱势标签（微信标题与正文同源） ──
            for _tk in ("track_tag", "vp_tag", "env_tag"):
                if s.get(_tk):
                    met[_tk] = s[_tk]
            # ── v8：跳空战术 / 极值反转豁免的推送文案标记 ──
            _gn = str(s.get("gap_note") or gap.get("message") or "")
            if _gn:
                met["gap_note"] = _gn
            if s.get("reversal_tag"):
                met["reversal_tag"] = s["reversal_tag"]
                met["reversal_reason"] = str(r["market_context"].get("reversal_reason") or "")
            if t in ("take_profit", "time_stop"):
                met.setdefault("take_profit_pct", reg.get("take_profit_pct"))
            if t == "buy_point":
                if cfg.get("structure_enabled", 1):
                    met.update({k: v for k, v in sp["support"].items()
                                if k in ("today_low", "prev_low", "support", "abs_stop", "tick", "ticks")})
                    met.update(sp["plan"])
                    # ── v12.6 位置感知：与 app.py UI 共用同一份减半 / 30% 限仓结果 ──
                    _loc = r["market_context"].get("location") or {}
                    met = apply_location_to_plan(met, _loc, cfg)
                    if str(_loc.get("ui_text") or ""):
                        met["location_ui_text"] = _loc["ui_text"]
                    if s.get("location_warn"):
                        met["location_warn"] = s["location_warn"]
                        met["location_factor"] = _loc.get("amount_factor")
                    if s.get("location_tag"):
                        met["location_tag"] = s["location_tag"]
                    met["title_tag"] = sp.get("title_tag") or ""
                    met["exhaustion_reason"] = (str(s.get("location_reason") or
                        "历史低位博弈豁免：下跌期封印已临时解除，仓位限制 30%")
                        if s.get("location_tag") else sp.get("exhaustion_reason") or "")
                    met["regime"] = reg.get("label") or "震荡期"
                    # ── v9 P0.4-F 结构防线最终校验：绝对止损线必须严格小于现价 ──
                    _px = safe_float(snap.get("price"))
                    _abs = safe_float(sp["support"].get("abs_stop"))
                    _bad_stop = (_px > 0 and _abs > 0 and _abs >= _px)
                    if not sp["support"]["valid"] or not sp["plan"]["valid"] or _bad_stop:
                        why = (str(sp["support"].get("reason") or "") if not sp["support"]["valid"]
                               else str(sp["plan"].get("reason") or ""))
                        if _bad_stop:
                            why = ("绝对止损线 %.4f ≥ 现价 %.4f，下跌动能极强、结构已破坏，"
                                   "买点强制静默（禁止接飞刀）" % (_abs, _px))
                        res["messages"].append("买点静默：" + why)
                        res["notes"].append("P0.4-F 结构防线最终校验：" + why)
                        _chase = sp["support"].get("chase") or {}
                        if _chase.get("blocked"):
                            res["notes"].append(CHASE_LOG + "｜" + str(_chase.get("reason") or ""))
                        (g.release_daily if (is_t or _low_bet) else g.release)(
                            "low_bet" if _low_bet else t, tk)
                        continue
            # ── v10：外围降级放行标签（标题 + 正文同步） ──
            if s.get("overseas_tag"):
                met["overseas_tag"] = s["overseas_tag"]
                met["title_tag"] = str(met.get("title_tag") or "") + str(s["overseas_tag"])
            # v12.7：实际微信推送改用极简正文，并统一经过白名单 / 冷却 / 额度闸门
            title, desp = render_compact(cfg, t, snap, pos, met, s.get("t_phase"))
            extra = {"time": now.strftime("%H:%M"), "price": snap.get("price"),
                     "qty": int(safe_float(met.get("suggest_qty"))), "type": t}
            _ok, _why = push_guarded(cfg, store, "signal:" + t, title, desp,
                                     now=now, cooldown_key="signal:" + t,
                                     enforce_time=True, empty_position=_empty_pos)
            if _ok:
                (g.mark_daily_sent if (is_t or _low_bet) else g.mark_sent)(
                    "low_bet" if _low_bet else t, tk, extra)
                rules.record_signal(state, t, now=now, extra=extra)
                store.set("signal_log", state.get("signal_log", []))
                store.set("t_session:" + r["today"], state.get("t_session:" + r["today"], {}))
                if t == "buy_point" and cfg.get("structure_enabled", 1):
                    # v9.1：推送成功瞬间立刻冻结防线并落库（Supabase / StateStore）
                    _fr = open_structure(cfg, snap, bars, pos, now, sp)
                    store.set(STRUCTURE_KEY, _fr)
                    res["notes"].append(
                        "结构防线已冻结并写入数据库：基准 %s %.4f / 止损线 %.4f（后续不随实时今低变化）"
                        % (str(_fr.get("frozen_basis_label") or "支撑基准"),
                           safe_float(_fr.get("frozen_support")),
                           safe_float(_fr.get("frozen_abs_stop"))))
                    # ── v14：只生成「待确认交易计划」，等待人工确认 ──
                    _track = str(s.get("track") or "")
                    _tres = (_v13.get("v13_tracks") or {}).get(_track) or {}
                    if _tres:
                        _plan, _pmsg = create_trade_plan(
                            cfg, store, _tres, now=now, snap=snap,
                            vwap=minutes.get("vwap"))
                        if _plan:
                            mark_plan_pushed(cfg, store, _plan["plan_id"], now=now)
                            res["notes"].append("v13 交易计划：" + _pmsg +
                                                " ｜ " + str(_plan.get("tag") or "") +
                                                " ｜ 建议 %.0f 元" % safe_float(_plan.get("amount")))
                            res.setdefault("v13_plans", []).append(_plan["plan_id"])
                        else:
                            res["messages"].append("v13 交易计划：" + _pmsg)
                elif t in ("structure_stop", "time_stop", "absolute_stop"):
                    store.set(STRUCTURE_KEY, struct)
                # ── v13：清仓 / 止损后自动解绑，恢复空仓状态 ──
                if t in ("take_profit", "stop_loss", "structure_stop",
                         "time_stop", "absolute_stop"):
                    release_binding(cfg, store, now=now, reason=t)
                    res["messages"].append("v13 已自动解绑持仓，恢复空仓状态（%s）" % t)
                res["signals"].append({"type": t, "pushed": True})
            else:
                (g.release_daily if (is_t or _low_bet) else g.release)(
                    "low_bet" if _low_bet else t, tk)
                res["signals"].append({"type": t, "pushed": False})
                res["messages"].append("%s 未推送（%s），锁已释放" % (t, _why))
        store.set("heartbeat", {"at": iso_cn(now), "reason": "巡检完成", "trigger": trigger})
        store.set("last_check", {"at": iso_cn(now), "price": snap.get("price"), "pct": snap.get("pct"),
                                 "vwap": minutes.get("vwap"), "source": snap.get("source"),
                                 "phase": r["phase"], "signals": res["signals"],
                                 "direction": res["direction"], "macro": res.get("macro"),
                                 "notes": res["notes"][:12]})
        store.set("last_snapshot", snap)
        # v12.9：盘前日报定时/兜底触发链已彻底删除（8:30 cron + 首轮巡检补发）。
        # 用户明确要求：控制台/网页能看到的数据一律不推送微信，额度只留给买卖点。
        # premarket_scan()/render_macro_daily() 仅保留为「按需生成 UI 数据」的工具函数，
        # 不再被任何定时任务或巡检自动调用；已有缓存仍供网页只读展示。
    except Exception as e:
        LOG.exception("巡检未预期异常，已兜底")
        res["ok"], res["error"] = False, repr(e)
        try:
            # v12.7：程序异常归入【系统断连/数据盲区】，连续 3 次才发 1 次
            maybe_push_blind(cfg, store, True, now=now, res=res, detail=repr(e)[:100])
        except Exception:
            pass
        try:
            store.set("heartbeat", {"at": iso_cn(now), "reason": "异常兜底", "trigger": trigger})
        except Exception:
            pass
    return res


def start_scheduler(cfg=None, interval=None):
    cfg = cfg or load_config()
    sec = max(30, int(interval or cfg.get("check_interval_seconds", 300)))
    try:
        from apscheduler.schedulers.background import BackgroundScheduler
    except Exception as e:
        LOG.warning("APScheduler 不可用：%s", e)
        return None

    def job():
        try:
            ok, why = rules.in_monitor_window(cfg)
            StateStore(cfg).set("heartbeat", {"at": iso_cn(), "reason": why if not ok else "调度器心跳",
                                              "trigger": "apscheduler"})
            if ok:
                run_once(cfg=cfg, trigger="apscheduler")
        except Exception:
            LOG.exception("后台巡检异常（已吞掉）")

    # v12.9：原 08:30 盘前宏观日报 cron 与 premarket() 任务已彻底删除。
    # 该任务历史上会在每日 8:30 生成并推送【盘前宏观情绪日报】，白白消耗 Server酱额度。
    # 现在日报数据只允许在网页 UI 里只读展示，不再有任何定时生成/推送入口。

    def overseas_night():
        """每日 9:00 抓隔夜 SOX 收盘涨跌幅（纯数据层，绝不推送微信）。"""
        try:
            ok, why = rules.is_trading_day()
            if not ok:
                return
            r = fetch_overseas(cfg=cfg, store=StateStore(cfg), now=now_cn(), force_night=True)
            n = r.get("night") or {}
            LOG.info("隔夜 SOX 抓取：%s（%s）",
                     rules.overseas_pct_text(n.get("sox_pct")), n.get("sox_source"))
        except Exception:
            LOG.exception("隔夜外围扫描异常（已吞掉）")

    try:
        s = BackgroundScheduler(timezone="Asia/Shanghai", daemon=True)
    except TypeError:
        s = BackgroundScheduler(timezone="Asia/Shanghai")
    s.add_job(job, "interval", seconds=sec, id="etf_monitor", max_instances=1,
              coalesce=True, replace_existing=True)
    # 8:30 盘前日报 cron 已删除（v12.9）；保留的 9:00 overseas_night 只抓行情数据，
    # 调用链里不含任何 push() / push_guarded()，不会消耗微信额度。
    try:
        h2, m2 = [int(x) for x in str(cfg.get("overseas_night_scan_clock") or "09:00").split(":")[:2]]
        s.add_job(overseas_night, "cron", hour=h2, minute=m2, day_of_week="mon-fri",
                  id="overseas_night", max_instances=1, coalesce=True, replace_existing=True)
    except Exception as e:
        LOG.warning("隔夜外围定时器注册失败：%s", e)
    try:
        s.start()
    except Exception as e:
        LOG.warning("调度器启动失败：%s", e)
        return None
    return s


# ══════════════════════════════════════════════════════════════════════════════
# v13.0 数据层：动态共振历史 / 同时段量比量价估算 / 数据新鲜度 / 折溢价 /
#               唯一轨道上下文 / 信号—持仓绑定与分账（全部兼容 Supabase KV）
# ══════════════════════════════════════════════════════════════════════════════
VP_TIMER_KEY = "v13_vp_red_timer"          # 量价红灯连续计时（起始时间戳）
TRADE_PLAN_KEY = "v13_trade_plans"         # 待确认交易计划 + 当日确认状态
POSITION_BINDINGS_KEY = "v13_bindings"     # 持仓绑定 / 分账
OV_VOL_KEY = "v13_ov_vol_history"          # 外围 20 日日收益率序列（按天缓存）


def _min_em_ndays(cfg, ndays=5):
    """东方财富 trends2 多日分时：返回 {日期: [{'time','price','volume'}...]}。

    f51 时间(带日期) / f52 价 / f53 均价 / f54 量(部分源为累计量) / f55 额。
    normalize_volumes() 兼容累计量与分钟量两种口径。
    """
    js = _jget("https://push2his.eastmoney.com/api/qt/stock/trends2/get",
               params={"secid": _em_secid(_code(cfg.get("symbol"))), "ndays": str(ndays),
                       "iscr": "0", "iscca": "0",
                       "fields1": "f1,f2,f3,f4,f5,f6,f7,f8",
                       "fields2": "f51,f52,f53,f54,f55,f56,f57,f58"},
               headers=EM_REF, timeout=6)
    arr = ((js or {}).get("data") or {}).get("trends") or []
    groups = {}
    for line in arr:
        p = str(line).split(",")
        if len(p) < 4:
            continue
        stamp = str(p[0])
        date, tm = (stamp[:10], stamp[-5:]) if len(stamp) >= 15 else ("", stamp[-5:])
        pr = _num(p[1])
        if pr is None or pr <= 0:
            continue
        groups.setdefault(date or "unknown", []).append(
            {"time": tm, "price": pr, "volume": max(0.0, safe_float(p[3]))})
    out = {}
    for date, rows in groups.items():
        v = normalize_volumes(rows)
        out[date] = [{"time": r["time"], "price": r["price"], "volume": x}
                     for r, x in zip(rows, v)]
    return out


def same_period_vol_ratio(cfg, minutes=None, snap=None, now=None):
    """同时段比较量比（严禁「当天累计量 / 20日全天均量」直接比较）。

    主口径 A：当前累计成交量 / 过去 5 日同一时刻累计均量的均值。
    备用口径 B：近 20 分钟滚动均量 / 过去 5 日同 20 分钟均量。
    返回 {"vol_ratio","basis","basis_key","current_cum","baseline_cum",
          "rolling","baseline_rolling","shrink_ratio","shrink_ok","available","notes"}
    """
    now = now or now_cn()
    cfg = cfg if isinstance(cfg, dict) else {}
    md = minutes if isinstance(minutes, dict) else {}
    rows = md.get("rows") or []
    cur = normalize_volumes(rows)
    today = rules.today_key(now)
    cur_cum = sum(cur)
    hhmm = (rows[-1].get("time") if rows else None) or now.strftime("%H:%M")
    roll_n = int(safe_float(cfg.get("vp_rolling_minutes", 20), 20))
    days = int(safe_float(cfg.get("vp_same_period_days", 5), 5))
    shrink_r = safe_float(cfg.get("vp_shrink_ratio", 0.4), 0.4)
    out = {"vol_ratio": None, "basis": rules.V13_BASIS_CUM, "basis_key": "cum",
           "current_cum": cur_cum, "baseline_cum": None,
           "rolling": (sum(cur[-roll_n:]) / max(1, len(cur[-roll_n:]))) if cur else None,
           "baseline_rolling": None, "shrink_ratio": None, "shrink_ok": False,
           "available": False, "samples": 0, "hhmm": hhmm,
           "notes": [], "days": days, "rolling_minutes": roll_n}
    hist = {}
    try:
        hist = _min_em_ndays(cfg, max(days + 1, 5))
    except Exception as e:
        out["notes"].append("5日分时历史接口失败：%s" % str(e)[:80])
    prev = {d: r for d, r in (hist or {}).items() if d and d != today and d != "unknown"}
    base_cums, base_rolls = [], []
    for d, r in sorted(prev.items())[-days:]:
        cut = [x["volume"] for x in r if str(x.get("time") or "") <= hhmm]
        if cut:
            base_cums.append(sum(cut))
        w = [x["volume"] for x in r if str(x.get("time") or "") <= hhmm][-roll_n:]
        if w:
            base_rolls.append(sum(w) / len(w))
    out["samples"] = len(base_cums)
    if base_cums and sum(base_cums) > 0 and cur_cum > 0:
        bc = sum(base_cums) / len(base_cums)
        out["baseline_cum"], out["vol_ratio"] = bc, cur_cum / bc
        out["basis"], out["basis_key"] = rules.V13_BASIS_CUM, "cum"
        out["available"] = True
        out["notes"].append("采用口径 A（同时段累计）：当前累计量 %.0f / 过去%d日同一时刻累计均量 %.0f = 量比 %.2f"
                            % (cur_cum, len(base_cums), bc, out["vol_ratio"]))
    elif base_rolls and sum(base_rolls) > 0 and out["rolling"]:
        br = sum(base_rolls) / len(base_rolls)
        out["baseline_rolling"], out["vol_ratio"] = br, out["rolling"] / br
        out["basis"], out["basis_key"] = rules.V13_BASIS_ROLL, "roll"
        out["available"] = True
        out["notes"].append("采用口径 B（同时段滚动）：近%d分钟滚动均量 %.0f / 过去%d日同窗口均量 %.0f = 量比 %.2f"
                            % (roll_n, out["rolling"], len(base_rolls), br, out["vol_ratio"]))
    else:
        out["notes"].append("同时段历史样本不足，量比数据未就绪，等待下一轮；"
                            "现价/VWAP 正常时不按核心行情缺失黄灯，不因量比暂缺暂停空仓建仓")
    if out["vol_ratio"] is not None:
        out["shrink_ratio"] = out["vol_ratio"]
        out["shrink_ok"] = out["vol_ratio"] < shrink_r
        out["notes"].append("同时段缩量口径：量比 %.2f %s 基准 %.0f%%（轨道一建仓阈值）"
                            % (out["vol_ratio"], "<" if out["shrink_ok"] else "≥", shrink_r * 100))
    return out


def data_freshness(cfg, *, snap=None, ov=None, sent=None, now=None):
    """行情 > 60 秒、外围 > 5 分钟、新闻 > 180 分钟（3 小时）视为缺失。

    v15 修复新闻情绪超时误黄灯：
      国内新闻 / 新闻联播不是分钟级数据，交易时段内最近有效情绪缓存有效期延长至 180 分钟；
      非交易时段不因新闻未更新亮黄灯；只有真正的接口失败 / 返回空 / 异常才按「未知」处理。
      沿用最近有效情绪时明确写「沿用最近有效情绪，缓存 XX 分钟」，不再写「获取失败/超30分钟」。
    """
    cfg = cfg if isinstance(cfg, dict) else {}
    now = now or now_cn()
    ts = now.timestamp()
    snap, ov, sent = snap or {}, ov or {}, sent or {}
    q_age = ts - safe_float(snap.get("at_ts"), ts)
    live = ov.get("live") if isinstance(ov.get("live"), dict) else {}
    o_age = ts - safe_float(live.get("at_ts"), ts)
    n_age = ts - safe_float(sent.get("at_ts"), ts)
    q_lim = safe_float(cfg.get("freshness_quote_seconds", 60), 60)
    o_lim = safe_float(cfg.get("freshness_overseas_seconds", 300), 300)
    n_lim = safe_float(cfg.get("freshness_news_seconds", 10800), 10800)
    quote = bool(snap.get("price") and not snap.get("stale") and q_age <= q_lim)
    overseas = bool(live and o_age <= o_lim)
    n_score = sent.get("score")
    # 真正的接口失败 / 返回空 / 异常 → 才按未知处理
    n_failed = bool(sent.get("failed") or sent.get("error") or sent.get("fetch_failed"))
    unknown = bool(n_score is None or n_failed)
    susp, sus_why = rules.v13_suspended(now, cfg)
    reused = False
    if unknown:
        news = False
        state = "unknown"
        news_reason = "新闻情绪接口失败/返回空/异常，按未知处理（黄灯盲区防守）"
    elif susp:
        news, reused, state = True, True, "reused"
        news_reason = ("非交易时段（%s），不因新闻未更新亮黄灯；沿用最近有效情绪，缓存 %d 分钟"
                       % (sus_why, int(max(0, n_age) / 60)))
    elif n_age <= n_lim:
        news, state = True, "ok"
        reused = bool(n_age > 1800)
        news_reason = ("沿用最近有效情绪 %+.2f，缓存 %d 分钟（有效期 %d 分钟）"
                       % (safe_float(n_score), int(max(0, n_age) / 60), int(n_lim / 60))
                       if reused else "新闻情绪数据新鲜（%.0fs / %ds）" % (n_age, n_lim))
    else:
        news, state = False, "timeout"
        news_reason = ("新闻情绪数据超时/未知（缓存 %d 分钟 > %d 分钟），按未知处理，黄灯盲区防守"
                       % (int(max(0, n_age) / 60), int(n_lim / 60)))
    notes = ["行情新鲜度 %.0fs/%ds → %s" % (q_age, q_lim, "正常" if quote else "缺失"),
             "外围新鲜度 %.0fs/%ds → %s" % (o_age, o_lim, "正常" if overseas else "缺失"),
             "新闻新鲜度 %.0fs/%ds → %s" % (n_age, n_lim, news_reason)]
    return {"quote": quote, "overseas": overseas, "news": news,
            "quote_age": q_age, "overseas_age": o_age, "news_age": n_age,
            "limits": {"quote": q_lim, "overseas": o_lim, "news": n_lim},
            "news_unknown": not news, "news_state": state, "news_reused": reused,
            "news_reason": news_reason, "news_score": safe_float(n_score) if n_score is not None else None,
            "suspended": susp, "suspend_reason": sus_why,
            "notes": notes}


def fetch_premium(cfg, snap=None, now=None):
    """折溢价率（尽力抓取；缺失或 > premium_block 时空仓建仓静默，日志提示）。"""
    now = now or now_cn()
    out = {"available": False, "premium": None, "reason": "", "at": iso_cn(now)}
    code = _code(cfg.get("symbol"))
    try:
        js = _jget("https://push2.eastmoney.com/api/qt/stock/get",
                   params={"secid": _em_secid(code),
                           "fields": "f43,f57,f58,f60,f71,f84,f85,f86,f92,f116,f117,f162,f167,f168,f169,f170,f171"},
                   headers=EM_REF, timeout=5)
        d = ((js or {}).get("data") or {})
        price = safe_float(d.get("f43"), 0) / 1000.0 if d.get("f43") else 0
        iopv = None
        for k in ("f162", "f167", "f168", "f169", "f170", "f171"):
            v = _num(d.get(k))
            if v and 0.1 < v < 100:
                iopv = v / 1000.0 if v > 100 else v
                break
        if price > 0 and iopv and iopv > 0:
            out.update({"available": True, "premium": (price - iopv) / iopv,
                        "reason": "现价 %.4f / IOPV %.4f" % (price, iopv), "price": price, "iopv": iopv})
        else:
            out["reason"] = "IOPV / 折溢价字段不可得（免费源不稳定）"
    except Exception as e:
        out["reason"] = "折溢价接口异常：" + str(e)[:80]
    if not out["available"]:
        out["reason"] += " → 折溢价率数据缺失：空仓建仓静默（日志提示）"
    return out


def overseas_daily_returns(cfg, store=None, now=None, force=False):
    """各外围品种过去 20 个完整交易日日收益率（百分数），抓不到则该品种留空 → 回退固定阈值。

    腾讯美股日K 可稳定取英伟达；指数类尽力尝试，失败即走「样本不足，使用保守固定阈值」。
    按天缓存到 Supabase KV，页面每 3 秒重绘不打爆接口。
    """
    now = now or now_cn()
    store = store or StateStore(cfg)
    today = rules.today_key(now)
    if not force:
        try:
            c = store.get(OV_VOL_KEY, {}) or {}
            if isinstance(c, dict) and c.get("date") == today and isinstance(c.get("vol_map"), dict):
                return dict(c["vol_map"])
        except Exception:
            pass
    vol_map = {}
    specs = {"nvda_pct": "usNVDA", "nq_pct": "usNQ", "sox_fut_pct": "usSOX",
             "nikkei_pct": "b_NKY", "kospi_pct": "b_KOSPI", "sox_pct": "usSOX"}
    for key, sym in specs.items():
        try:
            js = _jget("https://web.ifzq.gtimg.cn/appstock/app/fqkline/get",
                       params={"param": "%s,day,,,%d,qfq" % (sym, int(safe_float(cfg.get("macro_vol_window", 20), 20)) + 6)},
                       timeout=5)
            node = ((js or {}).get("data") or {}).get(sym) or {}
            arr = node.get("qfqday") or node.get("day") or []
            closes = [safe_float(x[2]) for x in arr if isinstance(x, (list, tuple)) and len(x) > 2]
            closes = [x for x in closes if x > 0]
            rets = [(closes[i] / closes[i - 1] - 1) * 100 for i in range(1, len(closes))]
            if len(rets) >= int(safe_float(cfg.get("macro_vol_window", 20), 20)):
                vol_map[key] = rets[-int(safe_float(cfg.get("macro_vol_window", 20), 20)):]
        except Exception as e:
            LOG.warning("外围波动率历史 %s 抓取失败（回退固定阈值）：%s", key, str(e)[:80])
    try:
        store.set(OV_VOL_KEY, {"date": today, "at": iso_cn(now), "vol_map": vol_map})
    except Exception:
        pass
    return vol_map


def fetch_volprice(cfg, snap=None, minutes=None, store=None, now=None, fresh=None):
    """量价估算（放弃不稳定的 ETF 主力资金流接口）+ 红灯 10 分钟连续计时。"""
    cfg = cfg if isinstance(cfg, dict) else {}
    now = now or now_cn()
    store = store or StateStore(cfg)
    snap, minutes = snap or {}, minutes or {}
    fresh = fresh if isinstance(fresh, dict) else {}
    phase = market_phase(cfg, now)
    sp = same_period_vol_ratio(cfg, minutes, snap, now)
    price = safe_float(snap.get("price"), 0)
    vwap = safe_float(minutes.get("vwap"), 0) or _vwap_from_snapshot(snap) or 0
    quote_fresh = bool(fresh.get("quote", True))
    try:
        timer = store.get(VP_TIMER_KEY, {}) or {}
    except Exception:
        timer = {}
    timer = timer if isinstance(timer, dict) else {}
    since = safe_float(timer.get("since"), 0)
    red_minutes = max(0.0, (now.timestamp() - since) / 60.0) if since > 0 else 0.0
    kw = dict(price=price, vwap=vwap, vol_ratio=sp.get("vol_ratio"),
              basis=sp.get("basis"), now=now, phase=phase, fresh=quote_fresh)
    probe = rules.v13_volprice(cfg, red_minutes=red_minutes, **kw)
    if probe["timer_should_clear"] and since:
        timer, since, red_minutes = {"at": iso_cn(now), "since": 0}, 0, 0.0
    elif probe["timer_should_start"] and not since:
        since = now.timestamp()
        timer = {"at": iso_cn(now), "since": since}
    vp = rules.v13_volprice(cfg, red_minutes=red_minutes, **kw)
    try:
        store.set(VP_TIMER_KEY, timer)
    except Exception:
        pass
    vp.update({"same_period": sp, "timer": timer, "phase": phase,
               "quote_fresh": quote_fresh, "fresh": fresh,
               "not_ready": bool(vp.get("not_ready")), "vr_ready": bool(vp.get("vr_ready")),
               "basis": sp.get("basis"), "basis_key": sp.get("basis_key"),
               "updated_at": iso_cn(now)})
    return vp


def _v13_minutes_ctx(cfg, snap, minutes, vwap):
    """从分时序列推算：站稳 VWAP 分钟数 / 回踩 VWAP 不破 / 全程 VWAP 上方 / 振幅与反弹。"""
    rows = (minutes or {}).get("rows") or []
    v = normalize_volumes(rows)
    prices = [safe_float(r.get("price")) for r in rows]
    stable, above_all, pullback = 0, bool(prices), False
    avg_vol = (sum(v) / len(v)) if v else 0
    for i, p in enumerate(prices):
        if p > 0 and vwap > 0:
            if p > vwap:
                stable += 1
            else:
                stable = 0
                above_all = False
            if abs(p - vwap) / max(vwap, 1e-9) <= 0.001 and (v[i] if i < len(v) else 0) <= avg_vol * 0.8:
                pullback = True
    hi = max([p for p in prices if p > 0] or [0])
    lo = min([p for p in prices if p > 0] or [0])
    price = safe_float((snap or {}).get("price"), 0)
    amplitude = ((hi - lo) / lo * 100) if lo > 0 else 0.0
    bounce = ((price - lo) / lo * 100) if lo > 0 else 0.0
    return {"vwap_stable_minutes": stable, "above_vwap_always": above_all,
            "pullback_ok": pullback, "amplitude_pct": amplitude, "bounce_pct": bounce,
            "day_high": hi, "day_low_intraday": lo, "avg_vol": avg_vol}


def build_v13_context(cfg, *, snap=None, minutes=None, bars=None, ov=None, sent=None,
                      store=None, now=None, score=None, extra=None):
    """组装 v13 全部裁决上下文，供 run_once / app.py 直接 mctx.update() 使用。"""
    cfg = cfg if isinstance(cfg, dict) else {}
    now = now or now_cn()
    store = store or StateStore(cfg)
    snap, minutes, ov, sent = snap or {}, minutes or {}, ov or {}, sent or {}
    ex = extra if isinstance(extra, dict) else {}
    fresh = data_freshness(cfg, snap=snap, ov=ov, sent=sent, now=now)
    vp = fetch_volprice(cfg, snap, minutes, store, now, fresh)
    dyn = rules.dynamic_thresholds(overseas_daily_returns(cfg, store, now), cfg)
    live = ov.get("live") if isinstance(ov.get("live"), dict) else {}
    fstat = live.get("fetch_status") if isinstance(live.get("fetch_status"), dict) else {}
    macro = rules.v13_macro(ov, cfg, dyn=dyn, fstat=fstat,
                            score=score if score is not None else sent.get("score"),
                            fresh=fresh, now=now)
    prem = ex.get("premium") or fetch_premium(cfg, snap, now)
    premium = prem.get("premium") if isinstance(prem, dict) else None
    sp = vp.get("same_period") or {}
    vwap = safe_float(minutes.get("vwap"), 0) or _vwap_from_snapshot(snap) or 0
    price = safe_float(snap.get("price"), 0)
    mrows = _v13_minutes_ctx(cfg, snap, minutes, vwap)
    bars = bars or []
    prev_close = safe_float(snap.get("pre_close"), 0)
    prev_low = safe_float(ex.get("prev_low"), 0) or (safe_float(bars[-2].get("low")) if len(bars) >= 2 else 0)
    day_low = safe_float(snap.get("low"), 0) or safe_float(ex.get("day_low"), 0) or mrows["day_low_intraday"]
    pct = safe_float(snap.get("pct"), 0)
    loc = ex.get("location") if isinstance(ex.get("location"), dict) else {}
    reg = ex.get("regime") if isinstance(ex.get("regime"), dict) else {}
    pos = ex.get("position") if isinstance(ex.get("position"), dict) else {}
    plan_state = trade_plan_state(store, now)
    reversal = bool(mrows["amplitude_pct"] > safe_float(cfg.get("reversal_amplitude_pct", 5.0), 5.0)
                    and mrows["bounce_pct"] > safe_float(cfg.get("reversal_bounce_pct", 3.0), 3.0))
    ctx = {
        "now": now, "price": price, "vwap": vwap, "pct": pct,
        "day_low": day_low, "prev_low": prev_low,
        "prev_low_broken": bool(prev_low > 0 and day_low > 0 and day_low < prev_low),
        "cash": safe_float(pos.get("cash"), 0),
        "bounce_pct": ((price - day_low) / day_low * 100) if day_low > 0 else 0.0,
        "shrink_ok": bool(sp.get("shrink_ok")), "basis": sp.get("basis"),
        "bounce_ok": bool(day_low > 0 and price > day_low * (1 + safe_float(cfg.get("chase_bounce_pct", 0.5), 0.5) / 100)),
        "above_vwap": bool(price > 0 and vwap > 0 and price > vwap),
        "squeeze_blocked": bool(pct > safe_float(cfg.get("squeeze_index_pct", 3.0), 3.0)
                                and mrows["above_vwap_always"]),
        "vp_level": vp["level"], "macro_level": macro["level"],
        "premium": premium, "regime": reg.get("regime") or "shock",
        "pullback_ok": bool(mrows["pullback_ok"]),
        "vwap_stable_minutes": mrows["vwap_stable_minutes"],
        "location_factor": safe_float(loc.get("amount_factor"), 1.0),
        "location_high": bool(loc.get("high")), "location_low": bool(loc.get("low")),
        "reversal_exemption": reversal,
        "gap_up_block": bool(ex.get("gap_up_block")), "gap_down_block": bool(ex.get("gap_down_block")),
        "plan_state": plan_state,
    }
    tracks = rules.v13_tracks(cfg, ctx) if int(safe_float(cfg.get("track_mode_enabled", 1), 1)) == 1 else {}
    notes = ["动态共振：" + "；".join(dyn["notes"][:3]),
             "量价口径：" + "；".join(sp.get("notes") or [])[:220],
             "数据新鲜度：" + "；".join(fresh["notes"]),
             "折溢价率：" + str(prem.get("reason") or "—")]
    return {"vp13": vp, "macro13": macro, "freshness": fresh, "dyn": dyn,
            "v13_tracks": tracks, "premium": prem, "v13_same_period": sp,
            "v13_phase": market_phase(cfg, now), "v13_ctx": ctx,
            "v13_minutes_ctx": mrows, "v13_notes": notes}


# ── 信号—持仓绑定 / 分账 / 当日确认状态 ────────────────────────────────────
def trade_plan_state(store=None, now=None, cfg=None):
    """当日待确认交易计划与确认状态（date 不符自动重置）。"""
    cfg = cfg or {}
    store = store or StateStore(cfg)
    now = now or now_cn()
    today = rules.today_key(now)
    try:
        st = store.get(TRADE_PLAN_KEY, {}) or {}
    except Exception:
        st = {}
    if not isinstance(st, dict) or st.get("date") != today:
        st = {"date": today, "plans": [], "locked_track": "", "confirmed": False,
              "confirmed_plan_id": "", "updated_at": iso_cn(now)}
    st.setdefault("plans", [])
    return st


def _v13_plan_id(track, now):
    return "%s-%s-%s" % (rules.today_key(now), track, now.strftime("%H%M%S"))


def create_trade_plan(cfg, store, track_result, *, now=None, snap=None, vwap=None):
    """信号触发时只生成「待确认交易计划」，等待人工在券商 APP 确认。

    同一交易计划 30 分钟内不重复生成（也不重复推送）。
    """
    cfg = cfg if isinstance(cfg, dict) else {}
    store = store or StateStore(cfg)
    now = now or now_cn()
    tr = track_result if isinstance(track_result, dict) else {}
    plan = dict(tr.get("plan") or {})
    if not tr.get("allowed") or not plan:
        return None, "轨道未放行，不生成待确认交易计划"
    st = trade_plan_state(store, now, cfg)
    cd = safe_float(cfg.get("push_cooldown_minutes", 30), 30) * 60
    for p in st["plans"]:
        if (p.get("track") == plan.get("track") and
                now.timestamp() - safe_float(p.get("at_ts"), 0) < cd and
                p.get("status") in ("pending", "pushed")):
            return dict(p), "同一交易计划 30 分钟冷却中，不重复推送"
    pid = _v13_plan_id(str(plan.get("track") or "track1"), now)
    rec = {"plan_id": pid, "status": "pending", "at": iso_cn(now), "at_ts": now.timestamp(),
           "date": rules.today_key(now), "time": now.strftime("%H:%M"),
           "track": plan.get("track"), "tag": plan.get("tag"), "amount": plan.get("amount"),
           "trigger_price": plan.get("price"), "vwap": vwap if vwap is not None else plan.get("vwap"),
           "frozen_stop_line": plan.get("frozen_stop_line"),
           "stop_space_pct": plan.get("stop_space_pct"),
           "take_profit_pct": plan.get("take_profit_pct"),
           "take_profit_line": plan.get("take_profit_line"),
           "abs_stop_pct": plan.get("abs_stop_pct"), "premium": plan.get("premium"),
           "basis": plan.get("basis"), "checks": tr.get("checks") or [],
           "manual_confirm_required": True}
    st["plans"] = (st["plans"] + [rec])[-30:]
    st["updated_at"] = iso_cn(now)
    store.set(TRADE_PLAN_KEY, st)
    return rec, "已生成待确认交易计划（未锁定任何轨道，等待人工在券商APP成交后确认）"


def mark_plan_pushed(cfg, store, plan_id, *, now=None):
    st = trade_plan_state(store, now, cfg)
    for p in st["plans"]:
        if p.get("plan_id") == plan_id:
            p["status"] = "pushed"
            p["pushed_at"] = iso_cn(now or now_cn())
    store.set(TRADE_PLAN_KEY, st)
    return st


def confirm_trade_plan(cfg, store, plan_id, fill_price, fill_qty, *, now=None, force=False):
    """【确认已买入】：按实际成交价重算校验 → 绑定持仓 → 标记当日已确认。

    风控不达标时仍可记录为「人工强制单」（force=True），持仓卡标明人工强制。
    """
    cfg = cfg if isinstance(cfg, dict) else {}
    store = store or StateStore(cfg)
    now = now or now_cn()
    st = trade_plan_state(store, now, cfg)
    rec = next((p for p in st["plans"] if p.get("plan_id") == plan_id), None)
    if rec is None:
        return {"ok": False, "message": "未找到该交易计划"}
    plan = dict(rec)
    plan["price"] = safe_float(fill_price, 0) or plan.get("trigger_price")
    v = rules.v13_validate_fill(plan, fill_price, cfg)
    forced = bool(v["forced"])
    if forced and not force:
        return {"ok": False, "message": v["message"] + "；可勾选「人工强制记录」继续",
                "validation": v, "need_force": True}
    rec.update({"status": "confirmed", "fill_price": safe_float(fill_price, 0),
                "fill_qty": int(safe_float(fill_qty, 0)), "confirmed_at": iso_cn(now),
                "validation": v, "forced": forced})
    st["locked_track"] = str(rec.get("track") or "")
    st["confirmed"] = True
    st["confirmed_plan_id"] = plan_id
    st["updated_at"] = iso_cn(now)
    store.set(TRADE_PLAN_KEY, st)
    # 绑定持仓 / 分账（波段仓与做T底仓分开记账；当日买入 T+1 冻结）
    try:
        bind = store.get(POSITION_BINDINGS_KEY, {}) or {}
    except Exception:
        bind = {}
    bind = bind if isinstance(bind, dict) else {}
    q = int(safe_float(fill_qty, 0))
    band = {"plan_id": plan_id, "track": rec.get("track"),
            "tag": rec.get("tag"), "cost": safe_float(fill_price, 0), "qty": q,
            "frozen_stop_line": rec.get("frozen_stop_line"),
            "take_profit_line": rec.get("take_profit_line"),
            "take_profit_pct": rec.get("take_profit_pct"),
            "abs_stop_pct": rec.get("abs_stop_pct"), "forced": forced,
            "at": iso_cn(now), "date": rules.today_key(now)}
    bind["band"] = band
    bind["frozen_today_qty"] = int(safe_float(bind.get("frozen_today_qty"), 0)) + q
    bind["updated_at"] = iso_cn(now)
    store.set(POSITION_BINDINGS_KEY, bind)
    return {"ok": True, "message": ("人工强制单已记录（风控不达标仍可记录）：" + v["message"]
                                    if forced else "实际成交价风控校验通过，持仓已绑定"),
            "validation": v, "forced": forced, "binding": band,
            "locked_track": st["locked_track"],
            "note": "已确认买入，当天不再重复生成空仓建仓计划；清仓或止损后自动解绑"}


def ignore_trade_plan(cfg, store, plan_id, *, now=None):
    """【忽略/放弃本次】→ 解锁，可继续生成新的待确认计划。"""
    cfg = cfg if isinstance(cfg, dict) else {}
    store = store or StateStore(cfg)
    st = trade_plan_state(store, now, cfg)
    hit = False
    for p in st["plans"]:
        if p.get("plan_id") == plan_id and p.get("status") in ("pending", "pushed"):
            p["status"] = "ignored"
            p["ignored_at"] = iso_cn(now or now_cn())
            hit = True
    if hit and not st.get("confirmed"):
        st["locked_track"] = ""
        st["updated_at"] = iso_cn(now or now_cn())
    store.set(TRADE_PLAN_KEY, st)
    return {"ok": hit, "unlocked": bool(hit and not st.get("confirmed")),
            "message": "已忽略，解锁，可继续生成新的待确认计划" if hit else "计划不存在或已确认/已忽略"}


def bound_position_view(store=None, position=None, cfg=None, now=None):
    """持仓卡片：轨道标签 / 成本 / 份数 / 冻结止损 / 对应止盈 / 可用底仓 / 今日冻结份数。"""
    cfg = cfg or {}
    store = store or StateStore(cfg)
    pos = position if isinstance(position, dict) else {}
    qty = int(safe_float(pos.get("qty"), 0))
    try:
        bind = store.get(POSITION_BINDINGS_KEY, {}) or {}
    except Exception:
        bind = {}
    bind = bind if isinstance(bind, dict) else {}
    band = bind.get("band") if isinstance(bind.get("band"), dict) else {}
    frozen = int(safe_float(bind.get("frozen_today_qty"), 0))
    band_qty = int(safe_float(band.get("qty"), 0))
    # 波段仓 = 绑定轨道的持仓（含当日买入、T+1 冻结的部分）；
    # 可做T底仓 = 总份数 - 波段仓（波段仓未清仓前默认不做T）。
    # frozen_today_qty 只是波段仓中「今日买入」的展示量，绝不重复扣减，避免混账。
    t_base = max(0, qty - band_qty)
    track = str(band.get("track") or "")
    label = ("人工强制" if band.get("forced") else
             "轨道一" if track == "track1" else "未绑定")
    sell = rules.v13_sell_rules(track or None, cfg)
    return {"label": label, "track": track or "unbound", "cost": safe_float(band.get("cost"), pos.get("cost", 0)),
            "qty": qty, "band_qty": band_qty, "frozen_stop_line": band.get("frozen_stop_line"),
            "take_profit_line": band.get("take_profit_line"),
            "take_profit_pct": band.get("take_profit_pct"),
            "abs_stop_pct": band.get("abs_stop_pct"),
            "available_t_base_qty": t_base, "frozen_today_qty": frozen,
            "forced": bool(band.get("forced")), "plan_id": band.get("plan_id"),
            "sell_rules": sell, "notes": sell["notes"],
            "t_plus_one_note": "当日买入份数一律 T+1 冻结，不能拿来平T",
            "split_note": "波段仓（轨道一/二）与做T底仓分开记账；波段仓未清仓前默认不做T"}


def release_binding(cfg=None, store=None, *, now=None, reason="清仓/止损"):
    """清仓或止损后自动解绑，恢复空仓状态。"""
    cfg = cfg or {}
    store = store or StateStore(cfg)
    now = now or now_cn()
    try:
        bind = store.get(POSITION_BINDINGS_KEY, {}) or {}
    except Exception:
        bind = {}
    bind = bind if isinstance(bind, dict) else {}
    bind["band"] = {}
    bind["frozen_today_qty"] = 0
    bind["updated_at"] = iso_cn(now)
    bind["release_reason"] = reason
    store.set(POSITION_BINDINGS_KEY, bind)
    return {"ok": True, "message": "已自动解绑，恢复空仓状态（%s）" % reason}


def _main():
    p = argparse.ArgumentParser()
    p.add_argument("--once", action="store_true")
    p.add_argument("--loop", action="store_true")
    p.add_argument("--force", action="store_true")
    p.add_argument("--interval", type=int, default=300)
    a = p.parse_args()
    c = load_config()
    if a.loop:
        s = start_scheduler(c, a.interval)
        if s is None:
            try:
                while True:
                    run_once(cfg=c, trigger="loop")
                    time.sleep(a.interval)
            except KeyboardInterrupt:
                pass
        else:
            try:
                while True:
                    time.sleep(1)
            except KeyboardInterrupt:
                s.shutdown(wait=False)
    else:
        print(json.dumps(run_once(cfg=c, force=a.force, trigger="cli"), ensure_ascii=False, indent=2))


if __name__ == "__main__":
    _main()
