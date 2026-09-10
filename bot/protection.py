"""Exchange-verified, exact-quantity stop-market protection."""
import math

from exchange.exchange_rules import ExchangeRulesBook, floor_to_step, round_price_for_side
import exchange.hl_exchange as exchange_api


def maintain_stop(account, creds, base_url, info, fs, p, snapshot, warnings):
    """Unknown position is never FLAT; do not cancel anything without fresh position truth."""
    if snapshot is None:
        return {'present': False, 'oid': fs.sl_oid, 'error': 'position_truth_unavailable'}
    try:
        triggers = account.open_sl_triggers('BTC')
        rules = ExchangeRulesBook(info.meta()).get('BTC')
        xchg = None

        def cancel(oid):
            nonlocal xchg
            xchg = xchg or exchange_api.HyperliquidExchangeClient(creds, base_url)
            xchg.cancel('BTC', int(oid))

        if snapshot['qty'] == 0:
            for t in triggers:
                cancel(t['oid'])
            if account.open_sl_triggers('BTC'):
                raise RuntimeError('orphan stops remain after cancellation')
            fs.sl_oid = fs.sl_trigger = fs.sl_size = None
            fs.protection_error = None
            return {'present': None, 'oid': None, 'error': None}

        if fs.lev_entry is None or not math.isfinite(fs.lev_entry) or fs.lev_entry <= 0:
            raise RuntimeError('authoritative entry anchor unavailable')
        want_px = float(round_price_for_side(fs.lev_entry * (1 - p['naked_stop']), rules.sz_decimals, 'SELL'))
        want_sz = float(floor_to_step(snapshot['qty'], rules.step_size))
        tol = max(float(rules.step_size) * 1e-4, 1e-12)
        if want_sz <= 0 or abs(want_sz - snapshot['qty']) > tol:
            raise RuntimeError('position is not an exact tradable quantity')

        def valid(t):
            return (t.get('market') is True and t.get('reduce_only') is True
                    and t.get('is_buy') is False and t.get('oid') is not None
                    and t.get('trigger_px') == want_px
                    and abs(t.get('sz', 0) - want_sz) <= tol)

        match = next((t for t in triggers if valid(t)), None)
        if match is None:
            xchg = exchange_api.HyperliquidExchangeClient(creds, base_url)
            response = xchg.place_trigger('BTC', is_buy=False, sz=want_sz, trigger_px=want_px,
                                           tpsl='sl', reduce_only=True)
            if response.get('resting') is not True or not response.get('orderId'):
                raise RuntimeError('stop is not confirmed resting; may already have filled')
            oid = response['orderId']
            verified = account.open_sl_triggers('BTC')
            match = next((t for t in verified if t.get('oid') == oid and valid(t)), None)
            if match is None:
                raise RuntimeError('accepted stop not found as a valid live stop-market')
        oid = match['oid']
        # Never cancel existing protection until the replacement has been independently verified.
        for t in account.open_sl_triggers('BTC'):
            if t.get('oid') != oid:
                cancel(t['oid'])
        final = account.open_sl_triggers('BTC')
        if len(final) != 1 or final[0].get('oid') != oid or not valid(final[0]):
            raise RuntimeError('unique exact stop protection not confirmed')
        fs.sl_oid, fs.sl_trigger, fs.sl_size = oid, want_px, want_sz
        fs.protection_error = None
        return {'present': True, 'oid': oid, 'error': None}
    except Exception as exc:
        fs.protection_error = str(exc)
        warnings.append(f'⚠️ SL保护未确认:{exc}')
        return {'present': False, 'oid': fs.sl_oid, 'error': str(exc)}
