"""强平距离校验 + U 本位 NAV 口径(命门:本腿 HL 孤立 2x 多头,价格上涨不影响,下跌可强平)。

P0 gate-1 核实(`docs/p0-gate-findings.md`):本腿 ~$70k 仓位落 HL BTC Tier1(<$150M,maxLev 40)
→ 真实 mmr=1.25%,2.0x 强平线 ≈ −49.37%(vs 回测 −49.75%,差 0.38pp 可忽略)。强平由杠杆主导。

强平公式(策略档 §1):跌幅 = −(1 − L·mmr)/(L·(1−mmr))。
引擎每 tick 检查当前价，并用可得 K 线 low 做事后风险回顾；不是连续监控或自动去杠杆。
"""
from __future__ import annotations

from typing import Optional


def liquidation_drop_pct(leverage: float, mmr: float) -> float:
    """恒定 L 倍多头单区间强平跌幅(负数,如 2.0x/mmr1.25% → −0.4937)。"""
    return -(1.0 - leverage * mmr) / (leverage * (1.0 - mmr))


def distance_to_liq_pct(price: float, liq_price: float) -> Optional[float]:
    """当前价距强平价的跌幅余量(正数=安全空间,如 0.40 = 还能跌 40% 才强平)。

    liq_price<=0(无仓/交易所未给)→ None。
    """
    if price <= 0 or liq_price <= 0:
        return None
    return (price - liq_price) / price


def margin_ratio(notional: float, equity: float, mmr: float) -> Optional[float]:
    """维持保证金率 MR = 维持保证金 / 权益 = mmr·notional / equity(回测 --v2liq 同口径)。

    MR→1.0 即触强平。equity<=0 → None(异常,引擎应告警)。
    """
    if equity <= 0:
        return None
    return (mmr * notional) / equity


def liq_alert(price: float, liq_price: float, *, warn_distance_pct: float) -> Optional[str]:
    """逼近强平的告警串(距离 < warn_distance_pct);安全则 None。"""
    d = distance_to_liq_pct(price, liq_price)
    if d is None:
        return None
    if d < warn_distance_pct:
        return (f"逼近强平:现价 {price:.1f} 距强平价 {liq_price:.1f} "
                f"仅剩 {d*100:.1f}%(告警阈 {warn_distance_pct*100:.0f}%)")
    return None
