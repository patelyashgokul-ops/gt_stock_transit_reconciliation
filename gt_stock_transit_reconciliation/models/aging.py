"""Elapsed-time rules shared by refresh, filters, and future automation.

Inputs are UTC-naive Odoo datetimes or timezone-aware datetimes. No clock or
stock mutation is performed here. Bounds never imply FIFO consumption.
"""
from datetime import timezone


def utc(value):
    return value.astimezone(timezone.utc).replace(tzinfo=None) if value and value.tzinfo else value


def bucket(hours, uncertain=False):
    if hours is None or uncertain:
        return 'unknown'
    return next((name for limit, name in [(72, '0_3'), (192, '3_8'),
                (384, '8_16'), (744, '16_31')] if hours < limit), '31_plus')


def elapsed(start, end):
    return max((utc(end) - utc(start)).total_seconds() / 3600, 0)


def deadline_status(reference, deadlines, warning_hours, *, dispatched=True,
                    uncertain=False, completed=False, completion=None):
    if not dispatched:
        return 'not_dispatched'
    if not deadlines or any(not d for d in deadlines):
        return 'no_policy'
    earliest, latest = min(map(utc, deadlines)), max(map(utc, deadlines))
    reference = utc(completion or reference)
    if completed:
        if uncertain or not completion:
            return 'completion_uncertain'
        return 'completed_late' if reference > latest else 'completed_on_time'
    if reference > earliest:
        return 'possibly_overdue' if uncertain else 'overdue'
    if reference >= earliest - __import__('datetime').timedelta(hours=warning_hours):
        return 'approaching'
    return 'within'
