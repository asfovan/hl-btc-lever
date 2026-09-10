# 内盘实时 naked_stop(B 方案)落地追踪 — hl-btc-lever + btc-hodl

> **活文档**:跨两仓、跨轮次的落地进度追踪表。每完成一步回来勾 ☑ 并补"实际结果/日期"。
> 建档 2026-06-25。权威设计见各仓 dev-plan;本文件只记进度/裁决/部署状态,不重复设计细节。

## 0. 背景与定档(一句话)

两仓 `naked_stop`(续跌兜底保护)现状 = **15m 收盘判定、下一根开盘成交**,急跌时保护推迟最多 ~15min。
`binance-backtest` 已按 AGENTS §2 跑完正式多窗定档 sweep:**阈值 5% 不动(已是峰值),只把执行口径改成「盘中实时触发」**;
**前提=「人工躲深熊」**(深熊须 LIVE AGENT 手动切 base/降杠杆/空仓,本机制不内生解决)。本初始把这个结论落地到实盘执行层。

**回测依据**(已存档于 `binance-backtest/docs/backtest-result/`):
- `2026-06-25_hl-lever_intrabar-naked-stop_ab.md` — lever A/B
- `2026-06-25_btc-hodl_unhedge2x_intrabar-stop_ab.md` — hodl unhedge_2x A/B(**原子**口径)
- `2026-06-25_intrabar-naked-stop_LOCK_sweep.md` — 双仓 naked_stop∈{3,4,5,6,8}% 定档,两仓峰均在 5%

**用户决策(2026-06-25)**:
1. 本轮排期 = **lever 先落地(代码+测试) + btc-hodl 先跑拆分回测出裁决**;btc-hodl bot 代码等回测过下一轮再写。
2. btc-hodl 盘中保护口径 = **reduce-only 拆分**(保留交易所"只减不反向"护栏,代价=补一版拆分回测)。

## 1. 两仓就绪度差异(为什么排期不同)

| 仓 | naked_stop 动作 | 腿数 | 交易所原语 | 与回测关系 | 本轮 |
| --- | --- | --- | --- | --- | --- |
| **hl-btc-lever (V-D)** | TO_FLAT 全平 | 单腿 | `place_trigger`(reduce-only SL)**已存在** | 与原子 B **1:1 等价** | ✅ **直接落地** |
| **btc-hodl (unhedge_2x)** | HEDGE=平 2x 多腿+开全额空 | 两腿 | 需新 `okx_executor.place_algo_stop` | reduce-only 只能盘中平多腿、**开空下一拍补 → 拆分**,与原子回测有差 | 🔴 **先回测,§2 拦截上线** |

---

## 2. 进度看板

### PART A — hl-btc-lever 落地(本轮)
- [x] **A.1** `bot/state_store.py`:FsmState 加 `sl_oid` / `sl_trigger` / `sl_size`(Optional,旧文件缺键→None)
- [x] **A.2** `exchange/hl_account.py`:加 `open_sl_triggers(symbol)`(基于 `open_orders()` 过滤 reduce-only sell SL trigger)
- [x] **A.3** `bot/state_engine.py`:`_reconcile_sl_trigger`(LEVERED 补挂/重挂/纠漂移、FLAT 撤单、动作后重读真值、report_only 打印意图)
- [x] **A.4** 历史实现为挂前去重；2026-09-10 加固为挂后再次确认、精确市价保护、撤单后唯一性验收。
  保护失败返回非零，不能再以“碎单”忽略真实剩仓；当前仅本地修复，见 `2026-09-10_audit_fixes.md`。
- [x] **A.5** `bot/reporting.py`:LEVERED 卡片"续跌5%"→ `🛡续跌5%SL` + SL挂单状态行(就位 oid / ⚠️缺失 / report_only 将挂)
- [x] **A.6** `tests/`:补挂/匹配采纳/孤儿清理/size漂移重挂(先挂新后撤旧)/FLAT撤单/成交吸收/拒单兜底/碎单/动作后重读 + report_only 卡片 — **66 passed**

### PART B — btc-hodl 拆分回测(本轮只到出裁决)
- [x] **B.1** `binance-backtest/scripts/unhedge2x_intrabar_stop_SPLIT_ab.py`:平多盘中·补空下一拍三臂(A / B-atomic / B-split)
- [x] **B.2** 出裁决,四放行判据 **全过 → ✅ PASS**(报告 `binance-backtest/docs/backtest-result/2026-06-25_btc-hodl_unhedge2x_intrabar-SPLIT_ab.md`)
- [ ] **B.x**(下一轮,门控已解锁)`okx_executor.place_algo_stop` + SQLite `long_stop_*` + 拆分补空 reconcile + report 卡片 + 测试

**B.2 放行判据 — 2026-06-25 跑出结果(全过)**
1. ☑ NOBEAR 净币:B-split **+347.4%** vs A +202.8%(B-atomic +385.8%)→ 优势清晰保住
2. ☑ NOBEAR U-MDD:B-split **−45.6%** vs A −57.4% → 不差于 A(反而更浅)
3. ☑ 劣化到 50bp:NOBEAR **+299.6%** 仍胜 A → 守住
4. ☑ 各劣化档(0/10/30/50bp)均无强平
- 补空延迟代价 = NOBEAR 净币 atomic−split = **+38.4pp**(被拆分吃掉的原子优势,仍远高于 A)
- 意外收益:B-split 全程 U-MDD **−63.0%** 比 B-atomic −71.7% 更浅(延迟开空在深熊 W6 减轻了下影线反复扫出→满杠杆顶回的鞭打:W6 净币 −6.5% vs atomic −30.7%)
- A 基线保真:全程 U-MDD −59.5% / 最深负债 30.7%(复现 §6.1 锁定不变量)→ 引擎可信

> 裁决:**✅ 通过** → btc-hodl 拆分方案解锁,下一轮可写 bot 代码(仍走 dry_run→灰度→全量)。

---

## 3. 落地顺序与红线(PART C)

1. ☐ **A 先落**:代码+测试,全量 pytest 绿;reconcile/place/cancel 在 report_only 下对真实账户只读跑通(全 no-op)
2. ☐ **A 灰度**:$100 灰度账户 flip 实盘,盯 ≥2-3 次进 LEVERED → HL 上确认 reduce-only SL rest 在 `lev_entry×0.95`/sz=仓位;≥1 次真实/手测触发 → 转 FLAT、设锚、扫残单;再平衡重挂、cross_dn 撤单
3. ☐ **A 全量**:灰度逐 tick 对账干净后放量
4. ☐ **B 解锁**:PART B 达标 → 下一轮写 btc-hodl bot 代码 → report_only/dry_run→灰度→全量(额外盯一次真实 algo 触发+补空→HEDGED+撤残单)

**对账 = fail-closed(两仓共用)**:有杠杆/多腿却无匹配 resting 保护单且补挂失败 → 每 tick loud 告警+重试,收盘 `stop_dn`/`naked_stop` 兜底覆盖;挂/撤失败永不吞;永远先挂新后撤旧;重读挂单+cl-id 去重防双挂。

**AGENTS §2**:A 未触发(纯执行时点、已锁定回测、单腿 reduce-only==回测 B 1:1、`decide()` 不改)→ 放行;B 被 §2 拦截,本轮只产出回测裁决。

---

## 4. 验证 / 部署日志(执行时回填)

| 日期 | 步骤 | 命令/动作 | 结果 |
| --- | --- | --- | --- |
| 2026-06-25 | 建档 | — | 计划批准,开工 |
| 2026-06-25 | A 代码+测试落地 | A.1–A.6 全部完成 | ✅ `.venv/bin/python -m pytest tests/ -q` → **66 passed** |
| | A pytest | `cd hl-btc-lever && python -m pytest tests/ -q` | ✅ 66 passed |
| | A report_only 实跑 | `python -m bot.state_engine`(需 VPS/网络) | ☐ 待 VPS |
| 2026-06-25 | B 拆分回测 | `cd binance-backtest && .venv/bin/python scripts/unhedge2x_intrabar_stop_SPLIT_ab.py` | ✅ **PASS**(四判据全过;详见 §2/报告) |
| | A 灰度 flip | $100 账户 `--execute`+mainnet | ☐ |
| | A VPS 部署 | `ssh binance-vps` → `~/projects/hl-btc-lever` git pull(下个 cron tick 生效) | ☐ |

---

## 5. 关联

- 计划文件(session-local):`~/.claude/plans/breezy-wiggling-liskov.md`
- hl-btc-lever 设计权威:`docs/hl-btc-lever-dev-plan.md`(resting-stop 方案章节)+ `docs/btc_const_leverage_strategy.md` §7.5
- btc-hodl 设计权威:`btc-hodl/docs/btc-hodl-dev-plan.md`(resting-stop 拆分方案)+ `docs/btc_hodl_hedge_strategy.md` §6.1/§6.2
