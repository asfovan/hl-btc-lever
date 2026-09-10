"""Stateful fake exchange with REAL account normalization and order/fill query shapes."""
import json
from types import SimpleNamespace

import bot.state_engine as se
import bot.resync as rs
import exchange.hl_exchange as hx
from bot.state_store import FsmState, StateStore

DAY = 86_400_000
BAR = 900_000


class Harness:
    def __init__(self, tmp_path, monkeypatch):
        self.now = 30 * DAY + 2 * BAR + 60_000
        self.price = 101000.
        self.qty = 0.
        self.entry = 100000.
        self.equity = 100.
        self.prev, self.close = 100000., 101000.
        self.orders, self.fills, self.statuses, self.calls = [], [], {}, []
        self.fail = None
        self.fill_fraction = 1.
        self.read_failures = 0
        self.data_error = False
        self.mid_missing = False
        self.fill_error = False
        self.status_error = None
        self.extra_base = None
        self.path = tmp_path / 'fsm_state.json'
        self.store = StateStore(self.path)
        self.cfg = se.load_config('configs/config.yaml')
        self.cfg['execution'].update(execution_target='mainnet', state_store=str(self.path),
            nav_store=str(tmp_path / 'nav.jsonl'), mainnet_env='unused')
        self.cfg['scan']['kline_cache']['dir'] = str(tmp_path / 'cache')
        import yaml
        self.config_path = tmp_path / 'config.yaml'
        self.config_path.write_text(yaml.safe_dump(self.cfg))
        harness = self

        class Info:
            def __init__(self, *a, **kw):
                pass
            def meta(self):
                return {'universe': [{'name': 'BTC', 'szDecimals': 5, 'maxLeverage': 40}]}
            def all_mids(self):
                return {} if harness.mid_missing else {'BTC': str(harness.price)}
            def klines_cached(self, symbol, interval, **kw):
                if harness.data_error:
                    raise TimeoutError('candles unavailable')
                if interval == '1d':
                    day = harness.now // DAY
                    return [harness.row(i * DAY, 100000.) for i in range(day - 25, day + 1)]
                if harness.extra_base is not None:
                    return harness.extra_base
                current = harness.now // BAR * BAR
                return [harness.row(current - 2 * BAR, harness.prev),
                        harness.row(current - BAR, harness.close), harness.row(current, harness.price)]
            def _post_info(self, body):
                kind = body['type']
                if kind == 'clearinghouseState':
                    if harness.read_failures:
                        harness.read_failures -= 1
                        raise TimeoutError('post-order position timeout')
                    return {'marginSummary': {'accountValue': str(harness.equity)},
                            'assetPositions': [] if harness.qty == 0 else [{'position': {
                                'coin': 'BTC', 'szi': str(harness.qty), 'positionValue': str(abs(harness.qty) * harness.price),
                                'entryPx': str(harness.entry), 'unrealizedPnl': '0',
                                'leverage': {'value': 2}, 'liquidationPx': '51000'}}]}
                if kind == 'spotClearinghouseState':
                    return {'balances': []}
                if kind == 'frontendOpenOrders':
                    return [dict(o) for o in harness.orders]
                if kind == 'orderStatus':
                    if harness.status_error:
                        raise harness.status_error
                    return harness.statuses.get(str(body['oid']), {'status': 'unknownOid'})
                if kind == 'userFillsByTime':
                    if harness.fill_error:
                        raise TimeoutError('fills delayed')
                    return [dict(f) for f in harness.fills
                            if body['startTime'] <= f['time'] <= body.get('endTime', harness.now)]
                raise AssertionError(body)

        class Exchange:
            def __init__(self, *a, **kw):
                pass
            def update_leverage(self, *args):
                harness.calls.append(('leverage', args))
                return {'status': 'ok'}
            def market_open(self, symbol, is_buy, sz, **kw):
                return harness.market('buy', sz, kw['cloid'])
            def market_close(self, symbol, sz=None, **kw):
                return harness.market('sell', sz, kw['cloid'])
            def place_trigger(self, symbol, is_buy, sz, trigger_px, tpsl, reduce_only):
                harness.calls.append(('stop', sz, trigger_px))
                if harness.fail == 'stop':
                    raise RuntimeError('stop rejected')
                oid = 9000 + len(harness.calls)
                if harness.fail == 'stop_filled':
                    return {'orderId': oid, 'resting': False, 'executedQty': sz}
                if harness.fail != 'stop_invisible':
                    harness.add_stop(oid, trigger_px, sz)
                return {'orderId': oid, 'resting': True}
            def cancel(self, symbol, oid):
                harness.calls.append(('cancel', oid))
                if harness.fail == 'cancel':
                    raise RuntimeError('cancel rejected')
                harness.orders = [o for o in harness.orders if o['oid'] != oid]
                return {'status': 'ok'}

        self.info = Info()
        from exchange.hl_account import HyperliquidAccountClient
        self.account = HyperliquidAccountClient(self.info, 'test-address')
        self.creds = SimpleNamespace(account_address='test-address', secret_key='never-used')
        monkeypatch.setattr(se, 'HyperliquidInfoClient', Info)
        monkeypatch.setattr(rs, 'HyperliquidInfoClient', Info)
        monkeypatch.setattr(se, 'load_mainnet_credentials', lambda _: self.creds)
        monkeypatch.setattr(rs, 'load_mainnet_credentials', lambda _: self.creds)
        monkeypatch.setattr(hx, 'HyperliquidExchangeClient', Exchange)
        monkeypatch.setattr(se.time, 'time', lambda: self.now / 1000)

    @staticmethod
    def row(ts, price):
        return [ts, price, price, price, price, 0, ts + BAR - 1]

    def seed(self, *, qty=.002, **overrides):
        self.qty = qty
        values = dict(state='LEVERED' if qty else 'FLAT', lev_entry=self.entry if qty else None,
            flat_entry=None if qty else 100000., flat_low=None if qty else 100000.,
            last_bar_ms=self.now // BAR * BAR - 2 * BAR,
            last_reb_key=self.now // 3_600_000, effective_ms=self.now - DAY, updated_ms=self.now - BAR)
        values.update(overrides)
        fs = FsmState(**values)
        self.store.save(fs)
        return fs

    def add_stop(self, oid=555, px=95000., qty=None, kind='Stop Market'):
        self.orders.append(dict(coin='BTC', oid=oid, orderType=kind, reduceOnly=True,
                                side='A', isTrigger=True, triggerPx=str(px), sz=str(self.qty if qty is None else qty)))

    def sl_fill(self, size, price=95000., oid=555):
        self.qty = round(self.qty - size, 8)
        self.fills.append(dict(coin='BTC', oid=oid, px=str(price), sz=str(size), time=self.now,
                               side='A', tid=len(self.fills) + 1))
        self.orders = [o for o in self.orders if o['oid'] != oid]

    def market(self, side, size, cloid):
        # Critical regression: intent already exists on DISK before network IO.
        assert self.store.load().pending_order['cloid'] == cloid
        self.calls.append((side, size, cloid))
        if self.fail == 'before_market':
            raise TimeoutError('order not sent')
        if self.fail == 'crash':
            raise KeyboardInterrupt('crash during order')
        fill = round(size * self.fill_fraction, 8)
        self.qty = round(self.qty + (fill if side == 'buy' else -fill), 8)
        if side == 'buy':
            self.entry = self.price
        oid = 1000 + len(self.calls)
        self.fills.append(dict(coin='BTC', oid=oid, px=str(self.price), sz=str(fill),
            time=self.now, side='B' if side == 'buy' else 'A', tid=len(self.fills) + 1))
        self.statuses[cloid] = {'status': 'order', 'order': {'status': 'filled',
            'order': {'coin': 'BTC', 'side': 'B' if side == 'buy' else 'A', 'oid': oid, 'cloid': cloid}}}
        if self.fail == 'after_market':
            raise TimeoutError('order accepted, response lost')
        if self.fail == 'post_read':
            self.read_failures = 2
        self.equity -= .1
        return {'orderId': oid, 'executedQty': fill, 'avgPrice': self.price, 'resting': False}

    def run(self, execute=True):
        return se.run_once(str(self.config_path), execute=execute)

    def market_calls(self):
        return [c for c in self.calls if c[0] in ('buy', 'sell')]
