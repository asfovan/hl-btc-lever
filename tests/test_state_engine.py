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
