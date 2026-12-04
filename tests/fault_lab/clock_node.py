"""Launch one test node with a locally injectable wall clock."""

import sys
from datetime import datetime, timedelta
from pathlib import Path

from uvicorn.main import main

from app import database

marker = Path(sys.argv.pop(1))


class TestClock(datetime):
    @classmethod
    def now(cls, tz=None):
        actual = datetime.now(tz)
        return actual - timedelta(seconds=60) if marker.exists() else actual


database.datetime = TestClock
main()
