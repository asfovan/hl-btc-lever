# 回测报告（杠杆腿 + 跨两腿合并）

> 这些是 BTC **恒定杠杆腿**(U 本位)及**跨两腿合并/双桶**研究的回测报告,2026-06-20 从
> `binance-backtest` 仓迁入(该仓是回测主仓,数据/harness/脚本仍在那)。原始语料完整快照在
> binance-backtest 的 git tag `baseline-2026-06-20`。

## 跨仓指针(报告内引用,均指 binance-backtest 仓)

- 报告头 `脚本:` 指针 = `binance-backtest/scripts/btc_const_lev_2x.py` / `btc_lev_hedge_merge.py` /
  `btc_dual_bucket.py` / `btc_hedge_backtest.py --wd*`——脚本与全市场 parquet 数据留在 binance-backtest。
- 回测方法论 `rules/backtest-logic.md` 亦在 binance-backtest 仓。

## 内容(6 份)

- `2026-06-10_btc_const_lev_2x`:恒定 2x/2.5x/3x 再平衡 sweep(杠杆腿独有)。
- `2026-06-11_btc_lev_hedge_merge`:杠杆腿×囤币腿全仓两态合并(⚠️ 数字已作废,记账 bug,见报告内横幅;
  权威口径见 dual_bucket)。
- `2026-06-12_btc_dual_bucket`:双桶=囤币腿(桶一)+杠杆腿(桶二)组合前沿(权威跨腿档)。
- `2026-06-10_btc_wd_gate(_cross/_hold)`:周线·日线门 2x 单边顺势做多(**全证伪不落地**)——按机制归杠杆腿。

> 对应策略档 `btc周线日线门策略.md` 在本仓 `docs/`。(合并/双桶两份 BOTH 腿设计档已作废删除,
> 见 dual_bucket / lev_hedge_merge 报告本身的权威口径。)
