"""V-D 状态机引擎主循环(每 15m;LEVERED 态每 1h 再平衡)。

设计:**状态由实盘持仓派生 + store 只存锚点**,彻底避免 store 与实盘 desync——
  actual_state = 有 BTC 多仓 → LEVERED;无仓 → FLAT。
  store 存交易所无法恢复的锚点(lev_entry / flat_entry / flat_low / last_reb_key);
  靠「上次观测态」检测进场转移来设锚(进 LEVERED 设 lev_entry,进 FLAT 设 flat_entry/flat_low)。
  rebalance 不改 lev_entry(naked_stop 锚 = 进 LEVERED 成交价,不随再平衡移动,同回测)。

默认 report_only(不下单,只打印将执行的动作)。--execute + execution_target=mainnet 才真下单。
K 线五道防线由 hl_info.klines_cached 保住;日线 EMA21 缺失 → fail-closed 维持当前态。
"""
from __future__ import annotations

import argparse
import sys
import time
from pathlib import Path
from typing import Any, Dict, Optional

from exchange.hl_info import HyperliquidInfoClient
from exchange.hl_account import HyperliquidAccountClient
from exchange.credentials import load_mainnet_credentials
from strategy.state_machine import decide, LEVERED, FLAT, HOLD, TO_FLAT, TO_LEVER
from strategy.rebalance import needs_rebalance, period_key, rebalance_order
from strategy.ema import daily_ema21_pair
from bot.config import load_config
from bot.state_store import StateStore, FsmState, NavSnapshotStore
from bot import risk_guard, reporting


SYMBOL = "BTC"


def _f(x: Any, default: float = 0.0) -> float:
    try:
        return float(x)
    except (TypeError, ValueError):
        return default


def _strategy_params(cfg: Dict[str, Any]) -> Dict[str, Any]:
    s = cfg.get("strategy", {}) or {}
    return {
        "leverage": _f(s.get("leverage"), 2.0),
        "tp": _f(s.get("tp"), 0.04),
        "sl": _f(s.get("sl"), 0.03),
        "naked_stop": _f(s.get("naked_stop"), 0.05),
        "rebalance_seconds": int(s.get("rebalance_seconds", 3600)),
        "rebalance_band": _f(s.get("rebalance_band"), 0.0),
        "rebalance_min_change_usd": _f(s.get("rebalance_min_change_usd"), 0.0),
        "ema_period": int(s.get("ema_period", 21)),
        "ema_interval": str(s.get("ema_interval", "1d")),
        "base_interval": str(s.get("base_interval", "15m")),
        "mmr": _f(s.get("mmr"), 0.0125),  # HL Tier1 真实(P0 gate-1);回测口径 0.005
        "liq_warn_distance_pct": _f(s.get("liq_warn_distance_pct"), 0.15),
        "klines_base_limit": int(s.get("klines_base_limit", 100)),
        "klines_ema_limit": int(s.get("klines_ema_limit", 60)),
        "dust_notional_usd": _f(s.get("dust_notional_usd"), 1.0),
        "cold_start": str(s.get("cold_start", "ema_conditional")),
    }


def _closed_bars(klines):
    """剔除 forming 末根,返回最后两根【已收盘】base K 的 (open_ms, close)。"""
    closed = klines[:-1] if len(klines) >= 1 else []
    if len(closed) < 2:
        return None, None, None, None
    try:
        prev_open = int(float(closed[-2][0]))
        open_ms = int(float(closed[-1][0]))
    except (TypeError, ValueError, IndexError):
        return None, None, None, None
    return prev_open, _f(closed[-2][4]), open_ms, _f(closed[-1][4])


def _closed_closes(klines):
    """兼容旧单测/调用:返回最后两根已收 base K 收盘价。"""
    _prev_open, prev_close, _open_ms, close = _closed_bars(klines)
    return prev_close, close


def _positive(x: Optional[float]) -> bool:
    return x is not None and isinstance(x, (int, float)) and x == x and x > 0.0


def _store_core(fs: FsmState):
    return (
        fs.state, fs.lev_entry, fs.flat_entry, fs.flat_low, fs.last_reb_key,
        fs.sl_oid, fs.sl_trigger, fs.sl_size, fs.pending_retreat,
    )


def _recent_sl_exit_fill_price(account, oid, since_ms: Optional[int], now_ms: int,
                               warnings) -> Optional[float]:
    """SL 触发单已成交后,用真实 fill 均价修正 flat_entry。失败只告警并回退 close/price。"""
    if oid is None:
        return None
    lookback_ms = 7 * 24 * 60 * 60 * 1000
    start_ms = int(since_ms) if since_ms else int(now_ms - lookback_ms)
    start_ms = max(0, start_ms - 60 * 60 * 1000)
    try:
        fills = account.user_fills_by_time(start_ms, int(now_ms + 60_000))
    except Exception as exc:  # noqa: BLE001 - fill 回查失败不能阻断 reconcile
        warnings.append(f"SL 触发成交价回查失败(用 close/price 兜底):{exc}")
        return None

    total_px_sz = 0.0
    total_sz = 0.0
    oid_s = str(oid)
    for f in fills or []:
        if str(f.get("coin")) != SYMBOL or str(f.get("oid")) != oid_s:
            continue
        px = _f(f.get("px")) or _f(f.get("avgPx")) or _f(f.get("price"))
        if px <= 0:
            continue
        sz = _f(f.get("sz")) or 1.0
        total_px_sz += px * sz
        total_sz += sz
    if total_sz > 0:
        return total_px_sz / total_sz

    warnings.append(f"SL 触发单 oid{oid} 已消失但未查到成交价 → flat_entry 用 close/price 兜底")
    return None


def _cold_start_action(mode: str, actual_state: str, store_missing: bool,
                       close: Optional[float], daily_ema21: Optional[float]) -> Optional[str]:
    """无 store + 无持仓的冷启动入场策略。

    - ema_conditional:价 ≥ 日线 EMA21 才开 2x;否则保持 FLAT 等正常 TP/SL 再入场。
    - always_levered:无条件开 2x(仍要求价格可用;EMA 缺失不阻断)。
    - flat/none:显式保持 FLAT。
    """
    if not store_missing or actual_state != FLAT or not _positive(close):
        return None
    m = str(mode or "ema_conditional").lower()
    if m == "always_levered":
        return TO_LEVER
    if m == "ema_conditional" and _positive(daily_ema21):
        assert close is not None and daily_ema21 is not None
        close_f = float(close)
        ema_f = float(daily_ema21)
        if close_f >= ema_f:
            return TO_LEVER
    return None


def run_once(config_path: str = "configs/config.yaml", execute: bool = False) -> str:
    cfg = load_config(config_path)
    p = _strategy_params(cfg)
    hl = cfg.get("hyperliquid", {}) or {}
    ex = cfg.get("execution", {}) or {}
    base_url = hl.get("base_url", "https://api.hyperliquid.xyz")
    use_proxy = bool(hl.get("use_proxy", False))
    env_path = ex.get("mainnet_env", "configs/.env.mainnet")
    store_path = ex.get("state_store", "data/fsm_state.json")
    nav_store_path = ex.get("nav_store", str(Path(store_path).parent / "nav_snapshots.jsonl"))
    cache_dir = (((cfg.get("scan") or {}).get("kline_cache") or {}).get("dir")) or "data/cache/klines"
    live = bool(execute) and str(ex.get("execution_target", "none")).lower() == "mainnet"

    creds = load_mainnet_credentials(env_path)
    info = HyperliquidInfoClient(base_url=base_url, use_proxy=use_proxy,
                                 timeout_seconds=int(hl.get("timeout_seconds", 10)))
    account = HyperliquidAccountClient(info, creds.account_address)

    # --- 取数(五道防线在 klines_cached) ---
    kl_base = info.klines_cached(SYMBOL, interval=p["base_interval"], limit=p["klines_base_limit"], cache_dir=cache_dir)
    kl_ema = info.klines_cached(SYMBOL, interval=p["ema_interval"], limit=p["klines_ema_limit"], cache_dir=cache_dir)
    prev_open_ms, prev_close, open_ms, close = _closed_bars(kl_base)
    prev_d_ema, d_ema = daily_ema21_pair(kl_ema, prev_open_ms, open_ms, period=p["ema_period"])
    mids = info.all_mids()
    price = _f(mids.get(SYMBOL)) or (close or 0.0)
    now_ms = int(time.time() * 1000)

    # --- 实盘持仓 + 权益 ---
    st_raw = account.user_state()
    positions = account.positions(st_raw)
    # U 本位真 NAV:统一账户下 perp accountValue 漏掉未质押 free spot USDC,仓位偏离 2x 时会腰斩级
    # 低估(坑#4)→ 用 equity_nav(perp_av + free spot)。FLAT/满仓/半仓/纯永续四情形均正确无重复计。
    equity = account.equity_nav(st_raw)
    btc = next((q for q in positions if q.get("symbol") == SYMBOL), None)
    cur_notional = _f(btc.get("notional_usdt")) if btc else 0.0
    pos_qty = _f(btc.get("quantity")) if btc else 0.0
    liq_price = _f(btc.get("liquidation_price")) if btc else 0.0
    entry_px = _f(btc.get("entry_price")) if btc else 0.0
    upnl = _f(btc.get("unrealized_pnl")) if btc else 0.0
    btc_direction = str(btc.get("direction") or "").upper() if btc else ""
    invalid_position = bool(btc and cur_notional > p["dust_notional_usd"] and btc_direction != "LONG")
    actual_state = LEVERED if cur_notional > p["dust_notional_usd"] and not invalid_position else FLAT

    # --- 载入/初始化锚点 store(state=上次观测态,用于检测进场转移) ---
    store = StateStore(store_path)
    loaded_fs = store.load()
    store_missing = loaded_fs is None
    fs = loaded_fs or FsmState(state=actual_state)
    warnings = []
    if invalid_position:
        warnings.append(f"检测到 BTC {btc_direction or 'UNKNOWN'} 非多头持仓,策略只允许 LONG/FLAT → 本 tick 跳过(fail-closed)")
    store_start = _store_core(fs)

    # 进场转移检测 → 设锚
    if actual_state == LEVERED and fs.state != LEVERED:
        fs.lev_entry = entry_px or price            # 进 LEVERED:锚=成交价(交易所 entry 近似)
    if actual_state == FLAT and fs.state != FLAT:
        # 若 resting SL 盘中成交,下一拍只能从持仓看到 FLAT;flat_entry 必须回查真实成交价,
        # 不能用这一拍 close/mark 代替,否则会漂移后续 TP 回补锚点。
        fill = _recent_sl_exit_fill_price(account, fs.sl_oid, fs.updated_ms, now_ms, warnings) if live else None
        exit_px = fill or close or price
        fs.flat_entry = exit_px                     # 进 FLAT:锚=清仓价
        fs.flat_low = exit_px
    if actual_state == LEVERED and not fs.lev_entry:
        fs.lev_entry = entry_px or price            # 冷启动已有仓:补锚
    if actual_state == FLAT and not fs.flat_entry:
        fs.flat_entry = close or price
        fs.flat_low = close or price
    # FLAT 期跟踪最低收盘(SL 锚)
    if actual_state == FLAT and close and fs.flat_low:
        fs.flat_low = min(fs.flat_low, close)
    if actual_state == FLAT and fs.pending_retreat:
        fs.pending_retreat = False          # 真仓已归零,撤退完成(L-01)
    fs.state = actual_state

    # --- 决策 ---
    price_ready = _positive(prev_close) and _positive(close)
    signal_ready = price_ready and _positive(d_ema) and (
        actual_state != LEVERED or _positive(prev_d_ema)
    )
    if invalid_position:
        action = HOLD
    else:
        action = decide(actual_state, prev_close, close, d_ema,
                        flat_entry=fs.flat_entry, flat_low=fs.flat_low, lev_entry=fs.lev_entry,
                        tp=p["tp"], sl=p["sl"], naked_stop=p["naked_stop"],
                        prev_daily_ema21=prev_d_ema)
        cold_action = _cold_start_action(p["cold_start"], actual_state, store_missing, close, d_ema)
        if action == HOLD and cold_action is not None:
            action = cold_action
            warnings.append(f"冷启动策略 {p['cold_start']} → 首次入场 2x")
        # L-01:上一 tick 的撤退未完成(零成交/部分成交/执行中断)→ 补撤退。
        # cross_dn 边沿已过不会重发,这里靠持久化意图重试;真仓 FLAT 时已在上方清零。
        if action == HOLD and actual_state == LEVERED and fs.pending_retreat:
            action = TO_FLAT
            warnings.append("⚠️ 上一 tick 撤退未完成(残仓仍在)→ 本 tick 补撤退")

    # --- 再平衡判定(仅 LEVERED 持仓;HOLD 时维持/恢复 2x 敞口) ---
    reb_note = ""
    reb_plan = None  # (side, sz, delta_usd)
    if signal_ready and actual_state == LEVERED and action == HOLD:
        # (L-04)原「初始/恢复开仓到 2x」分支不可达已删:actual_state==LEVERED 蕴含
        # notional>dust;FLAT 态入场由 TP/SL/cold_start 覆盖,部分成交由本再平衡补齐。
        if needs_rebalance(now_ms, fs.last_reb_key, p["rebalance_seconds"]):
            reb_plan = rebalance_order(cur_notional, equity, price, leverage=p["leverage"],
                                       band=p["rebalance_band"], min_change_usd=p["rebalance_min_change_usd"])
            reb_note = (f"周期边界再平衡 → {reb_plan[0]} {reb_plan[2]:+.0f}U" if reb_plan
                        else "周期边界:杠杆在 band 内,免调")
        if actual_state == LEVERED:
            fs.last_reb_key = period_key(now_ms, p["rebalance_seconds"])

    # --- 强平告警(仅 LEVERED) ---
    if actual_state == LEVERED:
        alert = risk_guard.liq_alert(price, liq_price, warn_distance_pct=p["liq_warn_distance_pct"])
        if alert:
            warnings.append(alert)
    if equity <= 0 and actual_state == LEVERED:
        warnings.append("权益读数 ≤0,异常 — 本 tick 不执行(fail-closed)")

    # --- 执行 ---
    exec_note = ""
    sl_present: Optional[bool] = None   # None=report_only/将挂;True=resting 已就位;False=LEVERED 但缺失
    sl_oid: Optional[int] = None
    fail_closed = invalid_position or not signal_ready or (equity <= 0 and actual_state == LEVERED)
    executed_live = False
    if invalid_position:
        exec_note = "异常持仓方向 → 维持当前态不动作(fail-closed)"
    elif not signal_ready:
        exec_note = "日线EMA21/价格未预热或缺失 → 维持当前态不动作(fail-closed)"
    elif equity <= 0 and actual_state == LEVERED:
        exec_note = "权益读数 ≤0 → 维持当前态不动作(fail-closed)"   # L-06:显式分支,不再靠告警字符串匹配
    elif not live:
        if action != HOLD:
            exec_note = f"[report_only] 将执行 {action}"
        elif reb_plan:
            exec_note = f"[report_only] 将再平衡 {reb_plan[0]} {abs(reb_plan[1]):.5f} BTC ({reb_plan[2]:+.0f}U)"
        else:
            exec_note = "[report_only] 无动作"
        if actual_state == LEVERED and _positive(fs.lev_entry):
            exec_note += f" · 将挂 reduce-only SL @{fs.lev_entry*(1-p['naked_stop']):,.0f}(sz~{pos_qty:.5f})"
    else:
        if action == TO_FLAT:
            fs.pending_retreat = True       # L-01:先持久化撤退意图;真仓归零/全平确认后清零
        try:
            exec_note = _execute(info, creds, base_url, account, action, reb_plan, fs, p,
                                 equity=equity, price=price, close=close, warnings=warnings)
        except Exception:
            if action == TO_FLAT:
                # 执行中断也不能吞掉边沿信号:保住 pending_retreat 再抛(下 tick 补撤退)。
                fs.updated_ms = now_ms
                store.save(fs)
            raise
        executed_live = True

    # 盘中实时 naked_stop:保护单维护是执行层保险,不能被 EMA/K 线信号 fail-closed 一起挡掉。
    # 离散交易动作没执行时传 HOLD,避免 reconcile 误以为本 tick 已经改仓。
    if live and not invalid_position:
        sl = _reconcile_sl_trigger(account, creds, base_url, info, fs, p,
                                   action=action if executed_live else HOLD,
                                   reb_executed=(reb_plan is not None and executed_live),
                                   actual_state=actual_state, pos_qty=pos_qty,
                                   cur_notional=cur_notional, price=price,
                                   dust=p["dust_notional_usd"], warnings=warnings)
        sl_present, sl_oid = sl["present"], sl["oid"]

    store_changed = _store_core(fs) != store_start
    if live and not invalid_position and (not fail_closed or store_changed):
        fs.updated_ms = now_ms
        if signal_ready:
            fs.ema_i = d_ema   # 当前日线 EMA21(供 dashboard 复算下穿触发/价差)
            fs.c_i = close     # 当前收盘价
        store.save(fs)

    # NAV 时序落库:无论动作/是否 fail_closed,只要拿到有效权益(equity>0)就记一行,
    # 供 dashboard 画密集账户净值曲线(FLAT/LEVERED 态 NAV 同样有意义)。纯遥测 →
    # fail-open:落库异常仅丢一个点,绝不可阻断交易。
    if live and equity > 0:
        try:
            NavSnapshotStore(nav_store_path).append(
                ts=now_ms, nav=equity, notional=cur_notional,
                price=price or None, state=actual_state,
            )
        except Exception as exc:  # noqa: BLE001 - 遥测落库失败不可阻断交易
            warnings.append(f"NAV 快照落库失败(忽略): {exc}")

    # --- 渲染 ---
    dt_str = time.strftime("%Y-%m-%d %H:%M:%S UTC", time.gmtime(now_ms / 1000))
    dist = risk_guard.distance_to_liq_pct(price, liq_price)
    out = reporting.render_status(
        dt_str=dt_str, state=actual_state, action=action, close=close or 0.0, daily_ema21=d_ema,
        equity=equity, notional=cur_notional, liq_price=liq_price, dist_to_liq=dist,
        flat_entry=fs.flat_entry, flat_low=fs.flat_low, lev_entry=fs.lev_entry,
        entry_px=entry_px, unrealized_pnl=upnl, leverage=p["leverage"],
        tp=p["tp"], sl=p["sl"], naked_stop=p["naked_stop"],
        rebalance_note=reb_note, exec_note=exec_note, warnings=warnings,
        sl_present=sl_present, sl_oid=sl_oid,
    )
    return out


def _execute(info, creds, base_url, account, action, reb_plan, fs: FsmState, p, *, equity, price, close, warnings) -> str:
    """真下单(live)。返回执行说明。失败抛错由调用方/cron 捕获。

    (L-06)fail-closed 拦截全部由调用点的显式分支完成,此处不再做告警字符串匹配。
    """
    # 无下单意图(HOLD 且无再平衡)→ 短路返回,不构造下单 client、不发网络请求。
    # 韧性:常态 FLAT/LEVERED·HOLD tick 不再依赖第二次 HL API 连接,瞬时超时不会把"无动作"崩成 script failed。
    if action == HOLD and reb_plan is None:
        return "无动作"
    from exchange.hl_exchange import HyperliquidExchangeClient
    from exchange.exchange_rules import ExchangeRulesBook, floor_to_step, HL_MIN_NOTIONAL
    xchg = HyperliquidExchangeClient(creds, base_url)
    # 下单 size 必须按 szDecimals 取整(SDK 对未取整 size 直接拒单);名义额须 ≥ HL $10 下限。
    rules = ExchangeRulesBook(info.meta()).get(SYMBOL)
    min_notional = float(HL_MIN_NOTIONAL)

    def _round_sz(sz: float) -> float:
        return float(floor_to_step(abs(sz), rules.step_size))

    L = p["leverage"]
    if action == TO_FLAT:
        resp = xchg.market_close(SYMBOL)              # 全平持 U → FLAT(零成交已在 market_close 抛错)
        fill = _f(resp.get("avgPrice")) or close or price
        # (L-01)成交校验:重读真仓;残仓 > dust 说明只部分成交 → 不置 FLAT 锚、保留
        # pending_retreat,下一 tick 补撤退(该 tick 也不会再平衡回 2x,因 action=TO_FLAT)。
        try:
            st2 = account.user_state()
            btc2 = next((q for q in account.positions(st2) if q.get("symbol") == SYMBOL), None)
            residual = _f(btc2.get("notional_usdt")) if btc2 else 0.0
        except Exception as exc:  # noqa: BLE001 - 重读失败按最坏情况处理:不置 FLAT 锚
            warnings.append(f"⚠️ 全平后重读真仓失败({exc})→ 保守视为未平尽,下 tick 补撤退")
            return f"已发全平单(成交 {fill:.1f}),但真仓未确认 → 保留撤退意图"
        if residual > p["dust_notional_usd"]:
            warnings.append(f"⚠️ 全平只部分成交,残仓 ~${residual:.0f} → 不置 FLAT 锚,下 tick 补撤退")
            return f"部分成交(残仓 ~${residual:.0f})→ 撤退未完成"
        fs.pending_retreat = False
        fs.state = FLAT
        fs.flat_entry = fill
        fs.flat_low = fill
        return f"已全平 → FLAT(成交 {fill:.1f})"
    if action == TO_LEVER:
        sz = _round_sz((L * equity) / price)
        if sz * price < min_notional:
            return f"买回名义 ${sz*price:.2f} < HL最小 ${min_notional:.0f} → 跳过(权益过小)"
        xchg.update_leverage(SYMBOL, int(round(L)))
        resp = xchg.market_open(SYMBOL, True, sz)     # 买回 2.0x → LEVERED
        fill = _f(resp.get("avgPrice")) or price
        fs.state = LEVERED
        fs.lev_entry = fill
        filled_qty = _f(resp.get("executedQty"))       # (L-05)按实际成交量对账
        note = ""
        if filled_qty and filled_qty < sz * 0.999:
            note = f";部分成交 {filled_qty:.5f}/{sz:.5f},下一 tick 再平衡补齐"
        return f"已买回 {L:.1f}x(名义 ~${sz*price:.0f},成交 {fill:.1f}{note})"
    if reb_plan is not None:
        side, raw_sz, delta = reb_plan
        sz = _round_sz(raw_sz)
        if sz * price < min_notional:                 # 碎单 < HL $10 → 免调(避免拒单崩 cron)
            return f"再平衡名义 ${sz*price:.2f} < HL最小 ${min_notional:.0f} → 免调(碎单)"
        if side == "buy":
            if fs.lev_entry is None:                  # 初始/恢复开仓 → 同时设 lev_entry
                xchg.update_leverage(SYMBOL, int(round(L)))
            resp = xchg.market_open(SYMBOL, True, sz)
            if fs.lev_entry is None:
                fs.lev_entry = _f(resp.get("avgPrice")) or price
        else:
            resp = xchg.market_close(SYMBOL, sz)      # 减仓(reduce-only 语义由 close 提供)
        filled_qty = _f(resp.get("executedQty"))       # (L-05)部分成交注记;缺口由下一边界补齐
        note = ""
        if filled_qty and filled_qty < sz * 0.999:
            note = f";部分成交 {filled_qty:.5f}/{sz:.5f}"
        return f"已再平衡 {side} {abs(sz):.5f} BTC ({delta:+.0f}U{note})"
    return "无动作"


def _reconcile_sl_trigger(account, creds, base_url, info, fs: FsmState, p, *,
                          action, reb_executed, actual_state, pos_qty, cur_notional,
                          price, dust, warnings) -> Dict[str, Any]:
    """盘中实时 naked_stop:维护 LEVERED 期挂在 HL 的 reduce-only SL 触发单(执行层,不进 decide())。

    不变量:LEVERED ⇔ 恰有一张 reduce-only 卖出 SL 触发单 @ lev_entry×(1−ns)、size=仓位;FLAT ⇔ 无。
    真值源 = 交易所 open_sl_triggers(HL 无订单状态查询,成交/撤销即消失 → fail-closed 友好)。
      - 无匹配 → 补挂(自愈);size 漂移/价漂移/孤儿 → 先挂新后撤旧;FLAT → 撤所有、清锚。
      - 补挂失败不崩 tick:loud 告警、sl_oid=None、下 tick 重试;收盘 stop_dn(decide 保留)兜底覆盖。
    成交免检测:SL 触发单盘中成交 → 下 tick 持仓=FLAT → 引擎照常设 FLAT 锚 + 本函数清残锚(与现有哲学同)。

    只读 open_sl_triggers 走既有 info 传输(廉价);仅在真正 place/cancel 时才惰性建 SDK Exchange
    客户端(保住常态 HOLD tick 不付第二次下单连接的成本)。返回 {present, oid} 供卡片渲染。
    """
    ns = p["naked_stop"]
    # 动作后持仓可能变更 → 以交易所真值重判生效态/仓位;常态 HOLD 复用 tick 起始读数(省一次查询)。
    eff_state, eff_qty = actual_state, pos_qty
    if action != HOLD or reb_executed:
        try:
            st2 = account.user_state()
            pos2 = account.positions(st2)
            btc2 = next((q for q in pos2 if q.get("symbol") == SYMBOL), None)
            n2 = _f(btc2.get("notional_usdt")) if btc2 else 0.0
            dir2 = str(btc2.get("direction") or "").upper() if btc2 else ""
            eff_state = LEVERED if (n2 > dust and dir2 == "LONG") else FLAT
            eff_qty = _f(btc2.get("quantity")) if btc2 else 0.0
        except Exception as exc:  # noqa: BLE001 - 重读失败不阻断,退回 tick 起始读数
            warnings.append(f"SL 维护:动作后重读持仓失败(用起始读数):{exc}")

    try:
        triggers = account.open_sl_triggers(SYMBOL)
    except Exception as exc:  # noqa: BLE001 - 读挂单失败 → 本 tick 不维护,下 tick 重试
        warnings.append(f"SL 维护:读取挂单失败(跳过本 tick):{exc}")
        return {"present": None, "oid": fs.sl_oid}

    _xc: Dict[str, Any] = {}
    def xchg():
        if "x" not in _xc:
            from exchange.hl_exchange import HyperliquidExchangeClient
            _xc["x"] = HyperliquidExchangeClient(creds, base_url)
        return _xc["x"]

    def _cancel(oid) -> None:
        try:
            xchg().cancel(SYMBOL, int(oid))
        except Exception as exc:  # noqa: BLE001 - 撤单失败不吞,告警续行
            warnings.append(f"SL 维护:撤单 oid{oid} 失败:{exc}")

    # ---------- FLAT:任何残留 SL 都是孤儿(被触发成交 或 cross_dn 平掉)→ 全撤、清锚 ----------
    if eff_state != LEVERED:
        for t in triggers:
            _cancel(t.get("oid"))
        if triggers or fs.sl_oid is not None:
            fs.sl_oid = fs.sl_trigger = fs.sl_size = None
        return {"present": None, "oid": None}

    # ---------- LEVERED:维护恰一张 reduce-only SL @ lev_entry×(1−ns)、size=仓位 ----------
    if not _positive(fs.lev_entry) or not (eff_qty and eff_qty > 0):
        warnings.append("⚠️ LEVERED 但缺 lev_entry/仓位 → 无法维护 SL 挂单(下 tick 重试)")
        return {"present": False, "oid": None}

    want_px = fs.lev_entry * (1.0 - ns)
    tol_px = max(1.0, want_px * 0.002)      # 价匹配容差(~ 一两个 tick)
    tol_sz = max(eff_qty * 0.002, 1e-9)     # 量匹配容差(再平衡改仓位 → 超容差则重挂)
    match = next((t for t in triggers
                  if abs(t["trigger_px"] - want_px) <= tol_px
                  and t["sz"] > 0 and abs(t["sz"] - eff_qty) <= tol_sz), None)

    if match is not None:
        # 已就位:采纳真值、撤掉其余孤儿。
        fs.sl_oid = match.get("oid")
        fs.sl_trigger = match.get("trigger_px")
        fs.sl_size = match.get("sz")
        for t in triggers:
            if t.get("oid") != fs.sl_oid:
                _cancel(t.get("oid"))
        return {"present": True, "oid": fs.sl_oid}

    # 需(重)挂:先挂新,再撤所有旧单(size 陈旧/价漂移/孤儿)。
    from exchange.exchange_rules import ExchangeRulesBook, floor_to_step, round_price_for_side, HL_MIN_NOTIONAL
    try:
        rules = ExchangeRulesBook(info.meta()).get(SYMBOL)
    except Exception as exc:  # noqa: BLE001
        warnings.append(f"⚠️ SL 维护:读规则失败,补挂跳过(下 tick 重试):{exc}")
        return {"present": False, "oid": None}
    place_px = float(round_price_for_side(want_px, rules.sz_decimals, "SELL", "STOP_MARKET"))
    place_sz = float(floor_to_step(eff_qty, rules.step_size))
    notional_px = price if _positive(price) else want_px
    if place_sz <= 0 or place_sz * notional_px < float(HL_MIN_NOTIONAL):
        warnings.append(f"⚠️ SL 挂单名义 ${place_sz*notional_px:.2f} < HL最小 ${float(HL_MIN_NOTIONAL):.0f} → 跳过(碎单)")
        return {"present": False, "oid": None}
    try:
        resp = xchg().place_trigger(SYMBOL, is_buy=False, sz=place_sz,
                                    trigger_px=place_px, tpsl="sl", reduce_only=True)
        new_oid = resp.get("orderId")
    except Exception as exc:  # noqa: BLE001 - 补挂失败:不崩 tick,告警 + 兜底
        warnings.append(f"⚠️ SL 触发单补挂失败:{exc}(敞口暂无盘中保护,下 tick 重试;收盘 stop_dn 兜底)")
        fs.sl_oid = None
        return {"present": False, "oid": None}
    for t in triggers:                     # 先挂新后撤旧 → 无瞬时裸奔
        if t.get("oid") != new_oid:
            _cancel(t.get("oid"))
    fs.sl_oid = new_oid
    fs.sl_trigger = place_px
    fs.sl_size = place_sz
    return {"present": True, "oid": new_oid}


def main(argv=None):
    ap = argparse.ArgumentParser(description="hl-btc-lever V-D 状态机引擎(默认 report_only)")
    ap.add_argument("--config", default="configs/config.yaml")
    ap.add_argument("--execute", action="store_true", help="真下单(还需 execution_target=mainnet)")
    args = ap.parse_args(argv)
    out = run_once(args.config, execute=args.execute)
    print(out)
    return 0


if __name__ == "__main__":
    sys.exit(main())
