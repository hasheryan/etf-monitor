# -*- coding: utf-8 -*-
"""信号互斥 / 做T时间铁律 / 止盈止损绝对防线 / 方向闸门（纯规则层，仅标准库）。

优先级：P0 止盈止损清仓 > 做T；P0.5 资金流否决 + 日线方向过滤（v3 新增）；
P0.4 宏观与新闻风控双刹车（v6）；P0.4-B 买点分级窗口（v7：空仓建仓 / 底仓做T）；
P0.4-C 单边逼空屏蔽；P0.4-D 最小买入金额 3000（v8）；P0.4-E 跳空自动战术（v8）；
P0.4-F 结构防线最终校验（v9）：绝对止损线必须严格 < 现价，否则静默买点、禁止接飞刀；
P0.4-G 防动态追跌（v9.1）：现价须 > 今日低点且自今低反弹 > 0.5%，否则静默买入信号；
P1 安全区间开区间；P2 当日任一波段信号全天禁做T；
P3 单日动作锁；P4 波段窗口 10:00-14:50；P5 做T首动作仅上午、闭环仅下午；
P6 正T/反T每日各 1 次。状态由调用方以 dict 传入，本模块不读写文件、不联网。

v7 买点分级（严格按「可用底仓数量」分流，两套窗口互斥）：
  底仓 == 0 → 空仓建仓（只做隔夜）：仅 14:15-14:50，且尾盘需站上当日绝对最低点。
  底仓 >  0 → 底仓做T（日内闭环）：新发起的正T低吸仅 10:00-11:30；
               下午「闭环配对接回」属配对必需动作，不算新发起，仍按 P5 放行。
  指数涨幅 > +3% 且价格一直运行在 VWAP 上方 → 全天屏蔽空仓建仓，防踏空追高。

market_context 由 bot.build_market_context() 传入（已联网取数），本模块只做裁决：
  fundflow_veto    : 净流出 > 1.5 亿且现价跌破 VWAP → 静默买点 / 正T低吸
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
FUND_VETO_NOTE = ("🛡️ 资金流否决器（v8）：只有「主力净流出额 > 1.5 亿元」且「现价跌破当日 VWAP」"
                  "双条件同时成立才否决买点/低吸；小额流出或价格强硬站在 VWAP 上方一律放行。")
DAILY_FILTER_NOTE = "📉 日线方向向下（跌破昨日均价 + 日线资金偏空）时，日内不做多。"
STRUCTURE_NOTE = ("🧱 结构止损（v9）：今低 < 昨低 → 昨撑已破，只准用今低作支撑基准，严禁昨低；"
                  "今低 >= 昨低 → 今日撑住，用昨低更安全。绝对止损线 = 基准 - 2 个最小变动价位；"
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
# ── v8 常量 ──
MIN_AMOUNT_NOTE = ("💵 最小买入金额（防手续费陷阱）：最终建议买入金额 < 3000 元 → "
                   "强制静默，不推送任何买入信号（利润无法覆盖手续费或止损空间过大）。")
MIN_AMOUNT_UI = "⚠️ 建议买入额低于3000元，利润无法覆盖手续费或止损空间过大，已放弃交易。"
GAP_NOTE = ("🕘 跳空自动防守（纯后台，无 UI 警告）：高开 > +2% → 防追高（建仓推迟至 14:15 后、"
            "需现价回落 VWAP 下方 + 缩量）；低开 < -2% → 防接飞刀（14:15 后需极度缩量企稳）；"
            "两种模式全天禁止正T低吸。触发当天微信推送附带【跳空应对】说明。")
REVERSAL_NOTE = ("🔄 短期极值反转豁免（防踏空 V 反转）：判定为下跌期禁止做多时，若当日振幅 > 5% "
                 "且最新价自当日最低点反弹 > 3%，则临时解除封印，允许 14:15 后建仓，推送附【极值反转豁免】。")
GAP_MSG = "【跳空应对】今日跳空%+.2f%%，已自动调整战术/推迟建仓窗口并提高阈值。"
REVERSAL_TAG = "【极值反转豁免】"
# ── v9 常量：结构防线最终校验 ──
STOP_CHECK_NOTE = ("🧱 结构防线最终校验（v9 防接飞刀）：发出买入信号前强制检查"
                   "「绝对止损线 < 当前现价」；若止损线 >= 现价（下跌动能极强、结构已破坏），"
                   "买点强制静默。今低 < 昨低时严禁拿昨低当支撑，避免止损线高于现价。")
STOP_CHECK_UI = "⚠️ 绝对止损线 ≥ 现价，结构已破坏，已强制静默买点（禁止接飞刀）。"
# ── v9.1 防动态追跌 ──
CHASE_LOG = "防范单边下跌，现价距今日低点过近，已静默信号"
CHASE_GUARD_NOTE = ("🛑 防动态追跌（v9.1）：今日最低点盘中实时下移，发出买入信号前必须校验"
                    "「现价 > Today_Low」且「自今低反弹 > 0.5%」；贴着最低点或刚跌破即强制静默。"
                    "建仓瞬间把支撑基准/止损线冻结写入持仓记录，后续结构止损只比冻结防线，绝不随实时今低变化。")
CHASE_GUARD_UI = "⚠️ 防范单边下跌，现价距今日低点过近，已静默信号（禁止接飞刀）。"

# ── v10 外围联动风控（全天候动态，取代死板隔夜判定） ──
OVERSEAS_HIGH_MSG = ("⚠️ 外围出现极端暴跌（当前纳指期指%s），触发高危风控，"
                     "今日买入信号已暂停。")
OVERSEAS_DEGRADE_TAG = "【外围承压·逆势独立】"
OVERSEAS_NOTE = (
    "🌍 外围分级联动风控（v10 全天候动态）：9:00 抓隔夜 SOX 收盘作早盘底色（不触发硬规则）；"
    "10:00-14:50 按盘中实时数据分三级——"
    "【高危】纳指期指 < -2.5% / 费半期指·英伟达 < -5.0% / 日韩核心半导体 < -3.0% → 当天静默全部买入信号；"
    "【降级】跌幅落在较低区间 → 不封杀，但建仓须同时满足极度地量（量能 < 20 日均量 40%）+ "
    "价格严格运行在 VWAP 上方 + 主力资金净流入，放行后推送附【外围承压·逆势独立】；"
    "【忽略】未达降级标准 → 完全不影响国内买点。任一指标不可用时跳过该项判定，绝不误杀。")


# ── v12 三态红绿灯风控（01 行情看板 UI 极简重构配套，纯计算） ──
LIGHT_RED, LIGHT_YELLOW, LIGHT_GREEN = "red", "yellow", "green"
LIGHT_ICON = {"red": "🔴", "yellow": "🟡", "green": "🟢"}
LIGHT_LABEL = {"red": "强制静默", "yellow": "降级提门槛", "green": "正常放行"}
# v12.5 状态切换日志：中文灯名与严重度排序（数字越大越危险）
LIGHT_CN = {"red": "红灯", "yellow": "黄灯", "green": "绿灯"}
LIGHT_RANK = {"green": 0, "yellow": 1, "red": 2}
ENV_STRESS_TAG = "【环境承压】"

# v12.5：全天实时动态刷新与降级。旧版把「盘中触发红灯」写入当日锁定后整天解不开，
# 13:00 外围拉回仍死锁红灯、13:30 恶化也无法实时反映。现在裁决只认「本轮最新数据」，
# 状态切换时由 bot.sync_macro_light() 落库一行带时间戳的日志（Supabase KV / 本地 JSON）。
# ── v12.6 基于历史分位的位置感知（Location Awareness） ──
LOC_WINDOW_DAYS = 250                 # 观察窗口：过去 250 个交易日收盘价
LOC_HIGH_PCT = 80.0                   # ≥80% 分位 → 高位区
LOC_LOW_PCT = 20.0                    # ≤20% 分位 → 低位区
LOC_HIGH_FACTOR = 0.5                 # 高位区：建议买入金额 × 0.5（仓位减半）
LOC_LOW_BET_RATIO = 0.3               # 低位博弈：仓位限制 30%
LOC_BET_DROP_PCT = -2.0               # 低位博弈：单日跌幅 > 2%
LOC_HIGH_WARN = "【⚠️ 历史高位区域，谨防高位诱多，已强制减半仓位】"
LOC_LOW_BET_TAG = "【💎 历史低位博弈，胜率较高】"
LOC_NO_DATA_NOTE = "数据不足，按中位处理"
LOCATION_NOTE = (
    "📍 位置感知（v12.6）：当前价在过去 250 个交易日收盘价中的百分位，≥80% 高位区"
    "（买点金额强制 ×0.5，推送附【⚠️ 历史高位区域，谨防高位诱多，已强制减半仓位】）；"
    "≤20% 低位区（下跌期封印新增豁免：单日跌幅 >2% 且尾盘极度缩量时，"
    "允许触发一次【低位博弈】买点，仓位限制 30%，推送标签【💎 历史低位博弈，胜率较高】）；"
    ">20% 且 <80% 中位区完全不做特殊干预，按原有仓位比例与止盈止损规则执行，推送不加后缀。"
    "数据不足 250 天一律按中位区处理并显示「数据不足，按中位处理」。")


DYNAMIC_NOTE = (
    "🚦 全天实时动态刷新（v12.5）：每一轮巡检 / 页面重绘都按「本轮最新外围涨跌幅」重新裁决，"
    "绝不记住早盘的旧红灯。外围拉回脱离极值/共振 → 红→黄/绿并重新允许寻找买点；"
    "盘中再度恶化跌破阈值 → 绿/黄→红并立即掐断全部买入信号。仅「连最后收盘价都拿不到」的"
    "数据全盲区才保守沿用上一次红灯（防瞎眼交易），数据恢复即刻重新裁决。"
    "每次状态切换写入一行 [HH:MM] 时间戳日志，UI 总控横幅下方与折叠面板均可查。")
# 卡片2「主力资金」v12.8 动态阈值：60 日日均净流出额 × 倍数（旧固定金额仅作兼容常量）
FUND_LIGHT_RED_OUTFLOW = 300000000.0      # 旧版固定 3.0 亿（v12.8 起不再参与判定）
FUND_LIGHT_YELLOW_OUTFLOW = 100000000.0   # 旧版固定 1.0 亿（v12.8 起不再参与判定）
FUND_HIST_RED_MULT = 2.5                  # 红灯：日均净流出额 × 250% 且破 VWAP
FUND_HIST_YELLOW_MULT = 1.5               # 黄灯：日均净流出额 × 150% 且破 VWAP
FUND_DEGRADE_MSG = "主力数据缺失，转为数据盲区防守，需极度缩量才可交易"
FUND_HIST_MISSING = ("60日资金流历史不可得，无法计算动态阈值，"
                     "保守降级黄灯（需极度缩量 + 结构脱离今日前低才可交易）")
# 卡片1「国内新闻情绪」阈值
SENT_LIGHT_RED = -0.8                     # 情绪 < -0.8 → 红灯
SENT_LIGHT_YELLOW = -0.5                  # -0.8 ~ -0.5 → 黄灯
BANNER_RED = "🚫 今日买入信号已暂停（含建仓与正T低吸）"
BANNER_YELLOW = "⚠️ 风控承压：仅允许极度缩量的独立/做T信号"
BANNER_GREEN = "✅ 环境安全：早盘留意做T信号，尾盘留意建仓信号"
# v12.2 数据盲区防守：仅【外围】接口失败仍强制红灯（防瞎眼交易）；
# v12.8 起【主力资金】获取失败改为降级黄灯 + 苛刻条件，不再红灯静默。
# 以下两个常量仅为兼容旧断言保留，已不参与主力资金卡片判定。
DATA_BLIND_MSG = "数据获取失败，强制静默"
DATA_BLIND_OV = "外围数据获取失败（%s）→ 数据盲区防守，" + DATA_BLIND_MSG
DATA_BLIND_FUND = "主力资金数据获取失败 / 显示「不可用」→ 数据盲区防守，" + DATA_BLIND_MSG
BANNER_BLIND = "🚫 数据获取失败，强制静默（含建仓与正T低吸）"
# v12.3：收盘后 / 非交易日资金流接口按时段关闭属正常现象，不盲目红灯。
# 由数据层 fetch_fundflow() 明确确认并写入 closed / market_phase，规则层只认该契约字段。
FUND_CLOSED_OK = "已收盘 / 非交易时段：资金流接口按时段正常关闭（非盘中数据盲区），不触发强制静默"
# ══════════════════════════════════════════════════════════════════
# v12.4：外围「极值触发 + 共振触发」双机制判定（纯计算、不联网、不看交易时段）
#   修复 v12.3 致命 Bug：卡片1 原读 overseas_tier()，而它带 10:00-14:50 时间窗口，
#   收盘后 / 盘前一律 level="off" → 外围 -5% 暴跌却显示绿灯「环境安全」。
#   本组判定只看「有没有涨跌幅数据」（含 last_close 最后收盘价），有数据就裁决，
#   供卡片1 / 总控横幅 / 折叠面板 / 买入静默共用同一份结果，彻底消除 UI 与后台脱节。
#   阈值全部可由 config.json 覆盖，未配置时用下列默认值。
# ══════════════════════════════════════════════════════════════════
CONS_EXTREME_US = -6.0          # 费半期指 / 英伟达 / 隔夜SOX 跌幅 > 6.0% → 极值红灯
CONS_EXTREME_ASIA = -5.0        # 日经225 / 韩国KOSPI 跌幅 > 5.0% → 极值红灯
CONS_HIGH = {                   # 共振高危线：≥2 项同时跌破 → 系统性崩盘红灯
    "sox_pct": -3.0,            # SOX 隔夜
    "nq_pct": -2.0,             # 纳指期指
    "nvda_pct": -3.5,           # 英伟达夜盘
    "nikkei_pct": -2.5,         # 日经225
    "kospi_pct": -2.5,          # 韩国KOSPI
}
CONS_MID_HI = -5.0              # 黄灯：中等跌幅区间下沿（费半 -3.0% ~ -5.0%）
CONS_MID_LO = -3.0              #                          上沿
CONS_RESONANCE_MIN = 2          # 共振至少触发的条件数
CONS_LABELS = {"sox_pct": "隔夜SOX", "nq_pct": "纳指期指", "nvda_pct": "英伟达",
               "nikkei_pct": "日经225", "kospi_pct": "韩国KOSPI",
               "sox_fut_pct": "费半期指"}
LIGHT_NOTE = (
    "🚦 三态红绿灯总控（v12.4）：【宏观与外围】采用「极值 + 共振」双机制：极值="
    "费半期指/英伟达/隔夜SOX 跌>6.0% 或 日经/KOSPI 跌>5.0%；共振="
    "SOX隔夜>3.0% / 纳指期指>2.0% / 英伟达>3.5% / 日经>2.5% / KOSPI>2.5% 中≥2项；"
    "叠加国内新闻情绪 < -0.8 红灯；仅 1 项共振触发或费半中等跌幅或情绪 -0.8~-0.5 黄灯。"
    "判定只看涨跌幅数据（含最后收盘价 last_close），收盘后/盘前同样生效，不再受时间窗口误伤；"
    "只有连最后收盘价都拿不到的 failed 项才走数据盲区防守（强制红灯）。"
    "【主力资金 v12.8】每日取过去60个交易日主力净额的绝对值求日均净流出额："
    "当日实时净流出 > 日均×250% 且破 VWAP 红灯、> 日均×150% 且破 VWAP 黄灯（须极度缩量+结构脱离今日前低）、"
    "未达黄灯线或净流入 绿灯；数据获取失败/显示不可用/非交易时段一律降级【黄灯】，"
    "严禁红灯静默（不再使用 1.0亿/3.0亿 固定阈值），卡片下方动态展示当前红/黄灯阈值数字。"
    "【结构防跌】仅红绿两态，创新低或距今低反弹 <0.5% 为红灯，VWAP 仅作展示不参与判定。"
    "任一红灯静默全部空仓建仓与正T低吸（反T高抛卖出不受限）；仅黄灯时建仓需极度苛刻、"
    "做T正常执行但推送附【环境承压】；全绿按早盘做T / 尾盘建仓时间铁律执行。")


def overseas_pct_text(v):
    """统一的外围涨跌幅展示：None → —，其余带符号两位小数。"""
    try:
        if v is None or v == "":
            return "—"
        return "%+.2f%%" % float(v)
    except Exception:
        return "—"


def _cmp_pct(v, thr):
    """整数化百分比比较（v < thr），专治 -3.00 / -3.0000001 这类边界误放行。"""
    try:
        return int(round(float(v) * 100)) < int(round(float(thr) * 100))
    except Exception:
        return False


def _in_band(v, hi, lo):
    """跌幅落在 [hi, lo] 区间（hi 更负，如 -2.5% ~ -1.5%），整数化避免边界误判。"""
    try:
        x = int(round(float(v) * 100))
        return int(round(float(hi) * 100)) <= x <= int(round(float(lo) * 100))
    except Exception:
        return False


def overseas_tier(ov, cfg, now=None, locked=False):
    """分级联动风控（纯计算、不联网）：high / degrade / ignore / off。

    高危（当天静默全部买入）：纳指期指 < -2.5%；费半期指/英伟达 < -5.0%；
        日韩核心半导体指数 < -3.0%。
    降级（不封杀，建仓条件变苛刻）：上述指标分别落在 -2.5~-1.5%、
        -5.0~-3.0%、-3.0~-2.0% 区间。
    忽略：未达降级标准，完全不影响国内买点判定。
    任一指标不可用即跳过该项；窗口外（<10:00 或 >14:50）不执行。
    """
    now = now or now_cn()
    o = ov if isinstance(ov, dict) else {}
    live = o.get("live") if isinstance(o.get("live"), dict) else {}
    enabled = int(_as_float(cfg.get("overseas_enabled", 1), 1)) == 1
    a = _hhmm(cfg.get("overseas_morning_end", "10:00"))
    b = _hhmm(cfg.get("overseas_intraday_end", "14:50"))
    m = minutes_of(now)
    in_window = a <= m <= b
    high_nq = _as_float(cfg.get("overseas_high_nq_pct", -2.5), -2.5)
    high_us = _as_float(cfg.get("overseas_high_us_pct", -5.0), -5.0)
    high_asia = _as_float(cfg.get("overseas_high_asia_pct", -3.0), -3.0)
    low_nq = _as_float(cfg.get("overseas_degrade_nq_pct", -1.5), -1.5)
    low_us = _as_float(cfg.get("overseas_degrade_us_pct", -3.0), -3.0)
    low_asia = _as_float(cfg.get("overseas_degrade_asia_pct", -2.0), -2.0)
    high_hits, deg_hits = [], []
    # 美股夜盘：纳指期指
    nq = live.get("nq_pct")
    if nq is not None:
        if _cmp_pct(nq, high_nq):
            high_hits.append("纳指期指 %s（高危线 %s）" %
                             (overseas_pct_text(nq), overseas_pct_text(high_nq)))
        elif _in_band(nq, high_nq, low_nq):
            deg_hits.append("纳指期指 %s（降级区间 %s ~ %s）" %
                            (overseas_pct_text(nq), overseas_pct_text(high_nq),
                             overseas_pct_text(low_nq)))
    # 美股夜盘：费半期指 / 英伟达
    for key, label in (("sox_fut_pct", "费半期指"), ("nvda_pct", "英伟达")):
        v = live.get(key)
        if v is None:
            continue
        if _cmp_pct(v, high_us):
            high_hits.append("%s %s（高危线 %s）" %
                             (label, overseas_pct_text(v), overseas_pct_text(high_us)))
        elif _in_band(v, high_us, low_us):
            deg_hits.append("%s %s（降级区间 %s ~ %s）" %
                            (label, overseas_pct_text(v), overseas_pct_text(high_us),
                             overseas_pct_text(low_us)))
    # 亚洲联动：日经 / KOSPI / 日韩核心半导体股
    for key, label in (("nikkei_pct", "日经225"), ("kospi_pct", "韩国KOSPI"),
                       ("hynix_pct", "SK海力士"), ("tokyo_electron_pct", "东京电子")):
        v = live.get(key)
        if v is None:
            continue
        if _cmp_pct(v, high_asia):
            high_hits.append("%s %s（高危线 %s）" %
                             (label, overseas_pct_text(v), overseas_pct_text(high_asia)))
        elif _in_band(v, high_asia, low_asia):
            deg_hits.append("%s %s（降级区间 %s ~ %s）" %
                            (label, overseas_pct_text(v), overseas_pct_text(high_asia),
                             overseas_pct_text(low_asia)))
    has_live = any(live.get(k) is not None for k in
                   ("nikkei_pct", "kospi_pct", "nq_pct", "sox_fut_pct", "nvda_pct",
                    "hynix_pct", "tokyo_electron_pct"))
    if locked or (enabled and in_window and has_live and high_hits):
        level = "high"
    elif not enabled or not in_window or not has_live:
        level = "off"
    elif deg_hits:
        level = "degrade"
    else:
        level = "ignore"
    label = {"high": "高危·强制静默", "degrade": "降级·苛刻放行",
             "ignore": "忽略·正常噪音", "off": "窗口外/无数据/未启用"}[level]
    reasons = high_hits + deg_hits
    reason = "；".join(reasons)
    if not reason:
        reason = ("今日高危已锁定" if locked else
                 "外围实时数据不可用或不在分级窗口，跳过分级判定（不影响国内买点）"
                 if level == "off" else "外围跌幅未达降级标准，国内买点不受影响")
    return {"enabled": enabled, "in_window": in_window, "level": level, "label": label,
            "high": level == "high", "degrade": level == "degrade",
            "ignore": level == "ignore", "locked": bool(locked),
            "high_hits": high_hits, "degrade_hits": deg_hits,
            "reasons": reasons, "reason": reason,
            "nq_pct": nq, "window": "%s-%s" % (_clock(a), _clock(b))}


def _cons_cfg(cfg):
    """v12.4 共振/极值阈值：全部可由 config.json 覆盖，未配置用模块常量。"""
    cfg = cfg if isinstance(cfg, dict) else {}
    def g(k, d):
        return _as_float(cfg.get(k, d), d)
    return {
        "ext_us": g("consensus_extreme_us_pct", CONS_EXTREME_US),
        "ext_asia": g("consensus_extreme_asia_pct", CONS_EXTREME_ASIA),
        "high": {k: g("consensus_high_" + k, v) for k, v in CONS_HIGH.items()},
        "mid_hi": g("consensus_mid_hi", CONS_MID_HI),
        "mid_lo": g("consensus_mid_lo", CONS_MID_LO),
        "min": max(2, int(g("consensus_resonance_min", CONS_RESONANCE_MIN))),
    }


def _cons_le(v, thr):
    """整数化「v <= thr」：跌到 -2.50% 即算触发，专治 -2.5000001 边界误放行。"""
    try:
        return int(round(float(v) * 100)) <= int(round(float(thr) * 100))
    except Exception:
        return False


def overseas_consensus(ov, cfg=None, fstat=None, locked=False, now=None):
    """v12.4 外围红灯/黄灯/绿灯「极值 + 共振」双机制裁决（纯计算、不联网）。

    红灯（满足其一即红灯）：
      ① 极值（单兵核弹）：费半期指/英伟达/隔夜SOX 跌破 ext_us(-6.0%)，
         或 日经225/韩国KOSPI 跌破 ext_asia(-5.0%)；
      ② 共振（系统性崩盘）：sox<-3.0 / nq<-2.0 / nvda<-3.5 / nikkei<-2.5 /
         kospi<-2.5 这 5 项中 ≥ min(2) 项同时跌破；
      ③ 当日外围高危已锁定（run_once 落库的 OVERSEAS_HIGH_KEY）。
    黄灯（未触发红灯时，满足其一）：
      ① 共振条件只有 1 项被触发（单市场波动，不封杀）；
      ② 隔夜SOX/费半跌幅落在 -3.0% ~ -5.0% 中等区间且无其它指数共振；
      ③ 国内新闻情绪 -0.5 ~ -0.8（由 traffic_lights 叠加）。
    绿灯：其余（正常噪音，避免错杀 A 股独立行情）。

    关键：只要 5 项里有任何有效数值（ok / last_close 最后收盘价）就执行裁决，
    完全不看交易时段；仅「连最后收盘价都拿不到」的 failed 项被排除，
    由调用方按「数据盲区防守」处理。这样收盘后 / 盘前外围暴跌也能正常亮红灯。

    v12.4 尾盘解锁：14:15-14:50 内若当前实时数据已脱离「极值/共振」区间
    （外围大幅拉回），忽略「当日高危锁定」，把红灯降级为黄灯（不是绿灯），
    保留苛刻条件，给 A 股尾盘一次抄底机会。数据盲区 failed 不参与解锁。

    v12.5 全天动态刷新：只要本轮有有效数值（ok / last_close），就完全按本轮数据
    重新裁决，绝不因为早盘触发过红灯而死锁；locked 只在「连最后收盘价都拿不到」
    的全盲区时保守沿用上一次红灯（防瞎眼交易），数据一恢复立即重新裁决。
    """
    cfg = cfg if isinstance(cfg, dict) else {}
    fstat = fstat if isinstance(fstat, dict) else {}
    o = ov if isinstance(ov, dict) else {}
    night = o.get("night") if isinstance(o.get("night"), dict) else {}
    live = o.get("live") if isinstance(o.get("live"), dict) else {}
    raw = {
        "sox_pct": night.get("sox_pct"),
        "nq_pct": live.get("nq_pct"),
        "nvda_pct": live.get("nvda_pct"),
        "nikkei_pct": live.get("nikkei_pct"),
        "kospi_pct": live.get("kospi_pct"),
        "sox_fut_pct": live.get("sox_fut_pct"),
    }
    # failed = 连「最后收盘价」都拿不到 → 排除，绝不参与裁决、绝不透出旧数值
    vals = {}
    for k, v in raw.items():
        if str(fstat.get(k) or "") == "failed":
            continue
        if isinstance(v, (int, float)) and not isinstance(v, bool) and v == v:
            vals[k] = float(v)

    c = _cons_cfg(cfg)
    P, L = overseas_pct_text, CONS_LABELS
    red_hits, yellow_hits = [], []
    extreme_hits, high_hits, mid_hits = [], [], []
    ext_keys = []

    # ① 极值触发（单兵核弹，防单一市场突发黑天鹅）
    for k in ("sox_fut_pct", "nvda_pct", "sox_pct"):
        v = vals.get(k)
        if v is not None and _cons_le(v, c["ext_us"]):
            extreme_hits.append("%s %s 跌幅超过极值线 %s" % (L[k], P(v), P(c["ext_us"])))
            ext_keys.append(k)
    for k in ("nikkei_pct", "kospi_pct"):
        v = vals.get(k)
        if v is not None and _cons_le(v, c["ext_asia"]):
            extreme_hits.append("%s %s 跌幅超过极值线 %s" % (L[k], P(v), P(c["ext_asia"])))
            ext_keys.append(k)
    if extreme_hits:
        red_hits.append("极值触发红灯（单兵核弹）：" + "；".join(extreme_hits))

    # ② 共振触发（≥N 项同时跌破各自高危线 → 系统性风险）
    high_hits = [(k, v) for k, v in vals.items()
                 if k in c["high"] and _cons_le(v, c["high"][k])]
    if len(high_hits) >= c["min"]:
        _names = "、".join(L[k] for k, _ in high_hits)
        _detail = "、".join("%s %s" % (L[k], P(v)) for k, v in high_hits)
        red_hits.append("%s 共振下跌，触发红灯（%d 项跌幅超各自高危线：%s）"
                        % (_names, len(high_hits), _detail))

    # ── v12.4 尾盘解锁（14:15-14:50）：盘中红灯但外围大幅拉回，脱离极值/共振区间 ──
    now = now or now_cn()
    _ta = _hhmm(cfg.get("overseas_tail_unlock_open", "14:15"))
    _tb = _hhmm(cfg.get("overseas_tail_unlock_close", "14:50"))
    _m = minutes_of(now)
    _okday, _ = is_trading_day(now)
    in_tail = bool(_okday and _ta <= _m <= _tb)
    tail_on = int(_as_float(cfg.get("overseas_tail_unlock_enabled", 1), 1)) == 1
    live_red = bool(extreme_hits) or len(high_hits) >= c["min"]
    # 必须有有效数据（含 last_close）、当日确实触发过红灯（locked）、且当前实时数据
    # 已脱离极值/共振区间，才允许「尾盘解锁」。
    # v12.5 修正：不能只因处于 14:15-14:50 就把全天正常绿灯无差别压成黄灯，
    # 也不能覆盖「仅 1 项共振」的真实黄灯成因；解锁仅针对「当日曾红灯」的降级。
    tail_unlocked = bool(tail_on and in_tail and vals and locked and not live_red)

    # ③ 当日高危锁定：v12.5 起不再造成「盘中红死锁」。
    # 只有「连最后收盘价都拿不到」的全盲区（vals 为空）才保守沿用上一次红灯；
    # 只要本轮有有效数值就按本轮实时数据重新裁决（红→黄/绿 / 绿→红都允许）。
    # 尾盘解锁窗口内同样忽略锁定，避免「卡片黄灯、后台仍静默」的新脱节。
    if locked and not tail_unlocked and not vals:
        red_hits.append("外围数据全盲区：沿用上一次红灯（数据恢复后立即重判，非当日死锁）")

    # ④ 黄灯（未触发红灯时）
    high_keys = {k for k, _ in high_hits}
    mid_hits = [(k, v) for k, v in vals.items()
                if k in c["high"] and k not in high_keys
                and c["mid_hi"] <= v <= c["mid_lo"]]
    if not red_hits:
        if len(high_hits) == 1:
            k, v = high_hits[0]
            if k == "sox_pct" and c["mid_hi"] <= v <= c["mid_lo"]:
                yellow_hits.append("隔夜SOX %s 处于 %.1f%% ~ %.1f%% 中等跌幅区间且无其它指数共振，"
                                   "触发黄灯（降级提门槛）" % (P(v), c["mid_hi"], c["mid_lo"]))
            else:
                yellow_hits.append("仅 %s %s 单一条件触发高危线，未形成共振，"
                                   "触发黄灯（降级提门槛）" % (L[k], P(v)))
        elif mid_hits:
            _md = "、".join("%s %s" % (L[k], P(v)) for k, v in mid_hits)
            yellow_hits.append("%s 处于中等跌幅区间（%.1f%% ~ %.1f%%）且无其它指数共振，"
                               "触发黄灯（降级提门槛）"
                               % (_md, c["mid_hi"], c["mid_lo"]))
    # 尾盘解锁：强制降级为黄灯（不是绿灯），保留「极度缩量+站上VWAP+资金流入」苛刻条件
    if tail_unlocked and not red_hits:
        yellow_hits.append("尾盘 %s-%s 窗口：外围已脱离极值/共振区间，红灯降级为黄灯"
                           "（保留苛刻条件，给 A 股尾盘一次抄底机会）"
                           % (_clock(_ta), _clock(_tb)))

    level = LIGHT_RED if red_hits else LIGHT_YELLOW if yellow_hits else LIGHT_GREEN
    hits = red_hits + yellow_hits
    if hits:
        reason = "；".join(hits)
    elif not vals:
        reason = "外围 5 项指标均无有效数值（连最后收盘价都拿不到）→ 交由数据盲区防守"
    else:
        reason = "外围 5 项指标未达极值 / 共振 / 中等阈值，国内买点正常放行"

    trigger_labels = sorted(set([L[k] for k in ext_keys] +
                                [L[k] for k, _ in high_hits] +
                                [L[k] for k, _ in mid_hits]))
    return {
        "level": level, "red": level == LIGHT_RED, "yellow": level == LIGHT_YELLOW,
        "green": level == LIGHT_GREEN, "locked": bool(locked),
        "lock_effective": bool(locked and not tail_unlocked and not vals),
        "decision_basis": "live" if vals else "blind",
        "red_hits": red_hits, "yellow_hits": yellow_hits, "hits": hits,
        "reason": reason, "trigger_labels": trigger_labels,
        "extreme_hits": extreme_hits,
        "high_hits": [{"key": k, "label": L[k], "pct": v, "threshold": c["high"][k]}
                      for k, v in high_hits],
        "mid_hits": [{"key": k, "label": L[k], "pct": v} for k, v in mid_hits],
        "indexes": {k: v for k, v in vals.items() if k in L},
        "data_ok": bool(vals),
        "tail_unlocked": tail_unlocked, "in_tail_window": in_tail,
        "tail_window": "%s-%s" % (_clock(_ta), _clock(_tb)), "live_red": live_red,
        "thresholds": {"ext_us": c["ext_us"], "ext_asia": c["ext_asia"],
                       "high": dict(c["high"]), "min": c["min"]},
    }


def light_transition_text(prev, cur, now=None, reason=""):
    """v12.5 状态切换日志单行文案（纯计算、不联网、不读写状态）。

    同一灯态或无有效旧状态 → 返回 ""；发生切换 → 例如：
      "[13:45] 外围情绪修复，宏观风控由红灯降级为绿灯，已重新允许寻找买点（…）"
      "[13:30] 外围风险恶化，宏观风控由绿灯升级为红灯，已掐断当天全部买入信号（…）"
    """
    if prev not in LIGHT_RANK or cur not in LIGHT_RANK or prev == cur:
        return ""
    now = now or now_cn()
    stamp = "[%s]" % now.strftime("%H:%M")
    a, b = LIGHT_CN[prev], LIGHT_CN[cur]
    detail = str(reason or "").replace("\n", " ").strip()
    # v15：升级归因必须与实际命中一致。外围指标未触发极值/共振时，
    # 严禁写「外围风险恶化」；正确写「新闻情绪数据超时/未知，触发黄灯盲区防守；
    # 外围指标未触发极值/共振」，避免卡片标题说新闻超时、底部日志说外围恶化。
    _ov_hit = any(k in detail for k in ("固定极值", "动态共振", "共振触发", "极值触发", "共振下跌"))
    _news_unknown = any(k in detail for k in ("新闻情绪数据", "超时/未知", "按未知"))
    if LIGHT_RANK[cur] < LIGHT_RANK[prev]:
        head = "外围情绪修复，宏观风控由%s降级为%s" % (a, b)
        act = "已重新允许寻找买点" if cur == LIGHT_GREEN else "改为苛刻放行"
    elif _news_unknown and not _ov_hit:
        head = "新闻情绪数据超时/未知，触发黄灯盲区防守；外围指标未触发极值/共振（由%s升级为%s）" % (a, b)
        act = "已提高建仓门槛" if cur == LIGHT_YELLOW else "已掐断当天全部买入信号"
    else:
        head = "外围风险恶化，宏观风控由%s升级为%s" % (a, b)
        act = "已掐断当天全部买入信号" if cur == LIGHT_RED else "已提高建仓门槛"
    if len(detail) > 90:
        detail = detail[:90] + "…"
    return "%s %s，%s%s" % (stamp, head, act, ("（" + detail + "）") if detail else "")


def location_gate(mc, cfg=None):
    """v12.6 位置感知裁决（纯计算）：把数据层算好的分位映射到高/中/低三区。

    高位区（≥80%）→ amount_factor=0.5 + 高位警告；低位区（≤20%）→ 低位博弈豁免入口；
    中位区（>20% 且 <80%）→ amount_factor=1.0、无 warn、无 tag，完全不做特殊干预。
    数据不足 250 天 / 无 location 上下文 → 一律按中位区处理并带 LOC_NO_DATA_NOTE。
    """
    cfg = cfg if isinstance(cfg, dict) else {}
    mc = mc if isinstance(mc, dict) else {}
    loc = mc.get("location") if isinstance(mc.get("location"), dict) else {}
    pct = loc.get("pct")
    pct = float(pct) if isinstance(pct, (int, float)) and not isinstance(pct, bool) else None
    # 分位值为空 / 数据不足 / 开关关闭 → 一律按中位区处理，绝不抛异常或误干预
    avail = (bool(loc.get("available")) and pct is not None
             and int(_as_float(cfg.get("location_enabled", 1), 1)) == 1)
    hi = _as_float(cfg.get("location_high_pct", LOC_HIGH_PCT), LOC_HIGH_PCT)
    lo = _as_float(cfg.get("location_low_pct", LOC_LOW_PCT), LOC_LOW_PCT)
    high = bool(avail and pct is not None and pct >= hi)
    low = bool(avail and pct is not None and pct <= lo)
    zone = "high" if high else "low" if low else "mid"
    factor = _as_float(cfg.get("location_high_factor", LOC_HIGH_FACTOR), LOC_HIGH_FACTOR) if high else 1.0
    note = "" if avail else LOC_NO_DATA_NOTE
    ui_text = ("当前历史分位：%.1f%%（%s）" % (pct, {"high": "高位", "mid": "中位", "low": "低位"}[zone])
               if avail else "当前历史分位：" + LOC_NO_DATA_NOTE)
    return {"available": avail, "pct": pct, "zone": zone,
            "label": {"high": "高位", "mid": "中位", "low": "低位"}[zone],
            "note": note, "ui_text": ui_text,
            "bars": loc.get("bars"), "window": loc.get("window"),
            "day_pct": loc.get("day_pct"), "high": high, "low": low,
            "mid": not (high or low), "amount_factor": factor,
            "warn": LOC_HIGH_WARN if high else "", "tag": LOC_LOW_BET_TAG}


def low_zone_exemption(mc, sess, cfg, now=None):
    """v12.6 低位博弈豁免：历史低位 + 下跌期 + 单日跌幅 >2% + 尾盘极度缩量。

    与「连跌3天缩量」的衰竭豁免并列，作为下跌期禁买封印的第二条豁免；
    命中后允许触发一次【低位博弈】买点，仓位限制 30%。
    """
    cfg = cfg if isinstance(cfg, dict) else {}
    mc = mc if isinstance(mc, dict) else {}
    loc = location_gate(mc, cfg)
    reg = mc.get("regime") if isinstance(mc.get("regime"), dict) else {}
    down = bool(reg.get("regime") == "downtrend" or reg.get("allow_buy") is False)
    day_pct = _as_float(loc.get("day_pct"), 0.0)
    thr = _as_float(cfg.get("location_bet_drop_pct", LOC_BET_DROP_PCT), LOC_BET_DROP_PCT)
    drop = bool(day_pct < thr)
    vol = mc.get("overseas_vol") if isinstance(mc.get("overseas_vol"), dict) else {}
    shrink = bool(vol.get("shrink_40"))
    now = now or now_cn()
    m = minutes_of(now)
    a = _hhmm(cfg.get("location_bet_tail_open", cfg.get("empty_entry_open", "14:15")))
    b = _hhmm(cfg.get("location_bet_tail_close", cfg.get("empty_entry_close", "14:50")))
    in_tail = bool(a <= m <= b)
    enabled = bool(loc["low"] and down and drop and shrink and in_tail)
    reason = ("历史低位区（分位 %.1f%% ≤ %.1f%%）+ 下跌期 + 单日跌幅 %.2f%% > 2%% "
              "+ 尾盘极度缩量（%s-%s）→ 低位博弈豁免成立，允许一次 30%% 仓位买点"
              % (loc["pct"] if loc["pct"] is not None else 0.0,
                 _as_float(cfg.get("location_low_pct", LOC_LOW_PCT), LOC_LOW_PCT),
                 day_pct, _clock(a), _clock(b))) if enabled else \
             "低位博弈豁免未成立（低位区=%s / 下跌期=%s / 单日跌幅>2%%=%s / 尾盘极度缩量=%s / 尾盘窗口=%s）" \
             % (loc["low"], down, drop, shrink, in_tail)
    return {"enabled": enabled,
            "ratio": _as_float(cfg.get("location_low_bet_ratio", LOC_LOW_BET_RATIO),
                               LOC_LOW_BET_RATIO),
            "tag": LOC_LOW_BET_TAG,
            "reason": reason, "zone": loc["zone"], "pct": loc["pct"],
            "down": down, "day_pct": day_pct, "drop": drop,
            "shrink": shrink, "in_tail": in_tail, "tail_window": "%s-%s" % (_clock(a), _clock(b))}


def overseas_gate(mr, cfg, now=None, mctx=None, sess=None):
    """把外围分级结果翻译成规则层买入闸门（纯计算）。

    高危 → 静默全部买入；降级 → 不封杀，但须同时满足「极度地量 + 严格站上 VWAP
    + 主力净流入」三条件；忽略 → 完全不干预国内买点判定。
    """
    now = now or now_cn()
    mr = mr if isinstance(mr, dict) else {}
    mc = mctx if isinstance(mctx, dict) else {}
    s = sess if isinstance(sess, dict) else {}
    o = mr.get("overseas") if isinstance(mr.get("overseas"), dict) else {}
    _lv0 = o.get("live") if isinstance(o.get("live"), dict) else {}
    _of0 = o.get("fetch_status") if isinstance(o.get("fetch_status"), dict) else {}
    if not _of0:
        _of0 = _lv0.get("fetch_status") if isinstance(_lv0.get("fetch_status"), dict) else {}
    _cgate = overseas_consensus(o, cfg, fstat=_of0,
                                locked=bool(o.get("high_locked")), now=now)
    # v12.5 全天动态刷新：只有「连最后收盘价都拿不到」的数据全盲区才沿用当日高危，
    # 避免早盘红灯死锁到收盘；尾盘解锁窗口同样忽略锁定，与卡片1 / 总控横幅同源。
    _eff_locked = (bool(o.get("high_locked")) and not _cgate["data_ok"]
                   and not _cgate["tail_unlocked"])
    tier = overseas_tier(o, cfg, now=now, locked=_eff_locked)
    # ── v12.5 与卡片1 / 总控横幅同源 ──
    # 本轮有有效数值时，买入闸门完全由「极值 + 共振」裁决决定，
    # 杜绝「卡片已黄/绿灯、后台 v10 单指数高危仍静默」的新脱节；
    # 数据全盲区或尾盘解锁窗口则沿用原分级结果 / 由 direction_gate 覆盖。
    if _cgate["data_ok"] and not _cgate["tail_unlocked"]:
        _cl = _cgate["level"]
        tier = dict(tier)
        tier["high"] = _cl == LIGHT_RED
        tier["degrade"] = _cl == LIGHT_YELLOW
        tier["ignore"] = _cl == LIGHT_GREEN
        tier["level"] = ("high" if _cl == LIGHT_RED else
                         "degrade" if _cl == LIGHT_YELLOW else "ignore")
        tier["label"] = {"high": "高危·强制静默", "degrade": "降级·苛刻放行",
                         "ignore": "忽略·正常噪音"}[tier["level"]]
        tier["reasons"] = _cgate["hits"]
        tier["reason"] = _cgate["reason"]
    night = o.get("night") if isinstance(o.get("night"), dict) else {}
    live = o.get("live") if isinstance(o.get("live"), dict) else {}
    vol = mc.get("overseas_vol") if isinstance(mc.get("overseas_vol"), dict) else {}
    ff = mc.get("fundflow") if isinstance(mc.get("fundflow"), dict) else {}
    need_vol = int(_as_float(cfg.get("overseas_degrade_require_vol", 1), 1)) == 1
    need_vwap = int(_as_float(cfg.get("overseas_degrade_require_above_vwap", 1), 1)) == 1
    need_inflow = int(_as_float(cfg.get("overseas_degrade_require_fund_inflow", 1), 1)) == 1
    v_ok = bool(vol.get("shrink_40")) if need_vol else True
    price, vwap = _as_float(s.get("price")), _as_float(s.get("vwap"))
    w_ok = (bool(s.get("above_vwap_always")) and price > 0 and vwap > 0 and price > vwap) \
        if need_vwap else True
    main_net = ff.get("main_net")
    f_ok = (isinstance(main_net, (int, float)) and float(main_net) > 0) if need_inflow else True
    checks = {
        "vol_40": {"ok": v_ok, "text": "极度地量（量能 < 20 日均量 40%）"},
        "above_vwap": {"ok": w_ok, "text": "价格严格运行在 VWAP 上方"},
        "fund_inflow": {"ok": f_ok, "text": "主力资金净流入"},
    }
    degrade_ok = all(c["ok"] for c in checks.values())
    missing = [c["text"] for c in checks.values() if not c["ok"]]
    if tier["high"]:
        reason = "【外围高危·强制静默】" + tier["reason"] + " → 当天全部买入信号暂停"
    elif tier["degrade"]:
        reason = ("【外围降级】" + tier["reason"] +
                  (" → 逆势独立三条件已全部满足，允许建仓并附标签" if degrade_ok else
                   " → 未满足苛刻条件（" + "、".join(missing) + "），建仓静默（不封杀）"))
    elif tier["ignore"]:
        reason = "【外围忽略】" + tier["reason"]
    else:
        reason = "外围分级风控未执行（窗口外或未启用），不影响国内买点"
    notes = [
        "隔夜 SOX %s ｜ 纳指期指 %s ｜ 费半期指 %s ｜ 英伟达 %s ｜ 日经 %s ｜ KOSPI %s"
        % (overseas_pct_text(night.get("sox_pct")),
           overseas_pct_text(live.get("nq_pct")),
           overseas_pct_text(live.get("sox_fut_pct")),
           overseas_pct_text(live.get("nvda_pct")),
           overseas_pct_text(live.get("nikkei_pct")),
           overseas_pct_text(live.get("kospi_pct"))),
        "分级：" + tier["label"] + " — " + reason,
    ]
    if tier["degrade"] and not degrade_ok:
        notes.append("苛刻条件未满足：" + "、".join(missing))
    return {"enabled": bool(tier["enabled"] and tier["in_window"] and tier["level"] != "off"),
            "tier": tier, "level": tier["level"], "label": tier["label"],
            "high": tier["high"], "degrade": tier["degrade"], "ignore": tier["ignore"],
            "locked": tier["locked"], "reasons": tier["reasons"],
            "nq_pct": tier["nq_pct"], "sox_pct": night.get("sox_pct"),
            "block_all_buy": bool(tier["high"]),
            "degrade_require": bool(tier["degrade"]),
            "degrade_checks": checks, "degrade_ok": degrade_ok,
            "degrade_missing": missing, "reason": reason, "notes": notes,
            "tag": OVERSEAS_DEGRADE_TAG if (tier["degrade"] and degrade_ok) else ""}


def traffic_lights(cfg=None, *, market_context=None, macro_risk=None, overseas=None,
                   fundflow=None, sess=None, overseas_vol=None, now=None,
                   high_locked=False, vp13=None, macro13=None, freshness=None):
    """v12 三态红绿灯风控总控（纯计算、不联网、不读写状态）。

    三张卡的级别 + 总控横幅 + 信号管控结论一次算出，UI 与 apply_rules 共用同一份结果，
    避免「界面显示绿灯、实际静默」这类歧义。

    卡片1 宏观与外围（红/黄/绿）：外围高危或情绪 < -0.8 或宏观异常 → 红；
        外围降级区间或情绪 -0.8~-0.5 → 黄；其余绿。
        v12.2：外围数据获取失败（fetch_status=failed）→ 强制红灯「数据盲区防守」，
        绝不降级防守、绝不透出旧缓存数字。
    卡片2 主力资金（红/黄/绿，v12.8 动态阈值）：
        基数 = 过去 60 个交易日主力净额绝对值的日均净流出额；
        红灯 = 当日净流出 > 基数×250% 且破 VWAP；黄灯 = > 基数×150% 且破 VWAP；其余绿灯。
        数据失败 / 显示「不可用」/ 非交易时段 → 一律降级黄灯，严禁红灯静默；
        黄灯苛刻条件 = 极度缩量（<20日均量40%）+ 结构脱离今日前低，满足才允许发买点。
        卡片 lines 动态展示「当前红灯阈值：X.XX亿 | 黄灯阈值：X.XX亿」。
    卡片3 结构防跌（仅红/绿，严禁黄灯）：创新低或距今低反弹 <0.5% → 红；
        反弹 >0.5% → 绿；数据不可得跳过拦截（不误杀）。VWAP 仅作展示，不参与灯态判定。
    """
    cfg = cfg if isinstance(cfg, dict) else {}
    mc = market_context if isinstance(market_context, dict) else {}
    mr = macro_risk if isinstance(macro_risk, dict) else {}
    if not mr:
        mr = mc.get("macro_risk") if isinstance(mc.get("macro_risk"), dict) else {}
    ov = overseas if isinstance(overseas, dict) else {}
    if not ov:
        ov = mr.get("overseas") if isinstance(mr.get("overseas"), dict) else {}
    ff = fundflow if isinstance(fundflow, dict) else {}
    if not ff:
        ff = mc.get("fundflow") if isinstance(mc.get("fundflow"), dict) else {}
    vol = overseas_vol if isinstance(overseas_vol, dict) else {}
    if not vol:
        vol = mc.get("overseas_vol") if isinstance(mc.get("overseas_vol"), dict) else {}
    s = sess if isinstance(sess, dict) else session_snapshot(None, mc)
    now = now or now_cn()
    price, vwap = _as_float(s.get("price")), _as_float(s.get("vwap"))
    strict_above = bool(price > 0 and vwap > 0 and price > vwap)
    below_vwap = bool(mc.get("fundflow_below_vwap")) or bool(
        price > 0 and vwap > 0 and price < vwap)
    night = ov.get("night") if isinstance(ov.get("night"), dict) else {}
    live = ov.get("live") if isinstance(ov.get("live"), dict) else {}

    # ── 卡片1：宏观与外围风控（v12.4「极值 + 共振」双机制，与交易时段彻底解耦） ──
    # 旧版直接读 overseas_tier() 的 high/degrade，而该函数带 10:00-14:50 时间窗口，
    # 收盘后 / 盘前一律 level="off" → 卡片显绿灯、总控显「环境安全」，与折叠面板里
    # 已经算出的 -5% 外围暴跌完全脱节（致命 Bug）。改为读 overseas_consensus()：
    # 只要外围有涨跌幅数据（含 last_close 最后收盘价）就裁决，完全不看交易时段；
    # 只有连最后收盘价都拿不到的 failed 项才交给「数据盲区防守」。
    fstat = ov.get("fetch_status") if isinstance(ov.get("fetch_status"), dict) else {}
    if not fstat:
        fstat = live.get("fetch_status") if isinstance(live.get("fetch_status"), dict) else {}
    _locked = bool(high_locked or ov.get("high_locked"))
    cons = overseas_consensus(ov, cfg, fstat=fstat, locked=_locked, now=now)
    # v12.5：兼容用的 v10 分级结果同样不得被旧锁定死锁——仅数据全盲区时沿用。
    _eff_locked = _locked and not cons["data_ok"] and not cons["tail_unlocked"]
    tier = overseas_tier(ov, cfg, now=now, locked=_eff_locked)
    score = mr.get("score")
    score = score if isinstance(score, (int, float)) and score == score else None
    s_red = _as_float(cfg.get("light_sentiment_red", SENT_LIGHT_RED), SENT_LIGHT_RED)
    s_yel = _as_float(cfg.get("light_sentiment_yellow", SENT_LIGHT_YELLOW), SENT_LIGHT_YELLOW)
    c1_red, c1_yel = [], []
    if cons["red"]:
        c1_red.append("外围风控：" + cons["reason"])
    elif cons["yellow"]:
        c1_yel.append("外围风控：" + cons["reason"])
    # 国内叠加触发：情绪 < -0.8 红灯、-0.8~-0.5 黄灯
    if score is not None and score < s_red:
        c1_red.append("国内新闻情绪 %+.2f < %+.2f（极度利空）" % (score, s_red))
    elif score is not None and score < s_yel:
        c1_yel.append("国内新闻情绪 %+.2f 落在 %+.2f ~ %+.2f" % (score, s_red, s_yel))
    if mr.get("crash_brake"):
        c1_red.append("宏观异常刹车：" + str(mr.get("reason") or "当日跌幅超过市场异常线"))
    # 数据盲区防守：failed 项 = 连「最后收盘价」都拿不到 → 强制红灯，绝不显示旧缓存数字。
    failed_labels = [lab for k, lab in
                     (("nikkei_pct", "日经"), ("kospi_pct", "韩国KOSPI"),
                      ("nq_pct", "纳指期指"), ("nvda_pct", "英伟达"),
                      ("sox_pct", "隔夜SOX"))
                     if str(fstat.get(k) or "") == "failed"]
    if failed_labels:
        c1_red.append(DATA_BLIND_OV % "、".join(failed_labels))
    c1_level = LIGHT_RED if c1_red else LIGHT_YELLOW if c1_yel else LIGHT_GREEN
    c1_hits = c1_red + c1_yel
    c1_reason = "；".join(c1_hits) if c1_hits else (
        "外围与新闻情绪均未触发降级，国内买点正常放行")

    # 卡片1 只给风控结论 + 明确触发来源；外围涨跌幅数字统一收敛到「外围数据看板」
    # 与折叠面板卡片，且一律用红绿放大 HTML 渲染（v12.3 起不再有 11px 灰色小字数字）。
    _lv_txt = {"red": "红灯·极值/共振", "yellow": "黄灯·降级提门槛",
               "green": "绿灯·正常放行"}[cons["level"]]
    c1_lines = [
        "触发来源：%s ｜ 判定：%s ｜ 情绪 %s"
        % ("、".join(cons["trigger_labels"]) or "无", _lv_txt,
           ("%+.2f" % score) if score is not None else "不可用"),
        "红线：半导体极值 %.1f%% / 亚洲极值 %.1f%% / ≥%d 项共振"
        "（SOX %.1f%%、纳指 %.1f%%、英伟达 %.1f%%、日经·KOSPI %.1f%%）"
        % (cons["thresholds"]["ext_us"], cons["thresholds"]["ext_asia"],
           cons["thresholds"]["min"], cons["thresholds"]["high"]["sox_pct"],
           cons["thresholds"]["high"]["nq_pct"], cons["thresholds"]["high"]["nvda_pct"],
           cons["thresholds"]["high"]["nikkei_pct"]),
        "外围水温（SOX / 纳指期指 / 英伟达 / 日经 / KOSPI）详见下方「外围数据看板」",
    ]
    if failed_labels:
        c1_lines.append(DATA_BLIND_MSG + "：" + "、".join(failed_labels)
                        + " 获取失败（不显示旧缓存数字）")

    # ── 卡片2：主力资金（v12.8 失败降级黄灯 + 60 日动态阈值） ──
    net = ff.get("main_net")
    net = _as_float(net) if isinstance(net, (int, float)) and net == net else None
    red_m = _as_float(cfg.get("fund_hist_red_multiple", FUND_HIST_RED_MULT), FUND_HIST_RED_MULT)
    yel_m = _as_float(cfg.get("fund_hist_yellow_multiple", FUND_HIST_YELLOW_MULT), FUND_HIST_YELLOW_MULT)
    hist_avg = _as_float(ff.get("hist_avg_outflow"), 0)
    hist_ok = bool(ff.get("hist_available")) and hist_avg > 0
    if not hist_ok:
        # 历史接口抽风 / 纯规则调用：用兜底日均基数，阈值仍按倍数动态得出
        hist_avg = abs(_as_float(cfg.get("fund_hist_fallback_avg", 120000000.0), 120000000.0))
        hist_ok = hist_avg > 0
    f_red_thr = _as_float(ff.get("fund_red_threshold"), hist_avg * red_m) if hist_ok else None
    f_yel_thr = _as_float(ff.get("fund_yellow_threshold"), hist_avg * yel_m) if hist_ok else None
    # 一、数据获取失败 / 显示「不可用」/ 非交易时段：一律降级【黄灯】，严禁红灯静默
    fund_unavailable = bool(ff) and (ff.get("available") is False or net is None)
    fund_closed = bool(ff) and (
        ff.get("closed") is True or
        str(ff.get("market_phase") or "") in ("closed", "offday", "preopen", "lunch"))
    fund_blind = fund_unavailable and not fund_closed
    fund_degrade = fund_unavailable or fund_closed or not hist_ok
    c2_red, c2_yel = [], []
    outflow = -net if net is not None else None
    if fund_degrade:
        c2_yel.append(FUND_DEGRADE_MSG if (fund_unavailable or fund_closed) else FUND_HIST_MISSING)
    # 二、动态分位阈值：红灯 > 日均×250% 且破 VWAP；黄灯 > 日均×150% 且破 VWAP；其余绿灯
    elif outflow is not None and f_red_thr and outflow > f_red_thr and below_vwap:
        c2_red.append("当日实时净流出 %.2f 亿 > 60日日均净流出额×%.0f%%（%.2f 亿）且现价跌破 VWAP（极端出逃）"
                      % (outflow / 1e8, red_m * 100, f_red_thr / 1e8))
    elif outflow is not None and f_yel_thr and outflow > f_yel_thr and below_vwap:
        c2_yel.append("当日实时净流出 %.2f 亿 > 60日日均净流出额×%.0f%%（%.2f 亿）且破 VWAP（资金分歧，需极度缩量）"
                      % (outflow / 1e8, yel_m * 100, f_yel_thr / 1e8))
    c2_level = LIGHT_RED if c2_red else LIGHT_YELLOW if c2_yel else LIGHT_GREEN
    c2_hits = c2_red + c2_yel
    if c2_hits:
        c2_reason = "；".join(c2_hits)
    else:
        c2_reason = "净流出未达黄灯线 / 主力净流入 / 未破 VWAP，正常放行"
    _fmt_yi = (lambda v: "%.2f亿" % (v / 1e8)) if f_red_thr else (lambda v: "不可用")
    c2_lines = [
        "主力净额 %s 元 ｜ 现价 %.4f / VWAP %.4f（%s）"
        % (("%+.0f" % net) if net is not None else "不可用", price, vwap,
           "已跌破" if below_vwap else "站上"),
        "60日日均净流出额（绝对值）%s%s ｜ 样本 %d/%d 日 ｜ 阈值口径 ×%.0f%% / ×%.0f%%"
        % ("%.2f亿" % (hist_avg / 1e8) if hist_ok else "不可用",
           "（历史接口不可得，兜底基数）" if not ff.get("hist_available") else "",
           int(_as_float(ff.get("hist_samples"), 0)),
           int(_as_float(ff.get("hist_days"), 60)), red_m * 100, yel_m * 100),
        # 三、UI 动态展示当前阈值数字
        "当前红灯阈值：%s | 黄灯阈值：%s" % (_fmt_yi(f_red_thr or 0), _fmt_yi(f_yel_thr or 0)),
        "时段确认 %s" % str(ff.get("phase_label") or "连续竞价（接口开放）"),
    ]

    # ── 卡片3：结构防跌（仅红绿，严禁黄灯） ──
    cg = chase_guard_gate(s, cfg)
    # 红灯仅按需求的两项「强制拦截」条件判定（创新低 / 反弹 <0.5%），严禁黄灯。
    # VWAP 状态只作为安全区说明写入 lines：否则会与「卡片2 黄灯需破 VWAP」互斥，
    # 令总控黄灯横幅与「极度缩量才允许买点」永远不可达。
    c3_red = []
    if cg["enabled"] and cg["blocked"]:
        c3_red.append(cg["reason"])
    c3_level = LIGHT_RED if c3_red else LIGHT_GREEN
    # 卡片3 灯态只由「创新低 / 距今低反弹 <0.5%」决定；
    # VWAP 已彻底移出判定逻辑，仅作为卡片下方展示信息（c3_lines）。
    if c3_red:
        c3_reason = "；".join(c3_red)
    elif cg["checked"]:
        c3_reason = ("现价已脱离今日低点 > %.1f%%，结构防跌安全区"
                     % _as_float(cfg.get("chase_bounce_pct", 0.5), 0.5))
    else:
        c3_reason = "结构数据不可得，跳过拦截（不误杀）"
    c3_lines = [
        "今低 %.4f ｜ 反弹 %+.3f%% ｜ 阈值 > %.1f%%"
        % (_as_float(s.get("day_low")), _as_float(s.get("bounce_pct")),
           cg["threshold_pct"]),
        "现价 %.4f / VWAP %.4f（%s）｜ 防动态追跌 %s" %
        (price, vwap, "站上" if strict_above else "未站上",
         "已拦截" if cg["blocked"] else "通过" if cg["checked"] else "数据不可得，跳过"),
    ]

    # ── v13 语义覆盖（实际产品链路 app.py / run_once 恒定注入，旧调用不注入则沿用旧语义） ──
    # 卡片1 = 动态共振阈值 + 固定极值 + 新闻情绪；卡片2 = 量价估算（放弃主力资金流接口）。
    if isinstance(macro13, dict) and macro13:
        c1_level = macro13.get("level") or c1_level
        c1_hits = list(macro13.get("hits") or [])
        c1_reason = str(macro13.get("reason") or c1_reason)
        c1_lines = list(macro13.get("lines") or [])
        if macro13.get("suspended"):
            failed_labels = []
    if isinstance(vp13, dict) and vp13:
        c2_level = vp13.get("level") or c2_level
        c2_hits = list(vp13.get("hits") or [])
        c2_reason = str(vp13.get("reason") or c2_reason)
        c2_lines = list(vp13.get("lines") or [])
        # v13 起不再有「主力净额不可用」的黄灯口径，改为量价盲区防守
        fund_blind = bool(vp13.get("missing"))
        fund_degrade = bool(fund_blind)

    def _card(key, title, level, reason, hits, lines):
        return {"key": key, "title": title, "level": level,
                "icon": LIGHT_ICON[level], "label": LIGHT_LABEL[level],
                "red": level == LIGHT_RED, "yellow": level == LIGHT_YELLOW,
                "green": level == LIGHT_GREEN, "reason": reason,
                "hits": hits, "lines": lines}

    cards = [
        _card("macro", "宏观与外围风控", c1_level, c1_reason, c1_hits, c1_lines),
        _card("fund", "量价估算（风控压力表）" if isinstance(vp13, dict) and vp13 else "主力资金",
              c2_level, c2_reason, c2_hits, c2_lines),
        _card("structure", "结构防跌", c3_level, c3_reason, c3_red, c3_lines),
    ]
    any_red = any(c["red"] for c in cards)
    any_yellow = any(c["yellow"] for c in cards)
    overall = LIGHT_RED if any_red else LIGHT_YELLOW if any_yellow else LIGHT_GREEN
    banner_text = {LIGHT_RED: BANNER_RED, LIGHT_YELLOW: BANNER_YELLOW,
                   LIGHT_GREEN: BANNER_GREEN}[overall]
    # v12.4：卡片1 只要因真实跌幅（极值/共振）红灯，横幅必须是
    # 「🚫 今日买入信号已暂停」；只有红灯不是由外围跌幅触发、而是纯「数据盲区」引起时
    # 才使用盲区专用文案。绝不出现「外围暴跌却显示环境安全」的荒谬状态。
    # v12.8：主力资金获取失败已降级黄灯（不再静默），data_blind 只认外围接口失败
    data_blind = (bool(failed_labels) or bool(isinstance(macro13, dict) and macro13.get("blind"))) \
        if not (isinstance(macro13, dict) and macro13.get("suspended")) else False
    # v14：产品链路恒注入 macro13，以它的红命中来源为准；纯「数据盲区防守」不算真实跌幅，
    # 横幅应显示 BANNER_BLIND（数据获取失败，强制静默），而不是「外围暴跌」文案。
    if isinstance(macro13, dict) and macro13:
        _mred = "；".join(str(h) for h in (macro13.get("red_hits") or []))
        _real_drop_red = any(k in _mred for k in ("固定极值", "动态共振", "共振", "情绪"))
    else:
        _real_drop_red = any(("极值触发" in str(h) or "共振下跌" in str(h) or
                              "固定极值" in str(h) or "动态共振" in str(h))
                             for h in cons["red_hits"])
    if data_blind and overall == LIGHT_RED and not _real_drop_red:
        banner_text = BANNER_BLIND

    # ── 黄灯苛刻条件：按命中的黄灯卡片取并集（总控「建仓需极度苛刻」） ──
    checks = {}
    if cards[0]["yellow"]:
        checks["vol_40"] = {"ok": bool(vol.get("shrink_40")),
                            "text": "极度地量（量能 < 20 日均量 40%）"}
        checks["above_vwap"] = {"ok": bool(s.get("above_vwap_always")) and strict_above,
                                "text": "价格严格运行在 VWAP 上方"}
        if not (isinstance(vp13, dict) and vp13):
            # v13 已放弃主力资金流接口，宏观黄灯不再要求「主力资金净流入」
            checks["fund_inflow"] = {"ok": bool(net is not None and net > 0),
                                     "text": "主力资金净流入"}
    if cards[1]["yellow"]:
        # v12.8 卡片2 黄灯：A 股自身须「极度缩量 + 结构脱离今日前低」才允许发买点
        checks.setdefault("vol_40", {"ok": bool(vol.get("shrink_40")),
                                     "text": "极度缩量（量能 < 20 日均量 40%）"})
        checks.setdefault("structure_bounce",
                          {"ok": bool(cg.get("checked") and not cg.get("blocked")),
                           "text": "结构脱离今日前低（防动态追跌校验通过）"})
    degrade_ok = all(c["ok"] for c in checks.values()) if checks else True
    missing = [c["text"] for c in checks.values() if not c["ok"]]

    control = {
        "block_buy_point": any_red,
        "block_t_buy": any_red,
        "allow_t_sell": True,          # 反T高抛卖出在任何灯态下都不封杀（防深套）
        "degrade_require": bool(any_yellow and not any_red),
        "degrade_ok": degrade_ok,
        "degrade_missing": missing,
        "env_tag": ENV_STRESS_TAG if (any_yellow and not any_red) else "",
    }
    # v13 共享风控：量价红灯静默所有空仓建仓与正T低吸；量价黄灯暂停所有空仓建仓，
    # 正T低吸仅限有底仓 + 同时段极度缩量 + 结构止跌，推送附【量价弱势·仅做T】。
    if isinstance(vp13, dict) and vp13:
        _vpc = vp13.get("control") or {}
        control["block_buy_point"] = bool(control["block_buy_point"] or _vpc.get("block_entry"))
        control["block_t_buy"] = bool(control["block_t_buy"] or _vpc.get("block_t_buy"))
        control["vp_tag"] = str(_vpc.get("t_buy_tag") or "")
        control["vp_t_buy_requires"] = list(_vpc.get("t_buy_requires") or [])
        control["vp_level"] = vp13.get("level")
        control["allow_t_sell"] = bool(_vpc.get("allow_t_sell", True))
        control["allow_stop"] = bool(_vpc.get("allow_stop", True))
    control["macro_level"] = (macro13.get("level") if isinstance(macro13, dict) and macro13
                              else cards[0]["level"])
    control["v13_suspended"] = bool(isinstance(macro13, dict) and macro13.get("suspended"))
    def _ov_val(key, val):
        """failed 项强制 None：UI 只显示灰色「获取失败」，绝不显示旧缓存数字。"""
        return None if str(fstat.get(key) or "") == "failed" else val

    overseas_view = {
        "sox_pct": _ov_val("sox_pct", night.get("sox_pct")),
        "nq_pct": _ov_val("nq_pct", live.get("nq_pct")),
        "nvda_pct": _ov_val("nvda_pct", live.get("nvda_pct")),
        "nikkei_pct": _ov_val("nikkei_pct", live.get("nikkei_pct")),
        "kospi_pct": _ov_val("kospi_pct", live.get("kospi_pct")),
        "sox_fut_pct": live.get("sox_fut_pct"),
    }
    red_names = [c["title"] for c in cards if c["red"]]
    yel_names = [c["title"] for c in cards if c["yellow"]]
    notes = ["三态风控：%s（红灯 %s ｜ 黄灯 %s）" %
             (banner_text, "、".join(red_names) or "无", "、".join(yel_names) or "无")]
    if data_blind:
        notes.append("外围数据盲区防守：" + DATA_BLIND_MSG + "（禁止一切买入）")
    if fund_degrade and not (isinstance(vp13, dict) and vp13):
        notes.append("主力资金降级黄灯：" + FUND_DEGRADE_MSG + "（须极度缩量 + 结构脱离今日前低）")
    if isinstance(vp13, dict) and vp13 and vp13.get("missing"):
        notes.append("量价估算盲区防守：核心行情缺失（现价/VWAP/行情新鲜度）→ 黄灯，暂停所有空仓建仓（严禁用旧缓存冒充正常）")
    if isinstance(vp13, dict) and vp13 and vp13.get("not_ready"):
        notes.append("量比数据未就绪，等待同时段比较口径；现价/VWAP 正常，不因量比暂缺暂停空仓建仓")
    if isinstance(vp13, dict) and vp13 and vp13.get("red"):
        notes.append("量价红灯（放量下跌）：强制静默所有空仓建仓与正T低吸，允许反T高抛与止损提醒")
    if control["degrade_require"] and not degrade_ok:
        notes.append("黄灯苛刻条件未满足：" + "、".join(missing))
    return {"cards": cards, "card1": cards[0], "card2": cards[1], "card3": cards[2],
            "any_red": any_red, "any_yellow": any_yellow, "overall": overall,
            "banner": {"level": overall, "text": banner_text, "icon": LIGHT_ICON[overall],
                       "label": LIGHT_LABEL[overall]},
            "control": control, "checks": checks, "degrade_ok": degrade_ok,
            "degrade_missing": missing, "overseas_view": overseas_view,
            "overseas_status": dict(fstat), "overseas_failed": failed_labels,
            "data_blind": data_blind, "fund_blind": fund_blind,
            "fund_closed": fund_closed, "fund_unavailable": fund_unavailable,
            "fund_degrade": fund_degrade, "fund_hist_avg": hist_avg if hist_ok else None,
            "fund_red_threshold": f_red_thr, "fund_yellow_threshold": f_yel_thr,
            "fund_phase": str(ff.get("phase_label") or ""),
            "overseas_tier": tier, "overseas_consensus": cons,
            "v13_macro": macro13 if isinstance(macro13, dict) else None,
            "v13_volprice": vp13 if isinstance(vp13, dict) else None,
            "v13_freshness": freshness if isinstance(freshness, dict) else None,
            "chase_guard": cg, "score": score,
            "main_net": net, "below_vwap": below_vwap,
            "red_names": red_names, "yellow_names": yel_names, "notes": notes}


def gap_message(gap_pct):
    return GAP_MSG % _as_float(gap_pct)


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
    # ── v8：振幅 / 自最低点反弹 / 5分钟量能比（供极值反转豁免与跳空战术使用） ──
    day_high = (_as_float(snap.get("high")) or _as_float(snap.get("day_high"))
                or (max(prices) if prices else 0.0))
    pre_close = _as_float(snap.get("pre_close"), 0.0)
    amp_base = pre_close if pre_close > 0 else (day_low if day_low > 0 else 0.0)
    amplitude_pct = (day_high - day_low) / amp_base * 100 if amp_base > 0 and day_low > 0 else 0.0
    bounce_pct = (price - day_low) / day_low * 100 if day_low > 0 and price > 0 else 0.0
    vols = [_as_float(r.get("volume")) for r in rows]
    # 腾讯分时给累计成交量时先差分，与 bot.normalize_volumes 同口径
    if (len(vols) >= 3 and vols[-1] > vols[0] * 1.5
            and all(vols[i] >= vols[i - 1] - 1e-6 for i in range(1, len(vols)))):
        vols = [vols[0]] + [max(0.0, vols[i] - vols[i - 1]) for i in range(1, len(vols))]
    vol_ratio = 0.0
    if len(vols) >= 35:
        a = sum(vols[:30]) / 30.0
        if a > 0:
            vol_ratio = (sum(vols[-5:]) / 5.0) / a
    open_price = _as_float(snap.get("open"), 0.0)
    return {"price": price, "vwap": vwap, "day_low": day_low, "day_high": day_high,
            "pre_close": pre_close, "open": open_price,
            "amplitude_pct": round(amplitude_pct, 3), "bounce_pct": round(bounce_pct, 3),
            "vol_ratio": round(vol_ratio, 4),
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
        return False, "当日绝对最低点不可得，尾盘窗口确认不通过（保守静默）"
    if price < low:
        return False, "现价 %.4f 已跌破当日绝对最低点 %.4f" % (price, low)
    if int(_as_float(cfg.get("tail_require_above_low", 1), 1)) == 1 and price <= low:
        return False, "现价 %.4f 正处当日绝对最低点 %.4f，尚未企稳（未站上低点）" % (price, low)
    m = metrics if isinstance(metrics, dict) else {}
    for k in ("不破前30分钟低点", "5分钟缩量至50%以下"):
        if k in m and isinstance(m[k], bool) and not m[k]:
            return False, "基础条件「%s」未满足，尾盘窗口确认不通过" % k
    return True, "现价 %.4f 未跌破当日绝对最低点 %.4f，尾盘企稳确认通过" % (price, low)


# ══════════════════════════════════════════════════════════════════
# v8：四道安全裁决（纯计算，不联网、不读写状态）
#     1) 资金流 1.5 亿 + 破 VWAP 双条件  2) 最小买入金额 3000
#     3) 极值反转豁免（下跌期解除封印）  4) 跳空自动战术
# ══════════════════════════════════════════════════════════════════
def fundflow_veto_check(main_net, price, vwap, cfg):
    """只有「净流出额 > 1.5 亿」且「现价跌破当日 VWAP」同时成立才否决。"""
    thr = abs(_as_float(cfg.get("fundflow_veto_outflow", 150000000.0), 150000000.0))
    need_below = int(_as_float(cfg.get("fundflow_require_below_vwap", 1), 1)) == 1
    net = _as_float(main_net, 0.0)
    p, w = _as_float(price, 0.0), _as_float(vwap, 0.0)
    big = net < -thr
    below = bool(p > 0 and w > 0 and p < w)
    veto = bool(big and (below if need_below else True))
    if veto:
        reason = ("主力净流出 %s 元（> %s 元）且现价 %.4f 已跌破 VWAP %.4f → 双条件成立，"
                  "资金流否决器否决买入"
                  % (format(net, ",.0f"), format(thr, ",.0f"), p, w))
    elif big:
        reason = "大额流出但现价 %.4f 仍在 VWAP %.4f 上方（价格强硬）→ 放行" % (p, w)
    else:
        reason = "净流出额未超 %s 元阈值（或为净流入）→ 放行" % format(thr, ",.0f")
    return {"veto": veto, "threshold": thr, "main_net": net,
            "big_outflow": big, "below_vwap": below, "price": p, "vwap": w,
            "require_below_vwap": need_below, "reason": reason}


def min_amount_check(sig, cfg):
    """最终建议买入金额 < 3000 元 → 静默；金额不可得时放行（避免误伤旧链路）。"""
    thr = _as_float(cfg.get("min_buy_amount", 3000.0), 3000.0)
    m = (sig or {}).get("metrics") if isinstance(sig, dict) else None
    m = m if isinstance(m, dict) else {}
    amt = None
    for k in ("suggest_amount", "final_amount", "amount", "actual_amount"):
        v = _as_float(m.get(k), 0.0)
        if v > 0:
            amt = v
            break
    if amt is None:
        return {"blocked": False, "amount": None, "threshold": thr,
                "reason": "建议金额不可得，跳过最小金额校验（兼容无仓位精算的调用）"}
    return {"blocked": bool(amt < thr), "amount": amt, "threshold": thr,
            "reason": ("最终建议买入金额 %s 元 < %s 元，利润无法覆盖手续费或止损空间过大，已放弃交易"
                       % (format(amt, ",.2f"), format(thr, ",.0f")))
            if amt < thr else "建议买入 %s 元 ≥ %s 元，最小金额校验通过"
            % (format(amt, ",.2f"), format(thr, ",.0f"))}


def stop_below_price_check(sig, sess=None):
    """v9 P0.4-F：绝对止损线必须严格小于现价，否则强制静默买点（禁止接飞刀）。

    仅在信号确实携带 abs_stop 数据时生效；纯规则层旧调用（metrics 为空）不受影响，
    计算侧的最终校验由 bot.compute_support / final_stop_check 负责。
    """
    m = (sig or {}).get("metrics") if isinstance(sig, dict) else None
    m = m if isinstance(m, dict) else {}
    s = sess if isinstance(sess, dict) else {}
    a = _as_float(m.get("abs_stop"), 0.0)
    p = _as_float(m.get("price"), 0.0)
    if p <= 0:
        p = _as_float(s.get("price"), 0.0)
    if a <= 0 or p <= 0:
        return {"blocked": False, "checked": False, "abs_stop": a, "price": p,
                "reason": "信号未携带绝对止损线/现价，规则层跳过（计算层 compute_support 已兜底）"}
    if a >= p:
        return {"blocked": True, "checked": True, "abs_stop": a, "price": p,
                "reason": ("绝对止损线 %.4f ≥ 现价 %.4f，下跌动能极强、结构已破坏，"
                           "买点强制静默（禁止接飞刀）" % (a, p))}
    return {"blocked": False, "checked": True, "abs_stop": a, "price": p,
            "reason": "绝对止损线 %.4f < 现价 %.4f，最终校验通过" % (a, p)}


def chase_guard_gate(sess, cfg):
    """v9.1 P0.4-G 防动态追跌：现价须严格 > Today_Low，且自今低反弹 > 0.5%。

    Today_Low 盘中实时下移；贴着最低点或刚跌破说明仍在单边下坠，禁止接飞刀。
    数据不可得时规则层跳过（由 bot.compute_support 保守兜底），避免误伤纯规则调用。
    """
    s = sess if isinstance(sess, dict) else {}
    p = _as_float(s.get("price"), 0.0)
    lo = _as_float(s.get("day_low"), 0.0)
    thr = _as_float(cfg.get("chase_bounce_pct", 0.5), 0.5)
    enabled = int(_as_float(cfg.get("chase_guard_enabled", 1), 1)) == 1
    scope = str(cfg.get("chase_guard_scope") or "all").lower()
    out = {"enabled": enabled, "blocked": False, "checked": False, "scope": scope,
           "price": p, "day_low": lo, "need": 0.0, "bounce_pct": 0.0,
           "threshold_pct": thr, "reason": ""}
    if not enabled:
        out["reason"] = "防动态追跌已按配置关闭"
        return out
    if p <= 0 or lo <= 0:
        out["reason"] = "现价/今日低点不可得，规则层跳过（计算层兜底）"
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
        out["reason"] = "现价 %.4f 已自今低反弹 %+.3f%% > %.1f%%，防追跌校验通过" % (p, bounce, thr)
    return out


def extreme_reversal_exemption(sess, cfg, regime=None):
    """下跌期短期极值反转豁免：当日振幅 > 5% 且自最低点反弹 > 3%。"""
    s = sess if isinstance(sess, dict) else session_snapshot()
    amp_thr = _as_float(cfg.get("reversal_amplitude_pct", 5.0), 5.0)
    bnc_thr = _as_float(cfg.get("reversal_bounce_pct", 3.0), 3.0)
    amp, bnc = _as_float(s.get("amplitude_pct")), _as_float(s.get("bounce_pct"))
    a_ok, b_ok = amp > amp_thr, bnc > bnc_thr
    reg = regime if isinstance(regime, dict) else {}
    down = bool(reg.get("regime") == "downtrend" or reg.get("allow_buy") is False)
    out = {"enabled": bool(a_ok and b_ok), "amplitude_pct": amp, "bounce_pct": bnc,
           "amplitude_threshold": amp_thr, "bounce_threshold": bnc_thr,
           "amplitude_ok": a_ok, "bounce_ok": b_ok, "downtrend": down,
           "title_tag": "", "reason": "", "entry_after": str(cfg.get("empty_entry_open", "14:15"))}
    if out["enabled"]:
        out["title_tag"] = REVERSAL_TAG
        out["reason"] = ("短期极值反转豁免成立：当日振幅 %+.2f%% > %.1f%% 且自最低点反弹 %+.2f%% > %.1f%%"
                         " → 解除下跌期封印，仅允许 %s 后建仓"
                         % (amp, amp_thr, bnc, bnc_thr, out["entry_after"]))
    else:
        out["reason"] = ("极值反转豁免未成立：振幅 %+.2f%%（需 >%.1f%%）/ 反弹 %+.2f%%（需 >%.1f%%）"
                         % (amp, amp_thr, bnc, bnc_thr))
    return out


def gap_plan(snap, cfg, bars=None, now=None):
    """9:25 集合竞价后由 bot 调用：今开 vs 昨收 → 当日自动战术（只算一次并落库）。"""
    s = snap if isinstance(snap, dict) else {}
    out = {"enabled": int(_as_float(cfg.get("gap_enabled", 1), 1)) == 1,
           "mode": "none", "label": "常规", "gap_pct": None, "open": None,
           "pre_close": None, "triggered": False, "message": "", "reason": "",
           "date": today_key(now), "scan_clock": str(cfg.get("gap_scan_clock", "09:25")),
           "up_threshold": _as_float(cfg.get("gap_up_pct", 2.0), 2.0),
           "down_threshold": _as_float(cfg.get("gap_down_pct", -2.0), -2.0),
           "block_t_buy": False, "block_entry_morning": False,
           "require_below_vwap": False, "require_vol_shrink": False,
           "extreme_vol_ratio": _as_float(cfg.get("gap_anti_knife_vol_ratio", 0.35), 0.35)}
    if not out["enabled"]:
        out["reason"] = "跳空战术已按配置关闭"
        return out
    o, pre = _as_float(s.get("open")), _as_float(s.get("pre_close"))
    for b in reversed([x for x in (bars or []) if isinstance(x, dict)]):
        d = str(b.get("date") or "")[:10]
        if d == out["date"] and o <= 0:
            o = _as_float(b.get("open"))
        elif d < out["date"] and pre <= 0:
            pre = _as_float(b.get("close"))
    out["open"], out["pre_close"] = o, pre
    if o <= 0 or pre <= 0:
        out["reason"] = "今开 / 昨收不可得，跳空战术不启用（不额外否决）"
        return out
    gap = (o / pre - 1) * 100
    out["gap_pct"] = round(gap, 3)
    if gap > out["up_threshold"]:
        out.update({"mode": "anti_chase", "label": "防追高", "triggered": True,
                    "block_t_buy": True, "block_entry_morning": True,
                    "require_below_vwap": True, "require_vol_shrink": True,
                    "reason": "跳空高开 %+.2f%% > +%.1f%% → 防追高：早盘屏蔽建仓，推迟至 14:15 后且需现价回落 VWAP 下方 + 缩量；全天禁止正T低吸"
                              % (gap, out["up_threshold"])})
    elif gap < out["down_threshold"]:
        out.update({"mode": "anti_knife", "label": "防接飞刀", "triggered": True,
                    "block_t_buy": True, "block_entry_morning": True,
                    "require_vol_shrink": True,
                    "reason": "跳空低开 %+.2f%% < %.1f%% → 防接飞刀：早盘屏蔽建仓，14:15 后需极度缩量企稳；全天禁止正T低吸（极值反转豁免可解除缩量门槛）"
                              % (gap, out["down_threshold"])})
    else:
        out["reason"] = "跳空 %+.2f%% 未超阈值（+%.1f%% / %.1f%%），按常规战术执行" % (
            gap, out["up_threshold"], out["down_threshold"])
    if out["triggered"]:
        out["message"] = gap_message(gap)
    return out


def gap_gate(gap, cfg, sess=None, now=None, reversal=None, metrics=None):
    """把当日跳空战术翻译成规则层可直接使用的布尔值。"""
    g = gap if isinstance(gap, dict) else gap_plan({}, cfg)
    s = sess if isinstance(sess, dict) else session_snapshot()
    rev = reversal if isinstance(reversal, dict) else {}
    m = minutes_of(now)
    entry_open = _hhmm(cfg.get("empty_entry_open", "14:15"))
    morning_end = _hhmm(cfg.get("t_first_end", "11:30"))
    trig = bool(g.get("triggered")) and str(g.get("mode")) != "none"
    mode = str(g.get("mode") or "none")
    price, vwap = _as_float(s.get("price")), _as_float(s.get("vwap"))
    below = bool(price > 0 and vwap > 0 and price < vwap)
    strict = (_as_float(g.get("extreme_vol_ratio"), 0.35)
              if mode == "anti_knife" else _as_float(cfg.get("volume_shrink_ratio", 0.5), 0.5))
    vr = _as_float(s.get("vol_ratio"), 0.0)
    met = metrics if isinstance(metrics, dict) else {}
    if vr > 0:
        shrink = vr <= strict
        shrink_src = "5分钟量能比 %.3f ≤ %.2f" % (vr, strict)
    elif isinstance(met.get("5分钟缩量至50%以下"), bool):
        shrink = bool(met["5分钟缩量至50%以下"])
        shrink_src = "买点基础缩量布尔（量能比不可得）"
    else:
        shrink = False
        shrink_src = "量能数据不可得，保守判定未缩量"
    exempt = bool(rev.get("enabled")) and mode == "anti_knife"
    return {"enabled": trig, "mode": mode, "label": str(g.get("label") or "常规"),
            "gap_pct": g.get("gap_pct"), "message": str(g.get("message") or ""),
            "reason": str(g.get("reason") or ""),
            "block_t_buy": bool(trig and g.get("block_t_buy")),
            "block_entry_morning": bool(trig and g.get("block_entry_morning") and m < entry_open),
            "morning_block_all": bool(trig and g.get("block_entry_morning") and m <= morning_end),
            "entry_open": entry_open, "now_minutes": m,
            "require_below_vwap": bool(trig and g.get("require_below_vwap")),
            "below_vwap_ok": below,
            "require_vol_shrink": bool(trig and g.get("require_vol_shrink") and not exempt),
            "vol_shrink_ok": shrink, "vol_shrink_src": shrink_src,
            "vol_ratio": vr, "strict_ratio": strict,
            "reversal_exempt": exempt}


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


def direction_gate(market_context, cfg, phase_ctx=None, session=None, now=None):
    """把 bot 取数层的结果翻译成规则层可直接使用的闸门布尔值（不联网）。"""
    mc = market_context if isinstance(market_context, dict) else {}
    se = session if isinstance(session, dict) else {}
    ph = phase_ctx if isinstance(phase_ctx, dict) else {}
    reg = mc.get("regime") if isinstance(mc.get("regime"), dict) else {}
    ex = reg.get("exhaustion") if isinstance(reg.get("exhaustion"), dict) else {}
    mr = mc.get("macro_risk") if isinstance(mc.get("macro_risk"), dict) else {}
    sess = session_snapshot(se, mc)
    ov_gate = overseas_gate(mr, cfg, now=now, mctx=mc, sess=sess)
    # v12：三态红绿灯总控与 UI 共用同一份裁决结果
    traffic = traffic_lights(cfg, market_context=mc, macro_risk=mr,
                             overseas=mr.get("overseas"),
                             fundflow=mc.get("fundflow"), sess=sess,
                             overseas_vol=mc.get("overseas_vol"), now=now,
                             vp13=mc.get("vp13"), macro13=mc.get("macro13"),
                             freshness=mc.get("freshness"))
    # v12.4 尾盘解锁：卡片1 已降级为黄灯时，同步解除 v10「当日高危锁定」的静默，
    # 改为苛刻放行；否则会出现「界面黄灯、后台仍禁止买入」的新脱节。
    _cons = traffic.get("overseas_consensus") if isinstance(traffic, dict) else {}
    if isinstance(_cons, dict) and _cons.get("tail_unlocked"):
        ov_gate = dict(ov_gate)
        ov_gate["block_all_buy"] = False
        ov_gate["high"] = False
        ov_gate["degrade"] = True
        ov_gate["level"] = "degrade"
        ov_gate["label"] = "降级·尾盘解锁"
        ov_gate["degrade_require"] = True
        ov_gate["reason"] = ("【外围尾盘解锁】14:15-14:50 外围已脱离极值/共振区间，"
                             "红灯降级为黄灯（苛刻放行，给 A 股尾盘一次抄底机会）")
        ov_gate["tag"] = ""
        ov_gate["locked"] = False
        ov_gate["notes"] = [n for n in (ov_gate.get("notes") or [])
                            if "高危" not in n and "静默" not in n] + [ov_gate["reason"]]
    rev = extreme_reversal_exemption(sess, cfg, reg)
    # v12.6 位置感知：高位减半 / 中位不干预 / 低位博弈豁免（与衰竭豁免并列）
    loc = location_gate(mc, cfg)
    low_bet = low_zone_exemption(mc, sess, cfg, now=now)
    gap = mc.get("gap") if isinstance(mc.get("gap"), dict) else se.get("gap")
    gg = gap_gate(gap, cfg, sess, now=now, reversal=rev)
    regime_block = bool(reg.get("allow_buy") is False and not ex.get("enabled")
                        and not rev["enabled"] and not low_bet["enabled"])
    return {
        "enabled": bool(mc),
        "fundflow_veto": bool(mc.get("fundflow_veto")),
        "daily_block_long": bool(mc.get("daily_block_long")),
        "daily_downweight": bool(mc.get("daily_downweight")),
        "daily_down": bool(mc.get("daily_down")),
        "block_close": bool(mc.get("block_close")),
        "regime": reg.get("regime", "shock"),
        "regime_label": reg.get("label", "震荡期"),
        "regime_block_long": regime_block,
        "exhaustion": bool(ex.get("enabled")),
        "extreme_reversal": bool(rev["enabled"]),
        "reversal_reason": rev["reason"], "reversal_tag": rev["title_tag"],
        "gap": gg, "gap_raw": gap if isinstance(gap, dict) else {},
        "min_buy_amount": _as_float(cfg.get("min_buy_amount", 3000.0), 3000.0),
        "fundflow_below_vwap": bool(mc.get("fundflow_below_vwap")),
        "fundflow_veto_reason": str(mc.get("fundflow_veto_reason") or ""),
        "take_profit_pct": reg.get("take_profit_pct"),
        "macro_brake": bool(mr.get("brake")),
        "macro_news_brake": bool(mr.get("news_brake")),
        "macro_crash_brake": bool(mr.get("crash_brake")),
        "macro_reason": str(mr.get("reason") or ""),
        # ── v12.6 基于历史分位的位置感知 ──
        "location": loc, "low_bet": low_bet,
        "location_high": loc["high"], "location_low": loc["low"],
        # ── v10 外围分级联动风控 ──
        "overseas": mr.get("overseas") if isinstance(mr.get("overseas"), dict) else {},
        "overseas_gate": ov_gate,
        "overseas_level": ov_gate["level"],
        "overseas_label": ov_gate["label"],
        "overseas_high": ov_gate["high"],
        "overseas_degrade": ov_gate["degrade"],
        "overseas_block_buy": ov_gate["block_all_buy"],
        "overseas_degrade_ok": ov_gate["degrade_ok"],
        "overseas_tag": ov_gate["tag"],
        "overseas_reason": ov_gate["reason"],
        # ── v12 三态红绿灯总控 ──
        "traffic": traffic,
        "traffic_overall": traffic["overall"],
        "traffic_red": traffic["any_red"],
        "traffic_yellow": traffic["any_yellow"],
        "traffic_banner": traffic["banner"]["text"],
        "traffic_env_tag": traffic["control"]["env_tag"],
        "traffic_degrade_ok": traffic["degrade_ok"],
        "close_action": ph.get("close_action"),
        "phase": ph.get("phase"),
        "notes": [str(x) for x in (mc.get("notes") or [])] +
                 [str(x) for x in (mr.get("notes") or [])] +
                 [str(x) for x in ov_gate["notes"]] +
                 [str(x) for x in traffic["notes"]],
    }


def _veto_reason(g):
    parts = []
    if g.get("overseas_block_buy"):
        parts.append("外围联动风控（" + (g.get("overseas_reason") or "跨市场急跌") + "）")
    if g.get("macro_brake"):
        parts.append("宏观与新闻风控刹车（" + (g.get("macro_reason") or "重大利空/市场异常") + "）")
    if g.get("regime_block_long"):
        parts.append("下跌期禁止做多（MA20 连续向下，衰竭豁免未成立）")
    if g["fundflow_veto"]:
        parts.append(g.get("fundflow_veto_reason") or
                     "主力资金大额净流出且现价跌破 VWAP（资金流否决器）")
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
    g = direction_gate(market_context, cfg, ph, session=session, now=now)
    ov = g["overseas_gate"]
    tr = g.get("traffic") if isinstance(g.get("traffic"), dict) else traffic_lights(cfg)
    band = [dict(s) for s in (band_signals or []) if isinstance(s, dict)]
    out_t = []
    # ── v12.6 位置感知：只在高位/低位做特殊干预，中位区与数据不足完全按原逻辑 ──
    _lb = g.get("low_bet") if isinstance(g.get("low_bet"), dict) else {}
    _loc = dict(g.get("location") or {}) or location_gate({}, cfg)
    _loc["amount_factor"] = _as_float(_loc.get("amount_factor"), 1.0)
    _loc["low_bet"] = bool(_lb.get("enabled"))
    _loc["location_tag"] = str(_lb.get("tag") or "") if _lb.get("enabled") else ""
    if _lb.get("enabled"):
        _loc["amount_factor"] = _as_float(_lb.get("ratio"), LOC_LOW_BET_RATIO)
    notes.append("位置感知：" + str(_loc.get("ui_text") or LOC_NO_DATA_NOTE)
                 + (" ｜ 高位买入金额 × %.1f" % _loc["amount_factor"] if _loc.get("high") else "")
                 + (" ｜ 低位博弈豁免成立（仓位 30%）" if _lb.get("enabled") else "")
                 + (" ｜ 中位区不干预" if _loc.get("mid") else ""))
    if _lb.get("enabled"):
        _buys = [s for s in band if str(s.get("type")) == "buy_point"]
        if not _buys:
            band.append({"type": "buy_point", "metrics": {}, "low_bet": True})
            notes.append("位置感知：低位博弈豁免已解除下跌期封印，注入一次【低位博弈】买点（仓位 30%）")
        else:
            # 已有买点时收敛为唯一一个「低位博弈」买点，保证当日只允许触发一次
            _only = dict(_buys[0])
            _only["low_bet"] = True
            band = [s for s in band if str(s.get("type")) != "buy_point"] + [_only]
            notes.append("位置感知：低位博弈豁免已解除下跌期封印，买点转为一次【低位博弈】买点（仓位 30%）")
    # ── v7 买点分级上下文 ──
    mode = position_mode(state, session, market_context)
    sess = session_snapshot(session, market_context)
    sq = squeeze_check(sess, cfg)
    cg = chase_guard_gate(sess, cfg)
    win_ok, win_why = entry_window(mode, cfg, now)
    gap, gap_raw, min_hits, stop_hits, chase_hits = g["gap"], g.get("gap_raw") or {}, [], [], []
    notes.append("买点分级：%s → %s" % (
        "空仓建仓（底仓=0，只做隔夜）" if mode == "empty" else "底仓做T（底仓>0，日内闭环）",
        win_why))
    if sq["blocked"]:
        notes.append("防踏空屏蔽生效：" + sq["reason"])
    if gap["enabled"]:
        notes.append("跳空自动战术（%s）：%s" % (gap["label"], gap["reason"]))
    if g["extreme_reversal"]:
        notes.append("极值反转豁免：" + g["reversal_reason"])

    # ── P0.5 方向闸门摘要（后台计算，界面可选择性展示） ──
    if g["enabled"]:
        for n in g["notes"][:2]:
            notes.append("方向闸门：" + n)
    # ── v12 三态红绿灯总控摘要（后台日志可见，UI 与实际裁决同源） ──
    for n in tr["notes"]:
        notes.append(str(n))
    # ── v14 共享风控 + 唯一轨道裁决（与 UI 同源，避免「显示绿灯却静默」） ──
    _v13 = (market_context or {}).get("v13_tracks") if isinstance(market_context, dict) else None
    _v13 = _v13 if isinstance(_v13, dict) else {}
    _sh = _v13.get("shared") if isinstance(_v13.get("shared"), dict) else {}
    _t1 = _v13.get("track1") or {}
    if _v13:
        notes.append("唯一轨道（缩量回踩）：" + _t1.get("reason", "")[:160])
        for n in (_sh.get("notes") or [])[:4]:
            notes.append("共享风控：" + str(n))
        if _sh.get("block_entry"):
            kept = []
            for s in band:
                if str(s.get("type")) == "buy_point":
                    why = "v13 共享风控：暂停所有空仓建仓（任一红灯 / 量价黄灯 / 宏观黄灯）"
                    notes.append(why)
                    vetoes.append({"type": "buy_point", "by": "v13_shared", "reason": why})
                else:
                    kept.append(s)
            band = kept
        if _sh.get("block_t_buy"):
            out_t_pre = []
            for s in (t_signals or []):
                if isinstance(s, dict) and str(s.get("type")) == "t_buy":
                    why = "v13 共享风控：任一红灯 → 静默正T低吸（反T高抛与止损提醒仍放行）"
                    notes.append(why)
                    vetoes.append({"type": "t_buy", "by": "v13_shared", "reason": why})
                else:
                    out_t_pre.append(s)
            t_signals = out_t_pre
        # 轨道标签：把待确认计划的轨道标签挂到放行的买点上
        _pending = [_t1] if _t1.get("allowed") else []
        if _pending and band:
            for s in band:
                if str(s.get("type")) == "buy_point":
                    s["track_tag"] = _pending[0].get("tag")
                    s["track"] = (_pending[0].get("plan") or {}).get("track")
                    s["track_plan"] = _pending[0].get("plan")
        # 量价黄灯下正T低吸仅限有底仓 + 极度缩量 + 结构止跌，推送附【量价弱势·仅做T】
        if _sh.get("vp_weak"):
            for s in (t_signals or []):
                if isinstance(s, dict) and str(s.get("type")) == "t_buy":
                    s["vp_tag"] = _sh.get("vp_tag") or VP_WEAK_TAG
                    s["vp_requires"] = ["有可做T底仓", "同时段极度缩量", "结构止跌"]
        if _sh.get("macro_stress"):
            for s in (t_signals or []):
                if isinstance(s, dict):
                    s["env_tag"] = _sh.get("env_tag") or ENV_STRESS_TAG
        # v13 起宏观灯统一由 v13_macro 裁决；旧的 v10 分级联动闸门退居展示，
        # 不再越权否决（避免 10:00-14:50 旧窗口与动态共振阈值冲突）。
        ov = dict(ov, enabled=False, block_all_buy=False, high=False, degrade=False,
                  degrade_require=False, degrade_ok=True)
        # v14 唯一轨道条件已统一覆盖：旧 v7 买点分级 / 尾盘窗口确认 / 逼空 / 跳空战术 /
        # 防动态追跌不再重复否决（保留最小金额与结构防线最终校验作双保险）。
        mode, win_ok, win_why = "empty", True, "v14 唯一轨道时间窗口已统一裁决"
        sq, cg = dict(sq, blocked=False), dict(cg, blocked=False)
        # 黄灯苛刻条件改由 v13 轨道 checks 裁决，旧「极度地量+资金净流入」口径不再误杀
        tr = dict(tr)
        tr["control"] = dict(tr["control"], degrade_require=False)
        tr["degrade_ok"] = True
    else:
        _v13 = {}
    # ── v10 外围联动风控（最高优先级，独立于国内情绪） ──
    if ov["enabled"]:
        for n in ov["notes"][:3]:
            notes.append("外围联动风控：" + n)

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
        # ── v12.6 低位博弈专用通道 ──
        # 只保留「外围高危静默 / 三态红灯静默 / 最小金额防呆」，绕过与「抓绝对大底」
        # 冲突的尾盘企稳、防动态追跌、防踏空、跳空门槛及黄灯苛刻条件。
        if s.get("low_bet"):
            if ov["enabled"] and ov["block_all_buy"]:
                why = "低位博弈被外围高危红灯否决：" + ov["reason"]
                notes.append(why)
                vetoes.append({"type": "buy_point", "by": "overseas_high", "reason": why})
                continue
            if tr["any_red"]:
                why = "低位博弈被三态红灯否决：" + tr["banner"]["text"]
                notes.append(why)
                vetoes.append({"type": "buy_point", "by": "traffic_red", "reason": why})
                continue
            chk = min_amount_check(s, cfg)
            if chk["blocked"]:
                notes.append("低位博弈最小金额限制：" + chk["reason"])
                vetoes.append({"type": "buy_point", "by": "min_buy_amount", "reason": chk["reason"]})
                continue
            notes.append("位置感知：低位博弈买点已放行（" + str(_lb.get("reason") or "") + "）")
            kept.append(s)
            continue
        # ── v10 P0.3 外围分级联动风控（高危全静默 / 降级苛刻放行 / 忽略不干预） ──
        if ov["enabled"] and ov["block_all_buy"]:
            why = "P0.3 外围高危（强制静默）：缩量买点已暂停 — " + ov["reason"]
            notes.append(why)
            vetoes.append({"type": "buy_point", "by": "overseas_high", "reason": ov["reason"]})
            continue
        if ov["enabled"] and ov["degrade_require"] and not ov["degrade_ok"]:
            why = ("P0.3 外围降级（逆势独立条件未满足）：" +
                   "、".join(ov["degrade_missing"]) + " → 建仓静默，不封杀")
            notes.append(why)
            vetoes.append({"type": "buy_point", "by": "overseas_degrade", "reason": why})
            continue
        # ── v12 仅黄灯：建仓需极度苛刻（极度地量 / 站上VWAP / 主力净流入） ──
        if tr["control"]["degrade_require"] and not tr["degrade_ok"]:
            why = ("总控黄灯（降级提门槛）：苛刻条件未满足（" +
                   "、".join(tr["degrade_missing"]) + "）→ 建仓静默")
            notes.append(why)
            vetoes.append({"type": "buy_point", "by": "traffic_yellow", "reason": why})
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
        tail_ok, tail_why = ((True, "v13 轨道条件已统一裁决") if _v13
                             else tail_confirm(sess, cfg, s.get("metrics")))
        if not tail_ok:
            notes.append("P0.4-B 尾盘窗口确认未通过：" + tail_why)
            vetoes.append({"type": "buy_point", "by": "tail_confirm", "reason": tail_why})
            continue
        if sq["blocked"]:
            notes.append("P0.4-C 单边逼空：空仓建仓全天静默 — " + sq["reason"])
            vetoes.append({"type": "buy_point", "by": "squeeze_block", "reason": sq["reason"]})
            continue
        # ── v8 P0.4-D 最小买入金额（防手续费陷阱） ──
        chk = min_amount_check(s, cfg)
        if chk["blocked"]:
            notes.append("P0.4-D 最小买入金额限制：" + chk["reason"])
            vetoes.append({"type": "buy_point", "by": "min_buy_amount", "reason": chk["reason"]})
            min_hits.append({"type": "buy_point", "amount": chk["amount"],
                             "threshold": chk["threshold"], "reason": chk["reason"]})
            continue
        # ── v8 P0.4-E 跳空自动战术（全自动后台应对，无 UI 警告） ──
        gg = gap_gate(gap_raw, cfg, sess, now=now,
                      reversal={"enabled": g["extreme_reversal"]}, metrics=s.get("metrics"))
        if _v13:
            gg = dict(gg, block_entry_morning=False, morning_block_all=False,
                      require_below_vwap=False, require_vol_shrink=False)
        if gg["block_entry_morning"] or gg["morning_block_all"]:
            why = "跳空防守：早盘强制屏蔽所有建仓信号，建仓推迟至 %s 后" % _clock(gg["entry_open"])
            notes.append("P0.4-E " + why)
            vetoes.append({"type": "buy_point", "by": "gap_morning", "reason": why})
            continue
        if gg["require_below_vwap"] and not gg["below_vwap_ok"]:
            why = "防追高：现价 %.4f 未回落到 VWAP %.4f 下方，尾盘建仓静默" % (sess["price"], sess["vwap"])
            notes.append("P0.4-E " + why)
            vetoes.append({"type": "buy_point", "by": "gap_below_vwap", "reason": why})
            continue
        if gg["require_vol_shrink"] and not gg["vol_shrink_ok"]:
            why = ("防接飞刀：14:15 后未满足极度缩量企稳（%s，阈值 %.2f），建仓静默"
                   % (gg["vol_shrink_src"], gg["strict_ratio"]))
            notes.append("P0.4-E " + why)
            vetoes.append({"type": "buy_point", "by": "gap_vol_shrink", "reason": why})
            continue
        if gg["reversal_exempt"]:
            notes.append("P0.4-E 极值反转豁免已解除防接飞刀的极度缩量门槛（14:15 时间铁律不变）")
        # ── v9 P0.4-F 结构防线最终校验：发出买入信号前的最后一道 ──
        fchk = stop_below_price_check(s, sess)
        if fchk["blocked"]:
            notes.append("P0.4-F 结构防线最终校验：" + fchk["reason"])
            vetoes.append({"type": "buy_point", "by": "abs_stop_above_price",
                           "reason": fchk["reason"]})
            stop_hits.append(fchk["reason"])
            continue
        # ── v9.1 P0.4-G 防动态追跌（今日低点实时变化，禁止贴着最低点接飞刀） ──
        if cg["blocked"]:
            notes.append("P0.4-G 防动态追跌：买入信号已静默（" + cg["reason"] + "）")
            vetoes.append({"type": "buy_point", "by": "chase_guard", "reason": cg["reason"]})
            chase_hits.append(cg["reason"])
            continue
        # ── v12 总控红灯补漏：结构类红灯已由 P0.4-G 精确归因，其余红灯在此统一静默 ──
        if tr["any_red"]:
            why = "总控红灯（强制静默）：缩量买点已暂停 — " + tr["banner"]["text"]
            notes.append(why)
            vetoes.append({"type": "buy_point", "by": "traffic_red", "reason": why})
            continue
        notes.append("P0.4-B 尾盘建仓放行：" + tail_why + "；" + win_why)
        s["gap_note"] = gap["message"]
        s["reversal_tag"] = REVERSAL_TAG if g["extreme_reversal"] else ""
        s["overseas_tag"] = ov["tag"] if ov["enabled"] else ""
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
        if t == "t_buy":
            # ── v9.1 P0.4-G：scope=all 时新发起的正T低吸同样受防追跌约束 ──
            # 下午「闭环配对接回」是上午高抛后的配对必需动作，不算接飞刀建仓，豁免。
            is_pair_now = (ph["phase"] == "close" and t == ph["close_action"])
            # ── v10 P0.3 外围分级：高危全静默（含闭环接回）；降级仅约束新发起低吸 ──
            if ov["enabled"] and ov["block_all_buy"]:
                why = "P0.3 外围高危（强制静默）：正T低吸已暂停 — " + ov["reason"]
                notes.append(why)
                vetoes.append({"type": "t_buy", "by": "overseas_high", "reason": ov["reason"]})
                continue
            if ov["enabled"] and ov["degrade_require"] and not ov["degrade_ok"] and not is_pair_now:
                why = ("P0.3 外围降级：正T低吸未满足逆势独立三条件（" +
                       "、".join(ov["degrade_missing"]) + "），静默")
                notes.append(why)
                vetoes.append({"type": "t_buy", "by": "overseas_degrade", "reason": why})
                continue
            if cg["blocked"] and cg["scope"] == "all" and not is_pair_now:
                notes.append("P0.4-G 防动态追跌：正T低吸已静默（" + cg["reason"] + "）")
                vetoes.append({"type": "t_buy", "by": "chase_guard", "reason": cg["reason"]})
                chase_hits.append(cg["reason"])
                continue
            # ── v12 总控红灯：静默所有正T低吸（含闭环接回）；t_sell 不在本分支，始终可放行 ──
            if tr["any_red"]:
                why = "总控红灯（强制静默）：正T低吸已暂停 — " + tr["banner"]["text"]
                notes.append(why)
                vetoes.append({"type": "t_buy", "by": "traffic_red", "reason": why})
                continue
            chk2 = min_amount_check(s, cfg)
            if chk2["blocked"]:
                notes.append("P0.4-D 最小买入金额限制：正T低吸被静默 — " + chk2["reason"])
                vetoes.append({"type": "t_buy", "by": "min_buy_amount", "reason": chk2["reason"]})
                min_hits.append({"type": "t_buy", "amount": chk2["amount"],
                                 "threshold": chk2["threshold"], "reason": chk2["reason"]})
                continue
            if gap["block_t_buy"]:
                why = "跳空防守：今日%s（跳空 %s），全天强制禁止正T低吸（含下午闭环接回）" % (
                    gap["label"], ("%+.2f%%" % gap["gap_pct"]) if gap["gap_pct"] is not None else "—")
                notes.append("P0.4-E " + why)
                vetoes.append({"type": "t_buy", "by": "gap_block_t_buy", "reason": why})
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
        item["gap_note"] = gap["message"]
        # ── v12 仅黄灯：做T正常执行，推送标题附【环境承压】（metrics.title_tag 由 bot 直接取用） ──
        if tr["control"]["env_tag"]:
            _met = dict(item.get("metrics") or {})
            _tag = str(_met.get("title_tag") or "")
            if ENV_STRESS_TAG not in _tag:
                _met["title_tag"] = _tag + ENV_STRESS_TAG
            item["metrics"] = _met
            item["env_tag"] = ENV_STRESS_TAG
        item["t_phase"], item["t_context"] = ph["phase"], t_context
        out_t.append(item)
    if not out_t and t_signals and allowed:
        notes.append("做T未产生信号：指标或利润门槛未达标")
    # v9.1：只要本轮有买入信号被静默、且防追跌条件成立，后台日志统一记录原文
    # （覆盖 tail_confirm / 窗口 / 闸门等先于 P0.4-G 拦下的路径）
    if cg["blocked"] and any(str(v.get("type")) in ("buy_point", "t_buy") for v in vetoes):
        notes.append(CHASE_LOG + "（" + cg["reason"] + "）")
    # ── v12.6 位置感知落到每个放行信号（UI / 微信推送 / 仓位精算同源） ──
    for s in band + out_t:
        t = str(s.get("type") or "")
        if t not in ("buy_point", "t_buy"):
            continue
        m = dict(s.get("metrics") or {})
        s["metrics"] = m
        s["location"] = dict(_loc)
        if _loc.get("high"):
            s["location_warn"] = _loc["warn"]
            m["location_warn"] = _loc["warn"]
            m["location_factor"] = _loc["amount_factor"]
            if t == "buy_point":
                for k in ("suggest_amount", "final_amount", "amount", "actual_amount"):
                    v = _as_float(m.get(k), 0.0)
                    if v > 0:
                        m[k] = round(v * _loc["amount_factor"], 2)
                notes.append("位置感知：高位区买点金额已强制 × 0.5，推送附高位警告")
        elif s.get("low_bet"):
            s["location_tag"] = _loc["location_tag"]
            m["location_tag"] = _loc["location_tag"]
            m["location_factor"] = _loc["amount_factor"]
            m["location_ratio"] = _loc["amount_factor"]
            s["location_reason"] = str(_lb.get("reason") or "")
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
                           "squeeze_block": sq["blocked"], "index_pct": sq["index_pct"],
                           "min_buy_amount": g["min_buy_amount"],
                           "min_amount_block": bool(min_hits),
                           "min_amount_hits": min_hits,
                           "min_amount_reason": min_hits[0]["reason"] if min_hits else "",
                           "stop_check_block": bool(stop_hits),
                           "stop_check_reason": stop_hits[0] if stop_hits else "",
                           "chase_guard_block": bool(chase_hits),
                           "chase_guard_reason": chase_hits[0] if chase_hits else "",
                           "chase_bounce_pct": cg["threshold_pct"],
                           "chase_bounce_actual": cg["bounce_pct"],
                           "chase_day_low": cg["day_low"],
                           "gap_mode": gap["mode"], "gap_pct": gap["gap_pct"],
                           "gap_label": gap["label"], "gap_message": gap["message"],
                           "gap_block_t_buy": gap["block_t_buy"],
                           "extreme_reversal": g["extreme_reversal"],
                           "reversal_reason": g["reversal_reason"],
                           "amplitude_pct": sess["amplitude_pct"],
                           "bounce_pct": sess["bounce_pct"],
                           "overseas_level": ov["level"] if ov["enabled"] else "off",
                           "overseas_label": ov["label"] if ov["enabled"] else "窗口外/未启用",
                           "overseas_high": bool(ov["enabled"] and ov["high"]),
                           "overseas_degrade": bool(ov["enabled"] and ov["degrade"]),
                           "overseas_block_buy": bool(ov["enabled"] and ov["block_all_buy"]),
                           "overseas_degrade_ok": ov["degrade_ok"],
                           "overseas_degrade_missing": ov["degrade_missing"],
                           "overseas_tag": ov["tag"],
                           "overseas_reason": ov["reason"] if ov["enabled"] else "",
                           "overseas_sox_pct": ov["sox_pct"],
                           # ── v12：UI 与实际裁决共用同一份三态结果（防歧义） ──
                           "traffic": tr,
                           "traffic_overall": tr["overall"],
                           # ── v14 动态共振 / 量价估算 / 唯一轨道 / 新鲜度 ──
                           "v13_macro": tr.get("v13_macro"),
                           "v13_volprice": tr.get("v13_volprice"),
                           "v13_freshness": tr.get("v13_freshness"),
                           "v13_tracks": _v13 or None,
                           "v13_shared": _sh or None,
                           # ── v12.6 位置感知 ──
                           "location": dict(_loc), "low_bet": dict(_lb),
                           "location_high": bool(_loc.get("high")),
                           "location_low": bool(_loc.get("low")),
                           "location_pct": _loc.get("pct"),
                           "location_note": _loc.get("note"),
                           "location_ui_text": _loc.get("ui_text"),
                           "location_amount_factor": _loc.get("amount_factor"),
                           "traffic_banner": tr["banner"]["text"],
                           "traffic_env_tag": tr["control"]["env_tag"],
                           "traffic_degrade_ok": tr["degrade_ok"],
                           "fundflow_below_vwap": g["fundflow_below_vwap"],
                           "fundflow_veto_reason": g["fundflow_veto_reason"]}}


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
             "🌍 外围分级：%s — %s" % (
                 g["overseas_label"],
                 g["overseas_reason"] or
                 ("未触发（隔夜 SOX %s）" % overseas_pct_text(g["overseas_gate"]["sox_pct"]))),
             "🚦 三态红绿灯：%s ｜ 总控 %s ｜ 红灯 %s ｜ 黄灯 %s" % (
                 LIGHT_ICON[g["traffic"]["overall"]] + " " + g["traffic"]["banner"]["label"],
                 g["traffic"]["banner"]["text"],
                 "、".join(g["traffic"]["red_names"]) or "无",
                 "、".join(g["traffic"]["yellow_names"]) or "无"),
             "🎛️ 市场场景：%s（止盈 %+.1f%% / %s%s）" % (
                 g["regime_label"], _as_float(g["take_profit_pct"], 3.0),
                 "允许买入" if not g["regime_block_long"] else "禁止买入",
                 " · 衰竭豁免已解除封印" if g["exhaustion"] else ""),
             "⏰ 买点分级：%s → %s" % (
                 "空仓建仓（底仓=0，只做隔夜）" if position_mode(state) == "empty"
                 else "底仓做T（底仓>0，日内闭环）",
                 entry_window(position_mode(state), cfg, now)[1]),
             "💵 最小买入金额：%s 元（最终建议金额低于此值静默）" % _as_float(cfg.get("min_buy_amount", 3000.0), 3000.0),
             "🛑 防动态追跌：现价需严格 > 今日低点 ×(1+%.1f%%)，否则静默买入信号" % _as_float(
                 cfg.get("chase_bounce_pct", 0.5), 0.5),
             "🔄 极值反转豁免：振幅 >%.1f%% 且自最低点反弹 >%.1f%% → %s（仅 %s 后建仓）" % (
                 _as_float(cfg.get("reversal_amplitude_pct", 5.0), 5.0),
                 _as_float(cfg.get("reversal_bounce_pct", 3.0), 3.0),
                 "已解除下跌期封印" if g["extreme_reversal"] else "未成立",
                 cfg.get("empty_entry_open", "14:15")),
             FUND_VETO_NOTE, DAILY_FILTER_NOTE,
             REGIME_NOTE, STRUCTURE_NOTE, MACRO_NOTE, WINDOW_NOTE, SQUEEZE_NOTE,
             MIN_AMOUNT_NOTE, GAP_NOTE, REVERSAL_NOTE, STOP_CHECK_NOTE, CHASE_GUARD_NOTE,
             OVERSEAS_NOTE, LIGHT_NOTE, DYNAMIC_NOTE, LOCATION_NOTE,
             "波段窗口 %s-%s；做T首动作 %s-%s；闭环 %s-%s" % (
                 cfg.get("band_signal_open", "10:00"), cfg.get("band_signal_close", "14:50"),
                 cfg.get("t_first_start", "10:00"), cfg.get("t_first_end", "11:30"),
                 cfg.get("t_close_start", "13:00"), cfg.get("t_close_end", "14:45"))]
    return lines


# ══════════════════════════════════════════════════════════════════════════════
# v14.0 完整升级（纯计算层，仅标准库，不联网 / 不读写状态）——唯一轨道
#   ① 宏观与外围动态共振阈值（20日波动率 × 2.5，钳制 1.5%~5.0%，样本不足回退）
#   ② 主力资金改量价估算（三态互斥全覆盖、同时段量比、红灯连续 10 分钟）
#   ③ 唯一交易轨道：缩量回踩低吸（早段 / 尾盘位置过滤 + 共享风控）
#   ④ 信号—持仓绑定（待确认计划 / 确认锁定 / 忽略解锁）
#   ⑤ 数据时段 / 新鲜度 / 盲区防守
# ══════════════════════════════════════════════════════════════════════════════
import math as _math

V13_FALLBACK = {"sox": 0.03, "nq": 0.02, "nvda": 0.035, "nikkei": 0.025, "kospi": 0.025}
V13_DYN_KEYS = ("sox_pct", "nq_pct", "nvda_pct", "sox_fut_pct", "nikkei_pct", "kospi_pct")
V13_LABELS = {"sox_pct": "隔夜SOX", "nq_pct": "纳指期指", "nvda_pct": "英伟达夜盘",
              "sox_fut_pct": "费半期指", "nikkei_pct": "日经225", "kospi_pct": "韩国KOSPI"}
V13_FALLBACK_KEY = {"sox_pct": "sox", "nq_pct": "nq", "nvda_pct": "nvda",
                    "sox_fut_pct": "sox", "nikkei_pct": "nikkei", "kospi_pct": "kospi"}
V13_SAMPLE_NOTE = "样本不足，使用保守固定阈值"
V13_US_KEYS = ("sox_fut_pct", "nvda_pct")      # 固定极值 6.0%（费半期指 / 英伟达夜盘）
V13_ASIA_KEYS = ("nikkei_pct", "kospi_pct")    # 固定极值 5.0%（日经225 / 韩国KOSPI）
# v15：费半期指无原生免费源（fetch_status=unsupported），属可选外围。
# 确实拿不到时只是「不参与共振」，不得因此额外亮黄灯/红灯；盲区只认必需实时外围。
V13_REQUIRED_LIVE_KEYS = ("nq_pct", "nvda_pct", "nikkei_pct", "kospi_pct")
V13_OPTIONAL_LIVE_KEYS = ("sox_fut_pct",)
V13_VP_NOTE = "量价估算，非真实主力资金，仅作风控压力表"
V13_BASIS_CUM = "同时段比较：当前累计成交量 / 过去5日同一时刻累计均量的均值"
V13_BASIS_ROLL = "同时段比较：近20分钟滚动均量 / 过去5日同20分钟均量"
TRACK1_TAG = "【轨道一·缩量回踩】"
VP_WEAK_TAG = "【量价弱势·仅做T】"


def _v13_std(seq):
    """样本标准差（序列单位：百分数，如 -1.2 表示 -1.2%）。异常返回 None。"""
    try:
        xs = [float(x) for x in (seq or [])
              if isinstance(x, (int, float)) and not isinstance(x, bool) and x == x and _math.isfinite(float(x))]
        if len(xs) < 2:
            return None, len(xs)
        m = sum(xs) / len(xs)
        sd = _math.sqrt(sum((x - m) ** 2 for x in xs) / (len(xs) - 1))
        return (sd if _math.isfinite(sd) and sd > 0 else None), len(xs)
    except Exception:
        return None, 0


def dynamic_thresholds(vol_map, cfg=None):
    """每个品种过去 20 个完整交易日日收益率标准差 × 倍数 → 动态共振阈值（百分数，正数）。

    - 钳制 [macro_dynamic_min, macro_dynamic_max]（默认 1.5% ~ 5.0%，配置以小数给出）。
    - 样本不足 20 日 / 标准差为 0 或 NaN → 回退固定保守阈值并标注「样本不足，使用保守固定阈值」。
    返回 {"thresholds":{key:正数阈值}, "detail":{key:{...}}, "fallback_keys":[...],
          "notes":[...], "multiplier":..., "window":..., "min":..., "max":...}
    """
    cfg = cfg if isinstance(cfg, dict) else {}
    vol_map = vol_map if isinstance(vol_map, dict) else {}
    mult = _as_float(cfg.get("macro_vol_multiplier", 2.5), 2.5)
    win = int(_as_float(cfg.get("macro_vol_window", 20), 20))
    lo = abs(_as_float(cfg.get("macro_dynamic_min", 0.015), 0.015)) * 100.0
    hi = abs(_as_float(cfg.get("macro_dynamic_max", 0.05), 0.05)) * 100.0
    fb = cfg.get("macro_fallback_fixed") if isinstance(cfg.get("macro_fallback_fixed"), dict) else V13_FALLBACK
    thresholds, detail, fb_keys, notes = {}, {}, [], []
    for k in V13_DYN_KEYS:
        sd, n = _v13_std(vol_map.get(k))
        fk = V13_FALLBACK_KEY[k]
        fixed = abs(_as_float(fb.get(fk, V13_FALLBACK[fk]), V13_FALLBACK[fk])) * 100.0
        if sd is None or n < win:
            thr, src = fixed, "fallback"
            fb_keys.append(k)
            notes.append("%s：%s（%d/%d 日样本，阈值 %.2f%%）"
                         % (V13_LABELS[k], V13_SAMPLE_NOTE, n, win, thr))
        else:
            raw = sd * mult
            thr = max(lo, min(hi, raw))
            src = "dynamic"
            notes.append("%s：20日波动率 %.2f%% × %.1f = %.2f%% → 钳制后 %.2f%%"
                         % (V13_LABELS[k], sd, mult, raw, thr))
        thresholds[k] = thr
        detail[k] = {"key": k, "label": V13_LABELS[k], "threshold": thr,
                     "source": src, "samples": n, "window": win,
                     "std": sd, "fixed": fixed, "fallback": src == "fallback",
                     "clamped": bool(src == "dynamic" and (sd * mult < lo or sd * mult > hi))}
    return {"thresholds": thresholds, "detail": detail, "fallback_keys": fb_keys,
            "notes": notes, "multiplier": mult, "window": win, "min": lo, "max": hi,
            "fallback": bool(fb_keys)}


def v13_suspended(now=None, cfg=None):
    """盘前 / 午休 11:30-13:00 / 收盘后 → 暂停盘中判定与推送，只保留展示。"""
    now = now or now_cn()
    ok, why = is_trading_day(now)
    m = minutes_of(now)
    if not ok:
        return True, "非交易日（%s），暂停盘中判定与推送，仅展示" % why
    if m < 9 * 60 + 30:
        return True, "盘前（9:30 前），暂停盘中判定与推送，仅展示"
    if 11 * 60 + 30 <= m < 13 * 60:
        return True, "午休 11:30-13:00，暂停盘中判定与推送，仅展示"
    if m >= 15 * 60:
        return True, "收盘后，暂停盘中判定与推送，仅展示"
    return False, "连续竞价时段（9:30-11:30 / 13:00-15:00）"


def v13_macro(ov, cfg=None, *, dyn=None, fstat=None, score=None,
              fresh=None, now=None, locked=False):
    """宏观与外围风控 v13：动态共振 + 固定极值 + 新闻情绪，全天实时刷新不锁死。

    红：任一实时品种触发固定极值 / 有效参与品种≥2 触发动态共振 / 新闻情绪 < -0.8 /
        外围实时数据获取失败（盲区防守）。
    黄：仅 1 个品种触发动态共振 / 情绪 -0.5~-0.8 / 新闻情绪获取失败（未知）。
    绿：其余。盘中收窄实时降级、恶化实时升级，全天动态。
    隔夜 SOX 仅 9:30-10:00 参与共振与判定；10:00 后不参与共振计数和盘中实时降级
    （数值仍展示），改用实时纳指期指/英伟达夜盘/费半期指/日经/KOSPI。
    """
    cfg = cfg if isinstance(cfg, dict) else {}
    ov = ov if isinstance(ov, dict) else {}
    fstat = fstat if isinstance(fstat, dict) else {}
    fresh = fresh if isinstance(fresh, dict) else {}
    dyn = dyn if isinstance(dyn, dict) else dynamic_thresholds({}, cfg)
    now = now or now_cn()
    night = ov.get("night") if isinstance(ov.get("night"), dict) else {}
    live = ov.get("live") if isinstance(ov.get("live"), dict) else {}
    raw = {"sox_pct": night.get("sox_pct"), "nq_pct": live.get("nq_pct"),
           "nvda_pct": live.get("nvda_pct"), "sox_fut_pct": live.get("sox_fut_pct"),
           "nikkei_pct": live.get("nikkei_pct"), "kospi_pct": live.get("kospi_pct")}
    m = minutes_of(now)
    sox_end = _hhmm(cfg.get("sox_overnight_end", "10:00"))
    sox_active = bool(9 * 60 + 30 <= m <= sox_end)
    ext_us = abs(_as_float(cfg.get("extreme_us", 0.06), 0.06)) * 100.0
    ext_asia = abs(_as_float(cfg.get("extreme_asia", 0.05), 0.05)) * 100.0
    thr = dyn.get("thresholds") or {}
    vals, details, red_hits, yellow_hits = {}, [], [], []
    resonance, extreme = [], []

    for k in V13_DYN_KEYS:
        v = raw.get(k)
        failed = str(fstat.get(k) or "") == "failed"
        good = (not failed and isinstance(v, (int, float)) and not isinstance(v, bool) and v == v)
        if good:
            vals[k] = float(v)
        participate = (k != "sox_pct" or sox_active) and good
        t = _as_float(thr.get(k), 0)
        ex = ext_us if k in V13_US_KEYS else ext_asia if k in V13_ASIA_KEYS else None
        is_res = bool(participate and t > 0 and float(v) <= -t)
        is_ext = bool(participate and ex is not None and float(v) <= -ex)
        if is_res:
            resonance.append(k)
        if is_ext:
            extreme.append(k)
        if k == "sox_pct" and not sox_active:
            note = "10:00 后隔夜SOX仅作 UI 展示，不参与动态共振计数与盘中实时降级"
        elif failed or (not good and k in V13_OPTIONAL_LIVE_KEYS):
            note = ("数据源不支持（无原生免费源），当前值不参与共振，不构成数据盲区"
                    if k in V13_OPTIONAL_LIVE_KEYS else "接口获取失败 → 数据盲区防守")
        elif not good:
            note = "当前值不可得，不参与共振"
        else:
            note = "参与动态共振计数" if participate else "不参与共振"
        details.append({"key": k, "label": V13_LABELS[k],
                        "current": float(v) if good else None,
                        "dyn_threshold": -t if t > 0 else None,
                        "extreme_threshold": -ex if ex is not None else None,
                        "participate": bool(participate), "resonance": is_res,
                        "extreme": is_ext, "failed": failed, "note": note})

    if extreme:
        red_hits.append("固定极值触发红灯（单兵核弹）：" + "；".join(
            "%s %s 跌幅 > %s" % (V13_LABELS[k], overseas_pct_text(vals[k]),
                                overseas_pct_text(-(ext_us if k in V13_US_KEYS else ext_asia)))
            for k in extreme))
    if len(resonance) >= 2:
        red_hits.append("动态共振触发红灯：%d 个有效参与品种跌破各自今日动态阈值（%s）"
                        % (len(resonance), "、".join(
                            "%s %s ≤ -%.2f%%" % (V13_LABELS[k], overseas_pct_text(vals[k]), thr[k])
                            for k in resonance)))
    s_red = _as_float(cfg.get("light_sentiment_red", SENT_LIGHT_RED), SENT_LIGHT_RED)
    s_yel = _as_float(cfg.get("light_sentiment_yellow", SENT_LIGHT_YELLOW), SENT_LIGHT_YELLOW)
    sc = score if isinstance(score, (int, float)) and score == score else None
    news_unknown = bool(fresh.get("news_unknown",
                                  (sc is None or fresh.get("news") is False)))
    if sc is not None and sc < s_red:
        red_hits.append("国内新闻情绪 %+.2f < %+.2f（极度利空）" % (sc, s_red))
    elif sc is not None and sc < s_yel:
        yellow_hits.append("国内新闻情绪 %+.2f 落在 %+.2f ~ %+.2f" % (sc, s_red, s_yel))
    _ov_triggered = bool(extreme or resonance)
    if news_unknown and not (sc is not None and sc < s_red):
        if not _ov_triggered:
            yellow_hits.append("新闻情绪数据超时/未知，触发黄灯盲区防守；外围指标未触发极值/共振"
                               + (("（" + str(fresh.get("news_reason") or "") + "）")
                                  if fresh.get("news_reason") else ""))
        else:
            yellow_hits.append("新闻情绪数据超时/未知，按未知处理（黄灯，不单独一票否决）；"
                               "外围同时命中：" + "、".join(
                                   V13_LABELS[k] for k in dict.fromkeys(extreme + resonance)))
    yellow_hits = [x for x in yellow_hits if x]
    if not red_hits and len(resonance) == 1:
        k = resonance[0]
        yellow_hits.insert(0, "仅 1 个品种触发动态共振阈值（%s %s ≤ -%.2f%%），未形成共振"
                           % (V13_LABELS[k], overseas_pct_text(vals[k]), thr[k]))
    # 外围实时数据获取失败 → 红灯（数据盲区防守），严禁用旧缓存冒充正常
    # v15：费半期指（可选外围）数据源不支持不算盲区；只有必需实时外围接口失败才走红灯盲区防守
    blind = bool(fresh.get("overseas") is False or
                 any(str(fstat.get(k) or "") == "failed" for k in V13_REQUIRED_LIVE_KEYS))
    if blind:
        red_hits.append("外围实时数据获取失败 → 红灯（数据盲区防守，严禁用旧缓存冒充正常）")
    suspended, sus_why = v13_suspended(now, cfg)
    if suspended:
        # 暂停盘中判定与推送，仅保留展示；不产生新的红/黄裁决，也不锁死早盘状态
        red_hits, yellow_hits = [], []
    level = LIGHT_RED if red_hits else LIGHT_YELLOW if yellow_hits else LIGHT_GREEN
    hits = red_hits + yellow_hits
    # v15：明确最终黄灯/红灯触发原因，供折叠日志与状态切换日志同源展示，
    # 杜绝「卡片标题说新闻超时、底部日志说外围恶化」的自相矛盾。
    final_cause = ("；".join(hits) if hits else
                   (sus_why if suspended else "外围指标未触发极值/共振，新闻情绪正常，正常放行"))
    reason = "；".join(hits) if hits else (
        sus_why if suspended else "外围与新闻情绪均未触发极值 / 共振 / 降级，正常放行")
    lines = ["判定：%s ｜ 隔夜SOX %s共振 ｜ 情绪 %s" %
             ({"red": "🔴 红灯", "yellow": "🟡 黄灯", "green": "🟢 绿灯"}[level],
              "参与" if sox_active else "10:00后不参与", ("%+.2f" % sc) if sc is not None else "未知"),
             "动态共振口径：20 日波动率 × %.1f，钳制 %.1f%%~%.1f%%；固定极值 美股 %.1f%% / 亚洲 %.1f%%"
             % (dyn.get("multiplier", 2.5), dyn.get("min", 1.5), dyn.get("max", 5.0), ext_us, ext_asia)]
    for d in details:
        lines.append("%s：当前 %s ｜ 动态共振 -%.2f%% ｜ 固定极值 %s ｜ %s%s"
                     % (d["label"], overseas_pct_text(d["current"]),
                        d["dyn_threshold"] * -1 if d["dyn_threshold"] else 0,
                        (("%.1f%%" % -(d["extreme_threshold"] * -1)) if d["extreme_threshold"] else "不适用"),
                        "参与共振" if d["participate"] else "不参与共振",
                        (" ｜ " + d["note"]) if d["note"] else ""))
    if dyn.get("fallback"):
        lines.append("⚠️ " + V13_SAMPLE_NOTE + "：" + "、".join(V13_LABELS[k] for k in dyn["fallback_keys"]))
    if fresh.get("news_reason"):
        lines.append("新闻情绪：" + str(fresh["news_reason"]))
    lines.append("最终触发原因：" + final_cause)
    if suspended:
        lines.append("⏸ " + sus_why)
    return {"level": level, "red": level == LIGHT_RED, "yellow": level == LIGHT_YELLOW,
            "green": level == LIGHT_GREEN, "red_hits": red_hits, "yellow_hits": yellow_hits,
            "hits": hits, "reason": reason, "lines": lines, "details": details,
            "thresholds": dict(thr), "dyn": dyn, "sox_active": sox_active,
            "resonance": resonance, "extreme": extreme, "participate": [d["key"] for d in details if d["participate"]],
            "blind": blind, "suspended": suspended, "suspend_reason": sus_why,
            "score": sc, "news_unknown": news_unknown,
            "final_cause": final_cause, "news_reason": str(fresh.get("news_reason") or ""),
            "trigger_labels": [V13_LABELS[k] for k in dict.fromkeys(extreme + resonance)]}


def v13_volprice(cfg=None, *, price=None, vwap=None, vol_ratio=None,
                 red_minutes=0.0, basis=None, now=None, phase="intraday", fresh=True):
    """主力资金卡片 v13：量价估算三态（互斥、全覆盖、无死区）。

    🔴 价格 < VWAP 且 量比 ≥ red_vol_ratio(1.5) 且连续 red_persist_minutes(10) → 放量下跌
    🟡 价格 < VWAP 且 量比 < 1.5（含 0.8~1.5 与 <0.8）；核心行情缺失 → 黄灯盲区防守
    🟢 价格 > VWAP 且量比 < 0.8，或价格 > VWAP 且量比 ≥ 0.8（仍受防追高等约束）
    价格 == VWAP 归黄灯防守（无死区、不产生「必须站稳VWAP才能买」的死锁）。
    中途任一红灯条件不满足 → 连续计时清零并实时降级（由调用方按 timer_should_clear 落库）。
    """
    cfg = cfg if isinstance(cfg, dict) else {}
    red_r = _as_float(cfg.get("red_vol_ratio", 1.5), 1.5)
    green_r = _as_float(cfg.get("green_vol_ratio", 0.8), 0.8)
    persist = _as_float(cfg.get("red_persist_minutes", 10), 10)
    suspended = phase != "intraday"
    p = _as_float(price, 0) if price is not None else 0.0
    w = _as_float(vwap, 0) if vwap is not None else 0.0
    vr = _as_float(vol_ratio, 0) if vol_ratio is not None else None
    # v15：核心行情缺失只认「现价 / VWAP / 行情新鲜度」，不再把量比暂 0 算作缺失。
    # 现价、VWAP 正常而量比暂时为 0/None → 「数据未就绪」并等待，不按缺失黄灯、
    # 不直接暂停空仓建仓；9:30-9:35 开盘宽限期内同样按未就绪等待。
    warm = int(_as_float(cfg.get("vp_warmup_minutes", 5), 5))
    mm = minutes_of(now)
    in_warmup = bool(9 * 60 + 30 <= mm < 9 * 60 + 30 + warm)
    vr_ready = bool(vr is not None and vr > 0 and _math.isfinite(vr))
    missing = bool(p <= 0 or w <= 0 or fresh is False or
                   not _math.isfinite(p) or not _math.isfinite(w))
    not_ready = bool(not missing and not vr_ready)
    basis = basis or V13_BASIS_CUM
    below, above = bool(not missing and p < w), bool(not missing and p > w)
    red_cond = bool(below and vr_ready and vr >= red_r)
    rm = max(0.0, _as_float(red_minutes, 0))
    level, hits, timer_start, timer_clear = LIGHT_GREEN, [], False, True
    if suspended:
        level = LIGHT_GREEN
        hits = ["非交易时段 / 午休：暂停盘中判定与推送，仅展示"]
    elif missing:
        level = LIGHT_YELLOW
        hits = ["核心行情缺失（现价 / VWAP / 行情新鲜度）→ 黄灯盲区防守，暂停所有空仓建仓；严禁用旧缓存冒充正常"]
    elif red_cond:
        if rm >= persist:
            level = LIGHT_RED
            hits = ["价格 %.4f < VWAP %.4f 且 量比 %.2f ≥ %.1f，已连续 %.0f 分钟 → 放量下跌红灯"
                    % (p, w, vr, red_r, rm)]
            timer_clear = False
        else:
            level = LIGHT_YELLOW
            hits = ["价格 %.4f < VWAP %.4f 且 量比 %.2f ≥ %.1f（红灯计时中 %.0f/%.0f 分钟，未满足连续要求 → 暂按黄灯）"
                    % (p, w, vr, red_r, rm, persist)]
            timer_start, timer_clear = True, False
    elif below:
        level = LIGHT_YELLOW
        hits = ["价格 %.4f < VWAP %.4f 且 %s → 弱势阴跌黄灯"
                % (p, w, ("量比 %.2f < %.1f（涵盖 0.8~1.5 及 <0.8）" % (vr, red_r)) if vr_ready
                   else "量比数据未就绪（等待同时段比较口径，现价/VWAP 正常）")]
    elif above:
        level = LIGHT_GREEN
        hits = ["价格 %.4f > VWAP %.4f 且 %s → 绿灯（仍受涨幅>3%%防追高等其他风控约束）"
                % (p, w, ("量比 %.2f %s" % (vr, ("< %.1f 缩量回踩/企稳" % green_r) if vr < green_r
                                              else "≥ %.1f 温和/放量走强" % green_r)) if vr_ready
                   else "量比数据未就绪，等待中；现价/VWAP 正常，不因量比暂缺暂停空仓建仓")]
    else:
        level = LIGHT_YELLOW
        hits = ["价格 %.4f == VWAP %.4f（临界态，按防守归黄灯）" % (p, w)]
    ctrl = {
        "allow_entry": bool(level == LIGHT_GREEN and not suspended),
        "allow_t_buy": bool(level != LIGHT_RED and not suspended),
        "t_buy_requires": ([] if level == LIGHT_GREEN else
                           ["有可做T底仓", "同时段极度缩量", "结构止跌"]),
        "t_buy_tag": VP_WEAK_TAG if level == LIGHT_YELLOW else "",
        "allow_t_sell": True, "allow_stop": True,
        "block_entry": bool(level != LIGHT_GREEN or suspended),
        "block_t_buy": bool(level == LIGHT_RED),
    }
    lines = ["现价 %.4f / VWAP %.4f（%s）｜ 当前量比 %s ｜ 口径：%s"
             % (p, w, "站上" if above else "跌破" if below else "临界",
                ("%.2f" % vr) if vr_ready else "数据未就绪", basis),
             "🔴 红灯线 量比 ≥ %.1f 且连续 %.0f 分钟 ｜ 🟢 参考线 量比 < %.1f ｜ 红灯已连续 %.0f 分钟"
             % (red_r, persist, green_r, rm if red_cond else 0.0),
             "量比状态：" + ("已就绪（同时段比较口径，%.2f）" % vr if vr_ready else
                          "数据未就绪，等待中；现价/VWAP 正常，不因量比暂缺暂停空仓建仓"
                          if not_ready else "核心行情缺失（现价/VWAP/行情新鲜度）"),
             "最终触发原因：" + "；".join(hits),
             V13_VP_NOTE]
    return {"level": level, "red": level == LIGHT_RED, "yellow": level == LIGHT_YELLOW,
            "green": level == LIGHT_GREEN, "hits": hits, "reason": "；".join(hits),
            "lines": lines, "price": p, "vwap": w, "vol_ratio": vr,
            "red_minutes": rm if red_cond else 0.0, "red_cond": red_cond,
            "timer_should_start": bool(timer_start and not suspended),
            "timer_should_clear": timer_clear, "persist": persist, "basis": basis,
            "control": ctrl, "suspended": suspended, "missing": missing,
            "not_ready": not_ready, "vr_ready": vr_ready, "warmup": in_warmup,
            "final_cause": "；".join(hits),
            "note": V13_VP_NOTE}


def v13_track_windows(cfg=None, now=None):
    """唯一轨道时间：空仓建仓早段 13:30-14:15 / 尾盘 14:15-14:50、做T首动作、做T闭环。

    两段窗口严格互斥且全覆盖 [13:30, 14:50]：14:15 归入尾盘段，早段用 < 14:15。
    """
    cfg = cfg if isinstance(cfg, dict) else {}
    now = now or now_cn()
    m = minutes_of(now)
    susp, why = v13_suspended(now, cfg)
    eo, ec = _hhmm(cfg.get("track1_early_open", "13:30")), _hhmm(cfg.get("track1_early_close", "14:15"))
    lo, lc = _hhmm(cfg.get("track1_late_open", "14:15")), _hhmm(cfg.get("track1_late_close", "14:50"))
    def win(a, b, da, db):
        return (not susp) and _hhmm(cfg.get(a, da)) <= m <= _hhmm(cfg.get(b, db))
    early = (not susp) and eo <= m < ec
    late = (not susp) and lo <= m <= lc
    return {"track1_entry": early or late, "track1_early": early, "track1_late": late,
            "track1_t_first": win("t_entry_open", "t_entry_close", "10:00", "11:30"),
            "track1_t_close": win("t_close_open", "t_close_close", "13:00", "14:50"),
            "suspended": susp, "suspend_reason": why,
            "label": "%s ｜ 空仓建仓 %s-%s（早段 %s-%s / 尾盘 %s-%s）｜ 做T首动作 %s-%s ｜ 闭环 %s-%s"
                     % (why, cfg.get("track1_entry_open", "13:30"), cfg.get("track1_entry_close", "14:50"),
                        cfg.get("track1_early_open", "13:30"), cfg.get("track1_early_close", "14:15"),
                        cfg.get("track1_late_open", "14:15"), cfg.get("track1_late_close", "14:50"),
                        cfg.get("t_entry_open", "10:00"), cfg.get("t_entry_close", "11:30"),
                        cfg.get("t_close_open", "13:00"), cfg.get("t_close_close", "14:50"))}


def _v13_checks(items):
    return [{"name": n, "ok": bool(o), "text": t} for n, o, t in items]


def v13_track1(cfg, ctx):
    """唯一交易轨道：缩量回踩低吸（早段/尾盘位置过滤 / 条件 / 仓位 / 止损 / 止盈）。"""
    cfg = cfg if isinstance(cfg, dict) else {}
    ctx = ctx if isinstance(ctx, dict) else {}
    w = ctx.get("windows") or v13_track_windows(cfg, ctx.get("now"))
    price = _as_float(ctx.get("price"), 0)
    cash = _as_float(ctx.get("cash"), 0)
    tick = _as_float(cfg.get("tick_size", 0.001), 0.001)
    ticks = int(_as_float(cfg.get("structure_stop_ticks", 2), 2))
    min_amt = _as_float(cfg.get("track1_min_amount", 3000.0), 3000.0)
    block = _as_float(cfg.get("premium_block", 0.015), 0.015)
    macro, vp = ctx.get("macro_level"), ctx.get("vp_level")
    early, late = bool(w["track1_early"]), bool(w["track1_late"])
    min_b = _as_float(cfg.get("track1_min_bounce", 0.005), 0.005) * 100
    max_b = (_as_float(cfg.get("track1_early_max_bounce", 0.015), 0.015) if early
             else _as_float(cfg.get("track1_late_max_bounce", 0.02), 0.02)) * 100
    bounce = _as_float(ctx.get("bounce_pct"), 0)
    gain = _as_float(ctx.get("pct"), 0)
    premium = ctx.get("premium")
    # 宏观：绿灯放行；黄灯须「极度缩量 + 结构确认 + 量价绿灯」；红灯静默
    macro_ok = (macro == LIGHT_GREEN or
                (macro == LIGHT_YELLOW and bool(ctx.get("shrink_ok")) and
                 bool(ctx.get("pullback_ok")) and vp == LIGHT_GREEN))
    checks = _v13_checks([
        ("时间：空仓建仓仅 13:30-14:15 早段 / 14:15-14:50 尾盘",
         w["track1_entry"], w["label"]),
        ("宏观与外围：🟢绿灯放行 / 🟡黄灯需极度缩量+结构确认", macro_ok,
         "当前 %s；🔴红灯静默所有空仓建仓" % (macro or "未知")),
        ("量价估算 🟢绿灯", vp == LIGHT_GREEN, "🟡黄灯 / 🔴红灯 / 核心行情缺失 → 暂停空仓建仓"),
        ("同时段缩量至基准 40% 以下", ctx.get("shrink_ok"), "口径：" + (ctx.get("basis") or V13_BASIS_CUM)),
        ("站稳 VWAP（现价 > VWAP）", ctx.get("above_vwap"),
         "现价 %.4f / VWAP %.4f" % (price, _as_float(ctx.get("vwap")))),
        ("脱离今日低点 > 0.5%（防动态追跌）", ctx.get("bounce_ok"),
         "当前 +%.2f%%" % bounce),
        ("位置过滤：离今日低点涨幅 %s%.1f%% ~ %.1f%%（%s）"
         % (">" if late else "≥", min_b, max_b, "尾盘窗口" if late else "早段窗口"),
         (min_b < bounce <= max_b) if late else (min_b <= bounce <= max_b),
         "当前 +%.2f%%；超过上限视为追高，当天宁可放弃，不得追高" % bounce),
        ("早段：当日涨幅 < 3%", (not early) or gain < 3.0,
         "当前 %+.2f%%" % gain),
        ("未触发防追高 / 逼空屏蔽", not ctx.get("squeeze_blocked"),
         "当日涨幅>3%且全程VWAP上方 → 空仓建仓静默"),
        ("折溢价率 ≤ %.1f%%" % (block * 100),
         premium is not None and _as_float(premium, 9) <= block,
         "折溢价率 %s；数据缺失同样静默，日志提示" %
         ("缺失" if premium is None else "%.3f%%" % (_as_float(premium) * 100))),
    ])
    ok = all(c["ok"] for c in checks)
    # 仓位：极强衰竭 100% / 震荡 50% / 上涨 30%；以损定量 200 元 / 可用资金 / 3000 静默
    ratio = {"exhaustion": 1.0, "shock": 0.5, "uptrend": 0.3}.get(str(ctx.get("regime") or "shock"), 0.5)
    stop_line = ctx.get("track1_stop_line")
    if stop_line is None:
        today_low, prev_low = _as_float(ctx.get("day_low")), _as_float(ctx.get("prev_low"))
        base = max(today_low, prev_low) if (today_low > 0 and prev_low > 0) else (today_low or prev_low)
        if ctx.get("prev_low_broken"):
            base = today_low
        stop_line = (base - ticks * tick) if base > 0 else 0.0
    space = ((price - stop_line) / price) if (price > 0 and stop_line > 0) else 0.0
    theoretical = (_as_float(cfg.get("max_loss_per_trade", 200.0), 200.0) / space) if space > 0 else 0.0
    amount = min(theoretical, cash * ratio, cash) if cash > 0 else 0.0
    factor = _as_float(ctx.get("location_factor"), 1.0)
    if ctx.get("location_high") or factor < 1.0:
        amount *= factor
    if ctx.get("location_low"):
        amount = min(amount, cash * _as_float(cfg.get("location_low_bet_ratio", 0.3), 0.3))
    silent = bool(amount < min_amt)
    checks.append({"name": "最终金额 ≥ %d 元（历史分位高位减半 / 低位限仓 30%% 后仍须达标）" % int(min_amt),
                   "ok": not silent, "text": "min(理论%.0f, 策略限额%.0f, 可用资金%.0f) × 分位系数 ×%.2f = %.0f"
                   % (theoretical, cash * ratio, cash, factor, amount)})
    ok = ok and not silent
    tp = _as_float(cfg.get("uptrend_take_profit_pct", 5.0), 5.0) if ctx.get("regime") == "uptrend" \
        else _as_float(cfg.get("take_profit_pct", 3.0), 3.0)
    plan = {"track": "track1", "tag": TRACK1_TAG, "amount": amount,
            "price": price, "vwap": _as_float(ctx.get("vwap")),
            "frozen_stop_line": stop_line, "stop_space_pct": space * 100,
            "take_profit_pct": tp, "take_profit_line": price * (1 + tp / 100) if price > 0 else 0.0,
            "abs_stop_pct": _as_float(cfg.get("track1_abs_stop_loss", -0.03), -0.03) * 100,
            "premium": premium, "basis": ctx.get("basis") or V13_BASIS_CUM,
            "window": "track1_early" if early else "track1_late" if late else "",
            "bounce_pct": bounce, "silent": not ok}
    reason = ("缩量回踩可执行（%s）：建议 %.0f 元" % ("早段窗口" if early else "尾盘窗口", amount) if ok else
              "缩量回踩静默：" + "、".join(c["name"] for c in checks if not c["ok"]))
    return {"allowed": bool(ok), "silent": not ok, "reason": reason, "checks": checks,
            "plan": plan, "tag": TRACK1_TAG, "window": plan["window"]}


def v13_shared(cfg, ctx):
    """共享风控：任一红灯 / 宏观黄灯 / 量价黄灯 / 折溢价 / 跳空 / 分位 / 场景。"""
    cfg = cfg if isinstance(cfg, dict) else {}
    ctx = ctx if isinstance(ctx, dict) else {}
    macro, vp = ctx.get("macro_level"), ctx.get("vp_level")
    any_red = macro == LIGHT_RED or vp == LIGHT_RED or bool(ctx.get("structure_red"))
    premium = ctx.get("premium")
    block = _as_float(cfg.get("premium_block", 0.015), 0.015)
    notes = []
    if any_red:
        notes.append("任一红灯：静默空仓建仓与正T低吸；允许反T高抛和止损提醒")
    if macro == LIGHT_YELLOW:
        notes.append("宏观黄灯：空仓建仓需极度缩量+量价绿灯；做T正常但推送加【环境承压】")
    if vp == LIGHT_YELLOW:
        notes.append("量价黄灯：暂停空仓建仓；正T低吸仅限有底仓且满足极度缩量+结构止跌；推送加" + VP_WEAK_TAG)
    if premium is not None and _as_float(premium, 0) > block:
        notes.append("折溢价率 > %.1f%%：空仓建仓静默（防买在溢价回归上）" % (block * 100))
    if premium is None:
        notes.append("折溢价率数据缺失：空仓建仓静默，日志提示")
    if ctx.get("gap_up_block"):
        notes.append("跳空 > 2%：早盘禁买，空仓建仓推迟到 13:30 后并满足位置过滤")
    if ctx.get("gap_down_block"):
        notes.append("跳空低开 < -2%：早盘禁买，除非极值反转豁免（单日振幅>5% 且自最低点拉升>3%，且时间≥14:15）")
    notes.append("单笔最大亏损 200 元；结构防线取今低/昨低较高者（昨低破强制今低）再减 2 tick，"
                 "买入确认瞬间冻结存 Supabase，不得随行情下移；跌破且 10 分钟不收回触发止损；"
                 "开盘跳空直接跌破立即报警；绝对底线 -3%")
    notes.append("场景自适应（MA20）与历史 250 日分位继续生效；数据抽风时锁定早盘场景，禁止横跳")
    return {"any_red": any_red, "block_entry": bool(any_red or vp == LIGHT_YELLOW or macro == LIGHT_RED),
            "block_t_buy": bool(any_red), "allow_t_sell": True, "allow_stop": True,
            "macro_stress": macro == LIGHT_YELLOW, "vp_weak": vp == LIGHT_YELLOW,
            "env_tag": ENV_STRESS_TAG if macro == LIGHT_YELLOW else "",
            "vp_tag": VP_WEAK_TAG if vp == LIGHT_YELLOW else "",
            "notes": notes}


def v13_lock_state(plan_state, today=None):
    """当日已确认计划状态：确认已买入后当天不再生成新的空仓建仓计划；清仓/止损解绑恢复空仓。"""
    today = today or today_key()
    st = plan_state if isinstance(plan_state, dict) else {}
    if st.get("date") != today:
        return {"date": today, "locked_track": "", "confirmed": False, "locked": False,
                "reason": "当日无已确认买入计划，可触发待确认交易计划"}
    lt = str(st.get("locked_track") or "")
    return {"date": today, "locked_track": lt, "confirmed": bool(st.get("confirmed")),
            "locked": bool(lt), "reason": ("当日已确认买入（%s），不再重复生成空仓建仓计划；清仓或止损后自动解绑" % lt)
            if lt else "信号仅生成待确认交易计划，未锁定；等待人工在券商APP确认"}


def v13_tracks(cfg, ctx):
    """唯一轨道总入口：时间差异化 + 共享风控 + 已确认计划状态。系统仅此一条轨道。"""
    cfg = cfg if isinstance(cfg, dict) else {}
    ctx = dict(ctx or {})
    w = v13_track_windows(cfg, ctx.get("now"))
    ctx["windows"] = w
    lock = v13_lock_state(ctx.get("plan_state"), today_key(ctx.get("now")))
    t1 = v13_track1(cfg, ctx)
    if lock["locked"] and t1["allowed"]:
        t1["allowed"], t1["silent"] = False, True
        t1["reason"] = "当日已确认买入，空仓建仓静默（避免重复建仓）"
    sh = v13_shared(cfg, ctx)
    if sh["block_entry"] and not lock["locked"] and t1["allowed"]:
        t1["allowed"], t1["silent"] = False, True
        t1["reason"] = "共享风控拦截：" + "；".join(sh["notes"][:2])
    return {"track1": t1, "shared": sh, "windows": w, "lock": lock,
            "notes": [t1["reason"]] + sh["notes"]}


def v13_validate_fill(plan, fill_price, cfg=None):
    """确认已买入时按实际成交价重新校验止损空间 / 金额；不达标可记录为人工强制单。"""
    cfg = cfg if isinstance(cfg, dict) else {}
    plan = plan if isinstance(plan, dict) else {}
    p = _as_float(fill_price, 0)
    line = _as_float(plan.get("frozen_stop_line"), 0)
    space = ((p - line) / p) if p > 0 and line > 0 else 0.0
    min_amt = _as_float(cfg.get("track1_min_amount", 3000.0), 3000.0)
    amt = _as_float(plan.get("amount"), 0)
    reasons = []
    if not (0.0 < space <= 0.05):
        reasons.append("实际成交价导致风控不达标：止损空间 %.3f%% 不在 0~5%%" % (space * 100))
    if amt < min_amt:
        reasons.append("实际成交价导致风控不达标：建议金额 %.0f < %d 元" % (amt, int(min_amt)))
    return {"ok": not reasons, "space_pct": space * 100, "amount": amt,
            "reasons": reasons, "message": "；".join(reasons) if reasons else "实际成交价风控校验通过",
            "forced": bool(reasons)}


def v13_sell_rules(track=None, cfg=None):
    """卖出提醒严格按绑定规则执行；未绑定老底仓按唯一轨道兜底并提示。"""
    cfg = cfg if isinstance(cfg, dict) else {}
    t = str(track or "")
    note = "未绑定信号，按轨道一执行" if t not in ("track1",) else ""
    return {"track": "track1", "label": "轨道一" if not note else "未绑定/人工强制",
            "abs_stop_pct": _as_float(cfg.get("track1_abs_stop_loss", -0.03), -0.03) * 100,
            "take_profit_pct": _as_float(cfg.get("take_profit_pct", 3.0), 3.0),
            "notes": (["未绑定信号，按轨道一执行"] if note else []) +
                     ["结构止损（冻结线，跌破 10 分钟不收回）", "-3% 绝对底线强制清仓",
                      "+3%（震荡）/ +5%（上涨）止盈", "破 VWAP 移动止盈"]}


# ══════════════════════════════════════════════════════════════════
# v15：微信推送「有效决策时间」闸门（纯计算，不联网、不读写状态）
#   Server酱每日仅 5 条，红黄绿灯 / 风控静默 / 状态变化一律不推微信；
#   所有交易信号必须落在对应决策窗口内，否则只写网页 UI / 折叠日志。
# ══════════════════════════════════════════════════════════════════
PUSH_BUY_TYPES = frozenset({"buy_point"})            # 空仓建仓 13:30-14:50
PUSH_T_FIRST_TYPES = frozenset({"t_buy"})            # 做T首动作 10:00-11:30
PUSH_T_CLOSE_TYPES = frozenset({"t_sell"})           # 反T高抛 / 闭环平T
PUSH_SELL_TYPES = frozenset({"take_profit", "stop_loss", "structure_stop",
                             "time_stop", "absolute_stop"})
PUSH_SYSTEM_CATEGORIES = frozenset({"system:blind"})  # 系统连续断连告警（每日最多 1 次）


def signal_push_window(cfg=None, category="", *, now=None, empty_position=True):
    """校验一条微信推送是否处在有效决策时间，返回统一裁决对象。

    空仓建仓 13:30-14:50 ｜ 做T首动作 10:00-11:30 ｜ 闭环动作 13:00-14:50；
    14:50 之后、午休、盘前、非交易日一律不得推送任何买入/禁止买入类通知；
    已过 14:50 且空仓 → 当日信号引擎关闭，禁止再发任何交易提醒。
    止盈/止损/清仓属保命卖出类，不受建仓窗口限制，但仍受非交易时段约束；
    system:blind 为系统保命告警，仅由每日 1 次额度守护，不受交易窗口限制。
    """
    cfg = cfg if isinstance(cfg, dict) else {}
    now = now or now_cn()
    cat = str(category or "")
    typ = cat[7:] if cat.startswith("signal:") else cat
    m = minutes_of(now)
    buy_a = _hhmm(cfg.get("track1_entry_open", "13:30"))
    buy_b = _hhmm(cfg.get("track1_entry_close", "14:50"))
    t_a = _hhmm(cfg.get("t_entry_open", "10:00"))
    t_b = _hhmm(cfg.get("t_entry_close", "11:30"))
    c_a = _hhmm(cfg.get("t_close_open", "13:00"))
    c_b = _hhmm(cfg.get("t_close_close", "14:50"))
    ok_day, day_why = is_trading_day(now)
    if typ in PUSH_BUY_TYPES:
        kind, win = "buy", "%s-%s" % (cfg.get("track1_entry_open", "13:30"), cfg.get("track1_entry_close", "14:50"))
    elif typ in PUSH_T_FIRST_TYPES:
        kind, win = "t_first", "%s-%s" % (cfg.get("t_entry_open", "10:00"), cfg.get("t_entry_close", "11:30"))
    elif typ in PUSH_T_CLOSE_TYPES:
        kind, win = "t_close", "%s-%s（反T高抛同做T首动作窗口）" % (cfg.get("t_close_open", "13:00"), cfg.get("t_close_close", "14:50"))
    elif typ in PUSH_SELL_TYPES:
        kind, win = "sell", "连续竞价时段（止盈/止损/清仓保命类）"
    elif cat in PUSH_SYSTEM_CATEGORIES:
        kind, win = "system", "系统保命告警（每日最多 1 次）"
    else:
        kind, win = "unknown", "白名单外"
    engine_closed = bool(m > buy_b and empty_position)

    def deny(reason):
        return {"allowed": False, "reason": reason, "kind": kind, "window": win,
                "engine_closed": engine_closed, "minutes": m, "empty_position": bool(empty_position)}

    def allow(reason):
        return {"allowed": True, "reason": reason, "kind": kind, "window": win,
                "engine_closed": engine_closed, "minutes": m, "empty_position": bool(empty_position)}

    if cat in PUSH_SYSTEM_CATEGORIES:
        return allow("系统连续断连告警：不受交易窗口限制，每日最多 1 次")
    if not ok_day:
        return deny("非交易日（%s），一律不得推送交易类通知" % day_why)
    if m < 9 * 60 + 30:
        return deny("盘前（9:30 前），一律不得推送交易类通知")
    if 11 * 60 + 30 <= m < 13 * 60:
        return deny("午休 11:30-13:00，一律不得推送交易类通知")
    if m >= 15 * 60:
        return deny("收盘后，一律不得推送交易类通知")
    if engine_closed:
        return deny("已过 %s 且空仓，当日信号引擎已关闭，禁止再发任何交易提醒"
                    % cfg.get("track1_entry_close", "14:50"))
    if kind == "unknown":
        return deny("白名单外类别，仅 UI/日志")
    if kind == "buy":
        return allow("空仓建仓信号在有效决策时间 %s" % win) if buy_a <= m <= buy_b else \
            deny("空仓建仓信号仅 %s 可推送（当前 %02d:%02d）" % (win, m // 60, m % 60))
    if kind == "t_first":
        return allow("做T首动作在有效决策时间 %s" % win) if t_a <= m <= t_b else \
            deny("做T首动作仅 %s 可推送（当前 %02d:%02d）" % (win, m // 60, m % 60))
    if kind == "t_close":
        okwin = (t_a <= m <= t_b) or (c_a <= m <= c_b)
        return allow("做T闭环/反T高抛在有效决策时间") if okwin else \
            deny("闭环动作仅 %s-%s（反T高抛 %s-%s）可推送（当前 %02d:%02d）"
                 % (cfg.get("t_close_open", "13:00"), cfg.get("t_close_close", "14:50"),
                    cfg.get("t_entry_open", "10:00"), cfg.get("t_entry_close", "11:30"), m // 60, m % 60))
    return allow("止盈/止损/清仓保命类，连续竞价时段内允许推送")
