"""日线 EMA21 — 信号命门。从日线 K 线算 EMA21(只用已收盘日线,无前瞻)。

复用 hl-alpha 纯工具 `scoring_common.ema`(与回测同口径递推 EMA)。本腿直接拉 HL 1d K 线
(`hl_info.klines(symbol, "1d", ...)`),无需 5m→1d 重采样,避免「重采样跨周期」高危路径。

⚠️ K 线完整性铁律(AGENTS §5):EMA 递推,带洞会把旧状态焊到当前价 → 下穿信号误判。日线 K 线
由 `klines_cached` 的五道防线保证无洞;此处只负责「剔除 forming 根 + 预热不足返回 None」。
"""
from __future__ import annotations

from typing import Any, List, Optional, Sequence, Tuple
import math

from .scoring_common import ema, closes

DAY_MS = 24 * 60 * 60 * 1000


def daily_ema21(daily_klines: Sequence[Sequence[Any]], period: int = 21,
                drop_forming: bool = True) -> Optional[float]:
    """最新【已收盘】日线的 EMA21 值。

    daily_klines: HL 数组形状日线 K(每行 [open_ms,o,h,l,c,...]),末行为当前 forming 日线。
    drop_forming: True=剔除末行 forming(用已收盘日线,无前瞻,同回测 daily_gate 口径)。
    预热不足(已收盘日线 < period)→ None(fail-closed,引擎据此维持当前态不动作)。
    """
    cl: List[float] = closes(daily_klines)
    if drop_forming and cl:
        cl = cl[:-1]
    if len(cl) < period:
        return None
    series = ema(cl, period)
    if not series:
        return None
    val = series[-1]
    return val if math.isfinite(val) and val > 0 else None


def daily_ema21_series(
    daily_klines: Sequence[Sequence[Any]],
    period: int = 21,
    drop_forming: bool = True,
    now_ms: Optional[int] = None,
) -> List[Tuple[int, float]]:
    """日线 EMA21 序列,时间戳为【可用时刻】= 日线 open + 1d。

    回测口径是日线 close 后才 ffill 到 15m base bar:当天 UTC 00:00 的 base bar
    才能使用前一根已收日线的 EMA。返回 [(available_ms, ema), ...] 供实盘按
    base bar open_ms 对齐,避免日界附近把 `ema[i]` 误用于 `ema[i-1]`。
    """
    rows = list(daily_klines)
    if now_ms is not None:
        rows = [r for r in rows if int(r[0]) + DAY_MS <= now_ms]
    elif drop_forming and rows:
        rows = rows[:-1]
    if len(rows) < period:
        return []

    cl = closes(rows)
    series = ema(cl, period)
    out: List[Tuple[int, float]] = []
    for row, val in zip(rows, series):
        try:
            open_ms = int(float(row[0]))
        except (TypeError, ValueError, IndexError):
            continue
        if math.isfinite(val) and val > 0:
            out.append((open_ms + DAY_MS, val))
    return out


def _ema_at(series: Sequence[Tuple[int, float]], base_open_ms: Optional[int]) -> Optional[float]:
    if base_open_ms is None:
        return None
    val: Optional[float] = None
    for available_ms, ema_val in series:
        if available_ms <= base_open_ms:
            val = ema_val
        else:
            break
    return val


def daily_ema21_pair(
    daily_klines: Sequence[Sequence[Any]],
    prev_base_open_ms: Optional[int],
    base_open_ms: Optional[int],
    period: int = 21,
    drop_forming: bool = True,
    now_ms: Optional[int] = None,
) -> Tuple[Optional[float], Optional[float]]:
    """返回最后两根已收 base K 对齐的 (prev_ema21, current_ema21)。"""
    series = daily_ema21_series(daily_klines, period=period, drop_forming=drop_forming, now_ms=now_ms)
    if not series:
        return None, None
    return _ema_at(series, prev_base_open_ms), _ema_at(series, base_open_ms)
