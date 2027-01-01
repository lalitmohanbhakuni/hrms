from django.shortcuts import render, redirect, get_object_or_404
from django.urls import reverse
from django.contrib.auth import authenticate, login, logout
from django.contrib.auth.decorators import login_required, user_passes_test
from django.contrib.auth.models import User, Group
from django.contrib import messages
from django.utils import timezone
from django.http import HttpResponse, JsonResponse, FileResponse
from django.db import transaction
from django.db.models import Q, Sum, Count
from django.views.decorators.http import require_http_methods
from datetime import date, timedelta, datetime
from decimal import Decimal
from calendar import monthrange
from io import BytesIO
from django.conf import settings
from math import radians, sin, cos, sqrt, atan2
import csv
from django.contrib.auth.password_validation import validate_password
from django.core.exceptions import ValidationError

from django.contrib.auth import update_session_auth_hash
from django.contrib.auth.forms import PasswordChangeForm
from django.contrib.auth.models import User

from .models import EmployeeProfile, FaceCredential, FaceRegistrationConsent, KioskAttendanceLog, KioskDevice, Holiday

from reportlab.lib.pagesizes import A4
from reportlab.platypus import SimpleDocTemplate, Paragraph, Spacer, Table, TableStyle, PageBreak
from reportlab.lib import colors
from reportlab.lib.styles import getSampleStyleSheet, ParagraphStyle
from reportlab.lib.units import inch, cm

from django_ratelimit.decorators import ratelimit
from django.views.decorators.csrf import csrf_exempt
from core.utils import get_shift_end_dt



import struct
import math
import ipaddress
from datetime import timedelta


from .models import (
    Attendance, LeaveType, Holiday, LeaveRequest, Notification,
    RegularizationRequest, EmployeeProfile, Shift, Company,
    OfficeLocation, EmployeeSalary, Payroll,
    PasswordResetRequest,
    # ⬇️ NEW — Device Verification models
    EmployeeDevice, AttendanceDevicePolicy,
)
from .forms import (
    EmployeeForm,
    ForgotPasswordForm,
    SetNewPasswordForm,
)
from .decorators import (
    admin_or_hr_required, hr_admin_required,
    company_required, payroll_required,
    # ⬇️ NEW — Role-based access decorator
    role_required,
)


from .utils import (
    get_approver, get_hr_admin, can_approve_request,
    get_company_filtered, get_user_company, is_weekend_for_shift,
    get_elapsed_working_days,
)






def haversine(lat1, lon1, lat2, lon2):
    R = 6371000
    lat1, lon1, lat2, lon2 = map(radians, [lat1, lon1, lat2, lon2])
    dlat = lat2 - lat1
    dlon = lon2 - lon1
    a = sin(dlat/2)**2 + cos(lat1) * cos(lat2) * sin(dlon/2)**2
    c = 2 * atan2(sqrt(a), sqrt(1-a))
    return R * c


def create_notification(user, message, notification_type='info', related_object=None):
    Notification.objects.create(
        user=user,
        message=message,
        notification_type=notification_type,
        related_object_id=related_object.id if related_object else None,
        related_object_type=related_object._meta.model_name if related_object else None,
    )


def notify_admins(message, notification_type='info', related_object=None):
    for admin in User.objects.filter(is_superuser=True):
        create_notification(admin, message, notification_type, related_object)


@ratelimit(key='ip', rate='5/m', method='POST', block=True)
@ratelimit(key='post:username', rate='5/m', method='POST', block=True)
def login_view(request):
    if request.method == 'POST':
        if getattr(request, 'limited', False):
            messages.error(request, 'Too many login attempts. Please try again after 1 minute.')
            return render(request, 'login.html')

        login_input = request.POST.get('username', '').strip()
        password    = request.POST.get('password', '')

        if not login_input or not password:
            messages.error(request, 'Please enter both username and password.')
            return render(request, 'login.html')

        user = None

        # 1) Username
        user = authenticate(request, username=login_input, password=password)

        # 2) Employee ID (case-insensitive, unique)
        if user is None:
            from .models import EmployeeProfile
            matches = EmployeeProfile.objects.filter(employee_id__iexact=login_input)
            if matches.count() == 1:
                profile = matches.first()
                if profile.user.is_active:
                    user = authenticate(
                        request,
                        username=profile.user.username,
                        password=password,
                    )

        # 3) Email (unique)
        if user is None:
            from django.contrib.auth.models import User
            matches = User.objects.filter(email__iexact=login_input, is_active=True)
            if matches.count() == 1:
                u = matches.first()
                user = authenticate(request, username=u.username, password=password)

        if user is not None:
            if not user.is_active:
                messages.error(request, 'Your account is inactive. Contact your HR admin.')
                return render(request, 'login.html')
            login(request, user)
            
            # Remember me — 30 days vs 8 hours
            if request.POST.get('remember_me'):
                request.session.set_expiry(60 * 60 * 24 * 30)  # 30 days
            else:
                request.session.set_expiry(60 * 60 * 8)  # 8 hours
                
            return redirect('dashboard')
        else:
            messages.error(request, 'Invalid credentials. Please try again.')

    return render(request, 'login.html')


# ✅ ADD THIS RIGHT HERE
def logout_view(request):
    logout(request)
    return redirect('login')




# ---------- Dashboard ----------

@login_required
def dashboard(request):
    from .utils import get_company_filtered, get_user_company
    
    user = request.user
    today = date.today()
    current_company = get_user_company(request)

    month_str = request.GET.get('month', '')
    year_str = request.GET.get('year', '')
    admin_month_str = request.GET.get('admin_month', '')
    admin_year_str = request.GET.get('admin_year', '')

    month = int(month_str) if month_str and month_str.isdigit() else today.month
    year = int(year_str) if year_str and year_str.isdigit() else today.year
    admin_month = int(admin_month_str) if admin_month_str and admin_month_str.isdigit() else today.month
    admin_year = int(admin_year_str) if admin_year_str and admin_year_str.isdigit() else today.year

    if month < 1 or month > 12:
        month = today.month
    if year < 2000 or year > 2100:
        year = today.year
    if admin_month < 1 or admin_month > 12:
        admin_month = today.month
    if admin_year < 2000 or admin_year > 2100:
        admin_year = today.year

    selected_date = date(year, month, 1)

    today_attendance = Attendance.objects.filter(user=user, date=today).first()
    monthly_history = Attendance.objects.filter(
        user=user,
        date__year=year,
        date__month=month
    ).order_by('-date')


    # ---------- Employee Shift ----------
    employee_shift = None
    if hasattr(user, 'profile') and user.profile and user.profile.shift:
        employee_shift = user.profile.shift

    # ---------- Offday policy block (weekend/holiday with policy=none) ----------
    today_offday_block = False
    today_offday_label = ''
    if employee_shift:
        from .utils import is_weekend_for_shift
        # from .models import Holiday
        _is_weekend = is_weekend_for_shift(today, employee_shift)
        _is_holiday = Holiday.objects.filter(
            company=current_company, date=today
        ).exists()
        if _is_weekend or _is_holiday:
            _policy = getattr(employee_shift, 'weekend_work_policy', 'overtime') or 'overtime'
            if _policy == 'none':
                today_offday_block = True
                today_offday_label = 'Holiday' if _is_holiday else 'Weekend'

    # ---------- Late minutes ----------
    late_minutes = 0
    if today_attendance and today_attendance.state == 'checked_in':
        if employee_shift:
            shift_start = datetime.combine(today, employee_shift.start_time)
            shift_start = timezone.make_aware(shift_start)
            check_in = today_attendance.check_in_time
            if check_in and check_in > shift_start:
                late_minutes = int((check_in - shift_start).total_seconds() // 60)
                
        

    # ---------- Attendance Calendar (role-aware) ----------
    first_day = date(year, month, 1)
    _, num_days = monthrange(year, month)
    last_day = date(year, month, num_days)

    # Determine scope + mode
    is_admin_or_owner = (
        user.is_superuser
        or user.groups.filter(name='HR Admin').exists()
    )
    is_manager = (
        not is_admin_or_owner
        and hasattr(user, 'profile')
        and user.profile
        and user.profile.role == 'manager'
    )

    if is_admin_or_owner:
        scope_user_ids = list(
            User.objects.filter(
                is_superuser=False,
                profile__is_active=True,
                profile__company=current_company,
            ).values_list('id', flat=True)
        )
        calendar_mode = 'team'
    elif is_manager:
        scope_user_ids = list(
            EmployeeProfile.objects.filter(
                manager=user.profile,
                is_active=True,
            ).values_list('user_id', flat=True)
        )
        calendar_mode = 'team'
    else:
        scope_user_ids = [user.id]
        calendar_mode = 'self'

    # Per-day attendance aggregates within scope
    month_attendance = Attendance.objects.filter(
        date__year=year,
        date__month=month,
        user_id__in=scope_user_ids,
    ).values('date', 'user_id', 'status')
    
    attendance_by_day = {}   # day -> {'Present': n, 'Absent': n, 'Half-Day': n}
    for row in month_attendance:
        d = row['date'].day
        st = row['status'] or 'Absent'
        attendance_by_day.setdefault(d, {}).setdefault(st, 0)
        attendance_by_day[d][st] += 1

    # Per-day leave counts within scope
    month_leaves = LeaveRequest.objects.filter(
        status='Approved',
        start_date__lte=last_day,
        end_date__gte=first_day,
        user_id__in=scope_user_ids,
    ).values('user_id', 'start_date', 'end_date')

    leave_by_day = {}
    for lv in month_leaves:
        s = max(lv['start_date'], first_day)
        e = min(lv['end_date'], last_day)
        for i in range((e - s).days + 1):
            d = (s + timedelta(days=i)).day
            leave_by_day[d] = leave_by_day.get(d, 0) + 1

    # Per-day holidays
    month_holidays = {
        h.date.day: h.name
        for h in Holiday.objects.filter(
            company=current_company,
            date__gte=first_day,
            date__lte=last_day,
        )
    }
    calendar_data = []
    for day in range(1, num_days + 1):
        current_date = date(year, month, day)

        _user_shift = getattr(getattr(user, 'profile', None), 'shift', None)
        if _user_shift:
            _attr = ['mon', 'tue', 'wed', 'thu', 'fri', 'sat', 'sun'][current_date.weekday()]
            is_weekend = not getattr(_user_shift, _attr, True)
        else:
            is_weekend = current_date.weekday() >= 5

        holiday_name = month_holidays.get(day)
        counts = attendance_by_day.get(day, {})
        on_leave = leave_by_day.get(day, 0)

        present_count = counts.get('Present', 0)
        half_count    = counts.get('Half-Day', 0)

        # ── Compute absent dynamically (team mode only) ──
        absent_count = 0
        if calendar_mode == 'team' and current_date <= today and not is_weekend and not holiday_name:
            employees_joined_by_date = EmployeeProfile.objects.filter(
                user_id__in=scope_user_ids,
                is_active=True,
                date_of_joining__lte=current_date,
            ).count()

            expected = max(0, employees_joined_by_date - on_leave)
            absent_count = max(0, expected - present_count - half_count)

        row = {
            'day': day,
            'date': current_date,
            'is_weekend': is_weekend,
            'is_holiday': bool(holiday_name),
            'holiday_name': holiday_name,
            'mode': calendar_mode,
            'counts': {
                'present': present_count,
                'absent':  absent_count,
                'half':    half_count,
                'leave':   on_leave,
            },
            'employees': [],
        }

        # ── Build per-employee list for team mode ──
        if calendar_mode == 'team':
            day_attendance = Attendance.objects.filter(
                date=current_date,
                user_id__in=scope_user_ids,
            ).select_related('user', 'user__profile')

            att_by_user = {a.user_id: a for a in day_attendance}

            day_leaves = LeaveRequest.objects.filter(
                status='Approved',
                start_date__lte=current_date,
                end_date__gte=current_date,
                user_id__in=scope_user_ids,
            ).values_list('user_id', flat=True)
            leave_user_ids = set(day_leaves)

            emps = EmployeeProfile.objects.filter(
                user_id__in=scope_user_ids,
                is_active=True,
            ).select_related('user')

            for emp in emps:
                att = att_by_user.get(emp.user_id)

                if emp.user_id in leave_user_ids:
                    status = 'Leave'
                elif att:
                    status = att.status or 'Absent'
                elif current_date > today:
                    status = 'Future'
                elif holiday_name:
                    status = 'Holiday'
                elif is_weekend:
                    status = 'Weekend'
                else:
                    status = 'Absent'

                row['employees'].append({
                    'name':         emp.full_name or emp.user.username,
                    'employee_id':  emp.employee_id,
                    'designation':  emp.designation or '—',
                    'department':   emp.department or '—',
                    'status':       status,
                    'check_in':     timezone.localtime(att.check_in_time).strftime('%I:%M %p') if att and att.check_in_time else '--:--',
                    'check_out':    timezone.localtime(att.check_out_time).strftime('%I:%M %p') if att and att.check_out_time else '--:--',
                })

        # ─── Self mode → own status ───
        row['self_status'] = None
        if calendar_mode == 'self':
            self_att = Attendance.objects.filter(
                user=user, date=current_date,
            ).first()

            if current_date > today:
                row['self_status'] = 'future'
            elif holiday_name:
                row['self_status'] = 'holiday'
            elif on_leave:
                row['self_status'] = 'leave'
            elif self_att:
                # Mirror attendance_view status logic
                if self_att.status in ('Missing Checkout', 'Under Review',
                                    'On Leave', 'Half-Day', 'Late', 'Early Out'):
                    _s = (self_att.status or '').strip().lower()
                    if _s == 'missing checkout':
                        row['self_status'] = 'missing_checkout'
                    elif _s == 'under review':
                        row['self_status'] = 'under_review'
                    elif _s == 'half-day':
                        row['self_status'] = 'halfday'
                    elif _s == 'on leave':
                        row['self_status'] = 'leave'
                    else:
                        row['self_status'] = 'absent'
                elif self_att.check_in_time and self_att.check_out_time:
                    row['self_status'] = 'present'
                elif self_att.check_in_time:
                    row['self_status'] = 'missing_checkout'
                else:
                    row['self_status'] = 'absent'
            elif is_weekend:
                row['self_status'] = 'weekend'
            else:
                row['self_status'] = 'absent'

        calendar_data.append(row)


    # ✅ OUTSIDE the loop — builds once, after all rows are in
    calendar_employees_json = {
        str(r['day']): r['employees']
        for r in calendar_data
        if r['mode'] == 'team'
    }
        

    first_weekday = first_day.weekday()

    pending_leaves = LeaveRequest.objects.filter(user=user, status='Pending').count()

    # ---------- Leave Balance ----------
    from .utils import get_leave_balance
    leave_types = get_company_filtered(request, LeaveType.objects.filter(is_active=True))
    leave_balance = []
    total_available = 0
    total_used = 0
    total_pending = 0
    for lt in leave_types:
        _bal = get_leave_balance(user, lt)
        total_available += _bal['available'] or 0        # None → 0 for unlimited types
        total_used      += _bal['used'] or 0
        total_pending   += _bal['pending'] or 0
        leave_balance.append({
            'leave_type':   lt,
            'total':        _bal['total'],
            'used':         _bal['used'],
            'pending':      _bal['pending'],
            'available':    _bal['available'],
            'carried_in':   _bal['carried_in'],
            'is_unlimited': _bal['is_unlimited'],
        })

    selected_employee = user
    employee_id = request.GET.get('employee_id')
    if user.is_superuser and employee_id:
        try:
            selected_employee = User.objects.get(id=employee_id)
        except User.DoesNotExist:
            pass

    # ---------- Pending Actions Count & List (Team-based) ----------
    if user.is_superuser or user.groups.filter(name='HR Admin').exists():
        admin_requests = get_company_filtered(
            request,
            LeaveRequest.objects.filter(
                status='Pending',
                user__profile__manager__isnull=True
            )
        )
        pending_actions_count = admin_requests.count()
        pending_leave_requests = admin_requests.order_by('-applied_on')[:10]

        if user.is_superuser:
            all_today_attendance = Attendance.objects.filter(date=today).select_related('user')
            all_employees = User.objects.all().order_by('username')
            all_employees_attendance = Attendance.objects.filter(
                date__year=admin_year,
                date__month=admin_month
            ).select_related('user').order_by('user__username', 'date')
        else:
            all_today_attendance = get_company_filtered(
                request, Attendance.objects.filter(date=today)
            ).select_related('user')
            all_employees = User.objects.filter(
                is_superuser=False, profile__company=current_company
            ).order_by('username')
            all_employees_attendance = get_company_filtered(
                request,
                Attendance.objects.filter(
                    date__year=admin_year,
                    date__month=admin_month
                )
            ).select_related('user').order_by('user__username', 'date')

    elif user.groups.filter(name='Manager').exists():
        try:
            profile = user.profile
            team_members = EmployeeProfile.objects.filter(manager=profile).values_list('user_id', flat=True)
            manager_requests = LeaveRequest.objects.filter(
                status='Pending',
                user_id__in=team_members
            )
            pending_actions_count = manager_requests.count()
            pending_leave_requests = manager_requests.order_by('-applied_on')[:10]
        except EmployeeProfile.DoesNotExist:
            pending_actions_count = 0
            pending_leave_requests = LeaveRequest.objects.none()
        all_today_attendance = None
        all_employees = None
        all_employees_attendance = None
    else:
        pending_actions_count = LeaveRequest.objects.filter(user=user, status='Pending').count()
        pending_leave_requests = LeaveRequest.objects.filter(user=user, status='Pending').order_by('-applied_on')[:10]
        all_today_attendance = None
        all_employees = None
        all_employees_attendance = None

    pending_actions = pending_leave_requests

    # ---------- Manager-specific Stats ----------
    team_count = 0
    team_present_today = 0
    team_on_leave_today = 0
    team_pending_actions_count = 0
    team_absent_today = 0
    team_attendance_rate = 0

    if user.groups.filter(name='Manager').exists():
        try:
            profile = user.profile
            team_members = EmployeeProfile.objects.filter(
                manager=profile,
                is_active=True,
            ).values_list('user_id', flat=True)
            team_count = team_members.count()

            team_present_today = Attendance.objects.filter(
                date=today,
                status='Present',
                user_id__in=team_members
            ).values('user').distinct().count()

            team_on_leave_today = LeaveRequest.objects.filter(
                status='Approved',
                start_date__lte=today,
                end_date__gte=today,
                user_id__in=team_members
            ).values('user').distinct().count()

            team_pending_actions_count = LeaveRequest.objects.filter(
                status='Pending',
                user_id__in=team_members
            ).count()

            # ✅ Team Attendance Rate
            team_expected = max(0, team_count - team_on_leave_today)
            if team_expected > 0:
                team_attendance_rate = round((team_present_today / team_expected) * 100)
            else:
                team_attendance_rate = 0
            team_attendance_rate = max(0, min(100, team_attendance_rate))

            # ✅ Absent = expected − present (never negative)
            team_absent_today = max(0, team_expected - team_present_today)

        except EmployeeProfile.DoesNotExist:
            pass

    # ---------- Monthly Chart Data ----------
    attendance_chart_labels = []
    attendance_chart_present = []
    attendance_chart_absent = []
    attendance_chart_half = []

    if user.is_superuser or user.groups.filter(name='HR Admin').exists():
        year_attendances = get_company_filtered(
            request,
            Attendance.objects.filter(date__year=today.year)
        )
        for month_num in range(1, 13):
            month_attendances = year_attendances.filter(date__month=month_num)
            month_name = date(today.year, month_num, 1).strftime('%b')
            attendance_chart_labels.append(month_name)
            attendance_chart_present.append(month_attendances.filter(status='Present').count())
            attendance_chart_absent.append(month_attendances.filter(status='Absent').count())
            attendance_chart_half.append(month_attendances.filter(status='Half-Day').count())

    # ---------- Weekly Bar Chart Data ----------
    start_of_week = today - timedelta(days=today.weekday())
    week_start = start_of_week
    week_end = start_of_week + timedelta(days=6)

    weekly_days = ['Mon', 'Tue', 'Wed', 'Thu', 'Fri', 'Sat', 'Sun']
    weekly_day_present = [0, 0, 0, 0, 0, 0, 0]
    weekly_day_absent = [0, 0, 0, 0, 0, 0, 0]
    weekly_day_half = [0, 0, 0, 0, 0, 0, 0]
    weekly_day_onleave = [0, 0, 0, 0, 0, 0, 0]

    manager_weekly_days = ['Mon', 'Tue', 'Wed', 'Thu', 'Fri', 'Sat', 'Sun']
    manager_weekly_day_present = [0, 0, 0, 0, 0, 0, 0]
    manager_weekly_day_absent = [0, 0, 0, 0, 0, 0, 0]
    manager_weekly_day_half = [0, 0, 0, 0, 0, 0, 0]
    manager_weekly_day_onleave = [0, 0, 0, 0, 0, 0, 0]

    # ---------- ADMIN CHART (Superuser / HR Admin) ----------
    if user.is_superuser or user.groups.filter(name='HR Admin').exists():
        total_employees = get_company_filtered(
            request,
            User.objects.filter(
                is_superuser=False,
                profile__is_active=True,
            )
        ).count()
        weekly_days = []
        weekly_day_present = []
        weekly_day_absent = []
        weekly_day_half = []
        weekly_day_onleave = []

        for i in range(7):
            day = start_of_week + timedelta(days=i)
            if day <= today:
                present = get_company_filtered(
                    request,
                    Attendance.objects.filter(
                        date=day,
                        status='Present',
                        user__is_superuser=False,
                        user__profile__is_active=True,
                    )
                ).values('user').distinct().count()
                half = get_company_filtered(
                    request,
                    Attendance.objects.filter(
                        date=day,
                        status='Half-Day',
                        user__is_superuser=False,
                        user__profile__is_active=True,
                    )
                ).values('user').distinct().count()
                on_leave = get_company_filtered(
                    request,
                    LeaveRequest.objects.filter(
                        status='Approved',
                        start_date__lte=day,
                        end_date__gte=day,
                        user__is_superuser=False,
                        user__profile__is_active=True,
                    )
                ).values('user').distinct().count()
                absent = max(0, total_employees - present - on_leave)
            else:
                present = 0
                absent = 0
                half = 0
                on_leave = 0
            weekly_days.append(day.strftime('%a'))
            weekly_day_present.append(present)
            weekly_day_absent.append(absent)
            weekly_day_half.append(half)
            weekly_day_onleave.append(on_leave)

        week_start = start_of_week
        week_end = start_of_week + timedelta(days=6)

    # ---------- MANAGER CHART (Manager only) ----------
    elif user.groups.filter(name='Manager').exists():
        try:
            profile = user.profile
            team_members = EmployeeProfile.objects.filter(
                manager=profile,
                is_active=True,
            ).values_list('user_id', flat=True)
            team_count = team_members.count()
            manager_weekly_days = []
            manager_weekly_day_present = []
            manager_weekly_day_absent = []
            manager_weekly_day_half = []
            manager_weekly_day_onleave = []

            for i in range(7):
                day = start_of_week + timedelta(days=i)
                if day <= today:
                    present = Attendance.objects.filter(
                        date=day,
                        status='Present',
                        user_id__in=team_members
                    ).values('user').distinct().count()
                    half = Attendance.objects.filter(
                        date=day,
                        status='Half-Day',
                        user_id__in=team_members
                    ).values('user').distinct().count()
                    on_leave = LeaveRequest.objects.filter(
                        status='Approved',
                        start_date__lte=day,
                        end_date__gte=day,
                        user_id__in=team_members
                    ).values('user').distinct().count()
                    absent = max(0, team_count - present - on_leave)
                else:
                    present = 0
                    absent = 0
                    half = 0
                    on_leave = 0
                manager_weekly_days.append(day.strftime('%a'))
                manager_weekly_day_present.append(present)
                manager_weekly_day_absent.append(absent)
                manager_weekly_day_half.append(half)
                manager_weekly_day_onleave.append(on_leave)
        except EmployeeProfile.DoesNotExist:
            pass

    # ---------- TOTAL EMPLOYEES (for non-superuser) ----------
    if not user.is_superuser:
        total_employees = get_company_filtered(
            request,
            User.objects.filter(
                is_superuser=False,
                profile__is_active=True,
            )
        ).count()

    # ---- Month navigation ----
    prev_month = month - 1 if month > 1 else 12
    prev_year = year if month > 1 else year - 1
    next_month = month + 1 if month < 12 else 1
    next_year = year if month < 12 else year + 1
    next_disabled = (year == today.year and month == today.month)
    admin_prev_month = admin_month - 1 if admin_month > 1 else 12
    admin_prev_year = admin_year if admin_month > 1 else admin_year - 1
    admin_next_month = admin_month + 1 if admin_month < 12 else 1
    admin_next_year = admin_year if admin_month < 12 else admin_year + 1
    admin_next_disabled = (admin_year == today.year and admin_month == today.month)

    base_params = f"month={month}&year={year}"
    if employee_id:
        base_params += f"&employee_id={employee_id}"
    admin_base_params = f"admin_month={admin_month}&admin_year={admin_year}"

    # ---------- Dashboard Stats ----------
    present_today = get_company_filtered(
        request,
        Attendance.objects.filter(
            date=today,
            status='Present',
            user__is_superuser=False,
            user__profile__is_active=True,
        )
    ).values('user').distinct().count()

    on_leave_today = get_company_filtered(
        request,
        LeaveRequest.objects.filter(
            status='Approved',
            start_date__lte=today,
            end_date__gte=today,
            user__profile__is_active=True,
        )
    ).values('user').distinct().count()

    # ✅ Absent = active − present − on leave (never negative)
    absent_today = max(0, total_employees - present_today - on_leave_today)

    # ✅ Attendance Rate (for HR Admin / Owner only)
    # ✅ Attendance Rate (for HR Admin / Owner only)
    attendance_rate = 0
    if user.is_superuser or user.groups.filter(name='HR Admin').exists():
        expected = max(0, total_employees - on_leave_today)
        if expected > 0:
            attendance_rate = round((present_today / expected) * 100)
    attendance_rate = max(0, min(100, attendance_rate))

    # ─── Employee's own attendance rate for current month ───
    employee_attendance_rate = 0
    employee_present_month = 0
    employee_working_days_month = 0

    if not user.is_superuser and not user.groups.filter(name='HR Admin').exists():
        # Employee's shift
        _emp_shift = None
        if hasattr(user, 'profile') and user.profile:
            _emp_shift = user.profile.shift

        # Working days elapsed this month (per shift)
        for _d in range(1, today.day + 1):
            _cur = date(today.year, today.month, _d)
            if _cur > today:
                break
            if _emp_shift:
                _attr = ['mon', 'tue', 'wed', 'thu', 'fri', 'sat', 'sun'][_cur.weekday()]
                if not getattr(_emp_shift, _attr, False):
                    continue
            employee_working_days_month += 1

        # Present days this month
        employee_present_month = Attendance.objects.filter(
            user=user,
            date__year=today.year,
            date__month=today.month,
            status='Present'
        ).count()

        if employee_working_days_month > 0:
            employee_attendance_rate = round(
                    (employee_present_month / employee_working_days_month) * 100, 1
                )

    next_holiday = get_company_filtered(
        request,
        Holiday.objects.filter(date__gte=today)
    ).order_by('date').first()

    today_total_seconds = 0
    if today_attendance and today_attendance.total_working_time:
        today_total_seconds = int(today_attendance.total_working_time.total_seconds())


    # ---------- Admin: Employee Data for Dashboard (expandable table) ----------
    employee_data = []

    if user.is_superuser or user.groups.filter(name='HR Admin').exists():
        _, _admin_last_num = monthrange(admin_year, admin_month)
        _admin_first_day = date(admin_year, admin_month, 1)
        _admin_last_day = date(admin_year, admin_month, _admin_last_num)

        employees = get_company_filtered(
            request,
            User.objects.filter(
                is_superuser=False,
                profile__is_active=True,
            )
        ).order_by('username')
        
        attendances = get_company_filtered(
            request,
            Attendance.objects.filter(
                date__year=admin_year,
                date__month=admin_month
            )
        ).select_related('user')
        
        for emp in employees:
            emp_records = [att for att in attendances if att.user == emp]

            # Correct: elapsed working days (respects DOJ, termination, shift, holidays)
            total_days = get_elapsed_working_days(
                emp, admin_year, admin_month, _admin_first_day, _admin_last_day
            )

            present = len([r for r in emp_records if r.status == 'Present'])
            half_day = len([r for r in emp_records if r.status == 'Half-Day'])
            explicit_absent = len([r for r in emp_records if r.status == 'Absent'])
            missing_checkout = len([r for r in emp_records if r.status == 'Missing Checkout'])
            weekend_work = len([r for r in emp_records if r.status in ('Weekend Work', 'Holiday Work')])
            under_review = len([r for r in emp_records if r.status == 'Under Review'])

            weighted_present = present + (half_day * 0.5)
            _non_absent = int(weighted_present) + missing_checkout + weekend_work + under_review + explicit_absent
            _implicit_absent = max(0, total_days - _non_absent)
            absent = explicit_absent + _implicit_absent

            percentage = int((weighted_present / total_days) * 100) if total_days > 0 else 0
            
            profile = getattr(emp, 'profile', None)
            shift_name = profile.shift.name if profile and profile.shift else '—'
            shift_timing = ''
            if profile and profile.shift:
                start = profile.shift.start_time.strftime('%I:%M %p')
                end = profile.shift.end_time.strftime('%I:%M %p')
                shift_timing = f"{start} – {end}"
            
            records = []
            for att in emp_records:
                records.append({
                    'date': att.date,
                    'in_time': timezone.localtime(att.check_in_time).strftime('%I:%M %p') if att.check_in_time else '--:--',
                    'out_time': timezone.localtime(att.check_out_time).strftime('%I:%M %p') if att.check_out_time else '--:--',
                    'status': att.status,
                })
            
            employee_data.append({
                'employee': emp,
                'records': records,
                'total_days': total_days,
                'present': present,
                'absent': absent,
                'half_day': half_day,
                'percentage': percentage,
                'shift_name': shift_name,
                'shift_timing': shift_timing,
                'missing_checkout': missing_checkout,
                'weekend_work': weekend_work,
            })
    else:
        employee_data = []

    context = {
        'user': user,
        'selected_employee': selected_employee,
        'today_attendance': today_attendance,
        'monthly_history': monthly_history,
        'today': today,
        'pending_leaves': pending_leaves,
        'all_employees_attendance': all_employees_attendance,
        'all_employees': all_employees,
        'selected_month_name': selected_date.strftime('%B %Y'),
        'prev_month': prev_month,
        'prev_year': prev_year,
        'next_month': next_month,
        'next_year': next_year,
        'next_disabled': next_disabled,
        'base_params': base_params,
        'employee_id': employee_id,
        'admin_selected_month_name': date(admin_year, admin_month, 1).strftime('%B %Y'),
        'admin_prev_month': admin_prev_month,
        'admin_prev_year': admin_prev_year,
        'admin_next_month': admin_next_month,
        'admin_next_year': admin_next_year,
        'admin_next_disabled': admin_next_disabled,
        'admin_base_params': admin_base_params,
        'leave_balance': leave_balance,
        'total_available': total_available,
        'total_used': total_used,
        'total_pending': total_pending,
        'pending_leave_requests': pending_leave_requests,
        'pending_actions': pending_actions,
        'attendance_chart_labels': attendance_chart_labels,
        'attendance_chart_present': attendance_chart_present,
        'attendance_chart_absent': attendance_chart_absent,
        'attendance_chart_half': attendance_chart_half,
        'weekly_days': weekly_days,
        'weekly_day_present': weekly_day_present,
        'weekly_day_absent': weekly_day_absent,
        'weekly_day_half': weekly_day_half,
        'weekly_day_onleave': weekly_day_onleave,
        'week_start': week_start,
        'week_end': week_end,
        'total_employees': total_employees,
        'present_today': present_today,
        'absent_today': absent_today,
        'pending_actions_count': pending_actions_count,
        'next_holiday': next_holiday,
        'today_total_seconds': today_total_seconds,
        'calendar_data': calendar_data,
        'first_weekday': first_weekday,
        'month': month,
        'year': year,
        'on_leave_today': on_leave_today,
        'employee_shift': employee_shift,
        'late_minutes': late_minutes,
        'team_count': team_count,
        'team_present_today': team_present_today,
        'team_on_leave_today': team_on_leave_today,
        'team_pending_actions_count': team_pending_actions_count,
        'team_attendance_rate': team_attendance_rate,
        'team_absent_today': team_absent_today,
        'manager_weekly_days': manager_weekly_days,
        'manager_weekly_day_present': manager_weekly_day_present,
        'manager_weekly_day_absent': manager_weekly_day_absent,
        'manager_weekly_day_half': manager_weekly_day_half,
        'manager_weekly_day_onleave': manager_weekly_day_onleave,
        'employee_data': employee_data,
        'attendance_rate': attendance_rate,
        'calendar_employees_json': calendar_employees_json,
        'employee_attendance_rate': employee_attendance_rate,
        'employee_present_month': employee_present_month,
        'employee_working_days_month': employee_working_days_month,
        'today_offday_block': today_offday_block,
        'today_offday_label': today_offday_label,
    }
    return render(request, 'dashboard.html', context)


# ---------- Attendance ----------

@login_required
def clock_in(request):
    from datetime import timedelta, datetime
    from django.http import JsonResponse
    from django.utils import timezone

    if request.method != 'POST':
        return redirect('dashboard')

    is_ajax = request.headers.get('X-Requested-With') == 'XMLHttpRequest'

    def err(msg, status=400, code=None):
        if is_ajax:
            payload = {'success': False, 'error': msg}
            if code:
                payload['code'] = code
            return JsonResponse(payload, status=status)
        messages.error(request, msg)
        return redirect('dashboard')

    def ok(msg):
        if is_ajax:
            return JsonResponse({'success': True, 'message': msg})
        messages.success(request, msg)
        return redirect('dashboard')

    user = request.user
    today = date.today()

    # ─── ONE check-in per day ───
    attendance = Attendance.objects.filter(user=user, date=today).first()
    if attendance:
        return err('You have already checked in today. Contact HR if you need a correction.')

    profile = getattr(user, 'profile', None)
    if not profile:
        return err('Employee profile not found.')

    company = profile.company

    # ═══════════════════════════════════════════════════
    #  WEEKEND / HOLIDAY POLICY CHECK
    #  Reject web clock-in if shift policy = 'none'
    # ═══════════════════════════════════════════════════
    if profile.shift:
        from .utils import is_weekend_for_shift
        # from .models import Holiday

        _is_weekend = is_weekend_for_shift(today, profile.shift)
        _is_holiday = Holiday.objects.filter(
            company=company, date=today
        ).exists()

        if _is_weekend or _is_holiday:
            _policy = getattr(profile.shift, 'weekend_work_policy', 'overtime') or 'overtime'
            if _policy == 'none':
                return err('Weekend/holiday work not allowed on this shift. Contact HR.')

    attendance_type = profile.attendance_type
    check_in_lat = None
    check_in_lng = None
    check_in_dist = None

    # ─── Detect device type ───
    user_agent = request.META.get('HTTP_USER_AGENT', '').lower()
    is_mobile = any(
        x in user_agent
        for x in ['android', 'iphone', 'ipad', 'mobile', 'webos', 'blackberry']
    )
    device_type = 'mobile' if is_mobile else 'laptop'

    # ═══════════════════════════════════════════════════
    #  DEVICE VERIFICATION (if enabled by HR)
    # ═══════════════════════════════════════════════════
    policy = AttendanceDevicePolicy.objects.filter(company=company).first()

    if policy and policy.enabled:
        # Check if device was verified in this session (last 5 min)
        device_verified = request.session.get('device_verified', False)
        verified_at_str = request.session.get('device_verified_at')
        verified_device_id = request.session.get('verified_device_id')

        is_recent = False
        if verified_at_str:
            try:
                verified_time = datetime.fromisoformat(verified_at_str)
                if timezone.is_naive(verified_time):
                    verified_time = timezone.make_aware(verified_time)
                delta = (timezone.now() - verified_time).total_seconds()
                is_recent = delta < 300  # 5 minutes
            except (ValueError, TypeError):
                is_recent = False

        if not (device_verified and is_recent and verified_device_id):
            # ⬇️⬇️⬇️ NAYA BLOCK — approved / pending / rejected check ⬇️⬇️⬇️
            all_devices = EmployeeDevice.objects.filter(
                user=user,
                device_type=device_type,
                is_active=True,
            )

            approved_devices = all_devices.filter(registration_status='approved')
            pending_devices = all_devices.filter(registration_status='pending')
            rejected_devices = all_devices.filter(registration_status='rejected')

            if approved_devices.exists():
                return err(
                    'DEVICE_VERIFICATION_REQUIRED',
                    status=403,
                    code='DEVICE_VERIFICATION_REQUIRED'
                )

            if pending_devices.exists():
                return err(
                    'PENDING_HR_APPROVAL',
                    status=403,
                    code='PENDING_HR_APPROVAL'
                )

            if rejected_devices.exists():
                device = rejected_devices.first()
                return err(
                    f'DEVICE_REJECTED: {device.rejection_reason or "Contact HR."}',
                    status=403,
                    code='DEVICE_REJECTED'
                )

            return err(
                'DEVICE_REGISTRATION_REQUIRED',
                status=403,
                code='DEVICE_REGISTRATION_REQUIRED'
            )
            # ⬆️⬆️⬆️ NAYA BLOCK END ⬆️⬆️⬆️

        # Verify device still belongs to user and is active + approved
        device = EmployeeDevice.objects.filter(
            id=verified_device_id,
            user=user,
            is_active=True,
            registration_status='approved',   # ⬅️ YEH ADD KIYA
        ).first()

        if not device:
            request.session.pop('device_verified', None)
            request.session.pop('device_verified_at', None)
            request.session.pop('verified_device_id', None)
            return err(
                'DEVICE_VERIFICATION_REQUIRED',
                status=403,
                code='DEVICE_VERIFICATION_REQUIRED'
            )

    # ─── Location validation (Office only) ───
    if attendance_type == 'office':
        office = profile.office_location
        if not office:
            return err('No office location assigned. Please contact HR.')

        # ═══════════════════════════════════════════════════
        # MOBILE — always GPS (skip IP check)
        # ═══════════════════════════════════════════════════
        if is_mobile:
            lat = request.POST.get('latitude')
            lng = request.POST.get('longitude')
            accuracy = request.POST.get('accuracy')

            if not lat or not lng:
                return err(
                    'Location is OFF on your phone. '
                    'Please enable GPS in Settings → Location and try again.'
                )

            try:
                lat = float(lat)
                lng = float(lng)
                accuracy = float(accuracy) if accuracy else 0
            except ValueError:
                return err('Invalid location data.')

            distance = haversine(lat, lng, float(office.latitude), float(office.longitude))

            if accuracy > 500 and distance > office.allowed_radius:
                return err(
                    f'GPS signal too weak (±{accuracy:.0f}m). '
                    'Enable "High Accuracy" in Settings → Location, '
                    'or move near a window and try again.'
                )

            if distance > office.allowed_radius:
                return err(
                    f'You are {distance:.0f}m from office '
                    f'(limit: {office.allowed_radius}m). '
                    'Please check in from the office.'
                )

            check_in_lat = lat
            check_in_lng = lng
            check_in_dist = int(distance)

        # ═══════════════════════════════════════════════════
        # DESKTOP — office IP only (no GPS fallback)
        # Laptops lack real GPS chips; Wi-Fi location is unreliable.
        # ═══════════════════════════════════════════════════
        else:
            # Defense in depth: reject if a laptop submits GPS coords
            if request.POST.get('latitude'):
                return err(
                    'Laptop clock-in requires office network. '
                    'Connect to office Wi-Fi, or use your mobile phone.'
                )

            xff = request.META.get('HTTP_X_FORWARDED_FOR')
            client_ip = xff.split(',')[0].strip() if xff else request.META.get('REMOTE_ADDR')
            ip_allowed = office.matches_ip(client_ip)

            if not ip_allowed:
                return err(
                    'Laptop clock-in requires office network. '
                    'Connect to office Wi-Fi, or use your mobile phone to clock in.'
                )

            check_in_lat = None
            check_in_lng = None
            check_in_dist = None
    else:
        # Remote / Flexible — capture location if provided
        lat = request.POST.get('latitude')
        lng = request.POST.get('longitude')
        if lat and lng:
            try:
                check_in_lat = float(lat)
                check_in_lng = float(lng)
            except ValueError:
                pass

    # ═══════════════════════════════════════════════════════
    #  CALCULATE LATE MINUTES
    # ═══════════════════════════════════════════════════════
    now = timezone.now()
    late_minutes = 0
    
    if profile.shift:
        shift_start_dt = timezone.make_aware(
            datetime.combine(today, profile.shift.start_time)
        )
        grace_end = shift_start_dt + timedelta(minutes=profile.shift.grace_period)
        
        if now > grace_end:
            late_minutes = int((now - shift_start_dt).total_seconds() // 60)
    
    # ─── Create the ONE attendance record ───
    attendance = Attendance.objects.create(
        user=user,
        company=company,
        date=today,
        shift=profile.shift,
        check_in_time=now,
        state='checked_in',
        total_working_time=timedelta(0),
        check_in_latitude=check_in_lat,
        check_in_longitude=check_in_lng,
        check_in_distance=check_in_dist,
        late_minutes=late_minutes,
    )

    # Clear device verification after successful use
    request.session.pop('device_verified', None)
    request.session.pop('device_verified_at', None)
    request.session.pop('verified_device_id', None)

    local_time = timezone.localtime(now)
    return ok(f'Clocked in at {local_time.strftime("%I:%M:%S %p")}')



@login_required
def clock_out(request):
    from datetime import timedelta, datetime
    from django.http import JsonResponse
    from django.utils import timezone

    if request.method != 'POST':
        return redirect('dashboard')

    is_ajax = request.headers.get('X-Requested-With') == 'XMLHttpRequest'

    def err(msg, status=400, code=None):
        if is_ajax:
            payload = {'success': False, 'error': msg}
            if code:
                payload['code'] = code
            return JsonResponse(payload, status=status)
        messages.error(request, msg)
        return redirect('dashboard')

    def ok(msg):
        if is_ajax:
            return JsonResponse({'success': True, 'message': msg})
        messages.success(request, msg)
        return redirect('dashboard')

    today = date.today()
    yesterday = today - timedelta(days=1)
    attendance = Attendance.objects.filter(
        user=request.user,
        date__in=[today, yesterday],
        state='checked_in',
        check_out_time__isnull=True,
    ).order_by('-date').first()

    if not attendance:
        return err('You are not checked in.')

    profile = getattr(request.user, 'profile', None)
    if not profile:
        return err('Employee profile not found.')

    company = profile.company
    attendance_type = profile.attendance_type
    check_out_lat = None
    check_out_lng = None

    # ─── Detect device type ───
    user_agent = request.META.get('HTTP_USER_AGENT', '').lower()
    is_mobile = any(
        x in user_agent
        for x in ['android', 'iphone', 'ipad', 'mobile', 'webos', 'blackberry']
    )
    device_type = 'mobile' if is_mobile else 'laptop'

    # ═══════════════════════════════════════════════════
    #  DEVICE VERIFICATION (if enabled by HR)
    # ═══════════════════════════════════════════════════
    policy = AttendanceDevicePolicy.objects.filter(company=company).first()

    if policy and policy.enabled:
        device_verified = request.session.get('device_verified', False)
        verified_at_str = request.session.get('device_verified_at')
        verified_device_id = request.session.get('verified_device_id')

        is_recent = False
        if verified_at_str:
            try:
                verified_time = datetime.fromisoformat(verified_at_str)
                if timezone.is_naive(verified_time):
                    verified_time = timezone.make_aware(verified_time)
                delta = (timezone.now() - verified_time).total_seconds()
                is_recent = delta < 300
            except (ValueError, TypeError):
                is_recent = False

        if not (device_verified and is_recent and verified_device_id):
            # ⬇️⬇️⬇️ NAYA BLOCK ⬇️⬇️⬇️
            all_devices = EmployeeDevice.objects.filter(
                user=request.user,
                device_type=device_type,
                is_active=True,
            )

            approved_devices = all_devices.filter(registration_status='approved')
            pending_devices = all_devices.filter(registration_status='pending')
            rejected_devices = all_devices.filter(registration_status='rejected')

            if approved_devices.exists():
                return err(
                    'DEVICE_VERIFICATION_REQUIRED',
                    status=403,
                    code='DEVICE_VERIFICATION_REQUIRED'
                )

            if pending_devices.exists():
                return err(
                    'PENDING_HR_APPROVAL',
                    status=403,
                    code='PENDING_HR_APPROVAL'
                )

            if rejected_devices.exists():
                device = rejected_devices.first()
                return err(
                    f'DEVICE_REJECTED: {device.rejection_reason or "Contact HR."}',
                    status=403,
                    code='DEVICE_REJECTED'
                )

            return err(
                'DEVICE_REGISTRATION_REQUIRED',
                status=403,
                code='DEVICE_REGISTRATION_REQUIRED'
            )
            # ⬆️⬆️⬆️ NAYA BLOCK END ⬆️⬆️⬆️

        device = EmployeeDevice.objects.filter(
            id=verified_device_id,
            user=request.user,
            is_active=True,
            registration_status='approved',   # ⬅️ YEH ADD KIYA
        ).first()

        if not device:
            request.session.pop('device_verified', None)
            request.session.pop('device_verified_at', None)
            request.session.pop('verified_device_id', None)
            return err(
                'DEVICE_VERIFICATION_REQUIRED',
                status=403,
                code='DEVICE_VERIFICATION_REQUIRED'
            )

    # ─── Location validation (Office only) ───
    if attendance_type == 'office':
        office = profile.office_location
        if not office:
            return err('No office location assigned. Contact HR.')

        if is_mobile:
            lat = request.POST.get('latitude')
            lng = request.POST.get('longitude')
            accuracy = request.POST.get('accuracy')

            if not lat or not lng:
                return err(
                    'Location is OFF on your phone. '
                    'Please enable GPS in Settings → Location and try again.'
                )

            try:
                lat = float(lat)
                lng = float(lng)
                accuracy = float(accuracy) if accuracy else 0
            except ValueError:
                return err('Invalid location data.')

            distance = haversine(lat, lng, float(office.latitude), float(office.longitude))

            if accuracy > 500 and distance > office.allowed_radius:
                return err(
                    f'GPS signal too weak (±{accuracy:.0f}m). '
                    'Enable "High Accuracy" in Settings → Location and try again.'
                )

            if distance > office.allowed_radius:
                return err(
                    f'You are {distance:.0f}m from office '
                    f'(limit: {office.allowed_radius}m). '
                    'Please check out from the office.'
                )

            check_out_lat = lat
            check_out_lng = lng

        # DESKTOP — office IP only (no GPS fallback)
        else:
            # Defense in depth: reject if a laptop submits GPS coords
            if request.POST.get('latitude'):
                return err(
                    'Laptop clock-out requires office network. '
                    'Connect to office Wi-Fi, or use your mobile phone.'
                )

            xff = request.META.get('HTTP_X_FORWARDED_FOR')
            client_ip = xff.split(',')[0].strip() if xff else request.META.get('REMOTE_ADDR')
            ip_allowed = office.matches_ip(client_ip)

            if not ip_allowed:
                return err(
                    'Laptop clock-out requires office network. '
                    'Connect to office Wi-Fi, or use your mobile phone to clock out.'
                )

            check_out_lat = None
            check_out_lng = None
    else:
        lat = request.POST.get('latitude')
        lng = request.POST.get('longitude')
        if lat and lng:
            try:
                check_out_lat = float(lat)
                check_out_lng = float(lng)
            except ValueError:
                pass

    # ═══════════════════════════════════════════════════════
    #  CALCULATE OT / EARLY OUT / HALF-DAY
    # ═══════════════════════════════════════════════════════
    now = timezone.now()
    if not attendance.check_in_time:
        messages.error(request, 'Cannot calculate interval — no check-in time recorded.')
        return redirect('attendance')
    interval = now - attendance.check_in_time
    shift = profile.shift
    
    overtime_minutes = 0
    early_out_minutes = 0
    is_half_day = False
    final_status = attendance.status or 'Present'
    
    
    if shift:
        # ═══════════════════════════════════════════════════
        #  STATUS: Present / Half-Day / Absent
        #  Rule:
        #    worked >= (min_required - grace)  → Present
        #    worked >=  min_required / 2       → Half-Day
        #    worked <   min_required / 2       → Absent
        # ═══════════════════════════════════════════════════
        _in_min = attendance.check_in_time.replace(second=0, microsecond=0)
        _out_min = now.replace(second=0, microsecond=0)
        worked_mins = (_out_min - _in_min).total_seconds() / 60
        grace_mins = float(shift.grace_period or 0)

        # required time — handle both hours and minutes in DB
        min_required_mins = float(shift.min_working_hours or 480)
        if min_required_mins < 24:
            min_required_mins = min_required_mins * 60

        # thresholds
        present_threshold = min_required_mins - grace_mins
        half_threshold    = min_required_mins / 2

        if worked_mins < half_threshold:
            # less than half the shift → Absent
            is_half_day = False
            final_status = 'Absent'
        elif worked_mins < present_threshold:
            # half or more, but not enough for Present → Half-Day
            is_half_day = True
            final_status = 'Half-Day'
        else:
            # reached (min_required - grace) → Present
            is_half_day = False
            final_status = 'Present'

        
        from .utils import get_shift_end_dt
        shift_end_dt = get_shift_end_dt(attendance.date, shift)
        
        # Overtime calculation
        if now > shift_end_dt and shift.overtime_allowed:
            raw_ot = int((now - shift_end_dt).total_seconds() // 60)
            min_ot = shift.min_overtime_minutes or 0
            limit_ot = int((shift.overtime_limit or 0) * 60)
            
            if raw_ot >= min_ot:
                overtime_minutes = min(raw_ot, limit_ot) if limit_ot > 0 else raw_ot
        
        # Early out calculation
        if now < shift_end_dt:
            early_out_minutes = int((shift_end_dt - now).total_seconds() // 60)
    
    # ─── Close the day ───
    attendance.check_out_time = now
    attendance.state = 'checked_out'
    attendance.total_working_time = interval
    attendance.check_out_latitude = check_out_lat
    attendance.check_out_longitude = check_out_lng
    attendance.overtime_minutes = overtime_minutes
    attendance.early_out_minutes = early_out_minutes
    attendance.is_half_day = is_half_day
    attendance.status = final_status  # <-- Hamesha naya status save karo (Present, Half-Day, ya Absent)
    attendance.save()

    request.session.pop('device_verified', None)
    request.session.pop('device_verified_at', None)
    request.session.pop('verified_device_id', None)

    local_out = timezone.localtime(now)
    return ok(
        f'Clocked out at {local_out.strftime("%I:%M:%S %p")}. '
        f'Total worked today: {attendance.total_working_time}'
    )

    
# ---------- Helper ----------
def is_admin(user):
    return user.is_superuser


# ---------- Employee Management ----------


@login_required
@hr_admin_required
@company_required
def employee_list(request):
    base = get_company_filtered(
        request,
        User.objects.filter(
            is_superuser=False,
            profile__is_active=True,
        )
    )

    employees = base.order_by('username')

    # ✅ Counts for the stat cards
    admin_count = base.filter(
        profile__role__in=['hr_admin', 'manager']
    ).count()

    staff_count = base.filter(
        profile__role='employee'
    ).count()

    return render(request, 'employee_list.html', {
        'employees': employees,
        'admin_count': admin_count,
        'staff_count': staff_count,
    })
    



@login_required
@hr_admin_required
@company_required
def employee_create(request):
    from .utils import get_user_company
    from django.contrib.auth.password_validation import validate_password
    from django.core.exceptions import ValidationError

    # ✅ FIX #1 — fetch company BEFORE creating the form
    company = get_user_company(request)

    if request.method == 'POST':
        # ✅ FIX #2 — pass company so office_location/manager querysets are populated
        form = EmployeeForm(request.POST, company=company)
        if form.is_valid():
            email     = form.cleaned_data['email']
            password  = form.cleaned_data['password1']
            password2 = form.cleaned_data.get('password2', '')

            # ═══════════════════════════════════════════════════
            # ✅ PRE-GENERATE EMPLOYEE ID (used as username too)
            # ═══════════════════════════════════════════════════
            # Superuser must pick a company from form
            if not company and request.user.is_superuser:
                company_id = request.POST.get('company')
                if company_id:
                    from .models import Company
                    company = Company.objects.filter(id=company_id).first()

            if company:
                prefix = company.code_prefix
                existing_ids = EmployeeProfile.objects.filter(
                    company=company, employee_id__startswith=prefix
                ).values_list('employee_id', flat=True)
                max_num = 0
                for emp_id in existing_ids:
                    try:
                        num = int(emp_id[len(prefix):])
                        if num > max_num:
                            max_num = num
                    except ValueError:
                        continue
                generated_employee_id = f"{prefix}{max_num + 1:04d}"
            else:
                generated_employee_id = f"EMP{EmployeeProfile.objects.count() + 1:04d}"

            # ✅ username = employee_id (HR no longer types it)
            username = generated_employee_id

            # ✅ ═══════════════════════════════════════════════════
            # ✅ PASSWORD VALIDATION
            # ✅ ═══════════════════════════════════════════════════
            password_errors = []

            if not password:
                password_errors.append("Password is required.")

            if password and password2 and password != password2:
                password_errors.append("Passwords do not match.")

            if password:
                temp_user = User(username=username, email=email)
                try:
                    validate_password(password, user=temp_user)
                except ValidationError as exc:
                    password_errors.extend(exc.messages)

            if password_errors:
                for err in password_errors:
                    form.add_error('password1', err)
            else:
                # ✅ Password is valid → proceed with normal creation
                user = User.objects.create_user(
                    username=username, email=email, password=password
                )

                profile = EmployeeProfile(
                    user=user,
                    company=company,
                    employee_id=generated_employee_id,      # ← use pre-generated
                    full_name=form.cleaned_data['full_name'],
                    date_of_birth=form.cleaned_data.get('date_of_birth'),
                    date_of_joining=form.cleaned_data.get('date_of_joining'),
                    designation=form.cleaned_data.get('designation', ''),
                    department=form.cleaned_data.get('department', ''),
                    phone=form.cleaned_data.get('phone', ''),
                    address=form.cleaned_data.get('address', ''),
                    attendance_type=form.cleaned_data['attendance_type'],
                    office_location=form.cleaned_data.get('office_location'),
                    role=form.cleaned_data.get('role', 'employee'),
                )
                profile.save()

                # Manager assignment
                manager_id = request.POST.get('manager')
                if manager_id:
                    profile.manager_id = manager_id
                    profile.save(update_fields=['manager_id'])

                # Shift assignment
                shift_id = request.POST.get('shift')
                if shift_id:
                    profile.shift_id = shift_id
                    profile.save(update_fields=['shift_id'])

                # Role → group
                from django.contrib.auth.models import Group
                role = request.POST.get('role', 'employee')
                if role == 'manager':
                    grp, _ = Group.objects.get_or_create(name='Manager')
                    user.groups.add(grp)
                elif role == 'hr_admin':
                    grp, _ = Group.objects.get_or_create(name='HR Admin')
                    user.groups.add(grp)
                else:
                    user.groups.clear()

                messages.success(
                    request,
                    f'Employee {profile.full_name} created. ID: {profile.employee_id}'
                )
                return redirect('employee_list')
        else:
            for field, errors in form.errors.items():
                for error in errors:
                    messages.error(request, f'{field}: {error}')
    else:
        form = EmployeeForm(company=company)

    # Filter dropdowns by company
    from .utils import get_company_filtered
    shifts = get_company_filtered(request, Shift.objects.all()).order_by('name')
    offices = get_company_filtered(request, OfficeLocation.objects.all()).filter(is_active=True)
    all_managers = get_company_filtered(
        request,
        EmployeeProfile.objects.filter(
            role__in=['manager', 'hr_admin'],
            is_active=True,
        )
    ).order_by('full_name')

    context = {
        'form': form,
        'action': 'Create',
        'shifts': shifts,
        'offices': offices,
        'all_managers': all_managers,
    }
    return render(request, 'employee_form.html', context)


    

@login_required
@hr_admin_required
@company_required
def employee_edit(request, user_id):
    from .utils import get_user_company, get_company_filtered

    # ─── Cache company once ───
    company = None if request.user.is_superuser else get_user_company(request)

    # ─── Security: ownership check ───
    if request.user.is_superuser:
        user = get_object_or_404(User, id=user_id)
    else:
        user = get_object_or_404(User, id=user_id, profile__company=company)

    try:
        profile = EmployeeProfile.objects.get(user=user)
    except EmployeeProfile.DoesNotExist:
        # Determine company for new profile
        fallback_company = company
        if request.user.is_superuser:
            # For superuser, infer from the user's existing group/context if possible
            fallback_company = None   # superuser must pick company below
        profile = EmployeeProfile.objects.create(
            user=user,
            employee_id=f"EMP{user.id:04d}",
            full_name=user.username,
            company=fallback_company,
        )
        messages.info(request, f'Profile was missing – created a default profile for {user.username}.')

    if request.method == 'POST':
        user.email = request.POST.get('email')
        password1 = request.POST.get('password1')
        password2 = request.POST.get('password2')
        if password1 or password2:
            if password1 != password2:
                messages.error(request, 'Passwords do not match.')
                return redirect('employee_edit', user_id=user.id)

            # ─── Validate password strength ───
            from django.contrib.auth.password_validation import validate_password
            from django.core.exceptions import ValidationError
            try:
                validate_password(password1, user=user)
            except ValidationError as e:
                for err in e.messages:
                    messages.error(request, err)
                return redirect('employee_edit', user_id=user.id)

            user.set_password(password1)
            
        user.save()

        profile.full_name = request.POST.get('full_name')
        profile.date_of_birth = request.POST.get('date_of_birth') or None
        profile.date_of_joining = request.POST.get('date_of_joining') or None
        profile.designation = request.POST.get('designation', '')
        profile.department = request.POST.get('department', '')
        profile.phone = request.POST.get('phone', '')
        profile.address = request.POST.get('address', '')
        profile.attendance_type = request.POST.get('attendance_type')
        profile.role = request.POST.get('role', 'employee')

        # ─── Security: validate office_location belongs to same company ───
        office_id = request.POST.get('office_location')
        if office_id:
            if request.user.is_superuser:
                office_ok = OfficeLocation.objects.filter(id=office_id).exists()
            else:
                office_ok = OfficeLocation.objects.filter(
                    id=office_id, company=company
                ).exists()
            profile.office_location_id = office_id if office_ok else None
        else:
            profile.office_location_id = None

        # ─── Security: validate manager belongs to same company ───
        manager_id = request.POST.get('manager')
        if manager_id:
            if request.user.is_superuser:
                manager_ok = EmployeeProfile.objects.filter(id=manager_id).exists()
            else:
                manager_ok = EmployeeProfile.objects.filter(
                    id=manager_id, company=company
                ).exists()
            profile.manager_id = manager_id if manager_ok else None
        else:
            profile.manager_id = None

        # ─── Security: validate shift belongs to same company ───
        shift_id = request.POST.get('shift')
        if shift_id:
            if request.user.is_superuser:
                shift_ok = Shift.objects.filter(id=shift_id).exists()
            else:
                shift_ok = Shift.objects.filter(
                    id=shift_id, company=company
                ).exists()
            profile.shift_id = shift_id if shift_ok else None
        else:
            profile.shift_id = None                # ← was `profile.shift = None`

        profile.save()

        # ─── Role → Group sync ───
        from django.contrib.auth.models import Group
        role = request.POST.get('role', 'employee')
        user.groups.clear()   # clean slate
        if role == 'manager':
            grp, _ = Group.objects.get_or_create(name='Manager')
            user.groups.add(grp)
        elif role == 'hr_admin':
            grp, _ = Group.objects.get_or_create(name='HR Admin')
            user.groups.add(grp)

        messages.success(request, f'Employee {profile.full_name} updated successfully.')
        return redirect('employee_list')

    # ─── Company-scoped dropdown data ───
    shifts = get_company_filtered(request, Shift.objects.all()).order_by('name')
    offices = get_company_filtered(
        request, OfficeLocation.objects.all()
    ).filter(is_active=True)

    # Only managers from the SAME company can be assigned
    all_managers = get_company_filtered(
        request,
        EmployeeProfile.objects.filter(
            role__in=['manager', 'hr_admin'],
            is_active=True,                    # ← ADD
        )
    ).order_by('full_name')

    context = {
        'employee_user': user,
        'profile': profile,
        'action': 'Edit',
        'shifts': shifts,
        'offices': offices,
        'all_managers': all_managers,
    }
    return render(request, 'employee_form.html', context)

        

@login_required
@hr_admin_required
@company_required
def employee_delete(request, user_id):
    from .utils import get_user_company
    from django.utils import timezone
    from datetime import date as _date_cls

    # ─── Security: ownership check ───
    if request.user.is_superuser:
        employee = get_object_or_404(User, id=user_id)
    else:
        company = get_user_company(request)
        employee = get_object_or_404(User, id=user_id, profile__company=company)

    if request.method == 'POST':
        if request.user == employee:
            messages.error(request, 'You cannot delete your own account!')
            return redirect('employee_list')

        # ─── Parse termination date from form (fallback: today) ───
        term_date_str = request.POST.get('termination_date', '').strip()
        term_date = None
        if term_date_str:
            try:
                term_date = _date_cls.fromisoformat(term_date_str)
            except ValueError:
                term_date = None
        if not term_date:
            term_date = timezone.localdate()

        today = timezone.localdate()
        profile = getattr(employee, 'profile', None)

        # ─── Validate: not before DOJ, not in the future ───
        if profile and profile.date_of_joining and term_date < profile.date_of_joining:
            messages.error(
                request,
                f'Termination date ({term_date}) cannot be before '
                f'the joining date ({profile.date_of_joining}).'
            )
            return redirect('employee_delete', user_id=employee.id)

        if term_date > today:
            messages.error(
                request,
                f'Termination date ({term_date}) cannot be in the future.'
            )
            return redirect('employee_delete', user_id=employee.id)

        # ─── SOFT DELETE (never hard-delete) ───
        if profile:
            profile.is_active = False
            profile.terminated_at = term_date
            profile.save(update_fields=['is_active', 'terminated_at'])

        employee.is_active = False
        employee.save(update_fields=['is_active'])

        emp_id = profile.employee_id if profile else employee.username
        messages.success(
            request,
            f'Employee {emp_id} terminated on {term_date}. '
            f'Their ID is retired and will not be reused.'
        )
        return redirect('employee_list')

    return render(request, 'employee_confirm_delete.html', {
        'employee': employee,
        'today': timezone.localdate(),
    })


# ---------- Employee Detail ----------
@login_required
@hr_admin_required
@company_required
def employee_detail(request, user_id):
    from .utils import get_user_company
    
    if request.user.is_superuser:
        employee_user = get_object_or_404(User, id=user_id)
    else:
        company = get_user_company(request)
        employee_user = get_object_or_404(User, id=user_id, profile__company=company)
    
    profile = get_object_or_404(EmployeeProfile, user=employee_user)
    
    today = date.today()
    attendances = Attendance.objects.filter(
        user=employee_user,
        date__year=today.year,
        date__month=today.month
    )

    # Correct: elapsed working days (respects DOJ, termination, shift, holidays)
    _emp_last_num = monthrange(today.year, today.month)[1]
    _emp_first_day = date(today.year, today.month, 1)
    _emp_last_day = date(today.year, today.month, _emp_last_num)
    total_days = get_elapsed_working_days(
        employee_user, today.year, today.month, _emp_first_day, _emp_last_day
    )

    present = attendances.filter(status='Present').count()
    half_day = attendances.filter(status='Half-Day').count()
    explicit_absent = attendances.filter(status='Absent').count()
    missing_checkout = attendances.filter(status='Missing Checkout').count()
    weekend_work = attendances.filter(status__in=['Weekend Work', 'Holiday Work']).count()
    under_review = attendances.filter(status='Under Review').count()

    weighted_present = present + (half_day * 0.5)
    _non_absent = int(weighted_present) + missing_checkout + weekend_work + under_review + explicit_absent
    _implicit_absent = max(0, total_days - _non_absent)
    absent = explicit_absent + _implicit_absent
    
    from .utils import get_leave_balance
    leave_types = LeaveType.objects.filter(is_active=True, company=profile.company)
    leave_balance = []
    for lt in leave_types:
        _bal = get_leave_balance(employee_user, lt)
        leave_balance.append({
            'leave_type':   lt,
            'total':        _bal['total'],
            'used':         _bal['used'],
            'pending':      _bal['pending'],
            'available':    _bal['available'],
            'carried_in':   _bal['carried_in'],
            'is_unlimited': _bal['is_unlimited'],
        })
    
    context = {
        'employee_user': employee_user,
        'profile': profile,
        'total_days': total_days,
        'present': present,
        'absent': absent,
        'half_day': half_day,
        'missing_checkout': missing_checkout,
        'weekend_work': weekend_work,
        'leave_balance': leave_balance,
        'month_name': today.strftime('%B %Y'),
    }
    return render(request, 'employee_detail.html', context)


# ---------- Leave Types ----------



@login_required
@hr_admin_required
@company_required
def leave_type_list(request):
    from .utils import get_company_filtered
    
    types = get_company_filtered(
        request,
        LeaveType.objects.all()
    ).order_by('name')
    
    return render(request, 'leave_type_list.html', {'leave_types': types})
        
    


@login_required
@hr_admin_required
@company_required
def leave_type_create(request):
    from .utils import get_user_company
    
    if request.method == 'POST':
        name = request.POST.get('name')
        days = request.POST.get('days_allowed')
        
        if name and days:
            # Get the current user's company
            company = get_user_company(request)
            
            # Superuser must select a company explicitly
            if request.user.is_superuser and not company:
                company_id = request.POST.get('company')
                if company_id:
                    from .models import Company
                    company = Company.objects.filter(id=company_id).first()
            
            # ── carry-forward fields ──
            _cf_max_raw = request.POST.get('max_carry_forward')
            _cf_max = None
            try:
                _cf_max = int(_cf_max_raw) if _cf_max_raw and _cf_max_raw.strip() else None
            except (ValueError, TypeError):
                _cf_max = None

            LeaveType.objects.create(
                name=name,
                days_allowed=days,
                company=company,
                is_paid='is_paid' in request.POST,
                carry_forward='carry_forward' in request.POST,
                max_carry_forward=_cf_max,
                is_unlimited='is_unlimited' in request.POST,
            )
            messages.success(request, 'Leave type created.')
            return redirect('leave_type_list')
        else:
            messages.error(request, 'All fields required.')
    
    # For superuser, pass the company list so they can choose
    context = {'action': 'Create'}
    if request.user.is_superuser:
        from .models import Company
        context['companies'] = Company.objects.all()
    
    return render(request, 'leave_type_form.html', context)


@login_required
@hr_admin_required
@company_required
def leave_type_edit(request, pk):
    from .utils import get_company_filtered
    
    leave_type = get_object_or_404(LeaveType, id=pk)
    
    # Security: verify ownership
    if not request.user.is_superuser:
        if leave_type.company != request.user_company:
            messages.error(request, 'You do not have permission to edit this leave type.')
            return redirect('leave_type_list')
    
    if request.method == 'POST':
        # ── carry-forward fields ──
        _cf_max_raw = request.POST.get('max_carry_forward')
        _cf_max = None
        try:
            _cf_max = int(_cf_max_raw) if _cf_max_raw and _cf_max_raw.strip() else None
        except (ValueError, TypeError):
            _cf_max = None

        leave_type.name = request.POST.get('name')
        leave_type.days_allowed = request.POST.get('days_allowed')
        leave_type.is_active = 'is_active' in request.POST
        leave_type.is_paid = 'is_paid' in request.POST
        leave_type.carry_forward = 'carry_forward' in request.POST
        leave_type.max_carry_forward = _cf_max
        leave_type.is_unlimited = 'is_unlimited' in request.POST 
        leave_type.save()
        messages.success(request, 'Leave type updated.')
        return redirect('leave_type_list')
        
    return render(request, 'leave_type_form.html', {'action': 'Edit', 'leave_type': leave_type})


@login_required
@hr_admin_required
@company_required
def leave_type_delete(request, pk):
    from .utils import get_user_company
    
    # Ownership check
    if request.user.is_superuser:
        leave_type = get_object_or_404(LeaveType, id=pk)
    else:
        leave_type = get_object_or_404(
            LeaveType, id=pk, company=get_user_company(request)
        )
    
    if request.method == 'POST':
        leave_type.delete()
        messages.success(request, 'Leave type deleted.')
        return redirect('leave_type_list')
    return render(request, 'leave_type_confirm_delete.html', {'leave_type': leave_type})


# ---------- Holidays ----------
@login_required
@hr_admin_required
@company_required
def holiday_list(request):
    from .utils import get_company_filtered
    # from .models import Holiday
    
    holidays = get_company_filtered(
        request, 
        Holiday.objects.all()
    ).order_by('date')
    
    return render(request, 'holiday_list.html', {'holidays': holidays})


@login_required
@hr_admin_required
@company_required
def holiday_create(request):
    from .utils import get_user_company
    
    if request.method == 'POST':
        name = request.POST.get('name')
        date_str = request.POST.get('date')
        if name and date_str:
            Holiday.objects.create(
                name=name, 
                date=date_str,
                company=get_user_company(request)   # <-- auto-assign
            )
            messages.success(request, 'Holiday added.')
            return redirect('holiday_list')
        else:
            messages.error(request, 'All fields required.')
    return render(request, 'holiday_form.html', {'action': 'Add'})


@login_required
@admin_or_hr_required
@company_required
def holiday_edit(request, pk):
    holiday = get_object_or_404(Holiday, id=pk)
    
    # Security: verify the holiday belongs to the user's company
    if not request.user.is_superuser:
        if holiday.company != request.user_company:
            messages.error(request, 'You do not have permission to edit this holiday.')
            return redirect('holiday_list')
    
    if request.method == 'POST':
        holiday.name = request.POST.get('name')
        holiday.date = request.POST.get('date')
        holiday.save()
        messages.success(request, 'Holiday updated.')
        return redirect('holiday_list')
    return render(request, 'holiday_form.html', {'action': 'Edit', 'holiday': holiday})


@login_required
@admin_or_hr_required
@company_required
def holiday_delete(request, pk):
    holiday = get_object_or_404(Holiday, id=pk)
    
    # Security: verify the holiday belongs to the user's company
    if not request.user.is_superuser:
        if holiday.company != request.user_company:
            messages.error(request, 'You do not have permission to delete this holiday.')
            return redirect('holiday_list')
    
    if request.method == 'POST':
        holiday.delete()
        messages.success(request, 'Holiday deleted.')
        return redirect('holiday_list')
    return render(request, 'holiday_confirm_delete.html', {'holiday': holiday})


# ---------- Employee Leave Dashboard ----------

@login_required
def employee_leaves(request):
    from .utils import get_leave_balance, get_comp_off_balance, get_active_comp_offs
    from .models import LateDeduction
    from django.db.models import Sum
    from datetime import date

    user = request.user
    tab = request.GET.get('tab', 'status')

    leave_types = get_company_filtered(
        request,
        LeaveType.objects.filter(is_active=True).exclude(name__iexact='Comp-Off')
    )
    leave_balance = []
    for lt in leave_types:
        info = get_leave_balance(user, lt)
        leave_balance.append({
            'leave_type':   lt,
            'total':        info['total'],
            'used':         info['used'],
            'pending':      info['pending'],
            'late_used':    info['late_used'],
            'available':    info['available'],
            'carried_in':   info['carried_in'],       # ← ADD
            'is_unlimited': info['is_unlimited'],     # ← ADD
        })

    filter_status = request.GET.get('filter', 'all')
    if filter_status == 'all':
        requests = LeaveRequest.objects.filter(user=user).order_by('-applied_on')
    else:
        requests = LeaveRequest.objects.filter(user=user, status=filter_status).order_by('-applied_on')

    holidays = get_company_filtered(request, Holiday.objects.all()).order_by('date')

    # ── Month selector for late-deductions tab ──
    today = date.today()
    try:
        sel_month = int(request.GET.get('month', today.month))
        sel_year  = int(request.GET.get('year',  today.year))
        if not (1 <= sel_month <= 12) or not (2000 <= sel_year <= 2100):
            raise ValueError
    except (TypeError, ValueError):
        sel_month, sel_year = today.month, today.year

    prev_month = sel_month - 1 if sel_month > 1 else 12
    prev_year  = sel_year if sel_month > 1 else sel_year - 1
    next_month = sel_month + 1 if sel_month < 12 else 1
    next_year  = sel_year if sel_month < 12 else sel_year + 1
    is_future  = (sel_year, sel_month) > (today.year, today.month)
    month_name = date(sel_year, sel_month, 1).strftime('%b %Y')

    # ── Employee's own late deduction transactions (month-scoped) ──
    profile = getattr(user, 'profile', None)
    if profile:
        base_qs = LateDeduction.objects.filter(
            employee=profile,
        ).exclude(status='CANCELLED')
    else:
        base_qs = LateDeduction.objects.none()

    # ── Comp-Off balance ──
    comp_off_balance = get_comp_off_balance(profile) if profile else 0
    comp_offs_active = list(get_active_comp_offs(profile)) if profile else []

    late_deductions = base_qs.filter(
        attendance_date__year=sel_year,
        attendance_date__month=sel_month,
    ).select_related('leave_type', 'payroll').order_by('-attendance_date')

    # ── Month summary ──
    def _sum(qs, field):
        return qs.aggregate(s=Sum(field))['s'] or 0

    leave_only  = late_deductions.filter(deduction_type='LEAVE')
    salary_only = late_deductions.filter(deduction_type='SALARY')

    month_summary = {
        'total_transactions': late_deductions.count(),
        'total_penalty_days': _sum(late_deductions, 'penalty_days'),
        'leave_days':         _sum(leave_only, 'leave_days'),
        'lop_days':           _sum(salary_only, 'lop_days'),
        'salary_amount':      _sum(salary_only, 'salary_amount'),
        'applied_count':      late_deductions.filter(status='APPLIED').count(),
        'pending_count':      late_deductions.filter(status='PENDING_PAYROLL').count(),
        'processed_count':    late_deductions.filter(status='PROCESSED').count(),
    }

    context = {
        'tab': tab,
        'leave_balance': leave_balance,
        'requests': requests,
        'holidays': holidays,
        'comp_off_balance': comp_off_balance,
        'comp_offs_active': comp_offs_active,
        'filter_status': filter_status,
        'late_deductions': late_deductions,
        'month_summary': month_summary,
        'sel_month': sel_month,
        'sel_year': sel_year,
        'month_name': month_name,
        'prev_month': prev_month,
        'prev_year': prev_year,
        'next_month': next_month,
        'next_year': next_year,
        'is_future': is_future,
        'today': today,
    }
    return render(request, 'employee_leaves.html', context)


# ---------- Apply for Leave ----------
@login_required
def leave_apply(request):
    if request.method == 'POST':
        leave_type_id = request.POST.get('leave_type')
        is_half_day = request.POST.get('is_half_day') == 'on'
        half_day_session = request.POST.get('half_day_session')
        start_date = request.POST.get('start_date')
        end_date = request.POST.get('end_date') if not is_half_day else start_date
        reason = request.POST.get('reason')
        attachment = request.FILES.get('attachment')

        if not leave_type_id or not start_date or not reason:
            messages.error(request, 'Please fill in all required fields.')
            return redirect('leave_apply')

        from .utils import get_leave_balance
        leave_type = get_object_or_404(LeaveType, id=leave_type_id)
        _bal = get_leave_balance(request.user, leave_type)
        available = _bal['available']
        is_unlimited = _bal.get('is_unlimited', False)

        requested_days = 0.5 if is_half_day else (date.fromisoformat(end_date) - date.fromisoformat(start_date)).days + 1

        # ✅ FIX 1 — skip balance check when unlimited (available is None)
        if not is_unlimited and requested_days > available:
            messages.error(request, f'You only have {available} days available for {leave_type.name}.')
            return redirect('leave_apply')

        overlapping = LeaveRequest.objects.filter(
            user=request.user,
            leave_type=leave_type,
            status__in=['Pending', 'Approved'],
            start_date__lte=end_date,
            end_date__gte=start_date
        ).exists()
        if overlapping:
            messages.error(request, 'You already have a pending or approved leave in this period.')
            return redirect('leave_apply')

        # ✅ FIX: Get company from user profile
        company = get_user_company(request)
        if not company:
            messages.error(request, 'Your account is not linked to a company. Please contact HR.')
            return redirect('dashboard')

        leave_request = LeaveRequest.objects.create(
            user=request.user,
            company=company,
            leave_type=leave_type,
            is_half_day=is_half_day,
            half_day_session=half_day_session if is_half_day else '',
            start_date=start_date,
            end_date=end_date,
            reason=reason,
            attachment=attachment,
            status='Pending'
        )

        # ─── Route to correct approver(s) ───
        from .approval_utils import notify_approvers

        profile = getattr(request.user, 'profile', None)
        full_name = (profile.full_name if profile else '') or request.user.username
        emp_id = (profile.employee_id if profile else '') or '—'

        msg = (
            f"Leave Request — {full_name} ({emp_id}) "
            f"has requested {leave_type.name} "
            f"from {date.fromisoformat(str(start_date)).strftime('%d %b')} "
            f"to {date.fromisoformat(str(end_date)).strftime('%d %b %Y')}."
        )

        approvers, self_approved = notify_approvers(
            request=request,
            company=company,
            msg=msg,
            obj=leave_request,
            related_type='leaverequest',
        )
        # ─── NEW: notify employees selected in "Notify Employees" field ───
        notify_ids = request.POST.getlist('notify_employees')
        if notify_ids:
            from django.contrib.auth.models import User as _User
            from .models import Notification

            notified_users = _User.objects.filter(
                id__in=notify_ids,
                profile__company=company,
                is_active=True,
                profile__terminated_at__isnull=True,
            ).exclude(id=request.user.id)

            if notified_users.exists():
                leave_request.notify_employees.set(notified_users)

                for _u in notified_users:
                    try:
                        _sd_fmt = date.fromisoformat(str(start_date)).strftime('%d %b')
                        _ed_fmt = date.fromisoformat(str(end_date)).strftime('%d %b %Y')
                    except (ValueError, TypeError):
                        _sd_fmt, _ed_fmt = start_date, end_date

                    Notification.objects.create(
                        user=_u,
                        company=company,
                        message=(
                            f"{full_name} ({emp_id}) has applied for "
                            f"{leave_type.name} from {_sd_fmt} to {_ed_fmt}. "
                            f"You've been notified about this leave."
                        ),
                        notification_type='info',
                        related_object_type='leaverequest',
                        related_object_id=leave_request.id,
                        is_read=False,
                    )


        if self_approved:
            messages.success(
                request,
                "Leave request auto-approved as Company Owner (flagged for audit)."
            )
        else:
            messages.success(request, 'Leave request submitted successfully.')

        return redirect('employee_leaves')

    # ── GET: show the form ──
    leave_types = get_company_filtered(
        request,
        LeaveType.objects.filter(is_active=True)
    )

    from .utils import get_leave_balance

    leave_types_with_balance = []
    for lt in leave_types:
        try:
            _bal = get_leave_balance(request.user, lt)
            bal = _bal['available']
            is_unlimited = _bal.get('is_unlimited', False)
        except Exception:
            bal = lt.days_allowed or 0
            is_unlimited = False

        # ✅ FIX 2 — pass is_unlimited to the template
        leave_types_with_balance.append({
            'lt': lt,
            'balance': bal,
            'is_unlimited': is_unlimited,
        })

    return render(request, 'leave_apply.html', {
        'leave_types': leave_types_with_balance,
    })

# ---------- Admin Leave Approvals ----------
@login_required
@admin_or_hr_required
@company_required
def admin_leaves(request):
    from .utils import get_company_filtered
    from .roles import get_role

    user = request.user
    profile = getattr(user, 'profile', None)
    role = get_role(user)
    company = get_user_company(request) if not user.is_superuser else None

    # ── Build a base queryset for each status, scoped by role ──
    def scope_qs(status):
        if user.is_superuser:
            return LeaveRequest.objects.filter(status=status)

        base = LeaveRequest.objects.filter(
            status=status,
            company=company,
        ).exclude(user=user)          # ← never own leaves

        if role == 'company_owner':
            # Company Owner sees everything in company except own
            return base

        if role == 'hr_admin':
            # HR Admin sees employees + managers only
            return base.filter(
                user__profile__role__in=['employee', 'manager']
            )

        if role == 'manager':
            team_ids = EmployeeProfile.objects.filter(
                manager=profile
            ).values_list('user_id', flat=True)
            return base.filter(user_id__in=team_ids)

        return LeaveRequest.objects.none()

    context = {
        'pending_leaves':  scope_qs('Pending').order_by('-applied_on'),
        'approved_leaves': scope_qs('Approved').order_by('-applied_on'),
        'rejected_leaves': scope_qs('Rejected').order_by('-applied_on'),
    }
    return render(request, 'admin_leaves.html', context)





@login_required
@admin_or_hr_required
@company_required
def leave_approve(request, leave_id):
    from .utils import get_user_company
    
    # ✅ Company-scoped fetch
    if request.user.is_superuser:
        leave = get_object_or_404(LeaveRequest, id=leave_id)
    else:
        leave = get_object_or_404(
            LeaveRequest, 
            id=leave_id, 
            company=get_user_company(request)
        )
    
    if not can_approve_request(request.user, leave):
        messages.error(request, 'You are not authorized to approve this request.')
        return redirect('admin_leaves')
    
    if request.method == 'POST':
        comment = request.POST.get('admin_comment', '')
        leave.status = 'Approved'
        leave.admin_comment = comment
        leave.save()

        # ✅ Mark related action-notifications as read
        Notification.objects.filter(
            related_object_type='leaverequest',
            related_object_id=leave.id,
            is_read=False,
        ).update(is_read=True)

        create_notification(
            leave.user,
            f"Your {leave.leave_type.name} leave request for {leave.start_date} to {leave.end_date} has been approved.",
            notification_type='info',
            related_object=leave
        )
        messages.success(request, 'Leave approved.')
        return redirect('admin_leaves')
    return render(request, 'leave_approve.html', {'leave': leave})


@login_required
@admin_or_hr_required
@company_required
def leave_reject(request, leave_id):
    from .utils import get_user_company
    
    if request.user.is_superuser:
        leave = get_object_or_404(LeaveRequest, id=leave_id)
    else:
        leave = get_object_or_404(
            LeaveRequest, 
            id=leave_id, 
            company=get_user_company(request)
        )
    
    if not can_approve_request(request.user, leave):
        messages.error(request, 'You are not authorized to reject this request.')
        return redirect('admin_leaves')
    
    if request.method == 'POST':
        reason = request.POST.get('rejection_reason')
        if not reason:
            messages.error(request, 'Please provide a rejection reason.')
            return redirect('leave_reject', leave_id=leave.id)
        leave.status = 'Rejected'
        leave.rejection_reason = reason
        leave.save()

        # ✅ Mark related action-notifications as read
        Notification.objects.filter(
            related_object_type='leaverequest',
            related_object_id=leave.id,
            is_read=False,
        ).update(is_read=True)

        create_notification(
            leave.user,
            f"Your {leave.leave_type.name} leave request for {leave.start_date} to {leave.end_date} has been rejected. Reason: {reason}",
            notification_type='info',
            related_object=leave
        )
        messages.success(request, 'Leave rejected.')
        return redirect('admin_leaves')
    return render(request, 'leave_reject.html', {'leave': leave})
    

# ---------- Team Attendance (Admin only) ----------


@login_required
@admin_or_hr_required
@company_required
def team_attendance(request):
    from .utils import get_company_filtered, get_user_company
    from django.core.paginator import Paginator
    from collections import defaultdict

    today = date.today()
    month = int(request.GET.get('month', today.month))
    year = int(request.GET.get('year', today.year))
    if month < 1 or month > 12: month = today.month
    if year < 2000 or year > 2100: year = today.year

    user = request.user

    # Base: company-scoped employees
    if user.is_superuser:
        employees = User.objects.filter(is_superuser=False).order_by('username')
    elif user.groups.filter(name='HR Admin').exists():
        company = get_user_company(request)
        employees = User.objects.filter(
            is_superuser=False, profile__company=company
        ).order_by('username')
    else:
        try:
            profile = user.profile
            team_ids = EmployeeProfile.objects.filter(
                manager=profile
            ).values_list('user_id', flat=True)
            employees = User.objects.filter(id__in=team_ids).order_by('username')
        except EmployeeProfile.DoesNotExist:
            employees = User.objects.none()

    attendances = get_company_filtered(
        request,
        Attendance.objects.filter(date__year=year, date__month=month)
    ).select_related('user')

    # Pre-group attendance by user_id — faster than nested scan
    att_by_user = defaultdict(list)
    for att in attendances:
        att_by_user[att.user_id].append(att)

    _, _team_last_num = monthrange(year, month)
    _team_first_day = date(year, month, 1)
    _team_last_day = date(year, month, _team_last_num)

    employee_data = []
    for emp in employees:
        emp_records = att_by_user.get(emp.id, [])

        # Correct: elapsed working days
        total_days = get_elapsed_working_days(
            emp, year, month, _team_first_day, _team_last_day
        )

        present = len([r for r in emp_records if r.status == 'Present'])
        half_day = len([r for r in emp_records if r.status == 'Half-Day'])
        explicit_absent = len([r for r in emp_records if r.status == 'Absent'])
        missing_checkout = len([r for r in emp_records if r.status == 'Missing Checkout'])
        weekend_work = len([r for r in emp_records if r.status in ('Weekend Work', 'Holiday Work')])
        under_review = len([r for r in emp_records if r.status == 'Under Review'])

        weighted_present = present + (half_day * 0.5)
        _non_absent = int(weighted_present) + missing_checkout + weekend_work + under_review + explicit_absent
        _implicit_absent = max(0, total_days - _non_absent)
        absent = explicit_absent + _implicit_absent

        percentage = int((weighted_present / total_days) * 100) if total_days > 0 else 0

        profile = getattr(emp, 'profile', None)
        shift_name = profile.shift.name if profile and profile.shift else '—'
        shift_timing = ''
        if profile and profile.shift:
            start = profile.shift.start_time.strftime('%I:%M %p')
            end = profile.shift.end_time.strftime('%I:%M %p')
            shift_timing = f"{start} – {end}"

        employee_data.append({
            'employee': emp,
            'records': emp_records,
            'total_days': total_days,
            'present': present,
            'absent': absent,
            'half_day': half_day,
            'percentage': percentage,
            'shift_name': shift_name,
            'shift_timing': shift_timing,
        })

    # ─── Pagination — 10 per page ───
    paginator = Paginator(employee_data, 10)
    page_obj = paginator.get_page(request.GET.get('page', 1))

    prev_month = month - 1 if month > 1 else 12
    prev_year = year if month > 1 else year - 1
    next_month = month + 1 if month < 12 else 1
    next_year = year if month < 12 else year + 1
    next_disabled = (year == today.year and month == today.month)

    # Preserve ?month=&year= across page clicks
    qp = request.GET.copy()
    qp.pop('page', None)
    extra_query = '&' + qp.urlencode() if qp else ''

    context = {
        'employee_data': page_obj,           # template iterates this
        'page_obj': page_obj,                # for page-links
        'extra_query': extra_query,
        'selected_month_name': date(year, month, 1).strftime('%B %Y'),
        'month': month,
        'year': year,
        'prev_month': prev_month,
        'prev_year': prev_year,
        'next_month': next_month,
        'next_year': next_year,
        'next_disabled': next_disabled,
        'total_employees': employees.count(),
        'total_shown': len(employee_data),
    }
    return render(request, 'team_attendance.html', context)


@login_required
@hr_admin_required
@company_required
def attendance_report(request):
    from .utils import get_company_filtered
    from django.contrib.auth.models import User
    from decimal import Decimal
    
    today = date.today()

    # Filter employees by company (superuser sees all, HR Admin sees own company)
    employees = get_company_filtered(
        request,
        User.objects.filter(is_superuser=False)
    ).order_by('username')

    month = int(request.GET.get('month', today.month))
    year = int(request.GET.get('year', today.year))

    if month < 1 or month > 12: month = today.month
    if year < 2000 or year > 2100: year = today.year

    # --- Determine end date for current month ---
    first_day = date(year, month, 1)
    _, last_day_num = monthrange(year, month)
    last_day_of_month = date(year, month, last_day_num)

    if year == today.year and month == today.month:
        end_date = today
    else:
        end_date = last_day_of_month

    # --- Filters ---
    department_filter = request.GET.get('department', '')
    employee_search = request.GET.get('employee', '')
    status_filter = request.GET.get('status', '')
    shift_filter = request.GET.get('shift', '')

    if department_filter:
        employees = employees.filter(profile__department__icontains=department_filter)
    if employee_search:
        employees = employees.filter(
            Q(username__icontains=employee_search) |
            Q(profile__full_name__icontains=employee_search)
        )

    # --- Get attendances (limited to end_date) — COMPANY FILTERED ---
    attendances = get_company_filtered(
        request,
        Attendance.objects.filter(
            date__year=year,
            date__month=month,
            date__lte=end_date
        )
    ).select_related('user', 'shift')

    # --- Get leaves (limited to end_date) — COMPANY FILTERED ---
    all_leaves = get_company_filtered(
        request,
        LeaveRequest.objects.filter(
            status='Approved',
            start_date__lte=end_date,
            end_date__gte=first_day
        )
    ).select_related('user')

    # --- Shifts (company filtered) ---
    all_shifts = get_company_filtered(request, Shift.objects.all()).order_by('name')

    # --- Departments (company filtered) ---
    distinct_departments = get_company_filtered(
        request,
        EmployeeProfile.objects.all()
    ).values_list('department', flat=True).distinct().order_by('department')
    departments = [d for d in distinct_departments if d]

    employee_data = []
    total_working_days = 0
    total_present = 0
    total_absent = 0
    total_half = 0
    total_leave = 0
    total_late = 0
    total_overtime_minutes = 0

    for emp in employees:
        _profile_emp = getattr(emp, 'profile', None)

        emp_records = attendances.filter(user=emp)

        # Filter out dates before DOJ
        if _profile_emp and _profile_emp.date_of_joining:
            emp_records = emp_records.filter(date__gte=_profile_emp.date_of_joining)

        # Filter out dates after termination
        if _profile_emp and _profile_emp.terminated_at:
            emp_records = emp_records.filter(date__lte=_profile_emp.terminated_at)

        emp_leaves = [l for l in all_leaves if l.user == emp]

        present = emp_records.filter(
            status='Present'
        ).count()
        _absent_rows = emp_records.filter(status__in=['Absent', 'Missing Checkout', 'Under Review']).count()
        absent = _absent_rows  # will be recomputed after working_days is known
        half_day = emp_records.filter(status='Half-Day').count()

        leave_days = 0
        for leave in emp_leaves:
            start = max(leave.start_date, first_day)
            end = min(leave.end_date, end_date)
            leave_days += (end - start).days + 1

        profile = getattr(emp, 'profile', None)
        shift = profile.shift if profile else None

        if shift_filter and shift_filter != 'all':
            if not shift or shift.id != int(shift_filter):
                continue

        late_days = 0
        early_out_days = 0
        overtime_minutes = 0

        daily_records = []

        for att in emp_records.order_by('date'):
            st = (att.status or '').strip()

            # 1. Check-in exists, no check-out → ALWAYS Missing Checkout
            if att.check_in_time and not att.check_out_time:
                status_label = 'Missing Checkout'
            # 2. Flow states that always override
            elif st in ('Under Review', 'On Leave'):
                status_label = st
            # 3. Both times exist → trust DB (clock_out saved it)
            elif att.check_in_time and att.check_out_time:
                if st == 'Half-Day':
                    status_label = 'Half Day'
                elif st in ('Present', 'Absent', 'Weekend Work', 'Holiday Work'):
                    status_label = st
                else:
                    status_label = 'Present'
            # 4. No check-in at all
            else:
                status_label = 'Absent' if st == 'Absent' or not st else st

            # ─── Historical shift for this attendance row ───
            day_shift = att.shift if att.shift else shift

            if att.check_in_time and day_shift:
                shift_start = timezone.make_aware(datetime.combine(att.date, day_shift.start_time))
                _grace = int(getattr(day_shift, 'grace_period', 0) or 0)
                _threshold = shift_start + timedelta(minutes=_grace)
                if att.check_in_time > _threshold:
                    late_days += 1
                    # DO NOT override status_label — the template shows the +Nm badge separately

            if att.check_in_time and att.check_out_time and day_shift:
                shift_end = get_shift_end_dt(att.date, day_shift)

                if att.check_out_time < shift_end:
                    early_out_days += 1
                    if status_label == 'Present':
                        status_label = 'Early Out'

                ot_minutes = 0
                if att.check_out_time > shift_end and day_shift.overtime_allowed:
                    overtime_seconds = (att.check_out_time - shift_end).total_seconds()
                    ot_minutes = int(overtime_seconds // 60)

                    # Apply minimum OT threshold
                    _min_ot = int(getattr(day_shift, 'min_overtime_minutes', 0) or 0)
                    if ot_minutes < _min_ot:
                        ot_minutes = 0

                    # Cap at daily limit
                    if ot_minutes > 0 and day_shift.overtime_limit:
                        limit_minutes = int(day_shift.overtime_limit * 60)
                        if ot_minutes > limit_minutes:
                            ot_minutes = limit_minutes

                overtime_minutes += ot_minutes

            hours_str = '--'
            if att.check_in_time and att.check_out_time:
                diff = att.check_out_time - att.check_in_time
                h = diff.seconds // 3600
                m = (diff.seconds % 3600) // 60
                hours_str = f"{h}h {m}m"

            if status_filter and status_filter != 'all' and status_filter != status_label:
                continue

            daily_records.append({
                'date': att.date,
                'shift': day_shift.name if day_shift else '—',
                'in_time': timezone.localtime(att.check_in_time).strftime('%I:%M %p') if att.check_in_time else '--:--',
                'out_time': timezone.localtime(att.check_out_time).strftime('%I:%M %p') if att.check_out_time else '--:--',
                'hours': hours_str,
                'status': status_label,
                'is_late': att.late_minutes and att.late_minutes > 0,
                'late_minutes': att.late_minutes or 0,
            })

        # Skip employee if status filter is on and no records match
        if status_filter and status_filter != 'all' and not daily_records:
            continue

        # Compute working_days from shift weekday flags (matches detail view)
        if shift:
            working_days = 0
            _today = date.today()
            _d = first_day
            while _d <= end_date:
                if _d <= _today:
                    doj_ok = not (profile and profile.date_of_joining and _d < profile.date_of_joining)
                    term_ok = not (profile and profile.terminated_at and _d > profile.terminated_at)
                    if doj_ok and term_ok:
                        _wd = ['mon','tue','wed','thu','fri','sat','sun'][_d.weekday()]
                        if getattr(shift, _wd, False):
                            working_days += 1
                _d += timedelta(days=1)
        else:
            working_days = present + half_day + leave_days

        # Add pure-absent days (working days with no attendance row and no leave)
        _no_row_absent = max(
            0,
            working_days - present - half_day - leave_days - _absent_rows
        )
        absent = _absent_rows + _no_row_absent

        if working_days > 0:
            _raw_rate = (present / working_days) * 100
            rate = round(min(_raw_rate, 100), 1)
        else:
            rate = 0

        total_working_days += working_days
        total_present += present
        total_absent += absent
        total_half += half_day
        total_leave += leave_days
        total_late += late_days
        total_overtime_minutes += overtime_minutes

        # ── Weighted present + absent day-units (matches payslip convention) ──
        _half_units_display = Decimal(str(half_day)) * Decimal('0.5')
        _present_weighted_display = Decimal(str(present)) + _half_units_display
        _absent_day_units_display = max(
            Decimal('0'),
            Decimal(str(working_days)) - _present_weighted_display - Decimal(str(leave_days))
        )

        employee_data.append({
            'employee': emp,
            'records': daily_records,
            'present': present,
            'absent': absent,
            'present_weighted': float(_present_weighted_display),
            'absent_day_units': float(_absent_day_units_display),
            'half_day': half_day,
            'leave_days': leave_days,
            'working_days': working_days,
            'late_days': late_days,
            'early_out_days': early_out_days,
            'rate': rate,
            'shift': shift.name if shift else '—',
            'department': profile.department if profile else '—',
        })

    total_ot_hours = total_overtime_minutes // 60
    total_ot_minutes = total_overtime_minutes % 60
    total_ot_formatted = f"{total_ot_hours}h {total_ot_minutes}m" if total_overtime_minutes > 0 else "0h 0m"

    # ---------- PDF DOWNLOAD ----------
    if request.GET.get('download') == 'pdf':
        from .utils import get_employee_attendance_for_pdf
        from reportlab.lib.pagesizes import A4
        from reportlab.platypus import SimpleDocTemplate, Paragraph, Spacer, Table, TableStyle, PageBreak
        from reportlab.lib import colors
        from reportlab.lib.styles import getSampleStyleSheet, ParagraphStyle
        from reportlab.lib.units import inch, cm
        from io import BytesIO
        from django.http import FileResponse

        download_type = request.GET.get('download_type', 'all')
        employee_id = request.GET.get('employee_id')

        pdf_employee_data = employee_data

        if download_type == 'single':
            if not employee_id:
                messages.error(request, 'Please select an employee.')
                return redirect('attendance_report')
            try:
                emp = get_company_filtered(
                    request,
                    User.objects.filter(id=employee_id)
                ).first()
                if not emp:
                    messages.error(request, 'Employee not found or you do not have access.')
                    return redirect('attendance_report')
                pdf_employee_data = [item for item in employee_data if item['employee'].id == emp.id]
                if not pdf_employee_data:
                    messages.error(request, 'Employee not found or you do not have access.')
                    return redirect('attendance_report')
            except Exception:
                messages.error(request, 'Employee not found.')
                return redirect('attendance_report')

        elif download_type == 'multiple':
            emp_ids = request.GET.getlist('employee_ids')
            if not emp_ids:
                messages.error(request, 'Please select at least one employee.')
                return redirect('attendance_report')
            pdf_employee_data = [
                item for item in employee_data
                if str(item['employee'].id) in emp_ids
            ]
            if not pdf_employee_data:
                messages.error(request, 'No matching employees found.')
                return redirect('attendance_report')

        if not pdf_employee_data:
            messages.error(request, 'No data available for the selected filters.')
            return redirect('attendance_report')

        buffer = BytesIO()
        first_day = date(year, month, 1)
        _, last_day_num = monthrange(year, month)
        last_day = date(year, month, last_day_num)

        if request.user.is_superuser:
            company = Company.objects.first()
        else:
            company = getattr(request, 'user_company', None)
        company_name = company.name if company else 'HRMS'

        doc = SimpleDocTemplate(buffer, pagesize=A4,
                                topMargin=0.5*inch, bottomMargin=0.5*inch,
                                leftMargin=0.5*inch, rightMargin=0.5*inch)
        styles = getSampleStyleSheet()
        normal_style = styles['Normal']
        heading_style = styles['Heading2']

        header_style = ParagraphStyle('HeaderStyle', parent=normal_style, fontSize=14, fontName='Helvetica-Bold', alignment=1, spaceAfter=6)
        subheader_style = ParagraphStyle('SubHeaderStyle', parent=normal_style, fontSize=12, alignment=1, spaceAfter=12)
        info_label_style = ParagraphStyle('InfoLabelStyle', parent=normal_style, fontSize=10, fontName='Helvetica-Bold')
        info_value_style = ParagraphStyle('InfoValueStyle', parent=normal_style, fontSize=10)
        summary_label_style = ParagraphStyle('SummaryLabelStyle', parent=normal_style, fontSize=9, fontName='Helvetica-Bold')
        summary_value_style = ParagraphStyle('SummaryValueStyle', parent=normal_style, fontSize=9)

        elements = []

        for idx, emp_data in enumerate(pdf_employee_data):
            if idx > 0:
                elements.append(PageBreak())

            emp = emp_data['employee']
            detailed = get_employee_attendance_for_pdf(emp, year, month, first_day, last_day)
            profile = detailed['profile']
            shift = detailed['shift']
            daily = detailed['daily_data']

            elements.append(Paragraph(company_name, header_style))
            elements.append(Paragraph("Attendance Report", subheader_style))
            month_name = first_day.strftime('%B %Y')
            elements.append(Paragraph(month_name, normal_style))
            elements.append(Spacer(1, 0.3*inch))

            info_data = [
                [
                    Paragraph(f"<b>Employee:</b> {profile.full_name if profile and profile.full_name else emp.username}", normal_style),
                    Paragraph(f"<b>Employee ID:</b> {profile.employee_id if profile else '—'}", normal_style),
                    Paragraph(f"<b>Department:</b> {profile.department if profile else '—'}", normal_style),
                ],
                [
                    Paragraph(f"<b>Designation:</b> {profile.designation if profile else '—'}", normal_style),
                    Paragraph(f"<b>Manager:</b> {profile.manager.full_name if profile and profile.manager else '—'}", normal_style),
                    Paragraph(f"<b>Shift:</b> {shift.name if shift else '—'}", normal_style),
                ],
                [
                    Paragraph(f"<b>Attendance Type:</b> {profile.get_attendance_type_display() if profile else '—'}", normal_style),
                    Paragraph("", normal_style),
                    Paragraph("", normal_style),
                ],
            ]
            col_widths = [doc.width / 3.0] * 3
            info_table = Table(info_data, colWidths=col_widths)
            info_table.setStyle(TableStyle([
                ('VALIGN', (0,0), (-1,-1), 'MIDDLE'),
                ('FONTSIZE', (0,0), (-1,-1), 9),
                ('LEFTPADDING', (0,0), (-1,-1), 4),
                ('RIGHTPADDING', (0,0), (-1,-1), 4),
                ('TOPPADDING', (0,0), (-1,-1), 3),
                ('BOTTOMPADDING', (0,0), (-1,-1), 3),
            ]))
            elements.append(info_table)
            elements.append(Spacer(1, 0.2*inch))

            elements.append(Paragraph("Daily Attendance", heading_style))
            table_data = [['Date', 'Day', 'Status', 'Check In', 'Check Out', 'Hours']]
            for day in daily:
                table_data.append([
                    day['date'].strftime('%d %b'),
                    day['day_name'],
                    day['status'],
                    day['check_in'] if day['check_in'] else '—',
                    day['check_out'] if day['check_out'] else '—',
                    day['working_hours'] if day['working_hours'] else '—'
                ])
            table = Table(table_data, colWidths=[1.8*cm, 1.8*cm, 2.2*cm, 2.5*cm, 2.5*cm, 2.5*cm])
            table.setStyle(TableStyle([
                ('BACKGROUND', (0,0), (-1,0), colors.grey),
                ('TEXTCOLOR', (0,0), (-1,0), colors.whitesmoke),
                ('ALIGN', (0,0), (-1,-1), 'CENTER'),
                ('FONTNAME', (0,0), (-1,0), 'Helvetica-Bold'),
                ('FONTSIZE', (0,0), (-1,0), 9),
                ('FONTSIZE', (0,1), (-1,-1), 8),
                ('BOTTOMPADDING', (0,0), (-1,0), 6),
                ('TOPPADDING', (0,0), (-1,-1), 4),
                ('BOTTOMPADDING', (0,1), (-1,-1), 4),
                ('GRID', (0,0), (-1,-1), 0.5, colors.lightgrey),
                ('ROWBACKGROUNDS', (0,1), (-1,-1), [colors.white, colors.lightgrey]),
            ]))
            elements.append(table)
            elements.append(Spacer(1, 0.3*inch))

            elements.append(Paragraph("Monthly Summary", heading_style))
            ot_hours = int(detailed['overtime_minutes'] // 60)
            ot_minutes = int(detailed['overtime_minutes'] % 60)
            overtime_str = f"{ot_hours}h {ot_minutes}m" if ot_minutes > 0 or ot_hours > 0 else "0h"

            _pres_w = emp_data.get('present_weighted', emp_data['present'])
            _abs_du = emp_data.get('absent_day_units', emp_data['absent'])
            _hd = emp_data['half_day']

            if _hd > 0:
                _pres_cell = Paragraph(
                    f"{_pres_w:g}<br/><font size='6' color='#64748b'>incl. {_hd} half-day</font>",
                    summary_value_style
                )
                _abs_cell = Paragraph(
                    f"{_abs_du:g}<br/><font size='6' color='#64748b'>incl. {_hd} half-day</font>",
                    summary_value_style
                )
            else:
                _pres_cell = Paragraph(f"{_pres_w:g}", summary_value_style)
                _abs_cell = Paragraph(f"{_abs_du:g}", summary_value_style)

            summary_data = [
                [Paragraph("Working Days:", summary_label_style), str(emp_data['working_days']),
                 Paragraph("Present:", summary_label_style), _pres_cell],
                [Paragraph("Absent:", summary_label_style), _abs_cell,
                 Paragraph("Leave:", summary_label_style), str(emp_data['leave_days'])],
                [Paragraph("Half Day:", summary_label_style), str(emp_data['half_day']),
                 Paragraph("Late Arrivals:", summary_label_style), str(emp_data['late_days'])],
                [Paragraph("Overtime:", summary_label_style), overtime_str,
                 Paragraph("Total Working Hours:", summary_label_style), detailed['total_working_hours']],
                [Paragraph("Average Working Hours:", summary_label_style), detailed['avg_working_hours'],
                 Paragraph("", summary_label_style), ""],
            ]
            summary_table = Table(summary_data, colWidths=[3*cm, 2.5*cm, 3*cm, 2.5*cm])
            summary_table.setStyle(TableStyle([
                ('VALIGN', (0,0), (-1,-1), 'MIDDLE'),
                ('FONTSIZE', (0,0), (-1,-1), 9),
                ('LEFTPADDING', (0,0), (-1,-1), 4),
                ('RIGHTPADDING', (0,0), (-1,-1), 4),
                ('TOPPADDING', (0,0), (-1,-1), 3),
                ('BOTTOMPADDING', (0,0), (-1,-1), 3),
                ('GRID', (0,0), (-1,-1), 0.5, colors.lightgrey),
            ]))
            elements.append(summary_table)
            elements.append(Spacer(1, 0.5*inch))

            local_now = timezone.localtime(timezone.now())
            footer_text = f"Generated on {local_now.strftime('%d %B %Y, %I:%M %p')} · Employee ID: {profile.employee_id if profile else 'N/A'}"
            elements.append(Paragraph(footer_text,
                                      ParagraphStyle('Footer', parent=normal_style, fontSize=7, alignment=1)))

        doc.build(elements)
        buffer.seek(0)

        month_name = first_day.strftime('%B_%Y')
        if download_type == 'single' and len(pdf_employee_data) == 1:
            emp = pdf_employee_data[0]['employee']
            emp_id = emp.profile.employee_id if emp.profile else f"EMP{emp.id:04d}"
            filename = f"attendance_{emp_id}_{month_name}.pdf"
        else:
            filename = f"attendance_{month_name}.pdf"

        return FileResponse(buffer, as_attachment=True, filename=filename)

    # ---------- CSV DOWNLOAD ----------
    if request.GET.get('download') == 'csv':
        download_type = request.GET.get('download_type', 'all')
        employee_id = request.GET.get('employee_id')

        if download_type == 'single':
            if not employee_id:
                messages.error(request, 'Please select an employee.')
                return redirect('attendance_report')

            single_user = get_company_filtered(
                request,
                User.objects.filter(id=employee_id)
            ).first()
            if not single_user:
                messages.error(request, 'Employee not found or you do not have access.')
                return redirect('attendance_report')

            filtered_data = [item for item in employee_data if item['employee'].id == single_user.id]
            if not filtered_data:
                messages.error(request, 'Employee not found or you do not have access.')
                return redirect('attendance_report')
            employee_data = filtered_data

        elif download_type == 'multiple':
            emp_ids = request.GET.getlist('employee_ids')
            if not emp_ids:
                messages.error(request, 'Please select at least one employee.')
                return redirect('attendance_report')
            employee_data = [
                item for item in employee_data
                if str(item['employee'].id) in emp_ids
            ]
            if not employee_data:
                messages.error(request, 'No matching employees found.')
                return redirect('attendance_report')

        if not employee_data:
            messages.error(request, 'No attendance data available for the selected month.')
            return redirect('attendance_report')

        month_name = date(year, month, 1).strftime('%B_%Y')

        dates = [first_day + timedelta(days=i) for i in range((end_date - first_day).days + 1)]
        date_headers = [d.strftime('%b %d') for d in dates]

        if download_type == 'single' and len(employee_data) == 1:
            emp = employee_data[0]['employee']
            emp_id = emp.employee_id if emp.employee_id else f"EMP{emp.id:04d}"
            filename = f"attendance_{emp_id}_{month_name}.csv"
        else:
            filename = f"attendance_{month_name}.csv"

        response = HttpResponse(content_type='text/csv')
        response['Content-Disposition'] = f'attachment; filename="{filename}"'

        writer = csv.writer(response)

        header = ['Employee ID', 'Employee Name', 'Department', 'Designation', 'Shift'] + date_headers + ['Present', 'Absent', 'Leave', 'Half Day', 'Late Arrivals', 'Overtime']
        writer.writerow(header)

        holidays = get_company_filtered(
            request,
            Holiday.objects.filter(date__gte=first_day, date__lte=end_date)
        ).values_list('date', flat=True)
        holidays = set(holidays)

        for emp_data in employee_data:
            emp = emp_data['employee']
            profile = emp.profile
            shift = emp.profile.shift if emp.profile and emp.profile.shift else None

            status_dict = {}
            for d in dates:
                if d in holidays:
                    status_dict[d] = 'H'
                elif shift:
                    day_name = d.strftime('%a').lower()[:3]
                    if not getattr(shift, day_name, False):
                        status_dict[d] = 'WO'
                else:
                    status_dict[d] = ''

            emp_att_records = get_company_filtered(
                request,
                Attendance.objects.filter(user=emp, date__gte=first_day, date__lte=end_date)
            ).select_related('shift')
            for att in emp_att_records:
                if att.status == 'Present':
                    status_dict[att.date] = 'P'
                elif att.status == 'Half-Day':
                    status_dict[att.date] = 'HD'

            emp_leave_requests = get_company_filtered(
                request,
                LeaveRequest.objects.filter(
                    user=emp, status='Approved',
                    start_date__lte=end_date, end_date__gte=first_day
                )
            )
            for leave in emp_leave_requests:
                start = max(leave.start_date, first_day)
                end = min(leave.end_date, end_date)
                for d in (start + timedelta(n) for n in range((end - start).days + 1)):
                    status_dict[d] = 'L'

            row = [
                profile.employee_id if profile else '',
                profile.full_name if profile and profile.full_name else emp.username,
                profile.department if profile else '',
                profile.designation if profile else '',
                shift.name if shift else '',
            ]

            for d in dates:
                status = status_dict.get(d)
                if status is None or status == '':
                    status = 'A'
                row.append(status)

            daily_statuses = row[5:]
            present_count = sum(1 for s in daily_statuses if s == 'P')
            absent_count  = sum(1 for s in daily_statuses if s == 'A')
            leave_count   = sum(1 for s in daily_statuses if s == 'L')
            half_count    = sum(1 for s in daily_statuses if s == 'HD')
            late_count    = emp_data.get('late_days', 0)

            # Working days = anything that isn't WO (weekly off) or H (holiday)
            working_days = sum(
                1 for s in daily_statuses if s in ('P', 'HD', 'A', 'L')
            )

            # Weighted (half-day = 0.5)
            from decimal import Decimal
            half_day_units   = Decimal(str(half_count)) * Decimal('0.5')
            present_weighted = Decimal(str(present_count)) + half_day_units
            absent_weighted  = max(
                Decimal('0'),
                Decimal(str(working_days))
                  - present_weighted
                  - Decimal(str(leave_count))
            )

            # ─── OT (per-day historical shift + min threshold) ───
            ot_minutes_total = 0
            for att in emp_att_records.filter(status='Present'):
                day_shift = att.shift if att.shift else shift
                if day_shift and att.check_in_time and att.check_out_time:
                    shift_end = timezone.make_aware(datetime.combine(att.date, day_shift.end_time))
                    if att.check_out_time > shift_end:
                        ot = int((att.check_out_time - shift_end).total_seconds() // 60)
                        _min_ot = int(getattr(day_shift, 'min_overtime_minutes', 0) or 0)
                        if ot < _min_ot:
                            ot = 0
                        if ot > 0 and day_shift.overtime_allowed:
                            if day_shift.overtime_limit:
                                ot = min(ot, int(day_shift.overtime_limit * 60))
                            ot_minutes_total += ot

            row.extend([
                float(present_weighted),          # 20.5
                float(absent_weighted),           # 1.5
                leave_count,
                half_count,                       # 3 (count) — see note below
                late_count,
                f"{int(ot_minutes_total//60)}h {int(ot_minutes_total%60)}m" if ot_minutes_total else "0h"
            ])
            writer.writerow(row)

        return response

    # ---------- Normal page rendering ----------
    prev_month = month-1 if month>1 else 12
    prev_year = year if month>1 else year-1
    next_month = month+1 if month<12 else 1
    next_year = year if month<12 else year+1
    next_disabled = (year==today.year and month==today.month)

    context = {
        'employee_data': employee_data,
        'today': today,
        'month_name': date(year, month, 1).strftime('%B %Y'),
        'month': month,
        'year': year,
        'prev_month': prev_month,
        'prev_year': prev_year,
        'next_month': next_month,
        'next_year': next_year,
        'next_disabled': next_disabled,
        'total_employees': employees.count(),
        'total_working_days': total_working_days,
        'total_present': total_present,
        'total_absent': total_absent,
        'total_leave': total_leave,
        'total_late': total_late,
        'total_overtime': total_ot_formatted,
        'departments': departments,
        'shifts': all_shifts,
        'department_filter': department_filter,
        'employee_search': employee_search,
        'status_filter': status_filter,
        'shift_filter': shift_filter,
    }
    return render(request, 'attendance_report.html', context)

# ---------- Employee Attendance Detail ----------
@login_required
@hr_admin_required
@company_required
def employee_attendance_detail(request, user_id):
    from .utils import get_user_company, get_company_filtered, is_weekend_for_shift

    # ─── Search redirect (company-scoped) ───
    search_query = request.GET.get('search')
    if search_query:
        employees_qs = get_company_filtered(
            request,
            User.objects.filter(is_superuser=False)
        )
        employee = employees_qs.filter(
            Q(username__icontains=search_query) |
            Q(profile__full_name__icontains=search_query)
        ).first()
        if employee:
            return redirect('employee_attendance_detail', user_id=employee.id)
        else:
            messages.warning(request, 'Employee not found.')

    # ─── Security: ownership check ───
    if request.user.is_superuser:
        employee = get_object_or_404(User, id=user_id)
    else:
        company = get_user_company(request)
        employee = get_object_or_404(
            User, id=user_id, profile__company=company
        )

    profile = get_object_or_404(EmployeeProfile, user=employee)

    today = date.today()
    month = int(request.GET.get('month', today.month))
    year = int(request.GET.get('year', today.year))
    if month < 1 or month > 12: month = today.month
    if year < 2000 or year > 2100: year = today.year

    first_day = date(year, month, 1)
    _, last_day_num = monthrange(year, month)
    last_day = date(year, month, last_day_num)

    shift = profile.shift if profile else None

    # ─── Attendance (company-filtered) — keyed by date ───
    attendances = get_company_filtered(
        request,
        Attendance.objects.filter(
            user=employee,
            date__year=year,
            date__month=month
        )
    ).order_by('date')
    att_dict = {a.date: a for a in attendances}

    # ─── Leaves (company-filtered) ───
    leaves = get_company_filtered(
        request,
        LeaveRequest.objects.filter(
            user=employee,
            status='Approved',
            start_date__lte=last_day,
            end_date__gte=first_day
        )
    )

    leave_days = {}
    for leave in leaves:
        cur = max(leave.start_date, first_day)
        end = min(leave.end_date, last_day)
        while cur <= end:
            leave_days[cur] = True
            cur += timedelta(days=1)

    # ─── Holidays ───
    holidays = get_company_filtered(
        request,
        Holiday.objects.filter(date__gte=first_day, date__lte=last_day)
    )
    holiday_days = {h.date: h.name for h in holidays}

    # ─── Iterate every day of the month ───
    daily_records = []
    present          = 0
    absent           = 0
    half_day         = 0
    late_days        = 0
    early_out_days   = 0
    missing_checkout = 0
    weekend_work     = 0
    holiday_work     = 0
    total_overtime_minutes = 0

    max_day = last_day_num
    if year == today.year and month == today.month:
        max_day = today.day

    # Respect join date
    join_date = profile.date_of_joining if profile else None
    start_day = 1
    if join_date and join_date.year == year and join_date.month == month:
        start_day = join_date.day
    elif join_date and (join_date.year > year or (join_date.year == year and join_date.month > month)):
        start_day = max_day + 1

    for day in range(start_day, max_day + 1):
        current_date = date(year, month, day)
        att = att_dict.get(current_date)
        day_shift = att.shift if (att and att.shift) else shift

        in_time   = '--:--'
        out_time  = '--:--'
        hours_str = '--'
        status_label = 'Absent'
        record_is_late      = False
        record_late_minutes = 0
        record_ot_minutes   = 0

        # ─── Determine working day / holiday for this date ───
        _day_attr    = ['mon', 'tue', 'wed', 'thu', 'fri', 'sat', 'sun'][current_date.weekday()]
        _is_work_day = getattr(day_shift, _day_attr, False) if day_shift else True
        _is_holiday  = current_date in holiday_days

        if att:
            st = (att.status or '').strip()

            # 1. Flow states that always override
            if st in ('Under Review', 'On Leave', 'Incomplete'):
                status_label = st
            # 2. Check-in exists, no check-out → ALWAYS Missing Checkout
            elif att.check_in_time and not att.check_out_time:
                status_label = 'Missing Checkout'
            # 3. Both check-in and check-out → trust DB (clock_out saved it)
            elif att.check_in_time and att.check_out_time:
                if st == 'Half-Day':
                    status_label = 'Half Day'
                elif st in ('Present', 'Absent', 'Late', 'Early Out'):
                    status_label = st
                else:
                    status_label = 'Present'
            # 4. No check-in at all → Absent
            else:
                status_label = 'Absent'

            # Context overrides (holiday / weekend / leave)
            if _is_holiday and st not in ('On Leave', 'Under Review'):
                status_label = 'Holiday Work'
            elif not _is_work_day and st not in ('On Leave', 'Under Review', 'Holiday Work'):
                status_label = 'Weekend Work'

            if current_date in leave_days and status_label == 'Absent':
                status_label = 'On Leave'

            # Format times
            if att.check_in_time:
                in_time = timezone.localtime(att.check_in_time).strftime('%I:%M %p')
            if att.check_out_time:
                out_time = timezone.localtime(att.check_out_time).strftime('%I:%M %p')

            if att.check_in_time and att.check_out_time:
                diff = att.check_out_time - att.check_in_time
                h = diff.seconds // 3600
                m = (diff.seconds % 3600) // 60
                hours_str = f"{h}h {m}m"

            # ─── Late / Early Out / Overtime — ONLY on working days ───
            if (att.check_in_time and att.check_out_time and shift
                    and _is_work_day and not _is_holiday):

                shift_start = timezone.make_aware(
                    datetime.combine(att.date, day_shift.start_time)
                )
                shift_end = timezone.make_aware(
                    datetime.combine(att.date, day_shift.end_time)
                )

                    # Late arrival (respecting shift grace period)
                _grace = int(day_shift.grace_period or 0)
                if att.check_in_time > shift_start + timedelta(minutes=_grace):
                    late_days += 1
                    record_is_late = True
                    late_sec = (att.check_in_time - shift_start).total_seconds()
                    record_late_minutes = int(late_sec // 60)

                # Early out
                if att.check_out_time < shift_end:
                    early_out_days += 1

                # Overtime (only if shift allows)
                if att.check_out_time > shift_end and day_shift.overtime_allowed:
                    ot_sec = (att.check_out_time - shift_end).total_seconds()
                    ot_min = int(ot_sec // 60)

                    # Minimum threshold — below this, ignore
                    _min_ot = int(getattr(day_shift, 'min_overtime_minutes', 0) or 0)
                    if ot_min < _min_ot:
                        ot_min = 0

                    if ot_min > 0 and day_shift.overtime_limit:
                        ot_min = min(ot_min, int(day_shift.overtime_limit * 60))

                    if ot_min > 0:
                        total_overtime_minutes += ot_min
                        record_ot_minutes = ot_min

            # ─── Stats (strict: only 'Present' counts) ───
            if status_label == 'Present':
                present += 1
            elif status_label == 'Missing Checkout':
                missing_checkout += 1
            elif status_label == 'Under Review':
                pass  # not counted as present
            elif status_label == 'Half Day':
                half_day += 1
            elif status_label == 'Weekend Work':
                weekend_work += 1
            elif status_label == 'Holiday Work':
                holiday_work += 1
            elif status_label == 'Absent':
                absent += 1

        else:
            # ─── No attendance row ───
            if current_date in leave_days:
                status_label = 'On Leave'
            elif current_date in holiday_days:
                status_label = 'Holiday'
            elif not _is_work_day:
                status_label = 'Weekend'
            elif current_date > today:
                status_label = 'Future'
            else:
                status_label = 'Absent'
                absent += 1

        # Format per-day OT
        if record_ot_minutes > 0:
            _oh, _om = divmod(record_ot_minutes, 60)
            _ot_str = f"{_oh}h {_om}m" if _oh else f"{_om}m"
        else:
            _ot_str = '—'

        daily_records.append({
            'date':         current_date,
            'shift':        day_shift.name if day_shift else '—',
            'in_time':      in_time,
            'out_time':     out_time,
            'hours':        hours_str,
            'status':       status_label,
            'is_late':      record_is_late,
            'late_minutes': record_late_minutes,
            'overtime':     _ot_str,
            'overtime_min': record_ot_minutes,
        })

    # ─── Sort — most recent date first ───
    daily_records.sort(key=lambda x: x['date'], reverse=True)

    # ─── Working days (respects join date + holidays + shift weekends) ───
    start_counting_from = first_day
    if join_date and join_date > first_day:
        start_counting_from = join_date

    working_days = 0
    elapsed_working_days = 0
    for n in range(last_day_num):
        d = date(year, month, n + 1)
        if d < start_counting_from:
            continue
        if d in holiday_days:
            continue
        if is_weekend_for_shift(d, shift):
            continue
        working_days += 1
        if d <= today:
            elapsed_working_days += 1

    leave_days_count = len(leave_days)

    # ─── Weighted present / absent (includes half-day) ───
    half_day_units   = Decimal(str(half_day)) * Decimal('0.5')
    present_weighted = Decimal(str(present)) + half_day_units
    absent_weighted  = max(
        Decimal('0'),
        Decimal(str(elapsed_working_days)) - present_weighted - Decimal(str(leave_days_count))
    )

    # ─── Rate ───
    rate = round((float(present_weighted) / elapsed_working_days) * 100, 1) if elapsed_working_days > 0 else 0

    ot_hours = total_overtime_minutes // 60
    ot_minutes = total_overtime_minutes % 60
    ot_formatted = f"{ot_hours}h {ot_minutes}m" if total_overtime_minutes > 0 else "—"

    # ─── Month navigation ───
    prev_month = month - 1 if month > 1 else 12
    prev_year = year if month > 1 else year - 1
    next_month = month + 1 if month < 12 else 1
    next_year = year if month < 12 else year + 1
    next_disabled = (year == today.year and month == today.month)

    all_employees = get_company_filtered(
        request,
        User.objects.filter(is_superuser=False)
    ).select_related('profile').order_by('username')

    context = {
        'employee': employee,
        'profile': profile,
        'daily_records': daily_records,
        'present': present,
        'absent': absent,
        'half_day': half_day,
        'leave_days': leave_days_count,
        'working_days': elapsed_working_days,
        'late_days': late_days,
        'early_out_days': early_out_days,
        'overtime': ot_formatted,
        'show_overtime':          bool(shift and shift.overtime_allowed),
        'rate': rate,
        'month': month,
        'year': year,
        'month_name': first_day.strftime('%B %Y'),
        'prev_month': prev_month,
        'prev_year': prev_year,
        'next_month': next_month,
        'next_year': next_year,
        'next_disabled': next_disabled,
        'shift': shift.name if shift else 'Not assigned',
        'today': today,
        'all_employees': all_employees,
        'search_query': search_query or '',
        'missing_checkout': missing_checkout,
        'weekend_work': weekend_work,
        'holiday_work': holiday_work,
        'present_weighted': present_weighted,
        'absent_weighted':  absent_weighted,
    }
    return render(request, 'employee_attendance_detail.html', context)
    
# ---------- Attendance Module (Dedicated Page) ----------
def minutes_to_time(minutes):
    if minutes == 0 or minutes is None:
        return "--:--"

    total = int(round(minutes))
    hours = (total // 60) % 24
    mins  = total % 60

    period = 'AM' if hours < 12 else 'PM'
    hours_12 = hours % 12
    if hours_12 == 0:
        hours_12 = 12

    return f"{hours_12:02d}:{mins:02d} {period}"



@login_required
def attendance_view(request):
    from .utils import is_weekend_for_shift

    user = request.user
    today = date.today()

    # ─── Employee's shift (for accurate weekend detection) ───
    employee_shift = None
    if hasattr(user, 'profile') and user.profile:
        employee_shift = user.profile.shift

    month = int(request.GET.get('month', today.month))
    year = int(request.GET.get('year', today.year))

    if month < 1 or month > 12: month = today.month
    if year < 2000 or year > 2100: year = today.year

    _, last_day = monthrange(year, month)
    first_date = date(year, month, 1)
    last_date = date(year, month, last_day)

    attendances = Attendance.objects.filter(
        user=user, date__gte=first_date, date__lte=last_date
    ).order_by('date')
    att_dict = {att.date: att for att in attendances}

    # ─── Fetch approved leaves for this month ───
    approved_leaves = LeaveRequest.objects.filter(
        user=user,
        status='Approved',
        start_date__lte=last_date,
        end_date__gte=first_date,
    )

    # Build per-day leave map: {date: True}
    leave_days = {}
    for lv in approved_leaves:
        cur = max(lv.start_date, first_date)
        end = min(lv.end_date, last_date)
        while cur <= end:
            leave_days[cur] = True
            cur += timedelta(days=1)

    # ─── Fetch holidays for this month ───
    holidays = get_company_filtered(
        request,
        Holiday.objects.filter(date__gte=first_date, date__lte=last_date)
    )
    holiday_days = {h.date: h.name for h in holidays}

    all_dates = []
    total_working_hours = 0
    total_in_minutes = 0
    total_out_minutes = 0
    complete_count = 0

    for day in range(1, last_day + 1):
        current_date = date(year, month, day)
        att = att_dict.get(current_date)
        day_shift = att.shift if (att and att.shift) else employee_shift

        # Late detection defaults
        is_late = False
        late_minutes = 0

        if att:
            st = (att.status or '').strip()

            # 1. Flow states that always override
            if st in ('Under Review', 'On Leave', 'Incomplete'):
                status = st
            # 2. Check-in exists, no check-out → ALWAYS Missing Checkout
            elif att.check_in_time and not att.check_out_time:
                status = 'Missing Checkout'
            # 3. Both check-in and check-out → trust DB status (clock_out saved it)
            elif att.check_in_time and att.check_out_time:
                if st in ('Present', 'Absent', 'Half-Day', 'Late', 'Early Out'):
                    status = st
                else:
                    status = 'Present'
            # 4. No check-in at all → Absent
            else:
                status = 'Absent'

            check_in = att.check_in_time
            check_out = att.check_out_time
            work_seconds = (check_out - check_in).total_seconds() if check_in and check_out else 0

            # ─── Late detection (respecting shift grace period) ───
            if check_in and day_shift and day_shift.start_time:
                _shift_start = timezone.make_aware(
                    datetime.combine(current_date, day_shift.start_time)
                )
                _grace = timedelta(minutes=day_shift.grace_period or 0)
                if check_in > _shift_start + _grace:
                    is_late = True
                    late_minutes = int((check_in - _shift_start).total_seconds() // 60)

            # Overtime — respects shift's end_time, min_overtime_minutes, and cap
            overtime_seconds = 0
            if check_in and check_out and day_shift and day_shift.overtime_allowed:
                _shift_end = get_shift_end_dt(current_date, day_shift)
                if check_out > _shift_end:
                    _raw_ot_min = int((check_out - _shift_end).total_seconds() // 60)
                    _min_ot = int(getattr(day_shift, 'min_overtime_minutes', 0) or 0)
                    if _raw_ot_min < _min_ot:
                        _raw_ot_min = 0
                    if _raw_ot_min > 0 and day_shift.overtime_limit:
                        _cap = int(day_shift.overtime_limit * 60)
                        _raw_ot_min = min(_raw_ot_min, _cap)
                    overtime_seconds = _raw_ot_min * 60

            if check_in and check_out:
                complete_count += 1
                total_working_hours += work_seconds / 3600
                check_in_local = timezone.localtime(check_in)
                check_out_local = timezone.localtime(check_out)
                total_in_minutes += check_in_local.hour * 60 + check_in_local.minute
                total_out_minutes += check_out_local.hour * 60 + check_out_local.minute

        else:
            # ─── No attendance row — check leave / holiday / weekend / future ───
            if current_date in leave_days:
                status = 'On Leave'
                check_in = check_out = None
                work_seconds = overtime_seconds = 0
            elif current_date in holiday_days:
                status = 'Holiday'
                check_in = check_out = None
                work_seconds = overtime_seconds = 0
            elif is_weekend_for_shift(current_date, employee_shift):
                status = 'Weekend'
                check_in = check_out = None
                work_seconds = overtime_seconds = 0
            elif current_date > today:
                status = 'Future'
                check_in = check_out = None
                work_seconds = overtime_seconds = 0
            else:
                status = 'Absent'
                check_in = check_out = None
                work_seconds = overtime_seconds = 0

        # Context override: if it's a holiday, mark Holiday Work
        if att and current_date in holiday_days and status not in ('On Leave', 'Under Review'):
            status = 'Holiday Work'

        check_in_display = timezone.localtime(check_in).strftime('%I:%M %p') if check_in else '--:--'
        check_out_display = timezone.localtime(check_out).strftime('%I:%M %p') if check_out else '--:--'
        work_hours = f"{int(work_seconds // 3600):02d}:{int((work_seconds % 3600) // 60):02d}" if work_seconds else '--:--'
        overtime_display = f"{int(overtime_seconds // 3600):02d}:{int((overtime_seconds % 3600) // 60):02d}" if overtime_seconds else '--:--'
        can_regularize = status in ('Missing Checkout', 'Incomplete', 'Absent')

        all_dates.append({
            'date': current_date,
            'status': status,
            'check_in': check_in_display,
            'check_out': check_out_display,
            'work_hours': work_hours,
            'overtime': overtime_display,
            'can_regularize': can_regularize,
            'attendance_id': att.id if att else None,
            'is_weekend': is_weekend_for_shift(current_date, employee_shift),
            'is_late': is_late,              # ← NEW
            'late_minutes': late_minutes,    # ← NEW
        })

    # ✅ Sort ONCE outside the loop
    all_dates.sort(key=lambda x: x['date'], reverse=True)

    avg_working_hours = round(total_working_hours / complete_count, 2) if complete_count > 0 else 0
    avg_in_time = minutes_to_time(total_in_minutes / complete_count) if complete_count > 0 else "--:--"
    avg_out_time = minutes_to_time(total_out_minutes / complete_count) if complete_count > 0 else "--:--"
    pending_regularization = RegularizationRequest.objects.filter(user=user, status='Pending').exists()

    context = {
        'all_dates': all_dates,
        'avg_working_hours': avg_working_hours,
        'avg_in_time': avg_in_time,
        'avg_out_time': avg_out_time,
        'total_days': last_day,
        'completed_days': complete_count,
        'month': month, 'year': year,
        'month_name': first_date.strftime('%B %Y'),
        'pending_regularization': pending_regularization,
        'today': today,
    }
    return render(request, 'attendance/attendance_status.html', context)



@login_required
def leave_cancel(request, leave_id):
    """
    Employee can cancel their own leave request
    ONLY if it's still Pending.
    """
    leave = get_object_or_404(LeaveRequest, id=leave_id, user=request.user)

    if leave.status != 'Pending':
        messages.error(
            request,
            f'This leave request is already {leave.status} and cannot be cancelled.'
        )
        return redirect('employee_leaves')

    if request.method == 'POST':
        # Mark related notifications as read
        Notification.objects.filter(
            related_object_type='leaverequest',
            related_object_id=leave.id,
            is_read=False,
        ).update(
            is_read=True,
            notification_type='info',
            message=(
                f"Leave request for {leave.start_date} – {leave.end_date} "
                f"was cancelled by {request.user.username}."
            ),
        )

        leave.delete()
        messages.success(request, 'Leave request cancelled successfully.')
        return redirect('employee_leaves')

    return render(request, 'leave_confirm_cancel.html', {'leave': leave})

# ---------- Regularization ----------



@login_required
def regularize_request(request):
    if request.method == 'POST':
        date_str  = request.POST.get('date')
        check_in  = request.POST.get('check_in')
        check_out = request.POST.get('check_out')
        reason    = request.POST.get('reason')

        if not (date_str and reason):
            messages.error(request, 'Please fill in all required fields.')
            return render(request, 'attendance/regularize_request.html', {
                'prefilled_date': date_str or request.GET.get('date', ''),
            })

        # ─── Prevent duplicate pending/approved regularizations ───
        existing_req = RegularizationRequest.objects.filter(
            user=request.user,
            date=date_str,
            status__in=['Pending', 'Approved']
        ).exists()
        if existing_req:
            messages.error(
                request,
                'You already have a pending or approved regularization for this date.'
            )
            return redirect('regularize_request_list')

        # ─── Company check ───
        company = get_user_company(request)
        if not company:
            messages.error(request, 'Your account is not linked to a company.')
            return redirect('dashboard')

        # ─── Category + quota check ───
        from .models import RegularizationCategory
        from .utils import get_category_usage

        category_id = request.POST.get('category')
        if not category_id:
            messages.error(request, 'Please select a category.')
            return redirect('regularize_request')

        category = RegularizationCategory.objects.filter(
            id=category_id, company=company, is_active=True
        ).first()

        if not category:
            messages.error(request, 'Invalid category selected.')
            return redirect('regularize_request')

        try:
            reg_date_check = date.fromisoformat(date_str)
        except (ValueError, TypeError):
            messages.error(request, 'Invalid date format.')
            return redirect('regularize_request')

        # ─── Block future dates ───
        if reg_date_check > date.today():
            messages.error(request, 'Cannot regularize future dates.')
            return redirect('regularize_request')

        usage = get_category_usage(
            request.user, company, category, reg_date_check.year, reg_date_check.month
        )
        if usage['remaining'] <= 0:
            messages.error(
                request,
                f"Monthly limit reached for {category.name}. "
                f"You have already used {usage['used']} of {usage['limit']} this month."
            )
            return redirect('regularize_request_list')

        # ─── Create the regularization request ───
        reg_req = RegularizationRequest.objects.create(
            company=company,
            user=request.user,
            date=date_str,
            check_in_time=check_in if check_in else None,
            check_out_time=check_out if check_out else None,
            reason=reason,
            category=category,
            status='Pending',
        )

        # ─── Flip the attendance status → Under Review ───
        from .attendance_utils import mark_under_review
        mark_under_review(request.user, date_str)

        # ─── Notify approver ───
        from .approval_utils import notify_approvers
        profile = getattr(request.user, 'profile', None)
        full_name = (profile.full_name if profile else '') or request.user.username
        emp_id = (profile.employee_id if profile else '') or '—'

        msg = (
            f"Regularization Request — {full_name} ({emp_id}) "
            f"has requested a regularization for {date_str}."
        )

        approvers, self_approved = notify_approvers(
            request=request,
            company=company,
            msg=msg,
            obj=reg_req,
            related_type='regularizationrequest',
        )

        # ═══════════════════════════════════════════════════════════
        #  ✅ Owner self-approval → create full attendance record
        # ═══════════════════════════════════════════════════════════
        if self_approved:
            from datetime import datetime as _dt
            from django.utils.dateparse import parse_time as _pt, parse_date

            def _to_time(val):
                if val is None or val == '':
                    return None
                if hasattr(val, 'hour'):
                    return val
                return _pt(str(val))

            reg_date = parse_date(date_str) or reg_req.date

            ci_t = _to_time(reg_req.check_in_time)
            co_t = _to_time(reg_req.check_out_time)

            ci_dt = timezone.make_aware(_dt.combine(reg_date, ci_t)) if ci_t else None
            co_dt = timezone.make_aware(_dt.combine(reg_date, co_t)) if co_t else None

            if ci_dt and co_dt and co_dt > ci_dt:
                work = co_dt - ci_dt
                hours = work.total_seconds() / 3600
                final_status = 'Half-Day' if hours < 4 else 'Present'
                final_state = 'checked_out'
            elif ci_dt:
                work = None
                final_status = 'Half-Day'
                final_state = 'checked_in'
            else:
                work = None
                final_status = 'Absent'
                final_state = 'checked_out'

            Attendance.objects.update_or_create(
                user=request.user,
                date=reg_date,
                defaults={
                    'company':            reg_req.company,
                    'check_in_time':      ci_dt,
                    'check_out_time':     co_dt,
                    'status':             final_status,
                    'state':              final_state,
                    'total_working_time': work,
                },
            )

            # ─── Re-sync LateDeduction ───
            try:
                from .utils import sync_late_deductions
                emp_profile = getattr(request.user, 'profile', None)
                if emp_profile:
                    n = sync_late_deductions(emp_profile, reg_date.year, reg_date.month)
                    print(f"[reg-self-approve] LateDeduction re-synced for {emp_profile.employee_id} "
                          f"{reg_date.month:02d}/{reg_date.year} — {n} transactions")
            except Exception as e:
                print(f"[reg-self-approve] sync ERROR: {e}")

            messages.success(
                request,
                f"Regularization auto-approved as Company Owner — {final_status}."
            )
        else:
            messages.success(request, 'Regularization request submitted successfully.')

        return redirect('regularize_request_list')

    # ─── GET: pre-fill form ───
    prefilled_date = request.GET.get('date', '')

    attendance = None
    if prefilled_date:
        attendance = Attendance.objects.filter(
            user=request.user,
            date=prefilled_date,
        ).first()

    # ─── Load categories with usage ───
    from .models import RegularizationCategory
    from .utils import get_category_usage

    company = get_user_company(request)
    today = date.today()

    categories = []
    if company:
        for cat in RegularizationCategory.objects.filter(
            company=company, is_active=True
        ).order_by('order', 'id'):
            info = get_category_usage(
                request.user, company, cat, today.year, today.month
            )
            categories.append({
                'obj':       cat,
                'used':      info['used'],
                'limit':     info['limit'],
                'remaining': info['remaining'],
                'disabled':  info['remaining'] <= 0,
            })

    return render(request, 'attendance/regularize_request.html', {
        'prefilled_date': prefilled_date,
        'attendance':     attendance,
        'categories':     categories,
        'today':          today,
    })



@login_required
def regularize_request_list(request):
    from .utils import get_company_filtered
    from django.db.models import Q
    from core.models import EmployeeProfile

    user = request.user
    profile = getattr(user, 'profile', None)
    role = profile.role if profile else None

    # ─── Superuser: all companies ───
    if user.is_superuser:
        requests = RegularizationRequest.objects.all().order_by('-requested_at')

    # ─── HR Admin / Company Owner: all company requests ───
    elif (
        role in ('hr_admin', 'HR Admin')
        or user.groups.filter(name='HR Admin').exists()
    ):
        requests = get_company_filtered(
            request, RegularizationRequest.objects.all()
        ).order_by('-requested_at')

    # ─── Manager: own + team ───
    elif (
        role in ('manager', 'Manager')
        or user.groups.filter(name='Manager').exists()
    ):
        if profile:
            team_user_ids = EmployeeProfile.objects.filter(
                manager=profile,
                is_active=True,
            ).values_list('user_id', flat=True)

            requests = get_company_filtered(
                request, RegularizationRequest.objects.all()
            ).filter(
                Q(user=user) | Q(user_id__in=team_user_ids)
            ).order_by('-requested_at')
        else:
            requests = RegularizationRequest.objects.filter(user=user).order_by('-requested_at')

    # ─── Employee: only their own ───
    else:
        requests = RegularizationRequest.objects.filter(
            user=user
        ).order_by('-requested_at')

    # ─── Split into two lists for the two-panel template ───
    my_requests = RegularizationRequest.objects.filter(
        user=user
    ).order_by('-requested_at')

    # Everything the current role can review (from `requests`), excluding own
    team_requests = requests.exclude(user=user)
    is_reviewer = (
        user.is_superuser
        or (role in ('hr_admin', 'HR Admin') or user.groups.filter(name='HR Admin').exists())
        or (role in ('manager', 'Manager') or user.groups.filter(name='Manager').exists())
    )

    return render(
        request,
        'attendance/regularize_request_list.html',
        {
            'my_requests': my_requests,
            'team_requests': team_requests,
            'is_reviewer': is_reviewer,
        }
    )


@login_required
@admin_or_hr_required
@company_required
def regularize_reject(request, req_id):
    from .utils import get_user_company

    if request.user.is_superuser:
        reg_req = get_object_or_404(RegularizationRequest, id=req_id)
    else:
        reg_req = get_object_or_404(
            RegularizationRequest, id=req_id,
            company=get_user_company(request)
        )

    if request.method == 'POST':
        reason = request.POST.get('rejection_reason')
        if not reason:
            messages.error(request, 'Please provide a rejection reason.')
            return redirect('regularize_reject', req_id=reg_req.id)

        # ─── Update the regularization request ───
        reg_req.status = 'Rejected'
        reg_req.admin_comment = reason
        reg_req.save()

        # ─── Set the attendance to 'Absent' ───
        existing_att = Attendance.objects.filter(
            user=reg_req.user,
            date=reg_req.date,
        ).first()

        if existing_att:
            existing_att.status = 'Absent'
            existing_att.state = 'checked_in'
            existing_att.check_out_time = None
            existing_att.total_working_time = None
            existing_att.save(update_fields=[
                'status', 'state', 'check_out_time', 'total_working_time',
            ])

        # ─── Mark the notification as read ───
        Notification.objects.filter(
            related_object_type='regularizationrequest',
            related_object_id=reg_req.id,
            is_read=False,
        ).update(is_read=True)

        # ─── Notify the employee ───
        Notification.objects.create(
            user=reg_req.user,
            company=reg_req.company,
            message=(
                f"Your regularization request for "
                f"{reg_req.date.strftime('%d %b %Y')} was rejected. "
                f"Reason: {reason}"
            ),
            notification_type='info',
        )

        messages.success(request, f'Regularization rejected for {reg_req.user.profile.full_name}.')
        return redirect('regularize_request_list')

    return render(request, 'attendance/regularize_reject.html', {'reg_req': reg_req})


@login_required
@admin_or_hr_required
@company_required
def regularize_approve(request, req_id):
    from datetime import datetime
    from django.utils.dateparse import parse_time
    from datetime import timedelta
    from django.core.exceptions import PermissionDenied

    if request.user.is_superuser:
        reg_req = get_object_or_404(RegularizationRequest, id=req_id)
    else:
        reg_req = get_object_or_404(
            RegularizationRequest, id=req_id,
            company=get_user_company(request)
        )

    # ─── Manager scope: only own team (FIXED: lowercase role + group fallback) ───
    if not request.user.is_superuser:
        profile = getattr(request.user, 'profile', None)
        is_manager = (
            profile and (
                profile.role in ('manager', 'Manager')
                or request.user.groups.filter(name='Manager').exists()
            )
        )
        if is_manager:
            if reg_req.user.profile.manager_id != profile.id:
                raise PermissionDenied

    # ─── ✅ FIX: only PENDING requests can be approved ───
    if reg_req.status != 'Pending':
        messages.error(request, 'This request has already been processed.')
        return redirect('regularize_request_list')

    if request.method == 'POST':
        comment = request.POST.get('admin_comment', '')
        reg_req.status = 'Approved'
        reg_req.admin_comment = comment
        reg_req.save()

        # ─── Parse times ───
        def to_time(val):
            if val is None or val == '':
                return None
            if hasattr(val, 'hour'):
                return val
            return parse_time(str(val))

        check_in_time  = to_time(reg_req.check_in_time)
        check_out_time = to_time(reg_req.check_out_time)

        # ─── Build datetimes ───
        check_in_dt  = None
        check_out_dt = None

        if check_in_time and reg_req.date:
            check_in_dt = timezone.make_aware(
                datetime.combine(reg_req.date, check_in_time)
            )
        if check_out_time and reg_req.date:
            check_out_dt = timezone.make_aware(
                datetime.combine(reg_req.date, check_out_time)
            )

        # ─── Determine final status ───
        final_status = 'Absent'
        final_state  = 'checked_in'
        working_time = None

        if check_in_dt and check_out_dt and check_out_dt > check_in_dt:
            working_time = check_out_dt - check_in_dt
            hours = working_time.total_seconds() / 3600
            final_status = 'Half-Day' if hours < 4 else 'Present'
            final_state  = 'checked_out'

        elif check_in_dt and not check_out_dt:
            final_status = 'Half-Day'
            final_state  = 'checked_in'

        # ─── Upsert the attendance record ───
        Attendance.objects.update_or_create(
            user=reg_req.user,
            date=reg_req.date,
            defaults={
                'company':            reg_req.company,
                'check_in_time':      check_in_dt or reg_req.user.attendance_set.filter(
                                          date=reg_req.date
                                      ).values_list('check_in_time', flat=True).first(),
                'check_out_time':     check_out_dt,
                'status':             final_status,
                'state':              final_state,
                'total_working_time': working_time,
            },
        )

        # ═══════════════════════════════════════════════════
        # Re-sync LateDeduction transactions after time change
        # ═══════════════════════════════════════════════════
        try:
            from .utils import sync_late_deductions
            emp_profile = getattr(reg_req.user, 'profile', None)
            if emp_profile:
                n = sync_late_deductions(emp_profile, reg_req.date.year, reg_req.date.month)
                print(f"[reg-approve] LateDeduction re-synced for {emp_profile.employee_id} "
                      f"{reg_req.date.month:02d}/{reg_req.date.year} — {n} transactions")
        except Exception as e:
            print(f"[reg-approve] sync ERROR: {e}")


        # ─── Mark related notification as read ───
        Notification.objects.filter(
            related_object_type='regularizationrequest',
            related_object_id=reg_req.id,
            is_read=False,
        ).update(is_read=True)

        # ─── Notify the employee ───
        Notification.objects.create(
            user=reg_req.user,
            company=reg_req.company,
            message=(
                f"Your regularization request for "
                f"{reg_req.date.strftime('%d %b %Y')} was approved "
                f"({final_status})."
            ),
            notification_type='info',
        )

        messages.success(
            request,
            f'Regularization approved for {reg_req.user.profile.full_name} — {final_status}.'
        )
        return redirect('regularize_request_list')

    return render(request, 'attendance/regularize_approve.html', {'reg_req': reg_req})
        

# ---------- Notification List ----------
@login_required
def notification_list(request):
    notifications = Notification.objects.filter(
        user=request.user
    ).order_by('-created_at')

    # Split by type — template's two tabs need their own lists
    info_notifs   = notifications.filter(notification_type='info')
    action_notifs = notifications.filter(notification_type='action')

    # Only auto-mark INFO notifications as read when the list is viewed.
    # Action notifications stay unread until HR acts on them.
    Notification.objects.filter(
        user=request.user,
        is_read=False,
        notification_type='info',
    ).update(is_read=True)

    context = {
        'notifications': notifications,
        'info_notifs':   info_notifs,
        'action_notifs': action_notifs,
    }
    return render(request, 'notifications.html', context)
    

# ---------- Profile ----------

@login_required
def profile(request):
    user = request.user
    profile, created = EmployeeProfile.objects.get_or_create(user=user)

    if request.method == 'POST':
        # ⛔ Do NOT allow username change
        # user.username = request.POST.get('username')   <-- REMOVED

        user.email = request.POST.get('email')
        password1 = request.POST.get('password1')
        password2 = request.POST.get('password2')
        if password1:
            if password1 != password2:
                messages.error(request, 'Passwords do not match.')
                return redirect('profile')

            # Validate password strength
            from django.contrib.auth.password_validation import validate_password
            from django.core.exceptions import ValidationError
            try:
                validate_password(password1, user=user)
            except ValidationError as e:
                for err in e.messages:
                    messages.error(request, err)
                return redirect('profile')

            user.set_password(password1)

        user.save()

        profile.full_name = request.POST.get('full_name')
        profile.date_of_birth = request.POST.get('date_of_birth') or None
        profile.phone = request.POST.get('phone')
        profile.address = request.POST.get('address')

        # ❌ REMOVED: attendance_type and office_location – employees cannot change these
        # profile.attendance_type = request.POST.get('attendance_type')
        # profile.office_location_id = request.POST.get('office_location') or None

        profile.save()

        messages.success(request, 'Profile updated successfully.')
        return redirect('profile')

    # ═══════════════════════════════════════════════════════════════
    # GET request — build context
    # ═══════════════════════════════════════════════════════════════

    # Active tab (profile / policy)
    active_tab = request.GET.get('tab', 'profile')
    if active_tab not in ('profile', 'policy'):
        active_tab = 'profile'

    # ── Policy data for the Policy tab ──
    from .models import LateComingRule, RegularizationCategory

    company = getattr(profile, 'company', None)

    # Active late coming rule (for this employee's company)
    late_rule = None
    late_slabs = []
    if company:
        late_rule = LateComingRule.objects.filter(
            company=company, is_enabled=True
        ).order_by('-effective_from', '-version').first()

        if late_rule and late_rule.calculation_method == 'minutes':
            late_slabs = list(
                late_rule.minute_slabs.order_by('order', 'from_minutes')
            )

    # Regularization categories with limits
    reg_categories = []
    if company:
        reg_categories = RegularizationCategory.objects.filter(
            company=company, is_active=True
        ).order_by('order', 'id')

    context = {
        'user': user,
        'profile': profile,
        'active_tab': active_tab,
        'late_rule': late_rule,
        'late_slabs': late_slabs,
        'reg_categories': reg_categories,
    }
    return render(request, 'profile.html', context)



# ---------- Attendance Overview Data ----------
def attendance_overview_data(request):
    """Return JSON data for attendance overview chart."""
    from .utils import get_company_filtered

    period = request.GET.get('period', 'week')
    today = date.today()

    if period == 'week':
        start_date = today - timedelta(days=today.weekday())     # Monday
        end_date = start_date + timedelta(days=6)                # Sunday (full week)
    elif period == 'month':
        start_date = date(today.year, today.month, 1)
        end_date = today
    elif period == 'last_month':
        last_month = today.replace(day=1) - timedelta(days=1)
        start_date = date(last_month.year, last_month.month, 1)
        end_date = date(last_month.year, last_month.month, last_month.day)
    else:
        return JsonResponse({'error': 'Invalid period'}, status=400)

    date_range = [start_date + timedelta(days=i)
                  for i in range((end_date - start_date).days + 1)]

    # ✅ Company-filtered employee count (no redirect)
    total_employees = get_company_filtered(
        request,
        User.objects.filter(
            is_superuser=False,
            profile__is_active=True,
        )
    ).count()

    if total_employees == 0:
        return JsonResponse({
            'labels': [], 'present': [], 'on_leave': [],
            'absent': [], 'total_employees': 0
        })

    labels, present_pct, on_leave_pct, absent_pct = [], [], [], []

    for d in date_range:
        # ── Future day (weekly view only) → null so line stops, label stays ──
        if period == 'week' and d > today:
            labels.append(d.strftime('%a'))
            present_pct.append(None)
            on_leave_pct.append(None)
            absent_pct.append(None)
            continue

        present = get_company_filtered(
            request,
            Attendance.objects.filter(
                date=d,
                status='Present',
                user__is_superuser=False,
                user__profile__is_active=True,
            )
        ).values('user').distinct().count()

        on_leave = get_company_filtered(
            request,
            LeaveRequest.objects.filter(
                status='Approved',
                start_date__lte=d,
                end_date__gte=d,
                user__is_superuser=False,
                user__profile__is_active=True,
            )
        ).values('user').distinct().count()

        # Denominator = employees expected to work (exclude those on leave)
        expected = max(0, total_employees - on_leave)

        present_pct_val = round((present / expected) * 100, 1) if expected else 0
        on_leave_pct_val = round((on_leave / total_employees) * 100, 1) if total_employees else 0
        absent_pct_val = max(0, 100 - present_pct_val - on_leave_pct_val)

        labels.append(d.strftime('%a' if period == 'week' else '%d %b'))
        present_pct.append(present_pct_val)
        on_leave_pct.append(on_leave_pct_val)
        absent_pct.append(absent_pct_val)

    return JsonResponse({
        'labels': labels,
        'present': present_pct,
        'on_leave': on_leave_pct,
        'absent': absent_pct,
        'total_employees': total_employees,
    })


# ---------- Setup Page ----------

@login_required
@admin_or_hr_required
@company_required
def setup(request):
    from .utils import get_company_filtered, get_user_company
    from .models import LateComingRule, RegularizationCategory, AttendanceDevicePolicy

    user    = request.user
    company = get_user_company(request)

    # ═══════════════════════════════════════════════════
    # DEVICE POLICY (get or create)
    # ═══════════════════════════════════════════════════
    device_policy = None
    if company:
        device_policy, _ = AttendanceDevicePolicy.objects.get_or_create(
            company=company
        )

    # --- Late rule (single row per company) ---
    from .utils import get_current_late_rule

    late_rule = None
    if company:
        late_rule = get_current_late_rule(company)
        if not late_rule:
            late_rule = LateComingRule.objects.filter(company=company).order_by('-effective_from', '-version').first()

    # --- Save late rule on POST ---
    # --- Save late rule on POST (creates a NEW version, doesn't overwrite) ---
    if request.method == 'POST' and company:
        form_type = request.POST.get('form_type')

        # ═══════════════════════════════════════════════════
        # DEVICE POLICY SAVE
        # ═══════════════════════════════════════════════════
        if 'save_device_policy' in request.POST:
            device_policy.enabled = request.POST.get('device_enabled') == 'on'
            try:
                device_policy.max_mobile_devices = int(request.POST.get('max_mobile', 1))
            except (ValueError, TypeError):
                device_policy.max_mobile_devices = 1
            try:
                device_policy.max_laptop_devices = int(request.POST.get('max_laptop', 0))
            except (ValueError, TypeError):
                device_policy.max_laptop_devices = 1
            device_policy.notify_hr_on_new_device = request.POST.get('notify_hr') == 'on'
            device_policy.allow_hr_override = request.POST.get('hr_override') == 'on'
            device_policy.allow_employee_self_remove = request.POST.get('self_remove') == 'on'
            device_policy.allow_ip_fallback = request.POST.get('ip_fallback') == 'on'
            
            # ⬇️ YEH NAYI LINE ADD KAREIN
            device_policy.require_hr_approval = request.POST.get('require_approval') == 'on'
            
            device_policy.updated_by = request.user
            device_policy.save()
            
            messages.success(request, 'Device verification policy updated successfully.')
            return redirect('/setup/?tab=device')
            

        if form_type == 'late':
            from datetime import date as _date, timedelta as _td

            # Effective date from the form (fallback: today)
            _eff_raw = (request.POST.get('effective_from') or '').strip()
            try:
                eff_date = _date.fromisoformat(_eff_raw) if _eff_raw else _date.today()
            except (ValueError, TypeError):
                eff_date = _date.today()

            # ═══════════════════════════════════════════════════
            # VALIDATION #1: No duplicate rule for same effective_from
            # ═══════════════════════════════════════════════════
            _existing_same_date = LateComingRule.objects.filter(
                company=company,
                effective_from=eff_date,
                is_enabled=True,
            ).exists()

            if _existing_same_date:
                messages.error(
                    request,
                    f'A policy already exists with effective_from = '
                    f'{eff_date.strftime("%d %b %Y")}. '
                    f'Choose a different date or edit the existing policy.'
                )
                return redirect('setup')

            # ═══════════════════════════════════════════════════
            # VALIDATION #2: "Late Minutes" requires ≥1 slab
            # ═══════════════════════════════════════════════════
            _calc_method = (request.POST.get('calculation_method') or 'marks').strip()
            if _calc_method == 'minutes':
                _slab_froms     = request.POST.getlist('slab_from')
                _slab_penalties = request.POST.getlist('slab_penalty')

                _has_valid_slab = any(
                    (f or '').strip() and (p or '').strip()
                    for f, p in zip(_slab_froms, _slab_penalties)
                )

                if not _has_valid_slab:
                    messages.error(
                        request,
                        'At least one minute slab is required when "Late Minutes" '
                        'mode is selected. Please add From / Days and try again.'
                    )
                    return redirect('setup')

            # ═══════════════════════════════════════════════════
            # Snapshot: close any open rule that started BEFORE eff_date
            #   (only after validations pass)
            # ═══════════════════════════════════════════════════
            LateComingRule.objects.filter(
                company=company,
                effective_to__isnull=True,
                effective_from__lt=eff_date,
            ).update(effective_to=eff_date - _td(days=1))

            # Next version number
            _next_ver = (LateComingRule.objects.filter(company=company).count() or 0) + 1

            # Create the NEW rule row (do not overwrite history)
            new_rule = LateComingRule.objects.create(
                company=company,
                is_enabled                 = 'is_enabled' in request.POST,
                calculation_method         = request.POST.get('calculation_method') or 'marks',
                monthly_allowed_late_marks = int(request.POST.get('monthly_allowed_late_marks') or 3),
                penalty_type               = request.POST.get('penalty_type') or 'salary',
                penalty_amount             = Decimal(request.POST.get('penalty_amount') or '0.25'),
                half_day_cutoff_minutes    = int(request.POST.get('half_day_cutoff_minutes') or 120),
                target_leave_type_id       = request.POST.get('target_leave_type') or None,
                insufficient_balance_action= request.POST.get('insufficient_balance_action') or 'lop',
                effective_from             = eff_date,
                effective_to               = None,
                version                    = _next_ver,
            )

            # ═══════════════════════════════════════════════════
            # Save Minute Slabs (only if method = 'minutes')
            # ═══════════════════════════════════════════════════
            if (request.POST.get('calculation_method') or 'marks') == 'minutes':
                from .models import LateMinuteSlab

                slab_froms     = request.POST.getlist('slab_from')
                slab_tos       = request.POST.getlist('slab_to')
                slab_penalties = request.POST.getlist('slab_penalty')

                order_idx = 0
                for i in range(len(slab_froms)):
                    _from = (slab_froms[i] or '').strip()
                    _to   = (slab_tos[i] or '').strip() if i < len(slab_tos) else ''
                    _pen  = (slab_penalties[i] or '').strip() if i < len(slab_penalties) else ''

                    # Skip empty rows
                    if not _from or not _pen:
                        continue

                    try:
                        LateMinuteSlab.objects.create(
                            rule=new_rule,
                            from_minutes=int(_from),
                            to_minutes=int(_to) if _to else None,
                            penalty_days=Decimal(_pen),
                            order=order_idx,
                        )
                        order_idx += 1
                    except (ValueError, TypeError):
                        continue

            messages.success(
                request,
                f'New Late Coming Policy (v{_next_ver}) is effective from '
                f'{eff_date.strftime("%d %b %Y")}. Previous policies are preserved.'
            )
            return redirect('setup')


    # --- Existing lists ---
    shifts      = get_company_filtered(request, Shift.objects.all()).order_by('name')
    leave_types = get_company_filtered(request, LeaveType.objects.all()).order_by('name')
    holidays    = get_company_filtered(request, Holiday.objects.all()).order_by('date')

    # --- Dynamic regularization categories ---
    reg_categories = []
    if company:
        reg_categories = RegularizationCategory.objects.filter(
            company=company
        ).order_by('order', 'id')

    active_tab = request.GET.get('tab', 'attendance')
    if active_tab not in ('attendance', 'assign', 'leave-types', 'holidays', 'device'):
        active_tab = 'attendance'

    context = {
        'shifts':         shifts,
        'leave_types':    leave_types,
        'late_leave_types': leave_types,
        'holidays':       holidays,
        'active_tab':     active_tab,
        'late_rule':      late_rule,
        'reg_categories': reg_categories,
        'late_slabs': late_rule.minute_slabs.order_by('order', 'from_minutes') if late_rule else [],
        'device_policy':  device_policy,   # ⬅️ NEW
    }
    
    return render(request, 'setup.html', context)


# ---------- Shift Management (Admin only) ----------

@login_required
@hr_admin_required
@company_required
def shift_list(request):
    from .utils import get_company_filtered
    shifts = get_company_filtered(request, Shift.objects.all()).order_by('start_time')
    return render(request, 'shift_list.html', {'shifts': shifts})
    
@login_required
@hr_admin_required
@company_required
def shift_create(request):
    from .utils import get_user_company   # ✅ Added local import
    from django.core.exceptions import ValidationError

    if request.method == 'POST':
        _policy = request.POST.get('weekend_work_policy', 'overtime').strip()
        if _policy not in ('none', 'overtime', 'comp_off'):
            _policy = 'overtime'
        try:
            _weekend_mult = float(request.POST.get('weekend_ot_multiplier', 0) or 0)
            if _weekend_mult < 0 or _weekend_mult > 5:
                _weekend_mult = 0
        except (TypeError, ValueError):
            _weekend_mult = 0

        _shift = Shift(
            company=get_user_company(request),
            name=request.POST.get('name'),
            start_time=request.POST.get('start_time'),
            end_time=request.POST.get('end_time'),
            break_start=request.POST.get('break_start') or None,
            break_end=request.POST.get('break_end') or None,
            grace_period=int(request.POST.get('grace_period', 0)),
            min_working_hours=int(request.POST.get('min_working_hours', 480)),
            overtime_allowed=request.POST.get('overtime_allowed') == 'on',
            overtime_limit=float(request.POST.get('overtime_limit', 2)),
            min_overtime_minutes=int(request.POST.get('min_overtime_minutes', 0)),
            weekend_work_policy=_policy,
            weekend_ot_multiplier=_weekend_mult,
            is_overnight=request.POST.get('is_overnight') == 'on',
            mon=request.POST.get('mon') == 'on',
            tue=request.POST.get('tue') == 'on',
            wed=request.POST.get('wed') == 'on',
            thu=request.POST.get('thu') == 'on',
            fri=request.POST.get('fri') == 'on',
            sat=request.POST.get('sat') == 'on',
            sun=request.POST.get('sun') == 'on',
        )

        try:
            _shift.full_clean()
        except ValidationError as e:
            # Flatten the error message for display
            first_error = e.messages[0] if e.messages else 'Invalid shift data.'
            messages.error(request, f'Invalid shift: {first_error}')
            return redirect('shift_create')

        _shift.save()
        messages.success(request, 'Shift created successfully.')
        return redirect('shift_list')
    return render(request, 'shift_form.html', {'action': 'Create'})

    

@login_required
@hr_admin_required
@company_required
def shift_edit(request, pk):
    from .utils import get_user_company
    
    # ─── Security: ownership check ───
    if request.user.is_superuser:
        shift = get_object_or_404(Shift, id=pk)
    else:
        company = get_user_company(request)
        shift = get_object_or_404(Shift, id=pk, company=company)
    
    if request.method == 'POST':
        _policy = request.POST.get('weekend_work_policy', 'overtime').strip()
        if _policy not in ('none', 'overtime', 'comp_off'):
            _policy = 'overtime'
        try:
            _weekend_mult = float(request.POST.get('weekend_ot_multiplier', 0) or 0)
            if _weekend_mult < 0 or _weekend_mult > 5:
                _weekend_mult = 0
        except (TypeError, ValueError):
            _weekend_mult = 0

        shift.name = request.POST.get('name')
        shift.start_time = request.POST.get('start_time')
        shift.end_time = request.POST.get('end_time')
        shift.break_start = request.POST.get('break_start') or None
        shift.break_end = request.POST.get('break_end') or None
        shift.grace_period = int(request.POST.get('grace_period', 0))
        shift.min_working_hours = int(request.POST.get('min_working_hours', 480))
        shift.overtime_allowed = request.POST.get('overtime_allowed') == 'on'
        shift.overtime_limit = float(request.POST.get('overtime_limit', 2))
        shift.min_overtime_minutes = int(request.POST.get('min_overtime_minutes', 0))
        shift.weekend_work_policy = _policy
        shift.weekend_ot_multiplier = _weekend_mult
        shift.is_overnight = request.POST.get('is_overnight') == 'on'
        shift.mon = request.POST.get('mon') == 'on'
        shift.tue = request.POST.get('tue') == 'on'
        shift.wed = request.POST.get('wed') == 'on'
        shift.thu = request.POST.get('thu') == 'on'
        shift.fri = request.POST.get('fri') == 'on'
        shift.sat = request.POST.get('sat') == 'on'
        shift.sun = request.POST.get('sun') == 'on'

        try:
            shift.full_clean()
        except ValidationError as e:
            first_error = e.messages[0] if e.messages else 'Invalid shift data.'
            messages.error(request, f'Invalid shift: {first_error}')
            return redirect('shift_edit', pk=pk)

        shift.save()
        messages.success(request, 'Shift updated successfully.')
        return redirect('shift_list')
    
    return render(request, 'shift_form.html', {'action': 'Edit', 'shift': shift})

    

@login_required
@hr_admin_required
@company_required
def shift_delete(request, pk):
    from .utils import get_user_company   # ✅ Added
    
    if request.user.is_superuser:
        shift = get_object_or_404(Shift, id=pk)
    else:
        shift = get_object_or_404(Shift, id=pk, company=get_user_company(request))
    
    if request.method == 'POST':
        shift.delete()
        messages.success(request, 'Shift deleted successfully.')
        return redirect('shift_list')
    return render(request, 'shift_confirm_delete.html', {'shift': shift})

# ---------- Bulk Shift Assignment (Admin only) ----------

@login_required
@admin_or_hr_required
@company_required
def assign_shift(request):
    from .utils import get_user_company, get_company_filtered
    
    user = request.user

    if request.method == 'POST':
        shift_id = request.POST.get('shift')
        employee_ids = request.POST.getlist('employees')
        effective_from = request.POST.get('effective_from')

        if not shift_id or not employee_ids:
            messages.error(request, 'Please select at least one employee and a shift.')
            return redirect('assign_shift')

        # ─── Security: shift must belong to user's company ───
        if user.is_superuser:
            shift = get_object_or_404(Shift, id=shift_id)
        else:
            company = get_user_company(request)
            shift = get_object_or_404(Shift, id=shift_id, company=company)

        # ─── Filter employee_ids by role and company ───
        if user.is_superuser:
            allowed_profiles = EmployeeProfile.objects.filter(user_id__in=employee_ids)
        elif user.groups.filter(name='HR Admin').exists():
            company = get_user_company(request)
            allowed_profiles = EmployeeProfile.objects.filter(
                user_id__in=employee_ids, company=company
            )
        else:
            try:
                profile = user.profile
                team_members = EmployeeProfile.objects.filter(
                    manager=profile
                ).values_list('user_id', flat=True)
                allowed_profiles = EmployeeProfile.objects.filter(
                    user_id__in=employee_ids
                ).filter(user_id__in=team_members)
            except EmployeeProfile.DoesNotExist:
                allowed_profiles = EmployeeProfile.objects.none()

        allowed_ids = list(allowed_profiles.values_list('user_id', flat=True))
        
        if not allowed_ids:
            messages.error(request, 'No valid employees selected for shift assignment.')
            return redirect('assign_shift')

        # ─── Parse effective date ───
        from datetime import datetime as _dt
        today_d = timezone.localdate()
        eff_date = None
        if effective_from:
            try:
                eff_date = _dt.strptime(str(effective_from), '%Y-%m-%d').date()
            except (ValueError, TypeError):
                eff_date = None

        # ─── Apply now OR queue as pending ───
        if eff_date and eff_date > today_d:
            updated = EmployeeProfile.objects.filter(user_id__in=allowed_ids).update(
                pending_shift=shift,
                pending_shift_effective_from=eff_date,
            )
        else:
            updated = EmployeeProfile.objects.filter(user_id__in=allowed_ids).update(
                shift=shift,
                shift_effective_from=eff_date,
                pending_shift=None,
                pending_shift_effective_from=None,
            )

        # ─── Notify each assigned employee ───
        working_days = [
            name for code, name in [
                ('mon', 'Mon'), ('tue', 'Tue'), ('wed', 'Wed'),
                ('thu', 'Thu'), ('fri', 'Fri'), ('sat', 'Sat'), ('sun', 'Sun'),
            ]
            if getattr(shift, code, False)
        ]
        _timing = f"{shift.start_time.strftime('%I:%M %p')} – {shift.end_time.strftime('%I:%M %p')}"
        _effective = eff_date.strftime('%d %b %Y') if eff_date else 'Immediate'

        for prof in EmployeeProfile.objects.filter(user_id__in=allowed_ids).select_related('user'):
            Notification.objects.create(
                user=prof.user,
                company=prof.company,
                message=(
                    f"Your shift has been updated.\n"
                    f"Shift: {shift.name}\n"
                    f"Timing: {_timing}\n"
                    f"Working days: {', '.join(working_days) if working_days else '—'}\n"
                    f"Effective from: {_effective}"
                ),
                notification_type='info',
            )

        messages.success(request, f'Shift "{shift.name}" assigned to {updated} employee(s).')
        return redirect('assign_shift')

    # ─── GET – filter everything by company ───
    shifts = get_company_filtered(request, Shift.objects.all()).order_by('name')

    if user.is_superuser:
        employees = User.objects.filter(is_superuser=False).select_related('profile').order_by('username')
    elif user.groups.filter(name='HR Admin').exists():
        company = get_user_company(request)
        employees = User.objects.filter(
            is_superuser=False, profile__company=company
        ).select_related('profile').order_by('username')
    else:
        try:
            profile = user.profile
            team_ids = EmployeeProfile.objects.filter(
                manager=profile
            ).values_list('user_id', flat=True)
            employees = User.objects.filter(id__in=team_ids).select_related('profile').order_by('username')
        except EmployeeProfile.DoesNotExist:
            employees = User.objects.none()

    department_filter = request.GET.get('department', '')
    designation_filter = request.GET.get('designation', '')
    location_filter = request.GET.get('location', '')
    team_filter = request.GET.get('team', '')

    filtered_employees = employees
    if department_filter:
        filtered_employees = filtered_employees.filter(profile__department__icontains=department_filter)
    if designation_filter:
        filtered_employees = filtered_employees.filter(profile__designation__icontains=designation_filter)
    if location_filter:
        filtered_employees = filtered_employees.filter(profile__location__icontains=location_filter)
    if team_filter:
        filtered_employees = filtered_employees.filter(profile__team__icontains=team_filter)

    employee_list = []
    for emp_user in filtered_employees:
        profile = getattr(emp_user, 'profile', None)
        employee_list.append({
            'id': emp_user.id,
            'username': emp_user.username,
            'full_name': profile.full_name if profile else emp_user.username,
            'shift_name': profile.shift.name if profile and profile.shift else 'None',
            'department': profile.department if profile else '',
            'designation': profile.designation if profile else '',
            'location': getattr(profile, 'location', ''),
            'team': getattr(profile, 'team', ''),
        })

    distinct_departments = get_company_filtered(
        request, EmployeeProfile.objects.all()
    ).values_list('department', flat=True).distinct().order_by('department')
    
    distinct_designations = get_company_filtered(
        request, EmployeeProfile.objects.all()
    ).values_list('designation', flat=True).distinct().order_by('designation')

    context = {
        'employees': employee_list,
        'shifts': shifts,
        'department_filter': department_filter,
        'designation_filter': designation_filter,
        'location_filter': location_filter,
        'team_filter': team_filter,
        'distinct_departments': [d for d in distinct_departments if d],
        'distinct_designations': [d for d in distinct_designations if d],
    }
    return render(request, 'assign_shift.html', context)


# ---------- Employee Search API (for autocomplete) ----------


@login_required
def employee_search_api(request):
    from .utils import get_company_filtered
    
    query = request.GET.get('q', '')
    if len(query) < 1:
        return JsonResponse([], safe=False)

    employees = get_company_filtered(
        request,
        User.objects.filter(is_superuser=False)
    ).filter(
        Q(username__icontains=query) |
        Q(profile__full_name__icontains=query)
    )[:10].select_related('profile')

    results = []
    for emp in employees:
        profile = getattr(emp, 'profile', None)
        results.append({
            'id': emp.id,
            'username': emp.username,
            'full_name': profile.full_name if profile else emp.username,
            'employee_id': profile.employee_id if profile else '',
        })
    return JsonResponse(results, safe=False)



    

def error_400(request, exception=None):
    from django.http import HttpResponse
    try:
        return render(request, '400.html', status=400)
    except Exception:
        return HttpResponse("400 Bad Request — invalid host header", status=400)

def error_403(request, exception=None):
    from django.http import HttpResponse
    try:
        return render(request, '403.html', status=403)
    except Exception:
        return HttpResponse("403 Forbidden", status=403)

def error_404(request, exception=None):
    from django.http import HttpResponse
    try:
        return render(request, '404.html', status=404)
    except Exception:
        return HttpResponse("404 Not Found", status=404)

def error_500(request):
    from django.http import HttpResponse
    try:
        return render(request, '500.html', status=500)
    except Exception:
        return HttpResponse("500 Internal Server Error", status=500)
        

    
# ---------- Attendance Report PDF ----------
@login_required
@hr_admin_required
@company_required
def attendance_report_pdf(request):
    from .utils import get_employee_attendance_for_pdf

    today = date.today()
    month = int(request.GET.get('month', today.month))
    year  = int(request.GET.get('year',  today.year))
    download_type = request.GET.get('download_type', 'all')
    employee_id   = request.GET.get('employee_id')

    if request.user.is_superuser:
        employees = User.objects.filter(is_superuser=False).order_by('username')
    elif request.user.groups.filter(name='HR Admin').exists():
        company = get_user_company(request)
        employees = User.objects.filter(
            is_superuser=False, profile__company=company
        ).order_by('username')
    else:
        try:
            profile = request.user.profile
            team_ids = EmployeeProfile.objects.filter(
                manager=profile
            ).values_list('user_id', flat=True)
            employees = User.objects.filter(id__in=team_ids).order_by('username')
        except EmployeeProfile.DoesNotExist:
            employees = User.objects.none()

    if request.GET.get('department'):
        employees = employees.filter(
            profile__department__icontains=request.GET['department'])
    if request.GET.get('employee'):
        s = request.GET['employee']
        employees = employees.filter(
            Q(username__icontains=s) | Q(profile__full_name__icontains=s))
    if request.GET.get('shift') and request.GET['shift'] != 'all':
        employees = employees.filter(profile__shift_id=request.GET['shift'])

    if download_type == 'single':
        if not employee_id:
            messages.error(request, 'Please select an employee.')
            return redirect('attendance_report')
        emp = employees.filter(id=employee_id).first()
        if not emp:
            messages.error(request, 'Employee not found or you do not have access.')
            return redirect('attendance_report')
        employees = [emp]

    if not employees:
        messages.error(request, 'No employees found for the selected filters.')
        return redirect('attendance_report')

    buffer    = BytesIO()
    first_day = date(year, month, 1)
    _, last_day_num = monthrange(year, month)
    last_day  = date(year, month, last_day_num)

    if request.user.is_superuser:
        company = Company.objects.first()
    else:
        company = get_user_company(request)
    company_name = (company.name if company else 'HRMS').upper()
    month_label  = first_day.strftime('%B %Y')

    doc = SimpleDocTemplate(
        buffer, pagesize=A4,
        topMargin=14 * mm, bottomMargin=14 * mm,
        leftMargin=14 * mm, rightMargin=14 * mm,
    )
    PAGE_W = doc.width

    INK      = colors.HexColor('#0f172a')
    MUTED    = colors.HexColor('#64748b')
    FAINT    = colors.HexColor('#94a3b8')
    LIGHTER  = colors.HexColor('#cbd5e1')
    HAIR     = colors.HexColor('#e2e8f0')
    SOFT     = colors.HexColor('#f1f5f9')
    SOFTER   = colors.HexColor('#f8fafc')
    WHITE    = colors.HexColor('#ffffff')

    styles = getSampleStyleSheet()

    s_company = ParagraphStyle('Comp', parent=styles['Normal'],
        fontName='Helvetica-Bold', fontSize=22,
        textColor=WHITE, leading=26)
    s_period = ParagraphStyle('Per', parent=styles['Normal'],
        fontName='Helvetica-Bold', fontSize=16,
        textColor=WHITE, leading=19, alignment=TA_RIGHT)
    s_section = ParagraphStyle('Sec', parent=styles['Normal'],
        fontName='Helvetica-Bold', fontSize=8,
        textColor=FAINT, leading=10, letterSpacing=1.5)
    s_emp_name = ParagraphStyle('EN', parent=styles['Normal'],
        fontName='Helvetica-Bold', fontSize=15,
        textColor=INK, leading=18)
    s_meta_label = ParagraphStyle('ML', parent=styles['Normal'],
        fontName='Helvetica-Bold', fontSize=6.5,
        textColor=FAINT, leading=8.5, letterSpacing=1)
    s_meta_value = ParagraphStyle('MV', parent=styles['Normal'],
        fontName='Helvetica-Bold', fontSize=10,
        textColor=INK, leading=12)
    s_kpi_label = ParagraphStyle('KL', parent=styles['Normal'],
        fontName='Helvetica-Bold', fontSize=7,
        textColor=FAINT, leading=9, letterSpacing=1, alignment=TA_CENTER)
    s_kpi_value = ParagraphStyle('KV', parent=styles['Normal'],
        fontName='Helvetica-Bold', fontSize=22,
        textColor=INK, leading=26, alignment=TA_CENTER)
    s_thead = ParagraphStyle('TH', parent=styles['Normal'],
        fontName='Helvetica-Bold', fontSize=7.5,
        textColor=WHITE, leading=10, letterSpacing=0.8)
    s_thead_c = ParagraphStyle('THC', parent=styles['Normal'],
        fontName='Helvetica-Bold', fontSize=7.5,
        textColor=WHITE, leading=10, letterSpacing=0.8, alignment=TA_CENTER)
    s_thead_r = ParagraphStyle('THR', parent=styles['Normal'],
        fontName='Helvetica-Bold', fontSize=7.5,
        textColor=WHITE, leading=10, letterSpacing=0.8, alignment=TA_RIGHT)
    s_cell_date = ParagraphStyle('CD', parent=styles['Normal'],
        fontName='Helvetica-Bold', fontSize=9,
        textColor=INK, leading=11)
    s_cell_day = ParagraphStyle('CDay', parent=styles['Normal'],
        fontName='Helvetica-Bold', fontSize=7,
        textColor=FAINT, leading=9, letterSpacing=1, alignment=TA_CENTER)
    s_cell_c = ParagraphStyle('CC', parent=styles['Normal'],
        fontName='Helvetica', fontSize=9,
        textColor=MUTED, leading=11, alignment=TA_CENTER)
    s_cell_r = ParagraphStyle('CR', parent=styles['Normal'],
        fontName='Helvetica', fontSize=9,
        textColor=INK, leading=11, alignment=TA_RIGHT)
    s_chip = ParagraphStyle('Chip', parent=styles['Normal'],
        fontName='Helvetica-Bold', fontSize=7,
        textColor=INK, leading=9, letterSpacing=0.5, alignment=TA_CENTER)
    s_chip_muted = ParagraphStyle('ChipM', parent=styles['Normal'],
        fontName='Helvetica-Bold', fontSize=7,
        textColor=MUTED, leading=9, letterSpacing=0.5, alignment=TA_CENTER)
    s_footer_val = ParagraphStyle('FV', parent=styles['Normal'],
        fontName='Helvetica', fontSize=8.5,
        textColor=MUTED, leading=10.5)
    s_footer_note = ParagraphStyle('FN', parent=styles['Normal'],
        fontName='Helvetica-Oblique', fontSize=7.5,
        textColor=FAINT, leading=10, alignment=TA_CENTER)

    def chip(text):
        t = (text or '').upper()
        style = s_chip_muted if t in ('ABSENT', 'WEEKEND', 'HOLIDAY') else s_chip
        bg    = HAIR if t in ('ABSENT', 'WEEKEND', 'HOLIDAY') else SOFT
        c = Table([[Paragraph(t, style)]], colWidths=[22*mm], rowHeights=[6*mm])
        c.setStyle(TableStyle([
            ('BACKGROUND', (0,0), (-1,-1), bg),
            ('VALIGN', (0,0), (-1,-1), 'MIDDLE'),
            ('ALIGN', (0,0), (-1,-1), 'CENTER'),
            ('LEFTPADDING', (0,0), (-1,-1), 0),
            ('RIGHTPADDING', (0,0), (-1,-1), 0),
            ('TOPPADDING', (0,0), (-1,-1), 0),
            ('BOTTOMPADDING', (0,0), (-1,-1), 0),
            ('ROUNDEDCORNERS', [3, 3, 3, 3]),
        ]))
        return c

    elements = []
    total    = len(employees)
    now_str  = timezone.localtime(timezone.now()).strftime('%d %b %Y · %I:%M %p')

    for page_idx, emp in enumerate(employees):
        if page_idx > 0:
            elements.append(PageBreak())

        emp_data = get_employee_attendance_for_pdf(emp, year, month, first_day, last_day)
        profile  = emp_data['profile']
        shift    = emp_data['shift']
        daily    = emp_data['daily_data']

        masthead = Table(
            [[
                Paragraph(
                    "<b>ATTENDANCE REPORT</b><br/>"
                    f"<font size='22'>{company_name}</font>",
                    s_company,
                ),
                Paragraph(
                    "<b>PERIOD</b><br/>"
                    f"<font size='16'>{month_label}</font><br/>"
                    f"<font size='8'>Generated {now_str}</font>",
                    s_period,
                ),
            ]],
            colWidths=[PAGE_W * 0.55, PAGE_W * 0.45],
            rowHeights=[32 * mm],
        )
        masthead.setStyle(TableStyle([
            ('BACKGROUND', (0,0), (-1,-1), INK),
            ('VALIGN', (0,0), (-1,-1), 'MIDDLE'),
            ('LEFTPADDING', (0,0), (0,-1), 24),
            ('RIGHTPADDING', (0,0), (0,-1), 12),
            ('LEFTPADDING', (1,0), (1,-1), 12),
            ('RIGHTPADDING', (1,0), (1,-1), 24),
            ('ROUNDEDCORNERS', [8, 8, 8, 8]),
        ]))
        elements.append(masthead)
        elements.append(Spacer(1, 20))

        emp_name = profile.full_name if profile else emp.username
        emp_uid  = profile.employee_id if profile else '—'

        emp_card = Table(
            [[Paragraph(
                "<b>EMPLOYEE</b><br/>"
                f"<font size='15'>{emp_name}</font><br/>"
                f"<font size='9' color='#64748b'>ID · {emp_uid}</font>",
                s_emp_name,
            )]],
            colWidths=[PAGE_W],
            rowHeights=[24 * mm],
        )
        emp_card.setStyle(TableStyle([
            ('BACKGROUND', (0,0), (-1,-1), SOFTER),
            ('VALIGN', (0,0), (-1,-1), 'MIDDLE'),
            ('LEFTPADDING', (0,0), (-1,-1), 22),
            ('RIGHTPADDING', (0,0), (-1,-1), 22),
            ('ROUNDEDCORNERS', [8, 8, 8, 8]),
        ]))
        elements.append(emp_card)
        elements.append(Spacer(1, 8))

        meta_items = [
            ("DEPARTMENT",  profile.department if profile else '—'),
            ("DESIGNATION", profile.designation if profile else '—'),
            ("SHIFT",       shift.name if shift else '—'),
            ("MANAGER",     (profile.manager.full_name
                             if profile and profile.manager else '—')),
        ]
        meta_labels = [Paragraph(l, s_meta_label) for l, _ in meta_items]
        meta_values = [Paragraph(v, s_meta_value) for _, v in meta_items]

        meta_table = Table([meta_labels, meta_values], colWidths=[PAGE_W / 4] * 4)
        meta_table.setStyle(TableStyle([
            ('BACKGROUND', (0,0), (-1,-1), SOFTER),
            ('VALIGN', (0,0), (-1,-1), 'TOP'),
            ('LEFTPADDING', (0,0), (-1,-1), 20),
            ('RIGHTPADDING', (0,0), (-1,-1), 10),
            ('TOPPADDING', (0,0), (-1,0), 12),
            ('BOTTOMPADDING', (0,0), (-1,0), 2),
            ('TOPPADDING', (0,1), (-1,1), 0),
            ('BOTTOMPADDING', (0,1), (-1,1), 14),
            ('ROUNDEDCORNERS', [8, 8, 8, 8]),
        ]))
        elements.append(meta_table)
        elements.append(Spacer(1, 22))

        ot_h = int(emp_data['overtime_minutes'] // 60)
        ot_m = int(emp_data['overtime_minutes'] % 60)
        ot_str = f"{ot_h}h {ot_m}m" if (ot_h or ot_m) else "0h"

        kpis = [
            ("WORKING DAYS", str(emp_data['working_days'])),
            ("PRESENT",      str(emp_data['present'])),
            ("ABSENT",       str(emp_data['absent'])),
            ("LEAVE",        str(emp_data['leave'])),
            ("OVERTIME",     ot_str),
        ]
        kpi_labels = [Paragraph(l, s_kpi_label) for l, _ in kpis]
        kpi_values = [Paragraph(v, s_kpi_value) for _, v in kpis]

        kpi_table = Table([kpi_labels, kpi_values],
                          colWidths=[PAGE_W / 5] * 5,
                          rowHeights=[9 * mm, 18 * mm])
        kpi_table.setStyle(TableStyle([
            ('BACKGROUND', (0,0), (-1,-1), SOFT),
            ('VALIGN', (0,0), (-1,-1), 'MIDDLE'),
            ('ALIGN', (0,0), (-1,-1), 'CENTER'),
            ('LEFTPADDING', (0,0), (-1,-1), 4),
            ('RIGHTPADDING', (0,0), (-1,-1), 4),
            ('TOPPADDING', (0,0), (-1,-1), 4),
            ('BOTTOMPADDING', (0,0), (-1,-1), 4),
            ('LINEAFTER', (0,0), (-2,-1), 1, WHITE),
            ('ROUNDEDCORNERS', [8, 8, 8, 8]),
        ]))
        elements.append(kpi_table)
        elements.append(Spacer(1, 22))

        elements.append(Paragraph("DAILY ATTENDANCE", s_section))
        elements.append(Spacer(1, 10))

        thead_row = [
            Paragraph("DATE",      s_thead),
            Paragraph("DAY",       s_thead_c),
            Paragraph("STATUS",    s_thead_c),
            Paragraph("CHECK IN",  s_thead_c),
            Paragraph("CHECK OUT", s_thead_c),
            Paragraph("HOURS",     s_thead_r),
        ]

        daily_rows = [thead_row]
        weekend_idx = []
        for ridx, day in enumerate(daily, start=1):
            if day['day_name'] in ('Saturday', 'Sunday'):
                weekend_idx.append(ridx)
            daily_rows.append([
                Paragraph(day['date'].strftime('%d %b'), s_cell_date),
                Paragraph(day['day_name'][:3].upper(),   s_cell_day),
                chip(day['status']),
                Paragraph(day['check_in']  or '—',       s_cell_c),
                Paragraph(day['check_out'] or '—',       s_cell_c),
                Paragraph(day['working_hours'] or '—',   s_cell_r),
            ])

        daily_cols = [
            PAGE_W * 0.12, PAGE_W * 0.09, PAGE_W * 0.22,
            PAGE_W * 0.19, PAGE_W * 0.19, PAGE_W * 0.19,
        ]

        daily_table = Table(daily_rows, colWidths=daily_cols, repeatRows=1)
        daily_style = [
            ('VALIGN', (0,0), (-1,-1), 'MIDDLE'),
            ('LEFTPADDING', (0,0), (-1,-1), 10),
            ('RIGHTPADDING', (0,0), (-1,-1), 10),
            ('TOPPADDING', (0,0), (-1,-1), 8),
            ('BOTTOMPADDING', (0,0), (-1,-1), 8),
            ('BACKGROUND', (0,0), (-1,0), INK),
            ('TOPPADDING', (0,0), (-1,0), 12),
            ('BOTTOMPADDING', (0,0), (-1,0), 12),
            ('LINEBELOW', (0,1), (-1,-1), 0.5, HAIR),
            ('BOX', (0,0), (-1,-1), 0.75, LIGHTER),
            ('ROUNDEDCORNERS', [8, 8, 8, 8]),
        ]
        for ridx in weekend_idx:
            daily_style.append(('BACKGROUND', (0,ridx), (-1,ridx), SOFTER))

        daily_table.setStyle(TableStyle(daily_style))
        elements.append(daily_table)

        elements.append(Spacer(1, 24))

        footer = Table(
            [[
                Paragraph(f"<b>EMPLOYEE ID</b><br/>"
                          f"<font color='#64748b'>{emp_uid}</font>", s_footer_val),
                Paragraph(f"<b>PERIOD</b><br/>"
                          f"<font color='#64748b'>{month_label}</font>", s_footer_val),
                Paragraph(f"<b>GENERATED</b><br/>"
                          f"<font color='#64748b'>{now_str}</font>", s_footer_val),
                Paragraph(f"<b>PAGE</b><br/>"
                          f"<font color='#64748b'>{page_idx + 1} of {total}</font>", s_footer_val),
            ]],
            colWidths=[PAGE_W / 4] * 4,
        )
        footer.setStyle(TableStyle([
            ('BACKGROUND', (0,0), (-1,-1), SOFTER),
            ('VALIGN', (0,0), (-1,-1), 'TOP'),
            ('LEFTPADDING', (0,0), (-1,-1), 16),
            ('RIGHTPADDING', (0,0), (-1,-1), 12),
            ('TOPPADDING', (0,0), (-1,-1), 12),
            ('BOTTOMPADDING', (0,0), (-1,-1), 12),
            ('ROUNDEDCORNERS', [8, 8, 8, 8]),
        ]))
        elements.append(footer)
        elements.append(Spacer(1, 10))
        elements.append(Paragraph(
            "This is a system-generated attendance report. "
            "For queries, contact your HR administrator.",
            s_footer_note,
        ))

    doc.build(elements)
    buffer.seek(0)

    month_name = first_day.strftime('%B_%Y')
    if download_type == 'single' and len(employees) == 1:
        emp = employees[0]
        emp_id = (emp.profile.employee_id
                  if hasattr(emp, 'profile') and emp.profile
                  else f"EMP{emp.id:04d}")
        filename = f"attendance_{emp_id}_{month_name}.pdf"
    else:
        filename = f"attendance_{month_name}.pdf"

    return FileResponse(buffer, as_attachment=True, filename=filename)
    
    

# *********************payroll


@login_required
@hr_admin_required
@payroll_required
@company_required
def payroll_dashboard(request):
    from .utils import get_user_company
    from django.db.models import Sum, Count, Q
    from datetime import date

    if request.user.is_superuser:
        company = Company.objects.first()
    else:
        company = get_user_company(request)

    # ── Month & Year Filter Logic ──
    today = date.today()
    try:
        current_month = int(request.GET.get('month', today.month))
        current_year = int(request.GET.get('year', today.year))
    except ValueError:
        current_month = today.month
        current_year = today.year
        
    month_name = date(current_year, current_month, 1).strftime('%B')

    # ── Employee counts ──
    total_employees = EmployeeProfile.objects.filter(company=company).count()
    employees_with_salary = EmployeeSalary.objects.filter(
        company=company, status='active'
    ).values('employee').distinct().count()

    # ── Salary config totals (Ye active salaries ka hoga) ──
    salary_agg = EmployeeSalary.objects.filter(
        company=company, status='active'
    ).aggregate(
        total_basic=Sum('basic_salary'),
        total_hra=Sum('hra'),
        total_allowance=Sum('allowance'),
        total_gross=Sum('gross_salary'),
    )

    # ── Payroll totals (SIRF SELECTED MONTH KA) ──
    payroll_agg = Payroll.objects.filter(
        company=company,
        month=current_month,   # <-- Month Filter
        year=current_year      # <-- Year Filter
    ).aggregate(
        total_ot=Sum('overtime_amount'),
        total_unpaid_deduction=Sum('unpaid_leave_deduction'),
        total_other_deduction=Sum('other_deduction'),
        total_net=Sum('net_salary'),
    )

    # ── Payroll status counts (SIRF SELECTED MONTH KA) ──
    payroll_stats = Payroll.objects.filter(
        company=company,
        month=current_month,   # <-- Month Filter
        year=current_year      # <-- Year Filter
    ).aggregate(
        draft=Count('id', filter=Q(status='draft')),
        processed=Count('id', filter=Q(status='processed')),
        paid=Count('id', filter=Q(status='paid')),
    )

    # Dropdown ke liye months list
    months_list = [
        (1, 'January'), (2, 'February'), (3, 'March'), (4, 'April'),
        (5, 'May'), (6, 'June'), (7, 'July'), (8, 'August'),
        (9, 'September'), (10, 'October'), (11, 'November'), (12, 'December')
    ]

    context = {
        'current_month': current_month,
        'current_year': current_year,
        'month_name': month_name,
        'months_list': months_list,

        'total_employees': total_employees,
        'employees_with_salary': employees_with_salary,
        'employees_without_salary': total_employees - employees_with_salary,

        'total_basic': salary_agg['total_basic'] or 0,
        'total_hra': salary_agg['total_hra'] or 0,
        'total_allowance': salary_agg['total_allowance'] or 0,
        'total_gross': salary_agg['total_gross'] or 0,

        'total_overtime': payroll_agg['total_ot'] or 0,
        'total_unpaid_leave_deduction': payroll_agg['total_unpaid_deduction'] or 0,
        'total_other_deduction': payroll_agg['total_other_deduction'] or 0,
        'total_net': payroll_agg['total_net'] or 0,

        'draft_payroll': payroll_stats['draft'] or 0,
        'processed_payroll': payroll_stats['processed'] or 0,
        'paid_payroll': payroll_stats['paid'] or 0,
    }
    return render(request, 'payroll/dashboard.html', context)
    


@login_required
@hr_admin_required
@payroll_required
@company_required
def employee_salary_list(request):
    from .utils import get_user_company
    
    if request.user.is_superuser:
        employees = EmployeeProfile.objects.all().order_by('full_name')
    else:
        company = get_user_company(request)
        employees = EmployeeProfile.objects.filter(company=company).order_by('full_name')
    
    salary_data = []
    for emp in employees:
        salary = EmployeeSalary.objects.filter(employee=emp, status='active').first()
        salary_data.append({
            'employee': emp,
            'has_salary': salary is not None,
            'salary': salary,
        })
    return render(request, 'payroll/employee_salary_list.html', {'salary_data': salary_data})
    
@login_required
@hr_admin_required
@payroll_required
@company_required
def employee_salary_create(request):
    from .utils import get_user_company
    from decimal import Decimal

    user_company = get_user_company(request)

    if request.user.is_superuser:
        employees = EmployeeProfile.objects.all().order_by('full_name')
    else:
        employees = EmployeeProfile.objects.filter(company=user_company).order_by('full_name')

    if request.method == 'POST':
        employee_id = request.POST.get('employee')
        salary_type = request.POST.get('salary_type')
        basic_salary = Decimal(request.POST.get('basic_salary') or 0)
        hra = Decimal(request.POST.get('hra') or 0)
        allowance = Decimal(request.POST.get('allowance') or 0)
        # overtime_rate = Decimal(request.POST.get('overtime_rate') or 0)   # ✅ NEW
        effective_from = request.POST.get('effective_from')

        # ── Stage 5: statutory deduction fields ──
        city_type = request.POST.get('city_type', 'non_metro')
        enable_epf_esi = request.POST.get('enable_epf_esi') == 'on'
        epf_rate = Decimal(request.POST.get('epf_rate') or '12.00')
        apply_epf_ceiling = request.POST.get('apply_epf_ceiling') == 'on'
        esi_rate = Decimal(request.POST.get('esi_rate') or '0.75')
        enable_tds = request.POST.get('enable_tds') == 'on'
        monthly_tds = Decimal(request.POST.get('monthly_tds') or 0)

        if not employee_id:
            messages.error(request, 'Please select an employee.')
            return redirect('employee_salary_create')

        if request.user.is_superuser:
            employee = get_object_or_404(EmployeeProfile, id=employee_id)
        else:
            employee = get_object_or_404(
                EmployeeProfile, id=employee_id, company=user_company
            )

        company = employee.company
        if not company:
            messages.error(request, f'{employee.full_name} has no company assigned.')
            return redirect('employee_salary_create')

        existing = EmployeeSalary.objects.filter(employee=employee, status='active').first()
        if existing:
            messages.error(request, 'Salary is already configured for this employee.')
            return redirect('employee_salary_edit', pk=existing.id)

        _sal = EmployeeSalary(
            company=company,
            employee=employee,
            salary_type=salary_type,
            basic_salary=basic_salary,
            hra=hra,
            allowance=allowance,
            # overtime_rate=overtime_rate,        # ✅ NEW
            # ❌ REMOVED: deduction=deduction,
            effective_from=effective_from,
            status='active',
            # ── Stage 5: statutory fields ──
            city_type=city_type,
            enable_epf_esi=enable_epf_esi,
            epf_rate=epf_rate,
            apply_epf_ceiling=apply_epf_ceiling,
            esi_rate=esi_rate,
            enable_tds=enable_tds,
            monthly_tds=monthly_tds,
        )
        try:
            _sal.full_clean()
        except ValidationError as e:
            first_error = e.messages[0] if e.messages else 'Invalid salary data.'
            messages.error(request, f'Invalid salary: {first_error}')
            return redirect('employee_salary_create')

        _sal.save()
        messages.success(request, f'Salary added for {employee.full_name}')
        return redirect('employee_salary_list')

    return render(request, 'payroll/employee_salary_form.html', {
        'employees': employees,
        'action': 'Add',
    })



@login_required
@hr_admin_required
@payroll_required
@company_required
def employee_salary_edit(request, pk):
    from .utils import get_user_company
    from decimal import Decimal

    if request.user.is_superuser:
        salary = get_object_or_404(EmployeeSalary, id=pk)
    else:
        company = get_user_company(request)
        salary = get_object_or_404(EmployeeSalary, id=pk, company=company)

    if request.method == 'POST':
        salary.salary_type = request.POST.get('salary_type')
        salary.basic_salary = Decimal(request.POST.get('basic_salary') or 0)
        salary.hra = Decimal(request.POST.get('hra') or 0)
        salary.allowance = Decimal(request.POST.get('allowance') or 0)
        # salary.overtime_rate = Decimal(request.POST.get('overtime_rate') or 0)   # ✅ NEW
        # ❌ REMOVED: salary.deduction = ...
        salary.effective_from = request.POST.get('effective_from')
        salary.status = request.POST.get('status')

        # ── Stage 5: statutory deduction fields ──
        salary.city_type = request.POST.get('city_type', 'non_metro')
        salary.enable_epf_esi = request.POST.get('enable_epf_esi') == 'on'
        salary.epf_rate = Decimal(request.POST.get('epf_rate') or '12.00')
        salary.apply_epf_ceiling = request.POST.get('apply_epf_ceiling') == 'on'
        salary.esi_rate = Decimal(request.POST.get('esi_rate') or '0.75')
        salary.enable_tds = request.POST.get('enable_tds') == 'on'
        salary.monthly_tds = Decimal(request.POST.get('monthly_tds') or 0)

        try:
            salary.full_clean()
        except ValidationError as e:
            first_error = e.messages[0] if e.messages else 'Invalid salary data.'
            messages.error(request, f'Invalid salary: {first_error}')
            return redirect('employee_salary_edit', pk=pk)

        salary.save()
        messages.success(request, 'Salary updated successfully')
        return redirect('employee_salary_list')

    return render(request, 'payroll/employee_salary_form.html', {
        'salary': salary,
        'action': 'Edit',
    })



@login_required
@hr_admin_required
@payroll_required
@company_required
def payroll_processing(request):
    from .utils import get_user_company, calculate_monthly_payroll
    from datetime import datetime as dt

    if request.user.is_superuser:
        company = Company.objects.first()
    else:
        company = get_user_company(request)

    month = int(request.GET.get('month', dt.now().month))
    year = int(request.GET.get('year', dt.now().year))

    # ── Resolve ONE salary per employee (latest effective_from ≤ month end) ──
    from datetime import date as _date_cls
    from calendar import monthrange as _mr
    _, _last_num = _mr(year, month)
    _month_end = _date_cls(year, month, _last_num)

    _all = EmployeeSalary.objects.filter(
        company=company,
        status='active',
        effective_from__lte=_month_end,
    ).select_related('employee', 'employee__user').order_by('employee_id', '-effective_from')

    _seen = set()
    active_salaries = []
    for _s in _all:
        if _s.employee_id in _seen:
            continue
        _seen.add(_s.employee_id)
        active_salaries.append(_s)

    payroll_data = []
    for salary in active_salaries:
        emp = salary.employee
        # Calculate fresh (or read existing)
        calc = calculate_monthly_payroll(emp, year, month, salary)
        existing = Payroll.objects.filter(
            company=company, employee=emp, month=month, year=year
        ).first()
        payroll_data.append({
            'employee': emp,
            'salary': salary,
            'calc': calc,
            'has_payroll': existing is not None,
            'payroll': existing,
        })

    context = {
        'payroll_data': payroll_data,
        'month': month,
        'year': year,
        'months': range(1, 13),
        'years': range(2020, 2031),
    }
    return render(request, 'payroll/payroll_processing.html', context)



@login_required
@hr_admin_required
@payroll_required
@company_required
def payroll_generate(request):
    from .utils import get_user_company, calculate_monthly_payroll
    
    if request.method != 'POST':
        return redirect('payroll_processing')

    if request.user.is_superuser:
        company = Company.objects.first()
    else:
        company = get_user_company(request)

    month = int(request.POST.get('month'))
    year = int(request.POST.get('year'))

    # ── Resolve ONE salary per employee (latest effective_from ≤ month end) ──
    from datetime import date as _date_cls
    from calendar import monthrange as _mr
    _, _last_num = _mr(year, month)
    _month_end = _date_cls(year, month, _last_num)

    _all_salaries = EmployeeSalary.objects.filter(
        company=company,
        status='active',
        effective_from__lte=_month_end,
    ).order_by('employee_id', '-effective_from')

    _seen = set()
    salaries = []
    for _s in _all_salaries:
        if _s.employee_id in _seen:
            continue
        _seen.add(_s.employee_id)
        salaries.append(_s)

    created = 0
    for salary in salaries:
        emp = salary.employee

        # ═══════════════════════════════════════════════════════════
        #  Step 0 — Regeneration-safe cleanup (X1 + X2 fixes)
        # ═══════════════════════════════════════════════════════════
        # Skip only if payroll is already PAID (protect finalized records)
        if Payroll.objects.filter(
            company=company, employee=emp, month=month, year=year,
            status__in=['paid', 'processed'],
        ).exists():
            continue

        # Delete existing DRAFT payroll — will be regenerated below
        Payroll.objects.filter(
            company=company, employee=emp, month=month, year=year,
            status='draft',
        ).delete()

        # Reset PROCESSED LateDeductions back to PENDING_PAYROLL so
        # sync_late_deductions can rebuild them (X2 fix).
        # Preserves CANCELLED rows.
        try:
            from datetime import date as _date_c
            from calendar import monthrange as _mr
            from .models import LateDeduction as _LD_CLEANUP

            _, _last_num = _mr(year, month)
            _first_c = _date_c(year, month, 1)
            _last_c  = _date_c(year, month, _last_num)

            _n_reset = _LD_CLEANUP.objects.filter(
                employee=emp,
                attendance_date__gte=_first_c,
                attendance_date__lte=_last_c,
                status='PROCESSED',
            ).update(
                status='PENDING_PAYROLL',
                payroll=None,
            )
            if _n_reset:
                print(f"[late-deduction] {emp.employee_id} {month:02d}/{year}: {_n_reset} reset to PENDING")
        except Exception as e:
            print(f"[late-deduction] reset PROCESSED ERROR for {emp.employee_id}: {e}")

        # ─── Step 1: Sync late deduction ledger FIRST ───
        try:
            from .utils import sync_late_deductions
            n = sync_late_deductions(emp, year, month)
            if n:
                print(f"[late-deduction] {emp.employee_id} {month:02d}/{year}: {n} transaction(s)")
        except Exception as e:
            print(f"[late-deduction] ERROR for {emp.employee_id}: {e}")

        # ─── Step 2: Calculate payroll (reads from LateDeduction) ───
        calc = calculate_monthly_payroll(emp, year, month, salary)

        # ─── Step 3: Save payroll row ───
        payroll_row = Payroll.objects.create(
            company=company,
            employee=emp,
            month=month,
            year=year,
            basic_salary=calc['basic_salary'],
            hra=calc['hra'],
            allowance=calc['allowance'],
            gross_salary=calc['gross_salary'],
            working_days=calc['working_days'],
            present_days=calc['present_days'],
            absent_days=calc['absent_days'],
            paid_leave_days=calc['paid_leave_days'],
            unpaid_leave_days=calc['unpaid_leave_days'],
            overtime_hours=calc['overtime_hours'],
            overtime_rate=calc['overtime_rate'],
            overtime_amount=calc['overtime_amount'],
            # ── Split OT (regular vs weekend) ──
            regular_ot_hours=calc.get('regular_ot_hours', Decimal('0')),
            weekend_ot_hours=calc.get('weekend_ot_hours', Decimal('0')),
            regular_ot_amount=calc.get('regular_ot_amount', Decimal('0')),
            weekend_ot_amount=calc.get('weekend_ot_amount', Decimal('0')),
            weekend_ot_rate=calc.get('weekend_ot_rate', Decimal('0')),
            absent_deduction=calc['absent_deduction'],
            # ── Half-Day (snapshot for display) ──
            half_day_days=calc.get('half_day_days', Decimal('0')),
            half_day_deduction=calc.get('half_day_deduction', Decimal('0')),
            unpaid_leave_deduction=calc['unpaid_leave_deduction'],
            other_deduction=calc['other_deduction'],
            deduction=calc['other_deduction'],  # keep old field in sync

            # ── Late Coming (from LateComingRule) ──
            late_days=calc['late_days'],
            late_halfday_days=calc['late_halfday_days'],
            late_deduction=calc['late_deduction'],
            late_halfday_deduction=calc['late_halfday_deduction'],

            late_penalty_days=calc['late_penalty_days'],
            late_leave_days=calc['late_leave_days'],
            late_lop_days=calc['late_lop_days'],

            # ── Stage 7: statutory deductions ──
            epf_deduction=calc.get('epf_deduction', Decimal('0')),
            esi_deduction=calc.get('esi_deduction', Decimal('0')),
            tds_deduction=calc.get('tds_deduction', Decimal('0')),

            net_salary=calc['net_payable'],
            status='draft',
        )
        created += 1


        # ─── Step 4: Mark late deduction transactions as PROCESSED ───
        try:
            from datetime import date as _date
            from .models import LateDeduction as _LD

            _first = _date(year, month, 1)
            if month == 12:
                _last = _date(year + 1, 1, 1)
            else:
                _last = _date(year, month + 1, 1)

            n_marked = _LD.objects.filter(
                employee=emp,
                attendance_date__gte=_first,
                attendance_date__lt=_last,
                status='PENDING_PAYROLL',
            ).update(
                status='PROCESSED',
                payroll=payroll_row,
            )
            if n_marked:
                print(f"[late-deduction] {emp.employee_id} {month:02d}/{year}: {n_marked} marked PROCESSED")
        except Exception as e:
            print(f"[late-deduction] mark-processed ERROR for {emp.employee_id}: {e}")

        # ─── Step 5: Notify employee if LOP/salary deduction was applied ───
        try:
            _lop_days = Decimal(str(calc.get('late_lop_days', 0) or 0))
            _lop_amt  = Decimal(str(calc.get('late_deduction', 0) or 0))

            if _lop_amt > 0:
                _mark_count = calc.get('late_days', 0)
                _mark_word  = 'mark' if _mark_count == 1 else 'marks'

                _msg = (
                    f"Late arrival penalty applied for {month:02d}/{year}.\n"
                    f"{_mark_count} late {_mark_word} resulted in "
                    f"{_lop_days} day(s) salary deduction.\n"
                    f"Amount: ₹{_lop_amt:.2f} will be deducted from your salary."
                )

                # Leave-absorption portion (if any) — separate info line
                _leave_absorbed = Decimal(str(calc.get('late_leave_days', 0) or 0))
                if _leave_absorbed > 0:
                    _msg += (
                        f"\nAdditionally, {_leave_absorbed} day(s) was absorbed "
                        f"from your leave balance."
                    )

                create_notification(
                    emp.user,
                    _msg,
                    notification_type='info',
                )
        except Exception as e:
            print(f"[late-deduction] notify ERROR for {emp.employee_id}: {e}")
                

    messages.success(request, f'Generated {created} payroll records for {month}/{year}')
    return redirect('payroll_processing')
    

@login_required
@hr_admin_required
@payroll_required
@company_required
def payroll_process(request, pk):
    from .utils import get_user_company
    
    if request.user.is_superuser:
        payroll = get_object_or_404(Payroll, id=pk)
    else:
        payroll = get_object_or_404(
            Payroll, id=pk, company=get_user_company(request)
        )
    
    payroll.status = 'processed'
    payroll.save()
    messages.success(request, 'Payroll processed')
    return redirect('payroll_processing')



@login_required
@hr_admin_required
@payroll_required
@company_required
def payroll_paid(request, pk):
    from .utils import get_user_company
    
    if request.user.is_superuser:
        payroll = get_object_or_404(Payroll, id=pk)
    else:
        payroll = get_object_or_404(
            Payroll, id=pk, company=get_user_company(request)
        )
    
    payroll.status = 'paid'
    payroll.save()
    messages.success(request, 'Payroll marked as Paid')
    return redirect('payroll_processing')


def payroll_list(request):
    from .utils import get_user_company
    from datetime import datetime as _dt
    from calendar import month_name as _month_name

    # Read month/year from query params (default = current month)
    try:
        month = int(request.GET.get('month', _dt.now().month))
    except (TypeError, ValueError):
        month = _dt.now().month
    try:
        year = int(request.GET.get('year', _dt.now().year))
    except (TypeError, ValueError):
        year = _dt.now().year

    if month < 1 or month > 12:
        month = _dt.now().month

    # ── Compute prev / next month (handles Dec→Jan, Jan→Dec) ──
    if month == 1:
        prev_month, prev_year = 12, year - 1
    else:
        prev_month, prev_year = month - 1, year

    if month == 12:
        next_month, next_year = 1, year + 1
    else:
        next_month, next_year = month + 1, year

    # ── Is this the current month? (to highlight or offer "Today") ──
    today = _dt.now()
    is_current_month = (month == today.month and year == today.year)

    # ── Permission-aware base queryset ──
    if request.user.is_superuser:
        base_qs = Payroll.objects.all()
    else:
        company = get_user_company(request)
        base_qs = Payroll.objects.filter(company=company)

    # ── Filtered list for selected month ──
    payrolls = base_qs.filter(month=month, year=year).order_by('employee__employee_id')

    return render(request, 'payroll/payroll_list.html', {
        'payrolls': payrolls,
        'month': month,
        'year': year,
        'current_label': f"{_month_name[month]} {year}",
        'prev_month': prev_month,
        'prev_year': prev_year,
        'prev_label': f"{_month_name[prev_month]} {prev_year}",
        'next_month': next_month,
        'next_year': next_year,
        'next_label': f"{_month_name[next_month]} {next_year}",
        'is_current_month': is_current_month,
        'total_payslips': payrolls.count(),
    })


@login_required
@hr_admin_required
@company_required
def payroll_delete(request, pk):
    """
    Delete a payroll record — ONLY if it's still a Draft.
    Processed and Paid records are locked forever.
    """
    if request.user.is_superuser:
        payroll = get_object_or_404(Payroll, id=pk)
    else:
        payroll = get_object_or_404(
            Payroll, id=pk, company=get_user_company(request)
        )

    # Only Drafts can be deleted
    if payroll.status.lower() != 'draft':
        messages.error(
            request,
            f"This payroll is already '{payroll.status}' and cannot be deleted. "
            f"Only Draft payrolls can be regenerated."
        )
        return redirect('payroll_list')

    if request.method == 'POST':
        month = payroll.month
        year = payroll.year
        employee_name = (
            payroll.employee.full_name or payroll.employee.user.username
        )
        payroll.delete()

        messages.success(
            request,
            f"Draft payroll for {employee_name} ({month}/{year}) deleted. "
            f"You can now regenerate it from Payroll Processing."
        )
        return redirect('payroll_list')

    return render(request, 'payroll/payroll_confirm_delete.html', {
        'payroll': payroll,
    })




@login_required
@hr_admin_required
@payroll_required
@company_required
def payslip_pdf(request, pk):
    from .utils import get_user_company, number_to_words
    from reportlab.lib.pagesizes import A4
    from reportlab.platypus import (
        SimpleDocTemplate, Paragraph, Spacer, Table, TableStyle, HRFlowable,
    )
    from reportlab.lib import colors
    from reportlab.lib.styles import getSampleStyleSheet, ParagraphStyle
    from reportlab.lib.units import mm
    from reportlab.lib.enums import TA_LEFT, TA_RIGHT, TA_CENTER
    from io import BytesIO
    from django.http import FileResponse
    from decimal import Decimal

    # ─── Ownership check ───
    if request.user.is_superuser:
        payroll = get_object_or_404(Payroll, id=pk)
    else:
        payroll = get_object_or_404(
            Payroll, id=pk, company=get_user_company(request)
        )

    employee = payroll.employee
    company = payroll.company

    BLACK = colors.HexColor('#000000')
    WHITE = colors.HexColor('#ffffff')
    DARK  = colors.HexColor('#555555')      # for header background

    # ─── Values ───
    def d(v):
        return v if v is not None else Decimal('0')

    hra       = d(payroll.hra)
    ot_amount = d(payroll.overtime_amount)
    abs_ded   = d(payroll.absent_deduction)
    ul_ded    = d(payroll.unpaid_leave_deduction)
    other_ded = d(payroll.other_deduction)

    # ─── Recompute present & split half-day (from attendance) ───
    att_records = Attendance.objects.filter(
        user=employee.user,
        date__year=payroll.year,
        date__month=payroll.month,
    )

    # Use the payroll's stored snapshot — already computed with strict policy
    present_display = Decimal(str(payroll.present_days or 0))

    half_day_count = 0
    for att in att_records:
        if att.status == 'Half-Day':
            half_day_count += 1

    half_day_units    = Decimal(str(half_day_count)) * Decimal('0.5')

    # Payroll.absent_days includes the half-day portion → strip it
    total_absent_days = Decimal(str(payroll.absent_days or 0))
    pure_absent_days  = max(Decimal('0'), total_absent_days - half_day_units)

    # ── Use STORED deduction values (no recompute) ──
    half_day_deduction = d(payroll.half_day_deduction)
    pure_absent_deduction = (abs_ded - half_day_deduction).quantize(Decimal('0.01'))

    # Format helper for display (shows 23.5 instead of 23)
    def fmt_days(v):
        v = Decimal(str(v or 0))
        s = format(v, 'f')                # fixed-point: never scientific
        # Remove trailing zeros — 23.0 → 23, 23.50 → 23.5, 20 → 20
        if '.' in s:
            s = s.rstrip('0').rstrip('.')
        return s

    gross     = d(payroll.gross_salary) + ot_amount
    epf_ded   = d(payroll.epf_deduction)
    esi_ded   = d(payroll.esi_deduction)
    tds_ded   = d(payroll.tds_deduction)
    total_ded = (
        abs_ded
        + ul_ded
        + other_ded
        + d(payroll.late_deduction)
        + d(payroll.late_halfday_deduction)
        + epf_ded
        + esi_ded
        + tds_ded
    )
    net       = d(payroll.net_salary)

    # ─── Document ───
    buffer = BytesIO()
    doc = SimpleDocTemplate(
        buffer, pagesize=A4,
        topMargin=16 * mm, bottomMargin=16 * mm,
        leftMargin=18 * mm, rightMargin=18 * mm,
        title=f"Payslip — {employee.full_name or employee.user.username} — "
              f"{payroll.month:02d}/{payroll.year}",
        author=company.name if company else 'HRMS',
        subject='Payslip',
    )

    PAGE_W = doc.width

    # ═══════════════════════════════════════════════════
    # STYLES
    # ═══════════════════════════════════════════════════
    styles = getSampleStyleSheet()

    # ── Masthead ──
    company_style = ParagraphStyle(
        'Company', parent=styles['Normal'],
        fontName='Helvetica-Bold', fontSize=16,
        textColor=BLACK, leading=19,
    )
    period_big_style = ParagraphStyle(
        'PeriodBig', parent=styles['Normal'],
        fontName='Helvetica-Bold', fontSize=14,
        textColor=BLACK, leading=16,
        alignment=TA_RIGHT,
    )

    # ── Section label (uppercase, small) ──
    section_label_style = ParagraphStyle(
        'SectionLabel', parent=styles['Normal'],
        fontName='Helvetica-Bold', fontSize=7.5,
        textColor=BLACK, leading=9.5,
    )

    # ── Field labels / values ──
    field_label_style = ParagraphStyle(
        'FieldLabel', parent=styles['Normal'],
        fontName='Helvetica', fontSize=7,
        textColor=BLACK, leading=9,
    )
    field_value_style = ParagraphStyle(
        'FieldValue', parent=styles['Normal'],
        fontName='Helvetica', fontSize=9.5,
        textColor=BLACK, leading=12,
    )
    field_value_bold_style = ParagraphStyle(
        'FieldValueBold', parent=styles['Normal'],
        fontName='Helvetica-Bold', fontSize=9.5,
        textColor=BLACK, leading=12,
    )

    # ── Table headers — WHITE on DARK ──
    col_header_style = ParagraphStyle(
        'ColHeader', parent=styles['Normal'],
        fontName='Helvetica-Bold', fontSize=8,
        textColor=WHITE, leading=10,
    )
    col_header_right_style = ParagraphStyle(
        'ColHeaderRight', parent=styles['Normal'],
        fontName='Helvetica-Bold', fontSize=8,
        textColor=WHITE, leading=10,
        alignment=TA_RIGHT,
    )

    # ── Table body cells ──
    cell_style = ParagraphStyle(
        'Cell', parent=styles['Normal'],
        fontName='Helvetica', fontSize=9,
        textColor=BLACK, leading=11.5,
    )
    cell_amount_style = ParagraphStyle(
        'CellAmount', parent=styles['Normal'],
        fontName='Helvetica', fontSize=9,
        textColor=BLACK, leading=11.5,
        alignment=TA_RIGHT,
    )
    cell_bold_style = ParagraphStyle(
        'CellBold', parent=styles['Normal'],
        fontName='Helvetica-Bold', fontSize=9,
        textColor=BLACK, leading=11.5,
    )
    cell_bold_amount_style = ParagraphStyle(
        'CellBoldAmount', parent=styles['Normal'],
        fontName='Helvetica-Bold', fontSize=9,
        textColor=BLACK, leading=11.5,
        alignment=TA_RIGHT,
    )

    # ── Net payable ──
    net_label_style = ParagraphStyle(
        'NetLabel', parent=styles['Normal'],
        fontName='Helvetica-Bold', fontSize=9,
        textColor=BLACK, leading=11,
        alignment=TA_RIGHT,
    )
    net_amount_style = ParagraphStyle(
        'NetAmount', parent=styles['Normal'],
        fontName='Helvetica-Bold', fontSize=18,
        textColor=BLACK, leading=20,
        alignment=TA_RIGHT,
    )

    words_style = ParagraphStyle(
        'Words', parent=styles['Normal'],
        fontName='Helvetica-Oblique', fontSize=8,
        textColor=BLACK, leading=10,
    )
    footer_style = ParagraphStyle(
        'Footer', parent=styles['Normal'],
        fontName='Helvetica', fontSize=7,
        textColor=BLACK, leading=9.5,
    )
    footer_note_style = ParagraphStyle(
        'FooterNote', parent=styles['Normal'],
        fontName='Helvetica-Oblique', fontSize=7,
        textColor=BLACK, leading=9.5, alignment=TA_CENTER,
    )

    elements = []

    # ═══════════════════════════════════════════════════
    # MASTHEAD
    # ═══════════════════════════════════════════════════
    masthead = Table(
        [[
            Paragraph(
                (company.name if company else 'HRMS').upper()
                + "<br/>"
                + "<font size='8' face='Helvetica'>Salary Statement</font>",
                company_style,
            ),
            Paragraph(
                "<font size='8'>P A Y S L I P</font><br/>"
                f"<font size='14'><b>{payroll.month:02d}/{payroll.year}</b></font><br/>"
                f"<font size='7'>Issued "
                f"{timezone.localtime(timezone.now()).strftime('%d %b %Y')}</font>",
                period_big_style,
            ),
        ]],
        colWidths=[PAGE_W * 0.6, PAGE_W * 0.4],
    )
    masthead.setStyle(TableStyle([
        ('VALIGN',        (0,0), (-1,-1), 'TOP'),
        ('LEFTPADDING',   (0,0), (-1,-1), 0),
        ('RIGHTPADDING',  (0,0), (-1,-1), 0),
        ('TOPPADDING',    (0,0), (-1,-1), 0),
        ('BOTTOMPADDING', (0,0), (-1,-1), 0),
    ]))
    elements.append(masthead)
    elements.append(Spacer(1, 14))

    elements.append(HRFlowable(
        width="100%", thickness=1, color=BLACK,
        spaceBefore=0, spaceAfter=16,
    ))

    # ═══════════════════════════════════════════════════
    # EMPLOYEE + ATTENDANCE — two-column
    # ═══════════════════════════════════════════════════
    emp_name = employee.full_name or employee.user.username
    emp_id   = employee.employee_id or '—'
    dept     = employee.department or '—'
    desig    = employee.designation or '—'

    emp_block = [
        [Paragraph("EMPLOYEE", section_label_style), ''],
        [Paragraph("Name", field_label_style),
         Paragraph(emp_name, field_value_bold_style)],
        [Paragraph("ID", field_label_style),
         Paragraph(emp_id, field_value_style)],
        [Paragraph("Designation", field_label_style),
         Paragraph(desig, field_value_style)],
        [Paragraph("Department", field_label_style),
         Paragraph(dept, field_value_style)],
    ]
    emp_table = Table(emp_block, colWidths=[PAGE_W * 0.15, PAGE_W * 0.35])
    emp_table.setStyle(TableStyle([
        ('VALIGN',        (0,0), (-1,-1), 'TOP'),
        ('LEFTPADDING',   (0,0), (-1,-1), 0),
        ('RIGHTPADDING',  (0,0), (-1,-1), 8),
        ('TOPPADDING',    (0,0), (-1,-1), 1),
        ('BOTTOMPADDING', (0,0), (-1,-1), 4),
        ('BOTTOMPADDING', (0,0), (-1,0), 6),
    ]))

    att_block = [
        [Paragraph("ATTENDANCE", section_label_style), ''],
        [Paragraph("Working Days", field_label_style),
         Paragraph(str(payroll.working_days), field_value_style)],
        [Paragraph("Present", field_label_style),
         Paragraph(fmt_days(present_display), field_value_style)],
        [Paragraph("Absent", field_label_style),
         Paragraph(fmt_days(total_absent_days   ), field_value_style)],
        [Paragraph("Paid / Unpaid Leave", field_label_style),
         Paragraph(
             f"{payroll.paid_leave_days or 0} / {payroll.unpaid_leave_days or 0}",
             field_value_style,
         )],
    ]
    att_table = Table(att_block, colWidths=[PAGE_W * 0.22, PAGE_W * 0.28])
    att_table.setStyle(TableStyle([
        ('VALIGN',        (0,0), (-1,-1), 'TOP'),
        ('LEFTPADDING',   (0,0), (-1,-1), 0),
        ('RIGHTPADDING',  (0,0), (-1,-1), 0),
        ('TOPPADDING',    (0,0), (-1,-1), 1),
        ('BOTTOMPADDING', (0,0), (-1,-1), 4),
        ('BOTTOMPADDING', (0,0), (-1,0), 6),
    ]))

    layout_row = Table(
        [[emp_table, att_table]],
        colWidths=[PAGE_W * 0.5, PAGE_W * 0.5],
    )
    layout_row.setStyle(TableStyle([
        ('VALIGN',        (0,0), (-1,-1), 'TOP'),
        ('LEFTPADDING',   (0,0), (-1,-1), 0),
        ('RIGHTPADDING',  (0,0), (-1,-1), 0),
        ('TOPPADDING',    (0,0), (-1,-1), 0),
        ('BOTTOMPADDING', (0,0), (-1,-1), 0),
    ]))
    elements.append(layout_row)
    elements.append(Spacer(1, 20))

    # ═══════════════════════════════════════════════════
    # SALARY BREAKDOWN — with dark header + full grid
    # ═══════════════════════════════════════════════════
    elements.append(Paragraph("SALARY", section_label_style))
    elements.append(Spacer(1, 10))

    # ── Late penalty display values (leave + LOP split) ──
    _late_leave = d(payroll.late_leave_days)
    _late_lop   = d(payroll.late_lop_days)
    _late_amt   = d(payroll.late_deduction)

    _mark_count = payroll.late_days or 0
    _mark_word  = 'mark' if _mark_count == 1 else 'marks'
    _late_title = f"Late Penalty ({_mark_count} {_mark_word})"

    if _late_leave > 0 and _late_lop > 0:
        _late_sub = f"{_late_leave:.2f} day leave · {_late_lop:.2f} day LOP"
    elif _late_leave > 0:
        _late_sub = f"{_late_leave:.2f} day absorbed by leave"
    elif _late_lop > 0:
        _late_sub = f"{_late_lop:.2f} day salary cut"
    else:
        _late_sub = "—"

    _late_label_html = (
        f"{_late_title}<br/>"
        f"<font size='7' color='#64748b'>{_late_sub}</font>"
    )


    salary_data = [
        # Header row
        [
            Paragraph("Earnings", col_header_style),
            Paragraph("Amount", col_header_right_style),
            Paragraph("Deductions", col_header_style),
            Paragraph("Amount", col_header_right_style),
        ],
        # Basic / Absence
        [
            Paragraph("Basic", cell_style),
            Paragraph(f"Rs. {payroll.basic_salary:,.2f}", cell_amount_style),
            Paragraph(f"Absence ({fmt_days(pure_absent_days)} day)", cell_style),
            Paragraph(f"Rs. {pure_absent_deduction:,.2f}", cell_amount_style),
        ],
        # HRA / Half-Day
        [
            Paragraph("HRA", cell_style),
            Paragraph(f"Rs. {hra:,.2f}", cell_amount_style),
            Paragraph(f"Half-Day ({half_day_count} day)" if half_day_count > 0
                    else "Half-Day", cell_style),
            Paragraph(f"Rs. {half_day_deduction:,.2f}", cell_amount_style),
        ],
        # Allowance / Unpaid Leave
        [
            Paragraph("Allowance", cell_style),
            Paragraph(f"Rs. {payroll.allowance:,.2f}", cell_amount_style),
            Paragraph("Unpaid Leave", cell_style),
            Paragraph(f"Rs. {ul_ded:,.2f}", cell_amount_style),
        ],
        # Overtime / Other Deduction
        [
            Paragraph("Overtime", cell_style),
            Paragraph(f"Rs. {ot_amount:,.2f}", cell_amount_style),
            Paragraph("Other Deduction", cell_style),
            Paragraph(f"Rs. {other_ded:,.2f}", cell_amount_style),
        ],
        # Late Penalty row (empty on earnings side, value on deductions side)
        # Late Penalty row (leave + LOP split awareness)
        # Late Penalty row (empty on earnings side, value on deductions side)
        # Late Penalty row (leave + LOP split awareness)
        [
            Paragraph("", cell_style),
            Paragraph("", cell_amount_style),
            Paragraph(_late_label_html, cell_style),
            Paragraph(f"Rs. {_late_amt:,.2f}", cell_amount_style),
        ],
        # EPF row
        [
            Paragraph("", cell_style),
            Paragraph("", cell_amount_style),
            Paragraph(
                "EPF<br/>"
                "<font size='7' color='#64748b'>12% of Basic (statutory)</font>"
                if epf_ded > 0 else "EPF",
                cell_style,
            ),
            Paragraph(f"Rs. {epf_ded:,.2f}", cell_amount_style),
        ],
        # ESI row
        [
            Paragraph("", cell_style),
            Paragraph("", cell_amount_style),
            Paragraph(
                "ESI<br/>"
                "<font size='7' color='#64748b'>0.75% of Gross (statutory)</font>"
                if esi_ded > 0 else "ESI",
                cell_style,
            ),
            Paragraph(f"Rs. {esi_ded:,.2f}", cell_amount_style),
        ],
        # TDS row
        [
            Paragraph("", cell_style),
            Paragraph("", cell_amount_style),
            Paragraph(
                "TDS<br/>"
                "<font size='7' color='#64748b'>Income Tax Deduction</font>"
                if tds_ded > 0 else "TDS",
                cell_style,
            ),
            Paragraph(f"Rs. {tds_ded:,.2f}", cell_amount_style),
        ],
        # Total row
        [
            Paragraph("Total Earnings", cell_bold_style),
            Paragraph(f"Rs. {gross:,.2f}", cell_bold_amount_style),
            Paragraph("Total Deduction", cell_bold_style),
            Paragraph(f"Rs. {total_ded:,.2f}", cell_bold_amount_style),
        ],
    ]

    col_lbl = PAGE_W * 0.28
    col_amt = PAGE_W * 0.22
    salary_table = Table(
        salary_data,
        colWidths=[col_lbl, col_amt, col_lbl, col_amt],
        repeatRows=1,
    )
    salary_table.setStyle(TableStyle([
        ('VALIGN',        (0,0), (-1,-1), 'MIDDLE'),
        ('LEFTPADDING',   (0,0), (-1,-1), 8),
        ('RIGHTPADDING',  (0,0), (-1,-1), 8),
        ('TOPPADDING',    (0,0), (-1,-1), 8),
        ('BOTTOMPADDING', (0,0), (-1,-1), 8),

        # ── Dark header row ──
        ('BACKGROUND',    (0,0), (-1,0), DARK),
        ('TEXTCOLOR',     (0,0), (-1,0), WHITE),
        ('LINEBELOW',     (0,0), (-1,0), 0.5, DARK),

        # ── Full grid on the body ──
        ('GRID',          (0,1), (-1,-1), 0.4, BLACK),

        # ── Total row emphasis ──
        ('BACKGROUND',    (0,-1), (-1,-1), colors.HexColor('#f2f2f2')),
        ('LINEABOVE',     (0,-1), (-1,-1), 0.75, BLACK),
        ('LINEBELOW',     (0,-1), (-1,-1), 0.75, BLACK),

        # ── Vertical divider between Earnings and Deductions ──
        ('LINEBEFORE',    (2,0), (2,-1), 0.75, BLACK),
    ]))
    elements.append(salary_table)
    elements.append(Spacer(1, 4))

    # ─── In words ───
    net_dec = Decimal(str(net))
    rupees = int(net_dec)
    paise = int(round((net_dec - rupees) * 100))
    if paise > 0:
        net_words_text = f"{number_to_words(rupees)} Rupees and {number_to_words(paise)} Paise Only"
    else:
        net_words_text = f"{number_to_words(rupees)} Rupees Only"
    elements.append(Paragraph(
        f"In words: <b>{net_words_text}</b>",
        words_style,
    ))
    elements.append(Spacer(1, 22))

    # ═══════════════════════════════════════════════════
    # NET PAYABLE
    # ═══════════════════════════════════════════════════
    net_block = Table(
        [[
            Paragraph(
                "NET PAYABLE<br/>"
                "<font size='7' face='Helvetica'>After all deductions</font>",
                net_label_style,
            ),
            Paragraph(f"Rs. {net:,.2f}", net_amount_style),
        ]],
        colWidths=[PAGE_W * 0.6, PAGE_W * 0.4],
    )
    net_block.setStyle(TableStyle([
        ('VALIGN',        (0,0), (-1,-1), 'MIDDLE'),
        ('LEFTPADDING',   (0,0), (-1,-1), 0),
        ('RIGHTPADDING',  (0,0), (-1,-1), 0),
        ('TOPPADDING',    (0,0), (-1,-1), 14),
        ('BOTTOMPADDING', (0,0), (-1,-1), 14),
        ('LINEABOVE',     (0,0), (-1,0), 1.5, BLACK),
        ('LINEBELOW',     (0,0), (-1,0), 1.5, BLACK),
    ]))
    elements.append(net_block)

    # ═══════════════════════════════════════════════════
    # FOOTER
    # ═══════════════════════════════════════════════════
    elements.append(Spacer(1, 26))

    local_now = timezone.localtime(timezone.now())
    footer_cells = [
        [
            Paragraph(
                f"<b>EMPLOYEE ID</b><br/>{employee.employee_id if employee else '—'}",
                footer_style,
            ),
            Paragraph(
                f"<b>GENERATED</b><br/>"
                f"{local_now.strftime('%d %b %Y, %I:%M %p')}",
                footer_style,
            ),
            Paragraph(
                f"<b>STATUS</b><br/>{payroll.get_status_display()}",
                footer_style,
            ),
        ],
    ]
    footer_table = Table(footer_cells, colWidths=[PAGE_W / 3] * 3)
    footer_table.setStyle(TableStyle([
        ('VALIGN',        (0,0), (-1,-1), 'TOP'),
        ('LEFTPADDING',   (0,0), (-1,-1), 0),
        ('RIGHTPADDING',  (0,0), (-1,-1), 8),
        ('TOPPADDING',    (0,0), (-1,-1), 0),
        ('BOTTOMPADDING', (0,0), (-1,-1), 0),
    ]))
    elements.append(HRFlowable(
        width="100%", thickness=0.5, color=BLACK,
        spaceBefore=0, spaceAfter=10,
    ))
    elements.append(footer_table)
    elements.append(Spacer(1, 6))
    elements.append(Paragraph(
        "This is a computer-generated payslip and does not require a signature.",
        footer_note_style,
    ))

    # ─── Build ───
    doc.build(elements)
    buffer.seek(0)

    emp_id_safe = (
        employee.employee_id if employee and employee.employee_id
        else f"EMP{employee.id:04d}"
    )
    filename = f"payslip_{emp_id_safe}_{payroll.month:02d}_{payroll.year}.pdf"

    return FileResponse(buffer, as_attachment=True, filename=filename)




@login_required
@hr_admin_required
@payroll_required
@company_required
def payslip_view(request, pk):
    from .utils import get_user_company, number_to_words
    from decimal import Decimal

    if request.user.is_superuser:
        payroll = get_object_or_404(Payroll, id=pk)
    else:
        payroll = get_object_or_404(
            Payroll, id=pk, company=get_user_company(request)
        )

    # ─── Compute Half-Day split (no model changes needed) ───
    half_day_count = Attendance.objects.filter(
        user=payroll.employee.user,
        date__year=payroll.year,
        date__month=payroll.month,
        status='Half-Day',
    ).count()

    half_day_units = Decimal(str(half_day_count)) * Decimal('0.5')

    # Payroll.absent_days already includes the half-day portion
    total_absent_days = Decimal(str(payroll.absent_days or 0))
    pure_absent_days  = max(Decimal('0'), total_absent_days - half_day_units)

    # ── Use STORED deduction values (no recompute — fixes 2-paise drift) ──
    half_day_deduction = Decimal(str(payroll.half_day_deduction or 0))
    pure_absent_deduction = (
        Decimal(str(payroll.absent_deduction or 0)) - half_day_deduction
    ).quantize(Decimal('0.01'))

    # Split rupees + paise so "In words" matches the PDF
    _net_dec = Decimal(str(payroll.net_salary or 0))
    _rupees  = int(_net_dec)
    _paise   = int(round((_net_dec - _rupees) * 100))
    if _paise > 0:
        net_words = f"{number_to_words(_rupees)} Rupees and {number_to_words(_paise)} Paise Only"
    else:
        net_words = f"{number_to_words(_rupees)} Rupees Only"

    return render(request, 'payroll/payslip.html', {
        'payroll': payroll,
        'net_in_words': net_words,
        'pure_absent_days': pure_absent_days,
        'pure_absent_deduction': pure_absent_deduction,
        'half_day_count': half_day_count,
        'half_day_units': half_day_units,
        'half_day_deduction': half_day_deduction,
    })





# ─── Helper: find HR Admins for a company ───
def _get_company_hr_admins(company):
    """Return active HR Admin users belonging to the given company."""
    if not company:
        return User.objects.none()
    return User.objects.filter(
        groups__name='HR Admin',
        profile__company=company,
        is_active=True,
    ).distinct()


# ─── Helper: is this user allowed to review reset requests? ───
def _is_hr_admin(user):
    if not user.is_authenticated:
        return False
    return user.groups.filter(name='HR Admin').exists()


# ─── Helper: get the request, scoped to HR Admin's company ───
def _get_hr_scoped_request(user, request_id):
    """
    Return the PasswordResetRequest if it belongs to the HR Admin's company.
    Raises 404 otherwise (never leaks existence of other companies' data).
    """
    profile = getattr(user, 'profile', None)
    company = getattr(profile, 'company', None)
    return get_object_or_404(
        PasswordResetRequest.objects.select_related(
            'user', 'employee', 'company', 'reviewed_by'
        ),
        id=request_id,
        company=company,
    )


# ─────────────────────────────────────────
# 1. Employee — Submit request
# ─────────────────────────────────────────
@ratelimit(key='ip', rate='5/h', method='POST', block=False)
@require_http_methods(['GET', 'POST'])
def forgot_password(request):
    """
    Always shows the same message regardless of whether the identifier exists.
    Prevents user enumeration.
    """

    # ✅ Rate limit guard
    if request.method == 'POST' and getattr(request, 'limited', False):
        messages.error(request, 'Too many requests. Please try again later.')
        return render(request, 'core/forgot_password.html', {
            'form': ForgotPasswordForm(),
            'submitted': False,
        })

    if request.user.is_authenticated:
        return redirect('dashboard')

    form = ForgotPasswordForm(request.POST or None)
    submitted = False

    if request.method == 'POST' and form.is_valid():
        identifier = form.cleaned_data['identifier']

        # Try by employee_id first, then by username
        employee = (
            EmployeeProfile.objects
            .select_related('user', 'company')
            .filter(employee_id__iexact=identifier)
            .first()
        )
        if not employee:
            employee = (
                EmployeeProfile.objects
                .select_related('user', 'company')
                .filter(user__username__iexact=identifier)
                .first()
            )

        # If found → create request (idempotent)
        if employee and employee.user.is_active:
            already_pending = PasswordResetRequest.objects.filter(
                user=employee.user,
                status=PasswordResetRequest.STATUS_PENDING,
            ).exists()

            if not already_pending:
                with transaction.atomic():
                    reset_req = PasswordResetRequest.objects.create(
                        user=employee.user,
                        employee=employee,
                        company=employee.company,
                        status=PasswordResetRequest.STATUS_PENDING,
                    )

                    # ── Route the notification by applicant's role ──
                    is_owner       = getattr(employee, 'is_company_owner', False)
                    applicant_role = employee.role

                    if is_owner:
                        recipients = list(
                            User.objects.filter(is_superuser=True, is_active=True)
                        )
                    elif applicant_role == 'hr_admin':
                        recipients = [
                            p.user for p in EmployeeProfile.objects.filter(
                                company=employee.company,
                                is_company_owner=True,
                                user__is_active=True,
                            ).exclude(id=employee.id)
                        ]
                    else:
                        recipients = [
                            p.user for p in EmployeeProfile.objects.filter(
                                company=employee.company,
                                role='hr_admin',
                                is_company_owner=False,
                                user__is_active=True,
                            ).exclude(id=employee.id)
                        ]

                    for recipient in recipients:
                        Notification.objects.create(
                            user=recipient,
                            company=employee.company,
                            message=(
                                f"Password Reset Request — "
                                f"{employee.full_name or employee.user.username} "
                                f"({employee.employee_id}) has requested a password reset."
                            ),
                            notification_type='action',
                            related_object_id=reset_req.id,
                            related_object_type='passwordresetrequest',
                        )

        submitted = True

    return render(request, 'core/forgot_password.html', {
        'form': form,
        'submitted': submitted,
    })
    



# ─────────────────────────────────────────
# 2. HR Admin — View request detail
# ─────────────────────────────────────────
@login_required
@company_required
def password_reset_request_detail(request, request_id):
    if not _is_hr_admin(request.user):
        return redirect('dashboard')

    reset_req = _get_hr_scoped_request(request.user, request_id)

    return render(request, 'core/password_reset_request_detail.html', {
        'reset_req': reset_req,
    })


# ─────────────────────────────────────────
# 3. HR Admin — Approve → redirect to Set New Password
# ─────────────────────────────────────────
@login_required
@company_required
@require_http_methods(['POST'])
def password_reset_approve(request, request_id):
    if not _is_hr_admin(request.user):
        return redirect('dashboard')

    reset_req = _get_hr_scoped_request(request.user, request_id)

    if reset_req.status != PasswordResetRequest.STATUS_PENDING:
        messages.warning(request, "This request has already been processed.")
        return redirect('password_reset_request_detail', request_id=reset_req.id)

    # Prevent HR Admin from resetting their own password through this flow
    if reset_req.user_id == request.user.id:
        messages.error(request, "You cannot reset your own password through this workflow.")
        return redirect('password_reset_request_detail', request_id=reset_req.id)

    reset_req.status       = PasswordResetRequest.STATUS_APPROVED
    reset_req.reviewed_by  = request.user
    reset_req.reviewed_at  = timezone.now()
    reset_req.save(update_fields=['status', 'reviewed_by', 'reviewed_at'])

    return redirect('password_reset_set_new', request_id=reset_req.id)


# ─────────────────────────────────────────
# 4. HR Admin — Reject
# ─────────────────────────────────────────
@login_required
@company_required
@require_http_methods(['POST'])
def password_reset_reject(request, request_id):
    if not _is_hr_admin(request.user):
        return redirect('dashboard')

    reset_req = _get_hr_scoped_request(request.user, request_id)

    if reset_req.status != PasswordResetRequest.STATUS_PENDING:
        messages.warning(request, "This request has already been processed.")
        return redirect('password_reset_request_detail', request_id=reset_req.id)

    reset_req.status       = PasswordResetRequest.STATUS_REJECTED
    reset_req.reviewed_by  = request.user
    reset_req.reviewed_at  = timezone.now()
    reset_req.save(update_fields=['status', 'reviewed_by', 'reviewed_at'])

    messages.success(request, "Password reset request rejected.")
    return redirect('admin_leaves')  # or any landing page; 'dashboard' also works


# ─────────────────────────────────────────
# 5. HR Admin — Set new password
# ─────────────────────────────────────────
@login_required
@company_required
def password_reset_set_new(request, request_id):
    if not _is_hr_admin(request.user):
        return redirect('dashboard')

    reset_req = _get_hr_scoped_request(request.user, request_id)

    # Only allowed when request is Approved (or already Completed for viewing)
    if reset_req.status not in (
        PasswordResetRequest.STATUS_APPROVED,
        PasswordResetRequest.STATUS_COMPLETED,
    ):
        messages.warning(request, "This request must be approved before setting a password.")
        return redirect('password_reset_request_detail', request_id=reset_req.id)

    # Already completed → just show success
    if reset_req.status == PasswordResetRequest.STATUS_COMPLETED:
        return render(request, 'core/password_reset_set_new.html', {
            'reset_req': reset_req,
            'completed': True,
        })

    form = SetNewPasswordForm(
        request.POST or None,
        user=reset_req.user,
    )

    if request.method == 'POST' and form.is_valid():
        with transaction.atomic():
            target_user = reset_req.user
            target_user.set_password(form.cleaned_data['password1'])
            target_user.save(update_fields=['password'])

            reset_req.status       = PasswordResetRequest.STATUS_COMPLETED
            reset_req.completed_at = timezone.now()
            reset_req.save(update_fields=['status', 'completed_at'])

            # Notify the employee (message only — never the password)
            Notification.objects.create(
                user=target_user,
                company=reset_req.company,
                message=(
                    "Your password has been changed by your HR Admin. "
                    "You can now log in using your new password."
                ),
                notification_type='info',
                related_object_id=reset_req.id,
                related_object_type='passwordresetrequest',
            )

        return render(request, 'core/password_reset_set_new.html', {
            'reset_req': reset_req,
            'completed': True,
        })

    return render(request, 'core/password_reset_set_new.html', {
        'reset_req': reset_req,
        'form': form,
        'completed': False,
    })

    

@login_required
def change_password(request):
    """
    Any logged-in user can change their OWN password.
    Requires the current password for security.
    """
    if request.method == 'POST':
        form = PasswordChangeForm(request.user, request.POST)
        if form.is_valid():
            user = form.save()
            # Keep the user logged in after password change
            update_session_auth_hash(request, user)
            messages.success(request, "Your password has been changed successfully.")
            return redirect('profile')
    else:
        form = PasswordChangeForm(request.user)

    return render(request, 'core/change_password.html', {'form': form})


def _validate_password_fields(user, password1, password2, is_create):
    """Uses the SAME validators as Django's PasswordChangeForm."""
    errors = []

    if is_create:
        if not password1:
            errors.append("Password is required.")
            return errors
        if not password2:
            errors.append("Please confirm the password.")
            return errors
    else:
        if not password1 and not password2:
            return errors
        if not password1:
            errors.append("Please enter the new password.")
            return errors
        if not password2:
            errors.append("Please confirm the new password.")
            return errors

    if password1 != password2:
        errors.append("Passwords do not match.")
        return errors

    from django.contrib.auth.password_validation import validate_password
    from django.core.exceptions import ValidationError
    try:
        validate_password(password1, user=user)
    except ValidationError as exc:
        errors.extend(exc.messages)

    return errors



# ─────────────────────────────────────────
# Regularization Categories (HR Admin CRUD)
# ─────────────────────────────────────────
@login_required
@hr_admin_required
@company_required
def reg_category_create(request):
    from .utils import get_user_company
    from .models import RegularizationCategory, LeaveType
    from decimal import Decimal

    company = get_user_company(request)
    if not company:
        messages.error(request, 'No company assigned to your account.')
        return redirect('setup')

    if request.method == 'POST':
        name  = (request.POST.get('name') or '').strip()
        limit = int(request.POST.get('monthly_limit') or 3)
        order = int(request.POST.get('order') or 0)

        system_type               = request.POST.get('system_type') or 'other'
        over_limit_action         = request.POST.get('over_limit_action') or 'block'
        penalty_type              = request.POST.get('penalty_type') or 'leave'
        penalty_days              = Decimal(request.POST.get('penalty_days') or '0.50')
        target_leave_type_id      = request.POST.get('target_leave_type') or None
        insufficient_balance_action = request.POST.get('insufficient_balance_action') or 'lop'

        if not name:
            messages.error(request, 'Category name is required.')
            return redirect('reg_category_create')

        if RegularizationCategory.objects.filter(company=company, name=name).exists():
            messages.error(request, f'A category named "{name}" already exists.')
            return redirect('reg_category_create')

        RegularizationCategory.objects.create(
            company=company,
            name=name,
            system_type=system_type,
            monthly_limit=limit,
            order=order,
            over_limit_action=over_limit_action,
            penalty_type=penalty_type,
            penalty_days=penalty_days,
            target_leave_type_id=target_leave_type_id,
            insufficient_balance_action=insufficient_balance_action,
            is_active=True,
        )
        messages.success(request, f'Category "{name}" created.')
        return redirect('setup')

    return render(request, 'attendance/reg_category_form.html', {
        'action': 'Create',
        'leave_types': LeaveType.objects.filter(
            company=company, is_active=True
        ).order_by('name'),
    })





@login_required
@hr_admin_required
@company_required
def reg_category_edit(request, pk):
    from .utils import get_user_company
    from .models import RegularizationCategory, LeaveType
    from decimal import Decimal

    company = get_user_company(request)
    cat = get_object_or_404(RegularizationCategory, id=pk, company=company)

    if request.method == 'POST':
        name      = (request.POST.get('name') or '').strip()
        limit     = int(request.POST.get('monthly_limit') or 3)
        order     = int(request.POST.get('order') or 0)
        is_active = 'is_active' in request.POST

        system_type                 = request.POST.get('system_type') or 'other'
        over_limit_action           = request.POST.get('over_limit_action') or 'block'
        penalty_type                = request.POST.get('penalty_type') or 'leave'
        penalty_days                = Decimal(request.POST.get('penalty_days') or '0.50')
        target_leave_type_id        = request.POST.get('target_leave_type') or None
        insufficient_balance_action = request.POST.get('insufficient_balance_action') or 'lop'

        if not name:
            messages.error(request, 'Category name is required.')
        elif RegularizationCategory.objects.filter(
            company=company, name=name
        ).exclude(id=cat.id).exists():
            messages.error(request, f'Another category named "{name}" already exists.')
        else:
            cat.name                        = name
            cat.system_type                 = system_type
            cat.monthly_limit               = limit
            cat.order                       = order
            cat.over_limit_action           = over_limit_action
            cat.penalty_type                = penalty_type
            cat.penalty_days                = penalty_days
            cat.target_leave_type_id        = target_leave_type_id
            cat.insufficient_balance_action = insufficient_balance_action
            cat.is_active                   = is_active
            cat.save()
            messages.success(request, f'Category "{name}" updated.')
            return redirect('setup')

    return render(request, 'attendance/reg_category_form.html', {
        'action':      'Edit',
        'category':    cat,
        'leave_types': LeaveType.objects.filter(
            company=company, is_active=True
        ).order_by('name'),
    })
    
    

@login_required
@hr_admin_required
@company_required
def reg_category_delete(request, pk):
    from .utils import get_user_company
    from .models import RegularizationCategory

    company = get_user_company(request)
    cat = get_object_or_404(RegularizationCategory, id=pk, company=company)

    if request.method == 'POST':
        name = cat.name
        cat.delete()
        messages.success(request, f'Category "{name}" deleted.')
        return redirect('setup')

    return render(request, 'attendance/reg_category_confirm_delete.html', {
        'category': cat
    })


@login_required
@hr_admin_required
@company_required
def late_deductions_list(request):
    """
    HR view — all LateDeduction transactions with filters and tabs.
    Handles inline cancellation and restore via POST.
    """
    from .models import LateDeduction, LateComingRule
    from django.db.models import Sum
    from datetime import date as _date

    today = _date.today()
    company = get_user_company(request)

    # ═══ Rule disabled → block access ═══
    rule_active = LateComingRule.objects.filter(
        company=company, is_enabled=True
    ).exists()
    if not rule_active:
        messages.warning(request, 'Late Coming Rules are disabled. Enable them in Setup to view this page.')
        return redirect('dashboard')


    # ═══ Handle inline cancel (POST) ═══
    if request.method == 'POST' and request.POST.get('action') == 'cancel':
        _id = request.POST.get('deduction_id')
        _reason = request.POST.get('cancel_reason', '').strip()

        try:
            d = LateDeduction.objects.get(id=_id, company=company)

            if d.status == 'CANCELLED':
                messages.warning(request, 'Already cancelled.')
            elif d.payroll and d.payroll.status in ('processed', 'paid'):
                messages.error(
                    request,
                    f"Cannot cancel — payroll is {d.payroll.get_status_display()}. "
                    "Adjust next month."
                )
            else:
                snap = dict(d.policy_snapshot or {})
                snap['cancelled_at'] = timezone.now().isoformat()
                snap['cancelled_by'] = request.user.username
                snap['cancel_reason'] = _reason or '(no reason given)'
                snap['previous_status'] = d.status
                snap['previous_leave_days'] = str(d.leave_days)
                snap['previous_lop_days'] = str(d.lop_days)
                snap['previous_salary_amount'] = str(d.salary_amount)

                d.status = 'CANCELLED'
                d.policy_snapshot = snap
                d.save(update_fields=['status', 'policy_snapshot'])

                try:
                    create_notification(
                        d.employee.user,
                        (
                            f"A late penalty from {d.attendance_date.strftime('%d %b %Y')} "
                            f"was cancelled by HR.\n"
                            f"Reason: {_reason or '(not specified)'}\n"
                            f"Your leave balance and salary have been restored."
                        ),
                        notification_type='info',
                    )
                except Exception as e:
                    print(f"[late-cancel] notify ERROR: {e}")

                messages.success(
                    request,
                    f"Cancelled — {d.employee.employee_id} "
                    f"({d.attendance_date.strftime('%d %b %Y')})"
                )
        except LateDeduction.DoesNotExist:
            messages.error(request, 'Transaction not found.')

        # Preserve tab + filters
        tab = request.POST.get('tab', 'deductions')
        month = request.POST.get('month') or today.month
        year = request.POST.get('year') or today.year
        return redirect(f"{reverse('late_deductions_list')}?tab={tab}&month={month}&year={year}")

    # ═══ Handle inline restore (POST) ═══
    if request.method == 'POST' and request.POST.get('action') == 'restore':
        _id = request.POST.get('deduction_id')

        try:
            d = LateDeduction.objects.get(id=_id, company=company)

            if d.status != 'CANCELLED':
                messages.warning(request, 'Only cancelled transactions can be restored.')
            else:
                snap = dict(d.policy_snapshot or {})

                # Determine target status from snapshot
                prev = snap.get('previous_status', 'APPLIED')
                # If LOP portion existed → PENDING_PAYROLL
                if (d.lop_days or 0) > 0:
                    prev = 'PENDING_PAYROLL'

                snap['restored_at'] = timezone.now().isoformat()
                snap['restored_by'] = request.user.username
                snap['restored_from'] = 'CANCELLED'

                d.status = prev
                d.policy_snapshot = snap
                d.save(update_fields=['status', 'policy_snapshot'])

                try:
                    create_notification(
                        d.employee.user,
                        (
                            f"Cancellation of late penalty from "
                            f"{d.attendance_date.strftime('%d %b %Y')} was reversed by HR. "
                            f"The deduction is active again."
                        ),
                        notification_type='info',
                    )
                except Exception as e:
                    print(f"[late-restore] notify ERROR: {e}")

                messages.success(
                    request,
                    f"Restored — {d.employee.employee_id} "
                    f"({d.attendance_date.strftime('%d %b %Y')})"
                )
        except LateDeduction.DoesNotExist:
            messages.error(request, 'Transaction not found.')

        # Preserve tab + filters
        tab = request.POST.get('tab', 'cancelled')
        month = request.POST.get('month') or today.month
        year = request.POST.get('year') or today.year
        return redirect(f"{reverse('late_deductions_list')}?tab={tab}&month={month}&year={year}")

    # ═══ GET — show list ═══
    tab = request.GET.get('tab', 'deductions')
    if tab not in ('deductions', 'cancelled'):
        tab = 'deductions'

    month_str = request.GET.get('month', '')
    year_str  = request.GET.get('year', '')
    status_f  = request.GET.get('status', '')
    type_f    = request.GET.get('type', '')
    emp_f     = request.GET.get('employee', '')

    # Smart default
    if month_str.isdigit() and year_str.isdigit():
        month = int(month_str)
        year  = int(year_str)
    else:
        _latest = LateDeduction.objects.filter(company=company).order_by('-attendance_date').first()
        if _latest:
            month = _latest.attendance_date.month
            year  = _latest.attendance_date.year
        else:
            month = today.month
            year  = today.year

    if month < 1 or month > 12: month = today.month
    if year < 2000 or year > 2100: year = today.year

    # Base queryset
    qs = LateDeduction.objects.filter(company=company).select_related(
        'employee', 'employee__user', 'leave_type', 'payroll'
    ).filter(
        attendance_date__year=year,
        attendance_date__month=month,
    )

    # Tab filter
    if tab == 'cancelled':
        qs = qs.filter(status='CANCELLED')
    else:
        qs = qs.exclude(status='CANCELLED')

    # Other filters
    if status_f:
        qs = qs.filter(status=status_f)
    if type_f:
        qs = qs.filter(deduction_type=type_f)
    if emp_f:
        qs = qs.filter(employee__employee_id__icontains=emp_f)

    qs = qs.order_by('-attendance_date')

    # Summary
    summary = {
        'total_count':  qs.count(),
        'leave_days':   qs.aggregate(s=Sum('leave_days'))['s'] or 0,
        'salary_total': qs.aggregate(s=Sum('salary_amount'))['s'] or 0,
        'pending_count': qs.filter(status='PENDING_PAYROLL').count(),
        'processed_count': qs.filter(status='PROCESSED').count(),
        'applied_count': qs.filter(status='APPLIED').count(),
    }

    # Tab counts (for badges)
    tab_counts = {
        'active':    LateDeduction.objects.filter(
            company=company,
            attendance_date__year=year,
            attendance_date__month=month,
        ).exclude(status='CANCELLED').count(),
        'cancelled': LateDeduction.objects.filter(
            company=company,
            attendance_date__year=year,
            attendance_date__month=month,
            status='CANCELLED',
        ).count(),
    }

    # Month navigation
    prev_month = month - 1 if month > 1 else 12
    prev_year  = year if month > 1 else year - 1
    next_month = month + 1 if month < 12 else 1
    next_year  = year if month < 12 else year + 1
    next_disabled = (year == today.year and month == today.month)

    context = {
        'deductions': qs,
        'month': month,
        'year': year,
        'month_name': _date(year, month, 1).strftime('%B %Y'),
        'prev_month': prev_month,
        'prev_year': prev_year,
        'next_month': next_month,
        'next_year': next_year,
        'next_disabled': next_disabled,
        'status_f': status_f,
        'type_f': type_f,
        'emp_f': emp_f,
        'summary': summary,
        'tab': tab,
        'tab_counts': tab_counts,
        'today': today,
    }
    return render(request, 'late_deductions.html', context)


@login_required
@hr_admin_required
@company_required
def late_deduction_cancel(request, pk):
    """
    HR cancels a LateDeduction transaction.
    Only allowed if payroll is None or Draft.
    """
    from .models import LateDeduction
    from decimal import Decimal

    company = get_user_company(request)
    deduction = get_object_or_404(LateDeduction, id=pk, company=company)

    # Ownership + status check
    if deduction.status == 'CANCELLED':
        messages.warning(request, 'This transaction is already cancelled.')
        return redirect('late_deductions_list')

    if deduction.payroll and deduction.payroll.status in ('processed', 'paid'):
        messages.error(
            request,
            f"Cannot cancel — payroll for {deduction.payroll.month:02d}/{deduction.payroll.year} "
            f"is {deduction.payroll.get_status_display()}. "
            "Adjust next month or contact admin."
        )
        return redirect('late_deductions_list')

    if request.method == 'POST':
        reason = request.POST.get('cancel_reason', '').strip()

        # Store snapshot before cancel
        old_status = deduction.status
        old_leave_days = deduction.leave_days
        old_lop_days = deduction.lop_days
        old_salary_amount = deduction.salary_amount

        # Update snapshot with cancel info
        snap = dict(deduction.policy_snapshot or {})
        snap['cancelled_at'] = timezone.now().isoformat()
        snap['cancelled_by'] = request.user.username
        snap['cancel_reason'] = reason or '(no reason given)'
        snap['previous_status'] = old_status
        snap['previous_leave_days'] = str(old_leave_days)
        snap['previous_lop_days'] = str(old_lop_days)
        snap['previous_salary_amount'] = str(old_salary_amount)

        deduction.status = 'CANCELLED'
        deduction.policy_snapshot = snap
        deduction.save(update_fields=['status', 'policy_snapshot'])

        # Notify employee
        try:
            create_notification(
                deduction.employee.user,
                (
                    f"A late penalty entry from {deduction.attendance_date.strftime('%d %b %Y')} "
                    f"was cancelled by HR.\n"
                    f"Reason: {reason or '(not specified)'}\n"
                    f"Your leave balance and salary have been restored."
                ),
                notification_type='info',
            )
        except Exception as e:
            print(f"[late-cancel] notify ERROR: {e}")

        messages.success(
            request,
            f"Cancelled late penalty for {deduction.employee.employee_id} "
            f"({deduction.attendance_date.strftime('%d %b %Y')})."
        )
        return redirect('late_deductions_list')

    # GET — show confirmation page
    context = {
        'deduction': deduction,
    }
    return render(request, 'late_deduction_cancel.html', context)


def health_check(request):
    """Simple health check for Render / load balancers."""
    from django.http import JsonResponse
    from django.db import connection
    try:
        connection.ensure_connection()
        return JsonResponse({'status': 'ok', 'db': 'connected'})
    except Exception as e:
        return JsonResponse({'status': 'error', 'error': str(e)}, status=500)


    
@login_required
@hr_admin_required
@company_required
def manage_employee_devices(request, user_id):
    """HR manages employee's registered devices"""
    from .utils import get_user_company
    from .models import EmployeeProfile, EmployeeDevice

    company = get_user_company(request)
    if not company:
        messages.error(request, 'No company assigned.')
        return redirect('dashboard')

    employee = get_object_or_404(
        EmployeeProfile,
        user_id=user_id,
        company=company,
    )

    devices = EmployeeDevice.objects.filter(
        user=employee.user
    ).order_by('-is_active', '-registered_at')

    # ─── Handle POST actions ───
    if request.method == 'POST':
        action = request.POST.get('action')
        device_id = request.POST.get('device_id')

        if action == 'deactivate' and device_id:
            device = devices.filter(id=device_id).first()
            if device:
                device.is_active = False
                device.disabled_at = timezone.now()
                device.disabled_by = request.user
                device.disabled_reason = 'Deactivated by HR'
                device.save()
                messages.success(
                    request,
                    f'{device.get_device_type_display()} device deactivated.'
                )

                # Notify employee
                try:
                    from .utils import create_notification
                    create_notification(
                        company=company,
                        user=employee.user,
                        message=(
                            f'Your {device.get_device_type_display()} device '
                            f'has been deactivated by HR. '
                            f'You can register a new one.'
                        ),
                        notification_type='info',
                    )
                except Exception:
                    pass

        elif action == 'reactivate' and device_id:
            device = devices.filter(id=device_id).first()
            if device:
                device.is_active = True
                device.disabled_at = None
                device.disabled_by = None
                device.disabled_reason = ''
                device.save()
                messages.success(request, 'Device reactivated.')

        elif action == 'delete' and device_id:
            device = devices.filter(id=device_id).first()
            if device:
                device.delete()
                messages.success(request, 'Device deleted permanently.')

        elif action == 'reset_all':
            count = devices.filter(is_active=True).count()
            devices.filter(is_active=True).update(
                is_active=False,
                disabled_at=timezone.now(),
                disabled_by=request.user,
                disabled_reason='Reset by HR (all devices)',
            )
            messages.success(
                request,
                f'All {count} active device(s) reset for {employee.user.username}.'
            )

            # Notify employee
            try:
                from .utils import create_notification
                create_notification(
                    company=company,
                    user=employee.user,
                    message=(
                        'All your registered devices have been reset by HR. '
                        'Please register a new device.'
                    ),
                    notification_type='action',
                )
            except Exception:
                pass

        return redirect('manage_employee_devices', user_id=user_id)

    # ─── Group devices by type ───
    mobile_devices = [d for d in devices if d.device_type == 'mobile']
    laptop_devices = [d for d in devices if d.device_type == 'laptop']

    active_mobile = sum(1 for d in mobile_devices if d.is_active)
    active_laptop = sum(1 for d in laptop_devices if d.is_active)

    context = {
        'employee': employee,
        'devices': devices,
        'mobile_devices': mobile_devices,
        'laptop_devices': laptop_devices,
        'active_mobile': active_mobile,
        'active_laptop': active_laptop,
    }
    return render(request, 'manage_devices.html', context)


@login_required
@hr_admin_required
@company_required
def pending_device_approvals(request):
    """HR approves/rejects pending device registrations"""
    from .utils import get_user_company

    company = get_user_company(request)
    if not company:
        messages.error(request, 'No company assigned.')
        return redirect('dashboard')

    # Pending devices
    pending_devices = EmployeeDevice.objects.filter(
        company=company,
        registration_status='pending',
    ).select_related('user', 'user__profile').order_by('registered_at')

    # Recent approvals/rejections
    recent_devices = EmployeeDevice.objects.filter(
        company=company,
        registration_status__in=['approved', 'rejected'],
        approved_at__isnull=False,
    ).select_related(
        'user', 'user__profile', 'approved_by'
    ).order_by('-approved_at')[:15]

    # Handle POST
    if request.method == 'POST':
        action = request.POST.get('action')
        device_id = request.POST.get('device_id')

        if action == 'approve' and device_id:
            device = pending_devices.filter(id=device_id).first()
            if device:
                device.registration_status = 'approved'
                device.approved_at = timezone.now()
                device.approved_by = request.user
                device.save()

                messages.success(
                    request,
                    f'Device approved for {device.user.username}.'
                )

                try:
                    from .utils import create_notification
                    create_notification(
                        company=company,
                        user=device.user,
                        message=(
                            f'Your {device.get_device_type_display()} device '
                            f'has been approved by HR. You can now clock in/out.'
                        ),
                        notification_type='info',
                    )
                except Exception:
                    pass

        elif action == 'reject' and device_id:
            device = pending_devices.filter(id=device_id).first()
            if device:
                reason = (request.POST.get('reason') or '').strip() or 'Rejected by HR'
                device.registration_status = 'rejected'
                device.rejection_reason = reason[:200]
                device.is_active = False
                device.approved_at = timezone.now()
                device.approved_by = request.user
                device.save()

                messages.success(
                    request,
                    f'Device rejected for {device.user.username}.'
                )

                try:
                    from .utils import create_notification
                    create_notification(
                        company=company,
                        user=device.user,
                        message=(
                            f'Your {device.get_device_type_display()} device '
                            f'registration was rejected. Reason: {reason}'
                        ),
                        notification_type='action',
                    )
                except Exception:
                    pass

        elif action == 'approve_all':
            count = pending_devices.count()
            for device in pending_devices:
                device.registration_status = 'approved'
                device.approved_at = timezone.now()
                device.approved_by = request.user
                device.save()
            messages.success(request, f'All {count} pending devices approved.')

        return redirect('pending_device_approvals')

    context = {
        'pending_devices': pending_devices,
        'recent_devices': recent_devices,
        'pending_count': pending_devices.count(),
    }
    return render(request, 'pending_device_approvals.html', context)


# ═══════════════════════════════════════════════════════════════
# BULK EMPLOYEE IMPORT
# FACE REGISTRATION VIEWS
# ═══════════════════════════════════════════════════════════════

@login_required
@hr_admin_required
@company_required
def employee_import(request):
    """
    HR uploads CSV to create many employees at once.
    Email is optional. Password column is optional.
    """
    from .utils import get_user_company
    from django.contrib.auth.models import User
    from django.contrib.auth.password_validation import validate_password
    from django.core.exceptions import ValidationError
    from django.http import HttpResponse
    import csv
    import io
    import secrets
    import string
    from datetime import datetime, date

    company = get_user_company(request)
    if not company:
        messages.error(request, 'No company assigned.')
        return redirect('dashboard')

    if request.method != 'POST':
        return render(request, 'employees/import.html', {'company': company})

    csv_file = request.FILES.get('csv_file')
    if not csv_file:
        messages.error(request, 'Please select a CSV file.')
        return redirect('employee_import')

    if not csv_file.name.lower().endswith('.csv'):
        messages.error(request, 'Only .csv files are allowed.')
        return redirect('employee_import')

    if csv_file.size > 2 * 1024 * 1024:
        messages.error(request, 'File too large. Max 2 MB.')
        return redirect('employee_import')

    try:
        decoded = csv_file.read().decode('utf-8-sig')
    except UnicodeDecodeError:
        messages.error(request, 'File must be UTF-8 encoded.')
        return redirect('employee_import')

    reader = csv.DictReader(io.StringIO(decoded))

    if reader.fieldnames:
        reader.fieldnames = [f.strip().lower() for f in reader.fieldnames]

    required_cols = {'full_name', 'date_of_joining'}
    actual_cols = set(reader.fieldnames or [])
    missing = required_cols - actual_cols
    if missing:
        messages.error(
            request,
            f'Missing required columns: {", ".join(sorted(missing))}. '
            f'Download the template to see the correct format.'
        )
        return redirect('employee_import')

    rows_ok      = []
    rows_failed  = []
    credentials  = []

    # ── Next employee ID — numeric max ──
    existing_ids = EmployeeProfile.objects.filter(
        company=company,
        employee_id__startswith=company.code_prefix,
    ).values_list('employee_id', flat=True)

    max_num = 0
    for eid in existing_ids:
        try:
            suffix = eid[len(company.code_prefix):]
            num = int(suffix)
            if num > max_num:
                max_num = num
        except (ValueError, TypeError):
            continue

    next_num = max_num + 1

    from .models import Shift
    shifts_by_name = {s.name.lower(): s for s in Shift.objects.filter(company=company)}
    default_shift = Shift.objects.filter(company=company).first()

    existing_emails = set(
        User.objects.filter(profile__company=company)
        .exclude(email='')
        .values_list('email', flat=True)
    )

    max_rows = 500

    for i, row in enumerate(reader, start=2):
        if len(rows_ok) + len(rows_failed) >= max_rows:
            rows_failed.append({
                'row': i,
                'error': f'Limit of {max_rows} rows exceeded. Please split the file.',
            })
            break

        if not any(v.strip() for v in row.values() if v):
            continue

        full_name = (row.get('full_name') or '').strip()
        email     = (row.get('email') or '').strip().lower()
        doj_str   = (row.get('date_of_joining') or '').strip()

        errors = []

        if not full_name:
            errors.append('full_name is required')

        # Email is optional
        if email:
            if '@' not in email or '.' not in email:
                errors.append(f'invalid email "{email}"')
            elif email in existing_emails:
                errors.append(f'email "{email}" already exists')

        doj = None
        if not doj_str:
            errors.append('date_of_joining is required')
        else:
            try:
                doj = datetime.strptime(doj_str, '%Y-%m-%d').date()
            except ValueError:
                errors.append(f'invalid date "{doj_str}" — use YYYY-MM-DD')

        dob = None
        dob_str = (row.get('date_of_birth') or '').strip()
        if dob_str:
            try:
                dob = datetime.strptime(dob_str, '%Y-%m-%d').date()
            except ValueError:
                errors.append(f'invalid date_of_birth "{dob_str}" — use YYYY-MM-DD')

        role = (row.get('role') or 'employee').strip().lower()
        if role not in ('employee', 'manager', 'hr_admin'):
            errors.append(f'invalid role "{role}"')

        attendance_type = (row.get('attendance_type') or 'Office').strip()
        if attendance_type not in ('Office', 'Remote', 'Flexible'):
            errors.append(f'invalid attendance_type "{attendance_type}"')

        shift = default_shift
        shift_name = (row.get('shift_name') or '').strip()
        if shift_name:
            found = shifts_by_name.get(shift_name.lower())
            if found:
                shift = found
            else:
                errors.append(f'shift "{shift_name}" not found')

        # Password (optional)
        provided_password = (row.get('password') or '').strip()
        if provided_password:
            try:
                validate_password(provided_password)
            except ValidationError as e:
                errors.append(f'weak password: {"; ".join(e.messages)}')

        if errors:
            rows_failed.append({
                'row': i,
                'name': full_name or '(no name)',
                'email': email or '(no email)',
                'error': '; '.join(errors),
            })
            continue

        try:
            employee_id = f"{company.code_prefix}{next_num:04d}"

            if provided_password:
                password = provided_password
            else:
                password = ''.join(
                    secrets.choice(string.ascii_letters + string.digits + '!@#$')
                    for _ in range(10)
                )

            user = User.objects.create_user(
                username=employee_id,
                email=email,
                password=password,
            )
            user.is_staff = False
            user.save()

            profile = EmployeeProfile.objects.create(
                user=user,
                company=company,
                employee_id=employee_id,
                full_name=full_name,
                date_of_joining=doj,
                date_of_birth=dob,
                designation=(row.get('designation') or '').strip(),
                department=(row.get('department') or '').strip(),
                phone=(row.get('phone') or '').strip(),
                address=(row.get('address') or '').strip(),
                attendance_type=attendance_type,
                role=role,
                shift=shift,
                shift_effective_from=doj,
            )

            from django.contrib.auth.models import Group
            if role == 'hr_admin':
                grp, _ = Group.objects.get_or_create(name='HR Admin')
                user.groups.add(grp)
            elif role == 'manager':
                grp, _ = Group.objects.get_or_create(name='Manager')
                user.groups.add(grp)

            rows_ok.append({
                'row': i,
                'employee_id': employee_id,
                'full_name': full_name,
            })

            credentials.append({
                'employee_id': employee_id,
                'full_name': full_name,
                'email': email or '(no email)',
                'username': employee_id,
                'password': password,
            })

            if email:
                existing_emails.add(email)
            next_num += 1

        except Exception as e:
            rows_failed.append({
                'row': i,
                'name': full_name,
                'email': email or '(no email)',
                'error': f'Server error: {e}',
            })

    request.session['import_credentials'] = credentials
    request.session['import_company'] = company.id

    context = {
        'company': company,
        'rows_ok': rows_ok,
        'rows_failed': rows_failed,
        'has_credentials': len(credentials) > 0,
    }
    return render(request, 'employees/import_report.html', context)



@login_required
@hr_admin_required
def employee_import_template(request):
    """Download sample CSV template."""
    from django.http import HttpResponse
    import csv

    response = HttpResponse(content_type='text/csv')
    response['Content-Disposition'] = 'attachment; filename="nitohr_employee_template.csv"'

    writer = csv.writer(response)
    writer.writerow([
        'full_name', 'email', 'phone', 'date_of_joining',
        'date_of_birth', 'designation', 'department', 'role',
        'attendance_type', 'shift_name', 'address', 'password',
    ])
    writer.writerow([
        'Arjun Sharma', 'arjun@company.com', '+91 98765 43210', '2026-01-15',
        '1995-05-10', 'Developer', 'Engineering', 'employee',
        'Office', '', '123 MG Road, Bengaluru', '',
    ])
    writer.writerow([
        'Priya Patel', 'priya@company.com', '+91 98765 43211', '2026-01-15',
        '1993-08-22', 'Designer', 'Design', 'employee',
        'Office', '', '456 Park Street, Mumbai', '',
    ])
    writer.writerow([
        'No Email Employee', '', '+91 98765 43299', '2026-01-15',
        '', 'Worker', 'Production', 'employee',
        'Office', '', '', '',
    ])
    return response
def face_register(request, user_id):
    """
    HR registers an employee's face.
    Renders camera UI. Vectors are computed client-side and
    POSTed to face_save_api.
    """
    from .utils import get_user_company, face_registration_available

    company = get_user_company(request)

    # Feature must be enabled for this company
    if not face_registration_available(company):
        messages.error(request, 'Face registration is not enabled for your company.')
        return redirect('employee_list')

    # Employee must belong to this company
    employee = get_object_or_404(
        EmployeeProfile, user_id=user_id, company=company
    )
    employee_user = employee.user

    # Check existing credential
    existing = FaceCredential.objects.filter(employee=employee, is_active=True).first()

    context = {
        'employee':      employee,
        'employee_user': employee_user,
        'existing':      existing,
        'action':        'Register',
    }
    return render(request, 'face/register.html', context)


@login_required
@hr_admin_required
@company_required
def employee_import_credentials(request):
    """Download credentials of recently imported employees."""
    from django.http import HttpResponse
    from .utils import get_user_company
    import csv

    company = get_user_company(request)
    if request.session.get('import_company') != company.id:
        messages.error(request, 'No import data available. Please upload a CSV first.')
        return redirect('employee_import')

    credentials = request.session.get('import_credentials') or []
    if not credentials:
        messages.error(request, 'No credentials to download.')
        return redirect('employee_import')

    response = HttpResponse(content_type='text/csv')
    response['Content-Disposition'] = 'attachment; filename="nitohr_employee_credentials.csv"'

    writer = csv.writer(response)
    writer.writerow(['Employee ID', 'Full Name', 'Email', 'Username', 'Initial Password'])
    for c in credentials:   
        writer.writerow([
            c['employee_id'], c['full_name'], c['email'], c['username'], c['password'],
        ])
    return response
def face_manage_list(request):
    """
    HR view: list all employees with their face registration status.
    Shows: has face / not registered / stats / actions.
    """
    from .utils import get_user_company, face_registration_available
    from django.db.models import Q

    company = get_user_company(request)

    if not face_registration_available(company):
        messages.error(request, 'Face registration is not enabled for your company.')
        return redirect('employee_list')

    # Filters
    search = (request.GET.get('search') or '').strip()
    filter_status = request.GET.get('status', 'all')  # all | registered | missing

    # All active employees
    employees = EmployeeProfile.objects.filter(
        company=company, is_active=True
    ).select_related('user').order_by('employee_id')

    if search:
        employees = employees.filter(
            Q(employee_id__icontains=search) |
            Q(full_name__icontains=search)
        )

    # Annotate with credential
    from .models import FaceCredential, FaceRegistrationConsent

    employee_rows = []
    for emp in employees:
        cred = FaceCredential.objects.filter(employee=emp, is_active=True).first()
        consent = FaceRegistrationConsent.objects.filter(employee=emp, revoked=False).first()

        row = {
            'employee': emp,
            'has_face': bool(cred),
            'credential': cred,
            'consent': consent,
            'registered_at': cred.registered_at if cred else None,
            'match_count': cred.match_count if cred else 0,
            'fail_count': cred.fail_count if cred else 0,
            'last_matched_at': cred.last_matched_at if cred else None,
        }

        if filter_status == 'registered' and not cred:
            continue
        if filter_status == 'missing' and cred:
            continue

        employee_rows.append(row)

    # Summary counts
    total = EmployeeProfile.objects.filter(company=company, is_active=True).count()
    registered = FaceCredential.objects.filter(
        company=company, is_active=True
    ).count()

    context = {
        'employee_rows': employee_rows,
        'search': search,
        'filter_status': filter_status,
        'total_employees': total,
        'total_registered': registered,
        'total_missing': total - registered,
    }
    return render(request, 'face/manage_list.html', context)



@login_required
@hr_admin_required
@company_required
def face_manage(request, user_id):
    """
    HR view: face credential details for one employee.
    Actions: re-register, delete.
    """
    from .utils import get_user_company, face_registration_available

    company = get_user_company(request)

    if not face_registration_available(company):
        messages.error(request, 'Face registration is not enabled for your company.')
        return redirect('employee_list')

    employee = get_object_or_404(
        EmployeeProfile, user_id=user_id, company=company
    )

    # Handle DELETE
    if request.method == 'POST' and request.POST.get('action') == 'delete':
        deleted_cred = FaceCredential.objects.filter(employee=employee).delete()
        deleted_consent = FaceRegistrationConsent.objects.filter(employee=employee).delete()
        messages.success(
            request,
            f'Face credential deleted for {employee.full_name}. '
            f'They will need to re-register.'
        )
        return redirect('face_manage_list')

    # Get credential and consent
    credential = FaceCredential.objects.filter(employee=employee).first()
    consent = FaceRegistrationConsent.objects.filter(employee=employee).first()

    # Recent kiosk logs
    recent_logs = KioskAttendanceLog.objects.filter(
        employee=employee
    ).order_by('-timestamp')[:15]

    context = {
        'employee': employee,
        'credential': credential,
        'consent': consent,
        'recent_logs': recent_logs,
    }
    return render(request, 'face/manage.html', context)


@login_required
@hr_admin_required
@company_required
def face_save_api(request):
    """
    API endpoint: receives 5 face vectors (1024 floats each) from face-register.js,
    validates them, encrypts and stores them.

    Checks: exactly 5 numeric 1024-d vectors, not blank/flat, the 5 samples belong to
    the SAME person, the face is not already registered under ANOTHER employee.
    All similarity checks use the same formula as the kiosk (Human match.similarity).
    """
    import json
    import struct
    import logging
    import numpy as np
    from django.conf import settings
    from django.core.cache import cache
    from django.db import transaction
    from django.http import JsonResponse
    from django.utils import timezone
    from .utils import (
        get_user_company, face_registration_available,
        encrypt_face_vector, decrypt_face_vector
    )

    logger = logging.getLogger(__name__)

    # ── Settings (override in settings.py) ──
    DUP_SIM             = getattr(settings, 'KIOSK_DUP_SIM', 0.85)               # same face under another employee
    TEMPLATE_CONSIST_MIN = getattr(settings, 'KIOSK_TEMPLATE_CONSIST_MIN', 0.45)  # 5 samples = same person

    def _human_sim_matrix(A, B, multiplier=25, vmin=0.2, vmax=0.8):
        # Same formula as Human's match.similarity (same scale as the kiosk)
        d2 = ((A[:, None, :] - B[None, :, :]) ** 2).sum(axis=2)
        norm = np.maximum(0.0, 100.0 - np.sqrt(multiplier * d2)) / 100.0
        return (np.clip(norm, vmin, vmax) - vmin) / (vmax - vmin)

    if request.method != 'POST':
        return JsonResponse({'error': 'POST required'}, status=405)

    company = get_user_company(request)
    if not face_registration_available(company):
        return JsonResponse({'error': 'Feature not enabled'}, status=403)

    try:
        data = json.loads(request.body)
    except json.JSONDecodeError:
        return JsonResponse({'error': 'Invalid JSON'}, status=400)

    employee_id   = data.get('employee_id')
    vectors       = data.get('vectors')   # list of 5 lists (each 1024 floats)
    consent_name  = (data.get('consent_name') or '').strip()
    model_version = str(data.get('model_version') or 'human-3.3.6')[:32]

    # ── 1. Basic validation ──
    if not employee_id:
        return JsonResponse({'error': 'employee_id required'}, status=400)

    if not isinstance(vectors, list) or len(vectors) != 5:
        return JsonResponse({'error': 'Need exactly 5 face samples'}, status=400)

    for v in vectors:
        if not isinstance(v, list) or len(v) != 1024:
            return JsonResponse({'error': 'Each vector must have 1024 floats'}, status=400)

    if not consent_name:
        return JsonResponse({'error': 'Consent name required'}, status=400)

    try:
        arr = np.array(vectors, dtype=np.float32)          # shape (5, 1024)
    except (TypeError, ValueError):
        return JsonResponse({'error': 'Vectors must contain numbers only'}, status=400)
    if arr.shape != (5, 1024) or not np.all(np.isfinite(arr)):
        return JsonResponse({'error': 'Invalid face data'}, status=400)

    # ── 2. Quality check (flat / empty vectors = bad capture) ──
    for i in range(5):
        if float(np.std(arr[i])) < 0.01:
            return JsonResponse(
                {'error': f'Face sample {i+1} is too blurry or dark. Please re-register in better light.'},
                status=400)

    # Employee must belong to this company
    employee = EmployeeProfile.objects.filter(id=employee_id, company=company).first()
    if not employee:
        return JsonResponse({'error': 'Employee not found'}, status=404)

    # ── 3. The 5 samples must be the same person ──
    S = _human_sim_matrix(arr, arr)
    mean_to_others = (S.sum(axis=1) - np.diag(S)) / 4.0
    if float(mean_to_others.min()) < TEMPLATE_CONSIST_MIN:
        logger.warning(f'[face-register] inconsistent samples for {employee.employee_id}: '
                       f'{[round(float(x), 2) for x in mean_to_others]}')
        return JsonResponse({
            'error': 'The 5 samples do not look like the same person. '
                     'Make sure only ONE person is in front of the camera and try again.'
        }, status=400)

    # ── 4. DUPLICATE FACE CHECK (same person under another employee) ──
    # Old check used cosine > 0.75 on vector_1 only: far too loose for these
    # embeddings, it could flag two different people as "duplicate".
    existing_creds = FaceCredential.objects.filter(
        company=company, is_active=True
    ).exclude(employee=employee).select_related('employee')

    for cred in existing_creds:
        stored = []
        for _i in range(1, 6):
            try:
                blob = getattr(cred, f'vector_{_i}')
                if not blob:
                    continue
                raw = decrypt_face_vector(bytes(blob))
                stored.append(np.array(struct.unpack('1024f', raw), dtype=np.float32))
            except Exception:
                continue
        if not stored:
            continue

        best = float(_human_sim_matrix(arr, np.vstack(stored)).max())
        if best >= DUP_SIM:
            logger.warning(f'[face-register] duplicate: {employee.employee_id} vs '
                           f'{cred.employee.employee_id} sim={best:.3f}')
            return JsonResponse({
                'error': f'Duplicate Face! Yeh face pehle se {cred.employee.full_name} '
                         f'({cred.employee.employee_id}) ke naam par registered hai.'
            }, status=400)

    # ── 5. Convert vectors to bytes and encrypt ──
    encrypted_vectors = []
    for i in range(5):
        raw_bytes = struct.pack('1024f', *arr[i].tolist())
        encrypted_vectors.append(encrypt_face_vector(raw_bytes))

    # ── 6. Save credential + consent together ──
    with transaction.atomic():
        credential, created = FaceCredential.objects.update_or_create(
            employee=employee,
            defaults={
                'company':        company,
                'vector_1':       encrypted_vectors[0],
                'vector_2':       encrypted_vectors[1],
                'vector_3':       encrypted_vectors[2],
                'vector_4':       encrypted_vectors[3],
                'vector_5':       encrypted_vectors[4],
                'is_active':      True,
                'registered_by':  request.user,
                'model_version':  model_version,
            },
        )

        FaceRegistrationConsent.objects.update_or_create(
            employee=employee,
            defaults={
                'company':              company,
                'consent_given':        True,
                'consent_given_at':     timezone.now(),
                'employee_signature':   consent_name,
                'witnessed_by':         request.user,
                'revoked':              False,
            },
        )

    # kiosk caches decrypted vectors for 60 s — clear so the new face works at once
    cache.delete(f'kiosk_faces_{company.id}')

    return JsonResponse({
        'success':      True,
        'employee_id':  employee.employee_id,
        'full_name':    employee.full_name,
        'created':      created,
        'message':      f'Face registered for {employee.full_name}',
    })


# ═══════════════════════════════════════════════════════════════
# KIOSK VIEWS — Face-recognition attendance
# ═══════════════════════════════════════════════════════════════

@csrf_exempt
def kiosk_activate_api(request):
    """
    API: kiosk device activates itself with a one-time PIN.
    POST JSON: { token, pin, fingerprint }
    """
    from django.http import JsonResponse
    from .models import KioskDevice
    from django.utils import timezone
    import json
    import logging

    logger = logging.getLogger(__name__)

    if request.method != 'POST':
        return JsonResponse({'error': 'POST required'}, status=405)

    try:
        data = json.loads(request.body)
    except json.JSONDecodeError:
        return JsonResponse({'error': 'Invalid JSON'}, status=400)

    token       = data.get('token', '').strip()
    pin         = (data.get('pin') or '').strip()
    fingerprint = (data.get('fingerprint') or '').strip()

    if not token or not pin:
        return JsonResponse({'error': 'Token and PIN required'}, status=400)

    kiosk = KioskDevice.objects.filter(device_token=token, is_active=True).first()
    if not kiosk:
        return JsonResponse({'error': 'Invalid kiosk token'}, status=403)

    if kiosk.is_activated:
        return JsonResponse({'error': 'Kiosk already activated'}, status=400)

    if kiosk.activation_pin != pin:
        logger.warning(f'[kiosk] Wrong PIN for {kiosk.name} from {request.META.get("REMOTE_ADDR")}')
        return JsonResponse({'error': 'Invalid PIN'}, status=403)

    kiosk.is_activated = True
    kiosk.activated_at = timezone.now()
    kiosk.device_fingerprint = fingerprint[:200]
    kiosk.save(update_fields=['is_activated', 'activated_at', 'device_fingerprint'])

    request.session['kiosk_session_token'] = token
    request.session.set_expiry(60 * 60 * 24 * 365)

    logger.info(f'[kiosk] Activated: {kiosk.name} ({kiosk.company.name})')

    return JsonResponse({
        'success': True,
        'kiosk_name': kiosk.name,
        'company_name': kiosk.company.name,
    })



@login_required
@hr_admin_required
@company_required
def kiosk_activate_manual(request, pk):
    """HR/superuser activates a kiosk without the tablet entering the PIN."""
    from .models import KioskDevice
    from django.utils import timezone

    if request.method != 'POST':
        return redirect('kiosk_device_list')

    kiosk = get_object_or_404(KioskDevice, id=pk, company=request.user_company)

    if kiosk.is_activated:
        messages.info(request, f'"{kiosk.name}" is already activated.')
    else:
        kiosk.is_activated = True
        kiosk.activated_at = timezone.now()
        kiosk.device_fingerprint = 'hr-manual-activation'
        kiosk.save(update_fields=['is_activated', 'activated_at', 'device_fingerprint'])
        messages.success(request, f'"{kiosk.name}" activated from HR side.')

    return redirect('kiosk_device_list')
    

@login_required
@hr_admin_required
@company_required
def kiosk_reset_activation(request, pk):
    """HR resets a kiosk activation → device must re-enter PIN with a new PIN."""
    from .utils import get_user_company
    import secrets

    company = get_user_company(request)
    kiosk = get_object_or_404(KioskDevice, id=pk, company=company)

    if request.method == 'POST':
        kiosk.is_activated = False
        kiosk.activated_at = None
        kiosk.device_fingerprint = ''
        kiosk.activation_pin = str(secrets.randbelow(9000) + 1000)
        kiosk.save()

        messages.success(
            request,
            f'Kiosk "{kiosk.name}" activation reset. New PIN: {kiosk.activation_pin}'
        )
        return redirect('kiosk_device_list')

    return render(request, 'kiosk/reset_activation.html', {'kiosk': kiosk})


@login_required
@hr_admin_required
@company_required
def kiosk_device_list(request):
    """HR view: list all kiosks with activation status."""
    from .utils import get_user_company, face_registration_available

    company = get_user_company(request)
    kiosks = KioskDevice.objects.filter(company=company).order_by('-created_at')

    context = {
        'kiosks': kiosks,
        'face_enabled': face_registration_available(company),
    }
    return render(request, 'kiosk/device_list.html', context)



def kiosk_page(request):
    """
    Renders the kiosk UI.
    Auth: ?token=<device_token>
    Public (no login required) — token is the credential.
    """
    from .models import KioskDevice
    from .utils import face_registration_available

    token = request.GET.get('token', '').strip()
    if not token:
        return render(request, 'kiosk/error.html', {
            'error_title': 'Invalid Kiosk URL',
            'error_msg': 'Missing device token. Please contact HR.',
        }, status=400)

    kiosk = KioskDevice.objects.filter(
        device_token=token, is_active=True
    ).select_related('company').first()

    if not kiosk:
        return render(request, 'kiosk/error.html', {
            'error_title': 'Kiosk Not Found',
            'error_msg': 'This device is not registered or has been deactivated. Please contact HR.',
        }, status=404)

    # ── Check activation ──
    session_token = request.session.get('kiosk_session_token')

    if not kiosk.is_activated or session_token != token:
        return render(request, 'kiosk/activate.html', {
            'kiosk_name':   kiosk.name,
            'company_name': kiosk.company.name,
            'token':        token,
        })

    # Update last ping
    from django.utils import timezone
    ip = request.META.get('HTTP_X_FORWARDED_FOR', '').split(',')[0].strip() or request.META.get('REMOTE_ADDR')
    kiosk.last_ping = timezone.now()
    kiosk.last_ip = ip
    kiosk.save(update_fields=['last_ping', 'last_ip'])

    context = {
        'kiosk':         kiosk,
        'kiosk_name':    kiosk.name,
        'company_name':  kiosk.company.name,
        'token':         token,
        'static_base':   '/static/vendor/face-api',
    }
    return render(request, 'kiosk/index.html', context)


def kiosk_get_vectors(request):
    """
    API: returns all active employee face vectors for the kiosk's company.
    Auth: ?token=<device_token>
    Returns JSON with vectors (decrypted) — client-side matching.
    """
    from .models import KioskDevice, FaceCredential
    from .utils import decrypt_face_vector
    import struct
    from django.http import JsonResponse

    token = request.GET.get('token', '').strip()
    kiosk = KioskDevice.objects.filter(device_token=token, is_active=True).first()

    if not kiosk:
        return JsonResponse({'error': 'Invalid kiosk token'}, status=403)

    credentials = FaceCredential.objects.filter(
        company=kiosk.company, is_active=True
    ).select_related('employee')

    result = []
    for cred in credentials:
        try:
            vectors = []
            for i in range(1, 6):
                enc = getattr(cred, f'vector_{i}')
                raw = decrypt_face_vector(bytes(enc))
                # Unpack 128 floats from bytes
                floats = list(struct.unpack('1024f', raw))
                vectors.append(floats)

            result.append({
                'employee_id':   cred.employee.id,
                'employee_code': cred.employee.employee_id,
                'full_name':     cred.employee.full_name,
                'designation':   cred.employee.designation or '',
                'department':    cred.employee.department or '',
                'threshold':     cred.match_threshold,
                'vectors':       vectors,   # list of 5 arrays of 128 floats
            })
        except Exception as e:
            # Skip corrupted credentials
            continue

    return JsonResponse({
        'kiosk':   kiosk.name,
        'company': kiosk.company.name,
        'count':   len(result),
        'employees': result,
    })





# ═══════════════════════════════════════════════════════════════
# SIMPLE REPLACE: delete your old kiosk_clock_api function (with its
# decorators) and paste this whole block. Needs: pip install numpy
# Imports needed at top of views file: csrf_exempt and ratelimit
#   from django.views.decorators.csrf import csrf_exempt
#   from django_ratelimit.decorators import ratelimit   # your existing import
# ═══════════════════════════════════════════════════════════════

# ── Rate limits ──
@ratelimit(key='ip',                    rate='60/m', method='POST', block=True)
@ratelimit(key='header:x-kiosk-client', rate='30/m', method='POST', block=True)
@csrf_exempt
def kiosk_clock_api(request):
    """
    POST JSON: { token, employee_id, action, confidence, descriptor, liveness_verified }

    The server decides identity. Client employee_id/confidence are only hints
    and are cross-checked against the server's own match.
    """
    from .models import (KioskDevice, EmployeeProfile, Attendance,
                         KioskAttendanceLog, FaceCredential, Holiday)
    from .utils import decrypt_face_vector
    from django.core.cache import cache
    from django.db import transaction
    from django.http import JsonResponse
    from django.utils import timezone
    from decimal import Decimal
    from datetime import timedelta
    import json
    import time
    import hashlib
    import struct
    import logging
    import numpy as np          # pip install numpy

    logger = logging.getLogger(__name__)

    # ── Face-match settings (can be overridden in settings.py) ──
    from django.conf import settings
    FACE_SIM_MIN    = getattr(settings, 'KIOSK_FACE_SIM_MIN', 0.70)     # MUST equal SIM_MIN in kiosk.js; calibrate with calibrate_faces.py
    FACE_SIM_MARGIN = getattr(settings, 'KIOSK_FACE_SIM_MARGIN', 0.06)
    FACE_CACHE_TTL  = 60

    def _human_similarity(live, stored_matrix, multiplier=25, vmin=0.2, vmax=0.8):
        # Same formula as Human's match.similarity (same scale as the browser)
        diff = stored_matrix - live
        dist = multiplier * np.sum(diff * diff, axis=1)
        normalized = np.maximum(0.0, 100.0 - np.sqrt(dist)) / 100.0
        return (np.clip(normalized, vmin, vmax) - vmin) / (vmax - vmin)

    def _load_company_faces(company):
        key = f'kiosk_faces_{company.id}'
        cached = cache.get(key)
        if cached:
            return cached
        emp_ids, vectors = [], []
        creds = FaceCredential.objects.filter(company=company, is_active=True).select_related('employee')
        for cred in creds:
            for i in range(1, 6):
                try:
                    blob = getattr(cred, f'vector_{i}')
                    if not blob:
                        continue
                    raw = decrypt_face_vector(bytes(blob))
                    vec = np.array(struct.unpack('1024f', raw), dtype=np.float32)
                    if np.all(np.isfinite(vec)):
                        emp_ids.append(cred.employee_id)
                        vectors.append(vec)
                except Exception as e:
                    logger.error(f'[kiosk] vector decode failed cred={cred.id} slot={i}: {e}')
        matrix = np.vstack(vectors) if vectors else np.empty((0, 1024), dtype=np.float32)
        cache.set(key, (emp_ids, matrix), FACE_CACHE_TTL)
        return emp_ids, matrix

    def _identify_face(company, live_descriptor):
        # Returns (best_employee_id, best_sim, second_best_sim) — per EMPLOYEE
        emp_ids, matrix = _load_company_faces(company)
        if matrix.shape[0] == 0:
            return None, 0.0, 0.0
        sims = _human_similarity(np.array(live_descriptor, dtype=np.float32), matrix)
        per_emp = {}
        for eid, s in zip(emp_ids, sims):
            if s > per_emp.get(eid, -1.0):
                per_emp[eid] = float(s)
        ranked = sorted(per_emp.items(), key=lambda kv: kv[1], reverse=True)
        return ranked[0][0], ranked[0][1], (ranked[1][1] if len(ranked) > 1 else 0.0)

    # ── 1. Method check ──
    if request.method != 'POST':
        return JsonResponse({'error': 'POST required'}, status=405)

    # ── 2. Custom header check ──
    if request.headers.get('X-Kiosk-Client') != 'nitohr-kiosk-v1':
        logger.warning(f'[kiosk] Rejected request from {request.META.get("REMOTE_ADDR")} — bad X-Kiosk-Client header')
        return JsonResponse({'error': 'Invalid client'}, status=403)

    # ── 3. Parse JSON ──
    try:
        data = json.loads(request.body)
    except json.JSONDecodeError:
        return JsonResponse({'error': 'Invalid JSON'}, status=400)

    token             = (data.get('token') or '').strip()
    employee_id       = data.get('employee_id')
    action            = data.get('action', 'auto')
    live_descriptor   = data.get('descriptor')
    liveness_verified = data.get('liveness_verified', False)

    # ── 4. Descriptor format ──
    if not isinstance(live_descriptor, list) or len(live_descriptor) != 1024:
        return JsonResponse({'error': 'Face descriptor missing or invalid'}, status=400)
    try:
        live_descriptor = [float(x) for x in live_descriptor]
        if not np.all(np.isfinite(live_descriptor)):
            raise ValueError('non-finite')
    except (TypeError, ValueError):
        return JsonResponse({'error': 'Descriptor values invalid'}, status=400)

    # ── 5. Liveness flag (client-side only; cannot be verified by server) ──
    if not liveness_verified:
        return JsonResponse({'error': 'Liveness verification required.'}, status=400)

    # ── 6. Kiosk token / activation / session ──
    kiosk = KioskDevice.objects.filter(device_token=token, is_active=True).first()
    if not kiosk:
        return JsonResponse({'error': 'Invalid kiosk token'}, status=403)
    if not kiosk.is_activated:
        return JsonResponse({'error': 'Kiosk not activated. Please enter PIN first.'}, status=403)
    if request.session.get('kiosk_session_token') != token:
        return JsonResponse({'error': 'Kiosk session required. Please reload.'}, status=403)

    # ── 6b. Replay protection ──
    # A live camera never produces the exact same 1024 numbers twice. If the same
    # descriptor arrives again within 10 minutes it was captured and re-sent.
    # (Needs a cache shared by all workers, e.g. Redis/Memcached/DB; with per-process
    #  LocMemCache it only protects within one worker.)
    _arr = np.round(np.array(live_descriptor, dtype=np.float32), 3)
    _replay_key = f'kiosk_replay_{kiosk.id}_' + hashlib.sha256(_arr.tobytes()).hexdigest()
    if not cache.add(_replay_key, 1, 600):
        logger.warning(f'[kiosk] Replay rejected for {kiosk.name}')
        return JsonResponse({'error': 'Duplicate scan rejected. Please scan again.'}, status=403)

    client_fp = (data.get('fingerprint') or '').strip()
    if kiosk.device_fingerprint and client_fp and client_fp != kiosk.device_fingerprint:
        logger.warning(f'[kiosk] Fingerprint mismatch for {kiosk.name} (allowed anyway)')

    # ── 7. Token expiry ──
    kiosk_expires = getattr(kiosk, 'expires_at', None)
    if kiosk_expires and kiosk_expires < timezone.localdate():
        logger.warning(f'[kiosk] Expired token used: {kiosk.name}')
        return JsonResponse({'error': 'Kiosk token expired. Contact HR.'}, status=403)

    # ── 8. Stale kiosk warning ──
    if kiosk.last_ping and (timezone.now() - kiosk.last_ping) > timedelta(days=30):
        logger.warning(f'[kiosk] Stale kiosk accessed: {kiosk.name}')

    # ── 9. IP allowlist ──
    # NOTE: X-Forwarded-For can be spoofed unless your proxy overwrites it.
    client_ip = (
        request.META.get('HTTP_X_FORWARDED_FOR', '').split(',')[0].strip()
        or request.META.get('REMOTE_ADDR', '')
    )
    if getattr(kiosk, 'allowed_ip_prefix', '') and client_ip and hasattr(kiosk, 'is_ip_allowed'):
        try:
            if not kiosk.is_ip_allowed(client_ip):
                logger.warning(f'[kiosk] IP {client_ip} not allowed for {kiosk.name}')
                return JsonResponse({'error': 'Kiosk not allowed from this IP'}, status=403)
        except Exception as e:
            logger.error(f'[kiosk] IP check error: {e}')

    # ── 10. Settings ──
    _min_h = getattr(kiosk, 'min_hours_before_out', None)
    MIN_HOURS_BETWEEN_IN_OUT = float(_min_h) if _min_h is not None else 2.0
    COOLDOWN_SECONDS = 300

    # ── 11. Validate action early ──
    if action not in ('in', 'out', 'auto'):
        return JsonResponse({'error': 'action must be in, out, or auto'}, status=400)

    # ── 12. SERVER-SIDE FACE IDENTIFICATION (the server decides who this is) ──
    try:
        best_emp_id, best_sim, second_sim = _identify_face(kiosk.company, live_descriptor)
    except Exception as e:
        logger.error(f'[kiosk-verify] identification failed: {e}')
        return JsonResponse({'error': 'Face verification error'}, status=500)

    if best_emp_id is None:
        return JsonResponse({'error': 'No faces registered in this company'}, status=404)

    # Log every score so you can calibrate thresholds from real data
    # (warning level so it shows in journalctl; set KIOSK_DEBUG_SCORES=False in settings after calibration)
    _score_msg = (f'[kiosk-verify] best={best_sim:.3f} second={second_sim:.3f} '
                  f'best_emp={best_emp_id} claimed={employee_id}')
    if getattr(settings, 'KIOSK_DEBUG_SCORES', True):
        logger.warning(_score_msg)
    else:
        logger.info(_score_msg)

    # The employee we trust is the one the SERVER matched, not what the browser sent
    matched_employee = EmployeeProfile.objects.filter(
        id=best_emp_id, company=kiosk.company, is_active=True
    ).first()

    def _log_fail(result, emp=None):
        try:
            KioskAttendanceLog.objects.create(
                kiosk=kiosk, company=kiosk.company,
                employee=emp or matched_employee,
                action=action if action in ('in', 'out') else 'in',
                result=result, confidence=best_sim,
                ip_address=client_ip,
                user_agent=request.META.get('HTTP_USER_AGENT', '')[:500],
            )
        except Exception as e:
            logger.error(f'[kiosk] fail-log error: {e}')

    # (a) Not similar enough → stranger
    if matched_employee is None or best_sim < FACE_SIM_MIN:
        _log_fail('no_match')
        return JsonResponse({'error': 'Face not recognized.'}, status=403)

    # (b) Ambiguous: two different employees look almost equally close
    if second_sim and (best_sim - second_sim) < FACE_SIM_MARGIN:
        _log_fail('no_match')
        logger.warning(f'[kiosk] Ambiguous match best={best_sim:.3f} second={second_sim:.3f}')
        return JsonResponse({'error': 'Face match ambiguous. Look straight and try again.'}, status=403)

    # (c) Browser claimed a different employee than the server matched
    if str(employee_id) != str(matched_employee.id):
        _log_fail('no_match')
        logger.warning(f'[kiosk] SECURITY: client sent ID {employee_id}, server matched {matched_employee.id}')
        return JsonResponse({'error': 'Face does not match the selected employee.'}, status=403)

    employee = matched_employee
    confidence = best_sim   # server-computed, ignore client value

    # Update match metrics
    try:
        credential = FaceCredential.objects.filter(employee=employee, is_active=True).first()
        if credential:
            credential.match_count = (credential.match_count or 0) + 1
            credential.last_matched_at = timezone.now()
            credential.save(update_fields=['match_count', 'last_matched_at'])
    except Exception as e:
        logger.error(f'[kiosk] metrics update failed: {e}')

    # ── 13. Cooldown ──
    last_log = KioskAttendanceLog.objects.filter(
        employee=employee, company=kiosk.company, result='match',
    ).order_by('-timestamp').first()

    if last_log:
        seconds_ago = (timezone.now() - last_log.timestamp).total_seconds()
        if seconds_ago < COOLDOWN_SECONDS:
            minutes_ago = max(1, int(seconds_ago // 60))
            return JsonResponse({
                'success': True, 'employee_id': employee.employee_id,
                'full_name': employee.full_name, 'action': 'cooldown',
                'message': f'Already processed {minutes_ago} min ago',
                'time': timezone.localtime().strftime('%I:%M %p'),
            }, status=200)

    today     = timezone.localdate()
    yesterday = today - timedelta(days=1)
    now       = timezone.now()

    # ── 14. Auto-decide action ──
    if action == 'auto':
        _open = Attendance.objects.filter(
            user=employee.user, company=kiosk.company,
            date__in=[today, yesterday],
            check_in_time__isnull=False, check_out_time__isnull=True,
        ).order_by('-date').first()

        if _open:
            action = 'out'
        else:
            _today_row = Attendance.objects.filter(
                user=employee.user, company=kiosk.company, date=today,
            ).first()
            if _today_row and _today_row.check_out_time:
                return JsonResponse({
                    'success': True, 'employee_id': employee.employee_id,
                    'full_name': employee.full_name, 'action': 'already_done',
                    'message': 'Already clocked in and out today',
                    'time': timezone.localtime().strftime('%I:%M %p'),
                }, status=200)
            action = 'in'

    # ── 15. Kiosk permissions ──
    if action == 'in' and not kiosk.allow_clock_in:
        return JsonResponse({'error': 'Clock-in disabled on this kiosk'}, status=403)
    if action == 'out' and not kiosk.allow_clock_out:
        return JsonResponse({'error': 'Clock-out disabled on this kiosk'}, status=403)

    # ── 16. Weekend / holiday detection ──
    from .utils import is_weekend_for_shift

    _is_weekend = is_weekend_for_shift(today, employee.shift) if employee.shift else False
    _is_holiday = Holiday.objects.filter(company=kiosk.company, date=today).exists()

    if _is_holiday:
        _offday_status = 'Holiday Work'
    elif _is_weekend:
        _offday_status = 'Weekend Work'
    else:
        _offday_status = None

    if _offday_status:
        _policy = getattr(employee.shift, 'weekend_work_policy', 'overtime') or 'overtime'
        if _policy == 'none':
            logger.warning(f'[kiosk] Rejected {employee.employee_id} on {_offday_status} — policy=none')
            return JsonResponse({'error': 'Weekend/holiday work not allowed on this shift. Contact HR.'}, status=403)

    # ── 17. Attendance row (atomic: prevents double-tap race creating duplicates) ──
    _is_overnight = bool(employee.shift and getattr(employee.shift, 'is_overnight', False))

    with transaction.atomic():
        _open_yesterday = None
        if _is_overnight:
            _open_yesterday = Attendance.objects.select_for_update().filter(
                user=employee.user, company=kiosk.company,
                date=yesterday, check_out_time__isnull=True,
            ).first()

        if _open_yesterday:
            att = _open_yesterday
        else:
            att, _created = Attendance.objects.get_or_create(
                user=employee.user, company=kiosk.company, date=today,
                defaults={
                    'shift': employee.shift, 'state': '',
                    'status': _offday_status or 'Present',
                }
            )
            att = Attendance.objects.select_for_update().get(pk=att.pk)

        # ── 18. Clock IN ──
        if action == 'in':
            if att.check_in_time:
                response_msg = f'Already clocked in at {timezone.localtime(att.check_in_time).strftime("%I:%M %p")}'
                response_act = 'already_in'
            else:
                att.check_in_time = now
                att.state = 'checked_in'
                if att.status in ('', 'Absent', 'Missing Checkout', None):
                    att.status = _offday_status or 'Present'

                # ── NEW: set late_minutes on clock-in (matches GPS clock_in) ──
                _late_now = 0
                if employee.shift:
                    try:
                        from datetime import datetime as _dt
                        _shift_start_in = timezone.make_aware(_dt.combine(att.date, employee.shift.start_time))
                        _grace_in = float(employee.shift.grace_period or 0)
                        if now > _shift_start_in + timedelta(minutes=_grace_in):
                            _late_now = int((now - _shift_start_in).total_seconds() // 60)
                    except Exception:
                        pass
                att.late_minutes = _late_now

                att.save(update_fields=['check_in_time', 'state', 'status', 'late_minutes'])

                try:
                    from .utils import sync_late_deductions
                    sync_late_deductions(employee, now.year, now.month)
                except Exception as e:
                    logger.error(f'[kiosk] sync_late_deductions failed for {employee.employee_id}: {e}')

                response_msg = f'Clocked in at {timezone.localtime(now).strftime("%I:%M %p")}'
                response_act = 'in'

        # ── 19. Clock OUT ──
        else:
            if not att.check_in_time:
                response_msg = 'You have not clocked in yet'
                response_act = 'not_in'
            elif att.check_out_time:
                response_msg = f'Already clocked out at {timezone.localtime(att.check_out_time).strftime("%I:%M %p")}'
                response_act = 'already_out'
            else:
                elapsed = now - att.check_in_time
                hours_since_in = elapsed.total_seconds() / 3600

                if hours_since_in < MIN_HOURS_BETWEEN_IN_OUT:
                    total_minutes = int(elapsed.total_seconds() // 60)
                    h, m = divmod(total_minutes, 60)
                    elapsed_str = f'{h}h {m}m' if h else f'{m} min'

                    req_h = int(MIN_HOURS_BETWEEN_IN_OUT)
                    req_m = int(round((MIN_HOURS_BETWEEN_IN_OUT - req_h) * 60))
                    req_str = (f'{req_h}h {req_m}m' if (req_h and req_m)
                               else (f'{req_h}h' if req_h else f'{req_m} min'))

                    return JsonResponse({
                        'success': True, 'employee_id': employee.employee_id,
                        'full_name': employee.full_name, 'action': 'too_soon',
                        'message': f'Clocked in {elapsed_str} ago · Minimum {req_str} required',
                        'time': timezone.localtime().strftime('%I:%M %p'),
                    }, status=200)

                
                att.check_out_time = now
                att.state = 'checked_out'
                att.total_working_time = now - att.check_in_time

                # ── NEW: recompute status based on worked hours (same as GPS clock_out) ──
                _day_shift = att.shift or employee.shift
                _preserved_statuses = ('Weekend Work', 'Holiday Work', 'Under Review', 'On Leave')

                if _day_shift and att.status not in _preserved_statuses:
                    _in_min = att.check_in_time.replace(second=0, microsecond=0)
                    _out_min = att.check_out_time.replace(second=0, microsecond=0)
                    _worked_mins = (_out_min - _in_min).total_seconds() / 60
                    _min_req = float(_day_shift.min_working_hours or 480)
                    if _min_req < 24:
                        _min_req = _min_req * 60
                    _grace = float(_day_shift.grace_period or 0)
                    _half = _min_req / 2
                    _present_thr = _min_req - _grace

                    if _worked_mins < _half:
                        att.status = 'Absent'
                        att.is_half_day = False
                    elif _worked_mins < _present_thr:
                        att.status = 'Half-Day'
                        att.is_half_day = True
                    else:
                        att.status = 'Present'
                        att.is_half_day = False

                    # Recompute late_minutes (based on check-in time vs shift start)
                    try:
                        from datetime import datetime as _dt
                        _shift_start_out = timezone.make_aware(_dt.combine(att.date, _day_shift.start_time))
                        if att.check_in_time > _shift_start_out + timedelta(minutes=_grace):
                            att.late_minutes = int((att.check_in_time - _shift_start_out).total_seconds() // 60)
                        else:
                            att.late_minutes = 0
                    except Exception:
                        pass

                    # Recompute early_out + overtime
                    try:
                        from .utils import get_shift_end_dt
                        _shift_end = get_shift_end_dt(att.date, _day_shift)
                        if _shift_end:
                            if att.check_out_time < _shift_end:
                                att.early_out_minutes = int((_shift_end - att.check_out_time).total_seconds() // 60)
                            else:
                                att.early_out_minutes = 0
                            if att.check_out_time > _shift_end and _day_shift.overtime_allowed:
                                _ot_min = int((att.check_out_time - _shift_end).total_seconds() // 60)
                                _min_ot = int(getattr(_day_shift, 'min_overtime_minutes', 0) or 0)
                                if _ot_min >= _min_ot:
                                    _limit_ot = int((_day_shift.overtime_limit or 0) * 60)
                                    att.overtime_minutes = min(_ot_min, _limit_ot) if _limit_ot > 0 else _ot_min
                                else:
                                    att.overtime_minutes = 0
                            else:
                                att.overtime_minutes = 0
                    except Exception:
                        pass

                att.save(update_fields=[
                    'check_out_time', 'state', 'total_working_time',
                    'status', 'is_half_day', 'late_minutes', 'early_out_minutes', 'overtime_minutes'
                ])


                # Weekend/Holiday comp-off credit
                if att.status in ('Weekend Work', 'Holiday Work'):
                    _policy = getattr(employee.shift, 'weekend_work_policy', 'overtime') or 'overtime'
                    if _policy == 'comp_off':
                        try:
                            from .models import CompOffCredit
                            _min_half = int((employee.shift.min_working_hours or 480) // 2)
                            _worked_min = int(att.total_working_time.total_seconds() // 60) if att.total_working_time else 0
                            if _worked_min >= _min_half and not CompOffCredit.objects.filter(attendance=att).exists():
                                CompOffCredit.objects.create(
                                    employee=employee, company=kiosk.company,
                                    attendance=att, earned_on=att.date,
                                    days_credited=Decimal('1.0'),
                                    expires_at=att.date + timedelta(days=90),
                                    status='ACTIVE',
                                )
                                logger.info(f'[kiosk] CompOffCredited {employee.employee_id} for {att.date}')
                        except Exception as e:
                            logger.error(f'[kiosk] comp-off credit failed: {e}')

                response_msg = f'Clocked out at {timezone.localtime(now).strftime("%I:%M %p")}'
                response_act = 'out'

    # ── 20. Audit log (server-computed confidence) ──
    KioskAttendanceLog.objects.create(
        kiosk=kiosk, company=kiosk.company, employee=employee,
        action=action, result='match', confidence=confidence,
        attendance=att, ip_address=client_ip,
        user_agent=request.META.get('HTTP_USER_AGENT', '')[:500],
    )

    return JsonResponse({
        'success':     True,
        'employee_id': employee.employee_id,
        'full_name':   employee.full_name,
        'action':      response_act,
        'message':     response_msg,
        'time':        timezone.localtime(now).strftime('%I:%M %p'),
        'check_in':    timezone.localtime(att.check_in_time).strftime('%I:%M %p') if att.check_in_time else None,
        'check_out':   timezone.localtime(att.check_out_time).strftime('%I:%M %p') if att.check_out_time else None,
    })



def kiosk_manifest(request):
    data = {
        "id": "/kiosk/",
        "name": "NitoHR Kiosk",
        "short_name": "Kiosk",
        "description": "Attendance kiosk for NitoHR",
        "start_url": "/kiosk/",
        "scope": "/kiosk/",
        "display": "standalone",
        "orientation": "portrait",
        "background_color": "#0f172a",
        "theme_color": "#0f172a",
        "icons": [
            {
                "src": "/static/icons/k-icon-192.png",
                "sizes": "192x192",
                "type": "image/png",
                "purpose": "any"
            },
            {
                "src": "/static/icons/k-icon-512.png",
                "sizes": "512x512",
                "type": "image/png",
                "purpose": "any"
            },
            {
                "src": "/static/icons/icon2.svg",
                "sizes": "any",
                "type": "image/svg+xml",
                "purpose": "any"
            }
        ]
    }
    return JsonResponse(data, content_type="application/manifest+json")
    


def kiosk_sw(request):
    path = settings.BASE_DIR / 'static' / 'kiosk' / 'sw.js'
    with open(path) as f:
        content = f.read()
    resp = HttpResponse(content, content_type='application/javascript')
    resp['Service-Worker-Allowed'] = '/kiosk/'
    resp['Cache-Control'] = 'no-cache'
    return resp


def app_manifest(request):
    path = settings.BASE_DIR / 'static' / 'manifest-app.webmanifest'
    with open(path) as f:
        content = f.read()
    resp = HttpResponse(content, content_type='application/manifest+json')
    resp['Cache-Control'] = 'public, max-age=3600'
    return resp


def app_sw(request):
    path = settings.BASE_DIR / 'static' / 'sw-app.js'
    with open(path) as f:
        content = f.read()
    resp = HttpResponse(content, content_type='application/javascript')
    resp['Service-Worker-Allowed'] = '/'
    resp['Cache-Control'] = 'no-cache'
    return resp