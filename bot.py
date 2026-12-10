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
import argparse, datetime as dt, json, logging, os, pathlib, re, threading, time, uuid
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
UA = {"User-Agent": "Mozilla/5.0 (compatible; ETFMonitor/3.0)"}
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
    "fundflow_veto_threshold": 0.0,      # 元；主力净流入 < -阈值 视为净流出（0=任何净流出都否决）
    "fundflow_on_unavailable": "pass",   # 资金流接口拿不到时：pass=放行并标注 / veto=强制静默
    "fundflow_big_order_amount": 200000.0,  # 逐笔明细兜底：单笔成交额 ≥ 此值视为主力大单（元）
    "daily_filter_enabled": 1,
    "daily_filter_mode": "block",        # block=直接屏蔽 / downweight=降权（收紧量能与利润门槛）
    "daily_filter_block_close": 0,       # 1=连下午闭环接回也屏蔽；0=闭环配对豁免
    "daily_bearish_days": 3,             # 日线资金偏空的观察天数
    "source_alert_enabled": 1,           # 主数据源降级是否推送微信告警
    "news_keywords": "半导体,芯片,费半,SOX,光刻,晶圆,存储", "sox_symbol": "int_sox",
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
    }.items():
        v = _secret(*names)
        if v:
            cfg[key] = v
    for k in NUMERIC_KEYS:
        cfg[k] = safe_float(cfg.get(k), DEFAULTS[k])
    sym = re.sub(r"^(sh|sz|bj)", "", str(cfg.get("symbol") or "159516").strip().lower())
    cfg["symbol"] = re.sub(r"[^0-9A-Za-z]", "", sym) or "159516"
    for k in ("symbol_name", "sendkey", "supabase_url", "supabase_key", "supabase_table",
              "fundflow_on_unavailable", "daily_filter_mode"):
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

    def health_check(self, verify_write=True):
        """真实探测：未配置 / 读失败 / 写被拒（RLS）分别给出具体原因。"""
        if not self._cloud:
            self.cloud_ok, self.last_error = False, "未配置 Supabase URL / KEY"
            return False, "未配置 Supabase：当前使用本地 JSON，云端休眠重启后持仓会丢失"
        try:
            r = requests.get(self._endpoint(), params={"select": "key", "limit": 1},
                             headers=self._hg(), timeout=6)
            if r.status_code not in (200, 206):
                self.cloud_ok, self.last_error = False, "读取 HTTP %s %s" % (r.status_code, r.text[:140])
                return False, "Supabase 读取失败：" + self.last_error
        except Exception as e:
            self.cloud_ok, self.last_error = False, str(e)
            return False, "Supabase 连接失败：" + str(e)[:140]
        if verify_write:
            try:
                self._cs("__health__", {"at": iso_cn()})
            except Exception as e:
                self.cloud_ok, self.last_error = False, str(e)
                return False, "Supabase 可连但写入被拒（检查 RLS 策略）：" + str(e)[:140]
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
            "low": _f(f, 34) or p, "volume": _f(f, 36) * 100, "amount": _f(f, 37) * 10000,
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


def fetch_daily(cfg, limit=60):
    """日K链：腾讯 -> 东方财富 -> akshare。"""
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


def fetch_fundflow(cfg):
    """东方财富资金流，三级口径：分时累计主力净流入 -> 实时 f62 -> 逐笔大单净额。

    实测 ETF 的 f62 恒为 0（无个股主力资金流字段），因此把 fflow/kline 放首位，
    并把 f62=0 判为无效，避免「拿到 0 就以为资金平衡」导致否决器假放行。
    """
    out = {"available": False, "main_net": None, "main_net_daily": None,
           "daily_series": [], "source": None, "scope": "", "reason": "", "updated_at": iso_cn()}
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
        out["reason"] = "；".join([x for x in errs if x][:3]) or "东方财富资金流接口未返回有效数据"
    return out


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


def build_market_context(cfg, snap=None, bars=None, fundflow=None):
    """组装方向闸门上下文，供 signal_rules.apply_rules 做最终否决。

    fundflow_veto   : 主力净流出（或接口不可用且策略=veto）→ 屏蔽买点/低吸
    daily_block_long: 现价跌破昨日均价 且 日线资金偏空 → 日线向下，日内不做多
    """
    ff = fundflow if isinstance(fundflow, dict) else fetch_fundflow(cfg)
    price = safe_float((snap or {}).get("price"))
    notes = []
    # ── 资金流否决器 ──
    veto = False
    if int(cfg.get("fundflow_veto_enabled", 1)) != 1:
        notes.append("资金流否决器：已按配置关闭")
    elif not ff.get("available"):
        policy = str(cfg.get("fundflow_on_unavailable") or "pass").lower()
        veto = (policy == "veto")
        notes.append("资金流不可用（%s）→ %s" %
                     (str(ff.get("reason") or "接口无数据")[:60],
                      "买点/低吸强制静默" if veto else "按配置放行并标注"))
    else:
        thr = abs(float(cfg.get("fundflow_veto_threshold", 0.0)))
        net = safe_float(ff.get("main_net"))
        veto = net < -thr
        thr_txt = "任何净流出" if thr <= 0 else "流出超 %s 元" % fmt_money(thr, 0)
        notes.append("主力净流入 %s 元（口径 %s / %s；否决线 %s）→ %s" %
                     (fmt_money(net, 0), str(ff.get("source") or "eastmoney"),
                      str(ff.get("scope") or "今日累计"), thr_txt,
                      "净流出，否决买点/低吸" if veto else "未见净流出，买点放行"))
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
    return {
        "fundflow": ff, "fundflow_veto": veto,
        "prev_bar_date": str((prev_bar or {}).get("date") or ""),
        "prev_avg": round(prev_avg, 4) if prev_avg else None,
        "below_prev_vwap": below, "daily_fund_bearish": fund_bear,
        "daily_down": daily_down, "daily_block_long": block_long,
        "daily_downweight": downweight, "daily_filter_mode": mode,
        "block_close": int(cfg.get("daily_filter_block_close", 0)) == 1,
        "notes": notes, "updated_at": iso_cn(),
    }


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


def _push_source_alert(cfg, store, info):
    """主源降级微信告警，复用 30 分钟冷却锁，避免持续故障刷屏。"""
    if not info.get("active") or int(cfg.get("source_alert_enabled", 1)) != 1:
        return False
    g = SignalGuard(store, cfg)
    tk, _ = g.try_acquire("source_degraded")
    if not tk:
        return False
    title, desp = render_degrade(info)
    if push(cfg, title, desp):
        g.mark_sent("source_degraded", tk, {"active": info.get("active")})
        return True
    g.release("source_degraded", tk)
    return False


# ══════════════════════════════════════════════════════════════════
# 四、辅助信息（后台仍计算：微信文案用，前端 05 面板已隐藏）
# ══════════════════════════════════════════════════════════════════
def _sox(cfg):
    try:
        m = re.search(r'="([^"]+)"', _get("https://hq.sinajs.cn/list=" + str(cfg.get("sox_symbol") or "int_sox"),
                                          headers={"Referer": "https://finance.sina.com.cn"},
                                          encoding="gbk", timeout=4) or "")
        if m:
            nums = []
            for x in m.group(1).split(","):
                try:
                    nums.append(float(x))
                except Exception:
                    pass
            for v in reversed(nums):
                if -30 < v < 30:
                    return v
    except Exception:
        pass
    if ak is not None:
        try:
            df = ak.index_us_stock_sina(symbol=".SOX")
            a, b = safe_float(df.iloc[-1].get("close")), safe_float(df.iloc[-2].get("close"))
            if a and b:
                return (a / b - 1) * 100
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
    pos = position if isinstance(position, dict) else {}
    q, cost, cash = int(safe_float(pos.get("qty"))), safe_float(pos.get("cost")), safe_float(pos.get("cash"))
    price, pct = safe_float(snap.get("price")), safe_float(snap.get("pct"))
    tp, sl = float(cfg.get("take_profit_pct", 3)), float(cfg.get("stop_loss_pct", -2))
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
            n = now or now_cn()
            c4 = n.hour * 60 + n.minute >= rules._hhmm(cfg.get("band_signal_open", "10:00"))
            bm.update({"vwap": round(ctx["vwap"], 4), "first_low": round(ctx["first_low"], 4),
                       "vol_ratio": round(ctx["ratio"], 3), "不破前30分钟低点": c1,
                       "5分钟缩量至50%以下": c2, "现价<VWAP": c3,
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
# 六、推送 / 文案 / 冷却锁
# ══════════════════════════════════════════════════════════════════
def push(cfg, title, desp):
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
    title = "%s%s（%s）" % (prefix, label, iso_cn())
    price, pct = safe_float(snap.get("price")), safe_float(snap.get("pct"))
    w = safe_float(metrics.get("vwap")) or safe_float(snap.get("vwap")) or price
    q, cost, cash = int(safe_float(position.get("qty"))), safe_float(position.get("cost")), safe_float(position.get("cash"))
    pnl = (price - cost) * q if q > 0 and cost > 0 else 0
    pp = (price / cost - 1) * 100 if q > 0 and cost > 0 else None
    sox = aux.get("sox_change")
    news = aux.get("news") or []
    nt = str(news[0].get("title")) if news and isinstance(news[0], dict) else "暂无相关新闻"
    L = ["### %s【%s】(%s)" % (prefix, label, iso_cn()), "",
         "📊 **盘面**：现价 %.4f，涨跌 %s，VWAP %.4f。" % (price, fmt_pct(pct), w), "",
         "💰 **持仓**：可用底仓 %s 份，成本 %.4f，可用资金 %s 元，当前浮动盈亏：%s 元（%s）。"
         % (format(q, ","), cost, fmt_money(cash), fmt_money(pnl), fmt_pct(pp) if pp is not None else "—"), "",
         "📰 **辅助**：费半涨跌 %s。[%s]" % (fmt_pct(sox) if sox is not None else "—", nt)]
    if kind == "band":
        if sig_type == "take_profit":
            L += ["", "🎯 **动作**：浮盈已达止盈线 %+.2f%%，按波段计划清仓/减仓。" % float(cfg.get("take_profit_pct", 3)),
                  "", "🔒 止盈触发后当天强制禁用全部做T提醒（清仓优先）。"]
        elif sig_type == "stop_loss":
            L += ["", "🎯 **动作**：浮亏已达止损线 %+.2f%%，按波段计划止损离场。" % float(cfg.get("stop_loss_pct", -2)),
                  "", "🔒 破位下跌严禁提示做T，当天强制禁用全部做T提醒。"]
        else:
            conds = "、".join("%s %s" % (k, "✓" if v else "✗") for k, v in metrics.items() if isinstance(v, bool))
            L += ["", "**买点依据**：" + (conds or "不破前30分钟低点 + 5分钟缩量 + 现价<VWAP"), "",
                  "🧭 **方向闸门**：" + str(metrics.get("direction") or "未获取资金流/日线状态"), "", rules.BAND_CAPITAL]
        return title, "\n".join(L + ["", "> 以上为程序信号，非投资建议，请人工确认后操作。"])
    is_sell = sig_type == "t_sell"
    q2, amt = int(safe_float(metrics.get("suggest_qty"))), safe_float(metrics.get("amount"))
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
        k, cur = self._k(daily, t), self.store.get(k, {}) or {}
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
            tk, why = g.try_acquire("interface_error")
            if tk:
                t, d = render_error("interface_error", "腾讯/东方财富/akshare 行情接口全部不可用")
                g.mark_sent("interface_error", tk) if push(cfg, t, d) else g.release("interface_error", tk)
            res["messages"].append("全部行情接口异常，已推送「接口异常，请人工看盘」，程序未退出")
            store.set("heartbeat", {"at": iso_cn(now), "reason": "行情接口全挂", "trigger": trigger})
            return res
        res["source"] = snap.get("source")
        if degrade.get("active"):
            res["degraded"] = degrade
            try:
                if _push_source_alert(cfg, store, degrade):
                    res["messages"].append("腾讯主源失败，已切换 %s 并推送微信告警（30 分钟冷却）" % degrade["active"])
                else:
                    res["messages"].append("腾讯主源失败，已切换 %s（告警处于冷却中或未配置 SendKey）" % degrade["active"])
            except Exception as e:
                LOG.warning("数据源降级告警异常：%s", e)
        minutes = fetch_minutes(cfg, snap)
        bars = fetch_daily(cfg)
        aux = fetch_aux(cfg)
        ff = fetch_fundflow(cfg)
        mctx = build_market_context(cfg, snap, bars, ff)
        res["direction"] = {"fundflow_veto": mctx.get("fundflow_veto"),
                            "daily_block_long": mctx.get("daily_block_long"),
                            "main_net": (mctx.get("fundflow") or {}).get("main_net"),
                            "prev_avg": mctx.get("prev_avg"),
                            "daily_down": mctx.get("daily_down")}
        pos = store.get("position", {}) or {}
        pos = pos if isinstance(pos, dict) else {}
        state = store.snapshot()
        ev = evaluate(snap, minutes, pos, cfg, rules.decide_phase(state, cfg, now), now,
                      market_context=mctx)
        res["pnl"] = ev["pnl"]
        r = rules.apply_rules(ev["signals"], ev["t_signals"], state, cfg,
                              pnl_pct=ev["pnl"].get("pnl_pct"), now=now, market_context=mctx)
        res["notes"] = ev["notes"] + r["notes"]
        res["phase"], res["safe_zone"], res["vetoes"] = r["phase"], r["safe_zone"], r.get("vetoes", [])
        res["messages"].append("规则判定：" + (r["phase_reason"] or ""))
        for s in r["band"] + r["t"]:
            t = str(s.get("type") or "")
            is_t = t in rules.T_SIGNALS
            tk, why = (g.try_acquire_daily(t) if is_t else g.try_acquire(t))
            if not tk:
                res["messages"].append("%s 跳过：%s" % (t, why))
                continue
            met = (ev["buy_metrics"] or s.get("metrics") or {}) if t == "buy_point" else (s.get("metrics") or {})
            title, desp = render_message(cfg, t, snap, pos, aux, met, s.get("t_phase"))
            extra = {"time": now.strftime("%H:%M"), "price": snap.get("price"),
                     "qty": int(safe_float(met.get("suggest_qty"))), "type": t}
            if push(cfg, title, desp):
                (g.mark_daily_sent if is_t else g.mark_sent)(t, tk, extra)
                rules.record_signal(state, t, now=now, extra=extra)
                store.set("signal_log", state.get("signal_log", []))
                store.set("t_session:" + r["today"], state.get("t_session:" + r["today"], {}))
                res["signals"].append({"type": t, "pushed": True})
            else:
                (g.release_daily if is_t else g.release)(t, tk)
                res["signals"].append({"type": t, "pushed": False})
                res["messages"].append(t + " 推送失败，锁已释放，下轮重试")
        store.set("heartbeat", {"at": iso_cn(now), "reason": "巡检完成", "trigger": trigger})
        store.set("last_check", {"at": iso_cn(now), "price": snap.get("price"), "pct": snap.get("pct"),
                                 "vwap": minutes.get("vwap"), "source": snap.get("source"),
                                 "phase": r["phase"], "signals": res["signals"],
                                 "direction": res["direction"], "notes": res["notes"][:12]})
        store.set("last_snapshot", snap)
    except Exception as e:
        LOG.exception("巡检未预期异常，已兜底")
        res["ok"], res["error"] = False, repr(e)
        try:
            tk, _ = g.try_acquire("runtime_error")
            if tk:
                t, d = render_error("runtime_error", repr(e))
                g.mark_sent("runtime_error", tk) if push(cfg, t, d) else g.release("runtime_error", tk)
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

    try:
        s = BackgroundScheduler(timezone="Asia/Shanghai", daemon=True)
    except TypeError:
        s = BackgroundScheduler(timezone="Asia/Shanghai")
    s.add_job(job, "interval", seconds=sec, id="etf_monitor", max_instances=1,
              coalesce=True, replace_existing=True)
    try:
        s.start()
    except Exception as e:
        LOG.warning("调度器启动失败：%s", e)
        return None
    return s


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
