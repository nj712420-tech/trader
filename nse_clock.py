#!/usr/bin/env python3
"""
NSE Market Clock — IST timezone
NSE hours: 09:15 to 15:30 IST, Monday-Friday
NSE 2026 holidays included
"""
import datetime
import sys
import zoneinfo

IST = zoneinfo.ZoneInfo("Asia/Kolkata")

NSE_HOLIDAYS_2026 = {
    datetime.date(2026, 1, 26),   # Republic Day
    datetime.date(2026, 3, 25),   # Holi
    datetime.date(2026, 4, 2),    # Ram Navami
    datetime.date(2026, 4, 10),   # Good Friday
    datetime.date(2026, 4, 14),   # Dr. Ambedkar Jayanti
    datetime.date(2026, 5, 1),    # Maharashtra Day
    datetime.date(2026, 8, 15),   # Independence Day
    datetime.date(2026, 10, 2),   # Gandhi Jayanti
    datetime.date(2026, 10, 22),  # Diwali (Laxmi Pujan)
    datetime.date(2026, 11, 5),   # Diwali Balipratipada
    datetime.date(2026, 12, 25),  # Christmas
}

MARKET_OPEN  = datetime.time(9, 15)
MARKET_CLOSE = datetime.time(15, 30)

def check():
    now = datetime.datetime.now(IST)
    today = now.date()
    t = now.time()

    if today.weekday() >= 5:
        print(f"NSE CLOSED — {now.strftime('%A %d %b %Y %H:%M IST')} (Weekend)")
        return 1

    if today in NSE_HOLIDAYS_2026:
        print(f"NSE CLOSED — {now.strftime('%A %d %b %Y %H:%M IST')} (Market Holiday)")
        return 1

    if t < MARKET_OPEN:
        opens_at = datetime.datetime.combine(today, MARKET_OPEN, tzinfo=IST)
        mins = int((opens_at - now).total_seconds() / 60)
        print(f"NSE CLOSED — {now.strftime('%H:%M IST')} — Opens in {mins} min at 09:15 IST")
        return 1

    if t >= MARKET_CLOSE:
        print(f"NSE CLOSED — {now.strftime('%H:%M IST')} — Market closed at 15:30 IST")
        return 1

    mins_left = int((datetime.datetime.combine(today, MARKET_CLOSE, tzinfo=IST) - now).total_seconds() / 60)
    print(f"NSE OPEN  — {now.strftime('%H:%M IST')} — Closes in {mins_left} min at 15:30 IST")
    return 0

if __name__ == "__main__":
    sys.exit(check())
