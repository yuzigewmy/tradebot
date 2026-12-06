import asyncio

import aiohttp
import pytest

from spot_agent.perpetual_history import MINUTE, SECOND
from spot_agent.perpetual_monitor import PerpetualMonitor, SignalJournal
from spot_agent.perpetual_outcomes import SignalOutcomes


def signal(**changes):
    return {
        "id": "BTC-USDT-SWAP:0:test", "instrument": "BTC-USDT-SWAP", "side": "short",
        "closed_at": 0, "published_at": 10_120, "expires_at": MINUTE, "exit_at": MINUTE,
        "stop_loss": 105, "take_profit": 90,
    } | changes


class Tape:
    def __init__(self, trades):
        self.trades = trades
        self.calls = []

    async def candles(self, endpoint, instrument, step, start, end, *, sparse=False):
        self.calls.append((endpoint, instrument, step, start, end, sparse))
        rows = []
        for at in range(start, end, step):
            prices = [price for ts, _, price in self.trades if at <= ts < at + step]
            if prices:
                rows.append([at, prices[0], max(prices), min(prices), prices[-1], len(prices)])
            elif not sparse:
                rows.append([at, 100, 100, 100, 100, 0])
        return rows

    async def trade_ticks(self, instrument, at):
        return [trade for trade in self.trades if at <= trade[0] < at + SECOND]


@pytest.mark.parametrize("trades,expected", [
    ([(10_999, 1, 89), (11_200, 2, 106), (11_200, 3, 89)], ("stop_loss", 11_200, 106)),
    ([(11_200, 1, 89), (11_200, 2, 106)], ("take_profit", 11_200, 89)),
    ([(11_450, 1, 101), (61_200, 2, 101), (62_200, 3, 89)], ("time_limit", 61_200, 101)),
])
def test_signal_replays_first_eligible_exit_and_survives_restart(tmp_path, trades, expected):
    journal = SignalJournal(tmp_path / "signals.jsonl")
    record = signal()
    journal.append(record)
    tracker = SignalOutcomes(Tape(trades), journal)
    asyncio.run(tracker.update(record, 2 * MINUTE))

    restored = SignalJournal(journal.path)
    outcome = restored.outcomes[record["id"]]
    assert (outcome["status"], outcome["at"], outcome["price"]) == expected
    monitor = PerpetualMonitor(record["instrument"], None, None, restored)
    assert monitor.view()["signals"] == [record | {"outcome": outcome}]
    assert restored.for_instrument(record["instrument"]) == [record]


def test_signal_outcome_waits_on_missing_ticks_and_can_backfill(tmp_path):
    journal = SignalJournal(tmp_path / "signals.jsonl")
    record = signal()
    journal.append(record)
    tape = Tape([(15_000, 1, 89)])
    tracker = SignalOutcomes(tape, journal)

    class MissingTicks(Tape):
        async def trade_ticks(self, instrument, at):
            raise aiohttp.ClientConnectionError()

    tracker.history = MissingTicks(tape.trades)
    asyncio.run(tracker.update(record, MINUTE))
    assert journal.outcomes[record["id"]] == {"status": "unverified"}

    tracker.history = tape
    asyncio.run(tracker.update(record, MINUTE))
    assert journal.outcomes[record["id"]]["status"] == "take_profit"


def test_signal_cannot_enter_on_rounded_expiry_boundary(tmp_path):
    journal = SignalJournal(tmp_path / "signals.jsonl")
    record = signal(published_at=MINUTE - 1)
    journal.append(record)
    tracker = SignalOutcomes(Tape([(MINUTE, 1, 89)]), journal)
    asyncio.run(tracker.update(record, 2 * MINUTE))
    assert journal.outcomes[record["id"]] == {"status": "entry_expired"}


def test_signal_outcomes_requests_sparse_second_candles(tmp_path):
    journal = SignalJournal(tmp_path / "signals.jsonl")
    record = signal()
    journal.append(record)
    tape = Tape([(15_200, 1, 89)])
    tracker = SignalOutcomes(tape, journal)
    asyncio.run(tracker.update(record, MINUTE))
    assert journal.outcomes[record["id"]]["status"] == "take_profit"
    assert [(step, sparse) for _, _, step, _, _, sparse in tape.calls] == [(MINUTE, False), (SECOND, True)]


def test_okx_history_archives_includes_sol_by_default_and_allows_override(tmp_path):
    from spot_agent.perpetual_history import OkxHistory

    captured = []
    history = OkxHistory(None, tmp_path / "cache")

    async def fake_get(endpoint, **params):
        captured.append((endpoint, params))
        return [{"details": [{"groupDetails": [{"filename": "SOL-USDT-SWAP.zip"}]}]}]

    history.get = fake_get
    files = asyncio.run(history.archives(2, 1000, 2000, "monthly"))
    assert files == [{"filename": "SOL-USDT-SWAP.zip"}]
    assert captured[0][1]["instFamilyList"] == "BTC-USDT,ETH-USDT,SOL-USDT"

    asyncio.run(history.archives(2, 1000, 2000, "monthly", "SOL-USDT"))
    assert captured[1][1]["instFamilyList"] == "SOL-USDT"


def test_live_paper_uses_sparse_mark_candles_and_propagates_inner_timeout(tmp_path, monkeypatch):
    from decimal import Decimal

    from spot_agent.perpetual_history import MARK, TRADE
    from spot_agent.perpetual_market import InstrumentRules
    from spot_agent.perpetual_paper_live import LivePaper
    import spot_agent.perpetual_paper_live as paper_live

    seen = []

    class StubHistory:
        async def candles(self, endpoint, inst, step, start, end, *, sparse=False):
            seen.append((endpoint, step, sparse))
            return []

    rules = {"BTC-USDT-SWAP": InstrumentRules(*map(Decimal, ("0.1", "0.01", "0.01", "0.01", "1000", "0.004", "100")))}
    paper = LivePaper(StubHistory(), rules, tmp_path)
    assert asyncio.run(paper._bar(TRADE, "BTC-USDT-SWAP", 2 * SECOND)) is None
    assert asyncio.run(paper._bar(MARK, "BTC-USDT-SWAP", 2 * SECOND)) is None
    assert seen == [(TRADE, SECOND, True), (MARK, SECOND, True)]

    class DummyMonitor:
        def __init__(self, *_, **__):
            pass

        def start(self, *_):
            pass

        async def stop(self):
            pass

    async def fake_rules(*_):
        return rules["BTC-USDT-SWAP"]

    monkeypatch.setattr(paper_live, "INSTRUMENTS", ("BTC-USDT-SWAP",))
    monkeypatch.setattr(paper_live, "instrument_rules", fake_rules)
    monkeypatch.setattr(paper_live, "PerpetualMonitor", DummyMonitor)

    async def inner_timeout(self):
        raise TimeoutError("inner http/funding timeout")

    monkeypatch.setattr(LivePaper, "run", inner_timeout)
    with pytest.raises(TimeoutError, match="inner http/funding timeout"):
        asyncio.run(paper_live.run(tmp_path / "run-inner", duration=10, profile="v2"))

    async def wait_forever(self):
        await asyncio.sleep(60)

    monkeypatch.setattr(LivePaper, "run", wait_forever)
    asyncio.run(paper_live.run(tmp_path / "run-outer", duration=0.02, profile="v2"))
    assert (tmp_path / "run-outer" / "session-end.jsonl").exists()
