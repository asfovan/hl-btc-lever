"""日线 EMA21 — 信号命门。从日线 K 线算 EMA21(只用已收盘日线,无前瞻)。

复用 hl-alpha 纯工具 `scoring_common.ema`(与回测同口径递推 EMA)。本腿直接拉 HL 1d K 线
(`hl_info.klines(symbol, "1d", ...)`),无需 5m→1d 重采样,避免「重采样跨周期」高危路径。

⚠️ K 线完整性铁律(AGENTS §5):EMA 递推,带洞会把旧状态焊到当前价 → 下穿信号误判。日线 K 线
由 `klines_cached` 的五道防线保证无洞;此处只负责「剔除 forming 根 + 预热不足返回 None」。
"""
from __future__ import annotations

from typing import Any, List, Optional, Sequence

from .scoring_common import ema, closes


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
    return val if val == val and val > 0 else None  # 排除 NaN/非正
