"""Hyperliquid 交易规则:数量/价格取整 + OrderPlan 归一化。

替代蓝本 bot/exchange_rules.py(Binance PRICE_FILTER/LOT_SIZE 版)。HL 的规则:

- 数量:按 szDecimals 取整(step = 10^-szDecimals);下单 size 是币的数量。
- 价格:最多 5 位有效数字,且小数位 ≤ MAX_DECIMALS - szDecimals(perp MAX_DECIMALS=6);
  整数价恒合法(即 ≥10^5 的价取整到个位即可,不再受 5 位有效数字约束)。
- 最小订单:名义额 ≥ $10。

OrderPlan 归一化逻辑(TP 碎仓回滚/RUNNER 腿置零/fail-closed 旗标)与蓝本逐行同构,
只换取整原语——回测背书的退出梯子语义不因交易所迁移而漂移。
"""
from __future__ import annotations

from dataclasses import dataclass, replace
from decimal import Decimal, ROUND_DOWN, ROUND_UP
from typing import Any, Dict, List, TYPE_CHECKING

if TYPE_CHECKING:  # OrderPlan 归一化(reanchor_to_fill/OrderPlanNormalizer)本腿未用;
    from strategy.order_plan import OrderPlan  # 仅供类型标注,运行期不依赖(蓝本模块未随 exchange/ 迁入)

# HL perp 价格小数位上限基数(spot 是 8;本 bot 只做 perp)。
HL_PERP_MAX_DECIMALS = 6
# HL 全局最小订单名义额(USD)。
HL_MIN_NOTIONAL = Decimal("10")
# 价格最多 5 位有效数字(整数价例外)。
HL_PRICE_SIG_FIGS = 5


@dataclass
class SymbolRules:
    symbol: str
    sz_decimals: int
    step_size: Decimal
    min_qty: Decimal
    min_notional: Decimal
    max_leverage: int

    def to_dict(self) -> Dict[str, Any]:
        return {
            "symbol": self.symbol,
            "sz_decimals": self.sz_decimals,
            "step_size": str(self.step_size),
            "min_qty": str(self.min_qty),
            "min_notional": str(self.min_notional),
            "max_leverage": self.max_leverage,
        }


def _dec(value: Any) -> Decimal:
    return Decimal(str(value))


def floor_to_step(value: Any, step: Decimal) -> Decimal:
    v = _dec(value)
    if step <= 0:
        return v
    return (v / step).to_integral_value(rounding=ROUND_DOWN) * step


def ceil_to_step(value: Any, step: Decimal) -> Decimal:
    v = _dec(value)
    if step <= 0:
        return v
    return (v / step).to_integral_value(rounding=ROUND_UP) * step


def hl_price_tick(price: Any, sz_decimals: int) -> Decimal:
    """给定价格量级下的合法取整步长。

    允许小数位 = min(6 - szDecimals, 5 位有效数字给的小数位);
    价格整数部分 ≥5 位时取整到个位(整数价恒合法)。
    """
    p = abs(_dec(price))
    max_decimals = max(0, HL_PERP_MAX_DECIMALS - int(sz_decimals))
    if p == 0:
        return Decimal(1).scaleb(-max_decimals)
    # adjusted() = 最高有效位的十进制指数(1234.5 → 3;0.0012 → -3)
    int_digits = p.adjusted() + 1
    sig_fig_decimals = HL_PRICE_SIG_FIGS - int_digits
    allowed_decimals = min(max_decimals, sig_fig_decimals)
    if allowed_decimals < 0:
        # 5 位有效数字本要求十位/百位取整,但整数价恒合法 → 个位即可。
        allowed_decimals = 0
    return Decimal(1).scaleb(-allowed_decimals)


def round_price_for_side(price: Any, sz_decimals: int, side: str, trigger_kind: str = "generic") -> Decimal:
    """方向保守取整(语义同蓝本):平仓 SELL 向下、平仓 BUY 向上,触发不过分乐观。"""
    tick = hl_price_tick(price, sz_decimals)
    if side == "SELL":
        return floor_to_step(price, tick)
    if side == "BUY":
        return ceil_to_step(price, tick)
    return floor_to_step(price, tick)


def reanchor_to_fill(plan: OrderPlan, fill_price: float) -> OrderPlan:
    """按实际成交价重锚 SL/TP/保本触发价(逻辑同蓝本,取整换 HL 规则)。

    szDecimals 从 plan.metadata["exchange_rules"] 读(归一化时写入);缺失或
    成交价不可用时原样返回。数量不动。
    """
    if fill_price is None or fill_price <= 0:
        return plan
    rules_meta = (plan.metadata or {}).get("exchange_rules") or {}
    sz_raw = rules_meta.get("sz_decimals")
    if sz_raw is None:
        return plan
    sz_decimals = int(sz_raw)

    sign = 1 if plan.direction == "LONG" else -1
    close_side = "SELL" if plan.direction == "LONG" else "BUY"
    risk_distance = fill_price * (plan.stop_loss_pct / 100.0)

    new_sl = float(round_price_for_side(fill_price - sign * risk_distance, sz_decimals, close_side, "STOP_MARKET"))

    new_legs: List[Dict[str, Any]] = []
    for leg in plan.exit_legs:
        leg2 = dict(leg)
        if leg2.get("trigger_price") is not None:
            if leg2.get("trigger_type") == "TAKE_PROFIT_R" and leg2.get("r_multiple") is not None:
                price = fill_price + sign * float(leg2["r_multiple"]) * risk_distance
            elif leg2.get("name") == "RUNNER_BREAKEVEN_STOP":
                price = fill_price
            else:
                price = float(leg2["trigger_price"])
            leg2["trigger_price"] = float(
                round_price_for_side(price, sz_decimals, leg2["order_side"], leg2.get("trigger_type", "generic"))
            )
        new_legs.append(leg2)

    return replace(
        plan,
        entry_price_ref=float(fill_price),
        stop_loss_price=new_sl,
        exit_legs=new_legs,
    )


class ExchangeRulesBook:
    """从 HL Info.meta() 构建每币规则(szDecimals/maxLeverage;min_notional 全局 $10)。"""

    def __init__(self, meta: Dict[str, Any]):
        self.rules: Dict[str, SymbolRules] = {}
        for item in meta.get("universe", []):
            symbol = item.get("name")
            if not symbol:
                continue
            sz_decimals = int(item.get("szDecimals", 0))
            step = Decimal(1).scaleb(-sz_decimals)
            self.rules[str(symbol)] = SymbolRules(
                symbol=str(symbol),
                sz_decimals=sz_decimals,
                step_size=step,
                # HL 无独立 minQty:能按 step 取整出 >0 的数量即可下,真正约束是 $10 名义额。
                min_qty=step,
                min_notional=HL_MIN_NOTIONAL,
                max_leverage=int(item.get("maxLeverage", 1)),
            )

    def get(self, symbol: str) -> SymbolRules:
        if symbol not in self.rules:
            raise KeyError(f"missing exchange rules for {symbol}")
        return self.rules[symbol]


class OrderPlanNormalizer:
    """OrderPlan 数量/价格归一化到 HL 规则(结构同蓝本)。"""

    def __init__(self, rules_book: ExchangeRulesBook):
        self.rules_book = rules_book

    def normalize(self, plan: OrderPlan) -> OrderPlan:
        rules = self.rules_book.get(plan.symbol)
        qty = floor_to_step(plan.quantity, rules.step_size)
        flags = list(plan.risk_flags)
        if qty < rules.min_qty:
            flags.append("数量低于交易所最小下单数量")
        notional = qty * _dec(plan.entry_price_ref)
        if notional < rules.min_notional:
            flags.append("名义金额低于交易所最小名义金额")

        # 每腿低于最小量的处理(语义同蓝本):
        # * TP 腿:碎仓不整单失败——该腿置零,粉尘并回前面最大的可下 TP 腿,保持总平仓覆盖。
        # * RUNNER_* 腿:仅计划占位,watcher 按实时净仓驱动,静默置零。
        # 入场 MARKET 的数量/名义额检查仍 fail-closed。
        # HL 注意:TP/SL 触发腿同样受 $10 名义额限制,碎 TP 腿按名义额判定置零。
        _RUNNER_NAMES = {"RUNNER_BREAKEVEN_STOP", "RUNNER_SIGNAL_INVALID_EXIT"}
        normalized_legs: List[Dict[str, Any]] = []
        for leg in plan.exit_legs:
            leg2 = dict(leg)
            leg_qty = floor_to_step(leg2["close_quantity"], rules.step_size)
            if leg2.get("trigger_price") is not None:
                leg2["trigger_price"] = float(
                    round_price_for_side(leg2["trigger_price"], rules.sz_decimals, leg2["order_side"], leg2["trigger_type"])
                )
            leg_notional = leg_qty * _dec(plan.entry_price_ref)
            if leg_qty < rules.min_qty or leg_notional < rules.min_notional:
                name = leg2.get("name")
                if name not in _RUNNER_NAMES:
                    placeable_tps = [L for L in normalized_legs if L.get("name", "").startswith("TP") and L.get("close_quantity", 0.0) > 0]
                    if placeable_tps:
                        target = max(placeable_tps, key=lambda L: L["close_quantity"])
                        merged = floor_to_step(_dec(target["close_quantity"]) + leg_qty, rules.step_size)
                        target["close_quantity"] = float(merged)
                leg2["close_quantity"] = 0.0
                leg2["sub_min_dropped"] = True
            else:
                leg2["close_quantity"] = float(leg_qty)
            normalized_legs.append(leg2)

        stop_loss_price = float(
            round_price_for_side(plan.stop_loss_price, rules.sz_decimals, "SELL" if plan.direction == "LONG" else "BUY", "STOP_MARKET")
        )
        if plan.leverage > rules.max_leverage:
            flags.append(f"杠杆超过交易所上限({rules.max_leverage}x)")
        return replace(
            plan,
            quantity=float(qty),
            notional_usdt=float(notional),
            margin_required_usdt=float(notional / _dec(plan.leverage)),
            stop_loss_price=stop_loss_price,
            exit_legs=normalized_legs,
            risk_flags=flags,
            metadata={**plan.metadata, "exchange_rules": rules.to_dict()},
        )
