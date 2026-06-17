"""U 本位播报渲染 — stdout 干净可读(songshu 网关逐字转发 Telegram)。

口径 = U 本位:NAV、当前实际杠杆、离强平距离;不是币本位。
"""
from __future__ import annotations

from typing import Optional

from strategy.state_machine import LEVERED, FLAT


def _lev(notional: float, equity: float) -> float:
    return notional / equity if equity > 0 else 0.0


def render_status(
    *,
    dt_str: str,
    state: str,
    action: str,
    close: float,
    daily_ema21: Optional[float],
    equity: float,
    notional: float,
    liq_price: float,
    dist_to_liq: Optional[float],
    flat_entry: Optional[float],
    flat_low: Optional[float],
    lev_entry: Optional[float],
    tp: float,
    sl: float,
    naked_stop: float,
    rebalance_note: str = "",
    exec_note: str = "",
    warnings: Optional[list] = None,
) -> str:
    lines = []
    lines.append(f"[hl-btc-lever] {dt_str}  态={state}  动作={action}")
    ema_s = f"{daily_ema21:.1f}" if daily_ema21 is not None else "None(未预热/缺失)"
    lines.append(f"  BTC 收盘={close:.1f}  日线EMA21={ema_s}")
    if state == LEVERED:
        cur_lev = _lev(notional, equity)
        dist_s = f"{dist_to_liq*100:.1f}%" if dist_to_liq is not None else "—"
        stop_px = lev_entry * (1 - naked_stop) if lev_entry else None
        stop_s = f"{stop_px:.1f}" if stop_px else "—"
        lines.append(f"  权益(NAV)=${equity:.2f}  名义=${notional:.2f}  实际杠杆={cur_lev:.2f}x")
        lines.append(f"  强平价={liq_price:.1f}  距强平={dist_s}  进场价={lev_entry and f'{lev_entry:.1f}'}  续跌线(−{naked_stop*100:.0f}%)={stop_s}")
    else:  # FLAT
        tp_px = flat_entry * (1 - tp) if flat_entry else None
        sl_px = flat_low * (1 + sl) if flat_low else None
        lines.append(f"  权益(NAV)=${equity:.2f}  零敞口(FLAT 持 USDC)")
        lines.append(f"  清仓价={flat_entry and f'{flat_entry:.1f}'}  TP线(−{tp*100:.0f}%)={tp_px and f'{tp_px:.1f}'}  "
                     f"期最低={flat_low and f'{flat_low:.1f}'}  SL线(+{sl*100:.0f}%)={sl_px and f'{sl_px:.1f}'}")
    if rebalance_note:
        lines.append(f"  再平衡: {rebalance_note}")
    if exec_note:
        lines.append(f"  执行: {exec_note}")
    for w in (warnings or []):
        lines.append(f"  {w}")
    return "\n".join(lines)
