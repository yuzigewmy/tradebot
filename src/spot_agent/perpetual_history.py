"""Shared timestamp constants and atomic JSON persistence helpers."""

from datetime import datetime, timezone
import json

SECOND = 1000
MINUTE = 60 * SECOND
DAY = 1440 * MINUTE
PAGE = 300
TRADE = "market/history-candles"
MARK = "market/history-mark-price-candles"


def utc(ts):
    return datetime.fromtimestamp(ts / SECOND, timezone.utc).isoformat(timespec="milliseconds")


def dump(path, value):
    temp = path.with_suffix(path.suffix + ".tmp")
    temp.write_text(json.dumps(value, ensure_ascii=False, allow_nan=False), encoding="utf-8")
    temp.replace(path)


def load(path):
    return json.loads(path.read_text(encoding="utf-8"))
