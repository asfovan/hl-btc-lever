"""跨评分版本共享的纯工具函数（曲线 / K 线访问器 / 盘口）。

历史上 V1/V2/V3 各自复制一份这些 helper（解耦原则，避免跨版本 refactor 破坏回滚）。
2026-05-30 起统一收口到本模块；现行 V5 引擎与版本无关回测/标定 harness 均从此处 import。
函数体与旧版评分文件中的副本逐字一致（零行为变更）。
"""
from __future__ import annotations

from typing import Any, Dict, List, Sequence


def clamp(value: float, low: float, high: float) -> float:
    return max(low, min(high, value))


def pct(value: float) -> float:
    return value * 100.0


def safe_float(value: Any, default: float = 0.0) -> float:
    try:
        return float(value)
    except Exception:
        return default


def linearly_score(value: float, start: float, full: float, max_points: float) -> float:
    if start == full:
        return max_points if value >= full else 0.0
    if start < full:
        if value <= start:
            return 0.0
        if value >= full:
            return max_points
        return max_points * (value - start) / (full - start)
    if value >= start:
        return 0.0
    if value <= full:
        return max_points
    return max_points * (start - value) / (start - full)


def bell_score(
    value: float,
    peak_lo: float,
    peak_hi: float,
    decay_at: float,
    points: float,
) -> float:
    """倒 U / bell：value<=0→0, 0..peak_lo 线性升, peak_lo..peak_hi 平台,
    peak_hi..decay_at 线性降, >=decay_at→0。"""
    if value <= 0:
        return 0.0
    if value < peak_lo:
        if peak_lo == 0:
            return points
        return points * value / peak_lo
    if value <= peak_hi:
        return points
    if value >= decay_at:
        return 0.0
    if decay_at == peak_hi:
        return 0.0
    return points * (decay_at - value) / (decay_at - peak_hi)


def _margin_bell(
    margin: float, peak_lo: float, peak_hi: float, decay_at: float, points: float
) -> float:
    """带符号的 bell（margin 可负）：
      margin <= 2*peak_lo - peak_hi   → 0
      2*peak_lo - peak_hi .. peak_lo  → 线性升 0→points
      peak_lo .. peak_hi              → points (plateau)
      peak_hi .. decay_at             → 线性降 points→0
      margin >= decay_at              → 0
    """
    plateau_width = peak_hi - peak_lo
    ramp_in_start = peak_lo - plateau_width
    if margin <= ramp_in_start:
        return 0.0
    if margin < peak_lo:
        return points * (margin - ramp_in_start) / plateau_width if plateau_width > 0 else points
    if margin <= peak_hi:
        return points
    if margin >= decay_at:
        return 0.0
    decay_width = decay_at - peak_hi
    return points * (decay_at - margin) / decay_width if decay_width > 0 else 0.0


# ---- Kline accessors ----


def closes(klines: Sequence[Sequence[Any]]) -> List[float]:
    return [safe_float(k[4]) for k in klines]


def highs(klines: Sequence[Sequence[Any]]) -> List[float]:
    return [safe_float(k[2]) for k in klines]


def lows(klines: Sequence[Sequence[Any]]) -> List[float]:
    return [safe_float(k[3]) for k in klines]


def quote_volumes(klines: Sequence[Sequence[Any]]) -> List[float]:
    return [safe_float(k[7]) for k in klines]


def ema(values: Sequence[float], period: int) -> List[float]:
    if not values:
        return []
    alpha = 2.0 / (period + 1)
    out = [values[0]]
    for value in values[1:]:
        out.append(alpha * value + (1 - alpha) * out[-1])
    return out


def atr(klines: Sequence[Sequence[Any]], period: int = 14) -> List[float]:
    if len(klines) < 2:
        return []
    h = highs(klines)
    l = lows(klines)
    c = closes(klines)
    true_ranges: List[float] = []
    for i in range(1, len(klines)):
        true_ranges.append(max(h[i] - l[i], abs(h[i] - c[i - 1]), abs(l[i] - c[i - 1])))
    if len(true_ranges) < period:
        return []
    out: List[float] = []
    for i in range(period, len(true_ranges) + 1):
        out.append(sum(true_ranges[i - period : i]) / period)
    return out


def orderbook_metrics(orderbook: Dict[str, Any], last_price: float) -> Dict[str, float]:
    bids = [(safe_float(p), safe_float(q)) for p, q in orderbook.get("bids", [])]
    asks = [(safe_float(p), safe_float(q)) for p, q in orderbook.get("asks", [])]
    if not bids or not asks or last_price <= 0:
        return {"spread_pct": 999.0, "depth_usdt_0_5pct": 0.0}
    best_bid = bids[0][0]
    best_ask = asks[0][0]
    mid = (best_bid + best_ask) / 2
    spread_pct = (best_ask - best_bid) / mid * 100.0
    lower = mid * 0.995
    upper = mid * 1.005
    bid_depth = sum(p * q for p, q in bids if p >= lower)
    ask_depth = sum(p * q for p, q in asks if p <= upper)
    return {"spread_pct": spread_pct, "depth_usdt_0_5pct": min(bid_depth, ask_depth)}


def book_ticker_metrics(ticker: Dict[str, Any], last_price: float) -> Dict[str, float]:
    """Best-bid/ask spread from bulk /ticker/bookTicker fields.

    It has no cumulative book depth, so depth is reported as NaN and should not
    be used as a hard gate.
    """
    bid = safe_float(ticker.get("bidPrice"))
    ask = safe_float(ticker.get("askPrice"))
    mid = (bid + ask) / 2 if bid > 0 and ask > 0 else last_price
    if bid <= 0 or ask <= 0 or mid <= 0 or ask < bid:
        return {"spread_pct": 999.0, "depth_usdt_0_5pct": float("nan")}
    return {"spread_pct": (ask - bid) / mid * 100.0, "depth_usdt_0_5pct": float("nan")}


def liquidity_metrics(orderbook: Dict[str, Any], ticker: Dict[str, Any], last_price: float) -> Dict[str, float]:
    """Liquidity metrics with depth as optional.

    Prefer per-symbol orderbook when supplied. Live scans normally skip it and
    compute spread from the bulk bookTicker snapshot instead.
    """
    if orderbook.get("bids") and orderbook.get("asks"):
        return orderbook_metrics(orderbook, last_price)
    return book_ticker_metrics(ticker, last_price)
