"""L-03:合并后的 K 线输出必须连续;服务端带洞的 fresh 不得喂给信号层/写回缓存。"""
import json

import pytest

from exchange.hl_info import HyperliquidInfoClient

M15 = 15 * 60 * 1000


def _row(open_ms, close=100.0):
    return [open_ms, close, close, close, close, 0]


def _client(tmp_path, fresh_rows, cached_rows=None, now_open_ms=None):
    c = HyperliquidInfoClient.__new__(HyperliquidInfoClient)
    c.base_url = "https://api.hyperliquid.xyz"
    if cached_rows is not None:
        path = c._kline_cache_path(str(tmp_path), "BTC", "15m")
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps({"klines": cached_rows}), encoding="utf-8")
    c.klines = lambda symbol, interval="15m", limit=240: list(fresh_rows)
    return c


def test_holey_fresh_raises_and_does_not_write_cache(tmp_path, monkeypatch):
    import time
    base = (int(time.time() * 1000) // M15) * M15
    fresh = [_row(base - 3 * M15), _row(base - M15), _row(base)]  # 缺 base-2*M15
    c = _client(tmp_path, fresh)
    with pytest.raises(RuntimeError, match="non-contiguous"):
        c.klines_cached("BTC", interval="15m", limit=3, cache_dir=str(tmp_path))
    assert not c._kline_cache_path(str(tmp_path), "BTC", "15m").exists()


def test_cache_healing_a_fresh_hole_is_allowed(tmp_path):
    """缓存能补上的洞不算洞:合并后连续即放行(这是 merge 的本职)。"""
    import time
    base = (int(time.time() * 1000) // M15) * M15
    cached = [_row(base - i * M15) for i in range(4, 0, -1)]  # 连续、末根落后 1 周期
    fresh = [_row(base - 2 * M15), _row(base)]                # fresh 缺 base-M15,但缓存有
    c = _client(tmp_path, fresh, cached_rows=cached)
    out = c.klines_cached("BTC", interval="15m", limit=3, cache_dir=str(tmp_path))
    assert [r[0] for r in out] == [base - 2 * M15, base - M15, base]


def test_unhealable_fresh_garbage_falls_back_to_warm_cache(tmp_path):
    """缓存补不上的脏行(错位时间戳)→ 回退暖缓存,不喂给信号层、不写缓存。"""
    import time
    base = (int(time.time() * 1000) // M15) * M15
    cached = [_row(base - i * M15) for i in range(4, 0, -1)]
    before = json.dumps({"klines": cached})
    fresh = [_row(base - M15 + 420_000), _row(base)]          # 7 分钟错位行,任何缓存都补不上
    c = _client(tmp_path, fresh, cached_rows=cached)
    out = c.klines_cached("BTC", interval="15m", limit=3, cache_dir=str(tmp_path))
    assert [r[0] for r in out] == [r[0] for r in cached[-3:]]  # 回退暖缓存
    # 缓存未被脏数据污染(仍是回退前内容)
    kept = json.loads(c._kline_cache_path(str(tmp_path), "BTC", "15m").read_text(encoding="utf-8"))
    assert [r[0] for r in kept["klines"]] == [r[0] for r in cached]


def test_contiguous_fresh_still_flows_through(tmp_path):
    import time
    base = (int(time.time() * 1000) // M15) * M15
    fresh = [_row(base - i * M15) for i in range(2, -1, -1)]
    c = _client(tmp_path, fresh)
    out = c.klines_cached("BTC", interval="15m", limit=3, cache_dir=str(tmp_path))
    assert [r[0] for r in out] == [base - 2 * M15, base - M15, base]
