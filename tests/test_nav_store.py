"""NavSnapshotStore append-only 落库(每 tick 一行,供 dashboard 画密集 NAV 曲线)。"""

from __future__ import annotations

import json

from bot.state_store import NavSnapshotStore
from strategy.state_machine import FLAT, LEVERED


def _lines(path) -> list[dict]:
    return [json.loads(ln) for ln in path.read_text(encoding="utf-8").splitlines() if ln.strip()]


def test_append_writes_one_json_line_per_call(tmp_path):
    p = tmp_path / "nav_snapshots.jsonl"
    store = NavSnapshotStore(p)
    store.append(ts=1700, nav=99.4, notional=199.0, price=64180.0, state=LEVERED)
    store.append(ts=1701, nav=98.9, notional=0.0, price=64000.0, state=FLAT)

    rows = _lines(p)
    assert len(rows) == 2  # append-only:逐行累积,不覆盖
    assert rows[0] == {"ts": 1700, "nav": 99.4, "notional": 199.0, "price": 64180.0, "state": LEVERED}
    assert rows[1]["state"] == FLAT and rows[1]["nav"] == 98.9


def test_optional_fields_omitted_when_none(tmp_path):
    p = tmp_path / "nav_snapshots.jsonl"
    NavSnapshotStore(p).append(ts=42, nav=100.0)
    rows = _lines(p)
    assert rows == [{"ts": 42, "nav": 100.0}]  # 缺省字段不落键


def test_creates_parent_dir(tmp_path):
    p = tmp_path / "nested" / "data" / "nav_snapshots.jsonl"
    NavSnapshotStore(p).append(ts=1, nav=50.0)
    assert p.exists() and _lines(p)[0]["nav"] == 50.0
