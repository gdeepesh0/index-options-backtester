from datetime import datetime
from zoneinfo import ZoneInfo

from backtest.indstocks_gen import candle_timestamp, epoch_ms, windows


def test_indstocks_epoch_conversion_uses_ist():
    value = datetime(2026, 12, 4, 9, 15, tzinfo=ZoneInfo("Asia/Kolkata"))
    assert candle_timestamp(epoch_ms(value) // 1000) == "2026-12-04 09:15:00"


def test_windows_are_six_days_and_cover_end():
    start = datetime(2026, 1, 1, tzinfo=ZoneInfo("Asia/Kolkata"))
    end = datetime(2026, 1, 15, tzinfo=ZoneInfo("Asia/Kolkata"))
    result = list(windows(start, end))
    assert result[0][0] == start
    assert result[-1][1] == end
    assert all((right - left).days <= 6 for left, right in result)
    assert all(result[i][1] == result[i + 1][0] for i in range(len(result) - 1))
