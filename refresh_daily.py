"""Check every watched board each morning: `python app.py refresh` at 07:00.

compose.prod.yml runs this in a container of its own, next to the app, from
the same image and on the same database. That keeps the schedule inside
jobber, with no cron on the server. The time zone is the image's
(TZ=Europe/Amsterdam).
"""
import subprocess
import sys
import time
from datetime import datetime, timedelta

HOUR = 7


def seconds_until_next_run() -> float:
    now = datetime.now()
    run = now.replace(hour=HOUR, minute=0, second=0, microsecond=0)
    if run <= now:
        run += timedelta(days=1)
    return (run - now).total_seconds()


if __name__ == "__main__":
    while True:
        wait = seconds_until_next_run()
        print(f"next refresh in {wait / 3600:.1f} h", flush=True)
        time.sleep(wait)
        # A failed check is logged and tried again the next morning.
        subprocess.run([sys.executable, "app.py", "refresh"], check=False)
