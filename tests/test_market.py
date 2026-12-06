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
        build_frame([[0, 10, 9, 8, 11, 1]], "binance", "BTC/USDT", "1h", "live", 7200000)


def test_demo_uses_same_underlying_hourly_market():
    frames = demo_market("BTC/USDT", 1794960000000)
    hourly = {r[0]: r for r in frames["1h"].rows}
    four = frames["4h"].rows[-1]
    members = [hourly[four[0] + i * 3600000] for i in range(4)]
    assert four[1] == members[0][1]
    assert four[4] == members[-1][4]
    assert four[2] == max(r[2] for r in members)
    assert four[5] == pytest.approx(sum(r[5] for r in members))


def test_demo_market_profiles_are_distinct_for_btc_eth_and_sol():
    as_of = 1794960000000
    btc = demo_market("BTC/USDT", as_of)
    eth = demo_market("ETH/USDT", as_of)
    sol = demo_market("SOL/USDT", as_of)
    assert sol["1h"].rows == demo_market("SOL/USDT", as_of)["1h"].rows
    assert sol["1h"].rows != eth["1h"].rows
    assert sol["1h"].rows != btc["1h"].rows
    assert 100 < sol["1d"].rows[0][1] < 200
    assert 2000 < eth["1d"].rows[0][1] < 4000
    assert 50000 < btc["1d"].rows[0][1] < 80000
    assert sum(r[5] for r in btc["1h"].rows) < sum(r[5] for r in eth["1h"].rows) < sum(r[5] for r in sol["1h"].rows)
