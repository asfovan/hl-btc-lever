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


# ── U 本位真 NAV(统一账户 perp_av + free spot,坑#4 杠杆记账命门) ──
from exchange.hl_account import HyperliquidAccountClient


def _acct():
    return HyperliquidAccountClient(info=None, account_address="0xtest")


def _spot(total, hold):
    return {"balances": [{"coin": "USDC", "total": str(total), "hold": str(hold)}]}


def test_equity_nav_partial_deployment_not_halved():
    # 半仓:perp accountValue(49.84)漏掉未质押 free spot → 必须补回,真 NAV≈99.4(非腰斩 49.84)
    st = {"marginSummary": {"accountValue": "49.84281"}}
    spot = _spot(99.443043, 49.88871)  # free = 49.55433
    nav = _acct().equity_nav(st, spot)
    assert nav == pytest.approx(49.84281 + 49.55433, abs=1e-5)
    assert nav > 99.0  # 关键:不是 balances() 会给的腰斩 49.84


def test_equity_nav_flat_all_free_spot():
    # FLAT:无 perp 仓 → perp_av=0,NAV 全来自 free spot
    st = {"marginSummary": {"accountValue": "0.0"}}
    assert _acct().equity_nav(st, _spot(99.80, 0.0)) == pytest.approx(99.80)


def test_equity_nav_full_deployment_free_zero():
    # 满仓 2x:全质押 → free≈0,NAV=perp_av(与 balances 口径一致,无重复计)
    st = {"marginSummary": {"accountValue": "99.6359"}}
    assert _acct().equity_nav(st, _spot(99.6359, 99.6359)) == pytest.approx(99.6359)


def test_equity_nav_pure_perp_no_spot():
    # 纯永续账户(非统一):无 spot USDC → 退化为 perp accountValue,不破坏蓝本口径
    st = {"marginSummary": {"accountValue": "150.0"}}
    assert _acct().equity_nav(st, {"balances": []}) == pytest.approx(150.0)
