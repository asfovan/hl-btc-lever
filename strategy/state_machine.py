"""V-D 纯二态收割状态机 — 实盘决策纯逻辑(无 IO、可穷举单测)。

**本文件是 binance-backtest `scripts/btc_dual_bucket.py: simulate_lev_leg` 的 VD 分支实盘镜像。**
任何判据/参数改动须先回 binance-backtest 跑回测(跨 regime 多窗)再回灌此处;禁止本仓直接调参。

状态机(策略档 §7.1):
  LEVERED(恒定 2.0x 永续多)
    ├─ A 下穿日线 EMA21  (c[i-1]≥EMA21 ∧ c[i]<EMA21)   → TO_FLAT(全平持 U)
    └─ B 续跌 naked_stop (c[i] ≤ 进 LEVERED 成交价×(1−ns)) → TO_FLAT
  FLAT(0x 持 USDC,零敞口零强平)
    ├─ TP 跌 tp%   (c[i] ≤ flat_entry×(1−tp))            → TO_LEVER(直升 2.0x)
    └─ SL 反弹 sl% (c[i] ≥ flat_low×(1+sl))              → TO_LEVER(直升 2.0x)
  哪个先触发走哪个(动作相同:都买回 2.0x)。

口径与回测逐项对齐:
- 信号 bar i 收盘判定、bar i+1 开盘成交(本函数只判定,执行在引擎下一拍);
- 日线 EMA21 无前瞻 ffill 到 base(同一日内 ema_prev==ema_now);
- 数据缺失(日线 EMA21 None / 价格非正)→ HOLD(fail-closed,维持当前态,绝不凭脏数据动作)。
"""
from __future__ import annotations

from typing import Optional
import math

# 状态
LEVERED = "LEVERED"
FLAT = "FLAT"
STATES = (LEVERED, FLAT)

# 决策(动作)
HOLD = "HOLD"
TO_FLAT = "TO_FLAT"
TO_LEVER = "TO_LEVER"


def _positive(x: Optional[float]) -> bool:
    return x is not None and isinstance(x, (int, float)) and math.isfinite(x) and x > 0.0


def decide(
    state: str,
    prev_close: Optional[float],
    close: Optional[float],
    daily_ema21: Optional[float],
    *,
    flat_entry: Optional[float],
    flat_low: Optional[float],
    lev_entry: Optional[float],
    tp: float,
    sl: float,
    naked_stop: float,
    prev_daily_ema21: Optional[float] = None,
) -> str:
    """V-D 转移决策。返回 HOLD / TO_FLAT / TO_LEVER。

    参数:
      state        当前态(LEVERED / FLAT)
      prev_close   上一根 base K 收盘价(下穿判据需要)
      close        当前根 base K 收盘价
      daily_ema21  当前 base K 对齐的日线 EMA21(已 ffill;None=尚未预热/数据缺失 → fail-closed)
      prev_daily_ema21 上一根 base K 对齐的日线 EMA21;缺省时兼容旧调用,用 daily_ema21
      flat_entry   进 FLAT 的清仓成交价(TP 基准)
      flat_low     FLAT 期最低收盘(SL 基准,跟踪式)
      lev_entry    进 LEVERED 的成交价(naked_stop 基准 = B 锚)
      tp/sl/naked_stop  止盈/反转/续跌阈值(真值以 config 为准)
    """
    prev_ema = prev_daily_ema21 if prev_daily_ema21 is not None else daily_ema21

    # fail-closed:当前日线 EMA21 或当前价格缺失 → 不动作
    if not _positive(daily_ema21) or not _positive(close):
        return HOLD

    if state == LEVERED:
        if not _positive(prev_ema) or not _positive(prev_close):
            return HOLD
        cross_dn = prev_close >= prev_ema and close < daily_ema21
        stop_dn = _positive(lev_entry) and close <= lev_entry * (1.0 - naked_stop)
        return TO_FLAT if (cross_dn or stop_dn) else HOLD

    if state == FLAT:
        tp_hit = _positive(flat_entry) and close <= flat_entry * (1.0 - tp)
        sl_hit = _positive(flat_low) and close >= flat_low * (1.0 + sl)
        return TO_LEVER if (tp_hit or sl_hit) else HOLD

    raise ValueError(f"unknown state: {state!r}")
