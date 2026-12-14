from typing import Literal

from fastapi import APIRouter, Request
from pydantic import BaseModel

Instrument = Literal["BTC-USDT-SWAP", "ETH-USDT-SWAP", "SOL-USDT-SWAP", "DOGE-USDT-SWAP", "ADA-USDT-SWAP", "XRP-USDT-SWAP"]
INSTRUMENTS = ("BTC-USDT-SWAP", "ETH-USDT-SWAP", "SOL-USDT-SWAP", "DOGE-USDT-SWAP", "ADA-USDT-SWAP", "XRP-USDT-SWAP")
router = APIRouter(prefix="/api/perpetual", tags=["永续合约"])


class MonitorOptions(BaseModel):
    mode: Literal["observe", "signals"] = "observe"
    strategy: Literal["all", "eth_compression_short", "btc_trend_reclaim", "dual_trend_engine", "macro_a1_aggressive", "macro_a1_steady", "auto_regime_router", "btc_squeeze_don14", "btc_daily_don20", "eth_wide_st_don14", "sol_daily_st30", "doge_don10_rsi", "ada_daily_sweep", "xrp_daily_bb"] = "all"


@router.get("/{instrument}")
async def monitor_status(instrument: Instrument, request: Request):
    return request.app.state.perpetual[instrument].view()


@router.post("/{instrument}/start")
async def start_monitor(instrument: Instrument, body: MonitorOptions, request: Request):
    monitor = request.app.state.perpetual[instrument]
    monitor.start(body.mode, body.strategy)
    return monitor.view()


@router.post("/{instrument}/stop")
async def stop_monitor(instrument: Instrument, request: Request):
    monitor = request.app.state.perpetual[instrument]
    await monitor.stop()
    return monitor.view()
