"""Transactional, persistent reservations for monthly VK API request quota."""
from datetime import date, datetime, timezone
import re

from sqlalchemy import select, text

from .models import VkApiBudget, VkApiCall


_RESERVATION_LOCK_KEY = 0x564B425544474554
_METHOD = re.compile(r'[a-z][a-zA-Z0-9.]{0,79}\Z')


class VKApiBudgetExceeded(RuntimeError):
    """The configured VK API monthly allowance is exhausted."""

    status = 'budget_exhausted'

    def __init__(self):
        super().__init__('VK API monthly budget exhausted')


def _utc_month() -> date:
    now = datetime.now(timezone.utc)
    return date(now.year, now.month, 1)


def reserve_vk_api_call(db, settings, method: str, run_id: int | None = None) -> None:
    """Commit one quota reservation before an external request is attempted.

    The transaction advisory lock serializes the read/check/increment sequence
    across service processes. Once this returns, the request counts even if the
    process or network fails before a response arrives.
    """
    if not isinstance(method, str) or not _METHOD.fullmatch(method):
        raise ValueError('invalid VK API method')
    limit = settings.vk_api_budget_monthly
    if type(limit) is not int or limit <= 0:
        raise ValueError('VK API monthly budget must be positive')
    period = _utc_month()
    with db.session() as session:
        session.execute(text('SELECT pg_advisory_xact_lock(:key)'), {'key': _RESERVATION_LOCK_KEY})
        budget = session.scalar(select(VkApiBudget).where(
            VkApiBudget.period_start == period).with_for_update())
        if budget is None:
            budget = VkApiBudget(period_start=period, reserved_calls=0)
            session.add(budget)
            session.flush()
        if budget.reserved_calls >= limit:
            raise VKApiBudgetExceeded()
        budget.reserved_calls += 1
        session.add(VkApiCall(period_start=period, method=method, run_id=run_id))


def budget_usage(db, period: date | None = None) -> int:
    """Return reserved attempts for a UTC calendar month (current by default)."""
    period = period or _utc_month()
    period = date(period.year, period.month, 1)
    with db.session() as session:
        value = session.scalar(select(VkApiBudget.reserved_calls).where(
            VkApiBudget.period_start == period))
        return int(value or 0)
