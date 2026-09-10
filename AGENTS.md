# AGENTS.md — hl-btc-lever 规则与现状（Claude Code / Codex 共用）

> 唯一权威规则源。开始任何任务前先读本文件。规则变更改这里（未来拆分则改 `rules/*.md`）。
> 本仓 2026-06-13 建仓;P0 三 gate 已核实(`docs/p0-gate-findings.md`);引擎 2026-06-17 实现——
> `exchange/` 复用 hl-alpha 纯永续层,`strategy/`(V-D 状态机/再平衡/日线EMA21)+ `bot/`(状态机引擎/
> FSM 持久化/强平校验/U本位日报)新写。**2026-06-17 实弹三路径验收通过**(撤退→买回 2x→1h 再平衡 各一次
> + 逐笔对账,$100 灰度账户;验收捕获并修复 3 个命门 bug,见 §7.4),pytest 38 全绿。
> **2026-09-10 本地状态**：`execution_target: none`，本轮修复未启用交易或部署。
> 生产账户/调度未在本轮联网核对；历史 FLAT 快照不能作为当前零敞口的保证。
> **本仓是独立项目;上线生产后由一个专属 LIVE AGENT 负责维护**(与其余 HL bot 各自独立、互不耦合)。

## 1. 项目是什么（多仓架构中的位置）

Hyperliquid 上的 **BTC 恒定杠杆做多腿**(双桶部署之「桶二」),**U 本位** bot——目标 = 期末 NAV 倍数。
**单标的(BTC)、状态机驱动,不是全市场扫描、不是评分选币**(与 hl-alpha 模型本质不同:无 universe、
无 `scoring_v5`)。

一句话北极星:**涨势持有恒定 2.0x 永续多吃弹性;下跌信号(下穿日线 EMA21 / 续跌 5%)全平持 U;此后
跌 4% 低位回补或自低点反弹 3% 确认,二者谁先到都直接买回 2.0x;牛市里跟上纯 2x,牛顶后不把利润还回去。**
生产形态 = **V-D 纯二态收割状态机** `LEVERED ↔ FLAT`(只要持仓就是 2.0x、无中间档);
HL 执行载体 = **纯永续 USDC 保证金**(无现货、无桥)。锁定参数(`L=2.0x / 再平衡=1h / EMA21=1d /
TP=4% / SL=3% / naked_stop=5%`,base=15m)与机制详见策略档(§4 文档地图)。

仓库分工（完全独立、零耦合）：

| 仓库 | 职责 |
|---|---|
| `binance-backtest` | 回测 harness + 策略研发。**策略改动的唯一入口**;杠杆腿回测脚本/报告在此 |
| `binance-futures-bot` | Binance 实盘 bot(执行层蓝本) |
| `hl-alpha` | HL 多币反抽 bot(姊妹仓,HL 纯永续交易所层可整段复用) |
| `hl-btc-hodl` | HL BTC 囤币对冲腿(币本位,双桶之桶一);独立账户、与本腿资金不互通 |
| `hl-btc-lever`（本仓） | **HL BTC 恒定杠杆腿**(U 本位);引擎已实现，当前进行暂停态离线修复 |

> 三个 HL bot 完全独立:独立账户/凭据/cron/git 仓,**各由一个 LIVE AGENT 管理**,互不耦合。共享的交易所
> 适配层走「副本 + 手动同步」。曾评估「合并单仓 + 共享数据网关」均否决(伪复用 + 违背独立性,详见 memory)。
>
> 本腿与囤币腿**同源信号**(同一套 A 下穿日线 EMA21 / B 续跌 / TP / SL,参数逐项相同),但**两账户各自
> 执行、资金不互通**。⚠️ 原写「唯一结构分歧 = TP 后去向:囤币腿回 1x 裸多」已过期——囤币腿自
> 2026-07-16 起定档 `unhedge_2x`(现货 1x + 永续多 1x ≈ 2x),两腿默认态都是 ~2x。真正的分歧是:
> ① 计价本位相反(囤币腿币本位/本腿 U 本位);② 避险态囤币腿留着现货、本腿全卖光持 U;
> ③ 本腿 LEVERED 态每 1h 再平衡维持恒定 2.0x,囤币腿不做任何再平衡。详见策略档 §7.1。
> **主观避顶是生存前提**：既有完整深熊压力窗中，盘中止损档最大回撤达到 −95.3%。
> 关停本账户不影响其他账户；也不能由此推断囤币腿在深熊中安全。

## 2. 策略现状 = V-D 状态机(无评分引擎)

- **唯一逻辑核 = `LEVERED ↔ FLAT` 纯二态状态机**(策略档 §7)。本腿**没有 `scoring_v5`、没有 universe
  扫描**;每个 tick 读当前态 + BTC 现价 vs 日线 EMA21,判状态转移并执行(再平衡到 2.0x / 全平持 U /
  买回 2.0x)。
- **LEVERED 态 = 恒定 2.0x 永续多,每 1h 再平衡** N=2.0×权益(涨加仓/跌减仓);**FLAT 态 = 0x 全 USDC**
  (零敞口、零强平风险)。
- **参数锁定(`L2.0x/1h/1d/4%/3%/5%`)= 回测敲定值,本仓不复述具体取值**(真值以策略档 §7.2 + 落地后
  `configs/config.yaml` 为准,避免多处漂移)。**该锁已代码化**(2026-08-18):`bot/config.py::PRODUCTION_LOCKED`
  在 `execution_target=mainnet` 时逐项硬断言,偏离即拒绝启动;数值键解析失败抛错、不静默回默认值。
- **U 本位口径**：成败看期末 NAV 倍数。当前盘中止损档在完整深熊压力窗为 0.0526 倍、
  最大回撤 −95.3%，不可用局部历史窗口的较浅回撤替代。人工避顶不是可验证的收益保证。
- **同步纪律**:任何「改参数/改机制」一律回 **binance-backtest** 走回测三段(文档→回测→代码);
  回测脚本 `scripts/btc_dual_bucket.py`(V-D 裁决)、`scripts/btc_const_lev_2x.py`(基线);**禁止本仓直接调参**。

## 3. 工作约定（必须遵守）

- **P0: 改代码前必须同步远程**:修改本仓任何代码/配置/文档前,必须先执行 `git fetch --prune origin`,
  再用 `git status --short --branch` 确认本地分支与 upstream 同步;若本地落后,先 `git pull --ff-only`
  到最新;若出现分叉、冲突或不明本地改动,停止修改并先向用户确认。**禁止在未 fetch、未确认同步的仓库里直接改代码。**
- **中文回复**:面向用户的叙述一律用中文,不夹英文。
- **时区**:数据 UTC;用户按北京时间(UTC+8)提问,分析时一律换算并标注。
- **U 本位口径**:看期末 NAV 倍数;死扛回撤大,**避顶纪律 = 生存前提**(写入运维规程,见 §7)。
- **给意见就动手**:收到明确修改意见立即落地,别反复输出长篇对照解释后停下空转。
- **调参/归因须走回测仓**:实盘归因可在本仓分析;但凡结论指向「改参数/改机制」,一律转 binance-backtest
  走回测三段。**阈值真值以 config 为准**,文档不复述具体取值。
- **实盘风控改动先对齐**:涉及杠杆/再平衡/强平缓冲/下单的代码改动,先与用户对齐方案再动手,不擅自接 cron。

## 4. Hyperliquid 特有约定（改代码前必读,完整清单见 dev-plan「关键差异与坑」节）

本腿是 **HL 纯永续单账户**,大段沿用 hl-alpha 的 HL 适配(单向净持仓 / 符号无 USDT 后缀 / `szDecimals`
取整 / $10 最小名义额 / funding 1h 结算 / agent wallet 凭据 / 无 testnet / rate limit / 统一账户余额口径)
——**那些直接复用 hl-alpha 的 `exchange/` 层**。本腿**独有**的几条:

1. **恒定杠杆周期再平衡(本腿独有)**:LEVERED 态每 1h 把名义敞口重置回 2.0×权益(涨加仓/跌减仓),
   涉及**周期性 `update_leverage` + 加/减仓下单**,hl-alpha(短线单笔)没有这套再平衡循环。
2. **强平线校验(命门)**：当前价告警加可得 K 线 low 的事后回顾，不是连续监控；真正的盘中保护是
   交易所已确认的止损市价单。大仓位须按 HL 真实 mmr 分档重核强平线，不能把回顾性告警当自动风控。
   FLAT 态零敞口零强平风险(撤退即避险)。
3. **资金费 = 多头硬成本(不是收入)**:2.0x 多头**持续付正费率**(回测口径累计 ~260% 初始权益、与频率
   无关、省不掉)。与囤币腿空腿「收费」相反;funding 在本腿是确定性成本项,HL 实际费率落地前复核。
4. **U 本位计量**:对账主指标 = NAV 倍数(权益 = 保证金 + 永续多头浮盈亏);日报/播报按 U 本位写
   (NAV、当前杠杆、离强平距离),不是币本位。
5. **再平衡执行滑点 + 假跌破换手**:1h 再平衡 + 撤/升状态切换都是 taker 换手(回测口径全程手续费 ~374%
   初始权益);1d EMA21 少假跌破是命门。撤/升滑点落地前小仓灰度标定。

## 5. K 线数据完整性（铁律,继承蓝本 2026-06-07 缓存带洞事故）

EMA 是递推的,带洞序列会把旧状态「焊」到当前价上 → **日线 EMA21 算错 = 下穿信号误判 = 错误撤退/错过
撤退**。本腿信号命门正是日线 EMA21(单标的、信号唯一)。蓝本五道防线已在 hl-alpha `exchange/hl_info.py`
的 `klines_cached` 重建,**复用时必须保住不退化**:

1. 增量刷新按**实际尾部缺口**决定拉取条数,盖住缓存末根→当前 forming 根的每一根;
2. `_klines_contiguous` 连续性校验:相邻 open 间隔 ≠ interval 即**冷缓存全量重拉**(自愈存量洞);
3. 拉取失败的回退只许用「无洞**且**末根落后 ≤1 周期」的缓存;带洞或陈旧 → 抛错 skip(本 tick 维持当前态,
   **绝不凭脏 K 误撤退/误升杠杆**);
4. forming 根仅当末根恰为上一周期才补,**禁止跨洞造合成 K**;
5. 信号判据 NaN 一律 **fail-closed**:日线 EMA21 / 下穿判据 NaN → 维持当前态、不转移(数据缺失就不动作)。

> 日线 EMA21 **直拉 HL 原生 1d K 线**(`hl_info.klines(SYMBOL,"1d",...)`)算得,**刻意不做 5m/15m→1d
> 重采样**——避开「重采样跨周期」高危路径(蓝本 2026-06-07 重采样焊死旧 EMA 事故的教训)。**日界 = UTC
> 00:00**(HL 撮合层客观口径,= 北京 08:00;前端切 UTC+8 只平移显示标签、不改数据边界,故算账与 HL 图表
> 同一批日 bar)。完整性仍由 `klines_cached` 五道防线 + `daily_ema21` 剔 forming/预热不足返回 None 守住,
> 宁可跳过本 tick。注意:LEVERED 态的 1h 再平衡是**无信号的机械动作**,但仍依赖现价正确;现价/持仓读取
> 异常时跳过本次再平衡比错误调仓更安全。

## 6. 测试

`.venv/bin/python -m pytest tests/`(全绿才算过)。状态机 + 再平衡是核心,**状态转移 / 再平衡到 2.0x 的
名义计算 / 强平距离校验 / U 本位 NAV 记账**必须有单测守(回测里 v1 合并脚本曾因 SL 升杠杆丢空头亏损
虚抬 7.4×,杠杆记账 bug 是本类策略头号暗坑;V-D 长仓引擎与 v1 零成本对账到 1e-14 才捕获修复)。
改下单/再平衡/撤单语义后,对照蓝本 + hl-alpha 同名测试确认语义没漂。

## 7. 生产环境运维（实盘上线后必读）

> **2026-06-17 实弹三路径验收通过**(撤退→买回 2x→1h 再平衡 各一次,逐笔对账平,$100 灰度账户)。
> 验收期捕获并修复 3 个实盘命门 bug(见 §7.4)。**专属 LIVE AGENT 维护本腿账户,与其余 HL bot 账户隔离。**

### 7.1 避顶纪律(🔴 生存前提,非可选)

完整深熊压力窗已经覆盖 `2021-11-10 → 2022-11-21`：盘中止损档期末 NAV 0.0526 倍、
最大回撤 −95.3%。bot **不自动判顶**，不能宣称只回撤一半，也不能把人工完美避熊视为可实现收益。

- **接近牛顶 → 人工关停本杠杆腿账户**(停 cron 见 §7.5;囤币腿照常吃熊,关停只作用于本账户)。
- 关停判据是主观的(前高/极端涨幅/宏观),**宁可早撤**:踏空牛尾 ≪ 牛顶 2x 死扛深熊。
- 强平距离告警(`risk_guard.liq_alert`,2x 正常离强平 ~49.4%)只是兜底;**真风险是单根闪崩 + 牛顶死扛,
  告警救不了**。避顶是第一道也是唯一主动防线。

### 7.2 cron 接线(songshu 网关,no_agent)

- 生产由 **1 个 songshu cronjob(no_agent 模式)** 驱动,每 15m 跑一次,stdout 逐字转发 Telegram:
  - 调度 `*/15 * * * *`;wrapper `~/.songshu/profiles/hlbtcleverbot/scripts/hl_btc_lever_state_engine.sh`,内部
    `exec` 本仓 `scripts/run_state_engine.sh --execute`(`--execute` + config `execution_target: mainnet`
    才真下单;repo 脚本带 **flock 防重叠锁**,逐币拉 K/429 退避单轮可能超周期,拿不到锁就跳过本 tick)。
  - **1h 再平衡在引擎内按时刻自判**(`period_key`),不需单独 cron;每 15m tick 内 LEVERED 态到 1h
    边界才调仓。
- ⚠️ wrapper 必须放在当前 profile 的 scripts 目录(本机 = `~/.songshu/profiles/hlbtcleverbot/scripts/`;旧根目录
  `~/.songshu/scripts/` 不会被 cron no_agent 查找);job 的 `script` 字段填 wrapper **文件名**(`hl_btc_lever_state_engine.sh`),不要填绝对路径。
- **启用命令**(songshu 自身的 `create_job` 负责生成 id/next_run_at/schedule_display,**勿手编
  `~/.songshu/cron/jobs.json`**):
  ```
  cronjob(action=create, no_agent=True, schedule="*/15 * * * *",
          script="hl_btc_lever_state_engine.sh",
          name="hl-btc-lever-state-engine", deliver=<Telegram 频道>)
  ```
- **关停 = 删除/禁用该 job**(避顶或异常时,见 §7.5);本腿 FLAT 态零敞口,停 cron 不留裸仓。

### 7.3 余额口径 = Unified Account(U 本位 NAV 命门,改 `equity_nav`/`balances` 前必读)

实盘账户启用 **HL Unified Account**:spot USDC 直接充当永续保证金,开仓只把**所需保证金**从 spot
锁住(hold),其余 free spot USDC 留在 spot 侧、**不计入 perp `accountValue`**。故:

- **真 NAV = `exchange/hl_account.equity_nav()` = perp `accountValue`(含已质押保证金+全部浮盈)+ 未质押
  free spot USDC**。覆盖 FLAT / 满仓 2x / 半仓 / 纯永续 四情形无重复计。
- ❌ **不能直接用 `balances()['account_value']`**(= 裸 perp `accountValue`):仓位偏离 2x 时(恰是再平衡
  要动作时)会**腰斩级低估 NAV**(实测半仓 49.84 vs 真 99.40)→ 再平衡按错权益少算目标 → 失效。满仓 2x
  全质押时两者恰好≈相等,**掩盖此 bug**(故 report_only 满仓看着对、半仓才暴露,务必用 `equity_nav`)。
- **铁律**:NAV/定仓基数口径漂移必须测试守住(`tests/test_ema_and_risk.py::test_equity_nav_*` 四情形)。
  动 `equity_nav` 必同步改测试 + 跑全量 pytest 全绿。

### 7.4 实弹验收捕获的 3 个 bug(2026-06-17,改下单/会计代码前必读)

1. **下单 size 未按 szDecimals 取整 → SDK 直接拒单**(每一单都会挂):`_execute` 计算的 size
   (`L·equity/price`、再平衡 delta)必须经 `exchange_rules.floor_to_step` 取整,且名义额 < HL $10 下限
   要跳过(碎单免调,避免拒单崩 cron)。已修。
2. **`exchange_rules.py` 顶层 `import strategy.order_plan` 缺失**(蓝本模块未随 `exchange/` 迁入)→
   一 import 取整原语就 `ModuleNotFoundError`。已改 `TYPE_CHECKING` 惰性导入(本腿不用 OrderPlan 归一化)。
3. **U 本位 NAV 腰斩低估**(§7.3,头号暗坑,坑#4)→ 已新增 `equity_nav` 并接入引擎。已修。

> 三者均 report_only 看不出(满仓 2x 下 NAV 口径恰好对、size 在 report 里不下单),**只有实弹半仓才暴露**
> ——这是 P3-P5 实弹验收不可省的原因。任何改下单/再平衡/会计的提交,重跑实弹冒烟三路径再上 cron。

### 7.4.1 代码审计修复(2026-08-18,L-01~L-07;完整分析见 `docs/2026-08-18_code_audit.md`)

| 编号 | 级别 | 问题 → 修复 |
|---|---|---|
| L-01 | P1 | `TO_FLAT` 全平不确认成交(零成交/部分成交仍置 FLAT 锚、播报「已全平」;cross_dn 边沿被吞不重试;残仓还会被 1h 再平衡买回 2x)→ ① `market_close` 加与 `market_open` 对称的零成交抛错;② 全平后重读真仓,残仓 > dust 不置 FLAT 锚;③ 新增 `FsmState.pending_retreat` 持久化撤退意图,真仓归零才清零,下一 tick 无信号也补撤退;执行中断先落盘意图再抛 |
| L-02 | P1 | 配置零校验无生产锁 → `bot/config.py::validate_config`:mainnet 逐项硬断言 `PRODUCTION_LOCKED`;数值键解析失败抛错(任何 target),不静默回默认值 |
| L-03 | P1 | fresh K 线带洞不校验,服务端持续缺根则每 tick 喂洞给 EMA → `klines_cached` 合并后跑 `_klines_contiguous`;缓存能补上的洞放行,补不上的按防线 3 语义回退暖缓存或抛错,且不写回脏缓存 |
| L-04 | P3 | 「初始/恢复开仓到 2x」死分支(与 `actual_state==LEVERED` 互斥,不可达)→ 删除,语义由 TP/SL/cold_start + 再平衡覆盖 |
| L-05 | P3 | `market_open` 部分成交调用方不读 `executedQty` → TO_LEVER/再平衡按实际成交量注记部分成交(缺口由下一 tick/边界再平衡自愈,行为不变) |
| L-06 | P3 | `_execute` 靠 `"fail-closed"` 字符串匹配挡执行 → 改为调用点显式分支(权益 ≤0 独立拦截) |
| L-07 | P3 | `StateStore.load` 遇未知键崩 tick → 忽略未知键(前向兼容),缺失键走 dataclass 默认 |

> 验证:85 tests 全绿(+16 新增)、compileall、`bash -n`;真账户 report_only 只读验证通过;
> 提交版配置内存切 mainnet 后生产锁放行(解除暂停不会被自家锁误拦)。
> **按 §7.5,恢复 cron 前仍须实弹冒烟三路径**(当前账户已清空、执行暂停,本轮未做)。

### 7.5 暂停/关停开新仓决策

- **避顶关停 / 异常关停**:删除或禁用 §7.2 的 cronjob(`cronjob(action=delete/disable, job_id=...)`)。
  本腿 FLAT 零敞口;若关停时正 LEVERED,按避顶意图**人工平仓持 U**(或等下一次撤退信号),**不留裸仓**。
- **改实盘风控代码后**(杠杆/再平衡/强平/下单/会计/NAV 口径):先与用户对齐 → 改完补测试 → 全量 pytest
  全绿 → 真账户只读验证 → **实弹冒烟三路径**(撤退/买回/再平衡 + 逐笔对账)→ 才接/恢复 cron。
  **不擅自改完就接 cron。**
- **切实盘开关** = `config.execution.execution_target: none → mainnet`，须另获用户确认；本地目前仍为 none。

### 7.6 2026-09-10 执行安全不变量

- 本仓不运行 Overlay；策略参数不因执行修复而改变。
- 数量非零即视为敞口；字段缺失、非有限数值、普通孤儿单不得被当成空仓或零权益。
- 开仓/平仓/再平衡在 POST 前持久化稳定 cloid 和原始数量；成交响应先保存，再核真仓提交状态。
  尝试提交后查单未知不得自动重发（同 ID 也不重发）；明确终态但成交归档不完整也须停机对账。
  确认尚未提交的意图也须通过当前安全检查，超过 15 分钟不再延迟执行。
- 新止损必须按真实价格步长量化、全量覆盖、stop-market，二次查询确认后才撤旧保护；
  撤单失败、重复或不足量保护不能报成功。未知订单结果也必须尝试保护最新真实剩仓。
- SL 部分成交进入持久化撤退流程；禁止再平衡加仓。原 SL 来源、应退出数量和成交明细保留至完整对账。
- 真实成交与下一次信号决策分开提交；成交前收盘的 K 线不能触发成交后的反向动作。
  重复 K 线不重做，GAP/缺游标只保护、不追历史交易；`bot.resync` 默认预览，应用需明确接受跳过历史。
- 直接 Python 入口和 resync 共用状态文件锁；JSON 状态原子替换并 fsync。预览不写策略状态或订单。
- 保护/真值/信号故障返回非零；成交后净值与仓位必须重新查询，未知时不写旧快照伪装最新。
- 碎仓也强制挂保护（无 dust 豁免）；HL $10 最小名义额可能拒绝小额触发单，离线替身测不出
  ——恢复交易前的 report_only 验证必须覆盖此点，被拒时另行对齐处置方案、不得回退为无保护。
- 详细修复清单、旧文件迁移和恢复步骤见 `docs/2026-09-10_audit_fixes.md`。

## 8. 文档地图

- **策略权威档(本腿唯一指引)**:本仓 `docs/btc_const_leverage_strategy.md`
  (§7 V-D 状态机 / 参数继承 / 回测裁决;§1–6 纯恒定杠杆基线 + 爆仓压测;2026-06-17 自 binance-backtest 迁入)。
- **开发计划**:本仓 `docs/hl-btc-lever-dev-plan.md`(目标结构 / 复用 vs 新写清单 / HL 差异坑 / P0–P5 阶段)。
- 回测脚本/报告/方法论:在 **binance-backtest** 仓(`scripts/btc_dual_bucket.py`、`scripts/btc_const_lev_2x.py`、
  `docs/backtest-result/2026-06-1X_*.md`、`rules/backtest-logic.md`);调参回该仓。
- HL 交易所层参考实现 + HL 差异完整清单:姊妹仓 `hl-alpha`(`exchange/`、`docs/hl-alpha-dev-plan.md`)。
- 执行层蓝本(下单语义 / watcher 加固 / VPS 运行架构):`binance-futures-bot`(`AGENTS.md` + `rules/`)。
- 策略母档(本腿衍化来源、所有「囤币档」引用的出处):`btc-hodl`
  (`docs/btc_hodl_hedge_strategy.md`,OKX 囤币腿 v2)。
- 同族 HL 囤币腿:`hl-btc-hodl`(`docs/hl-btc-hodl-strategy.md`)。原引用的
  `btc_hodl_hedge_strategy_locked.md` 在该仓 git 历史中从未存在;「双桶之桶一」的配对
  也未被该仓确认,按同族参照对待,不作机制出处。
- **Telegram 不归本仓**:本仓不含 Telegram 代码,播报 = 脚本 stdout 被本机 songshu 网关逐字转发
  (接线见蓝本 `rules/telegram-songshu.md`);本仓只负责 stdout 干净可读。
