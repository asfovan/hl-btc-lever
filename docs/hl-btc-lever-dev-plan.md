# hl-btc-lever 开发计划:Hyperliquid BTC 恒定杠杆腿(U 本位)

> 状态:**2026-06-17 引擎已实现(report_only 跑通)**。策略已回测锁定(V-D 纯二态收割,
> `L2.0x/1h/1d/4%/3%/5%`),P0 三 gate 已核实。`exchange/` 复用 hl-alpha 纯永续层,`strategy/`+`bot/`
> 新写,pytest 30 全绿、report_only 对真实 HL 只读链路冒烟通过。**当前 = report_only,未实弹。**
> 下方 P0–P5 分阶段为原始规划体例,实际按用户「跳过分阶段直接开发」一次性落地;**剩余 = 实弹下单
> 验收(P3-P5)+ 灰度上线**。体例参考 `hl-alpha/docs/hl-alpha-dev-plan.md`;本腿是单标的状态机 bot。
>
> **已落地文件**:`strategy/state_machine.py`(V-D 决策,镜像回测)、`rebalance.py`(恒定杠杆再平衡)、
> `ema.py`(日线 EMA21)、`bot/state_engine.py`(主循环:状态由实盘持仓派生+store 存锚点)、
> `state_store.py`(FSM 锚点 JSON)、`risk_guard.py`(强平校验+U本位)、`reporting.py`(U本位日报)、
> `config.py`;`configs/config.yaml`(锁定参数,`execution_target: none`)、`scripts/run_state_engine.sh`
> (flock)、`tests/`(30 例)。凭据 `configs/.env.mainnet` 复用 hl-alpha(不入库)。

## Context(为什么做、做什么)

把已回测锁定的 **BTC 恒定杠杆做多策略**(双桶部署之桶二)落成 HL 实盘 bot。U 本位——目标 = 期末 NAV
倍数。生产形态 = **V-D 纯二态收割状态机**:涨势持恒定 2.0x 永续多吃弹性;下跌信号(下穿日线 EMA21 /
续跌 5%)全平持 U;此后跌 4%(TP)低位回补或自低点反弹 3%(SL)确认,谁先到都直接买回 2.0x;
牛市跟上纯 2x、牛顶后不把利润还回去。锁定参数与机制以策略档为准,本计划不复述具体取值。

**执行载体 = HL 纯永续 USDC 保证金,单账户**(无现货、无桥、无跨场所)——比囤币腿(跨场所现货+永续)
简单得多,**HL 交易所层可整段复用 hl-alpha**。与囤币腿同源信号(同一套 A/B/TP/SL,参数逐项相同),
唯一结构分歧 = TP 后去向(囤币腿回 1x 裸多、本腿直回 2.0x)。两账户独立、资金不互通。

**与 hl-alpha 的本质差异(决定本计划形状)**:

| 维度 | hl-alpha(姊妹仓) | hl-btc-lever(本腿) |
|---|---|---|
| 标的 | 全市场 ~230 币扫描选币 | **单标的 BTC**,无 universe、无扫描 |
| 决策核 | `scoring_v5` 评分选边 + 趋势门 | **`LEVERED↔FLAT` 纯二态状态机**(无评分引擎) |
| 持仓 | 纯永续短线单笔(开了就放着等 TP/SL) | **恒定 2.0x 永续多,每 1h 再平衡到 2.0×权益** |
| 计量 | U 本位 R 倍数 | **U 本位 NAV 倍数**(死扛回撤大,避顶纪律是前提) |
| 出场 | 交易所 TP/SL 触发单梯子 | **bot 每 bar 评估**(撤退用下穿/续跌、回补用 TP/SL,SL 参照 trailing `flat_low`) |
| 状态 | 每单独立、无跨 tick 状态 | **有持久 FSM 状态**(LEVERED/FLAT、flat_entry、flat_low、NAV、杠杆) |

**核心架构决策**:三 HL bot 独立零耦合;**HL 交易所层从 hl-alpha 整段复用**(纯永续,K 线五道防线/
统一账户余额口径不重造);策略参数来自 binance-backtest,本仓禁止直接调参。

---

## 目标结构

```
~/projects/hl-btc-lever/
├── exchange/          # ← 从 hl-alpha 整段复制:HL 纯永续(下单/账户/K线/取整/凭据),本腿不补现货
├── strategy/          # ← 新写:V-D 状态机纯逻辑 + 恒定杠杆再平衡纯逻辑(可单测、与回测对齐)
├── bot/               # ← 新写:状态机引擎主循环 + 再平衡循环 + FSM 持久化 + U本位 NAV 会计 + 日报
├── configs/           # config.yaml(锁定参数段)+ .env.mainnet(HL agent wallet 凭据,不入库)
├── tests/
└── scripts/           # run_state_engine.sh + flock(骨架复用 hl-alpha)
```

---

## 文件清单(复用 vs 新写)

> 归属判据 = 与 hl-alpha 现有实现实测对照(2026-06-17),不是直觉分类。

### A. 交易所层 — 从 hl-alpha 整段复用(`exchange/`,本腿纯永续、无需补现货)

| 文件 | 复用度 | 说明 |
|---|---|---|
| `hl_info.py` | **整段复用** | 取 BTC 现价 + funding + K 线(五道防线原样保住;日线 EMA21 信号取价) |
| `hl_exchange.py` | **整段复用** | `update_leverage`(设 2.0x)/`market_open`(加仓)/`market_close`(减仓/全平)/`place_trigger`/`cancel` 已够;**恒定杠杆再平衡用 open/close 调 size、不需新增交易所方法** |
| `hl_account.py` | **复用** | 永续多头持仓 size / USDC 保证金 / accountValue / 强平价读取(统一账户余额口径继承) |
| `credentials.py` | **整段复用** | HL agent wallet |
| `exchange_rules.py` | **整段复用** | perp `szDecimals` 取整(无现货,不需 spot 取整) |

### B. 策略层 — 全新写(`strategy/`,纯逻辑、可穷举单测)

| 新文件 | 作用 |
|---|---|
| `state_machine.py` | `LEVERED↔FLAT` 转移纯函数:输入(当前态, 现价, 日线 EMA21, flat_entry, flat_low, lever_entry),输出(目标态 + 动作)。**与回测 `btc_dual_bucket.py` 的 V-D 逐判据对齐**(A 下穿 / B 续跌 / TP / SL),是「忠实搬运回测赢家」的锚点 |
| `rebalance.py` | 恒定杠杆再平衡纯逻辑:LEVERED 态给定(当前权益 E, 当前持仓 size, 现价)→ 算目标名义 N=2.0×E → 输出加/减仓量(带 band/最小变动阈值避免抖动换手)。**与回测再平衡口径对齐** |
| `ema.py`(或复用 hl-alpha `scoring_common.ema`) | 日线 EMA21 计算(5m/15m 重采样 → 日线 ffill;**跨周期重采样自带连续性校验**) |

> **同步纪律**:`state_machine.py` / `rebalance.py` 顶部注释——「本文件是 binance-backtest `btc_dual_bucket.py`
> V-D 的实盘镜像;任何判据/参数改动须先回 binance-backtest 跑回测(跨 regime 多窗)再回灌此处」。

### C. 执行层 — 全新写(`bot/`)

| 新文件 | 作用 |
|---|---|
| `state_engine.py` | 主循环(每 15m):载入 FSM 状态 → 取 BTC 现价/日线 EMA21 → 读真实持仓(永续多 size + 保证金)对账 → `state_machine` 判转移 → 执行(全平持 U / 买回 2.0x);**LEVERED 态每 1h 触发 `rebalance` 调仓到 2.0×权益**。默认 report_only,实盘开关单独切 |
| `state_store.py` | FSM 状态持久化(SQLite/JSON):`state`(LEVERED/FLAT)/ `flat_entry` / `flat_low` / `lever_entry`(进 LEVERED 成交价=B 锚)/ NAV / 上次再平衡时刻。交易所是仓量真值,本地存**回测元数据**(flat_entry、trailing flat_low——交易所无法恢复) |
| `risk_guard.py` | **强平距离盘中校验(命门)**:LEVERED 态用 low 算离强平线距离(2.0x≈−49.75%,按 HL 真实 mmr 分档),逼近时告警;**U 本位 NAV 记账(永续多浮盈亏完整入账,防 v1「SL 升杠杆丢空头亏损」式记账 bug)** |
| `reporting.py` | U 本位日报/播报:NAV 倍数、当前实际杠杆、离强平距离、累计资金费、本轮撤/升;stdout 干净可读(songshu 转发) |

> Telegram 不内嵌本仓;播报 = `state_engine` stdout 被本机 songshu 网关转发(同 hl-alpha)。

---

## 关键差异与坑(实现时必须处理)

1. **恒定杠杆周期再平衡(本腿独有的新机制)**:LEVERED 态每 1h 把名义敞口重置回 2.0×权益(涨加仓/
   跌减仓)。hl-alpha(短线单笔、开了放着)没有这套再平衡循环。坑:① 频繁微调=换手费(回测口径全程
   ~374% 初始权益),须设**最小变动阈值/band**(漂出 [2.0−band, 2.0+band] 才调)抑制抖动;② HL 的
   `update_leverage` 设的是**杠杆上限**,实际 2.0x 靠 bot 周期性把 size 调到 2.0×权益维持,两者别混。
2. **强平线盘中校验 + HL 真实 mmr 分档(命门,P0 gate)**:2.0x 单再平衡区间强平线 ≈ **−49.75%**
   (回测用 mmr=0.5% **单档**)。**大仓位 HL 实际 mmr 分档更高 → 真实强平线更近**,落地前**必须按 HL
   真实分档重核**。当前代码用现价告警与可得 low 做事后回顾，不是连续监控；盘中保护依赖有效交易所止损。
   FLAT 只有在真实数量归零、没有会新增敞口的挂单时才可视为无仓；囤币腿也不能宣称币本位无回撤。
3. **资金费 = 多头硬成本,不是收入**:2.0x 多头**持续付正费率**(回测累计 ~260% 初始权益、与再平衡频率
   无关、省不掉)。与囤币腿空腿「收费」方向相反。HL funding 机制为 BTC 多头付费(利率分量 +10.95% APR
   基线);本腿是付费方,**HL 实际费率 vs 回测
   Binance 估算落地前复核(P0 gate)**。
4. **U 本位 NAV 会计 + 杠杆记账(头号暗坑)**:回测 v1 合并脚本曾因 SL 升杠杆路径丢空头亏损,把收益
   虚抬 7.4×(V-D 长仓引擎与 v1 零成本对账到 1e-14 才捕获修复,见 memory `project_lev_hedge_merge`)。
   本腿 `risk_guard`/NAV 会计必须:永续多浮盈亏完整入账、再平衡的已实现盈亏逐笔可对账、杠杆漂移正确反映。
   **必须单测重点守。**
5. **`flat_low` 路径依赖 → 不能挂静态交易所触发单**:SL = 自 FLAT 期**最低收盘**反弹 3%,`flat_low` 随
   新低下移。**bot 每 15m bar 重算 flat_low 并判 TP/SL**(与囤币腿 `hedge_low` 完全同构)。
6. **日线 EMA21 重采样跨周期 = 高危新代码**:5m/15m → 日线 ffill。**自带连续性校验,带洞跳过本 tick**
   (信号判据 NaN → fail-closed 维持当前态)。日线 EMA21 算错 = 撤退/升杠杆误判,单点命门。
7. **避顶纪律 = 生存前提(运维,非代码)**：当前盘中止损档完整深熊最大回撤达到 −95.3%。接近牛顶**人工
   关停本账户**是策略档 §7.4 写死的前提,须落入运维规程(AGENTS §7),bot 不自动判顶。
8. **沿用 hl-alpha 的 HL 通用约定**(不重述):单向净持仓、符号无 USDT 后缀、`szDecimals` 取整、$10 最小
   名义额、funding 1h 结算、agent wallet 凭据、无 testnet、rate limit——随复用的 `exchange/` 层带过来,
   完整清单见 `hl-alpha/docs/hl-alpha-dev-plan.md`。

---

## P0 落地前 gate —— 已核实(2026-06-17)

> 与囤币腿不同:本腿**无 UBTC 桥 gate**(纯永续无现货)。三个 gate 偏交易所机制/回测稳健。
> **三 gate 全部 favorable,无需用户决策**(不同于囤币腿的部署形态二选一)。

1. ✅ **HL 真实 mmr 分档 + 强平线**(坑#2):HL `info` API 实拉——BTC `maxLeverage=40`、保证金表 56
   = Tier1(<$150M)40x、Tier2(≥$150M)20x;维持保证金 = 最大杠杆初始保证金的半(官方)→ Tier1 mmr
   = **1.25%**。本腿 ~$70k ≪ $150M → Tier1。强平线 **−49.37%**(vs 回测 −49.75%,**仅近 0.38pp 可忽略**:
   2x 下强平由杠杆主导、mmr 几乎不动)。**原"建议重跑爆仓压测"经解析计算确认无必要。** 真风险仍是
   单根闪崩(回测已标注,与 mmr 无关)。
2. ✅ **HL 资金费(多头硬成本)**(坑#3):复用囤币腿 gate-3——HL 1h 结算/利率分量 +10.95% APR 基线/
   HL≈Binance。本腿**只在涨势持 2x 多(吃正费率)、熊市撤退 FLAT(拿不到负费率红利)→ funding 是纯硬成本**,
   量级与回测 ~260% 累计自洽,无落地意外(已计入收益预期)。
3. ◑ **再平衡执行滑点/换手**(坑#1):HL BTC 永续盘口深、$70k 是小单 → 滑点应小;**真正杠杆是 band/
   最小变动阈值**(抑制抖动换手的设计项),**留待 P3 小额灰度标定**;band 取值若要回测口径定标回 backtest。

---

## 分阶段实施步骤

**P0｜骨架 + gate 核实 + 策略层锚定** ✅ gate 已核实(2026-06-17)
- 三 gate 结论:① 强平线真实 −49.37% vs 回测 −49.75%(可忽略,无需重跑压测);② funding 是 2x 多头纯
  硬成本、HL≈Binance、回测估算成立;③ 再平衡滑点小、band 阈值留 P3 灰度标定。**均无策略分叉。**
- 待做:建 repo 骨架;从 hl-alpha 整段复制 `exchange/`(纯永续)+ K 线测试;`pip install hyperliquid-python-sdk`;
  写 `strategy/state_machine.py` + `rebalance.py` 纯逻辑 + **与回测 `btc_dual_bucket.py` V-D 逐判据/再平衡
  对齐单测**(同输入同转移、同再平衡量)。

**P1｜交易所层(只读)**
- `hl_info` 取 BTC 现价/funding/K 线(五道防线保住);`hl_account` 读永续多 size/保证金/accountValue/强平价。
- 只读跑通:打印当前态、永续多 size、当前实际杠杆、NAV、离强平距离、日线 EMA21、距下穿/续跌/TP/SL。

**P2｜状态机 + 再平衡引擎(report_only)**
- `bot/state_engine.py` 主循环 + `state_store.py` 持久化 + `risk_guard.py` 强平校验/NAV 会计;每 15m 评估、
  LEVERED 态每 1h 触发再平衡;**report_only 只打印将要执行的动作、不下单**;与回测事件流对照自检
  (LEVERED/FLAT 严格交替、撤退只在下穿/续跌后、买回只在 TP/SL 后、再平衡量与回测口径一致)。

**P3｜实弹下单(状态切换 + 再平衡)**
- `hl_exchange` 真下单:`update_leverage(2)` + 撤退全平 / 买回 2.0x / LEVERED 态 1h 再平衡调 size;
  **强平距离保护**(逼近强平线告警,按 HL 真实 mmr 口径);最小额冒烟(撤/升各一次 + 一次再平衡周期)。

**P4｜对账 + U 本位日报**
- 本地 trading 落库 vs `user_fills` 逐笔对账;`reporting` 出 U 本位日报(NAV 倍数 / 当前杠杆 / 离强平距离 /
  累计资金费 / 撤升次数);强平距离 + 避顶提醒告警接 Telegram。

**P5｜运维上线**
- `scripts/run_state_engine.sh`(flock 防重叠);songshu cron(no_agent)接线(每 15m,对齐 15m 收;
  1h 再平衡在引擎内按时刻判);stdout 转发 Telegram;`configs/.env.mainnet` 填 HL agent wallet 凭据
  (不入库);`execution_target: none → mainnet` 单独提交。
- **避顶纪律写入运维规程**(生存前提);**小额灰度 + 全生命周期验收**:下穿日线 EMA21 → 全平持 U →
  跌 4% 或反弹 3% → 买回 2.0x → 1h 再平衡各走通一次,逐笔对账;**专属 LIVE AGENT 接手本腿账户维护**。

---

## 验证方法

- **策略层(P0)**:`state_machine.py`/`rebalance.py` 单测 vs 回测 `btc_dual_bucket.py` 同输入同转移/同再平衡
  量 = 忠实搬运无漂移。
- **只读层(P1)**:report_only 输出 vs HL 网页永续多 size/杠杆/NAV + 日线 EMA21 人工核对。
- **引擎(P2)**:事件流自检(状态机不变式 + 再平衡量);用落库 payload 反推 bot 眼中的日线序列 vs 真实 K 线重算。
- **下单/会计(P3-P4)**:最小额实下 → HL 网页看到撤退/买回 2.0x/再平衡 → `trading` 与 `user_fills` 逐笔
  对账 NAV + 杠杆 + 资金费(**U 本位 NAV 会计 + 强平校验是验收红线**,对账不平不上量)。

---

## 开放问题(P0 gate 决定,余下上线前/后定)

- ✅ **HL 真实 mmr 分档 / 强平线**(P0 gate-1 已核实):Tier1 mmr 1.25%、强平 −49.37%,与回测差 0.38pp
  可忽略,无需保证金缓冲/降杠杆调整。
- ✅ **HL 实际资金费率**(P0 gate-2 已核实):2x 多头纯硬成本、HL≈Binance、回测估算成立。
- **再平衡 band / 最小变动阈值**(P0 gate-3 + 坑#1):抑制抖动换手的阈值,留 P3 小额灰度标定后定。
- **避顶判据**:bot 不自动判顶,人工关停;是否要加"接近前高/极端涨幅"的提醒(仅告警、不自动平),上线后定。
- **完整深熊 / 牛顶入场**：已补 `2021-11-10 → 2022-11-21` 压力窗；盘中止损档 0.0526 倍、最大回撤 −95.3%。
  本次执行修复未改策略机制，不能把单测通过当作深熊风险消除。

---

## naked_stop 盘中触发(resting-stop)实现方案(2026-06-25;定档见策略档 §7.5)

> 定档结论:naked_stop 阈值维持 **5%** 不动,执行口径由「收盘判定·次根开盘」改为「**盘中触发价成交**」。
> **✅ 2026-06-25 已落地实盘**(见文末「落地状态」);本节为执行架构与设计记录。

**为何不能靠加密轮询**:把 cron 从 15m/1h 提到 1min 仍受「只读已收盘 K」限制,且 1min 粒度对「15min 再跌 10 点」
仍可慢一根;真正的盘中保护必须把触发权交给**交易所侧挂单**,bot 只负责维护这张单。

**本腿优势:保护动作是单腿**——naked_stop = `TO_FLAT` = 全平 2x 多仓到 0x。一张 reduce-only 触发市价单即可,
HL 客户端**已具备原语** `HyperliquidExchangeClient.place_trigger(symbol, is_buy=False, sz=持仓量, trigger_px=lev_entry×0.95, tpsl="sl", reduce_only=True)`。

**方案(推荐:交易所 reduce-only SL 触发单 + bot 维护)**:
1. **进 LEVERED 即挂**:每次 `TO_LEVER`/冷启动开 2x 成交后,记 `lev_entry`,挂一张 reduce-only SL 触发单
   `trigger_px = lev_entry×(1−0.05)`、`sz = 当前永续多 size`、`is_buy=False`。store 存 `stop_oid`。
2. **再平衡时改 size**:1h 再平衡只改仓位 size、**不动 `lev_entry`**(同回测锚不漂移)→ 触发价不变,但 `sz` 变;
   每次再平衡后 **cancel 旧 `stop_oid` + 重挂新 size**(或用 HL 改单)。碎量再平衡免调时同样跳过改单。
3. **进 FLAT 即撤**:`TO_FLAT`(无论由本 SL 触发单成交、还是由 `cross_dn`/EMA 引擎平仓触发)后 **cancel `stop_oid`**,
   清 store 锚;FLAT 态零敞口、无挂单。
4. **cross_dn 仍走引擎**:EMA21 下穿是日线收盘判据,保持现状(收盘判定·次根开盘),**不进交易所挂单**——
   只有 naked_stop 这条价格触发改盘中。两条出口并存:谁先到谁平,SL 触发单成交后引擎下一拍 reconcile 到 FLAT。
5. **fail-closed / reconcile**:每 tick 校验「LEVERED 持仓 ⇄ 存在对应 reduce-only SL 单且 trigger/size 匹配」;
   缺单/参数漂移 → 重挂并告警;发现持仓已被 SL 单平掉(actual_state 变 FLAT)→ 引擎照常派生 FLAT、撤残单、设 `flat_entry/flat_low`。
   挂单/撤单失败**不可静默**(naked_stop 是 2x 腿唯一价格保护),失败即告警 + 下一 tick 重试。

**备选(纯 bot 盘中盯价)**:5min cron + HL `all_mids()` 实时价,价 ≤ `lev_entry×0.95` 即市价平 → FLAT。
实现简单、无挂单维护,但保护粒度=轮询周期(5min 仍可慢)、且依赖 bot/cron 存活。**仅作交易所挂单不可用时的降级。**

**坑位**:① HL trigger 单的 `sz` 须按 szDecimals 取整(同 `_round_sz`);② 触发市价单成交价可能劣于 trigger(急跌滑点)——
回测已验 50bps 劣化仍胜 A,灰度须实测真实触发滑点;③ 重挂竞态:先 place 新单成功再 cancel 旧单,避免空窗期裸 2x。

**验收红线(在 §验证方法 P3-P4 之上)**:小额实跑触发一次真实 SL → HL 网页确认 reduce-only 平仓、撤残单、引擎派生 FLAT;
对账触发滑点 vs 回测假设;再平衡改 size 时挂单同步更新。**触发/挂单链路不平不上量。**

---

**✅ 落地状态(2026-06-25)**

- **已实现并实盘部署**:执行层 `bot/state_engine.py: _reconcile_sl_trigger`(每 tick 维护挂单),
  `exchange/hl_account.py: open_sl_triggers`(对账真值源,frontendOpenOrders 过滤 reduce-only 卖出 SL),
  `bot/state_store.py` FsmState 加 `sl_oid / sl_trigger / sl_size`(= 上文设计里的 `stop_oid` + 触发价/量),
  卡片 `bot/reporting.py` 显示 `🛡SL挂单` 状态。`decide()` 的收盘 `stop_dn` **保留作兜底**(挂单失败时收盘仍出 TO_FLAT,
  双保险)。重挂一律**先挂新后撤旧**(坑位③);单测 **66 passed**。部署 commit `1e6cde8` → VPS `/home/ubuntu/projects/hl-btc-lever`。
- **✅ 实盘核对通过(挂单 + 幂等)**:LEVERED 期 HL 真挂出 reduce-only Stop Market @ `lev_entry×0.95`、size=持仓。
  首挂(无单→补挂路径)与次 tick(已有单→匹配采纳、**不重挂不留孤儿**)均核对 OK
  (oid `479146213651`,trigger `58046` = 61102×0.95,sz `0.01547` = 持仓)。
- **⏳ 验收红线尚未全清(成交一环)**:上文「触发一次真实 SL 成交 → 确认平仓/撤残单/派生 FLAT + 对账触发滑点」
  **待价格真实触及 `58046` 或手测小额触发**后才闭环;此前盘中保护链路的「成交」一环仅经单测、未经实盘 fill 验证。
  追踪见 `docs/intrabar-naked-stop-rollout.md`。
