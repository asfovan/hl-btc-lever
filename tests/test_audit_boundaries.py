"""Input validation, offline transport, explicit recovery and failure-boundary regressions."""
import json
import socket
from types import SimpleNamespace

import pytest

from bot.config import load_config, validate_config
from bot.state_store import FsmState, StateStore
from bot import state_engine as se
from bot.resync import resync
from exchange.hl_account import HyperliquidAccountClient
from exchange.hl_exchange import HyperliquidExchangeClient, _unwrap_order_response, HlOrderError
from exchange.hl_info import HyperliquidInfoClient
from strategy.ema import daily_ema21_pair
from tests.engine_harness import Harness, DAY, BAR


@pytest.fixture
def h(tmp_path, monkeypatch):
    return Harness(tmp_path, monkeypatch)


@pytest.mark.parametrize('key', ['dust_notional_usd', 'rebalance_band', 'mmr', 'liq_warn_distance_pct'])
@pytest.mark.parametrize('value', [float('nan'), float('inf'), -float('inf'), True])
def test_nonfinite_risk_config_is_rejected(key, value):
    cfg = load_config('configs/config.yaml')
    cfg['execution']['execution_target'] = 'mainnet'
    cfg['strategy'][key] = value
    with pytest.raises(ValueError):
        validate_config(cfg)


@pytest.mark.parametrize('key,value', [('mmr', 1), ('tp', -1), ('rebalance_band', -1),
    ('rebalance_seconds', .5), ('ema_period', 0), ('cold_start', 'typo')])
def test_invalid_config_ranges_rejected_while_paused(key, value):
    cfg = load_config('configs/config.yaml')
    cfg['strategy'][key] = value
    with pytest.raises(ValueError):
        validate_config(cfg)


@pytest.mark.parametrize('raw', [{}, {'assetPositions': None}, {'assetPositions': [{'position': {
    'coin': 'BTC', 'szi': '.002', 'entryPx': '100000', 'unrealizedPnl': '0'}}]}])
def test_incomplete_account_truth_is_not_flat(raw):
    with pytest.raises(ValueError):
        HyperliquidAccountClient(None, 'unused').positions(raw)


@pytest.mark.parametrize('raw', [{}, {'marginSummary': {'accountValue': 'NaN'}}])
def test_unknown_nav_is_not_zero(raw):
    with pytest.raises(ValueError):
        HyperliquidAccountClient(None, 'unused').equity_nav(raw, {'balances': []})


def test_network_disabled_even_if_sdk_double_is_missing():
    with pytest.raises(RuntimeError, match='NETWORK ACCESS FORBIDDEN'):
        socket.create_connection(('example.invalid', 443))


@pytest.mark.parametrize('size,price', [('0', '100'), ('1', ''), ('nan', '100'), ('1', 'inf')])
def test_invalid_market_fill_rejected(size, price):
    response = {'status': 'ok', 'response': {'data': {'statuses': [
        {'filled': {'oid': 123, 'totalSz': size, 'avgPx': price}}]}}}
    with pytest.raises(HlOrderError):
        _unwrap_order_response(response)


def test_exchange_passes_stable_id_to_sdk():
    calls = []
    response = {'status': 'ok', 'response': {'data': {'statuses': [
        {'filled': {'oid': 1, 'totalSz': '.002', 'avgPx': '100000'}}]}}}
    client = HyperliquidExchangeClient.__new__(HyperliquidExchangeClient)
    client.exchange = SimpleNamespace(
        market_open=lambda *a, **kw: calls.append(kw) or response,
        market_close=lambda *a, **kw: calls.append(kw) or response)
    cloid = '0x' + '1' * 32
    client.market_open('BTC', True, .002, cloid=cloid)
    client.market_close('BTC', .002, cloid=cloid)
    assert all(c['cloid'].to_raw() == cloid for c in calls)


def test_old_successful_empty_response_cannot_return_stale_cache(h, monkeypatch):
    info = HyperliquidInfoClient.__new__(HyperliquidInfoClient)
    info.base_url = 'unused'
    now = h.now // BAR * BAR
    old = [h.row(now - i * BAR, 100000.) for i in range(20, 15, -1)]
    monkeypatch.setattr(info, '_read_kline_cache', lambda path: old)
    monkeypatch.setattr(info, 'klines', lambda *a, **kw: [])
    with pytest.raises(RuntimeError, match='stale'):
        info.klines_cached('BTC', '15m', 5)


@pytest.mark.parametrize('bad', [float('nan'), float('inf'), 0., -1.])
def test_corrupt_ohlc_never_enters_signal(h, bad):
    h.seed()
    current = h.now // BAR * BAR
    h.extra_base = [h.row(current - 2 * BAR, 100000), h.row(current - BAR, bad), h.row(current, h.price)]
    with pytest.raises(se.TickError):
        h.run()
    assert not h.market_calls() and h.store.load().sl_oid


def test_no_forming_row_keeps_latest_closed_bar(h):
    current = h.now // BAR * BAR
    rows = [h.row(current - 3 * BAR, 99000.), h.row(current - 2 * BAR, 100000.),
            h.row(current - BAR, 101000.)]
    assert se._closed_bars(rows, h.now)[2:] == (current - BAR, 101000.)


def test_daily_ema_with_no_forming_uses_last_closed_day():
    rows = [[i * DAY, v, v, v, v, 0] for i, v in enumerate([10., 20., 30.])]
    prev, current = daily_ema21_pair(rows, 3 * DAY, 3 * DAY + BAR, period=2, now_ms=3 * DAY + 2 * BAR)
    assert prev == pytest.approx(25.5555555556) and current == prev


def test_cursor_resync_is_preview_by_default_and_backup_on_apply(h):
    h.seed(qty=0, last_bar_ms=None)
    before = h.path.read_bytes()
    preview = resync(str(h.config_path))
    assert not preview['applied'] and h.path.read_bytes() == before and not h.calls
    result = resync(str(h.config_path), apply=True, confirm_skip_history=True)
    from pathlib import Path
    assert Path(result['backup']).read_bytes() == before
    assert h.store.load().last_bar_ms == result['new_bar_ms']
    assert not h.calls


def test_cursor_resync_does_not_clear_pending_retreat(h):
    h.seed(pending_retreat=True)
    before = h.path.read_bytes()
    with pytest.raises(RuntimeError, match='unresolved'):
        resync(str(h.config_path), apply=True, confirm_skip_history=True)
    assert h.path.read_bytes() == before and not h.calls


def test_resync_requires_explicit_skip_confirmation(h):
    h.seed(qty=0)
    with pytest.raises(ValueError):
        resync(str(h.config_path), apply=True)


def test_resync_cannot_bypass_missing_stop(h):
    h.seed(last_bar_ms=None)
    with pytest.raises(RuntimeError, match='stop-market'):
        resync(str(h.config_path), apply=True, confirm_skip_history=True)
    assert not h.calls


def test_stale_cold_start_does_not_leave_unrecoverable_empty_state(h):
    h.data_error = True
    with pytest.raises(se.TickError):
        h.run()
    assert not h.path.exists()
    h.data_error = False
    h.run()
    assert h.store.load().state == 'LEVERED'


def test_confirmed_sl_exit_preserves_post_fill_candle_for_next_tick(h):
    # Fill just after the last candle opens: its close is valid, but must be handled
    # in the NEXT independent transition, not silently skipped or same-tick flipped.
    h.seed(sl_oid=555, sl_size=.002, sl_trigger=95000., last_bar_ms=h.now // BAR * BAR - 3 * BAR)
    h.sl_fill(.002)
    h.fills[-1]['time'] = h.now // BAR * BAR - BAR + 1
    current = h.now // BAR * BAR
    h.extra_base = [h.row(current - 3 * BAR, 95000.), h.row(current - 2 * BAR, 95000.),
                    h.row(current - BAR, 101000.), h.row(current, h.price)]
    h.run()
    assert not h.market_calls()
    assert h.store.load().last_bar_ms == current - 2 * BAR
    h.run()
    assert [c[0] for c in h.market_calls()] == ['buy']


def test_live_position_lock_prevents_direct_concurrent_runs(h):
    with h.store.lock():
        with pytest.raises(BlockingIOError):
            h.run()
    assert not h.calls


def test_state_numeric_corruption_rejected_on_load(h):
    h.path.write_text(json.dumps({'state': 'LEVERED', 'lev_entry': float('nan')}))
    with pytest.raises(ValueError):
        h.store.load()


def test_cancelled_order_without_fill_truth_retains_intent(h):
    h.fail = 'before_market'
    with pytest.raises(se.TickError):
        h.run()
    intent = h.store.load().pending_order
    h.statuses[intent['cloid']] = {'status': 'order', 'order': {'status': 'canceled',
        'order': {'coin': 'BTC', 'side': 'B', 'oid': 999}}}
    h.fail = None
    with pytest.raises(se.TickError, match='no authoritative fills'):
        h.run()
    assert len(h.market_calls()) == 1 and h.store.load().pending_order


def test_replacement_stop_second_fill_is_included_in_same_exit(h):
    h.seed(sl_oid=555, sl_size=.002, sl_trigger=95000.)
    h.sl_fill(.001)
    h.mid_missing = True  # Protect only until a valid execution price is available.
    with pytest.raises(se.TickError):
        h.run()
    replacement = h.store.load().sl_oid
    assert replacement != 555 and h.store.load().exit_expected_qty == .002
    h.sl_fill(.001, 94000., replacement)
    h.mid_missing = False
    h.run()
    assert h.store.load().state == 'FLAT'
    assert h.store.load().flat_entry == 94500.
    assert not h.market_calls()


def test_partial_stop_incomplete_archive_cannot_advance_exit_accounting(h):
    h.seed(sl_oid=555, sl_size=.002, sl_trigger=95000.)
    h.sl_fill(.0015)
    h.fills[0]['sz'] = '.001'  # Position endpoint leads the fills archive.
    with pytest.raises(se.TickError, match='归档不完整'):
        h.run()
    assert h.store.load().sl_size == .0005 and not h.market_calls()
    h.fills[0]['sz'] = '.0015'
    h.run()
    assert h.store.load().flat_entry == 96500.


def test_new_unknown_entry_uses_new_average_for_protection_not_last_episode(h):
    h.seed(qty=0, lev_entry=80000., flat_entry=106000., flat_low=100000.)
    h.price = h.close = 101000.
    h.fail = 'after_market'
    with pytest.raises(se.TickError):
        h.run()
    fs = h.store.load()
    assert fs.pending_order and fs.sl_trigger == 95950.
    assert fs.sl_trigger != 76000.


def test_candle_low_risk_is_reported_as_retrospective(h):
    h.seed()
    current = h.now // BAR * BAR
    low_row = h.row(current - 2 * BAR, 100000.)
    low_row[3] = 52000.
    h.extra_base = [low_row, h.row(current - BAR, h.close), h.row(current, h.price)]
    assert '区间最低价风险回顾(非连续监控)' in h.run()


def test_state_save_flushes_file_and_directory(h, monkeypatch):
    calls = []
    monkeypatch.setattr('bot.state_store.os.fsync', lambda fd: calls.append(fd))
    h.seed()
    assert len(calls) == 2


def test_pending_entry_fill_arriving_before_ack_preserves_position_truth(h):
    h.fail = 'after_market'
    with pytest.raises(se.TickError):
        h.run()
    h.fill_error = True
    h.fail = None
    with pytest.raises(se.TickError):
        h.run()
    assert h.store.load().pending_order and len(h.market_calls()) == 1
    assert h.store.load().sl_oid
    h.fill_error = False
    h.run()
    assert h.store.load().pending_order is None and len(h.market_calls()) == 1


def test_rebalance_commits_observation_cursor_without_creating_next_tick_gap(h):
    h.seed(qty=.001, last_reb_key=0)
    h.run()
    assert h.store.load().last_bar_ms == h.now // BAR * BAR - BAR
    assert h.store.load().c_i == h.close
    h.now += BAR
    h.run()
    assert h.store.load().last_bar_ms == h.now // BAR * BAR - BAR
    assert len(h.market_calls()) == 1


@pytest.mark.parametrize('quantity', [.002, .00199, .00201])
def test_skipped_zero_or_subminimum_rebalance_advances_only_observation(h, quantity):
    h.price = h.close = 100000.
    h.seed(qty=quantity, last_reb_key=0)
    h.run()
    assert not h.market_calls()
    assert h.store.load().last_reb_key == h.now // 3_600_000
    assert h.store.load().last_bar_ms == h.now // BAR * BAR - BAR
    h.now += BAR
    h.run()
    assert not h.market_calls()


def test_unknown_submitted_order_never_replays_even_if_position_appears_unchanged(h):
    h.fail = 'before_market'
    with pytest.raises(se.TickError):
        h.run()
    assert h.store.load().pending_order['submitted'] is True
    h.fail = None
    with pytest.raises(se.TickError, match='no replay'):
        h.run()
    assert len(h.market_calls()) == 1


def test_unsent_intent_cannot_bypass_current_candle_safety_gates(h):
    h.status_error = TimeoutError('lookup unavailable')
    with pytest.raises(se.TickError):
        h.run()
    h.status_error = None
    h.data_error = True
    with pytest.raises(se.TickError, match='current safety gates'):
        h.run()
    assert not h.market_calls()
    assert h.store.load().pending_order['submitted'] is False


def test_unsent_intent_expiry_refuses_delayed_submission(h):
    h.status_error = TimeoutError('lookup unavailable')
    with pytest.raises(se.TickError):
        h.run()
    h.status_error = None
    h.now += BAR + 1
    with pytest.raises(se.TickError, match='intent expired'):
        h.run()
    assert not h.market_calls()


def test_live_order_status_is_never_reposted(h):
    h.fail = 'before_market'
    with pytest.raises(se.TickError):
        h.run()
    intent = h.store.load().pending_order
    h.statuses[intent['cloid']] = {'status': 'order', 'order': {
        'status': 'open', 'order': {'coin': 'BTC', 'side': 'B', 'oid': 777}}}
    h.fail = None
    with pytest.raises(se.TickError, match='no POST'):
        h.run()
    assert len(h.market_calls()) == 1


def test_limit_price_cannot_substitute_missing_stop_trigger(h):
    h.seed(sl_oid=555, sl_size=.002, sl_trigger=95000.)
    h.add_stop(555, 95000., .002)
    del h.orders[0]['triggerPx']
    h.orders[0]['limitPx'] = '95000'
    h.run()
    assert h.store.load().sl_oid != 555
    assert any(c[0] == 'stop' for c in h.calls)
