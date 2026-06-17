"""Hyperliquid 凭据:agent wallet 私钥 + 主钱包地址。

推荐做法(开发文档坑#7):在 HL 网页生成 API agent wallet,用 agent 私钥签名、
主钱包地址查账户——agent 私钥只能交易不能提币,泄露半径小。
"""
from __future__ import annotations

import re
from dataclasses import dataclass
from pathlib import Path
from typing import Dict

_HEX_PRIVKEY = re.compile(r"^0x[0-9a-fA-F]{64}$")
_HEX_ADDRESS = re.compile(r"^0x[0-9a-fA-F]{40}$")


@dataclass(frozen=True)
class HyperliquidCredentials:
    secret_key: str        # agent wallet 私钥(0x + 64 hex)
    account_address: str   # 主钱包地址(0x + 40 hex)
    # 注:API 端点(base_url)不在凭据里——它非敏感,是 config.yaml 的
    # hyperliquid.base_url(扫描层 + 下单层共用的单一来源)。


def load_env_file(path: str | Path) -> Dict[str, str]:
    p = Path(path)
    if not p.exists():
        raise FileNotFoundError(f"env file not found: {p}")
    data: Dict[str, str] = {}
    for raw in p.read_text(encoding="utf-8").splitlines():
        line = raw.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, value = line.split("=", 1)
        data[key.strip()] = value.strip().strip('"').strip("'")
    return data


def load_mainnet_credentials(path: str | Path = "configs/.env.mainnet") -> HyperliquidCredentials:
    """加载主网凭据。fail-closed:模板未填/格式不对一律抛错,绝不带病下单。"""
    env = load_env_file(path)
    secret_key = env.get("HL_SECRET_KEY", "")
    account_address = env.get("HL_ACCOUNT_ADDRESS", "")
    if not secret_key or secret_key.startswith("your_"):
        raise ValueError(
            f"HL_SECRET_KEY missing in {path}: 填 HL 网页生成的 API agent wallet 私钥"
            f"(不是主钱包私钥)"
        )
    if not _HEX_PRIVKEY.fullmatch(secret_key):
        raise ValueError(f"HL_SECRET_KEY 格式不对(应为 0x+64位hex): {path}")
    if not account_address or account_address.startswith("your_"):
        raise ValueError(f"HL_ACCOUNT_ADDRESS missing in {path}: 填主钱包地址(资金所在地址)")
    if not _HEX_ADDRESS.fullmatch(account_address):
        raise ValueError(f"HL_ACCOUNT_ADDRESS 格式不对(应为 0x+40位hex): {path}")
    return HyperliquidCredentials(
        secret_key=secret_key,
        account_address=account_address,
    )
