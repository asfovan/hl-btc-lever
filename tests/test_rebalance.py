"""恒定杠杆再平衡纯逻辑单测 — 镜像回测 LEVERED 态再平衡(Ntar=L·E)。"""
import pytest

from strategy.rebalance import period_key, needs_rebalance, rebalance_order


def test_period_key_hourly():
    assert period_key(3600_000, 3600) == 1
    assert period_key(3599_999, 3600) == 0
    assert period_key(7200_000, 3600) == 2


def test_needs_rebalance_boundary():
    assert needs_rebalance(7200_000, 0, 3600) is True     # key 0→2 跨边界
    assert needs_rebalance(3600_500, 1, 3600) is False    # 同 key=1
    assert needs_rebalance(3600_000, None, 3600) is False  # 冷启动等下一边界


def test_rebalance_buy_when_underexposed():
    # 权益 100、现名义 150(杠杆 1.5x)、目标 2x=200 → 买入 50U
    out = rebalance_order(150.0, 100.0, 50.0, leverage=2.0)
    assert out is not None
    side, sz, delta = out
    assert side == "buy"
    assert delta == pytest.approx(50.0)
    assert sz == pytest.approx(1.0)  # 50U / 50价


def test_rebalance_sell_when_overexposed():
    # 现名义 260(2.6x)、目标 2x=200 → 卖出 60U
    side, sz, delta = rebalance_order(260.0, 100.0, 50.0, leverage=2.0)
    assert side == "sell"
    assert delta == pytest.approx(-60.0)
    assert sz == pytest.approx(1.2)


def test_rebalance_initial_open_from_zero():
    # 现名义 0(无仓)、权益 100 → 开满 2x=200U
    side, sz, delta = rebalance_order(0.0, 100.0, 50.0, leverage=2.0)
    assert side == "buy"
    assert delta == pytest.approx(200.0)
    assert sz == pytest.approx(4.0)


def test_band_suppresses_small_drift():
    # 杠杆 2.05x 在 band=0.1 内 [1.9,2.1] → 不调
    assert rebalance_order(205.0, 100.0, 50.0, leverage=2.0, band=0.1) is None
    # 杠杆 2.2x 超出 band → 调
    assert rebalance_order(220.0, 100.0, 50.0, leverage=2.0, band=0.1) is not None


def test_min_change_suppresses_tiny():
    # 目标 200、现 199 → delta 1U < min_change 5U → 不调
    assert rebalance_order(199.0, 100.0, 50.0, leverage=2.0, min_change_usd=5.0) is None


def test_zero_equity_no_action():
    assert rebalance_order(0.0, 0.0, 50.0, leverage=2.0) is None
