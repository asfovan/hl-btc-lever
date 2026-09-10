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
import math
import fcntl
from contextlib import contextmanager
import os
import tempfile
from dataclasses import asdict, dataclass, fields, field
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
    # 盘中实时 naked_stop:LEVERED 期挂在 HL 的 reduce-only SL 触发单锚点(执行层,非回测元数据)。
    # 真值仍是交易所挂单(open_sl_triggers);这里只缓存 oid/价/量用于对账与去重。
    #   sl_oid      resting SL 触发单的 HL order id(撤单/对账;无单=None)
    #   sl_trigger  挂单触发价 = lev_entry×(1−naked_stop)(漂移检测;再平衡不移)
    #   sl_size     挂单数量 = 当时仓位 BTC(再平衡改仓位 → size 陈旧需重挂)
    # 旧文件缺键 → None(dataclass 默认),向后兼容、无迁移。
    sl_oid: Optional[int] = None
    sl_trigger: Optional[float] = None
    sl_size: Optional[float] = None
    # 撤退意图锚(审计 L-01):TO_FLAT 决策已发出但真仓尚未归零(零成交/部分成交/执行中断)。
    # cross_dn 是边沿触发、错过不重发;此标志让引擎在下一 tick 继续补撤退,直到真仓 FLAT 才清零。
    pending_retreat: bool = False
    last_bar_ms: Optional[int] = None
    effective_ms: Optional[int] = None
    pending_order: Optional[dict] = None
    last_execution: Optional[dict] = None
    exit_source_oid: Optional[int] = None
    exit_stop_oids: list = field(default_factory=list)
    exit_expected_qty: Optional[float] = None
    exit_fills: dict = field(default_factory=dict)
    protection_error: Optional[str] = None

    def validate(self) -> None:
        if self.state not in STATES:
            raise ValueError(f"bad state in store: {self.state!r}")
        for key in ('lev_entry', 'flat_entry', 'flat_low', 'ema_i', 'c_i', 'sl_trigger', 'sl_size', 'exit_expected_qty'):
            value = getattr(self, key)
            if value is not None and (isinstance(value, bool) or not isinstance(value, (int, float))
                                      or not math.isfinite(value) or value <= 0):
                raise ValueError(f"invalid state field {key}={value!r}")
        for key in ('last_bar_ms', 'effective_ms', 'updated_ms', 'last_reb_key'):
            value = getattr(self, key)
            if value is not None and (type(value) is not int or value < 0):
                raise ValueError(f"invalid state timestamp {key}")
        if type(self.pending_retreat) is not bool or not isinstance(self.exit_fills, dict):
            raise ValueError('invalid recovery state')
        if self.pending_order is not None and not isinstance(self.pending_order, dict):
            raise ValueError('invalid pending order')
        if self.pending_order is not None:
            intent = self.pending_order
            cloid = intent.get('cloid')
            if not isinstance(cloid, str) or len(cloid) != 34 or not cloid.startswith('0x'):
                raise ValueError('invalid pending cloid')
            try:
                int(cloid[2:], 16)
            except ValueError:
                raise ValueError('invalid pending cloid') from None
            if intent.get('action') not in ('HOLD', 'TO_FLAT', 'TO_LEVER') or intent.get('side') not in ('buy', 'sell'):
                raise ValueError('invalid pending action/side')
            for key in ('qty', 'before_qty', 'created_ms', 'reb_key'):
                value = intent.get(key)
                if type(value) not in (float, int) or not math.isfinite(value) or value < 0:
                    raise ValueError(f'invalid pending {key}')
            if intent['qty'] <= 0:
                raise ValueError('invalid pending quantity')
            if 'submitted' in intent and type(intent['submitted']) is not bool:
                raise ValueError('invalid pending submitted flag')


class StateStore:
    def __init__(self, path: str | Path):
        self.path = Path(path)

    def load(self) -> Optional[FsmState]:
        """返回持久化的 FsmState;文件不存在 → None(冷启动)。"""
        if not self.path.exists():
            return None
        with self.path.open(encoding="utf-8") as f:
            raw = json.load(f)
        # 前向兼容(审计 L-07):忽略未知键(新版本写入的键在回滚后不该崩老引擎),
        # 缺失键走 dataclass 默认。
        known = {f.name for f in fields(FsmState)}
        st = FsmState(**{k: v for k, v in raw.items() if k in known})
        st.validate()
        return st

    def save(self, st: FsmState) -> None:
        """原子写(临时文件 + rename),防中途崩溃留半截文件。"""
        st.validate()
        self.path.parent.mkdir(parents=True, exist_ok=True)
        fd, tmp = tempfile.mkstemp(dir=str(self.path.parent), suffix=".tmp")
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as f:
                json.dump(asdict(st), f, ensure_ascii=False, indent=1, allow_nan=False)
                f.flush()
                os.fsync(f.fileno())
            os.replace(tmp, self.path)
            dir_fd = os.open(self.path.parent, os.O_RDONLY | os.O_DIRECTORY)
            try:
                os.fsync(dir_fd)
            finally:
                os.close(dir_fd)
        finally:
            if os.path.exists(tmp):
                os.unlink(tmp)

    @contextmanager
    def lock(self):
        """All writable engine/resync entry points share this lock, including direct Python runs."""
        self.path.parent.mkdir(parents=True, exist_ok=True)
        with self.path.with_suffix(self.path.suffix + '.lock').open('a') as handle:
            fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
            try:
                yield
            finally:
                fcntl.flock(handle, fcntl.LOCK_UN)


class NavSnapshotStore:
    """账户净值时序(append-only JSONL,每 tick 一行)。

    与 fsm_state.json(只存【当前】态)分开职责:这里留【历史】,供 dashboard 画密集
    NAV 曲线。每行一条独立 JSON,append-only:崩溃至多丢正在写的最后一行,已落的行不受影响,
    无需原子重写整个文件。每条记录:
      ts        UTC 毫秒
      nav       账户净值(equity_nav = perp accountValue + free spot)
      notional  当前名义敞口(可空)
      price     当前价(可空)
      state     LEVERED / FLAT(可空)
    落库纯属遥测:写失败只损失一个数据点,【调用方必须 fail-open】,绝不可阻断交易。
    """

    def __init__(self, path: str | Path):
        self.path = Path(path)

    def append(
        self,
        *,
        ts: int,
        nav: float,
        notional: Optional[float] = None,
        price: Optional[float] = None,
        state: Optional[str] = None,
    ) -> None:
        rec: dict = {"ts": int(ts), "nav": float(nav)}
        if notional is not None:
            rec["notional"] = float(notional)
        if price is not None:
            rec["price"] = float(price)
        if state is not None:
            rec["state"] = str(state)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        with self.path.open("a", encoding="utf-8") as f:
            f.write(json.dumps(rec, ensure_ascii=False) + "\n")


class CashflowStore:
    """外部现金流(注资/提取)登记(append-only JSONL,人工一次性事件)。

    供 dashboard 算时间加权收益率(TWR)剔除外部流动:nav 时序里的「注资跳变」不能算策略收益。
    与 NavSnapshotStore 分开:那是每 tick 遥测,这是稀疏的人工事件。每条记录:
      ts          流动发生时刻(UTC 毫秒);TWR 按「期初」归入子期,须落在注资前末快照与后首快照之间
      amount_usd  含符号美金额:注资正 / 提取负
      kind        deposit / withdraw
      note        备注
      created_ms  登记写入时刻(UTC 毫秒)
    """

    def __init__(self, path: str | Path):
        self.path = Path(path)

    def append(
        self,
        *,
        ts: int,
        amount_usd: float,
        kind: str,
        note: str = "",
        created_ms: int,
    ) -> None:
        rec = {
            "ts": int(ts),
            "amount_usd": float(amount_usd),
            "kind": str(kind),
            "note": str(note),
            "created_ms": int(created_ms),
        }
        self.path.parent.mkdir(parents=True, exist_ok=True)
        with self.path.open("a", encoding="utf-8") as f:
            f.write(json.dumps(rec, ensure_ascii=False) + "\n")

    def read_all(self) -> list[dict]:
        """按写入顺序返回全部记录;文件缺失 → []。"""
        if not self.path.exists():
            return []
        out: list[dict] = []
        with self.path.open(encoding="utf-8") as f:
            for line in f:
                line = line.strip()
                if line:
                    out.append(json.loads(line))
        return out
