from datetime import datetime

import pytest

from services.delivery.orders import due_utc


def test_repeated_local_hour_and_gap():
    for offset, hour in (("-04:00", "05"), ("-05:00", "06")):
        assert due_utc(datetime.fromisoformat("2026-11-01T01:30" + offset), "America/New_York") == (
            f"2026-11-01T{hour}:30:00+00:00")
    for value in ("2026-03-08T02:30-05:00", "2026-03-08T02:30", "2026-12-01T12:00+08:00"):
        with pytest.raises(ValueError):
            due_utc(datetime.fromisoformat(value), "America/New_York")
