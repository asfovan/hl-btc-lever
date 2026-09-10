"""V-D engine: durable intent, confirmed fills, causal signals, verified protection."""
from __future__ import annotations

import argparse
import math
import sys
import time
from contextlib import nullcontext
from dataclasses import replace

from exchange.hl_info import HyperliquidInfoClient, _interval_to_ms
from exchange.hl_account import HyperliquidAccountClient, finite
from exchange.credentials import load_mainnet_credentials
from exchange.exchange_rules import ExchangeRulesBook
from strategy.state_machine import decide, LEVERED, FLAT, HOLD, TO_FLAT, TO_LEVER
from strategy.rebalance import needs_rebalance, period_key, rebalance_order
from strategy.ema import daily_ema21_pair
from bot.config import load_config
from bot.state_store import StateStore, FsmState, NavSnapshotStore
from bot.trade_recovery import live_snapshot, execute_order, finish_exit
from bot.protection import maintain_stop
from bot import risk_guard, reporting

SYMBOL = 'BTC'
# Keep validators independent of injected transport clients.
_contiguous = HyperliquidInfoClient._klines_contiguous
_recent = HyperliquidInfoClient._valid_recent_rows


class TickError(RuntimeError):
    """Rendered failure with nonzero CLI exit status."""


def _positive(value):
    return isinstance(value, (int, float)) and math.isfinite(value) and value > 0


def _strategy_params(cfg):
    defaults = dict(leverage=2., tp=.04, sl=.03, naked_stop=.05, rebalance_seconds=3600,
                    rebalance_band=0., rebalance_min_change_usd=0., ema_period=21,
                    ema_interval='1d', base_interval='15m', mmr=.0125,
                    liq_warn_distance_pct=.15, klines_base_limit=100, klines_ema_limit=60,
                    dust_notional_usd=1., cold_start='ema_conditional')
    return {k: type(v)(cfg.get('strategy', {}).get(k, v)) for k, v in defaults.items()}


def _closed_bars(klines, now_ms=None, interval_ms=900_000):
    now_ms = int(time.time() * 1000) if now_ms is None else now_ms
    closed = [r for r in klines if int(r[0]) + interval_ms <= now_ms]
    if len(closed) < 2:
        return None, None, None, None
    return int(closed[-2][0]), float(closed[-2][4]), int(closed[-1][0]), float(closed[-1][4])


def _closed_closes(klines, now_ms=None):
    _, prev, _, close = _closed_bars(klines, now_ms)
    return prev, close


def _cold_start_action(mode, actual_state, store_missing, close, daily_ema21):
    if not store_missing or actual_state != FLAT or not _positive(close):
        return None
    if mode == 'always_levered' or (mode == 'ema_conditional' and _positive(daily_ema21)
                                  and close >= daily_ema21):
        return TO_LEVER
    return None


def _signals(info, p, cache_dir, now_ms):
    base = info.klines_cached(SYMBOL, interval=p['base_interval'], limit=p['klines_base_limit'], cache_dir=cache_dir)
    daily = info.klines_cached(SYMBOL, interval=p['ema_interval'], limit=p['klines_ema_limit'], cache_dir=cache_dir)
    interval = _interval_to_ms(p['base_interval'])
    for rows, step in ((base, interval), (daily, 86_400_000)):
        if not _contiguous(rows, step) or not _recent(rows, step, now_ms // step * step):
            raise RuntimeError('行情缺失/陈旧/未来/不连续；禁止信号与再平衡')
    prev_ms, prev, bar_ms, close = _closed_bars(base, now_ms, interval)
    if bar_ms != now_ms // interval * interval - interval or prev_ms != bar_ms - interval:
        raise RuntimeError('最新已收盘 K 线缺失')
    prev_ema, ema = daily_ema21_pair(daily, prev_ms, bar_ms, period=p['ema_period'], now_ms=now_ms)
    if not all(_positive(v) for v in (prev, close, prev_ema, ema)):
        raise RuntimeError('日线EMA21/价格未预热或缺失')
    return base, prev, close, prev_ema, ema, bar_ms


def _observe_stop_exit(account, fs, snapshot, store, now_ms, tol):
    """Preserve original SL attribution before any replacement changes sl_oid."""
    decreased = fs.sl_size is not None and snapshot['qty'] < fs.sl_size - tol
    transitioned = fs.state == LEVERED and snapshot['state'] == FLAT
    if not (decreased or transitioned or fs.exit_source_oid is not None):
        return False
    fs.exit_source_oid = fs.exit_source_oid or fs.sl_oid
    if fs.exit_expected_qty is None:
        fs.exit_expected_qty = fs.sl_size
    for oid in (fs.exit_source_oid, fs.sl_oid if decreased else None):
        if oid is not None and oid not in fs.exit_stop_oids:
            fs.exit_stop_oids.append(oid)
    store.save(fs)
    if fs.exit_source_oid is None:
        raise RuntimeError('仓位减少但退出来源未知；保留旧锚，需人工对账')
    fills = []
    for oid in fs.exit_stop_oids:
        fills.extend(account.fills_for_order(oid, fs.effective_ms or fs.updated_ms or 0, now_ms))
    if not fills or any(f['side'] != 'A' for f in fills):
        raise RuntimeError('SL成交真值未就绪；保留原订单号，禁止估算退出锚')
    for fill in fills:
        fs.exit_fills[fill['key']] = fill
    fs.pending_retreat = True
    expected = fs.exit_expected_qty
    if expected is None or abs(sum(f['sz'] for f in fs.exit_fills.values()) + snapshot['qty'] - expected) > tol:
        store.save(fs)
        raise RuntimeError('SL退出成交归档不完整，禁止提交代理锚或追加退出')
    if snapshot['qty'] == 0:
        finish_exit(fs)
    store.save(fs)
    return True


def _ordinary_order_error(account, fs):
    for order in account.open_orders():
        if order.get('coin') != SYMBOL:
            return '账户存在其他标的挂单，需人工对账'
        if fs.pending_order and order.get('cloid') == fs.pending_order['cloid']:
            continue
        if not (order.get('reduceOnly') is True and order.get('side') == 'A'
                and ('stop' in str(order.get('orderType', '')).lower() or order.get('tpsl') == 'sl')):
            return '存在非保护性/孤儿普通挂单，禁止新增订单'
    return None


def _execute(*args, **kwargs):
    if args[4] == HOLD and args[5] is None and args[6].pending_order is None:
        return ('无动作', kwargs['snapshot']) if 'snapshot' in kwargs else '无动作'
    return execute_order(*args, **kwargs)


def _reconcile_sl_trigger(account, creds, base_url, info, fs, p, *, action, reb_executed,
                          actual_state, pos_qty, cur_notional, price, dust, warnings):
    """A failed post-trade GET must never fall back to old FLAT."""
    snapshot = dict(state=actual_state, qty=pos_qty)
    if action != HOLD or reb_executed:
        try:
            snapshot = live_snapshot(account)
        except Exception as exc:
            warnings.append(f'动作后真仓未知:{exc}')
            snapshot = None
    return maintain_stop(account, creds, base_url, info, fs, p, snapshot, warnings)


def run_once(config_path='configs/config.yaml', execute=False):
    cfg = load_config(config_path)
    ex = cfg.get('execution') or {}
    live = bool(execute) and ex.get('execution_target') == 'mainnet'
    store = StateStore(ex.get('state_store', 'data/fsm_state.json'))
    with store.lock() if live else nullcontext():
        return _run_locked(cfg, store, live)


def _run_locked(cfg, store, live):
    p = _strategy_params(cfg)
    ex, hl = cfg.get('execution') or {}, cfg.get('hyperliquid') or {}
    base_url = hl.get('base_url', 'https://api.hyperliquid.xyz')
    creds = load_mainnet_credentials(ex.get('mainnet_env', 'configs/.env.mainnet'))
    info = HyperliquidInfoClient(base_url=base_url, use_proxy=bool(hl.get('use_proxy', False)),
                                 timeout_seconds=int(hl.get('timeout_seconds', 10)))
    account = HyperliquidAccountClient(info, creds.account_address)
    now_ms = int(time.time() * 1000)
    fs = store.load()
    missing = fs is None
    snapshot = live_snapshot(account)
    fs = fs or FsmState(state=snapshot['state'], lev_entry=snapshot['entry'] or None)
    warnings, errors = [], []
    action, reb_plan, exec_note, sl = HOLD, None, '无动作', {'present': None, 'oid': fs.sl_oid}
    base, prev, close, prev_ema, ema, bar_ms = [], None, None, None, None, None
    price = 0.
    try:
        price = finite(info.all_mids().get(SYMBOL), '实时价格', positive=True)
    except Exception as exc:
        errors.append(str(exc))
    cache = ((cfg.get('scan') or {}).get('kline_cache') or {}).get('dir', 'data/cache/klines')
    try:
        base, prev, close, prev_ema, ema, bar_ms = _signals(info, p, cache, now_ms)
    except Exception as exc:
        errors.append(str(exc))
    changed, protected_before = False, False
    order_error = None
    try:
        if live:
            rules = ExchangeRulesBook(info.meta()).get(SYMBOL)
            tol = max(float(rules.step_size) * 1e-4, 1e-12)
            if fs.pending_order is None:
                changed = _observe_stop_exit(account, fs, snapshot, store, now_ms, tol)
            if not missing and fs.state == FLAT and snapshot['state'] == LEVERED and fs.pending_order is None:
                raise RuntimeError('无已记录入场意图的意外多仓；保护后需人工对账')
            order_error = _ordinary_order_error(account, fs)
            if order_error:
                errors.append(order_error)
        if snapshot['state'] == LEVERED and not _positive(fs.lev_entry):
            if missing or (fs.pending_order and fs.pending_order['action'] == TO_LEVER):
                fs.lev_entry = snapshot['entry']
            else:
                raise RuntimeError('持仓缺少真实入场锚')
        if live and snapshot['qty'] > 0:
            protect_fs = replace(fs, lev_entry=snapshot['entry']) if fs.state == FLAT else fs
            sl = maintain_stop(account, creds, base_url, info, protect_fs, p, snapshot, warnings)
            if protect_fs is not fs:
                fs.sl_oid, fs.sl_trigger, fs.sl_size = protect_fs.sl_oid, protect_fs.sl_trigger, protect_fs.sl_size
                fs.protection_error = protect_fs.protection_error
            protected_before = sl['present'] is True

        if bar_ms is not None:
            interval = _interval_to_ms(p['base_interval'])
            if missing:
                fs.last_bar_ms = bar_ms - interval
                if snapshot['state'] == FLAT:
                    fs.flat_entry = fs.flat_low = close
            elif fs.last_bar_ms is None:
                errors.append('旧状态缺少 K线游标；保护模式，需显式 resync')
            if fs.last_bar_ms is not None:
                for row in base:
                    if (int(row[0]) > fs.last_bar_ms and fs.effective_ms is not None
                            and int(row[0]) + interval <= fs.effective_ms
                            and int(row[0]) + interval <= now_ms):
                        fs.last_bar_ms = int(row[0])
                n_new = sum(int(r[0]) > fs.last_bar_ms and int(r[0]) + interval <= now_ms for r in base)
                if fs.last_bar_ms > bar_ms or bar_ms - fs.last_bar_ms > interval or n_new > 1:
                    errors.append('GAP/未来游标：冻结历史决策与再平衡，需显式 resync')
                elif n_new == 1 and not changed and not errors:
                    if snapshot['state'] == FLAT:
                        if not _positive(fs.flat_entry) or not _positive(fs.flat_low):
                            raise RuntimeError('空仓退出锚缺失；禁止用现价补造')
                        fs.flat_low = min(fs.flat_low, close)
                    action = decide(snapshot['state'], prev, close, ema, flat_entry=fs.flat_entry,
                                    flat_low=fs.flat_low, lev_entry=fs.lev_entry,
                                    tp=p['tp'], sl=p['sl'], naked_stop=p['naked_stop'],
                                    prev_daily_ema21=prev_ema)
                    action = _cold_start_action(p['cold_start'], snapshot['state'], missing, close, ema) or action
                    if snapshot['state'] == LEVERED and action == HOLD:
                        if needs_rebalance(now_ms, fs.last_reb_key, p['rebalance_seconds']):
                            reb_plan = rebalance_order(snapshot['notional'], snapshot['equity'], price,
                                leverage=p['leverage'], band=p['rebalance_band'],
                                min_change_usd=p['rebalance_min_change_usd'])
                            if reb_plan is None:
                                fs.last_reb_key = period_key(now_ms, p['rebalance_seconds'])
                        if fs.last_reb_key is None:
                            fs.last_reb_key = period_key(now_ms, p['rebalance_seconds'])

        if fs.pending_retreat and snapshot['qty'] > 0:
            action, reb_plan = TO_FLAT, None
            warnings.append('撤退未完成 → 只允许补撤退，不再加仓')
        if fs.pending_order is not None:
            action, reb_plan = fs.pending_order['action'], None
        wants_order = fs.pending_order is not None or action != HOLD or reb_plan is not None
        may_exit = live and action == TO_FLAT and not order_error
        can_recover = live and fs.pending_order is not None and not order_error
        if snapshot['equity'] <= 0:
            errors.append('权益读数 ≤0；禁止增加敞口(fail-closed)')
        increases = action == TO_LEVER or (reb_plan and reb_plan[0] == 'buy') or (
            fs.pending_order and fs.pending_order['side'] == 'buy')
        if live and increases and snapshot['qty'] > 0 and not protected_before:
            errors.append('原有多仓未确认唯一保护，禁止加仓')
        can_trade = not errors or may_exit or can_recover
        if live and wants_order and can_trade and _positive(price) and (snapshot['equity'] > 0 or may_exit):
            if increases and snapshot['qty'] > 0 and not protected_before:
                raise RuntimeError('加仓被未保护仓位阻断')
            execution_before = fs.last_execution
            exec_note, snapshot = _execute(info, creds, base_url, account, action, reb_plan, fs, p,
                equity=snapshot['equity'], price=price, close=close, warnings=warnings,
                store=store, snapshot=snapshot, now_ms=now_ms, bar_ms=bar_ms, ema=ema,
                allow_submit=not errors or may_exit)
            changed = changed or fs.last_execution is not execution_before
        elif not live:
            exec_note = f'[report_only] 将执行 {action}' if action != HOLD else '[report_only] 无动作'
            if snapshot['qty'] > 0 and _positive(fs.lev_entry):
                exec_note += f" · 将挂 reduce-only SL @{fs.lev_entry*(1-p['naked_stop']):g}"
        if live and not errors and fs.pending_order is None and bar_ms is not None:
            if not changed:
                fs.last_bar_ms = bar_ms
            elif fs.effective_ms is not None:
                for row in base:
                    if (fs.last_bar_ms is not None and int(row[0]) > fs.last_bar_ms
                            and int(row[0]) + interval <= min(now_ms, fs.effective_ms)):
                        fs.last_bar_ms = int(row[0])
            if fs.last_bar_ms == bar_ms:
                fs.ema_i, fs.c_i = ema, close
    except Exception as exc:
        errors.append(f'{type(exc).__name__}: {exc}')
    finally:
        if live:
            # Unknown POST results still require a NEW position snapshot and protection.
            try:
                snapshot = live_snapshot(account)
                if snapshot['qty'] > 0 and (fs.state == FLAT or not _positive(fs.lev_entry)):
                    protect_fs = replace(fs, lev_entry=snapshot['entry'])
                    sl = maintain_stop(account, creds, base_url, info, protect_fs, p, snapshot, warnings)
                    fs.sl_oid, fs.sl_trigger, fs.sl_size = protect_fs.sl_oid, protect_fs.sl_trigger, protect_fs.sl_size
                    fs.protection_error = protect_fs.protection_error
                else:
                    sl = maintain_stop(account, creds, base_url, info, fs, p, snapshot, warnings)
                after_protection = live_snapshot(account)
                if after_protection['qty'] != snapshot['qty']:
                    errors.append('保护维护期间仓位发生变化；停止决策，下一拍恢复真实成交')
                snapshot = after_protection
            except Exception as exc:
                snapshot = None
                sl = {'present': False, 'oid': fs.sl_oid, 'error': str(exc)}
            if sl.get('error') or sl['present'] is False:
                errors.append('SL/真仓保护未确认:' + str(sl.get('error') or fs.protection_error))
            fs.updated_ms = int(time.time() * 1000)
            if (not missing or fs.pending_order or (snapshot and snapshot['qty'] > 0)
                    or (not errors and fs.last_bar_ms is not None)):
                store.save(fs)

    if snapshot is None:
        raise TickError('🚨 动作后账户真值未知；未写旧仓位快照，未撤旧保护。\n' + '\n'.join(errors))
    if live and snapshot['equity'] > 0:
        try:
            path = ex.get('nav_store', str(store.path.parent / 'nav_snapshots.jsonl'))
            NavSnapshotStore(path).append(ts=int(time.time() * 1000), nav=snapshot['equity'],
                notional=snapshot['notional'], price=price or None, state=snapshot['state'])
        except Exception as exc:
            warnings.append(f'NAV快照落库失败:{exc}')
    if snapshot['qty'] > 0:
        alert = risk_guard.liq_alert(price, snapshot['liq'], warn_distance_pct=p['liq_warn_distance_pct'])
        if alert:
            warnings.append(alert)
        if base and fs.effective_ms is not None:
            lows = [float(r[3]) for r in base if int(r[0]) >= fs.effective_ms]
            if lows:
                low_alert = risk_guard.liq_alert(min(lows), snapshot['liq'], warn_distance_pct=p['liq_warn_distance_pct'])
                if low_alert:
                    warnings.append('区间最低价风险回顾(非连续监控):' + low_alert)
    warnings.extend('🚨 ' + e for e in errors)
    out = reporting.render_status(dt_str=time.strftime('%Y-%m-%d %H:%M:%S UTC', time.gmtime(now_ms / 1000)),
        state=snapshot['state'], action=action, close=close or price, daily_ema21=ema,
        equity=snapshot['equity'], notional=snapshot['notional'], liq_price=snapshot['liq'],
        dist_to_liq=risk_guard.distance_to_liq_pct(price, snapshot['liq']), flat_entry=fs.flat_entry,
        flat_low=fs.flat_low, lev_entry=fs.lev_entry, entry_px=snapshot['entry'], unrealized_pnl=snapshot['upnl'],
        leverage=p['leverage'], tp=p['tp'], sl=p['sl'], naked_stop=p['naked_stop'], rebalance_note='',
        exec_note=exec_note, warnings=warnings, sl_present=sl['present'], sl_oid=sl['oid'])
    if live and errors:
        raise TickError(out)
    return out


def main(argv=None):
    ap = argparse.ArgumentParser(description='hl-btc-lever V-D 引擎；默认只读预览')
    ap.add_argument('--config', default='configs/config.yaml')
    ap.add_argument('--execute', action='store_true')
    args = ap.parse_args(argv)
    try:
        print(run_once(args.config, execute=args.execute))
        return 0
    except Exception as exc:
        print(f'🚨 {exc}')
        return 2


if __name__ == '__main__':
    sys.exit(main())
