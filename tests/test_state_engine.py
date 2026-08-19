import json
from types import SimpleNamespace

import bot.state_engine as se


DAY_MS = 24 * 60 * 60 * 1000
M15_MS = 15 * 60 * 1000


def _row(open_ms, close):
    return [open_ms, close, close, close, close, 0]


def _base_rows():
    start = 25 * DAY_MS
    return [
        _row(start, 100.0),
        _row(start + M15_MS, 101.0),
        _row(start + 2 * M15_MS, 102.0),  # forming,引擎会剔除
    ]


def _daily_rows(days=26):
    rows = [_row(i * DAY_MS, 100.0) for i in range(days)]
    rows.append(_row(days * DAY_MS, 999.0))  # forming,EMA 应剔除
    return rows


def _write_config(tmp_path, *, execution_target="mainnet", cold_start="always_levered"):
    store_path = tmp_path / "fsm_state.json"
    cfg_path = tmp_path / "config.yaml"
    cfg_path.write_text(
        f"""
strategy:
  leverage: 2.0
  tp: 0.04
  sl: 0.03
  naked_stop: 0.05
  rebalance_seconds: 3600
  rebalance_band: 0.0
  rebalance_min_change_usd: 0.0
  ema_interval: "1d"
  ema_period: 21
  base_interval: "15m"
  mmr: 0.0125
  liq_warn_distance_pct: 0.15
  klines_base_limit: 100
  klines_ema_limit: 60
  dust_notional_usd: 1.0
  cold_start: {cold_start}
execution:
  execution_target: {execution_target}
  mainnet_env: unused.env
  state_store: "{store_path}"
hyperliquid:
  base_url: "https://api.hyperliquid.xyz"
  timeout_seconds: 1
  use_proxy: false
scan:
  kline_cache:
    dir: "{tmp_path / 'cache'}"
""",
        encoding="utf-8",
    )
    return cfg_path, store_path


def _patch_engine(monkeypatch, *, positions, equity=100.0, daily_rows=None,
                  open_triggers=None, fills=None):
    class FakeInfo:
        def __init__(self, *args, **kwargs):
            pass

        def klines_cached(self, symbol, interval, limit, cache_dir):
            if interval == "15m":
                return _base_rows()
            if interval == "1d":
                return daily_rows if daily_rows is not None else _daily_rows()
            raise AssertionError(f"unexpected interval {interval!r}")

        def all_mids(self):
            return {"BTC": "101"}

        def meta(self):
            return {"universe": [{"name": "BTC", "szDecimals": 5, "maxLeverage": 50}]}

    class FakeAccount:
        def __init__(self, info, account_address):
            pass

        def user_state(self):
            return {}

        def positions(self, state):
            return positions

        def equity_nav(self, state):
            return equity

        def open_sl_triggers(self, symbol):
            return list(open_triggers or [])

        def user_fills_by_time(self, start_ms, end_ms=None):
            return list(fills or [])

    monkeypatch.setattr(se, "HyperliquidInfoClient", FakeInfo)
    monkeypatch.setattr(se, "HyperliquidAccountClient", FakeAccount)
    monkeypatch.setattr(
        se,
        "load_mainnet_credentials",
        lambda path: SimpleNamespace(secret_key="0x" + "1" * 64, account_address="0x" + "2" * 40),
    )


def _patch_exchange(monkeypatch):
    rec = SimpleNamespace(placed=[], cancelled=[])

    class FakeExchange:
        def __init__(self, creds, base_url, *args, **kwargs):
            pass

        def place_trigger(self, symbol, is_buy, sz, trigger_px, tpsl, reduce_only=True):
            rec.placed.append({
                "symbol": symbol,
                "is_buy": is_buy,
                "sz": sz,
                "trigger_px": trigger_px,
                "tpsl": tpsl,
                "reduce_only": reduce_only,
            })
            return {"orderId": 9001, "resting": True}

        def cancel(self, symbol, oid):
            rec.cancelled.append(int(oid))
            return {}

    import exchange.hl_exchange as hx
    monkeypatch.setattr(hx, "HyperliquidExchangeClient", FakeExchange)
    return rec


def test_report_only_does_not_persist_cold_start_state(tmp_path, monkeypatch):
    cfg_path, store_path = _write_config(tmp_path, execution_target="mainnet", cold_start="always_levered")
    _patch_engine(monkeypatch, positions=[])

    out = se.run_once(str(cfg_path), execute=False)

    assert "将执行 TO_LEVER" in out
    assert not store_path.exists()


def test_missing_ema_does_not_advance_rebalance_key(tmp_path, monkeypatch):
    cfg_path, store_path = _write_config(tmp_path, execution_target="mainnet")
    initial = {
        "state": "LEVERED",
        "lev_entry": 100.0,
        "flat_entry": None,
        "flat_low": None,
        "last_reb_key": 0,
        "updated_ms": None,
    }
    store_path.write_text(json.dumps(initial, ensure_ascii=False), encoding="utf-8")
    _patch_engine(
        monkeypatch,
        positions=[{
            "symbol": "BTC",
            "direction": "LONG",
            "notional_usdt": 200.0,
            "liquidation_price": 50.0,
            "entry_price": 100.0,
        }],
        daily_rows=_daily_rows(days=5),
    )

    out = se.run_once(str(cfg_path), execute=True)

    assert "未预热或缺失" in out
    assert json.loads(store_path.read_text(encoding="utf-8")) == initial


def test_missing_ema_still_maintains_sl_trigger(tmp_path, monkeypatch):
    cfg_path, store_path = _write_config(tmp_path, execution_target="mainnet")
    initial = {
        "state": "LEVERED",
        "lev_entry": 100.0,
        "flat_entry": None,
        "flat_low": None,
        "last_reb_key": 0,
        "updated_ms": None,
    }
    store_path.write_text(json.dumps(initial, ensure_ascii=False), encoding="utf-8")
    rec = _patch_exchange(monkeypatch)
    _patch_engine(
        monkeypatch,
        positions=[{
            "symbol": "BTC",
            "direction": "LONG",
            "notional_usdt": 200.0,
            "quantity": 2.0,
            "liquidation_price": 50.0,
            "entry_price": 100.0,
        }],
        daily_rows=_daily_rows(days=5),
        open_triggers=[],
    )

    out = se.run_once(str(cfg_path), execute=True)
    saved = json.loads(store_path.read_text(encoding="utf-8"))

    assert "未预热或缺失" in out
    assert len(rec.placed) == 1
    assert rec.placed[0]["trigger_px"] == 95.0
    assert rec.placed[0]["tpsl"] == "sl"
    assert saved["last_reb_key"] == 0
    assert saved["sl_oid"] == 9001
    assert saved["sl_trigger"] == 95.0


def test_sl_trigger_fill_price_becomes_flat_entry(tmp_path, monkeypatch):
    cfg_path, store_path = _write_config(tmp_path, execution_target="mainnet")
    initial = {
        "state": "LEVERED",
        "lev_entry": 100.0,
        "flat_entry": None,
        "flat_low": None,
        "last_reb_key": 0,
        "updated_ms": 123_000,
        "sl_oid": 555,
        "sl_trigger": 95.0,
        "sl_size": 2.0,
    }
    store_path.write_text(json.dumps(initial, ensure_ascii=False), encoding="utf-8")
    _patch_engine(
        monkeypatch,
        positions=[],
        open_triggers=[],
        fills=[
            {"coin": "BTC", "oid": 555, "px": "99.0", "sz": "1.2", "side": "A"},
            {"coin": "BTC", "oid": 555, "px": "98.5", "sz": "0.8", "side": "A"},
        ],
    )

    out = se.run_once(str(cfg_path), execute=True)
    saved = json.loads(store_path.read_text(encoding="utf-8"))

    assert "SL挂单" not in out  # FLAT 卡片不再展示 LEVERED 的 SL 状态
    assert abs(saved["flat_entry"] - 98.8) < 1e-9
    assert abs(saved["flat_low"] - 98.8) < 1e-9
    assert saved["sl_oid"] is None
    assert saved["sl_trigger"] is None
    assert saved["sl_size"] is None


def test_report_only_levered_shows_sl_intent_no_place_no_persist(tmp_path, monkeypatch):
    cfg_path, store_path = _write_config(tmp_path, execution_target="mainnet")
    initial = {"state": "LEVERED", "lev_entry": 100.0, "flat_entry": None, "flat_low": None,
               "last_reb_key": 0, "updated_ms": None}
    store_path.write_text(json.dumps(initial, ensure_ascii=False), encoding="utf-8")
    _patch_engine(
        monkeypatch,
        positions=[{"symbol": "BTC", "direction": "LONG", "notional_usdt": 200.0,
                    "quantity": 2.0, "liquidation_price": 50.0, "entry_price": 100.0}],
    )

    out = se.run_once(str(cfg_path), execute=False)  # report_only

    assert "将挂 reduce-only SL @95" in out          # 续跌 5% → 100×0.95
    assert "report_only 将挂" in out                  # 卡片 SL 状态行
    # report_only 不持久化(store 不变)
    assert json.loads(store_path.read_text(encoding="utf-8")) == initial


def test_short_position_fail_closed_and_does_not_persist_state(tmp_path, monkeypatch):
    cfg_path, store_path = _write_config(tmp_path, execution_target="mainnet")
    _patch_engine(
        monkeypatch,
        positions=[{
            "symbol": "BTC",
            "direction": "SHORT",
            "notional_usdt": 200.0,
            "liquidation_price": 150.0,
            "entry_price": 100.0,
        }],
    )

    out = se.run_once(str(cfg_path), execute=True)

    assert "非多头持仓" in out
    assert "fail-closed" in out
    assert "TO_LEVER" not in out
    assert not store_path.exists()


# ======================================================================
# 审计修复(2026-08-18):L-01 撤退成交校验 / L-06 权益显式闸
# ======================================================================

def _patch_engine_custom(monkeypatch, *, positions, equity=200.0, base_closes=(101.0, 99.0),
                         close_behavior="partial"):
    """可注入 base 收盘价与 market_close 行为的假件(L-01 场景)。

    close_behavior: "partial"=平后仍留残仓 / "full"=平净 / "raise"=零成交抛错。
    返回 rec(记录 market 单与 SL 单)。
    """
    from exchange.hl_exchange import HlOrderError

    pos_box = {"rows": [dict(r) for r in positions]}
    rec = SimpleNamespace(market_calls=[], placed=[], cancelled=[])

    start = 25 * DAY_MS
    prev_c, cur_c = base_closes
    base_rows = [_row(start, prev_c), _row(start + M15_MS, cur_c),
                 _row(start + 2 * M15_MS, cur_c)]  # 末根 forming 被剔

    class FakeInfo:
        def __init__(self, *a, **k):
            pass

        def klines_cached(self, symbol, interval, limit, cache_dir):
            return base_rows if interval == "15m" else _daily_rows()

        def all_mids(self):
            return {"BTC": str(cur_c)}

        def meta(self):
            return {"universe": [{"name": "BTC", "szDecimals": 5, "maxLeverage": 50}]}

    class FakeAccount:
        def __init__(self, info, account_address):
            pass

        def user_state(self):
            return {}

        def positions(self, state):
            return [dict(r) for r in pos_box["rows"]]

        def equity_nav(self, state):
            return equity

        def open_sl_triggers(self, symbol):
            return []

        def user_fills_by_time(self, start_ms, end_ms=None):
            return []

    class FakeExchange:
        def __init__(self, creds, base_url, *a, **k):
            pass

        def market_close(self, symbol, sz=None, slippage=0.01):
            rec.market_calls.append(("close", sz))
            if close_behavior == "raise":
                raise HlOrderError("market_close did not fill: {...}")
            if close_behavior == "partial":
                pos_box["rows"] = [dict(r, notional_usdt=50.0, quantity=0.5)
                                   for r in pos_box["rows"]]
                return {"orderId": 1, "executedQty": 1.5, "avgPrice": cur_c, "resting": False}
            pos_box["rows"] = []
            return {"orderId": 1, "executedQty": 2.0, "avgPrice": cur_c, "resting": False}

        def market_open(self, symbol, is_buy, sz, slippage=0.01):
            rec.market_calls.append(("open", sz))
            return {"orderId": 2, "executedQty": sz, "avgPrice": cur_c, "resting": False}

        def update_leverage(self, symbol, leverage, is_cross=True):
            return {"status": "ok"}

        def place_trigger(self, symbol, is_buy, sz, trigger_px, tpsl, reduce_only=True):
            rec.placed.append(trigger_px)
            return {"orderId": 9001, "resting": True}

        def cancel(self, symbol, oid):
            rec.cancelled.append(int(oid))
            return {}

    monkeypatch.setattr(se, "HyperliquidInfoClient", FakeInfo)
    monkeypatch.setattr(se, "HyperliquidAccountClient", FakeAccount)
    monkeypatch.setattr(
        se, "load_mainnet_credentials",
        lambda path: SimpleNamespace(secret_key="0x" + "1" * 64, account_address="0x" + "2" * 40),
    )
    import exchange.hl_exchange as hx
    monkeypatch.setattr(hx, "HyperliquidExchangeClient", FakeExchange)
    return rec


_LONG_POS = [{
    "symbol": "BTC", "direction": "LONG", "quantity": 2.0, "entry_price": 100.0,
    "unrealized_pnl": 0.0, "leverage": 2, "liquidation_price": 51.0,
    "notional_usdt": 200.0, "margin_type": "cross",
}]


def test_to_flat_partial_fill_keeps_pending_retreat(tmp_path, monkeypatch):
    """L-01:全平只部分成交 → 不置 FLAT 锚、pending_retreat 持久化。"""
    cfg, store_path = _write_config(tmp_path)
    _patch_engine_custom(monkeypatch, positions=_LONG_POS, close_behavior="partial")
    out = se.run_once(str(cfg), execute=True)
    assert "撤退未完成" in out or "部分成交" in out
    saved = json.loads(store_path.read_text(encoding="utf-8"))
    assert saved["pending_retreat"] is True
    assert saved["state"] == "LEVERED"          # 不得谎报 FLAT
    assert saved.get("flat_entry") is None      # 不得用 close 冒充清仓价


def test_pending_retreat_retries_without_fresh_signal(tmp_path, monkeypatch):
    """L-01:下一 tick 无 cross 边沿,仍靠 pending_retreat 补撤退并在平净后清零。"""
    cfg, store_path = _write_config(tmp_path)
    store_path.write_text(json.dumps({
        "state": "LEVERED", "lev_entry": 100.0, "pending_retreat": True,
    }), encoding="utf-8")
    rec = _patch_engine_custom(monkeypatch, positions=_LONG_POS,
                               base_closes=(101.0, 100.5),  # 无 cross、无 stop_dn
                               close_behavior="full")
    out = se.run_once(str(cfg), execute=True)
    assert "补撤退" in out
    assert ("close", None) in rec.market_calls
    saved = json.loads(store_path.read_text(encoding="utf-8"))
    assert saved["pending_retreat"] is False
    assert saved["state"] == "FLAT"
    assert saved["flat_entry"] == 100.5


def test_to_flat_zero_fill_raises_but_persists_intent(tmp_path, monkeypatch):
    """L-01:market_close 零成交抛错 → tick 失败,但撤退意图先落盘(边沿不被吞)。"""
    import pytest
    from exchange.hl_exchange import HlOrderError

    cfg, store_path = _write_config(tmp_path)
    _patch_engine_custom(monkeypatch, positions=_LONG_POS, close_behavior="raise")
    with pytest.raises(HlOrderError):
        se.run_once(str(cfg), execute=True)
    saved = json.loads(store_path.read_text(encoding="utf-8"))
    assert saved["pending_retreat"] is True


def test_equity_nonpositive_blocks_execution_explicitly(tmp_path, monkeypatch):
    """L-06:权益 ≤0 由调用点显式分支拦截(不再靠告警字符串匹配),不发任何市价单。"""
    cfg, _sp = _write_config(tmp_path)
    rec = _patch_engine_custom(monkeypatch, positions=_LONG_POS, equity=-5.0)
    out = se.run_once(str(cfg), execute=True)
    assert "权益读数" in out and "fail-closed" in out
    assert rec.market_calls == []
