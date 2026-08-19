# hl-btc-lever 代码审查(2026-08-18)

审查范围:`strategy/`(状态机/再平衡/EMA)、`bot/`(引擎/持久化/风控/日报)、`exchange/`
(账户/下单/K 线防线)、`scripts/`、配置与测试。基线 = 当日 main(69 tests 全绿)。
每项发现均有**离线可执行复现**(零网络零下单),非目测。与回测口径的对照点
(再平衡 stale-key 立即调仓、flat_low 更新顺序)已逐一核对,**均与
`binance-backtest/scripts/btc_dual_bucket.py` 一致,无保真度漂移**。

> **状态:七项已全部落地修复**(用户授权后同日实施,记录见 `AGENTS.md` §7.4.1)。
> 85 tests 全绿(+16 新增);真账户 report_only 只读验证通过;提交版配置切 mainnet 后生产锁放行。
> 按 AGENTS §7.5,恢复 cron 前仍须实弹冒烟三路径(当前账户清空、执行暂停,本轮未做)。

## 发现清单

| 编号 | 级别 | 问题 | 位置 |
| --- | --- | --- | --- |
| L-01 | **P1** | `TO_FLAT` 全平**不确认成交**:`market_close` 零成交(resting)或部分成交时,引擎仍置 `fs.state=FLAT`、用 close 价设 `flat_entry`、播报「已全平」 | `bot/state_engine.py::_execute`、`exchange/hl_exchange.py::market_close` |
| L-02 | **P1** | **配置零校验、无生产锁**:`leverage: 20.0` 直接进 live;`naked_stop: "oops"` 被 `_f()` 静默换成默认值,掩盖配置损坏。对照 hl-btc-hodl 的 `production_lock` 硬断言,本仓什么都没有,而 AGENTS 的口径恰是「阈值真值以 config 为准」 | `bot/config.py`(22 行,无校验)、`bot/state_engine.py::_strategy_params` |
| L-03 | **P1**(按本仓 §5 铁律定级;实际触发概率低) | **fresh K 线带洞不校验**:防线 2 只在读缓存判 warm 时查连续性;HL 服务端返回的带洞数据经 `_merge_klines` 直接喂给信号层并写回缓存。下一 tick 判洞→全量重拉,若服务端持续缺根则**每 tick 都在喂洞**。消费端 `daily_ema21_series` / `_closed_bars` 也都不查连续性 | `exchange/hl_info.py::klines_cached/_merge_klines`、`strategy/ema.py`、`bot/state_engine.py::_closed_bars` |
| L-04 | P3 | 死分支:「初始/恢复开仓到 2x」要求 `notional<=dust`,但所在块要求 `actual_state==LEVERED`(即 `notional>dust`),**不可达**。FLAT 入场实际由 TP/SL/cold_start 覆盖,逻辑无缺口,但该分支的存在说明作者以为有一条实际不存在的自愈路径 | `bot/state_engine.py` 再平衡块 |
| L-05 | P3 | `market_open` 自己的 docstring 说「调用方一律以 executedQty 为准」,但 `TO_LEVER`/再平衡买入的调用方**都不读该字段**。部分成交→低于 2x,15 分钟内由 stale-key 再平衡自愈,后果有界 | `bot/state_engine.py::_execute` |
| L-06 | P3 | `_execute` 用 `any("fail-closed" in w)` 的**字符串匹配**挡执行,改一处告警文案就静默失效 | `bot/state_engine.py::_execute` 首行 |
| L-07 | P3 | `StateStore.load` 用 `FsmState(**raw)`,文件出现未知键即 TypeError 崩 tick(前向兼容:升级后回滚旧版会崩) | `bot/state_store.py::load` |

## L-01 详解(本轮最重要)

复现:`_unwrap_order_response` 对 resting 响应返回 `avgPrice=None`,`_execute` 里
`fill = _f(None)=0.0 or close or price` → 用 close 冒充成交价;部分成交时 `executedQty`
同样被无视。而 `market_open` **有**「did not fill 即抛错」的防御,`market_close` 没有——
同一文件里的不对称。

**放大器**:`cross_dn` 是边沿触发(`prev_close>=prev_ema ∧ close<ema`),错过这一根就不再
重发。静默失败的撤退信号**不会重试**。

**既有兜底(后果有界的原因)**:①下一 tick 状态由真仓派生,残仓被识别回 LEVERED,
`lev_entry` 重锚到交易所 `entryPx`(≈原入场价,B 锚不失真);② `_reconcile_sl_trigger`
在动作后重读真仓,残仓会继续维护盘中 reduce-only SL;③收盘 `stop_dn` 兜底仍在。
所以最坏路径是「撤退推迟到 5% 保护位」,不是「裸奔」。但**信号被吞没有任何告警**,
且触发场景(急跌 gap 穿 1% 滑点帽)恰是最需要撤退的时刻。

**注意**:下一 tick 若残仓 HOLD,1h 边界再平衡会把残仓**买回 2x**——在刚发出撤退信号的
下跌里重新加满仓。这是 L-01 的第二层后果。

## 修复方向建议(原文保留;已按此实施,最终实现见 AGENTS §7.4.1)

1. L-01:`market_close` 加与 `market_open` 对称的成交校验;`TO_FLAT` 后重读真仓,
   残仓 > dust 即告警 + 不置 FLAT 锚(下一 tick 状态派生自然重试不了 cross_dn,
   可考虑在 fs 里记一个 `pending_retreat` 直到真仓归零)。
2. L-02:加最小生产锁——live 路径断言锁定参数逐项等于回测锁定值(镜像 hl-btc-hodl
   `bot/config.py` 的做法);`_strategy_params` 解析失败改抛错,不回默认值。
3. L-03:`klines_cached` 返回前对合并结果跑 `_klines_contiguous`,带洞按防线 3 语义处理
   (可用暖缓存则回退,否则抛错跳过本 tick)。
4. L-04~L-07:随下一次触碰对应文件时顺手清理。

## 做得对的地方(审查同样确认)

- **状态由真仓派生 + store 只存锚点**:从根上消掉 FSM/真仓 desync 一类问题
  (hl-btc-hodl 那边为此吃过 gap_frozen 的苦头)。
- SL reconcile 的不变量(LEVERED ⇔ 恰一张 reduce-only SL)+ 先挂新后撤旧 + 16 个专项测试。
- `equity_nav` 修正统一账户 NAV 腰斩坑,且四情形有测试钉死。
- EMA 按「可用时刻 = 日线 open+1d」对齐,日界附近不会把 `ema[i]` 误用于 `ema[i-1]`。
- 原子写 store、flock 防重叠、testnet 端点硬拒、fail-closed 哲学贯穿信号缺失/异常持仓路径。
- 回测保真:stale-key 立即再平衡、flat_low 更新顺序均与 `btc_dual_bucket.py` 逐点一致。
