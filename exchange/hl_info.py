"""Hyperliquid 公开行情客户端（只读，无需鉴权）。

设计对齐 binance-futures-bot 的 `bot/binance_client.py`：
- 手写 REST（POST /info），不走 SDK 的 Info 类——重试/Retry-After/连接池/代理控制
  全部沿用 binance_client 在生产里踩出来的加固模式；签名类操作才用官方 SDK。
- **K 线完整性五道防线**（2026-06-07 缓存带洞事故后的系统级约定）逐条同形状重建：
  1. 增量刷新按实际尾部缺口决定拉取条数（`klines_cached`）；
  2. `_klines_contiguous` 连续性校验，带洞视为冷缓存全量重拉；
  3. 拉取失败的回退只许用「无洞且末根落后 ≤2 周期」的缓存，否则抛错整币 skip；
  4. `_with_live_forming_close` 仅当末根恰为上一周期才补 forming 根，禁止跨洞造合成 K；
  5. NaN fail-closed 在策略层（trend_gate/选边）兜底——本层失败返回空列表即可。

Hyperliquid 与 Binance 的接口差异（详见 docs/hl-alpha-dev-plan.md 坑#6）：
- K 线按时间窗（startTime/endTime ms）拉取，非 limit 条数；只保留最近 ~5000 根。
- 蜡烛是 dict（t/T/o/h/l/c/v/n），转成 Binance 数组形状 [t,o,h,l,c,v,T,quoteVol,n]
  —— 策略层消费下标 0/2/3/4/7，第 7 列（计价量）用 v×close 合成。
- 无全市场 bid/ask bulk 端点：点差回退用 ctx 的 impactPxs 合成伪 bookTicker。
"""
from __future__ import annotations

import json
import math
import os
import re
import time
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple
from urllib.parse import urlparse

import requests
from requests.adapters import HTTPAdapter

try:  # urllib3 ships with requests; guard only against odd vendored layouts.
    from urllib3.util.retry import Retry
except Exception:  # pragma: no cover - defensive
    Retry = None  # type: ignore[assignment]

from strategy.models import SymbolMarketData

# Hyperliquid 对超限 IP 返回 429（无 418 概念，保留集合形式以便扩充）。
_RETRYABLE_STATUS = (429,)
DEFAULT_BASE_URL = "https://api.hyperliquid.xyz"
DEFAULT_META_CACHE_DIR = "data/cache"
DEFAULT_META_CACHE_TTL_SECONDS = 12 * 60 * 60
DEFAULT_KLINE_CACHE_DIR = "data/cache/klines"
DEFAULT_KLINE_CACHE_REFRESH_LIMIT = 2
# candleSnapshot 仅保留最近 ~5000 根（实测请求 6000 返回 5004）。
HL_CANDLE_HISTORY_CAP = 5000


def _interval_to_ms(interval: str) -> int:
    match = re.fullmatch(r"(\d+)([mhdw])", str(interval).strip())
    if not match:
        return 0
    value = int(match.group(1))
    unit = match.group(2)
    multipliers = {
        "m": 60_000,
        "h": 60 * 60_000,
        "d": 24 * 60 * 60_000,
        "w": 7 * 24 * 60 * 60_000,
    }
    return value * multipliers[unit]


def _as_float(value: Any, default: float = 0.0) -> float:
    try:
        return float(value)
    except (TypeError, ValueError):
        return default


def pseudo_ticker_from_ctx(coin: str, ctx: Dict[str, Any], mid: Optional[str] = None) -> Dict[str, Any]:
    """ctx → Binance 形状伪 ticker（策略层契约，见 hl-alpha-dev-plan.md A3 表）。

    - lastPrice    ← allMids 中间价（缺则 ctx.midPx，再缺 markPx）
    - quoteVolume  ← dayNtlVlm（24h 名义额，USD 计，语义等价 Binance quoteVolume）
    - bidPrice/askPrice ← impactPxs（冲击价差，比盘口顶档保守；HL 无全市场
      bid/ask bulk 端点，点差硬门以此为准，阈值校准见 config 注释）
    漏字段的后果是策略层 NaN fail-closed → 全市场静默拒单，改这里必须跑
    tests/test_hl_info.py 的逐字段断言。
    """
    last = mid if mid is not None else ctx.get("midPx") or ctx.get("markPx")
    impact = ctx.get("impactPxs") or []
    return {
        "symbol": coin,
        "lastPrice": last,
        "quoteVolume": ctx.get("dayNtlVlm"),
        "bidPrice": impact[0] if len(impact) >= 2 else None,
        "askPrice": impact[1] if len(impact) >= 2 else None,
        "markPrice": ctx.get("markPx"),
        "prevDayPx": ctx.get("prevDayPx"),
        "openInterest": ctx.get("openInterest"),
        "funding": ctx.get("funding"),
    }


def hl_candle_to_row(candle: Dict[str, Any]) -> List[Any]:
    """HL 蜡烛 dict → Binance 数组形状。

    [openMs, open, high, low, close, volume(币), closeMs, quoteVolume(合成=v×close), trades]
    策略层（scoring_common）消费下标 0/2/3/4/7。
    """
    o = _as_float(candle.get("o"))
    h = _as_float(candle.get("h"))
    l = _as_float(candle.get("l"))
    c = _as_float(candle.get("c"))
    v = _as_float(candle.get("v"))
    return [
        int(_as_float(candle.get("t"))),
        o,
        h,
        l,
        c,
        v,
        int(_as_float(candle.get("T"))),
        v * c,
        int(_as_float(candle.get("n"))),
    ]


class HyperliquidInfoClient:
    """Hyperliquid /info 只读客户端（公开行情，无需鉴权）。"""

    def __init__(
        self,
        base_url: str = DEFAULT_BASE_URL,
        timeout_seconds: int = 10,
        max_retries: int = 3,
        backoff_base: float = 1.0,
        max_retry_wait: float = 30.0,
        pool_maxsize: int = 32,
        connect_retries: int = 2,
        use_proxy: bool = True,
    ):
        self.base_url = base_url.rstrip("/")
        self.timeout_seconds = timeout_seconds
        self.max_retries = max_retries
        self.backoff_base = backoff_base
        # 单次等待封顶：服务端长 Retry-After 不允许钉死扫描线程几分钟。
        self.max_retry_wait = max_retry_wait
        self.session = requests.Session()
        # use_proxy=False → 完全忽略 HTTP(S)_PROXY 环境变量（直连）。
        if not use_proxy:
            self.session.trust_env = False
        # 连接池按扫描并发定容，连接保暖复用；连接级瞬断由 adapter 透明重试。
        # 状态码（429）重试不在 adapter 做——_post_info 里按 Retry-After 处理。
        adapter_kwargs: Dict[str, Any] = {
            "pool_connections": pool_maxsize,
            "pool_maxsize": pool_maxsize,
        }
        if Retry is not None:
            adapter_kwargs["max_retries"] = Retry(
                total=None,
                connect=connect_retries,
                read=1,
                redirect=0,
                status=0,
                other=0,
                status_forcelist=(),
                allowed_methods=None,
                backoff_factor=0.5,
                raise_on_status=False,
                respect_retry_after_header=False,
            )
        adapter = HTTPAdapter(**adapter_kwargs)
        self.session.mount("https://", adapter)
        self.session.mount("http://", adapter)

    # ------------------------------------------------------------------
    # 传输层
    # ------------------------------------------------------------------

    def _retry_wait(self, resp: requests.Response, attempt: int) -> float:
        retry_after = resp.headers.get("Retry-After")
        if retry_after is not None:
            try:
                return min(self.max_retry_wait, max(0.0, float(retry_after)))
            except (TypeError, ValueError):
                pass
        return min(self.max_retry_wait, self.backoff_base * (2 ** attempt))

    def _post_info(self, body: Dict[str, Any]) -> Any:
        url = f"{self.base_url}/info"
        attempt = 0
        while True:
            resp = self.session.post(url, json=body, timeout=self.timeout_seconds)
            if resp.status_code in _RETRYABLE_STATUS and attempt < self.max_retries:
                time.sleep(self._retry_wait(resp, attempt))
                attempt += 1
                continue
            resp.raise_for_status()
            return resp.json()

    # ------------------------------------------------------------------
    # meta（带文件缓存，对齐 exchange_info 缓存模式）
    # ------------------------------------------------------------------

    def _meta_cache_path(self, cache_dir: str) -> Path:
        parsed = urlparse(self.base_url)
        base_key = (parsed.netloc + parsed.path) if parsed.netloc else self.base_url
        safe_key = "".join(ch if ch.isalnum() else "_" for ch in base_key).strip("_") or "default"
        return Path(cache_dir) / f"hl_meta_{safe_key}.json"

    def _read_meta_cache(self, path: Path, ttl_seconds: float, *, allow_stale: bool = False) -> Optional[Dict[str, Any]]:
        try:
            payload = json.loads(path.read_text(encoding="utf-8"))
            fetched_at = float(payload.get("fetched_at", 0.0))
            data = payload.get("data")
        except (OSError, TypeError, ValueError, json.JSONDecodeError):
            return None
        if not isinstance(data, dict):
            return None
        if allow_stale or time.time() - fetched_at <= ttl_seconds:
            return data
        return None

    def _write_meta_cache(self, path: Path, data: Dict[str, Any]) -> None:
        payload = {"base_url": self.base_url, "fetched_at": time.time(), "data": data}
        tmp_path = path.with_name(f".{path.name}.{os.getpid()}.tmp")
        try:
            path.parent.mkdir(parents=True, exist_ok=True)
            tmp_path.write_text(json.dumps(payload, ensure_ascii=False), encoding="utf-8")
            os.replace(tmp_path, path)
        except OSError:
            try:
                tmp_path.unlink()
            except OSError:
                pass

    def meta(
        self,
        cache_ttl_seconds: float = 0.0,
        cache_dir: str = DEFAULT_META_CACHE_DIR,
        use_stale_cache_on_error: bool = True,
    ) -> Dict[str, Any]:
        """`{"universe": [{"name","szDecimals","maxLeverage",("isDelisted")...}]}`。"""
        if cache_ttl_seconds <= 0:
            return self._post_info({"type": "meta"})

        cache_path = self._meta_cache_path(cache_dir)
        cached = self._read_meta_cache(cache_path, cache_ttl_seconds)
        if cached is not None:
            return cached

        try:
            data = self._post_info({"type": "meta"})
        except Exception:
            if use_stale_cache_on_error:
                stale = self._read_meta_cache(cache_path, cache_ttl_seconds, allow_stale=True)
                if stale is not None:
                    return stale
            raise
        self._write_meta_cache(cache_path, data)
        return data

    def perp_symbols(self, meta: Optional[Dict[str, Any]] = None) -> List[str]:
        """全部可交易 perp 币名（剔除 isDelisted）。"""
        info = meta if meta is not None else self.meta()
        out: List[str] = []
        for item in info.get("universe", []):
            if item.get("isDelisted"):
                continue
            name = item.get("name")
            if name:
                out.append(str(name))
        return sorted(out)

    # ------------------------------------------------------------------
    # 全市场快照
    # ------------------------------------------------------------------

    def meta_and_asset_ctxs(self) -> Tuple[Dict[str, Any], List[Dict[str, Any]]]:
        data = self._post_info({"type": "metaAndAssetCtxs"})
        return data[0], data[1]

    def asset_ctx_map(self) -> Dict[str, Dict[str, Any]]:
        """coin → ctx（funding/openInterest/dayNtlVlm/markPx/midPx/impactPxs/prevDayPx）。

        与 universe 按下标 zip（HL 协议保证两数组同序同长）。已下市币一并返回，
        由调用方用 perp_symbols() 的名单过滤。
        """
        meta, ctxs = self.meta_and_asset_ctxs()
        out: Dict[str, Dict[str, Any]] = {}
        for item, ctx in zip(meta.get("universe", []), ctxs):
            name = item.get("name")
            if name:
                out[str(name)] = ctx
        return out

    def all_mids(self) -> Dict[str, str]:
        return self._post_info({"type": "allMids"})

    # ------------------------------------------------------------------
    # 盘口
    # ------------------------------------------------------------------

    def orderbook(self, symbol: str, limit: int = 100) -> Dict[str, Any]:
        """l2Book → Binance depth 形状 {"bids": [[px,sz]...], "asks": [[px,sz]...]}。

        注意请求体是顶层 coin（非 candleSnapshot 式嵌套 req，弄错返回 422）。
        """
        data = self._post_info({"type": "l2Book", "coin": symbol})
        levels = data.get("levels") or [[], []]
        bids = [[lv.get("px"), lv.get("sz")] for lv in levels[0][:limit]]
        asks = [[lv.get("px"), lv.get("sz")] for lv in levels[1][:limit]]
        return {"bids": bids, "asks": asks}

    # ------------------------------------------------------------------
    # K 线（含五道防线中的 1/2/3/4）
    # ------------------------------------------------------------------

    def klines(self, symbol: str, interval: str = "5m", limit: int = 240) -> List[List[Any]]:
        """最近 limit 根（含当前 forming 根），Binance 数组形状。

        HL candleSnapshot 按时间窗取数：start 取整到周期边界再回退 limit-1 根，
        请求窗覆盖 [start, now]；服务端含 forming 根返回。历史上限 ~5000 根。
        """
        interval_ms = _interval_to_ms(interval)
        if interval_ms <= 0:
            raise ValueError(f"unsupported interval: {interval}")
        now_ms = int(time.time() * 1000)
        current_open_ms = (now_ms // interval_ms) * interval_ms
        start_ms = current_open_ms - (max(1, int(limit)) - 1) * interval_ms
        data = self._post_info({
            "type": "candleSnapshot",
            "req": {
                "coin": symbol,
                "interval": interval,
                "startTime": start_ms,
                "endTime": now_ms,
            },
        })
        rows = [hl_candle_to_row(c) for c in data if isinstance(c, dict)]
        rows.sort(key=lambda r: r[0])
        return rows[-limit:]

    def _kline_cache_path(self, cache_dir: str, symbol: str, interval: str) -> Path:
        parsed = urlparse(self.base_url)
        base_key = (parsed.netloc + parsed.path) if parsed.netloc else self.base_url
        safe_base = "".join(ch if ch.isalnum() else "_" for ch in base_key).strip("_") or "default"
        safe_symbol = "".join(ch if ch.isalnum() else "_" for ch in symbol.upper()).strip("_") or "symbol"
        safe_interval = "".join(ch if ch.isalnum() else "_" for ch in interval).strip("_") or "interval"
        return Path(cache_dir) / safe_base / f"{safe_symbol}_{safe_interval}.json"

    def _read_kline_cache(self, path: Path) -> List[List[Any]]:
        try:
            payload = json.loads(path.read_text(encoding="utf-8"))
            rows = payload.get("klines")
        except (OSError, TypeError, ValueError, json.JSONDecodeError):
            return []
        if not isinstance(rows, list):
            return []
        out: List[List[Any]] = []
        for row in rows:
            if isinstance(row, list) and row:
                out.append(row)
        return out

    def _write_kline_cache(self, path: Path, symbol: str, interval: str, rows: List[List[Any]]) -> None:
        payload = {
            "base_url": self.base_url,
            "symbol": symbol,
            "interval": interval,
            "fetched_at": time.time(),
            "klines": rows,
        }
        tmp_path = path.with_name(f".{path.name}.{os.getpid()}.tmp")
        try:
            path.parent.mkdir(parents=True, exist_ok=True)
            tmp_path.write_text(json.dumps(payload, ensure_ascii=False), encoding="utf-8")
            os.replace(tmp_path, path)
        except OSError:
            try:
                tmp_path.unlink()
            except OSError:
                pass

    @staticmethod
    def _klines_contiguous(rows: List[List[Any]], interval_ms: int) -> bool:
        """【防线2】窗口内相邻 open 间隔必须恰为 interval_ms（无洞才可增量刷新）。

        带洞序列喂给 MACD/EMA 会把数小时前的旧状态直接焊到当前价格上
        （2026-06-07 ZEN 因 2.5h 缺口被误选 SHORT 的事故根因）。
        """
        if interval_ms <= 0:
            return True
        prev: Optional[int] = None
        for row in rows:
            try:
                open_ms = int(float(row[0]))
            except (TypeError, ValueError, IndexError):
                return False
            if prev is not None and open_ms - prev != interval_ms:
                return False
            prev = open_ms
        return True

    @staticmethod
    def _valid_recent_rows(rows, interval_ms, current_open_ms, max_lag=1):
        if not rows or interval_ms <= 0:
            return False
        try:
            for row in rows:
                ts = int(row[0])
                prices = [float(v) for v in row[1:5]]
                if (ts % interval_ms or ts > current_open_ms or len(prices) != 4
                        or not all(math.isfinite(v) and v > 0 for v in prices)
                        or prices[2] > min(prices[0], prices[3])
                        or prices[1] < max(prices[0], prices[3])
                        or prices[1] < prices[2]):
                    return False
            return 0 <= current_open_ms - int(rows[-1][0]) <= max_lag * interval_ms
        except (TypeError, ValueError, IndexError, OverflowError):
            return False

    def _merge_klines(self, cached: List[List[Any]], fresh: List[List[Any]], limit: int) -> List[List[Any]]:
        by_open: Dict[int, List[Any]] = {}
        for row in cached + fresh:
            try:
                open_ms = int(float(row[0]))
            except (TypeError, ValueError, IndexError):
                continue
            by_open[open_ms] = row
        return [by_open[k] for k in sorted(by_open)][-limit:]

    def _with_live_forming_close(self, rows: List[List[Any]], interval: str, live_price: Optional[float], limit: int) -> List[List[Any]]:
        """【防线4】仅当末根恰为上一周期才补 forming 根；落后更多 = 序列陈旧，
        凭空 append 会把时间轴洞盖掉、把实时价焊到旧状态上。"""
        interval_ms = _interval_to_ms(interval)
        if interval_ms <= 0 or not rows or not live_price or live_price <= 0:
            return rows
        current_open_ms = (int(time.time() * 1000) // interval_ms) * interval_ms
        out = [list(row) for row in rows]
        try:
            last_open_ms = int(float(out[-1][0]))
        except (TypeError, ValueError, IndexError):
            return rows
        if last_open_ms == current_open_ms:
            row = out[-1]
            if len(row) > 4:
                row[2] = max(_as_float(row[2], live_price), live_price) if len(row) > 2 else live_price
                row[3] = min(_as_float(row[3], live_price), live_price) if len(row) > 3 else live_price
                row[4] = live_price
            return out[-limit:]
        if current_open_ms - last_open_ms == interval_ms:
            prev_close = rows[-1][4] if len(rows[-1]) > 4 else live_price
            out.append([
                current_open_ms,
                prev_close,
                live_price,
                live_price,
                live_price,
                0.0,
                current_open_ms + interval_ms - 1,
                0.0,
            ])
            return out[-limit:]
        return out[-limit:]

    def klines_cached(
        self,
        symbol: str,
        interval: str = "5m",
        limit: int = 240,
        cache_dir: str = DEFAULT_KLINE_CACHE_DIR,
        refresh_limit: int = DEFAULT_KLINE_CACHE_REFRESH_LIMIT,
        use_stale_cache_on_error: bool = True,
    ) -> List[List[Any]]:
        """带生产缓存的 K 线获取（五道防线 1/2/3 在此）。

        全量拉取仅发生在缓存缺失/过短/带洞时。暖缓存（整窗无洞）下，增量刷新
        按【防线1】实际尾部缺口决定拉取条数——固定拉最新两根会在任何停扫
        （prefilter 跳过/崩溃/限流）后留下永久洞，静默污染下游 MACD/EMA。
        """
        cache_path = self._kline_cache_path(cache_dir, symbol, interval)
        cached = self._read_kline_cache(cache_path)
        interval_ms = _interval_to_ms(interval)
        now_ms = int(time.time() * 1000)
        current_open_ms = (now_ms // interval_ms) * interval_ms if interval_ms > 0 else 0

        # 暖缓存 = 行数够 + 服务窗口无洞；带洞一律视为冷缓存全量重拉（自愈存量洞）。
        warm = (len(cached) >= limit and self._klines_contiguous(cached[-limit:], interval_ms)
                and self._valid_recent_rows(cached[-limit:], interval_ms, current_open_ms,
                                            max_lag=HL_CANDLE_HISTORY_CAP))
        cached_latest_open = 0
        if warm:
            try:
                cached_latest_open = int(float(cached[-1][0]))
            except (TypeError, ValueError, IndexError):
                warm = False
        if warm and current_open_ms > 0 and cached_latest_open >= current_open_ms:
            return cached[-limit:]

        if warm and interval_ms > 0 and current_open_ms > cached_latest_open:
            # 【防线1】增量拉取必须盖住 [缓存末根, 当前 forming 根] 的每一根；
            # 末根当时是 forming 快照价，重拉一并修正。落后接近整窗就直接全量。
            gap_bars = (current_open_ms - cached_latest_open) // interval_ms
            fetch_limit = max(2, min(limit, max(int(refresh_limit), int(gap_bars) + 1)))
        else:
            fetch_limit = limit
        try:
            fresh = self.klines(symbol, interval=interval, limit=fetch_limit)
        except Exception:
            # 【防线3】失败回退只允许用无洞且末根足够新（落后 ≤2 个周期）的暖缓存；
            # 带洞或陈旧的缓存宁可抛错跳过该币，也不喂给指标层焊上实时价。
            fallback_fresh_enough = interval_ms <= 0 or (
                0 <= current_open_ms - cached_latest_open <= interval_ms
            )
            if use_stale_cache_on_error and warm and fallback_fresh_enough:
                return cached[-limit:]
            raise

        merged = self._merge_klines(cached, fresh, limit)
        # 【防线2 补全,审计 L-03】合并输出必须连续:服务端 fresh 自带的洞不得喂给
        # 指标层,也不得写回缓存(否则 HL 持续缺根时每 tick 都在喂洞)。回退语义与
        # 防线 3 一致:有足够新的暖缓存则用之,否则抛错跳过本 tick。
        if not self._klines_contiguous(merged, interval_ms):
            fallback_fresh_enough = interval_ms <= 0 or (
                0 <= current_open_ms - cached_latest_open <= interval_ms
            )
            if use_stale_cache_on_error and warm and fallback_fresh_enough:
                return cached[-limit:]
            raise RuntimeError(
                f"{symbol} {interval} klines non-contiguous after merge "
                f"(server-side hole?); refusing to feed EMA/signal layer"
            )
        if not self._valid_recent_rows(merged, interval_ms, current_open_ms):
            raise RuntimeError(f'{symbol} {interval} klines stale/future/invalid; refusing signals')
        self._write_kline_cache(cache_path, symbol, interval, merged)
        return merged

    # ------------------------------------------------------------------
    # 每币市场快照（SymbolMarketData 契约）
    # ------------------------------------------------------------------

    def market_data(
        self,
        symbol: str,
        ticker_24h: Dict[str, Any],
        interval: str,
        klines_limit: int,
        funding_rate: Optional[float] = None,
        klines_1h_limit: int = 0,
        klines_4h_limit: int = 0,
        klines_1d_limit: int = 0,
        fetch_orderbook: bool = False,
        use_kline_cache: bool = False,
        kline_cache_dir: str = DEFAULT_KLINE_CACHE_DIR,
        kline_cache_refresh_limit: int = DEFAULT_KLINE_CACHE_REFRESH_LIMIT,
    ) -> SymbolMarketData:
        """组装单币 SymbolMarketData（与 binance_client.market_data 同形状）。

        - funding_rate 由调用方从 asset_ctx_map() 批量快照供给（HL 是 1h 费率）。
        - OI：HL 无历史端点且 V5 评分不消费 → open_interest_now=None / hist=[]
          （契约 A2 表的显式决定，勿在此"顺手"补抓）。
        - 各周期独立序列失败不致命 → 空列表，策略层 NaN fail-closed【防线5】。
        """
        def _fetch(iv: str, lim: int) -> List[List[Any]]:
            if use_kline_cache:
                return self.klines_cached(
                    symbol,
                    interval=iv,
                    limit=lim,
                    cache_dir=kline_cache_dir,
                    refresh_limit=kline_cache_refresh_limit,
                )
            return self.klines(symbol, interval=iv, limit=lim)

        live_price = (
            _as_float(ticker_24h.get("lastPrice"))
            if ticker_24h.get("lastPrice") is not None
            else None
        )

        klines = _fetch(interval, klines_limit)
        # base K 线 forming 根用实时价刷新：缓存命中时同周期内重复扫描会冻住末根 close。
        klines = self._with_live_forming_close(klines, interval, live_price, klines_limit)

        # 独立 1h 序列：limit 表示交给指标层的已收盘根数，实际拉 +1 根 forming。
        klines_1h: List[List[Any]] = []
        if klines_1h_limit > 0:
            fetch_limit_1h = klines_1h_limit + 1
            try:
                klines_1h = _fetch("1h", fetch_limit_1h)
            except Exception:
                klines_1h = []
            klines_1h = self._with_live_forming_close(klines_1h, "1h", live_price, fetch_limit_1h)

        klines_4h: List[List[Any]] = []
        if klines_4h_limit > 0:
            fetch_limit_4h = klines_4h_limit + 1
            try:
                klines_4h = _fetch("4h", fetch_limit_4h)
            except Exception:
                klines_4h = []
            klines_4h = self._with_live_forming_close(klines_4h, "4h", live_price, fetch_limit_4h)

        klines_1d: List[List[Any]] = []
        if klines_1d_limit > 0:
            fetch_limit_1d = klines_1d_limit + 1
            try:
                klines_1d = _fetch("1d", fetch_limit_1d)
            except Exception:
                klines_1d = []
            klines_1d = self._with_live_forming_close(klines_1d, "1d", live_price, fetch_limit_1d)

        orderbook = self.orderbook(symbol, limit=100) if fetch_orderbook else {}

        return SymbolMarketData(
            symbol=symbol,
            ticker_24h=ticker_24h,
            klines=klines,
            orderbook=orderbook,
            funding_rate=funding_rate,
            open_interest_now=None,
            open_interest_hist=[],
            klines_1h=klines_1h,
            klines_4h=klines_4h,
            klines_1d=klines_1d,
        )
