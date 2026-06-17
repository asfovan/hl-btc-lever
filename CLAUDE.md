# Claude Code 规则入口

本仓库的规则以 `AGENTS.md` 为唯一权威来源,Claude Code 与 Codex 共用该文件。

## 默认动作

- 开始任何任务前,先读取 `AGENTS.md`
- 涉及策略定义/回测依据时,继续读取本仓策略权威档 `docs/btc_const_leverage_strategy_locked.md`
  与开发计划 `docs/hl-btc-lever-dev-plan.md`(路径见 `AGENTS.md` §8 文档地图)

## 本文件维护规则

- 本文件不单独承载规则内容,只作为入口指针
- 规则新增、变更或废弃一律修改 `AGENTS.md`(未来拆分则改 `rules/*.md`)
- 若未来需要对 Claude 与 Codex 给出不同指令,再考虑在本文件补充差异段;当前两家工具使用同一套规则
