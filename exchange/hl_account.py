"""Hyperliquid 账户/持仓/成交查询(按地址查,走公开 /info 端点,无需签名)。

复用 HyperliquidInfoClient 的加固传输层(429 退避/连接池),不走 SDK 的 Info。
替代蓝本 binance_private.py 的账户查询部分:
- user_state(clearinghouseState) → 持仓/保证金
- userFillsByTime → 成交(替代 user_trades + income_history 的 REALIZED_PNL/COMMISSION)
- userFunding → 资金费(替代 income_history 的 FUNDING_FEE)
- frontendOpenOrders → 挂单含触发单(替代 open_algo_orders)
"""
from __future__ import annotations

from typing import Any, Dict, List, Optional

from .hl_info import HyperliquidInfoClient


def _f(value: Any, default: float = 0.0) -> float:
    try:
        return float(value)
    except (TypeError, ValueError):
        return default


class HyperliquidAccountClient:
    def __init__(self, info: HyperliquidInfoClient, account_address: str):
        self.info = info
        self.address = account_address

    # ------------------------------------------------------------------
    # 原始端点
    # ------------------------------------------------------------------

    def user_state(self) -> Dict[str, Any]:
        return self.info._post_info({"type": "clearinghouseState", "user": self.address})

    def user_fills_by_time(self, start_ms: int, end_ms: Optional[int] = None) -> List[Dict[str, Any]]:
        body: Dict[str, Any] = {"type": "userFillsByTime", "user": self.address, "startTime": int(start_ms)}
        if end_ms is not None:
            body["endTime"] = int(end_ms)
        return self.info._post_info(body)

    def user_funding(self, start_ms: int, end_ms: Optional[int] = None) -> List[Dict[str, Any]]:
        body: Dict[str, Any] = {"type": "userFunding", "user": self.address, "startTime": int(start_ms)}
        if end_ms is not None:
            body["endTime"] = int(end_ms)
        return self.info._post_info(body)

    def open_orders(self) -> List[Dict[str, Any]]:
        """全部挂单(frontendOpenOrders 含触发单的 orderType/triggerPx/reduceOnly 字段)。"""
        return self.info._post_info({"type": "frontendOpenOrders", "user": self.address})

    def open_sl_triggers(self, symbol: str,
                         orders: Optional[List[Dict[str, Any]]] = None) -> List[Dict[str, Any]]:
        """挂在交易所的 reduce-only 卖出止损触发单(盘中实时 naked_stop 的真值源)。

        从 frontendOpenOrders 过滤:coin==symbol ∧ 止损触发单 ∧ reduce_only ∧ 卖出(side=="A",平多)。
        HL 无订单状态查询;触发单成交/撤销后即从 open_orders 消失 → 这正是 fail-closed 友好的对账依据
        (引擎据此自愈补挂/扫孤儿,不依赖"是否成交"探测)。

        HL side 编码:"B"=bid=买、"A"=ask=卖。SL 字段可能表现为 orderType 含 Stop
        或 tpsl=="sl";不能仅凭 isTrigger,否则会把 Take Profit 也当孤儿撤掉。返回归一化行:
          {"oid","trigger_px","sz","is_buy","reduce_only","order_type","cloid"}
        """
        rows = orders if orders is not None else self.open_orders()
        out: List[Dict[str, Any]] = []
        for o in rows or []:
            if str(o.get("coin")) != str(symbol):
                continue
            order_type = str(o.get("orderType", ""))
            tpsl = str(o.get("tpsl") or o.get("tpslType") or "").lower()
            is_stop = tpsl == "sl" or "stop" in order_type.lower()
            is_trigger = bool(o.get("isTrigger")) or bool(o.get("triggerPx")) or is_stop
            reduce_only = bool(o.get("reduceOnly"))
            is_buy = str(o.get("side")) == "B"
            if not (is_trigger and is_stop and reduce_only and not is_buy):
                continue
            out.append({
                "oid": o.get("oid"),
                "trigger_px": _f(o.get("triggerPx")) or _f(o.get("limitPx")),
                "sz": _f(o.get("sz")),
                "is_buy": is_buy,
                "reduce_only": reduce_only,
                "order_type": order_type,
                "tpsl": tpsl or None,
                "cloid": o.get("cloid"),
            })
        return out

    def spot_state(self) -> Dict[str, Any]:
        return self.info._post_info({"type": "spotClearinghouseState", "user": self.address})

    def spot_usdc(self, spot_state: Optional[Dict[str, Any]] = None) -> Dict[str, float]:
        """spot USDC 余额 (total, hold, free)。统一账户下 spot USDC 直接充当永续保证金,
        是真实可用基数(详见 balances() 注释)。hold = 被挂单冻结部分,free = total − hold。"""
        st = spot_state if spot_state is not None else self.spot_state()
        for bal in st.get("balances", []) or []:
            if str(bal.get("coin")) == "USDC":
                total = _f(bal.get("total"))
                hold = _f(bal.get("hold"))
                return {"total": total, "hold": hold, "free": max(0.0, total - hold)}
        return {"total": 0.0, "hold": 0.0, "free": 0.0}

    # ------------------------------------------------------------------
    # 归一化视图(供执行层消费,形状对齐蓝本)
    # ------------------------------------------------------------------

    def positions(self, state: Optional[Dict[str, Any]] = None) -> List[Dict[str, Any]]:
        """非零净持仓,形状对齐蓝本 fetch_exchange_positions 的行。

        HL 单向净持仓:szi 符号即方向(>0 LONG / <0 SHORT),没有 positionSide。
        """
        st = state if state is not None else self.user_state()
        out: List[Dict[str, Any]] = []
        for ap in st.get("assetPositions", []) or []:
            pos = ap.get("position") or {}
            szi = _f(pos.get("szi"))
            if szi == 0:
                continue
            lev = pos.get("leverage") or {}
            out.append({
                "source": "exchange",
                "symbol": pos.get("coin"),
                "direction": "LONG" if szi > 0 else "SHORT",
                "quantity": abs(szi),
                "entry_price": _f(pos.get("entryPx")),
                "mark_price": 0.0,  # clearinghouseState 不带标记价;调用方用扫描价补
                "unrealized_pnl": _f(pos.get("unrealizedPnl")),
                "leverage": int(_f(lev.get("value"), 0)),
                "liquidation_price": _f(pos.get("liquidationPx")),
                "notional_usdt": abs(_f(pos.get("positionValue"))),
                "margin_type": str(lev.get("type") or ""),
            })
        return out

    def balances(self, state: Optional[Dict[str, Any]] = None) -> Dict[str, float]:
        """(available, wallet) 语义对齐蓝本:
        - available ← withdrawable(可自由动用的保证金,对应 availableBalance)
        - wallet    ← accountValue − Σ未实现盈亏(只含已实现,对应 totalWalletBalance;
                      HL 的 accountValue 含浮盈,直接当风险基数会让纸面盈利放大风险预算)

        ⚠️ Hyperliquid Unified Account 适配:统一账户模式下资金合并,spot USDC 直接充当
        永续保证金,perps clearinghouseState 的 accountValue/withdrawable 恒为 0(钱记在
        spotClearinghouseState)。仅当 perps 侧两项都 ≤0 时,回退到 spot USDC 的可动用余额
        (free = total − hold)作为 available 与 wallet 基数;非统一账户(perps 有值)走原逻辑,
        零影响。一旦统一账户开了仓,positionValue 会回填 perps accountValue,自动切回 perps 口径。
        """
        st = state if state is not None else self.user_state()
        ms = st.get("marginSummary") or {}
        account_value = _f(ms.get("accountValue"))
        unrealized = sum(
            _f((ap.get("position") or {}).get("unrealizedPnl"))
            for ap in st.get("assetPositions", []) or []
        )
        withdrawable = _f(st.get("withdrawable"))
        wallet = account_value - unrealized

        # 统一账户回退:perps 保证金口径为空,改读 spot USDC 可动用余额。
        spot_usdc_free = 0.0
        if withdrawable <= 0.0 and account_value <= 0.0:
            spot_usdc_free = self.spot_usdc().get("free", 0.0)

        return {
            "available": withdrawable if withdrawable > 0.0 else spot_usdc_free,
            "wallet": wallet if wallet > 0.0 else spot_usdc_free,
            "account_value": account_value if account_value > 0.0 else spot_usdc_free,
        }

    def equity_nav(self, state: Optional[Dict[str, Any]] = None,
                   spot_state: Optional[Dict[str, Any]] = None) -> float:
        """U 本位真实 NAV(统一账户安全):perp marginSummary.accountValue + 未质押 free spot USDC。

        命门(坑#4 杠杆记账):统一账户开仓只把所需保证金从 spot「锁住」(hold),其余 free spot
        USDC 留在 spot 侧、**不计入 perp accountValue**。故 `balances()['account_value']`(=perp
        accountValue)只在**满仓 2x 全质押**时≈真 NAV,**仓位偏离 2x(恰是再平衡要动作时)会少算 free
        spot → NAV 腰斩级低估**(实测半仓 49.84 vs 真 99.40)。

        本式 = perp_av(含已质押保证金 + 全部浮盈)+ spot_free(未质押余额),两者不相交、无重复计,
        覆盖:FLAT(perp_av=0、全是 free spot)/ 满仓(全质押、free≈0)/ 半仓(各半)/ 纯永续账户
        (free=0,退化为 perp_av)。
        """
        st = state if state is not None else self.user_state()
        perp_av = _f((st.get("marginSummary") or {}).get("accountValue"))
        spot_free = self.spot_usdc(spot_state).get("free", 0.0)
        return perp_av + spot_free
