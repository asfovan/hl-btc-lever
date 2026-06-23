"""CashflowStore append-only 落库 + cashflow CLI 纯函数(供 dashboard 算 TWR 剔除注资)。"""

from __future__ import annotations

import argparse
import json

import pytest

from bot.cashflow import _parse_at, _resolve_amount
from bot.state_store import CashflowStore

_HKT_MS = 8 * 3600 * 1000


def test_append_writes_one_json_line_per_call(tmp_path):
    p = tmp_path / "cashflows.jsonl"
    store = CashflowStore(p)
    store.append(ts=1700, amount_usd=50.0, kind="deposit", note="seed", created_ms=1701)
    store.append(ts=1800, amount_usd=-30.0, kind="withdraw", note="", created_ms=1801)

    rows = [json.loads(ln) for ln in p.read_text(encoding="utf-8").splitlines() if ln.strip()]
    assert len(rows) == 2
    assert rows[0] == {
        "ts": 1700, "amount_usd": 50.0, "kind": "deposit", "note": "seed", "created_ms": 1701,
    }
    assert rows[1]["amount_usd"] == -30.0 and rows[1]["kind"] == "withdraw"


def test_read_all_preserves_write_order_and_missing_file(tmp_path):
    p = tmp_path / "cashflows.jsonl"
    assert CashflowStore(p).read_all() == []  # 缺文件 → []
    store = CashflowStore(p)
    store.append(ts=1, amount_usd=10.0, kind="deposit", created_ms=0)
    store.append(ts=2, amount_usd=20.0, kind="deposit", created_ms=0)
    out = store.read_all()
    assert [r["ts"] for r in out] == [1, 2]


def test_resolve_amount_withdraw_is_negative():
    dep = argparse.Namespace(amount_usd=50.0, kind="deposit")
    wd = argparse.Namespace(amount_usd=50.0, kind="withdraw")
    assert _resolve_amount(dep) == 50.0
    assert _resolve_amount(wd) == -50.0


def test_resolve_amount_requires_amount():
    with pytest.raises(SystemExit):
        _resolve_amount(argparse.Namespace(amount_usd=None, kind="deposit"))


def test_parse_at_ms_iso_and_bare_date():
    assert _parse_at("1782197161276") == 1782197161276  # 纯数字 ms 直传
    # 完整 ISO(UTC)
    assert _parse_at("2026-06-23T01:31:03+00:00") == 1782178263000
    # 裸日期按 HKT 00:00 → UTC = 前一日 16:00
    bare = _parse_at("2026-06-23")
    expect = _parse_at("2026-06-23T00:00:00") + 0
    assert bare == expect
    # 裸日期 HKT 偏移核对:同瞬间的 UTC ms 应比 naive-UTC 早 8h
    assert _parse_at("2026-06-23") == _parse_at("2026-06-23T00:00:00+08:00")


def test_cli_add_writes_record(tmp_path, monkeypatch):
    cfg = tmp_path / "config.yaml"
    cfg.write_text(
        "execution:\n  cashflow_store: " + str(tmp_path / "cf.jsonl") + "\n",
        encoding="utf-8",
    )
    import sys

    from bot import cashflow

    monkeypatch.setattr(
        sys, "argv",
        ["cashflow", "--config", str(cfg), "add", "--amount-usd", "50",
         "--kind", "deposit", "--at", "1782197161276", "--note", "t"],
    )
    assert cashflow.main() == 0
    rows = CashflowStore(tmp_path / "cf.jsonl").read_all()
    assert len(rows) == 1 and rows[0]["amount_usd"] == 50.0 and rows[0]["ts"] == 1782197161276
