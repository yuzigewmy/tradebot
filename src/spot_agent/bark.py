"""One-way Bark notifications for newly published entry signals."""

import logging

import httpx
from pydantic import BaseModel, ValidationError

from .wechat_research import STRATEGIES, signal_prices, signal_time, signal_title

log = logging.getLogger(__name__)


class BarkReply(BaseModel):
    code: int


async def push_signal(client, device_key, signal):
    asset = signal["instrument"].split("-")[0]
    title = signal_title(signal)
    body = (f"{signal_prices(signal)}\n\n尚未确认成交\n"
            f"入场有效至　{signal_time(signal['expires_at'])}（北京时间）\n"
            f"开仓策略　{STRATEGIES[signal['strategy']]}")
    if "risk_percent" in signal:
        body += f"\n风险上限　{signal['risk_percent']:g}% · 逐仓 {signal['leverage']}×"
    try:
        response = await client.post("https://api.day.app/push", json={
            "device_key": device_key, "title": title, "body": body, "group": "Tradebot", "level": "timeSensitive",
        })
        response.raise_for_status()
        reply = BarkReply.model_validate_json(response.content)
    except (httpx.HTTPError, ValidationError) as error:
        log.warning("Bark 开仓信号发送失败（%s，%s）", asset, type(error).__name__)
        return
    if reply.code != 200:
        log.warning("Bark 拒收开仓信号（%s，返回码 %s）", asset, reply.code)
