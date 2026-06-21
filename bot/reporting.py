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


def _px(v: Optional[float]) -> str:
    """开仓价裸数字(`@` 后面不再带 $),None/0→—。"""
    if not v:
        return "—"
    return f"{v:,.0f}"


def _money_signed(v: Optional[float], decimals: int = 2) -> str:
    """带符号金额:盈利 +$3.21,亏损 -$2.10,None→—。"""
    if v is None:
        return "—"
    sign = "+" if v >= 0 else "-"
    return f"{sign}${abs(v):,.{decimals}f}"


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


def _trigger_lines(close: float, candidates) -> str:
    """把多个触发线都渲染出来,按离现价由近到远排序,以 ` · ` 连接。

    candidates: [(label, price), ...];price 为空者忽略。每项渲染成 `标签 价格 (乖离%)`。
    """
    if close <= 0:
        return "—"
    valid = [(lab, px) for lab, px in candidates if px]
    if not valid:
        return "—"
    valid.sort(key=lambda lp: abs(lp[1] / close - 1.0))
    return " · ".join(f"{lab} {_money(px, 0)} ({_gap_to_line(close, px)})" for lab, px in valid)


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
    entry_px: Optional[float],
    unrealized_pnl: Optional[float],
    leverage: float,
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
        f"₿ Lever {stamp} · {action}",
        SEP,
        f"💼 NAV {_money(equity, 2)} ·敞口 {cur_lev:.2f}x ·名义 {_money(notional, 0)}",
        f"📉 BTC {_money(close, 0)} ·EMA21 {_money(daily_ema21, 0)} ·乖离 {_pct(ema_gap, signed=True)}",
    ]

    if state == LEVERED:
        margin = (notional / leverage) if (notional and leverage) else None
        roe = (unrealized_pnl / margin) if (margin and unrealized_pnl is not None) else None
        stop_px = lev_entry * (1 - naked_stop) if lev_entry else None
        nxt = _trigger_lines(close, [
            (f"续跌{naked_stop * 100:.0f}%", stop_px),
            ("下穿EMA21", daily_ema21),
        ])
        lines.append(f"🟢 LEVERED @{_px(entry_px)} {_money_signed(unrealized_pnl)} {_pct(roe, signed=True)}")
        lines.append(f"      ⏭️ {nxt}")
        lines.append(f"      🚨 强平 {_money(liq_price, 0)} ·距离 {_pct(dist_to_liq)}")
    else:
        tp_px = flat_entry * (1 - tp) if flat_entry else None
        sl_px = flat_low * (1 + sl) if flat_low else None
        nxt = _trigger_lines(close, [
            (f"跌{tp * 100:.0f}%回补", tp_px),
            (f"反弹{sl * 100:.0f}%反转", sl_px),
        ])
        lines.append(f"⚪️ FLAT @{_px(flat_entry)} 持U等待买回")
        lines.append(f"      ⏭️ {nxt}")

    if rebalance_note:
        lines.append(f"🔁 再平衡: {rebalance_note}")
    if exec_note:
        lines.append(f"✅ 执行: {exec_note}")
    for w in (warnings or []):
        lines.append(f"⚠️ {w}")
    return "\n".join(lines)
