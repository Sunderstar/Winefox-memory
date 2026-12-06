"""Read-only, on-demand clock data for trusted WineFox model tools.

Nothing is supplied at chat submission time; this module reads the host clock
only when the model calls the tool. The system clock must itself be accurate.
"""
from __future__ import annotations

from datetime import datetime, timezone, timedelta

try:
    from zoneinfo import ZoneInfo, ZoneInfoNotFoundError
except ImportError:  # pragma: no cover; Python >=3.9 expected
    ZoneInfo = None
    ZoneInfoNotFoundError = Exception


def current_time_payload() -> dict:
    utc = datetime.now(timezone.utc)
    # Mainland China currently observes UTC+08 year-round. Windows Python
    # installations without the IANA tzdata package can use this safe fallback.
    try:
        china = ZoneInfo('Asia/Shanghai') if ZoneInfo else timezone(timedelta(hours=8))
    except ZoneInfoNotFoundError:
        china = timezone(timedelta(hours=8))
    dt = utc.astimezone(china)
    weekdays = ('星期一','星期二','星期三','星期四','星期五','星期六','星期日')
    return {
        'source': 'winefox_host_system_clock',
        'observed_at_utc': utc.isoformat(timespec='seconds'),
        'time_zone': 'Asia/Shanghai',
        'current_time': dt.isoformat(timespec='seconds'),
        'date': dt.date().isoformat(),
        'weekday': weekdays[dt.weekday()],
        'time_24h': dt.strftime('%H:%M:%S'),
        'note': '读取工具实际执行时的电脑系统时钟；不是用户消息发送时间，也不是连续运行的实时钟。'
    }


def current_time_tool_schema() -> dict:
    return {
        'type': 'function',
        'function': {
            'name': 'winefox_get_current_time',
            'description': '按需读取此刻真实系统时间（北京时间 Asia/Shanghai，附 UTC 时间）。如需知道现在几点、今天日期、星期几，或精确判断现实时间，调用此工具；不必每轮调用。只读，无需参数。',
            'parameters': {'type':'object','properties':{},'additionalProperties':False},
        },
    }
