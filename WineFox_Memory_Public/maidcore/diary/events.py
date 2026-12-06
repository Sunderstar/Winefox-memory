"""Read-only daily source coverage; never claims selected Episodes are all events."""
from __future__ import annotations

from collections import Counter
from datetime import datetime, timezone, timedelta
import json
import sqlite3
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError


def timezone_for(name='Asia/Shanghai'):
    if name=='Asia/Shanghai':
        try:return ZoneInfo(name)
        except ZoneInfoNotFoundError:return timezone(timedelta(hours=8),'Asia/Shanghai')
    return ZoneInfo(name)


def instant(value):
    if not isinstance(value,str):return None
    try:
        d=datetime.fromisoformat(value.replace('Z','+00:00'))
        return d.astimezone(timezone.utc) if d.tzinfo is not None else None
    except (ValueError,OverflowError):return None


