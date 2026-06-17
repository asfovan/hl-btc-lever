"""日线 EMA21 + 强平口径单测。"""
import pytest

from strategy.ema import daily_ema21
from bot import risk_guard


def _kl(close):
    # HL 数组形状行:[open_ms, o, h, l, c, ...];只有 close(idx4)被消费
    return [0, close, close, close, close, 0]


def test_daily_ema21_drops_forming():
    # 25 根已收盘(全 100)+ 1 根 forming(乱价 999)→ EMA21 应=100(forming 被剔除)
    kl = [_kl(100.0) for _ in range(25)] + [_kl(999.0)]
    val = daily_ema21(kl, period=21)
    assert val == pytest.approx(100.0)


def test_daily_ema21_warmup_insufficient():
    # 已收盘根数 < period → None(fail-closed)
    kl = [_kl(100.0) for _ in range(10)] + [_kl(100.0)]  # 10 已收盘
    assert daily_ema21(kl, period=21) is None


def test_daily_ema21_tracks_trend():
    # 升势:EMA 应落在区间内且 >0
    kl = [_kl(float(100 + i)) for i in range(40)] + [_kl(999.0)]
    val = daily_ema21(kl, period=21)
    assert val is not None and 100.0 < val < 139.0


# ── 强平口径(P0 gate-1)──
def test_liq_drop_2x_real_mmr():
    # 2.0x / mmr 1.25%(HL Tier1)→ −49.37%
    assert risk_guard.liquidation_drop_pct(2.0, 0.0125) == pytest.approx(-0.49367, abs=1e-4)


def test_liq_drop_2x_backtest_mmr():
    # 2.0x / mmr 0.5%(回测口径)→ −49.75%
    assert risk_guard.liquidation_drop_pct(2.0, 0.005) == pytest.approx(-0.49749, abs=1e-4)


def test_distance_to_liq():
    assert risk_guard.distance_to_liq_pct(100.0, 50.0) == pytest.approx(0.5)
    assert risk_guard.distance_to_liq_pct(100.0, 0.0) is None    # 无仓
    assert risk_guard.distance_to_liq_pct(0.0, 50.0) is None


def test_margin_ratio():
    # MR = mmr·notional/equity;名义 200、权益 100、mmr 1.25% → 0.025
    assert risk_guard.margin_ratio(200.0, 100.0, 0.0125) == pytest.approx(0.025)
    assert risk_guard.margin_ratio(200.0, 0.0, 0.0125) is None


def test_liq_alert_fires_when_close():
    # 距强平 10% < 15% 阈 → 告警
    assert risk_guard.liq_alert(100.0, 90.0, warn_distance_pct=0.15) is not None
    # 距强平 50% > 15% → 无告警
    assert risk_guard.liq_alert(100.0, 50.0, warn_distance_pct=0.15) is None
