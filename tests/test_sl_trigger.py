"""盘中实时 naked_stop:reduce-only SL 触发单生命周期单测(直测 _reconcile_sl_trigger)。

直接驱动 reconcile,避免为每个分支去拼整条 run_once 的 K线/EMA/store 场景。
覆盖:补挂/匹配采纳/孤儿清理/size 漂移重挂/FLAT 撤单/触发成交吸收/拒单兜底/碎单跳过/动作后重读。
"""
from types import SimpleNamespace

import bot.state_engine as se
from exchange.hl_account import HyperliquidAccountClient
from bot.state_store import FsmState


CREDS = SimpleNamespace(secret_key="0x" + "1" * 64, account_address="0x" + "2" * 40)
BASE_URL = "https://api.hyperliquid.xyz"
P = {"naked_stop": 0.05, "dust_notional_usd": 1.0}


def _trigger(oid, px, sz):
    return {"oid": oid, "trigger_px": float(px), "sz": float(sz),
            "is_buy": False, "reduce_only": True, "order_type": "Stop Market", "cloid": None}


def test_open_sl_triggers_filters_out_take_profit_triggers():
    acct = HyperliquidAccountClient(info=None, account_address="0x0")
    rows = acct.open_sl_triggers("BTC", orders=[
        {"coin": "BTC", "oid": 1, "isTrigger": True, "orderType": "Stop Market",
         "reduceOnly": True, "side": "A", "triggerPx": "95000", "sz": "0.01"},
        {"coin": "BTC", "oid": 2, "isTrigger": True, "orderType": "Take Profit Market",
         "reduceOnly": True, "side": "A", "triggerPx": "110000", "sz": "0.01"},
        {"coin": "BTC", "oid": 3, "isTrigger": True, "orderType": "Trigger Market",
         "tpsl": "tp", "reduceOnly": True, "side": "A", "triggerPx": "111000", "sz": "0.01"},
        {"coin": "BTC", "oid": 4, "isTrigger": True, "orderType": "Trigger Market",
         "tpsl": "sl", "reduceOnly": True, "side": "A", "triggerPx": "94000", "sz": "0.01"},
    ])

    assert [r["oid"] for r in rows] == [1, 4]


class _FakeInfo:
    def meta(self):
        return {"universe": [{"name": "BTC", "szDecimals": 5, "maxLeverage": 50}]}


class _FakeAccount:
    def __init__(self, triggers, positions):
        self._triggers = list(triggers)
        self._positions = list(positions)

    def open_sl_triggers(self, symbol):
        return list(self._triggers)

    def user_state(self):
        return {}

    def positions(self, state=None):
        return list(self._positions)


def _patch_exchange(monkeypatch, *, reject_place=False):
    rec = SimpleNamespace(ops=[], placed=[], cancelled=[])

    class FakeExchange:
        def __init__(self, creds, base_url, *a, **k):
            pass

        def place_trigger(self, symbol, is_buy, sz, trigger_px, tpsl, reduce_only=True):
            if reject_place:
                raise RuntimeError("HL rejected place")
            row = dict(symbol=symbol, is_buy=is_buy, sz=sz, trigger_px=trigger_px,
                       tpsl=tpsl, reduce_only=reduce_only)
            rec.placed.append(row)
            rec.ops.append(("place", row))
            return {"orderId": 9001, "resting": True}

        def cancel(self, symbol, oid):
            rec.cancelled.append(int(oid))
            rec.ops.append(("cancel", int(oid)))
            return {}

    import exchange.hl_exchange as hx
    monkeypatch.setattr(hx, "HyperliquidExchangeClient", FakeExchange)
    return rec


def _reconcile(account, *, action="HOLD", reb=False, actual_state="LEVERED",
               pos_qty=0.003, price=100000.0, fs=None, warnings=None):
    fs = fs if fs is not None else FsmState(state=actual_state, lev_entry=100000.0)
    warnings = warnings if warnings is not None else []
    res = se._reconcile_sl_trigger(
        account, CREDS, BASE_URL, _FakeInfo(), fs, P,
        action=action, reb_executed=reb, actual_state=actual_state,
        pos_qty=pos_qty, cur_notional=pos_qty * price, price=price,
        dust=P["dust_notional_usd"], warnings=warnings,
    )
    return res, fs, warnings


def test_levered_no_trigger_places_reduce_only_sl(monkeypatch):
    rec = _patch_exchange(monkeypatch)
    acct = _FakeAccount(triggers=[], positions=[{"symbol": "BTC", "direction": "LONG",
                                                 "notional_usdt": 300.0, "quantity": 0.003}])
    res, fs, _ = _reconcile(acct)
    assert len(rec.placed) == 1
    pl = rec.placed[0]
    assert pl["is_buy"] is False and pl["reduce_only"] is True and pl["tpsl"] == "sl"
    assert pl["trigger_px"] == 95000.0           # lev_entry 100000 × 0.95,SELL floor 到 tick=1
    assert abs(pl["sz"] - 0.003) < 1e-9
    assert res["present"] is True and fs.sl_oid == 9001
    assert fs.sl_trigger == 95000.0 and abs(fs.sl_size - 0.003) < 1e-9


def test_levered_matching_trigger_adopts_no_replace(monkeypatch):
    rec = _patch_exchange(monkeypatch)
    acct = _FakeAccount(triggers=[_trigger(555, 95000.0, 0.003)],
                        positions=[{"symbol": "BTC", "direction": "LONG", "quantity": 0.003}])
    res, fs, _ = _reconcile(acct)
    assert rec.placed == [] and rec.cancelled == []
    assert res["present"] is True and fs.sl_oid == 555


def test_levered_keeps_match_cancels_orphans(monkeypatch):
    rec = _patch_exchange(monkeypatch)
    acct = _FakeAccount(triggers=[_trigger(555, 95000.0, 0.003), _trigger(777, 90000.0, 0.003)],
                        positions=[{"symbol": "BTC", "direction": "LONG", "quantity": 0.003}])
    res, fs, _ = _reconcile(acct)
    assert rec.placed == [] and rec.cancelled == [777]
    assert fs.sl_oid == 555


def test_size_drift_replaces_new_before_old(monkeypatch):
    rec = _patch_exchange(monkeypatch)
    # 仓位 0.003 但挂单只 0.002(再平衡加仓后陈旧)→ 重挂
    acct = _FakeAccount(triggers=[_trigger(555, 95000.0, 0.002)],
                        positions=[{"symbol": "BTC", "direction": "LONG",
                                    "notional_usdt": 300.0, "quantity": 0.003}])
    res, fs, _ = _reconcile(acct, action="HOLD", reb=True, pos_qty=0.003)
    assert len(rec.placed) == 1 and abs(rec.placed[0]["sz"] - 0.003) < 1e-9
    assert rec.cancelled == [555]
    assert rec.ops[0][0] == "place" and rec.ops[1][0] == "cancel"  # 先挂新后撤旧
    assert fs.sl_oid == 9001


def test_flat_cancels_orphan_and_clears_anchor(monkeypatch):
    rec = _patch_exchange(monkeypatch)
    fs = FsmState(state="FLAT", lev_entry=100000.0, sl_oid=555, sl_trigger=95000.0, sl_size=0.003)
    acct = _FakeAccount(triggers=[_trigger(555, 95000.0, 0.003)], positions=[])
    res, fs, _ = _reconcile(acct, actual_state="FLAT", fs=fs)
    assert rec.cancelled == [555] and rec.placed == []
    assert fs.sl_oid is None and fs.sl_trigger is None and fs.sl_size is None
    assert res["present"] is None


def test_fired_trigger_absorbed_no_cancel(monkeypatch):
    rec = _patch_exchange(monkeypatch)
    # SL 盘中成交 → 持仓 FLAT、挂单已消失,但 store 仍记 oid → 只清锚,不撤单
    fs = FsmState(state="FLAT", lev_entry=100000.0, sl_oid=555, sl_trigger=95000.0, sl_size=0.003)
    acct = _FakeAccount(triggers=[], positions=[])
    res, fs, _ = _reconcile(acct, actual_state="FLAT", fs=fs)
    assert rec.cancelled == [] and rec.placed == []
    assert fs.sl_oid is None


def test_place_reject_fails_open_with_warning(monkeypatch):
    rec = _patch_exchange(monkeypatch, reject_place=True)
    acct = _FakeAccount(triggers=[], positions=[{"symbol": "BTC", "direction": "LONG", "quantity": 0.003}])
    res, fs, warnings = _reconcile(acct)
    assert rec.placed == []
    assert res["present"] is False and fs.sl_oid is None
    assert any("补挂失败" in w for w in warnings)


def test_sub_min_notional_skips_place(monkeypatch):
    rec = _patch_exchange(monkeypatch)
    acct = _FakeAccount(triggers=[], positions=[{"symbol": "BTC", "direction": "LONG", "quantity": 0.00001}])
    res, fs, warnings = _reconcile(acct, pos_qty=0.00001)  # 名义 $1 < $10
    assert rec.placed == []
    assert res["present"] is False
    assert any("碎单" in w for w in warnings)


def test_action_reread_detects_flat_and_cancels(monkeypatch):
    rec = _patch_exchange(monkeypatch)
    # 起始派生 LEVERED,但本 tick TO_FLAT 平了仓 → 动作后重读得 FLAT → 撤孤儿
    fs = FsmState(state="FLAT", lev_entry=100000.0, sl_oid=555)
    acct = _FakeAccount(triggers=[_trigger(555, 95000.0, 0.003)], positions=[])
    res, fs, _ = _reconcile(acct, action="TO_FLAT", reb=False, actual_state="LEVERED", fs=fs)
    assert rec.cancelled == [555] and rec.placed == []
    assert fs.sl_oid is None
