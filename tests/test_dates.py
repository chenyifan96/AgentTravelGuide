"""“今天”必须按北京时间算（阶段 4 部署前置：容器时区可能是 UTC）。"""

from __future__ import annotations

import datetime as dt
from unittest import mock

from travel_guard.rules import dates as rdates


def test_today_is_beijing_date_even_in_utc_process():
    """进程时区无关：rdates.today() 永远按 UTC+8 取日期。"""
    utc_instant = dt.datetime(2027, 1, 1, 17, 30, tzinfo=dt.timezone.utc)

    class _FixedDatetime(dt.datetime):
        @classmethod
        def now(cls, tz=None):                     # noqa: N805
            return utc_instant.astimezone(tz) if tz else utc_instant

    with mock.patch.object(rdates.dt, "datetime", _FixedDatetime):
        assert rdates.today() == dt.date(2027, 1, 2)   # 北京 1 月 2 日 01:30


def test_today_matches_manual_beijing_conversion():
    """和手工换算互相印证：UTC 现在 + 8 小时的日期，就是 rdates.today()。"""
    utc_now = dt.datetime.now(dt.timezone.utc)
    beijing_date = (utc_now + dt.timedelta(hours=8)).date()
    assert rdates.today() == beijing_date


def test_naive_today_can_differ_from_beijing():
    """证明必要性：UTC 容器里 date.today() 在北京时间 0 点到 8 点之间会落后一天。"""
    # 北京时间 2027-01-02 07:00 == UTC 2027-01-01 23:00
    utc_instant = dt.datetime(2027, 1, 1, 23, 0, tzinfo=dt.timezone.utc)
    naive_date = utc_instant.date()                    # UTC 容器里 date.today() 会给这个
    beijing_date = (utc_instant + dt.timedelta(hours=8)).date()
    assert naive_date == dt.date(2027, 1, 1)
    assert beijing_date == dt.date(2027, 1, 2)
    assert naive_date != beijing_date
