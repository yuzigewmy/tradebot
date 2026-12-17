"""One-way Bark notifications for newly published entry signals."""

from datetime import datetime
import logging

import httpx
from pydantic import BaseModel, ValidationError

from .wechat_research import BEIJING, SIDES, STRATEGIES

log = logging.getLogger(__name__)


class BarkReply(BaseModel):
    code: int


async def push_signal(client, device_key, signal):
    asset = signal["instrument"].split("-")[0]
    mode = {"live": "实盘", "demo": "Demo", "quotes": "行情", "off": "待机"}[signal["execution_mode"]]
    deadline = datetime.fromtimestamp(signal["expires_at"] / 1000, BEIJING)
    title = f"Tradebot · {asset} {SIDES[signal['side']]} · {mode}开仓信号"
    body = (f"参考价 {signal['entry']} USDT · 尚未确认成交\n"
            f"止盈 {signal['take_profit']} · 止损 {signal['stop_loss']} USDT\n"
            f"有效至 {deadline:%m-%d %H:%M:%S}（北京时间）\n"
            f"{STRATEGIES[signal['strategy']]}")
    if "risk_percent" in signal:
        body += f" · 计划风险上限 {signal['risk_percent']:g}% · {signal['leverage']}×"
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
