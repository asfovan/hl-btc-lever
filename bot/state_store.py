"""FSM 状态持久化(JSON,单标的单账户)。

交易所是【持仓真值】;本地只存交易所无法恢复的【回测元数据】:
  state         LEVERED / FLAT
  lev_entry     进 LEVERED 的成交价(naked_stop=B 锚基准)
  flat_entry    进 FLAT 的清仓价(TP 基准)
  flat_low      FLAT 期最低收盘(SL 基准,跟踪式,每根更新)
  last_reb_key  上次再平衡的周期桶号(1h 边界判定)
进程重启后从此文件恢复;文件缺失=冷启动(引擎按实际持仓初始化)。
"""
from __future__ import annotations

import json
import os
import tempfile
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Optional

from strategy.state_machine import LEVERED, FLAT, STATES


@dataclass
class FsmState:
    state: str = LEVERED
    lev_entry: Optional[float] = None
    flat_entry: Optional[float] = None
    flat_low: Optional[float] = None
    last_reb_key: Optional[int] = None
    updated_ms: Optional[int] = None
    # 当前 bar 对齐的日线 EMA21 / 当前收盘价(供 dashboard 只读复算下穿触发/价差);
    # 只存当前值、不留历史。旧文件缺键 → None(dataclass 默认)。
    ema_i: Optional[float] = None
    c_i: Optional[float] = None

    def validate(self) -> None:
        if self.state not in STATES:
            raise ValueError(f"bad state in store: {self.state!r}")


class StateStore:
    def __init__(self, path: str | Path):
        self.path = Path(path)

    def load(self) -> Optional[FsmState]:
        """返回持久化的 FsmState;文件不存在 → None(冷启动)。"""
        if not self.path.exists():
            return None
        with self.path.open(encoding="utf-8") as f:
            raw = json.load(f)
        st = FsmState(**raw)
        st.validate()
        return st

    def save(self, st: FsmState) -> None:
        """原子写(临时文件 + rename),防中途崩溃留半截文件。"""
        st.validate()
        self.path.parent.mkdir(parents=True, exist_ok=True)
        fd, tmp = tempfile.mkstemp(dir=str(self.path.parent), suffix=".tmp")
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as f:
                json.dump(asdict(st), f, ensure_ascii=False, indent=1)
            os.replace(tmp, self.path)
        finally:
            if os.path.exists(tmp):
                os.unlink(tmp)
