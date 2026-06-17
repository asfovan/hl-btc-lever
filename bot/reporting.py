"""U 本位播报渲染 — stdout 干净可读(songshu 网关逐字转发 Telegram)。

口径 = U 本位:NAV、当前实际杠杆、离强平距离;不是币本位。
"""
from __future__ import annotations

import datetime as _dt
from typing import Optional

from strategy.state_machine import LEVERED

SEP = "────────────"


def _lev(notional: float, equity: float) -> float:
    return notional / equity if equity > 0 else 0.0


def _money(v: Optional[float], decimals: int = 0) -> str:
    if v is None:
        return "—"
    if decimals <= 0:
        return f"${v:,.0f}"
    return f"${v:,.{decimals}f}"


def _pct(v: Optional[float], signed: bool = False) -> str:
    if v is None:
        return "—"
    sign = "+" if signed and v >= 0 else ""
    return f"{sign}{v * 100:.1f}%"


def _hkt_stamp(dt_str: str) -> str:
    """把 state_engine 的 `YYYY-mm-dd HH:MM:SS UTC` 转成 `HH:MM m.d HKT`。"""
    try:
        dt = _dt.datetime.strptime(dt_str, "%Y-%m-%d %H:%M:%S UTC").replace(tzinfo=_dt.timezone.utc)
        hkt = dt.astimezone(_dt.timezone(_dt.timedelta(hours=8)))
        return f"{hkt:%H:%M} {hkt.month}.{hkt.day} HKT"
    except Exception:
        return dt_str


def _gap_to_line(close: float, line: Optional[float]) -> str:
    if not line or close <= 0:
        return "—"
    return _pct((line / close) - 1.0, signed=True)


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
    """渲染成 Telegram 友好的紧凑卡片。

    参考 hl-alpha 扫描卡片风格:标题一行给时间/状态/动作,中间用分隔线,正文按信息块排列。
    """
    stamp = _hkt_stamp(dt_str)
    cur_lev = _lev(notional, equity)
    ema_gap = ((close / daily_ema21) - 1.0) if daily_ema21 and close > 0 else None

    lines = [
        f"₿ 杠杆 {stamp} ·{state}· {action}",
        SEP,
        f"💼 NAV {_money(equity, 2)} ·敞口 {cur_lev:.2f}x ·名义 {_money(notional, 0)}",
        f"📉 BTC {_money(close, 0)} ·EMA21 {_money(daily_ema21, 0)} ·乖离 {_pct(ema_gap, signed=True)}",
    ]

    if state == LEVERED:
        stop_px = lev_entry * (1 - naked_stop) if lev_entry else None
        lines.append("🟢 LEVERED 持有 2x 多头")
        lines.append(f"      进场 {_money(lev_entry, 0)} ·续跌线 {_money(stop_px, 0)} ({_gap_to_line(close, stop_px)})")
        lines.append(f"      强平 {_money(liq_price, 0)} ·距离 {_pct(dist_to_liq)}")
    else:
        tp_px = flat_entry * (1 - tp) if flat_entry else None
        sl_px = flat_low * (1 + sl) if flat_low else None
        lines.append("⚪️ FLAT 持 U 等待买回")
        lines.append(f"      清仓 {_money(flat_entry, 0)} ·期低 {_money(flat_low, 0)}")
        lines.append(f"      TP {_money(tp_px, 0)} ({_gap_to_line(close, tp_px)}) ·SL {_money(sl_px, 0)} ({_gap_to_line(close, sl_px)})")

    if rebalance_note:
        lines.append(f"🔁 再平衡: {rebalance_note}")
    if exec_note:
        lines.append(f"✅ 执行: {exec_note}")
    for w in (warnings or []):
        lines.append(f"⚠️ {w}")
    return "\n".join(lines)
