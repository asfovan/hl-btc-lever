"""配置加载(YAML)。策略段 + 机器级 hyperliquid 段 + 执行段。

策略段(strategy:)是回测锁定参数的镜像——真值以 config.yaml 为准,本仓禁止直接调参,
改参须回 binance-backtest 走回测三段。
"""
from __future__ import annotations

from pathlib import Path
from typing import Any, Dict

import yaml

DEFAULT_CONFIG_PATH = "configs/config.yaml"


def load_config(path: str | Path = DEFAULT_CONFIG_PATH) -> Dict[str, Any]:
    p = Path(path)
    if not p.exists():
        raise FileNotFoundError(f"config not found: {p}")
    with p.open(encoding="utf-8") as f:
        cfg = yaml.safe_load(f) or {}
    return cfg
