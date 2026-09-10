"""Exact stop-market, independently verified placement, and no destructive fallback."""
import pytest

from bot.protection import maintain_stop
from bot.trade_recovery import live_snapshot
from bot.state_engine import _reconcile_sl_trigger
from tests.engine_harness import Harness
from exchange.hl_account import HyperliquidAccountClient


@pytest.fixture
def h(tmp_path, monkeypatch):
    return Harness(tmp_path, monkeypatch)


def protect(h, fs=None):
    fs = fs or h.store.load()
    warnings = []
    result = maintain_stop(h.account, h.creds, 'unused', h.info, fs,
                          {'naked_stop': .05}, live_snapshot(h.account), warnings)
    return result, fs, warnings


def test_levered_no_trigger_places_reduce_only_sl(h):
    h.seed()
    result, fs, _ = protect(h)
    assert result['present'] is True
    assert fs.sl_trigger == 95000. and fs.sl_size == .002
    assert h.orders[0]['orderType'] == 'Stop Market'


def test_levered_matching_trigger_adopts_no_replace(h):
    h.seed()
    h.add_stop()
    result, fs, _ = protect(h)
    assert result['present'] is True and fs.sl_oid == 555
    assert not h.calls


def test_levered_keeps_match_cancels_orphans(h):
    h.seed()
    h.add_stop()
    h.add_stop(777, 94000.)
    result, fs, _ = protect(h)
    assert result['present'] is True and fs.sl_oid == 555
    assert h.calls == [('cancel', 777)]


def test_size_drift_replaces_new_before_old(h):
    h.seed()
    h.add_stop(qty=.001)
    result, fs, _ = protect(h)
    assert result['present'] is True and fs.sl_size == .002
    assert h.calls[0][0] == 'stop' and h.calls[1] == ('cancel', 555)


def test_flat_cancels_orphan_and_clears_anchor(h):
    fs = h.seed(qty=0, sl_oid=555, sl_trigger=95000., sl_size=.002)
    h.add_stop(qty=.002)
    result, fs, _ = protect(h, fs)
    assert result['present'] is None and fs.sl_oid is None
    assert not h.orders


def test_fired_trigger_absorbed_no_cancel(h):
    fs = h.seed(qty=0, sl_oid=555, sl_trigger=95000., sl_size=.002)
    result, fs, _ = protect(h, fs)
    assert result['present'] is None and fs.sl_oid is None
    assert not h.calls


def test_place_reject_reports_error_and_keeps_old_anchor(h):
    h.seed(sl_oid=555)
    h.add_stop(555, 94000.)
    h.fail = 'stop'
    result, fs, warnings = protect(h)
    assert result['present'] is False and fs.sl_oid == 555
    assert warnings and not any(c[0] == 'cancel' for c in h.calls)


def test_even_small_real_position_requires_protection(h):
    h.seed(qty=.00001)
    result, fs, _ = protect(h)
    assert result['present'] is True and fs.sl_size == .00001


def test_action_reread_detects_flat_and_cancels(h):
    fs = h.seed(qty=0, sl_oid=555)
    h.add_stop(qty=.002)
    result = _reconcile_sl_trigger(h.account, h.creds, 'unused', h.info, fs, {'naked_stop': .05},
        action='TO_FLAT', reb_executed=False, actual_state='LEVERED', pos_qty=.002,
        cur_notional=200., price=100000., dust=1., warnings=[])
    assert result['present'] is None and h.calls == [('cancel', 555)]


def test_post_entry_read_failure_does_not_cancel_existing_stop(h):
    fs = h.seed()
    h.add_stop()
    h.read_failures = 1
    result = _reconcile_sl_trigger(h.account, h.creds, 'unused', h.info, fs, {'naked_stop': .05},
        action='TO_LEVER', reb_executed=False, actual_state='FLAT', pos_qty=0,
        cur_notional=0., price=100000., dust=1., warnings=[])
    assert result['present'] is False and h.calls == []


def test_stop_limit_is_replaced_not_accepted_as_market_protection(h):
    h.seed()
    h.add_stop(kind='Stop Limit')
    result, _, _ = protect(h)
    assert result['present'] is True
    assert any(c[0] == 'stop' for c in h.calls)
    assert h.orders[0]['orderType'] == 'Stop Market'


@pytest.mark.parametrize('px,qty', [(94900., .2), (95000., .1997), (94999., .2)])
def test_wrong_price_or_missing_lots_are_not_tolerated(h, px, qty):
    h.seed(qty=.2)
    h.add_stop(px=px, qty=qty)
    result, fs, _ = protect(h)
    assert result['present'] is True
    assert fs.sl_trigger == 95000. and fs.sl_size == .2
    assert any(c[0] == 'stop' for c in h.calls)


@pytest.mark.parametrize('failure', ['stop_filled', 'stop_invisible', 'cancel'])
def test_no_false_success_for_filled_missing_or_duplicate_stop(h, failure):
    h.seed()
    h.add_stop(555, 94000.)
    h.fail = failure
    result, _, warnings = protect(h)
    assert result['present'] is False and warnings
    if failure != 'cancel':
        assert not any(c[0] == 'cancel' for c in h.calls)


def test_stop_query_failure_is_not_report_only(h, monkeypatch):
    h.seed()
    monkeypatch.setattr(h.account, 'open_sl_triggers', lambda *a: (_ for _ in ()).throw(TimeoutError()))
    result, _, _ = protect(h)
    assert result['present'] is False


def test_normalization_rejects_wrong_side_and_string_boolean(h):
    rows = [
        dict(coin='BTC', oid=1, orderType='Take Profit Market', reduceOnly=True, side='A', sz='.002'),
        dict(coin='BTC', oid=2, orderType='Stop Market', reduceOnly='false', side='A', sz='.002'),
        dict(coin='BTC', oid=3, orderType='Stop Market', reduceOnly=True, side='?', sz='.002'),
        dict(coin='BTC', oid=4, orderType='Stop Market', reduceOnly=True, side='A',
             triggerPx='95000', sz='.002')]
    normalized = HyperliquidAccountClient(None, 'unused').open_sl_triggers('BTC', rows)
    assert [r['oid'] for r in normalized] == [4] and normalized[0]['market']


def test_half_step_stop_uses_same_quantization_for_place_and_check(h):
    h.seed(lev_entry=100001.)
    first, fs, _ = protect(h)
    assert first['present'] is True and fs.sl_trigger == 95000.
    before = len(h.calls)
    second, _, _ = protect(h, fs)
    assert second['present'] is True and len(h.calls) == before
