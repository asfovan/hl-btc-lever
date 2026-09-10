"""配置加载(YAML)。策略段 + 机器级 hyperliquid 段 + 执行段。

策略段(strategy:)是回测锁定参数的镜像——真值以 config.yaml 为准,本仓禁止直接调参,
改参须回 binance-backtest 走回测三段。
"""
from __future__ import annotations

from pathlib import Path
import math
from typing import Any, Dict

import yaml

DEFAULT_CONFIG_PATH = "configs/config.yaml"


# 回测锁定参数(binance-backtest 敲定;镜像 configs/config.yaml 策略段注释)。
# mainnet 时逐项硬断言 —— AGENTS「禁止本仓直接调参」的代码化(L-02 修复)。
PRODUCTION_LOCKED: Dict[str, Any] = {
    "leverage": 2.0,
    "tp": 0.04,
    "sl": 0.03,
    "naked_stop": 0.05,
    "rebalance_seconds": 3600,
    "ema_interval": "1d",
    "ema_period": 21,
    "base_interval": "15m",
}

# 任何 target 下都必须能严格解析的数值键(解析失败=配置损坏,fail-closed 抛错,
# 绝不静默回默认值掩盖问题 —— L-02 修复)。
_NUMERIC_KEYS = (
    "leverage", "tp", "sl", "naked_stop", "rebalance_seconds",
    "rebalance_band", "rebalance_min_change_usd", "ema_period",
    "mmr", "liq_warn_distance_pct", "klines_base_limit",
    "klines_ema_limit", "dust_notional_usd",
)


def validate_config(cfg: Dict[str, Any]) -> Dict[str, Any]:
    """配置校验:数值键严格可解析;mainnet 时锁定参数逐项硬断言。"""
    if not isinstance(cfg, dict):
        raise ValueError('config must be a mapping')
    strategy = cfg.get("strategy", {}) or {}
    execution = cfg.get("execution", {}) or {}
    if not isinstance(strategy, dict) or not isinstance(execution, dict):
        raise ValueError('strategy/execution must be mappings')
    target = str(execution.get("execution_target", "none")).lower()
    if target not in ("none", "mainnet"):
        raise ValueError(f"invalid execution.execution_target={target!r}")

    for key in _NUMERIC_KEYS:
        if key not in strategy:
            continue
        try:
            value = float(strategy[key])
        except (TypeError, ValueError):
            raise ValueError(
                f"strategy.{key}={strategy[key]!r} is not numeric (config corrupted; fail-closed)"
            ) from None
        if isinstance(strategy[key], bool) or not math.isfinite(value):
            raise ValueError(f'strategy.{key} must be finite numeric')

    if target == "mainnet":
        for key, expected in PRODUCTION_LOCKED.items():
            actual = strategy.get(key)
            if isinstance(expected, (int, float)):
                ok = actual is not None and abs(float(actual) - float(expected)) < 1e-12
            else:
                ok = str(actual) == str(expected)
            if not ok:
                raise ValueError(
                    f"strategy.{key} is production-locked to {expected!r}, got {actual!r}; "
                    f"改参须回 binance-backtest 走回测三段"
                )
    integers = {'rebalance_seconds', 'ema_period', 'klines_base_limit', 'klines_ema_limit'}
    fractions = {'tp', 'sl', 'naked_stop', 'mmr', 'liq_warn_distance_pct'}
    nonnegative = {'rebalance_band', 'rebalance_min_change_usd', 'dust_notional_usd'}
    for key in _NUMERIC_KEYS:
        if key not in strategy:
            continue
        value = float(strategy[key])
        if key in integers and (not value.is_integer() or value <= 0):
            raise ValueError(f'strategy.{key} must be a positive integer')
        if key in fractions and not 0 < value < 1:
            raise ValueError(f'strategy.{key} must be between 0 and 1')
        if key in nonnegative and value < 0:
            raise ValueError(f'strategy.{key} must be nonnegative')
        if key == 'leverage' and value <= 0:
            raise ValueError('strategy.leverage must be positive')
    if strategy.get('cold_start', 'ema_conditional') not in ('ema_conditional', 'always_levered', 'flat', 'none'):
        raise ValueError('invalid strategy.cold_start')
    return cfg


def load_config(path: str | Path = DEFAULT_CONFIG_PATH) -> Dict[str, Any]:
    p = Path(path)
    if not p.exists():
        raise FileNotFoundError(f"config not found: {p}")
    with p.open(encoding="utf-8") as f:
        cfg = yaml.safe_load(f) or {}
    return validate_config(cfg)
