from datetime import datetime, time, timedelta
from zoneinfo import ZoneInfo


def due(user: dict, now: float) -> bool:
    anchor = max(user["last_sent"], user["schedule_after"])
    if not user["local_time"]:
        return now >= anchor + user["every_hours"] * 3600

    zone = ZoneInfo(user["timezone"])
    today = datetime.fromtimestamp(now, zone).date()
    wall_time = time.fromisoformat(user["local_time"])
    slot = datetime.combine(today, wall_time, zone).timestamp()
    if slot > now:
        slot = datetime.combine(today - timedelta(days=1), wall_time, zone).timestamp()
    return slot > anchor
