"""恒定杠杆周期再平衡 — 纯逻辑(无 IO、可单测)。

镜像 binance-backtest `btc_dual_bucket.py` 的 LEVERED 态再平衡(每周期边界把名义敞口
重置回 L×权益):
    E = Q·price − D   →   Ntar = L·E   →   调 Q 到 Ntar/price
本仓实盘:权益 E = 交易所 accountValue(含浮盈),目标名义 = L·E,现持名义 = positionValue。

回测口径在每个再平衡周期边界**无条件**调仓(band=0)。实盘新增可选 band / 最小变动阈值抑制抖动
换手(P0 gate-3,真值待回测仓定标);默认 band=0、min_change_usd=0 = 忠实回测行为。
"""
from __future__ import annotations

from typing import Optional, Tuple
import math


def period_key(now_ms: int, reb_seconds: int) -> int:
    """再平衡周期桶号(默认 1h=3600s)。key 变化 = 跨周期边界 = 该再平衡。"""
    if reb_seconds <= 0:
        raise ValueError("reb_seconds must be > 0")
    return int(now_ms) // (int(reb_seconds) * 1000)


def needs_rebalance(now_ms: int, last_key: Optional[int], reb_seconds: int) -> bool:
    """是否到了新的再平衡周期边界。last_key=None(冷启动/刚进 LEVERED)→ False(等下一个边界)。"""
    if last_key is None:
        return False
    return period_key(now_ms, reb_seconds) != last_key


def rebalance_order(
    current_notional: float,
    equity: float,
    price: float,
    *,
    leverage: float,
    band: float = 0.0,
    min_change_usd: float = 0.0,
) -> Optional[Tuple[str, float, float]]:
    """算把名义敞口拉回 leverage×equity 所需的调仓单。

    返回 (side, sz, delta_usd):side ∈ {"buy","sell"},sz=币数量(绝对值),delta_usd=目标−现持
    (正=需加仓买入/负=需减仓卖出)。无需调仓 → None。

    band:当前实际杠杆落在 [L−band, L+band] 内则不调(抑制抖动);默认 0=有偏差就拉回。
    min_change_usd:调仓名义额小于此阈值则不调(避免碎单);默认 0。
    """
    if not all(math.isfinite(v) for v in (current_notional, equity, price, leverage, band, min_change_usd)):
        raise ValueError('nonfinite rebalance input')
    if equity <= 0.0 or price <= 0.0:
        return None
    target_notional = leverage * equity
    cur_lev = current_notional / equity if equity > 0 else 0.0
    if band > 0.0 and (leverage - band) <= cur_lev <= (leverage + band):
        return None
    delta_usd = target_notional - current_notional
    if abs(delta_usd) < min_change_usd:
        return None
    side = "buy" if delta_usd > 0 else "sell"
    sz = abs(delta_usd) / price
    return side, sz, delta_usd
