"""美金本位注资/提取登记 CLI(写 data/cashflows.jsonl;供 dashboard 算时间加权收益率 TWR 剔除外部流动)。

  python -m bot.cashflow add --amount-usd 50 --kind deposit --at 1782197161276 --note "..."
  python -m bot.cashflow add --amount-usd 30 --kind withdraw
  python -m bot.cashflow list

只登记、不连交易所、不下单;仅 append 本地 cashflows.jsonl。amount 含符号(注资正 / 提取负),
美金口径:nav 是账户净值(USD),注资/提取直接改变 nav,故须登记以剔除。

--at 接受三种:纯数字(epoch ms 直传)、完整 ISO(如 2026-06-23T01:31:03+00:00)、裸日期
2026-06-23(按 HKT 当日 00:00 解释)。缺省=now。**TWR 要求** ts 落在「注资前最后 nav 快照」与
「注资后首 nav 快照」之间,推荐对齐注资后首个 nav 快照的 ts,否则曲线会在错配处先崩后涨。
"""
from __future__ import annotations

import argparse
import time
from datetime import datetime, timedelta, timezone

from bot.config import load_config
from bot.state_store import CashflowStore

_HKT = timezone(timedelta(hours=8))


def _parse_at(at: str | None) -> int:
    """--at -> epoch ms。纯数字=ms 直传;ISO/裸日期经 fromisoformat,naive 按 HKT。缺省=now。"""
    if not at:
        return int(time.time() * 1000)
    s = at.strip()
    if s.isdigit():
        return int(s)
    dt = datetime.fromisoformat(s)
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=_HKT)  # 裸日期/时间按 HKT 解释,与 dashboard HKT 口径一致
    return int(dt.timestamp() * 1000)


def _resolve_amount(args: argparse.Namespace) -> float:
    """返回含符号美金额:deposit 正 / withdraw 负。"""
    if args.amount_usd is None:
        raise SystemExit("需 --amount-usd")
    amt = abs(float(args.amount_usd))
    return -amt if args.kind == "withdraw" else amt


def _cashflow_path(config_path: str) -> str:
    cfg = load_config(config_path)
    return cfg.get("execution", {}).get("cashflow_store", "data/cashflows.jsonl")


def main() -> int:
    ap = argparse.ArgumentParser(description="hl-btc-lever 注资/提取登记(写 cashflows.jsonl)")
    ap.add_argument("--config", default="configs/config.yaml")
    sub = ap.add_subparsers(dest="cmd", required=True)

    a = sub.add_parser("add", help="登记一笔现金流")
    a.add_argument("--amount-usd", type=float, default=None, help="美金额(正,符号由 --kind 决定)")
    a.add_argument("--kind", choices=["deposit", "withdraw"], default="deposit")
    a.add_argument("--at", default=None, help="epoch ms / ISO / 裸日期(HKT);缺省=now")
    a.add_argument("--note", default="")
    sub.add_parser("list", help="列出全部现金流")

    args = ap.parse_args()
    store = CashflowStore(_cashflow_path(args.config))
    if args.cmd == "add":
        ts = _parse_at(args.at)
        amt = _resolve_amount(args)
        now = int(time.time() * 1000)
        store.append(ts=ts, amount_usd=amt, kind=args.kind, note=args.note, created_ms=now)
        iso = datetime.fromtimestamp(ts / 1000, tz=_HKT).isoformat()
        print(f"登记: {amt:+.2f} USD  kind={args.kind}  at={iso} (ts={ts})  note={args.note!r}")
    else:
        rows = store.read_all()
        if not rows:
            print("(无现金流记录)")
        for r in rows:
            iso = datetime.fromtimestamp(r["ts"] / 1000, tz=_HKT).isoformat()
            print(f"{r['amount_usd']:+.2f} USD  {r['kind']:8s}  {iso}  {r.get('note', '')}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
