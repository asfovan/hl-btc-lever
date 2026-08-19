"""L-02:配置校验 + 生产锁。"""
import pytest

from bot.config import load_config, validate_config, PRODUCTION_LOCKED


def _cfg(target="none", **overrides):
    strategy = {
        "leverage": 2.0, "tp": 0.04, "sl": 0.03, "naked_stop": 0.05,
        "rebalance_seconds": 3600, "ema_interval": "1d", "ema_period": 21,
        "base_interval": "15m",
    }
    strategy.update(overrides)
    return {"strategy": strategy, "execution": {"execution_target": target}}


def test_valid_mainnet_config_passes():
    validate_config(_cfg("mainnet"))


def test_mainnet_rejects_unlocked_leverage():
    with pytest.raises(ValueError, match="production-locked"):
        validate_config(_cfg("mainnet", leverage=20.0))


def test_mainnet_rejects_every_locked_param_drift():
    for key, expected in PRODUCTION_LOCKED.items():
        bad = "4h" if isinstance(expected, str) else float(expected) * 3 + 1
        with pytest.raises(ValueError, match="production-locked"):
            validate_config(_cfg("mainnet", **{key: bad}))


def test_non_numeric_value_fails_closed_even_when_paused():
    # 解析失败必须抛错,绝不静默回默认值掩盖配置损坏(target=none 也一样)。
    with pytest.raises(ValueError, match="not numeric"):
        validate_config(_cfg("none", naked_stop="oops"))


def test_research_config_with_none_target_may_deviate():
    # 研究配置(none)允许偏离锁定值,只要类型合法。
    validate_config(_cfg("none", leverage=3.0))


def test_invalid_target_rejected():
    with pytest.raises(ValueError, match="execution_target"):
        validate_config(_cfg("prod"))


def test_load_config_applies_validation(tmp_path):
    p = tmp_path / "c.yaml"
    p.write_text(
        "strategy: {leverage: 9.9}\nexecution: {execution_target: mainnet}\n",
        encoding="utf-8",
    )
    with pytest.raises(ValueError, match="production-locked"):
        load_config(p)
