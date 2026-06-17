from __future__ import annotations

from dataclasses import dataclass, asdict, field
from typing import Any, Dict, List, Optional


@dataclass
class ScoreBreakdown:
    volatility: float
    volume: float
    momentum: float
    breakout: float
    open_interest: float
    liquidity: float
    funding: float

    def total(self) -> float:
        return round(
            self.volatility
            + self.volume
            + self.momentum
            + self.breakout
            + self.open_interest
            + self.liquidity
            + self.funding,
            2,
        )

    def to_dict(self) -> Dict[str, float]:
        return asdict(self)


@dataclass
class ScoreResult:
    symbol: str
    direction: str
    long_score: float
    short_score: float
    selected: bool
    long_breakdown: ScoreBreakdown
    short_breakdown: ScoreBreakdown
    reasons: List[str]
    risk_flags: List[str]
    metrics: Dict[str, Any]

    def to_dict(self) -> Dict[str, Any]:
        return {
            "symbol": self.symbol,
            "direction": self.direction,
            "long_score": self.long_score,
            "short_score": self.short_score,
            "selected": self.selected,
            "long_breakdown": self.long_breakdown.to_dict(),
            "short_breakdown": self.short_breakdown.to_dict(),
            "reasons": self.reasons,
            "risk_flags": self.risk_flags,
            "metrics": self.metrics,
        }


@dataclass
class SymbolMarketData:
    symbol: str
    ticker_24h: Dict[str, Any]
    klines: List[List[Any]]
    orderbook: Dict[str, Any]
    funding_rate: Optional[float]
    open_interest_now: Optional[float]
    open_interest_hist: List[Dict[str, Any]]
    # 独立 1h K 线序列(方案A):用于 1h EMA21/55 趋势门 + 失效线进场标记。
    # 默认空 = 未提供(向后兼容);compute_metrics 缺它时 1h 指标返回 NaN(门 fail-closed)。
    klines_1h: List[List[Any]] = field(default_factory=list)
    # 独立 4h K 线序列:用于 trend_gate 的 *_4h 原子(灰度) + macd_*_4h 选边器。仅当 trend_gate 配置含
    # *_4h 项或选边器 mode endswith _4h 时才会被抓取;默认空 = 4h 指标 NaN(门 fail-closed),零额外 API 成本。
    klines_4h: List[List[Any]] = field(default_factory=list)
    # 独立日线 K 线序列(§2.7 中长线宽止损):用于 trend_gate 的 *_1d 原子。仅当 trend_gate 配置含
    # *_1d 项时才会被抓取;默认空 = 日线指标 NaN(门 fail-closed),零额外 API 成本。
    klines_1d: List[List[Any]] = field(default_factory=list)
