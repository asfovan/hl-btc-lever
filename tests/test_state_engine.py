"""Engine regressions through stateful order/fill/position transport doubles."""
import json
import pytest

import bot.state_engine as se
from bot.state_store import FsmState
from tests.engine_harness import Harness, DAY, BAR


@pytest.fixture
def h(tmp_path, monkeypatch):
    return Harness(tmp_path, monkeypatch)


def test_report_only_does_not_persist_cold_start_state(h):
    assert '将执行 TO_LEVER' in h.run(execute=False)
    assert not h.path.exists()
    assert h.calls == []


def test_cold_entry_confirms_fill_protection_and_post_trade_nav(h):
    out = h.run()
    fs = h.store.load()
    assert fs.state == 'LEVERED' and fs.pending_order is None
    assert fs.lev_entry == h.price and fs.sl_oid
    assert 'LEVERED' in out
    nav = json.loads((h.path.parent / 'nav.jsonl').read_text())
    assert nav['state'] == 'LEVERED' and nav['notional'] == pytest.approx(h.qty * h.price)
    assert nav['nav'] == h.equity == 99.9


def test_missing_candles_still_maintains_sl_and_fails_tick(h):
    h.seed()
    h.data_error = True
    with pytest.raises(se.TickError, match='candles unavailable'):
        h.run()
    assert h.store.load().sl_oid
    assert h.market_calls() == []


def test_legacy_state_without_cursor_protects_but_does_not_trade(h):
    h.seed(last_bar_ms=None, last_reb_key=0)
    with pytest.raises(se.TickError, match='resync'):
        h.run()
    assert h.store.load().sl_oid and h.store.load().last_bar_ms is None
    assert not h.market_calls()


def test_short_position_fail_closed_and_does_not_persist_state(h):
    h.qty = -.002
    with pytest.raises(RuntimeError, match='非多头'):
        h.run()
    assert not h.path.exists() and not h.calls


def test_to_flat_partial_fill_keeps_pending_retreat(h):
    h.seed()
    h.prev, h.close, h.price = 101000., 99000., 99000.
    h.fill_fraction = .5
    out = h.run()
    assert '撤退未完成' in out
    fs = h.store.load()
    assert fs.pending_retreat and fs.state == 'LEVERED'
    assert fs.flat_entry is None and fs.sl_size == .001


def test_pending_retreat_retries_without_fresh_signal(h):
    h.seed(pending_retreat=True)
    out = h.run()
    assert '补撤退' in out
    fs = h.store.load()
    assert fs.state == 'FLAT' and fs.pending_retreat is False
    assert fs.flat_entry == h.price and fs.sl_oid is None
    assert [c[0] for c in h.market_calls()] == ['sell']


def test_to_flat_order_timeout_preserves_intent_before_io(h):
    h.seed()
    h.prev, h.close = 101000., 99000.
    h.fail = 'before_market'
    with pytest.raises(se.TickError):
        h.run()
    fs = h.store.load()
    assert fs.pending_retreat and fs.pending_order['action'] == 'TO_FLAT'
    assert fs.sl_oid is not None


def test_process_crash_has_already_durable_retreat_intent(h):
    h.seed()
    h.prev, h.close = 101000., 99000.
    h.fail = 'crash'
    with pytest.raises(KeyboardInterrupt):
        h.run()
    assert h.store.load().pending_retreat
    assert h.store.load().pending_order['cloid'] == h.market_calls()[0][2]


def test_unknown_entry_result_protects_actual_position_and_recovers_original_order(h):
    h.fail = 'after_market'
    with pytest.raises(se.TickError):
        h.run()
    before = h.store.load()
    assert before.pending_order and before.sl_oid
    assert len(h.market_calls()) == 1
    h.fail = None
    h.run()
    assert len(h.market_calls()) == 1
    assert h.store.load().state == 'LEVERED'
    assert h.store.load().pending_order is None


def test_prepared_unsent_intent_keeps_same_id_after_lookup_failure(h):
    h.status_error = TimeoutError('lookup before send')
    with pytest.raises(se.TickError):
        h.run()
    original = h.store.load().pending_order
    assert h.market_calls() == [] and original['submitted'] is False
    h.status_error = None
    h.run()
    assert h.market_calls() == [('buy', original['qty'], original['cloid'])]


@pytest.mark.parametrize('failure', [TimeoutError('lookup timeout'), ValueError('invalid lookup')])
def test_unknown_lookup_never_posts(h, failure):
    h.status_error = failure
    with pytest.raises(se.TickError):
        h.run()
    assert h.store.load().pending_order
    assert not h.market_calls()


def test_post_entry_position_timeout_does_not_cancel_old_protection_or_write_old_snapshot(h):
    h.add_stop(555, 95950., .00198)
    h.fail = 'post_read'
    with pytest.raises(se.TickError, match='动作后账户真值未知'):
        h.run()
    assert not any(c[0] == 'cancel' for c in h.calls)
    assert h.store.load().pending_order['ack'] is not None
    assert not (h.path.parent / 'nav.jsonl').exists()


def test_late_sl_fill_does_not_use_prefill_close_for_reentry(h):
    h.seed(sl_oid=555, sl_size=.002, sl_trigger=95000.)
    h.sl_fill(.002, 95000.)
    h.run()
    assert not h.market_calls()
    fs = h.store.load()
    assert fs.state == 'FLAT' and fs.flat_entry == 95000.
    assert fs.flat_low == 95000.
    assert fs.effective_ms == h.now
    h.run()  # Same closed candle cannot be evaluated a second time.
    assert not h.market_calls()


def test_partial_exchange_stop_exits_residual_never_rebalances_up(h):
    h.seed(last_reb_key=0, sl_oid=555, sl_size=.002, sl_trigger=95000.)
    h.sl_fill(.001, 95000.)
    h.run()
    assert [c[0] for c in h.market_calls()] == ['sell']
    assert h.store.load().state == 'FLAT'
    assert h.store.load().flat_entry == 98000.


def test_delayed_exit_fill_keeps_source_and_does_not_invent_proxy_anchor(h):
    h.seed(sl_oid=555, sl_size=.002, sl_trigger=95000.)
    h.sl_fill(.002, 95000.)
    h.fill_error = True
    with pytest.raises(se.TickError):
        h.run()
    fs = h.store.load()
    assert fs.state == 'LEVERED' and fs.flat_entry is None
    assert fs.exit_source_oid == 555
    h.fill_error = False
    h.run()
    assert h.store.load().flat_entry == 95000.
    assert not h.market_calls()


def test_partial_stop_attribution_error_still_protects_real_residual(h):
    h.seed(sl_oid=555, sl_size=.002, sl_trigger=95000.)
    h.sl_fill(.001)
    h.fill_error = True
    with pytest.raises(se.TickError):
        h.run()
    fs = h.store.load()
    assert fs.exit_source_oid == 555 and fs.sl_size == .001
    assert fs.sl_oid != 555 and not h.market_calls()
    h.fill_error = False
    h.run()
    assert [c[0] for c in h.market_calls()] == ['sell']


def test_gap_cannot_skip_crossdown_and_rebalance_buy(h):
    h.seed(last_reb_key=0, last_bar_ms=h.now // BAR * BAR - 4 * BAR)
    h.prev, h.close, h.price = 99000., 98000., 98000.
    with pytest.raises(se.TickError, match='GAP'):
        h.run()
    assert not h.market_calls()
    assert h.store.load().sl_oid


def test_duplicate_candle_does_not_rebalance_or_flip(h):
    h.seed(last_reb_key=0, last_bar_ms=h.now // BAR * BAR - BAR)
    h.run()
    assert not h.market_calls()


def test_missing_mid_freezes_new_orders_but_preserves_protection(h):
    h.seed(last_reb_key=0)
    h.mid_missing = True
    with pytest.raises(se.TickError, match='实时价格'):
        h.run()
    assert not h.market_calls() and h.store.load().sl_oid


def test_equity_nonpositive_blocks_increased_exposure(h):
    h.seed(last_reb_key=0)
    h.equity = -5.
    with pytest.raises(se.TickError, match='权益读数'):
        h.run()
    assert not h.market_calls()


def test_unprotected_existing_position_cannot_increase(h):
    h.seed(last_reb_key=0, qty=.001)
    h.fail = 'stop'
    with pytest.raises(se.TickError, match='保护'):
        h.run()
    assert not h.market_calls()


def test_sl_failure_cli_returns_nonzero(h):
    h.seed()
    h.fail = 'stop'
    assert se.main(['--config', str(h.config_path), '--execute']) == 2


def test_report_only_levered_shows_intent_without_persisting(h):
    h.seed()
    before = h.path.read_bytes()
    out = h.run(execute=False)
    assert '将挂 reduce-only SL' in out
    assert h.path.read_bytes() == before and h.calls == []


def test_orphan_entry_blocks_new_entry(h):
    h.orders.append(dict(coin='BTC', oid=42, orderType='Limit', reduceOnly=False, side='B', sz='.001'))
    with pytest.raises(se.TickError, match='孤儿'):
        h.run()
    assert not h.market_calls()


def test_fresh_hold_at_hour_boundary_rebalances_once(h):
    h.seed(qty=.001, last_reb_key=0)
    h.run()
    assert [c[0] for c in h.market_calls()] == ['buy']
    first = len(h.market_calls())
    h.run()
    assert len(h.market_calls()) == first


def test_cold_start_below_ema_waits_flat(h):
    h.prev, h.close, h.price = 99000., 98000., 98000.
    h.run()
    assert h.store.load().state == 'FLAT'
    assert not h.market_calls()
