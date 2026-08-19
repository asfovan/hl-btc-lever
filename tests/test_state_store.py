"""StateStore 往返 + 旧文件兼容(ema_i/c_i 落库供 dashboard 只读)。"""

from __future__ import annotations

import json

from bot.state_store import FsmState, StateStore
from strategy.state_machine import LEVERED


def test_roundtrip_persists_ema_and_close(tmp_path):
    store = StateStore(tmp_path / "fsm_state.json")
    store.save(FsmState(state=LEVERED, lev_entry=62000.0, updated_ms=1700, ema_i=65678.0, c_i=64517.0))
    st = store.load()
    assert st is not None
    assert st.ema_i == 65678.0 and st.c_i == 64517.0
    assert st.state == LEVERED and st.lev_entry == 62000.0


def test_load_legacy_file_without_ema(tmp_path):
    # 旧文件无 ema_i/c_i → dataclass 默认 None,不报错。
    p = tmp_path / "fsm_state.json"
    p.write_text(json.dumps({
        "state": LEVERED, "lev_entry": 62000.0, "flat_entry": None,
        "flat_low": None, "last_reb_key": None, "updated_ms": 1700,
    }), encoding="utf-8")
    st = StateStore(p).load()
    assert st is not None
    assert st.ema_i is None and st.c_i is None
    assert st.lev_entry == 62000.0


def test_load_ignores_unknown_keys(tmp_path):
    """L-07:未来版本写入的未知键在回滚后不得崩老引擎。"""
    import json
    from bot.state_store import StateStore, FsmState

    path = tmp_path / "fsm_state.json"
    path.write_text(json.dumps({
        "state": "LEVERED", "lev_entry": 100.0,
        "some_future_key": {"nested": True},
    }), encoding="utf-8")
    st = StateStore(path).load()
    assert isinstance(st, FsmState)
    assert st.state == "LEVERED" and st.lev_entry == 100.0
    assert st.pending_retreat is False  # 缺失键走默认
