"""Explicit, zero-order cursor resync after a pause or legacy-state migration.

Default preview; --apply --confirm-skip-history accepts skipping old signals.
Never invent entry/exit anchors, clear pending orders, or start schedules.
"""
import argparse
import shutil
import time
import tempfile
import os

from bot.config import load_config
from bot.state_store import StateStore
from bot.state_engine import _signals, _strategy_params, _ordinary_order_error
from bot.trade_recovery import live_snapshot
from exchange.credentials import load_mainnet_credentials
from exchange.hl_info import HyperliquidInfoClient
from exchange.hl_account import HyperliquidAccountClient, finite
from exchange.exchange_rules import ExchangeRulesBook, round_price_for_side


def resync(config_path, *, apply=False, confirm_skip_history=False):
    if apply and not confirm_skip_history:
        raise ValueError('--apply requires --confirm-skip-history')
    cfg = load_config(config_path)
    ex, hl = cfg.get('execution') or {}, cfg.get('hyperliquid') or {}
    store = StateStore(ex.get('state_store', 'data/fsm_state.json'))
    from contextlib import nullcontext
    with store.lock() if apply else nullcontext():
        fs = store.load()
        if fs is None or fs.pending_order or fs.pending_retreat or fs.exit_source_oid:
            raise RuntimeError('missing state or unresolved execution/exit; resync refused')
        creds = load_mainnet_credentials(ex.get('mainnet_env', 'configs/.env.mainnet'))
        info = HyperliquidInfoClient(base_url=hl.get('base_url', 'https://api.hyperliquid.xyz'),
                                     use_proxy=bool(hl.get('use_proxy', False)))
        account = HyperliquidAccountClient(info, creds.account_address)
        snapshot = live_snapshot(account)
        if snapshot['state'] != fs.state or snapshot['equity'] <= 0:
            raise RuntimeError('state/real position/equity mismatch')
        finite(info.all_mids().get('BTC'), 'mid', positive=True)
        if _ordinary_order_error(account, fs):
            raise RuntimeError('unexpected open orders')
        triggers = account.open_sl_triggers('BTC')
        p = _strategy_params(cfg)
        if fs.state == 'LEVERED':
            rules = ExchangeRulesBook(info.meta()).get('BTC')
            finite(fs.lev_entry, 'lev_entry', positive=True)
            wanted = float(round_price_for_side(fs.lev_entry * (1 - p['naked_stop']), rules.sz_decimals, 'SELL'))
            if not (len(triggers) == 1 and triggers[0].get('market') is True
                    and triggers[0]['trigger_px'] == wanted
                    and abs(triggers[0]['sz'] - snapshot['qty']) <= float(rules.step_size) * 1e-4):
                raise RuntimeError('unique full-size stop-market not confirmed')
        else:
            finite(fs.flat_entry, 'flat_entry', positive=True)
            finite(fs.flat_low, 'flat_low', positive=True)
            if triggers:
                raise RuntimeError('flat with orphan stops')
        now = int(time.time() * 1000)
        cache = ((cfg.get('scan') or {}).get('kline_cache') or {}).get('dir', 'data/cache/klines')
        _, _, close, _, ema, cursor = _signals(info, p, cache, now)
        if fs.effective_ms is not None and fs.effective_ms > now:
            raise RuntimeError('future fill timestamp')
        result = {'old_bar_ms': fs.last_bar_ms, 'new_bar_ms': cursor, 'applied': apply}
        if apply:
            fd, path = tempfile.mkstemp(prefix=store.path.name + '.pre-resync-', dir=store.path.parent)
            os.close(fd)
            shutil.copy2(store.path, path)
            result['backup'] = path
            fs.last_bar_ms, fs.ema_i, fs.c_i, fs.updated_ms = cursor, ema, close, now
            store.save(fs)
        return result


def main(argv=None):
    parser = argparse.ArgumentParser(description='暂停恢复游标；零订单，默认预览')
    parser.add_argument('--config', default='configs/config.yaml')
    parser.add_argument('--apply', action='store_true')
    parser.add_argument('--confirm-skip-history', action='store_true')
    args = parser.parse_args(argv)
    try:
        print(resync(args.config, apply=args.apply, confirm_skip_history=args.confirm_skip_history))
        return 0
    except Exception as exc:
        print(f'🚨 {exc}')
        return 2


if __name__ == '__main__':
    raise SystemExit(main())
