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


def _trigger_block(close: float, candidates) -> list:
    """⏭️ 下一步触发块:每个触发各占一行,按离现价由近到远排序;首行带 ⏭️,其余缩进对齐。

    candidates: [(label, price), ...];price 为空者忽略。每项渲染成 `标签 价格 (乖离%)`。
    返回待追加的行列表。
    """
    valid = [(lab, px) for lab, px in candidates if px] if close > 0 else []
    valid.sort(key=lambda lp: abs(lp[1] / close - 1.0))
    items = [f"{lab} {_money(px, 0)} ({_gap_to_line(close, px)})" for lab, px in valid] or ["—"]
    return [f"      ⏭️ {items[0]}"] + [f"         {it}" for it in items[1:]]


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
    sl_present: Optional[bool] = None,
    sl_oid: Optional[int] = None,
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
        f"🎯 NAV {_money(equity, 2)} ·{cur_lev:.2f}x ·名义 {_money(notional, 0)}",
        f"🚦 {_money(close, 0)} ·EMA21 {_money(daily_ema21, 0)} ·乖离 {_pct(ema_gap, signed=True)}",
    ]

    if state == LEVERED:
        margin = (notional / leverage) if (notional and leverage) else None
        roe = (unrealized_pnl / margin) if (margin and unrealized_pnl is not None) else None
        stop_px = lev_entry * (1 - naked_stop) if lev_entry else None
        lines.append(f"🟢 LEVERED @{_px(entry_px)} {_money_signed(unrealized_pnl)} {_pct(roe, signed=True)}")
        # 盘中实时 naked_stop:续跌阈值现在是挂在交易所的 reduce-only SL 触发单(非次根成交)。
        sl_label = f"🛡续跌{naked_stop * 100:.0f}%SL"
        lines.extend(_trigger_block(close, [
            (sl_label, stop_px),
            ("下穿EMA21", daily_ema21),
        ]))
        if sl_present is True:
            lines.append(f"      🛡 SL挂单已就位 oid{sl_oid}")
        elif sl_present is False:
            lines.append("      ⚠️ SL挂单缺失(收盘 stop_dn 兜底,下 tick 重挂)")
        else:
            lines.append("      🛡 SL挂单:report_only 将挂(未下单)")
        lines.append(f"      🚨 强平 {_money(liq_price, 0)} ·距离 {_pct(dist_to_liq)}")
    else:
        tp_px = flat_entry * (1 - tp) if flat_entry else None
        sl_px = flat_low * (1 + sl) if flat_low else None
        lines.append(f"⚪️ FLAT @{_px(flat_entry)} 持U等待买回")
        lines.extend(_trigger_block(close, [
            (f"跌{tp * 100:.0f}%回补", tp_px),
            (f"反弹{sl * 100:.0f}%反转", sl_px),
        ]))

    if rebalance_note:
        lines.append(f"🔁 再平衡: {rebalance_note}")
    if exec_note:
        lines.append(f"✅ 执行: {exec_note}")
    for w in (warnings or []):
        lines.append(f"⚠️ {w}")
    return "\n".join(lines)
