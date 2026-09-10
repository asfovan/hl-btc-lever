"""Hyperliquid 下单/撤单/杠杆(签名类操作,走官方 SDK 的 EIP-712 签名)。

只有这个文件碰 SDK 的 Exchange 类;查询走 hl_account(自有加固传输)。
替代蓝本 binance_private.py 的写操作部分。

下单返回统一拆包成蓝本兼容形状(record_trade_if_opened 等不改键名):
  {"orderId": <oid>, "executedQty": <totalSz>, "avgPrice": <avgPx>,
   "resting": bool, "raw": <原始响应>}

注意(开发文档坑#10):SDK bulk_orders 的 grouping 写死 "na",TP/SL 是相互独立的
reduce-only 触发单而非交易所托管 OCO。本执行器按蓝本语义逐单下(SL 强制,TP 尽力),
孤儿触发单由 position_watcher 清理兜底。
"""
from __future__ import annotations

from typing import Any, Dict, Optional
import math

from .credentials import HyperliquidCredentials


class UnsupportedLeverageError(RuntimeError):
    """交易所拒绝配置杠杆(理论上已被前置钳制,保留与蓝本同名异常给引擎循环跳过)。"""


class HlOrderError(RuntimeError):
    """下单动作返回错误状态。"""


def _unwrap_order_response(resp: Any) -> Dict[str, Any]:
    """拆 HL 下单响应,失败抛 HlOrderError。

    成功形状: {"status":"ok","response":{"type":"order","data":{"statuses":[
      {"filled":{"oid":N,"totalSz":"..","avgPx":".."}} | {"resting":{"oid":N}} | {"error":".."}]}}}
    """
    if not isinstance(resp, dict) or resp.get("status") != "ok":
        raise HlOrderError(f"order action failed: {resp!r}")
    data = ((resp.get("response") or {}).get("data") or {})
    statuses = data.get("statuses") or []
    if not statuses:
        raise HlOrderError(f"order action returned no statuses: {resp!r}")
    st = statuses[0]
    if "error" in st:
        raise HlOrderError(str(st["error"]))
    if "filled" in st:
        f = st["filled"]
        try:
            valid = all(math.isfinite(float(f[k])) and float(f[k]) > 0 for k in ('totalSz', 'avgPx'))
        except (KeyError, TypeError, ValueError):
            valid = False
        if not valid or not f.get('oid'):
            raise HlOrderError(f'invalid authoritative fill: {f!r}')
        return {
            "orderId": f.get("oid"),
            "executedQty": f.get("totalSz"),
            "avgPrice": f.get("avgPx"),
            "resting": False,
            "raw": resp,
        }
    if "resting" in st:
        return {
            "orderId": st["resting"].get("oid"),
            "executedQty": None,
            "avgPrice": None,
            "resting": True,
            "raw": resp,
        }
    raise HlOrderError(f"unrecognized order status: {st!r}")


class HyperliquidExchangeClient:
    """SDK Exchange 薄包装。实例化即完成 agent wallet 装载(本地操作,不发网络请求)。"""

    def __init__(self, creds: HyperliquidCredentials, base_url: str, timeout_seconds: int = 10):
        # base_url 来自 config.yaml 的 hyperliquid.base_url(非敏感,单一来源)。
        # fail-closed:主网下单路径上误填 testnet 端点一律拒绝,绝不带病下单。
        if "testnet" in base_url.lower():
            raise ValueError(
                f"refusing to trade against a testnet base_url ({base_url!r}); "
                f"set hyperliquid.base_url=https://api.hyperliquid.xyz in config.yaml"
            )
        # 延迟导入:eth_account/SDK 仅在真实下单路径需要,report_only 不付这个依赖成本。
        from eth_account import Account
        from hyperliquid.exchange import Exchange

        wallet = Account.from_key(creds.secret_key)
        self.exchange = Exchange(
            wallet,
            base_url=base_url.rstrip("/"),
            account_address=creds.account_address,
            timeout=timeout_seconds,
        )
        self.account_address = creds.account_address

    # ------------------------------------------------------------------

    def update_leverage(self, symbol: str, leverage: int, is_cross: bool = True) -> Dict[str, Any]:
        resp = self.exchange.update_leverage(int(leverage), symbol, is_cross)
        if not isinstance(resp, dict) or resp.get("status") != "ok":
            msg = str(resp)
            if "leverage" in msg.lower() or "Leverage" in msg:
                raise UnsupportedLeverageError(f"{symbol} leverage {leverage} rejected: {msg}")
            raise HlOrderError(f"update_leverage failed: {msg}")
        return resp

    def market_open(self, symbol: str, is_buy: bool, sz: float, slippage: float = 0.01,
                    *, cloid: Optional[str] = None) -> Dict[str, Any]:
        """市价开仓(SDK 实现为带滑点上限的 IOC 限价)。

        注意可部分成交:薄盘口下 executedQty 可能 < sz,调用方一律以 executedQty 为准
        (蓝本本就按实际成交量缩放 SL/TP)。
        """
        from hyperliquid.utils.types import Cloid
        resp = self.exchange.market_open(symbol, is_buy, float(sz), None, float(slippage),
                                         cloid=Cloid.from_str(cloid) if cloid else None)
        out = _unwrap_order_response(resp)
        if out["resting"] or out["executedQty"] is None:
            # IOC 不应 resting;防御性处理(意味着完全没成交)。
            raise HlOrderError(f"market_open did not fill: {resp!r}")
        return out

    def market_close(self, symbol: str, sz: Optional[float] = None, slippage: float = 0.01,
                     *, cloid: Optional[str] = None) -> Dict[str, Any]:
        """市价平仓(sz=None 全平)。

        与 market_open 对称的成交防御(审计 L-01):IOC 零成交(resting/无量)一律抛错,
        绝不让调用方把「没平掉」当「已全平」。部分成交返回正常,由调用方按 executedQty
        对账真仓(引擎侧 TO_FLAT 会重读持仓校验残仓)。
        """
        from hyperliquid.utils.types import Cloid
        resp = self.exchange.market_close(symbol, sz, None, float(slippage),
                                          cloid=Cloid.from_str(cloid) if cloid else None)
        out = _unwrap_order_response(resp)
        if out["resting"] or out["executedQty"] is None:
            raise HlOrderError(f"market_close did not fill: {resp!r}")
        return out

    def place_trigger(
        self,
        symbol: str,
        is_buy: bool,
        sz: float,
        trigger_px: float,
        tpsl: str,
        reduce_only: bool = True,
    ) -> Dict[str, Any]:
        """触发市价单(tpsl ∈ {"sl","tp"},reduce_only)。

        HL 触发单要求 limit_px 字段;isMarket=True 时按市价执行,limit_px 取触发价
        (SDK 官方示例同款)。触发单 rest 在触发簿上 → 返回 resting+oid。
        """
        resp = self.exchange.order(
            symbol,
            is_buy,
            float(sz),
            float(trigger_px),
            order_type={"trigger": {"triggerPx": float(trigger_px), "isMarket": True, "tpsl": tpsl}},
            reduce_only=reduce_only,
        )
        return _unwrap_order_response(resp)

    def place_post_only_limit(
        self,
        symbol: str,
        is_buy: bool,
        sz: float,
        limit_px: float,
        reduce_only: bool = True,
    ) -> Dict[str, Any]:
        """post-only 限价单(Alo=add liquidity only)。会立即成交时交易所拒单
        (statuses[0].error),由调用方回退触发市价 TP——语义对齐蓝本 GTX/-5022。"""
        resp = self.exchange.order(
            symbol,
            is_buy,
            float(sz),
            float(limit_px),
            order_type={"limit": {"tif": "Alo"}},
            reduce_only=reduce_only,
        )
        return _unwrap_order_response(resp)

    def cancel(self, symbol: str, oid: int) -> Dict[str, Any]:
        resp = self.exchange.cancel(symbol, int(oid))
        if not isinstance(resp, dict) or resp.get("status") != "ok":
            raise HlOrderError(f"cancel failed: {resp!r}")
        data = ((resp.get("response") or {}).get("data") or {})
        statuses = data.get("statuses") or []
        if statuses and isinstance(statuses[0], dict) and "error" in statuses[0]:
            raise HlOrderError(str(statuses[0]["error"]))
        return resp
