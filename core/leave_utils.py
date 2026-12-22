from decimal import Decimal

from core.models import LeaveType, LeaveBalance, EmployeeProfile
from core.utils import get_leave_balance


def carry_forward_for_company(company, from_year, to_year, dry_run=False):
    """
    Create LeaveBalance rows for `to_year` based on `from_year` closing.

    Idempotent — skips rows that already exist for (employee, leave_type, to_year).
    Excludes terminated employees.

    Returns dict(created, skipped, carried, expired).
    """
    created = skipped = carried = expired = 0

    employees = EmployeeProfile.objects.filter(
        company=company,
        terminated_at__isnull=True,
    )

    leave_types = LeaveType.objects.filter(company=company, is_active=True)

    for emp in employees:
        for lt in leave_types:
            # ── Skip unlimited leave types (LWP etc.) — no balance to carry ──
            if getattr(lt, 'is_unlimited', False):
                skipped += 1
                continue

            # ── Idempotency ──
            if LeaveBalance.objects.filter(
                employee=emp, leave_type=lt, year=to_year,
            ).exists():
                skipped += 1
                continue

            # ── Closing balance for from_year ──
            bal = get_leave_balance(emp.user, lt, year=from_year)
            closing = bal['available']

            # ── Guard: if available is None (shouldn't happen after above skip) ──
            if closing is None:
                skipped += 1
                continue

            # ── Decide how much carries ──
            if lt.carry_forward and closing > 0:
                carry = closing
                if lt.max_carry_forward:
                    carry = min(carry, Decimal(str(lt.max_carry_forward)))
                carried += 1
            else:
                carry = Decimal('0')
                if closing > 0:
                    expired += 1

            if not dry_run:
                LeaveBalance.objects.create(
                    employee=emp, leave_type=lt, year=to_year,
                    carried_forward_in=carry,
                )
            created += 1

    return dict(created=created, skipped=skipped, carried=carried, expired=expired)
