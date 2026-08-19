"""V-D 状态机决策单测 — 镜像 binance-backtest btc_dual_bucket.py simulate_lev_leg 的 VD 判据。

回测判据(行 168-196):
  LEVERED: cross_dn=(c[i-1]≥ema[i-1] ∧ c[i]<ema[i]) 或 stop_dn=(c[i]≤lev_entry·(1−ns)) → TO_FLAT
  FLAT:    tp_hit=(c[i]≤flat_entry·(1−tp)) 或 sl_hit=(c[i]≥flat_low·(1+sl)) → TO_LEVER
"""
import pytest

from strategy.state_machine import decide, LEVERED, FLAT, HOLD, TO_FLAT, TO_LEVER
from bot.state_engine import _cold_start_action

PARAMS = dict(tp=0.04, sl=0.03, naked_stop=0.05)


# ── LEVERED 态 ──
def test_levered_cross_down_to_flat():
    # 上一根在均线上(100≥100),这一根掉破(99<100)= 下穿 → TO_FLAT
    assert decide(LEVERED, 100.0, 99.0, 100.0, flat_entry=None, flat_low=None,
                  lev_entry=100.0, **PARAMS) == TO_FLAT


def test_levered_cross_down_uses_prev_and_current_daily_ema():
    # 日界附近 ema[i-1] 与 ema[i] 可不同;应按回测 c[i-1]≥ema[i-1] 且 c[i]<ema[i]。
    assert decide(LEVERED, 105.0, 104.0, 110.0, flat_entry=None, flat_low=None,
                  lev_entry=100.0, prev_daily_ema21=100.0, **PARAMS) == TO_FLAT


def test_levered_no_cross_when_already_below():
    # 上一根已在下方(98<100)、这一根仍在下方 → 不是穿越瞬间 → HOLD(且未触续跌)
    assert decide(LEVERED, 98.0, 97.5, 100.0, flat_entry=None, flat_low=None,
                  lev_entry=100.0, **PARAMS) == HOLD


def test_levered_naked_stop_to_flat():
    # 未下穿(都在均线上),但自进场价 100 跌 5% 到 95 → 续跌兜底 → TO_FLAT
    assert decide(LEVERED, 101.0, 95.0, 90.0, flat_entry=None, flat_low=None,
                  lev_entry=100.0, **PARAMS) == TO_FLAT


def test_levered_hold_above_ema_no_stop():
    assert decide(LEVERED, 101.0, 102.0, 100.0, flat_entry=None, flat_low=None,
                  lev_entry=100.0, **PARAMS) == HOLD


def test_levered_stop_just_not_hit():
    # 95.01 > 100·0.95=95.0 → 未触续跌;在均线上无下穿 → HOLD
    assert decide(LEVERED, 101.0, 95.01, 90.0, flat_entry=None, flat_low=None,
                  lev_entry=100.0, **PARAMS) == HOLD


# ── FLAT 态 ──
def test_flat_tp_hit_to_lever():
    # 自清仓价 100 跌 4% → 96 低位回补 → TO_LEVER
    assert decide(FLAT, 97.0, 96.0, 200.0, flat_entry=100.0, flat_low=96.0,
                  lev_entry=None, **PARAMS) == TO_LEVER


def test_flat_sl_hit_to_lever():
    # 自最低 90 反弹 3% → 92.7 反转确认(清仓价 93 → TP 线 89.28 未触,纯 SL)→ TO_LEVER
    assert decide(FLAT, 92.0, 92.7, 200.0, flat_entry=93.0, flat_low=90.0,
                  lev_entry=None, **PARAMS) == TO_LEVER


def test_flat_hold_between():
    # 清仓价 100、已跌到最低 97(未满 TP 线 96)、现价贴最低 97(未反弹满 SL 线 97·1.03=99.91)→ HOLD
    assert decide(FLAT, 98.0, 97.0, 200.0, flat_entry=100.0, flat_low=97.0,
                  lev_entry=None, **PARAMS) == HOLD


def test_flat_tp_boundary_inclusive():
    # 恰等于 TP 线(96.0 ≤ 96.0)→ 触发(与回测 ≤ 一致)
    assert decide(FLAT, 97.0, 96.0, 200.0, flat_entry=100.0, flat_low=99.0,
                  lev_entry=None, **PARAMS) == TO_LEVER


# ── fail-closed ──
@pytest.mark.parametrize("state,kwargs", [
    (LEVERED, dict(flat_entry=None, flat_low=None, lev_entry=100.0)),
    (FLAT, dict(flat_entry=100.0, flat_low=90.0, lev_entry=None)),
])
def test_none_ema_fail_closed(state, kwargs):
    assert decide(state, 100.0, 95.0, None, **kwargs, **PARAMS) == HOLD


def test_nan_price_fail_closed():
    nan = float("nan")
    assert decide(LEVERED, nan, 95.0, 100.0, flat_entry=None, flat_low=None,
                  lev_entry=100.0, **PARAMS) == HOLD


def test_unknown_state_raises():
    with pytest.raises(ValueError):
        decide("BOGUS", 100.0, 99.0, 100.0, flat_entry=None, flat_low=None,
               lev_entry=100.0, **PARAMS)


def test_tp_and_sl_both_hit_still_lever():
    # 两出口同时满足(动作相同)→ TO_LEVER
    assert decide(FLAT, 96.0, 96.0, 200.0, flat_entry=100.0, flat_low=93.0,
                  lev_entry=None, **PARAMS) == TO_LEVER


# ── 冷启动策略(无 store + 无持仓)──
def test_cold_start_ema_conditional_enters_only_above_ema():
    assert _cold_start_action("ema_conditional", FLAT, True, 101.0, 100.0) == TO_LEVER
    assert _cold_start_action("ema_conditional", FLAT, True, 99.0, 100.0) is None


def test_cold_start_requires_missing_store_and_flat():
    assert _cold_start_action("ema_conditional", FLAT, False, 101.0, 100.0) is None
    assert _cold_start_action("ema_conditional", LEVERED, True, 101.0, 100.0) is None


def test_cold_start_ema_conditional_fail_closed_without_ema():
    assert _cold_start_action("ema_conditional", FLAT, True, 101.0, None) is None


def test_cold_start_always_levered_ignores_ema_gate():
    assert _cold_start_action("always_levered", FLAT, True, 101.0, None) == TO_LEVER


# ── _execute 短路守卫:HOLD 且无 reb_plan 不构造下单 client、不发网络请求 ──
from bot.state_engine import _execute
from bot.state_store import FsmState


class _Boom:
    """任何属性访问/调用都炸 — 用来证明守卫触发时根本没碰它(没走网络路径)。"""
    def __getattr__(self, name):
        raise AssertionError(f"守卫失效:不应访问 {name}(无动作 tick 却构造了下单 client/发网络请求)")

    def __call__(self, *a, **k):
        raise AssertionError("守卫失效:不应调用下单路径")


def test_execute_hold_no_rebalance_short_circuits_no_network():
    # action=HOLD 且 reb_plan=None → 必须直接返回"无动作",绝不构造 client/发网络。
    # 传入会爆炸的哨兵当 info/creds/base_url/account:守卫生效则它们永不被触碰。
    out = _execute(_Boom(), _Boom(), _Boom(), _Boom(), HOLD, None, FsmState(),
                   {"leverage": 2.0}, equity=100.0, price=64000.0, close=64000.0,
                   warnings=[])
    assert out == "无动作"


# (L-06)原「fail-closed 字符串匹配守卫」已按审计移除;
# 权益异常的拦截改为 run_once 调用点的显式分支,见 test_state_engine.py::
# test_equity_nonpositive_blocks_execution_explicitly。


def test_market_close_zero_fill_raises():
    """L-01a:market_close IOC 零成交(resting/无量)必须抛错,与 market_open 对称。"""
    import pytest
    from exchange.hl_exchange import HyperliquidExchangeClient, HlOrderError

    client = HyperliquidExchangeClient.__new__(HyperliquidExchangeClient)

    class _FakeSdk:
        def market_close(self, *a, **k):
            return {"status": "ok", "response": {"type": "order",
                    "data": {"statuses": [{"resting": {"oid": 7}}]}}}

    client.exchange = _FakeSdk()
    with pytest.raises(HlOrderError, match="did not fill"):
        client.market_close("BTC")
