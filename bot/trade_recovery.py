"""Durable order intent, authoritative fills and position-confirmed commits."""
from __future__ import annotations

import time
import uuid

from exchange.exchange_rules import ExchangeRulesBook, floor_to_step, HL_MIN_NOTIONAL
from exchange.hl_account import finite
import exchange.hl_exchange as exchange_api


def live_snapshot(account):
    raw = account.user_state()
    positions = account.positions(raw)
    btc = [p for p in positions if p.get('symbol') == 'BTC']
    if len(btc) > 1 or any(p.get('symbol') != 'BTC' for p in positions):
        raise RuntimeError('unexpected duplicate/other-asset position; manual reconcile required')
    p = btc[0] if btc else {}
    qty = finite(p.get('quantity', 0), 'quantity')
    if qty < 0 or (qty > 0 and p.get('direction') != 'LONG'):
        raise RuntimeError('非多头持仓/invalid quantity; fail-closed')
    notional = finite(p.get('notional_usdt', 0), 'notional', positive=qty > 0)
    if qty == 0 and notional != 0:
        raise RuntimeError('inconsistent position quantity/notional')
    return dict(state='LEVERED' if qty > 0 else 'FLAT', qty=qty, notional=notional,
                equity=finite(account.equity_nav(raw), 'equity'),
                entry=finite(p.get('entry_price', 0), 'entry', positive=qty > 0),
                upnl=finite(p.get('unrealized_pnl', 0), 'unrealized_pnl'),
                liq=finite(p.get('liquidation_price', 0) or 0, 'liquidation_price'))


def finish_exit(fs):
    fills = list(fs.exit_fills.values())
    if not fills:
        raise RuntimeError('exit fill truth unavailable; retaining source and anchors')
    total = sum(f['sz'] for f in fills)
    if fs.exit_expected_qty is None or abs(total - fs.exit_expected_qty) > 1e-9:
        raise RuntimeError('full exit fill quantity not confirmed')
    fs.flat_entry = sum(f['px'] * f['sz'] for f in fills) / total
    fs.flat_low = fs.flat_entry
    fs.effective_ms = max(f['ts'] for f in fills)
    fs.state = 'FLAT'
    fs.pending_retreat = False
    fs.exit_source_oid = None
    fs.exit_stop_oids = []
    fs.exit_expected_qty = None


def _aggregate(fills, side):
    if not fills or any(f['side'] != side for f in fills):
        raise RuntimeError('authoritative order fills unavailable/wrong side')
    qty = sum(f['sz'] for f in fills)
    return dict(executedQty=qty, avgPrice=sum(f['px'] * f['sz'] for f in fills) / qty,
                fill_ms=max(f['ts'] for f in fills))


def execute_order(info, creds, base_url, account, action, reb_plan, fs, p, *,
                  equity, price, close, warnings, store, snapshot, now_ms, bar_ms, ema=None,
                  allow_submit=True):
    """Persist BEFORE every possible POST; unknown lookups never authorize a replacement ID."""
    rules = ExchangeRulesBook(info.meta()).get('BTC')
    tol = max(float(rules.step_size) * 1e-4, 1e-12)
    intent = fs.pending_order
    if intent is None:
        if action == 'HOLD' and reb_plan is None:
            return '无动作', snapshot
        side = 'sell' if action == 'TO_FLAT' else ('buy' if action == 'TO_LEVER' else reb_plan[0])
        raw_qty = snapshot['qty'] if action == 'TO_FLAT' else (
            p['leverage'] * equity / finite(price, 'price', positive=True)
            if action == 'TO_LEVER' else reb_plan[1])
        qty = float(floor_to_step(raw_qty, rules.step_size))
        if qty <= 0 or ((side == 'buy' or action == 'HOLD') and qty * price < float(HL_MIN_NOTIONAL)):
            if action == 'HOLD':
                fs.last_reb_key = now_ms // (p['rebalance_seconds'] * 1000)
            return '订单不足最小数量/名义额，未下单', snapshot
        if side == 'sell' and qty > snapshot['qty'] + tol:
            raise RuntimeError('reduce order exceeds confirmed position')
        intent = dict(cloid='0x' + uuid.uuid4().hex, action=action, side=side, qty=qty,
                      before_qty=snapshot['qty'], created_ms=now_ms, bar_ms=bar_ms,
                      bar_close=close, ema=ema,
                      reb_key=now_ms // (p['rebalance_seconds'] * 1000), ack=None, submitted=False)
        fs.pending_order = intent
        if action == 'TO_FLAT':
            fs.pending_retreat = True
            if fs.exit_expected_qty is None:
                fs.exit_expected_qty = snapshot['qty']
        fs.updated_ms = now_ms
        store.save(fs)

    if not isinstance(intent.get('cloid'), str) or len(intent['cloid']) != 34:
        raise RuntimeError('invalid stable order intent')
    qty = finite(intent['qty'], 'intent.qty', positive=True)
    ack = intent.get('ack')
    if ack is None:
        status = account.order_status(intent['cloid'])
        if status.get('status') == 'unknownOid':
            # HL's unknownOid is NOT proof that a previously submitted order never
            # executed (index lag/history retention). Never replay an uncertain POST.
            if intent.get('submitted', True):
                raise RuntimeError('submitted order is unknown; manual reconcile required, no replay')
            if now_ms - intent['created_ms'] > 900_000:
                raise RuntimeError('unsent intent expired; refusing delayed entry/rebalance')
            if not allow_submit:
                raise RuntimeError('unsent intent blocked by current safety gates; no POST')
            # Even with an explicit absent ID, changed position truth forbids replay.
            if abs(snapshot['qty'] - intent['before_qty']) > tol:
                raise RuntimeError('order absent but position changed; refusing replay')
            xchg = exchange_api.HyperliquidExchangeClient(creds, base_url)
            if intent['side'] == 'buy':
                xchg.update_leverage('BTC', int(p['leverage']))
                intent['submitted'] = True
                store.save(fs)
                ack = xchg.market_open('BTC', True, qty, cloid=intent['cloid'])
            else:
                intent['submitted'] = True
                store.save(fs)
                ack = xchg.market_close('BTC', qty, cloid=intent['cloid'])
            ack = dict(ack)
            # Response receipt is a conservative causal boundary, never a proxy price.
            ack['fill_ms'] = int(time.time() * 1000)
        elif status.get('status') == 'order':
            detail = status['order']
            order = detail.get('order') or {}
            if order.get('coin') != 'BTC' or order.get('side') != ('B' if intent['side'] == 'buy' else 'A'):
                raise RuntimeError('stable order identity mismatch')
            terminal = detail.get('status')
            if terminal not in ('filled', 'canceled', 'marginCanceled', 'reduceOnlyCanceled'):
                raise RuntimeError(f'order still live/unknown: {terminal}; no POST')
            fills = account.fills_for_order(order['oid'], intent['created_ms'], now_ms)
            if not fills:
                # Cancel status alone does not prove a late fill archive is complete.
                raise RuntimeError('terminal order has no authoritative fills; manual reconcile required')
            ack = _aggregate(fills, order['side'])
            ack['orderId'] = order['oid']
        else:
            raise RuntimeError('unknown order lookup response; no POST')
        filled = finite(ack.get('executedQty'), 'executedQty', positive=True)
        finite(ack.get('avgPrice'), 'avgPrice', positive=True)
        if ack.get('resting') or filled > qty + tol or not ack.get('orderId'):
            raise RuntimeError('invalid market fill response')
        intent['ack'] = ack
        store.save(fs)  # Preserve the fill before position GET can fail.

    filled = finite(ack.get('executedQty'), 'executedQty', positive=True)
    px = finite(ack.get('avgPrice'), 'avgPrice', positive=True)
    current = live_snapshot(account)
    expected = intent['before_qty'] + (filled if intent['side'] == 'buy' else -filled)
    if abs(current['qty'] - expected) > tol:
        raise RuntimeError('fill/position not yet consistent; intent retained, no new order')
    fill_ms = int(ack['fill_ms'])
    if intent['action'] == 'TO_FLAT':
        fs.exit_fills[intent['cloid']] = dict(px=px, sz=filled, ts=fill_ms)
        if current['qty'] == 0:
            finish_exit(fs)
        else:
            fs.pending_retreat = True
    elif intent['action'] == 'TO_LEVER':
        fs.lev_entry = px
        fs.state = 'LEVERED'
        fs.effective_ms = fill_ms
        fs.exit_fills = {}
        fs.exit_source_oid = None
        fs.exit_stop_oids = []
        fs.exit_expected_qty = None
    fs.last_reb_key = intent['reb_key']
    if intent.get('bar_ms') is not None and (fs.last_bar_ms is None or intent['bar_ms'] >= fs.last_bar_ms):
        fs.last_bar_ms = int(intent['bar_ms'])
        fs.c_i, fs.ema_i = intent.get('bar_close'), intent.get('ema')
    fs.last_execution = dict(intent)
    fs.pending_order = None
    store.save(fs)  # Fill facts commit independently of subsequent protection IO.
    if fs.pending_retreat:
        return '部分成交，撤退未完成；残仓只允许继续退出', current
    return f"已确认 {intent['action']} {intent['side']} {filled:g} BTC，成交 {px:g}", current
