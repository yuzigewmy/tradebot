import pytest

from spot_agent.market import build_frame, demo_market


def test_closed_candles_and_gap_are_explicit():
    rows = [[t, 10, 12, 9, 11, 5] for t in [0, 3600000, 10800000, 14400000]]
    frame = build_frame(rows, "demo", "BTC/USDT", "1h", "synthetic", 14401000)
    assert [r[0] for r in frame.rows] == [0, 3600000, 10800000]
    assert frame.quality["gap_count"] == 1
    assert frame.quality["contiguous_count"] == 1
    assert frame.quality["excluded_open"] == 1


def test_ohlcv_invalid_range_is_rejected_at_data_boundary():
    with pytest.raises(ValueError, match="OHLC"):
        build_frame([[0, 10, 9, 8, 11, 1]], "okx", "BTC/USDT", "1h", "live", 7200000)


def test_demo_uses_same_underlying_hourly_market():
    frames = demo_market("BTC/USDT", 1794960000000)
    hourly = {r[0]: r for r in frames["1h"].rows}
    four = frames["4h"].rows[-1]
    members = [hourly[four[0] + i * 3600000] for i in range(4)]
    assert four[1] == members[0][1]
    assert four[4] == members[-1][4]
    assert four[2] == max(r[2] for r in members)
    assert four[5] == pytest.approx(sum(r[5] for r in members))


def test_demo_sol_differs_from_eth_and_history_includes_sol_with_safe_dump(tmp_path):
    import asyncio
    from concurrent.futures import ThreadPoolExecutor
    from spot_agent.perpetual_history import OkxHistory, dump, load

    eth = demo_market("ETH/USDT", 1794960000000)["1h"].rows[-1][4]
    sol = demo_market("SOL/USDT", 1794960000000)["1h"].rows[-1][4]
    assert sol != eth and 20 < sol < 800

    seen = {}

    async def fake_get(endpoint, **params):
        seen.update(params)
        return []

    hist = OkxHistory(None, tmp_path)
    hist.get = fake_get
    assert asyncio.run(hist.archives("1", 0, 1000, "monthly")) == []
    assert "SOL-USDT" in seen["instFamilyList"]

    target = tmp_path / "shared.json"
    with ThreadPoolExecutor(max_workers=4) as pool:
        futs = [pool.submit(dump, target, {"v": i}) for i in range(12)]
        for f in futs:
            f.result()
    assert load(target)["v"] in range(12)
