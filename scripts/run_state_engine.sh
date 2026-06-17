#!/usr/bin/env bash
# V-D 状态机引擎:评估一次,按 config 走 report_only / mainnet。
# stdout 是 cron 友好的 U 本位播报(songshu 网关 no_agent 任务逐字转发 Telegram,
# 同蓝本接线;本仓不含 Telegram 代码)。每 15m 跑一次,LEVERED 态内部按 1h 边界自判再平衡。
set -euo pipefail
cd "$(dirname "$0")/.."
. .venv/bin/activate

# 防重叠锁:逐币拉 K 线 + 慢市/429 退避时单轮可能超过 cron 周期;
# 非阻塞拿锁,拿不到就跳过本次 tick(避免重复下单)。
LOCK_FILE="${STATE_ENGINE_LOCK:-/tmp/hl-btc-lever_state_engine.lock}"
exec 200>"$LOCK_FILE"
if ! flock -n 200; then
    echo "[lever] previous run still active; skipping this cron tick"
    exit 0
fi

python -m bot.state_engine "$@"
