import os
import re
import csv
import json
import datetime
from decimal import Decimal
from urllib.parse import urlencode
from django.shortcuts import render, redirect, get_object_or_404
from django.http import HttpResponse, JsonResponse, Http404
from django.contrib import messages
from django.utils import timezone
from django.db.models import Sum, Count, Q, F, FloatField, ExpressionWrapper, Value, Max, ProtectedError
from django.db.models.functions import Coalesce, TruncMonth
from django.contrib.auth.decorators import user_passes_test
from django.db import transaction
from django.urls import reverse
from django.conf import settings
from django.core.paginator import Paginator, EmptyPage, PageNotAnInteger
from .models import User, Worker, WorkerPayout, DailyWorkerClosing, generate_unique_user_uid, ensure_worker_profile
from production.models import (
    Customer, ProductModel, ProductModelOperation, Order, Ticket, Box,
    Article, Operation, ArticleOperation, OrderItem, OperationGroup,
    OperationGroupItem, DefectReason, ControlSetting, CuttingBatch, CuttingBatchItem
)
from production.excel_reports import compact_ticket_ids
from production.services import get_patok_code, get_patok_name


def superadmin_required(view_func):
    """
    Ruxsat tekshiruvi: faqat superuser yoki SUPER_ADMIN roliga ega foydalanuvchilar
    """
    def _wrapped_view(request, *args, **kwargs):
        if not request.user.is_authenticated:
            # Login sahifasiga yo'naltirish
            return redirect(f'/login/?next={request.path}')
        if not (request.user.is_superuser or request.user.role == User.Role.SUPER_ADMIN):
            messages.error(request, "Ushbu sahifaga kirish uchun Super Admin huquqi talab qilinadi!")
            return redirect('production:dashboard')
        return view_func(request, *args, **kwargs)
    return _wrapped_view


def payroll_admin_required(view_func):
    """
    Ruxsat tekshiruvi: Super Admin (HQ) yoki Filial Admini (BRANCH_ADMIN)
    """
    def _wrapped_view(request, *args, **kwargs):
        if not request.user.is_authenticated:
            return redirect(f'/login/?next={request.path}')
        if not (request.user.is_superuser or request.user.role in [User.Role.SUPER_ADMIN, User.Role.BRANCH_ADMIN]):
            messages.error(request, "Ushbu sahifaga kirish huquqingiz yo'q!")
            return redirect('root_login')
        return view_func(request, *args, **kwargs)
    return _wrapped_view


@superadmin_required
def superadmin_dashboard(request):
    today = timezone.localdate()
    period = request.GET.get('period', 'today')

    ticket_filter = Q(status=Ticket.Status.SCANNED)
    if period == 'today':
        ticket_filter &= Q(scanned_at__date=today)
    elif period == 'week':
        week_start = today - timezone.timedelta(days=today.weekday())
        ticket_filter &= Q(scanned_at__date__gte=week_start)
    elif period == 'month':
        ticket_filter &= Q(scanned_at__year=today.year, scanned_at__month=today.month)

    filtered_tickets = Ticket.objects.filter(ticket_filter)

    # 1. Moliyaviy KPI lar
    total_earned = filtered_tickets.aggregate(s=Sum('total_amount'))['s'] or Decimal('0')
    total_units = filtered_tickets.aggregate(s=Sum('quantity'))['s'] or 0

    # Barcha vaqt bo'yicha to'lovlar va qoldiqlar
    all_time_earned = Ticket.objects.filter(status=Ticket.Status.SCANNED).aggregate(s=Sum('total_amount'))['s'] or Decimal('0')
    all_time_paid = WorkerPayout.objects.aggregate(s=Sum('amount'))['s'] or Decimal('0')
    all_time_balance = all_time_earned - all_time_paid

    # 2. Ishlab chiqarish buyurtmalari (qoralama/bekor yangi zakazlardan tashqari)
    visible_orders = Order.objects.exclude(is_new_flow=True, status__in=[Order.Status.DRAFT, Order.Status.CANCELLED])
    orders_count = visible_orders.count()
    active_orders = visible_orders.filter(status=Order.Status.IN_PROGRESS).count()
    completed_orders = visible_orders.filter(status=Order.Status.COMPLETED).count()

    # 3. Foydalanuvchilar soni
    masters_count = User.objects.filter(role=User.Role.MASTER).count()
    admins_count = User.objects.filter(role=User.Role.ADMIN).count()
    workers_count = Worker.objects.filter(is_active=True).count()

    # 4. Masterlar faoliyati (bugungi) - Batch SQL agregatsiya
    masters = list(User.objects.filter(role=User.Role.MASTER))
    master_ticket_qs = Ticket.objects.filter(
        scanned_by__in=masters,
        scanned_at__date=today,
        status=Ticket.Status.SCANNED
    ).values('scanned_by_id').annotate(
        tickets_count=Count('id'),
        total_amount=Sum('total_amount')
    )
    master_map = {item['scanned_by_id']: item for item in master_ticket_qs}
    master_stats = []
    for m in masters:
        stat = master_map.get(m.id, {})
        master_stats.append({
            'master': m,
            'tickets_count': stat.get('tickets_count', 0),
            'total_amount': stat.get('total_amount') or Decimal('0'),
            'telegram_id': m.telegram_user_id or "Bog'lanmagan",
        })

    # 5. Sex ekranlari 1-10 bugungi yuklamasi - Batch SQL agregatsiya
    screen_ticket_qs = Ticket.objects.filter(
        screen_number__gte=1,
        screen_number__lte=10,
        scanned_at__date=today,
        status=Ticket.Status.SCANNED
    ).values('screen_number').annotate(
        workers_count=Count('worker_id', distinct=True),
        units_count=Sum('quantity'),
        total_amount=Sum('total_amount')
    )
    screen_map = {item['screen_number']: item for item in screen_ticket_qs}
    screen_stats = []
    for s_num in range(1, 11):
        stat = screen_map.get(s_num, {})
        screen_stats.append({
            'screen_number': s_num,
            'screen_code': get_patok_code(s_num),
            'patok_name': get_patok_name(s_num),
            'workers_count': stat.get('workers_count', 0),
            'units_count': stat.get('units_count', 0),
            'total_amount': stat.get('total_amount') or Decimal('0'),
        })

    # 6. Tikuvchilar Har Bir Model Normasi va KPI Samaradorligi
    points_expr = ExpressionWrapper(
        F('quantity') * Coalesce(F('article_operation__difficulty'), Value(1.0)),
        output_field=FloatField()
    )

    # OrderItem lardan har bir (order_id, article_id) ning o'ziga xos normasini olish
    order_item_norms = {
        (oi['order_id'], oi['article_id']): oi['norm']
        for oi in OrderItem.objects.values('order_id', 'article_id', 'norm')
    }

    # Biletlarni modellar bo'yicha guruhlash
    worker_model_qs = filtered_tickets.values(
        'worker_id',
        'box__order_id',
        'box__order__order_number',
        'article_operation__article_id',
        'article_operation__article__code',
        'article_operation__article__name',
        'article_operation__article__daily_norm',
        'article_operation__article__model_id',
        'article_operation__article__model__code',
        'article_operation__article__model__name',
        'article_operation__article__model__daily_norm',
    ).annotate(
        units=Sum('quantity'),
        earned_points=Sum(points_expr),
        earned_amount=Sum('total_amount'),
    )

    worker_models_dict = {}
    for item in worker_model_qs:
        w_id = item['worker_id']
        ord_id = item['box__order_id']
        art_id = item['article_operation__article_id']
        pmodel_id = item['article_operation__article__model_id']

        if pmodel_id:
            m_key = f"m_{pmodel_id}"
            m_code = item['article_operation__article__model__code'] or item['article_operation__article__code']
            m_name = item['article_operation__article__model__name'] or item['article_operation__article__name']
            norm = item['article_operation__article__model__daily_norm'] or item['article_operation__article__daily_norm'] or 1000
        else:
            m_key = f"art_{art_id}"
            m_code = item['article_operation__article__code']
            m_name = item['article_operation__article__name']
            norm = order_item_norms.get((ord_id, art_id)) or item['article_operation__article__daily_norm'] or 1000

        pts = round(item['earned_points'] or 0.0, 1)
        units = item['units'] or 0
        earned_money = item['earned_amount'] or Decimal('0.00')
        ord_num = item['box__order__order_number']

        if w_id not in worker_models_dict:
            worker_models_dict[w_id] = {}

        if m_key not in worker_models_dict[w_id]:
            worker_models_dict[w_id][m_key] = {
                'model_code': m_code,
                'model_name': m_name,
                'norm': norm,
                'units': 0,
                'points': 0.0,
                'earned_amount': Decimal('0.00'),
                'orders': set(),
            }

        worker_models_dict[w_id][m_key]['units'] += units
        worker_models_dict[w_id][m_key]['points'] += pts
        worker_models_dict[w_id][m_key]['earned_amount'] += earned_money
        if ord_num:
            worker_models_dict[w_id][m_key]['orders'].add(ord_num)

    worker_models_map = {}
    for w_id, m_dict in worker_models_dict.items():
        worker_models_map[w_id] = []
        for m_key, m_info in m_dict.items():
            norm = m_info['norm']
            pts = round(m_info['points'], 1)
            pct = round((pts / norm) * 100, 1) if norm > 0 else 0.0
            orders_str = ", ".join(sorted(m_info['orders']))

            worker_models_map[w_id].append({
                'order_number': orders_str,
                'model_code': m_info['model_code'],
                'model_name': m_info['model_name'],
                'units': m_info['units'],
                'points': pts,
                'norm': norm,
                'percentage': pct,
                'earned_amount': m_info['earned_amount'],
            })

    active_worker_ids = set(worker_models_dict.keys())
    all_workers = list(Worker.objects.filter(id__in=active_worker_ids, is_active=True).select_related('user').order_by('worker_id'))

    worker_kpi_list = []
    above_norm_count = 0
    below_norm_count = 0
    total_pct_sum = 0
    active_norm_workers_count = 0

    for w in all_workers:
        models_list = worker_models_map.get(w.id, [])

        if models_list:
            actual_units = sum(m['units'] for m in models_list)
            earned_points = round(sum(m['points'] for m in models_list), 1)
            earned_sum = sum((m['earned_amount'] for m in models_list), Decimal('0.00'))
            # Umumiy yig'indi foizi: har bir model bo'yicha foizlarning yig'indisi
            percentage = round(sum(m['percentage'] for m in models_list), 1)
        else:
            actual_units = 0
            earned_points = 0.0
            earned_sum = Decimal('0.00')
            percentage = 0.0

        diff_pct = round(percentage - 100.0, 1)

        if actual_units > 0 or earned_points > 0:
            active_norm_workers_count += 1
            total_pct_sum += percentage
            if percentage >= 100.0:
                above_norm_count += 1
            else:
                below_norm_count += 1

        worker_kpi_list.append({
            'worker': w,
            'actual_units': actual_units,
            'earned_points': earned_points,
            'earned_sum': earned_sum,
            'percentage': percentage,
            'diff_pct': diff_pct,
            'is_above': (percentage >= 100.0),
            'progress_width': min(100, int(percentage)),
            'models_list': models_list,
        })

    # Reyting: eng yuqori foiz va ball to'plaganlar bo'yicha saralash
    worker_kpi_list.sort(key=lambda x: (x['percentage'], x['earned_points']), reverse=True)
    avg_factory_kpi = round(total_pct_sum / active_norm_workers_count, 1) if active_norm_workers_count > 0 else 0.0

    # Tizim yuklamasini kamaytirish uchun faqat TOP 20 ta eng yaxshi tikuvchini ko'rsatish
    top_20_worker_kpi_list = worker_kpi_list[:20]

    return render(request, 'superadmin/dashboard.html', {
        'period': period,
        'today_str': today.strftime("%d.%m.%Y"),
        'total_earned': total_earned,
        'total_units': total_units,
        'all_time_earned': all_time_earned,
        'all_time_paid': all_time_paid,
        'all_time_balance': all_time_balance,
        'orders_count': orders_count,
        'active_orders': active_orders,
        'completed_orders': completed_orders,
        'masters_count': masters_count,
        'admins_count': admins_count,
        'workers_count': workers_count,
        'master_stats': master_stats,
        'screen_stats': screen_stats,
        'worker_kpi_list': top_20_worker_kpi_list,
        'above_norm_count': above_norm_count,
        'below_norm_count': below_norm_count,
        'active_norm_workers_count': active_norm_workers_count,
        'avg_factory_kpi': avg_factory_kpi,
    })


@payroll_admin_required
def superadmin_users(request):
    is_branch_admin = (request.user.role == User.Role.BRANCH_ADMIN and not request.user.is_superuser)
    user_branch = request.user.branch or User.Branch.UYCHI

    if request.method == 'POST':
        action = request.POST.get('action')

        if action == 'create_user':
            username = request.POST.get('username', '').strip() or None
            first_name = request.POST.get('first_name', '').strip()
            last_name = request.POST.get('last_name', '').strip()
            email = request.POST.get('email', '').strip()
            password = request.POST.get('password', '').strip()
            role = request.POST.get('role', User.Role.USER)
            if is_branch_admin:
                branch = user_branch
                if role in [User.Role.SUPER_ADMIN, User.Role.ADMIN, User.Role.BRANCH_ADMIN, User.Role.MANAGER,
                            User.Role.PACKING, User.Role.COUNTER, User.Role.PACKING_MASTER,
                            User.Role.METO, User.Role.TASNIF, User.Role.METO_SKLAD, User.Role.UYCHI_SKLAD,
                            User.Role.TMO]:
                    role = User.Role.USER
            else:
                branch = request.POST.get('branch', User.Branch.HQ)
                if branch not in User.Branch.values:
                    branch = User.Branch.HQ
            phone_number = request.POST.get('phone_number', '').strip()
            telegram_user_id = request.POST.get('telegram_user_id', '').strip() or None

            assigned_screen_val = request.POST.get('assigned_screen', '').strip()
            assigned_screen = int(assigned_screen_val) if assigned_screen_val and assigned_screen_val.isdigit() else None
            if role != User.Role.MASTER:
                assigned_screen = None

            if not first_name or not password:
                messages.error(request, "Ism va parol kiritilishi shart!")
            elif username and User.objects.filter(username=username).exists():
                messages.error(request, f"'{username}' nomli foydalanuvchi allaqachon mavjud!")
            else:
                user = User(
                    username=username,
                    first_name=first_name,
                    last_name=last_name,
                    email=email,
                    role=role,
                    branch=branch,
                    assigned_screen=assigned_screen,
                    phone_number=phone_number,
                    telegram_user_id=int(telegram_user_id) if telegram_user_id else None,
                    is_staff=(role in [User.Role.SUPER_ADMIN, User.Role.ADMIN]),
                    is_superuser=(role == User.Role.SUPER_ADMIN)
                )
                user.set_password(password)
                user.save()

                if role == User.Role.MASTER and assigned_screen:
                    from accounts.models import MasterPatokHistory
                    MasterPatokHistory.objects.create(
                        user=user,
                        screen_number=assigned_screen,
                        start_date=timezone.localdate(),
                        is_active=True
                    )

                # Agar Oddiy User sifatida yaratilsa, unga avtomatik Worker profili ham ochiladi
                if role == User.Role.USER and not hasattr(user, 'worker_profile'):
                    next_id = Worker.objects.count() + 1
                    worker_code = f"W-{next_id:03d}"
                    while Worker.objects.filter(worker_id=worker_code).exists():
                        next_id += 1
                        worker_code = f"W-{next_id:03d}"
                    Worker.objects.create(
                        user=user,
                        worker_id=worker_code,
                        first_name=first_name,
                        last_name=last_name,
                        phone_number=phone_number,
                        branch=branch,
                        is_active=True
                    )

                # Taxlovchi ham xodim: sanoqchi badge'ini topishi va taxlov puli yozilishi uchun Worker kerak
                if role == User.Role.PACKING:
                    ensure_worker_profile(user)

                messages.success(request, f"Foydalanuvchi {user.get_full_name() or user.username or 'Yangi foydalanuvchi'} (UID: {user.uid}, {user.get_role_display()}, {user.get_branch_display()}) muvaffaqiyatli yaratildi va QR kodi generatsiya qilindi!")

        elif action == 'update_user':
            user_id = request.POST.get('user_id')
            user = get_object_or_404(User, id=user_id)
            if is_branch_admin and user.branch != user_branch:
                messages.error(request, "Siz faqat o'z filialingizdagi foydalanuvchilarni tahrirlay olasiz!")
                return redirect('superadmin_users')

            user.first_name = request.POST.get('first_name', '').strip()
            user.last_name = request.POST.get('last_name', '').strip()
            user.email = request.POST.get('email', '').strip()
            user.phone_number = request.POST.get('phone_number', '').strip()

            if is_branch_admin:
                user.branch = user_branch
            else:
                new_branch = request.POST.get('branch')
                if new_branch in User.Branch.values:
                    user.branch = new_branch

            # Username o'zgartirish (faqat agar formda aniq mavjud va to'ldirilgan bo'lsa)
            if 'username' in request.POST and request.POST.get('username', '').strip():
                new_username = request.POST.get('username', '').strip()
                if new_username != user.username:
                    if User.objects.filter(username=new_username).exclude(id=user.id).exists():
                        messages.error(request, f"'{new_username}' logini allaqachon boshqa foydalanuvchi tomonidan band qilingan!")
                    else:
                        user.username = new_username

            if not user.username:
                user.username = f"user_{user.uid or generate_unique_user_uid()}"
            
            old_role = user.role
            new_role = request.POST.get('role', user.role)
            if is_branch_admin and new_role in [User.Role.SUPER_ADMIN, User.Role.ADMIN, User.Role.BRANCH_ADMIN, User.Role.MANAGER,
                                                User.Role.PACKING, User.Role.COUNTER, User.Role.PACKING_MASTER,
                                                User.Role.METO, User.Role.TASNIF, User.Role.METO_SKLAD, User.Role.UYCHI_SKLAD,
                                                User.Role.TMO]:
                new_role = user.role
            if user == request.user and new_role != User.Role.SUPER_ADMIN and not is_branch_admin:
                messages.warning(request, "O'zingizning Super Admin rolingizni tushira olmaysiz!")
            else:
                user.role = new_role
            
            tg_id = request.POST.get('telegram_user_id', '').strip()
            if tg_id:
                try:
                    parsed_tg = int(tg_id)
                    existing_tg = User.objects.filter(telegram_user_id=parsed_tg).exclude(id=user.id).first()
                    if existing_tg:
                        messages.warning(request, f"Telegram ID {parsed_tg} allaqachon '{existing_tg.username or existing_tg.get_full_name()}' foydalanuvchisiga biriktirilgan, shuning uchun Telegram ID saqlanmadi.")
                    else:
                        user.telegram_user_id = parsed_tg
                except ValueError:
                    messages.warning(request, "Telegram ID faqat sonlardan iborat bo'lishi kerak.")
            else:
                user.telegram_user_id = None

            assigned_screen_val = request.POST.get('assigned_screen', '').strip()
            new_assigned_screen = int(assigned_screen_val) if assigned_screen_val and assigned_screen_val.isdigit() else None
            old_assigned_screen = user.assigned_screen

            if new_role == User.Role.MASTER:
                user.assigned_screen = new_assigned_screen
                if old_role != User.Role.MASTER or old_assigned_screen != new_assigned_screen:
                    from accounts.models import MasterPatokHistory
                    today = timezone.localdate()
                    MasterPatokHistory.objects.filter(user=user, is_active=True).update(is_active=False, end_date=today)
                    if new_assigned_screen:
                        MasterPatokHistory.objects.create(
                            user=user,
                            screen_number=new_assigned_screen,
                            start_date=today,
                            is_active=True
                        )
            else:
                if old_role == User.Role.MASTER and user.assigned_screen:
                    from accounts.models import MasterPatokHistory
                    today = timezone.localdate()
                    MasterPatokHistory.objects.filter(user=user, is_active=True).update(is_active=False, end_date=today)
                user.assigned_screen = None

            new_password = request.POST.get('new_password', '').strip()
            if new_password:
                user.set_password(new_password)

            user.is_staff = (user.role in [User.Role.SUPER_ADMIN, User.Role.ADMIN])
            user.is_superuser = (user.role == User.Role.SUPER_ADMIN)
            user.save()

            # Agar Worker profili bog'langan bo'lsa, ismi, familiyasi, telefoni va filialini ham sinxronlashtirish
            worker = getattr(user, 'worker_profile', None) or Worker.objects.filter(user=user).first()
            if worker:
                worker.first_name = user.first_name
                worker.last_name = user.last_name
                worker.phone_number = user.phone_number
                worker.branch = user.branch
                worker.save(update_fields=['first_name', 'last_name', 'phone_number', 'branch'])
            elif user.role == User.Role.PACKING:
                ensure_worker_profile(user)
            elif user.role == User.Role.USER:
                # Agar user_id bog'lanmagan worker bo'lsa, uni bog'lashga harakat qilamiz
                w_code = (user.username or '').replace('worker_', '').replace('_', '-').upper() if user.username else None
                unlinked_worker = None
                if w_code:
                    unlinked_worker = Worker.objects.filter(user__isnull=True, worker_id__iexact=w_code).first()
                if not unlinked_worker and user.phone_number:
                    unlinked_worker = Worker.objects.filter(user__isnull=True, phone_number=user.phone_number).first()
                if unlinked_worker:
                    unlinked_worker.user = user
                    unlinked_worker.first_name = user.first_name
                    unlinked_worker.last_name = user.last_name
                    unlinked_worker.phone_number = user.phone_number
                    unlinked_worker.branch = user.branch
                    unlinked_worker.save(update_fields=['user', 'first_name', 'last_name', 'phone_number', 'branch'])
                else:
                    next_id = Worker.objects.count() + 1
                    worker_code = f"W-{next_id:03d}"
                    while Worker.objects.filter(worker_id=worker_code).exists():
                        next_id += 1
                        worker_code = f"W-{next_id:03d}"
                    Worker.objects.create(
                        user=user,
                        worker_id=worker_code,
                        first_name=user.first_name,
                        last_name=user.last_name,
                        phone_number=user.phone_number,
                        branch=user.branch,
                        is_active=True
                    )

            messages.success(request, f"{user.get_full_name() or user.username or 'Foydalanuvchi'} ma'lumotlari muvaffaqiyatli yangilandi.")

        elif action == 'change_role':
            user_id = request.POST.get('user_id')
            new_role = request.POST.get('role', '').strip()
            user = get_object_or_404(User, id=user_id)
            if is_branch_admin and user.branch != user_branch:
                messages.error(request, "Siz faqat o'z filialingizdagi foydalanuvchilar rolini o'zgartira olasiz!")
                return redirect('superadmin_users')
            if is_branch_admin and new_role in [User.Role.SUPER_ADMIN, User.Role.ADMIN, User.Role.BRANCH_ADMIN, User.Role.MANAGER,
                                                User.Role.PACKING, User.Role.COUNTER, User.Role.PACKING_MASTER,
                                                User.Role.METO, User.Role.TASNIF, User.Role.METO_SKLAD, User.Role.UYCHI_SKLAD,
                                                User.Role.TMO]:
                messages.error(request, "Filial admini ushbu rolni biriktira olmaydi!")
                return redirect('superadmin_users')
            if user == request.user and new_role != User.Role.SUPER_ADMIN and not is_branch_admin:
                messages.error(request, "Xatolik: O'zingizning Super Admin rolingizni o'zgartira olmaysiz!")
            elif new_role not in User.Role.values:
                messages.error(request, "Noto'g'ri rol tanlandi!")
            else:
                old_role = user.role
                user.role = new_role
                user.is_staff = (new_role in [User.Role.SUPER_ADMIN, User.Role.ADMIN])
                user.is_superuser = (new_role == User.Role.SUPER_ADMIN)
                update_fields = ['role', 'is_staff', 'is_superuser']

                if old_role == User.Role.MASTER and new_role != User.Role.MASTER:
                    from accounts.models import MasterPatokHistory
                    MasterPatokHistory.objects.filter(user=user, is_active=True).update(is_active=False, end_date=timezone.localdate())
                    user.assigned_screen = None
                    update_fields.append('assigned_screen')

                user.save(update_fields=update_fields)

                # Agar Oddiy User qilib o'zgartirilsa va Worker profili bo'lmasa, ochiladi yoki faollashtiriladi
                if new_role == User.Role.USER:
                    worker = Worker.objects.filter(user=user).first()
                    if worker:
                        if not worker.is_active:
                            worker.is_active = True
                            worker.save(update_fields=['is_active'])
                    else:
                        unlinked_worker = Worker.objects.filter(
                            user__isnull=True,
                            first_name__iexact=user.first_name,
                            last_name__iexact=user.last_name
                        ).first()
                        if unlinked_worker:
                            unlinked_worker.user = user
                            unlinked_worker.is_active = True
                            unlinked_worker.phone_number = user.phone_number
                            unlinked_worker.branch = user.branch
                            unlinked_worker.save(update_fields=['user', 'first_name', 'last_name', 'phone_number', 'branch', 'is_active'])
                        else:
                            next_id = Worker.objects.count() + 1
                            worker_code = f"W-{next_id:03d}"
                            while Worker.objects.filter(worker_id=worker_code).exists():
                                next_id += 1
                                worker_code = f"W-{next_id:03d}"
                            Worker.objects.create(
                                user=user,
                                worker_id=worker_code,
                                first_name=user.first_name,
                                last_name=user.last_name,
                                phone_number=user.phone_number,
                                branch=user.branch,
                                is_active=True
                            )

                if new_role == User.Role.PACKING:
                    ensure_worker_profile(user)

                messages.success(request, f"'{user.get_full_name() or user.username or 'Foydalanuvchi'}' foydalanuvchisi roli '{user.get_role_display()}' ga o'zgartirildi.")

        elif action == 'delete_user':
            user_id = request.POST.get('user_id')
            target_user = get_object_or_404(User, id=user_id)
            if is_branch_admin and target_user.branch != user_branch:
                messages.error(request, "Siz faqat o'z filialingizdagi foydalanuvchilarni o'chira olasiz!")
                return redirect('superadmin_users')
            if is_branch_admin and target_user.role in [User.Role.SUPER_ADMIN, User.Role.ADMIN, User.Role.BRANCH_ADMIN]:
                messages.error(request, "Siz admin hisoblarini o'chira olmaysiz!")
                return redirect('superadmin_users')
            if target_user == request.user:
                messages.error(request, "Xatolik: O'zingizning profilingizni o'chira olmaysiz!")
            elif target_user.role == User.Role.SUPER_ADMIN and User.objects.filter(role=User.Role.SUPER_ADMIN).count() <= 1:
                messages.error(request, "Xatolik: Tizimdagi yagona Super Adminni o'chirib bo'lmaydi!")
            else:
                deleted_name = target_user.get_full_name() or target_user.username or "Foydalanuvchi"
                target_user.delete()
                messages.success(request, f"Foydalanuvchi '{deleted_name}' tizimdan butunlay o'chirildi.")

        elif action == 'toggle_active':
            user_id = request.POST.get('user_id')
            user = get_object_or_404(User, id=user_id)
            if is_branch_admin and user.branch != user_branch:
                messages.error(request, "Siz faqat o'z filialingizdagi foydalanuvchilar hisobini o'zgartira olasiz!")
                return redirect('superadmin_users')
            if user == request.user:
                messages.error(request, "O'zingizning hisobingizni bloklay olmaysiz!")
            else:
                user.is_active = not user.is_active
                user.save(update_fields=['is_active'])
                status_text = 'Faollashtirildi' if user.is_active else 'Bloklandi'
                messages.success(request, f"{user.get_full_name() or user.username or 'Foydalanuvchi'} hisobi {status_text}.")

        elif action == 'toggle_badge_printed':
            user_id = request.POST.get('user_id')
            target_user = get_object_or_404(User, id=user_id)
            if is_branch_admin and target_user.branch != user_branch:
                if request.headers.get('x-requested-with') == 'XMLHttpRequest' or request.GET.get('format') == 'json':
                    return JsonResponse({'status': 'error', 'message': "Ruxsat yo'q"}, status=403)
                messages.error(request, "Ruxsat yo'q!")
                return redirect('superadmin_users')
            target_user.is_badge_printed = not target_user.is_badge_printed
            target_user.save(update_fields=['is_badge_printed'])
            if request.headers.get('x-requested-with') == 'XMLHttpRequest' or request.GET.get('format') == 'json':
                return JsonResponse({
                    'status': 'ok',
                    'user_id': target_user.id,
                    'is_badge_printed': target_user.is_badge_printed,
                    'badge_status_text': 'Berilgan' if target_user.is_badge_printed else 'Berilmagan'
                })
            messages.success(request, f"{target_user.get_full_name() or target_user.username} uchun birka holati '{'Berilgan' if target_user.is_badge_printed else 'Berilmagan'}' deb belgilandi.")
            return redirect(request.META.get('HTTP_REFERER') or 'superadmin_users')

        elif action == 'bulk_mark_badge_printed':
            user_ids_raw = request.POST.get('user_ids', '')
            val = request.POST.get('value', 'true').lower() == 'true'
            ids = [int(i.strip()) for i in user_ids_raw.split(',') if i.strip().isdigit()]
            if ids:
                qs = User.objects.filter(id__in=ids)
                if is_branch_admin:
                    qs = qs.filter(branch=user_branch)
                updated_cnt = qs.update(is_badge_printed=val)
                state_lbl = "Berilgan" if val else "Berilmagan"
                messages.success(request, f"{updated_cnt} ta xodimning birkasi '{state_lbl}' deb belgilandi.")
            return redirect(request.META.get('HTTP_REFERER') or 'superadmin_users')

        elif action == 'generate_patok_users':
            if is_branch_admin:
                messages.error(request, "Filial admini ushbu amalni bajara olmaydi!")
                return redirect('superadmin_users')
            try:
                count = max(1, min(100, int(request.POST.get('count', 40))))
            except (ValueError, TypeError):
                count = 40
            reset_passwords = request.POST.get('reset_passwords') == '1'
            created_c = 0
            updated_c = 0
            for i in range(1, count + 1):
                username = f"patok{i}"
                default_password = f"patok{i}"
                user, created = User.objects.get_or_create(
                    username=username,
                    defaults={
                        'first_name': f"Patok {i}",
                        'last_name': "Kontrolchi",
                        'role': User.Role.CONTROL,
                        'is_active': True,
                        'is_staff': False,
                        'is_superuser': False,
                    }
                )
                if created:
                    user.set_password(default_password)
                    user.save()
                    created_c += 1
                else:
                    changed = False
                    if user.role != User.Role.CONTROL:
                        user.role = User.Role.CONTROL
                        changed = True
                    if reset_passwords:
                        user.set_password(default_password)
                        changed = True
                    if not user.is_active:
                        user.is_active = True
                        changed = True
                    if changed:
                        user.save()
                        updated_c += 1
            messages.success(
                request,
                f"1 dan {count} gacha bo'lgan Patok kontrolchi akkauntlari tayyor! "
                f"({created_c} ta yangi yaratildi, {updated_c} ta mavjudi yangilandi). "
                f"Login: patok1...patok{count}, Parol: patok1...patok{count}"
            )
            return redirect(reverse('superadmin_users') + '?role=CONTROL')

        return redirect('superadmin_users')

    search_q = request.GET.get('q', '').strip()
    role_filter = request.GET.get('role', '').strip()
    badge_filter = request.GET.get('badge', '').strip()  # unprinted, printed, all

    users_qs = User.objects.all()
    if is_branch_admin:
        users_qs = users_qs.filter(branch=user_branch)

    if search_q:
        users_qs = users_qs.filter(
            Q(username__icontains=search_q) |
            Q(uid__icontains=search_q) |
            Q(first_name__icontains=search_q) |
            Q(last_name__icontains=search_q) |
            Q(phone_number__icontains=search_q) |
            Q(email__icontains=search_q)
        )
    if role_filter in User.Role.values:
        users_qs = users_qs.filter(role=role_filter)

    if badge_filter == 'unprinted':
        users_qs = users_qs.filter(is_badge_printed=False)
    elif badge_filter == 'printed':
        users_qs = users_qs.filter(is_badge_printed=True)

    users_qs = users_qs.order_by('-date_joined')
    total_filtered_count = users_qs.count()

    paginator = Paginator(users_qs, 20)
    page_number = request.GET.get('page', 1)
    try:
        users = paginator.page(page_number)
    except PageNotAnInteger:
        users = paginator.page(1)
    except EmptyPage:
        users = paginator.page(paginator.num_pages)

    # Desktop pagination: ixcham va qulay sahifalar ro'yxati (elided)
    page_range = paginator.get_elided_page_range(users.number, on_each_side=2, on_ends=1)

    # Hisoblagichlar
    base_counts_qs = User.objects.all()
    if is_branch_admin:
        base_counts_qs = base_counts_qs.filter(branch=user_branch)

    all_users_count = base_counts_qs.count()
    regular_users_count = base_counts_qs.filter(role=User.Role.USER).count()
    masters_count = base_counts_qs.filter(role=User.Role.MASTER).count()
    controllers_count = base_counts_qs.filter(role=User.Role.CONTROL).count()
    screens_count = base_counts_qs.filter(role=User.Role.SCREEN).count()
    plan_count = base_counts_qs.filter(role=User.Role.PLAN).count()
    technologists_count = base_counts_qs.filter(role=User.Role.TECHNOLOGIST).count()
    meto_count = base_counts_qs.filter(role=User.Role.METO).count()
    tasnif_count = base_counts_qs.filter(role=User.Role.TASNIF).count()
    admins_count = base_counts_qs.filter(role=User.Role.ADMIN).count()
    superadmins_count = base_counts_qs.filter(role=User.Role.SUPER_ADMIN).count()
    unprinted_badges_count = base_counts_qs.filter(is_badge_printed=False).count()
    printed_badges_count = base_counts_qs.filter(is_badge_printed=True).count()

    return render(request, 'superadmin/users.html', {
        'users': users,
        'page_range': page_range,
        'total_filtered_count': total_filtered_count,
        'search_q': search_q,
        'role_filter': role_filter,
        'badge_filter': badge_filter,
        'all_users_count': all_users_count,
        'regular_users_count': regular_users_count,
        'masters_count': masters_count,
        'controllers_count': controllers_count,
        'screens_count': screens_count,
        'plan_count': plan_count,
        'technologists_count': technologists_count,
        'meto_count': meto_count,
        'tasnif_count': tasnif_count,
        'admins_count': admins_count,
        'superadmins_count': superadmins_count,
        'unprinted_badges_count': unprinted_badges_count,
        'printed_badges_count': printed_badges_count,
        'is_branch_admin': is_branch_admin,
        'user_branch': user_branch,
    })


@payroll_admin_required
def superadmin_user_badge(request, user_id):
    """
    Yagona foydalanuvchi uchun Universal Birka (ID Card / Beydjik) chop etish sahifasi.
    Ismi, familiyasi, 6 xonali unikal UID raqami va yuqori sifatli QR kod aks etadi.
    """
    is_branch_admin = (request.user.role == User.Role.BRANCH_ADMIN and not request.user.is_superuser)
    user_branch = request.user.branch or User.Branch.UYCHI

    user = get_object_or_404(User, id=user_id)
    if is_branch_admin and user.branch != user_branch:
        raise Http404("Foydalanuvchi topilmadi")
    
    # UID mavjudligini kafolatlash
    if not user.uid:
        user.uid = generate_unique_user_uid()
        user.save(update_fields=['uid'])

    # QR kod mavjudligini tekshirish
    needs_qr = False
    if not user.qr_code:
        needs_qr = True
    else:
        try:
            if not os.path.exists(user.qr_code.path):
                needs_qr = True
        except Exception:
            needs_qr = True

    if needs_qr:
        user.generate_qr_code()
        user.save(update_fields=['qr_code', 'uid'])

    return render(request, 'superadmin/user_badge_print.html', {
        'target_user': user,
    })


@payroll_admin_required
def superadmin_users_print_badges(request):
    """
    Barcha yoki filtrlangan foydalanuvchilarning Universal Birkalarini
    A4 qog'ozda (varaqqa 8 tadan) ommaviy chop etish sahifasi.
    """
    is_branch_admin = (request.user.role == User.Role.BRANCH_ADMIN and not request.user.is_superuser)
    user_branch = request.user.branch or User.Branch.UYCHI

    if request.method == 'POST':
        action = request.POST.get('action')
        is_ajax = (
            request.headers.get('x-requested-with') == 'XMLHttpRequest' or
            request.GET.get('format') == 'json'
        )

        if action in ['mark_printed', 'bulk_mark_badge_printed']:
            user_ids_raw = request.POST.get('user_ids', '')
            val = request.POST.get('value', 'true').lower() == 'true'
            ids = [int(i.strip()) for i in user_ids_raw.split(',') if i.strip().isdigit()]
            updated_cnt = 0
            if ids:
                qs = User.objects.filter(id__in=ids)
                if is_branch_admin:
                    qs = qs.filter(branch=user_branch)
                updated_cnt = qs.update(is_badge_printed=val)
                state_lbl = "Berilgan" if val else "Berilmagan"
                messages.success(request, f"Jami {updated_cnt} ta xodimning birkasi '{state_lbl}' deb belgilandi!")

            if is_ajax:
                return JsonResponse({
                    'status': 'ok',
                    'updated_count': updated_cnt,
                    'is_badge_printed': val,
                    'message': f"Jami {updated_cnt} ta xodimning birkasi 'Berilgan' deb belgilandi!" if val else f"{updated_cnt} ta xodim birkasi 'Berilmagan' holatiga qaytarildi."
                })
            return redirect(request.get_full_path())

        elif action == 'toggle_badge_printed':
            user_id = request.POST.get('user_id')
            target_user = get_object_or_404(User, id=user_id)
            if is_branch_admin and target_user.branch != user_branch:
                if is_ajax:
                    return JsonResponse({'status': 'error', 'message': "Ruxsat yo'q"}, status=403)
                messages.error(request, "Ruxsat yo'q!")
                return redirect(request.get_full_path())

            target_user.is_badge_printed = not target_user.is_badge_printed
            target_user.save(update_fields=['is_badge_printed'])

            if is_ajax:
                return JsonResponse({
                    'status': 'ok',
                    'user_id': target_user.id,
                    'is_badge_printed': target_user.is_badge_printed,
                    'badge_status_text': 'Berilgan' if target_user.is_badge_printed else 'Berilmagan',
                    'message': f"{target_user.get_full_name() or target_user.username} uchun birka holati '{'Berilgan' if target_user.is_badge_printed else 'Berilmagan'}' deb belgilandi."
                })
            messages.success(request, f"{target_user.get_full_name() or target_user.username} uchun birka holati '{'Berilgan' if target_user.is_badge_printed else 'Berilmagan'}' deb belgilandi.")
            return redirect(request.get_full_path())

    search_q = request.GET.get('q', '').strip()
    role_filter = request.GET.get('role', '').strip()
    ids_param = request.GET.get('ids', '').strip()
    batch = request.GET.get('batch', '').strip()
    badge_status_param = request.GET.get('badge_status')
    if badge_status_param is not None:
        badge_status = badge_status_param.strip()
    else:
        # Agar parametr berilmagan bo'lsa: chop etilmaganlar bo'lsa 'unprinted', bo'lmasa 'all'
        chk_qs = User.objects.filter(is_badge_printed=False)
        if is_branch_admin:
            chk_qs = chk_qs.filter(branch=user_branch)
        has_unprinted = chk_qs.exists()
        badge_status = 'unprinted' if has_unprinted else 'all'

    users_qs = User.objects.all()
    if is_branch_admin:
        users_qs = users_qs.filter(branch=user_branch)

    if batch == 'new':
        # Faqat yangi qo'shilgan 20 ta ishchi (id >= 9)
        users_qs = users_qs.filter(id__gte=9, role=User.Role.USER)

    if badge_status == 'unprinted':
        users_qs = users_qs.filter(is_badge_printed=False)
    elif badge_status == 'printed':
        users_qs = users_qs.filter(is_badge_printed=True)

    if ids_param:
        try:
            ids_list = [int(i.strip()) for i in ids_param.split(',') if i.strip().isdigit()]
            if ids_list:
                users_qs = users_qs.filter(id__in=ids_list)
        except Exception:
            pass

    if search_q:
        users_qs = users_qs.filter(
            Q(username__icontains=search_q) |
            Q(uid__icontains=search_q) |
            Q(first_name__icontains=search_q) |
            Q(last_name__icontains=search_q) |
            Q(phone_number__icontains=search_q)
        )
    valid_roles = [choice[0] for choice in User.Role.choices]
    if role_filter in valid_roles:
        users_qs = users_qs.filter(role=role_filter)

    users_list = list(users_qs.order_by('role', 'worker_profile__worker_id', 'id'))

    # Barcha foydalanuvchilarning UID va QR kodlarini tekshirish / to'ldirish
    for u in users_list:
        needs_save = False
        if not u.uid:
            u.uid = generate_unique_user_uid()
            needs_save = True
        if not u.qr_code:
            u.generate_qr_code()
            needs_save = True
        else:
            try:
                if not os.path.exists(u.qr_code.path):
                    u.generate_qr_code()
                    needs_save = True
            except Exception:
                u.generate_qr_code()
                needs_save = True
        if needs_save:
            u.save(update_fields=['uid', 'qr_code'])

    # A4 varaqlariga 8 tadan joylashtirish (2 ustun x 4 qator)
    CARDS_PER_A4 = 8
    pages_list = [users_list[i:i + CARDS_PER_A4] for i in range(0, len(users_list), CARDS_PER_A4)]

    base_counts_qs = User.objects.all()
    if is_branch_admin:
        base_counts_qs = base_counts_qs.filter(branch=user_branch)
    if role_filter in valid_roles:
        base_counts_qs = base_counts_qs.filter(role=role_filter)
    unprinted_badges_count = base_counts_qs.filter(is_badge_printed=False).count()
    printed_badges_count = base_counts_qs.filter(is_badge_printed=True).count()
    total_all_badges_count = base_counts_qs.count()

    return render(request, 'superadmin/users_badges_batch_print.html', {
        'badge_users': users_list,
        'pages_list': pages_list,
        'search_q': search_q,
        'role_filter': role_filter,
        'badge_status': badge_status,
        'batch': batch,
        'total_badges': len(users_list),
        'total_pages': len(pages_list),
        'unprinted_badges_count': unprinted_badges_count,
        'printed_badges_count': printed_badges_count,
        'total_all_badges_count': total_all_badges_count,
        'user_ids_str': ','.join(str(u.id) for u in users_list),
        'is_branch_admin': is_branch_admin,
        'user_branch': user_branch,
    })


@superadmin_required
def superadmin_users_download_badges_pdf(request):
    """Filtrlangan foydalanuvchilar (masalan Masterlar, Kontrolchilar yoki Ishchilar) uchun dinamik A4 PDF generatsiya qilish"""
    import io
    from django.http import FileResponse
    from PIL import Image, ImageDraw, ImageFont

    search_q = request.GET.get('q', '').strip()
    role_filter = request.GET.get('role', '').strip()
    badge_status = request.GET.get('badge_status', 'all').strip()
    ids_param = request.GET.get('ids', '').strip()

    is_branch_admin = getattr(request.user, 'role', '') == User.Role.BRANCH_ADMIN
    user_branch = getattr(request.user, 'branch', '')

    users_qs = User.objects.select_related('worker_profile').all()
    if is_branch_admin:
        users_qs = users_qs.filter(branch=user_branch)

    if ids_param:
        try:
            ids_list = [int(i.strip()) for i in ids_param.split(',') if i.strip().isdigit()]
            if ids_list:
                users_qs = users_qs.filter(id__in=ids_list)
        except Exception:
            pass
    else:
        if badge_status == 'unprinted':
            users_qs = users_qs.filter(is_badge_printed=False)
        elif badge_status == 'printed':
            users_qs = users_qs.filter(is_badge_printed=True)

        if search_q:
            users_qs = users_qs.filter(
                Q(username__icontains=search_q) |
                Q(uid__icontains=search_q) |
                Q(first_name__icontains=search_q) |
                Q(last_name__icontains=search_q) |
                Q(phone_number__icontains=search_q)
            )
        valid_roles = [choice[0] for choice in User.Role.choices]
        if role_filter in valid_roles:
            users_qs = users_qs.filter(role=role_filter)

    users_list = list(users_qs.order_by('role', 'worker_profile__worker_id', 'id'))

    for u in users_list:
        needs_save = False
        if not u.uid:
            u.uid = generate_unique_user_uid()
            needs_save = True
        if not u.qr_code:
            u.generate_qr_code()
            needs_save = True
        else:
            try:
                if not os.path.exists(u.qr_code.path):
                    u.generate_qr_code()
                    needs_save = True
            except Exception:
                u.generate_qr_code()
                needs_save = True
        if needs_save:
            u.save(update_fields=['uid', 'qr_code'])

    DPI = 300
    PAGE_W, PAGE_H = 2480, 3508
    COLS, ROWS = 2, 4
    CARDS_PER_PAGE = COLS * ROWS
    CARD_W, CARD_H = 1080, 740
    GAP_X, GAP_Y = 100, 70
    MARGIN_X = (PAGE_W - (COLS * CARD_W + (COLS - 1) * GAP_X)) // 2
    MARGIN_Y = (PAGE_H - (ROWS * CARD_H + (ROWS - 1) * GAP_Y)) // 2

    font_paths_bold = [
        '/System/Library/Fonts/Supplemental/Arial Bold.ttf',
        '/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf',
    ]
    font_paths_reg = [
        '/System/Library/Fonts/Supplemental/Arial.ttf',
        '/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf',
    ]
    bold_fp = next((p for p in font_paths_bold if os.path.exists(p)), None)
    reg_fp = next((p for p in font_paths_reg if os.path.exists(p)), None)

    try:
        if bold_fp and reg_fp:
            font_bold_title = ImageFont.truetype(bold_fp, 34)
            font_bold_name_large = ImageFont.truetype(bold_fp, 44)
            font_small = ImageFont.truetype(reg_fp, 24)
            font_uid = ImageFont.truetype(bold_fp, 44)
            font_badge = ImageFont.truetype(bold_fp, 24)
        else:
            raise FileNotFoundError()
    except Exception:
        font_bold_title = font_bold_name_large = font_small = font_uid = font_badge = ImageFont.load_default()

    role_labels = {
        User.Role.SUPER_ADMIN: 'SUPER ADMIN',
        User.Role.ADMIN: 'ADMIN',
        User.Role.BRANCH_ADMIN: 'FILIAL ADMIN',
        User.Role.MANAGER: 'MENEJER',
        User.Role.TECHNOLOGIST: 'KATTA TEXNOLOG',
        User.Role.MASTER: 'PATOK MASTERI',
        User.Role.CONTROL: 'PATOK KONTROL',
        User.Role.CUTTER: 'KESIMCHI',
        User.Role.METO: 'METO MASTERI',
        User.Role.TASNIF: 'TASNIF MASTERI',
        User.Role.METO_SKLAD: 'TAYYORLOV SKLAD',
        User.Role.UYCHI_SKLAD: 'UYCHI SKLAD',
        User.Role.TMO: 'TAYYOR MATO OMBORI',
        User.Role.STICKER: 'STIKERCHI',
        User.Role.PLAN: 'NORMA / PLAN',
        User.Role.SCREEN: 'PATOK EKRAN',
        User.Role.PACKING: 'TAXLOVCHI',
        User.Role.USER: 'TIKUVCHI / XODIM',
    }

    pages = []
    chunks = [users_list[i:i + CARDS_PER_PAGE] for i in range(0, len(users_list), CARDS_PER_PAGE)]
    for page_idx, chunk in enumerate(chunks, 1):
        img = Image.new('RGB', (PAGE_W, PAGE_H), color=(255, 255, 255))
        draw = ImageDraw.Draw(img)
        header_text = f"TERRY JAR — XODIMLAR VA MASTERLAR BIRKALARI (A4 Varaq {page_idx}/{len(chunks)})"
        draw.text((MARGIN_X, MARGIN_Y - 55), header_text, fill=(120, 130, 140), font=font_small)

        for idx, u in enumerate(chunk):
            col = idx % COLS
            row = idx // COLS
            x = MARGIN_X + col * (CARD_W + GAP_X)
            y = MARGIN_Y + row * (CARD_H + GAP_Y)

            card_padding = 18
            cx, cy = x + card_padding, y + card_padding
            cw, ch = CARD_W - card_padding * 2, CARD_H - card_padding * 2
            draw.rounded_rectangle([cx, cy, cx + cw, cy + ch], radius=24, fill=(255, 255, 255), outline=(15, 23, 42), width=5)

            header_y = cy + 45
            draw.text((cx + 30, header_y), "TERRY JAR FABRIKASI", fill=(15, 23, 42), font=font_bold_title)
            branch_label = "UYCHI FILIALI" if u.branch == User.Branch.UYCHI else "BOSH BINO (KOSONSOY)"
            draw.text((cx + 30, header_y + 40), branch_label, fill=(100, 116, 139), font=font_small)

            role_text = role_labels.get(u.role, "XODIM")
            role_w, role_h = 280, 44
            rx = cx + cw - role_w - 25
            draw.rounded_rectangle([rx, header_y + 4, rx + role_w, header_y + 4 + role_h], radius=10, fill=(224, 242, 254), outline=(14, 165, 233), width=2)
            draw.text((rx + 20, header_y + 10), role_text, fill=(12, 74, 110), font=font_badge)

            draw.line([(cx + 25, cy + 140), (cx + cw - 25, cy + 140)], fill=(226, 232, 240), width=3)

            qr_img = None
            try:
                if u.qr_code and os.path.exists(u.qr_code.path):
                    qr_img = Image.open(u.qr_code.path)
            except Exception:
                qr_img = None

            qr_box_size = 310
            qr_x = cx + cw - qr_box_size - 30
            qr_y = cy + 170
            draw.rounded_rectangle([qr_x, qr_y, qr_x + qr_box_size, qr_y + qr_box_size], radius=16, fill=(255, 255, 255), outline=(15, 23, 42), width=4)
            if qr_img:
                qr_resized = qr_img.resize((qr_box_size - 24, qr_box_size - 24), Image.Resampling.LANCZOS)
                img.paste(qr_resized, (qr_x + 12, qr_y + 12))

            info_x, info_y = cx + 30, cy + 170
            wid_str = u.worker_profile.worker_id if getattr(u, 'worker_profile', None) else f"@{u.username}"
            draw.rounded_rectangle([info_x, info_y, info_x + 260, info_y + 44], radius=8, fill=(241, 245, 249), outline=(203, 213, 225), width=2)
            draw.text((info_x + 16, info_y + 8), wid_str[:18], fill=(30, 41, 59), font=font_badge)

            name_y = info_y + 60
            last_str = (u.last_name or '').upper()[:16]
            first_str = (u.first_name or u.username or '').upper()[:16]
            draw.text((info_x, name_y), last_str, fill=(15, 23, 42), font=font_bold_name_large)
            draw.text((info_x, name_y + 55), first_str, fill=(15, 23, 42), font=font_bold_name_large)

            uid_str = u.uid or "000000"
            uid_box_y = name_y + 130
            draw.rounded_rectangle([info_x, uid_box_y, info_x + 410, uid_box_y + 75], radius=14, fill=(15, 23, 42), outline=(15, 23, 42), width=2)
            draw.text((info_x + 25, uid_box_y + 14), f"UID: {uid_str}", fill=(251, 191, 36), font=font_uid)

            foot_y = cy + ch - 50
            draw.line([(cx + 25, foot_y), (cx + cw - 25, foot_y)], fill=(226, 232, 240), width=2)
            draw.text((cx + 30, foot_y + 12), "Skanerlash va avtorizatsiya uchun", fill=(148, 163, 184), font=font_small)
            draw.text((cx + cw - 260, foot_y + 12), f"USER:{uid_str}", fill=(15, 23, 42), font=font_small)

        pages.append(img)

    if not pages:
        pages.append(Image.new("RGB", (PAGE_W, PAGE_H), "white"))

    buf = io.BytesIO()
    pages[0].save(buf, format='PDF', save_all=True, append_images=pages[1:], resolution=DPI)
    buf.seek(0)
    filename_suffix = role_filter.lower() if role_filter else "barchasi"
    return FileResponse(buf, as_attachment=True, filename=f"A4_BIRKALAR_{filename_suffix}.pdf")



MONTHS_LIST = [
    (1, 'Yanvar'), (2, 'Fevral'), (3, 'Mart'), (4, 'Aprel'),
    (5, 'May'), (6, 'Iyun'), (7, 'Iyul'), (8, 'Avgust'),
    (9, 'Sentyabr'), (10, 'Oktyabr'), (11, 'Noyabr'), (12, 'Dekabr')
]
PAYROLL_PAGE_SIZE = 100   # oylik tabelida bir sahifadagi xodimlar soni


@payroll_admin_required
def superadmin_payroll(request):
    today = timezone.localdate()
    try:
        selected_year = int(request.GET.get('year', today.year))
    except (ValueError, TypeError):
        selected_year = today.year
    try:
        selected_month = int(request.GET.get('month', today.month))
    except (ValueError, TypeError):
        selected_month = today.month

    # O'tgan oylarni muzlatish va 7 kunlik taymerlar endi sahifa ochilganda emas, scheduler'da har soatda bo'lib-bo'lib
    # bajariladi (2026-11-11: sahifa ichidagi katta muzlatish butun saytni 504 qilgan)
    from accounts.freeze_services import get_month_freeze_stats, get_monthly_closing_status
    closing_info = get_monthly_closing_status(selected_year, selected_month)
    freeze_stats = get_month_freeze_stats(selected_year, selected_month)
    is_current_month = (selected_year == today.year and selected_month == today.month)

    # Yillar ro'yxati (oxirgi 2 yil va kelgusi 1 yil)
    years_list = list(range(today.year - 2, today.year + 2))

    search_q = request.GET.get('q', '').strip()
    workers = Worker.objects.all().select_related('user').order_by('worker_id')

    # Filial (Branch) filtri: Filial admini faqat o'z filialini ko'radi, Superadmin barchasini
    if request.user.role == User.Role.BRANCH_ADMIN:
        user_branch = request.user.branch or User.Branch.UYCHI
        workers = workers.filter(branch=user_branch)
        selected_branch = user_branch
        is_branch_admin = True
    else:
        is_branch_admin = False
        branch_filter = request.GET.get('branch', 'ALL').strip().upper()
        if branch_filter and branch_filter in User.Branch.values:
            workers = workers.filter(branch=branch_filter)
            selected_branch = branch_filter
        else:
            selected_branch = 'ALL'

    if search_q:
        # Har bir so'z ID, ism, familiya, UID yoki telefondan biriga mos kelishi kerak: "Malika Karimova", "Karimova Mal"
        for word in search_q.split():
            workers = workers.filter(
                Q(worker_id__icontains=word) |
                Q(first_name__icontains=word) |
                Q(last_name__icontains=word) |
                Q(user__uid__icontains=word) |
                Q(phone_number__icontains=word)
            )

    worker_ids = list(workers.values_list('id', flat=True))

    payroll_data = []
    grand_gross_month = Decimal('0.00')
    grand_advances_month = Decimal('0.00')
    grand_salary_month = Decimal('0.00')
    grand_net_month = Decimal('0.00')
    grand_units_month = 0
    grand_lifetime_balance = Decimal('0.00')
    active_workers_count = 0

    # 1. Tanlangan oy uchun xodimlarning biletlarini bitta so'rovda agregatsiya qilish (faqat tanlangan filial)
    month_ticket_qs = Ticket.objects.filter(
        status=Ticket.Status.SCANNED,
        scanned_at__year=selected_year,
        scanned_at__month=selected_month,
        worker_id__in=worker_ids
    ).values('worker_id').annotate(
        units=Sum('quantity'),
        gross=Sum('total_amount'),
        days_worked=Count('scanned_at__date', distinct=True),
        total_tickets=Count('id'),
        total_boxes=Count('box_id', distinct=True),
    )
    month_ticket_map = {item['worker_id']: item for item in month_ticket_qs}

    # 1b. Taxlovchi puli (sanoqchi yuborgan ro'yxatlar): hisoblangan maoshga qo'shiladi, sariqda alohida ko'rsatiladi
    from accounts.freeze_services import month_bounds
    from production.taxlov_pay import taxlov_by_worker
    taxlov_month_map = taxlov_by_worker(*month_bounds(selected_year, selected_month), worker_ids=worker_ids)
    grand_taxlov_month = Decimal('0.00')

    # 2. Tanlangan oy uchun xodimlarning to'lovlarini bitta so'rovda agregatsiya qilish
    month_payout_qs = WorkerPayout.objects.filter(
        payout_date__year=selected_year,
        payout_date__month=selected_month,
        worker_id__in=worker_ids
    ).values('worker_id').annotate(
        advances=Sum('amount', filter=Q(payout_type=WorkerPayout.PayoutType.ADVANCE)),
        salaries=Sum('amount', filter=Q(payout_type=WorkerPayout.PayoutType.SALARY)),
        bonuses=Sum('amount', filter=Q(payout_type=WorkerPayout.PayoutType.BONUS)),
    )
    month_payout_map = {item['worker_id']: item for item in month_payout_qs}

    # 3. Barcha vaqt uchun doimiy balanslarni tezkor hisoblash
    lifetime_earnings_qs = Ticket.objects.filter(
        status=Ticket.Status.SCANNED,
        worker_id__in=worker_ids
    ).values('worker_id').annotate(total=Sum('total_amount'))
    lifetime_earned_map = {item['worker_id']: (item['total'] or Decimal('0.00')) for item in lifetime_earnings_qs}
    for worker_id, taxlov in taxlov_by_worker(worker_ids=worker_ids).items():
        lifetime_earned_map[worker_id] = lifetime_earned_map.get(worker_id, Decimal('0.00')) + taxlov['amount']

    lifetime_paid_qs = WorkerPayout.objects.filter(
        worker_id__in=worker_ids
    ).values('worker_id').annotate(total=Sum('amount'))
    lifetime_paid_map = {item['worker_id']: (item['total'] or Decimal('0.00')) for item in lifetime_paid_qs}

    for w in workers:
        t_stat = month_ticket_map.get(w.id, {})
        month_units = t_stat.get('units') or 0
        month_gross = t_stat.get('gross') or Decimal('0.00')
        days_worked = t_stat.get('days_worked') or 0
        taxlov = taxlov_month_map.get(w.id) or {'units': 0, 'amount': Decimal('0.00'), 'days': 0}
        month_gross += taxlov['amount']
        days_worked = max(days_worked, taxlov['days'])
        grand_taxlov_month += taxlov['amount']
        total_tickets = t_stat.get('total_tickets') or 0
        total_boxes = t_stat.get('total_boxes') or 0

        p_stat = month_payout_map.get(w.id, {})
        advances = p_stat.get('advances') or Decimal('0.00')
        salaries_paid = p_stat.get('salaries') or Decimal('0.00')
        bonuses_paid = p_stat.get('bonuses') or Decimal('0.00')

        # Ushbu oy uchun to'lanishi kerak sof summa (Netto)
        net_payable_month = month_gross - advances - salaries_paid

        # Umumiy doimiy balans
        lifetime_earned = lifetime_earned_map.get(w.id, Decimal('0.00'))
        lifetime_paid = lifetime_paid_map.get(w.id, Decimal('0.00'))
        lifetime_balance = lifetime_earned - lifetime_paid
        grand_lifetime_balance += lifetime_balance

        if days_worked > 0 or month_gross > 0:
            active_workers_count += 1

        grand_gross_month += month_gross
        grand_advances_month += advances
        grand_salary_month += salaries_paid
        grand_net_month += max(Decimal('0.00'), net_payable_month)
        grand_units_month += month_units

        # Holatni belgilash
        if month_gross == Decimal('0.00') and advances == Decimal('0.00') and salaries_paid == Decimal('0.00'):
            status_text = "Ishlamagan"
            status_badge = "slate"
        elif net_payable_month <= Decimal('0.00'):
            status_text = "To'liq to'langan"
            status_badge = "emerald"
        elif advances > Decimal('0.00') or salaries_paid > Decimal('0.00'):
            status_text = "Qisman to'langan (Avans)"
            status_badge = "amber"
        else:
            status_text = "To'lov kutilmoqda"
            status_badge = "cyan"

        payroll_data.append({
            'worker': w,
            'days_worked': days_worked,
            'month_units': month_units,
            'month_gross': month_gross,
            'advances': advances,
            'salaries_paid': salaries_paid,
            'bonuses_paid': bonuses_paid,
            'net_payable_month': net_payable_month,
            'lifetime_balance': lifetime_balance,
            'taxlov_amount': taxlov['amount'],
            'taxlov_units': taxlov['units'],
            'total_tickets': total_tickets,
            'total_boxes': total_boxes,
            'status_text': status_text,
            'status_badge': status_badge,
        })

    # Oylik to'lovlar jurnali
    recent_payouts = WorkerPayout.objects.filter(
        payout_date__year=selected_year,
        payout_date__month=selected_month
    ).select_related('worker', 'created_by').order_by('-payout_date', '-created_at')[:30]

    # Bugungi sana yopilganmi?
    today_is_closed = DailyWorkerClosing.objects.filter(date=today).exists()

    selected_month_name = dict(MONTHS_LIST).get(selected_month, '')

    # Sahifa yengil bo'lsin (2026-11-11: 998 xodim bitta sahifada 7,4 MB edi): bu oy ishi, to'lovi va umumiy balansi
    # bo'lmagan xodimlar standart holatda yashiriladi (qidiruvda va "Hammasini ko'rsatish"da chiqadi), 100 tadan sahifa
    show_all = request.GET.get('all') == '1'
    if search_q or show_all:
        visible_rows = payroll_data
    else:
        visible_rows = [
            row for row in payroll_data
            if row['month_units'] or row['month_gross'] or row['advances'] or row['salaries_paid']
            or row['bonuses_paid'] or row['lifetime_balance']
        ]
    page_obj = Paginator(visible_rows, PAYROLL_PAGE_SIZE).get_page(request.GET.get('page'))
    page_numbers = list(page_obj.paginator.get_elided_page_range(page_obj.number, on_each_side=2, on_ends=1))

    params = request.GET.copy()
    params.pop('page', None)
    page_query = params.urlencode()
    if show_all:
        params.pop('all', None)
    else:
        params['all'] = '1'
    toggle_all_query = params.urlencode()

    return render(request, 'superadmin/payroll.html', {
        'payroll_data': page_obj.object_list,
        'page_obj': page_obj,
        'page_numbers': page_numbers,
        'page_ellipsis': Paginator.ELLIPSIS,
        'page_query_prefix': f"{page_query}&" if page_query else '',
        'toggle_all_query': toggle_all_query,
        'show_all': show_all,
        'visible_count': len(visible_rows),
        'hidden_empty_count': len(payroll_data) - len(visible_rows),
        'row_offset': page_obj.start_index() - 1 if visible_rows else 0,
        'selected_year': selected_year,
        'selected_month': selected_month,
        'selected_month_name': selected_month_name,
        'closing_info': closing_info,
        'freeze_stats': freeze_stats,
        'years_list': years_list,
        'months_list': MONTHS_LIST,
        'grand_gross_month': grand_gross_month,
        'grand_taxlov_month': grand_taxlov_month,
        'grand_advances_month': grand_advances_month,
        'grand_salary_month': grand_salary_month,
        'grand_net_month': grand_net_month,
        'grand_units_month': grand_units_month,
        'grand_lifetime_balance': grand_lifetime_balance,
        'active_workers_count': active_workers_count,
        'recent_payouts': recent_payouts,
        'workers': workers,
        'today_str': today.strftime("%Y-%m-%d"),
        'today_is_closed': today_is_closed,
        'search_q': search_q,
        'selected_branch': selected_branch,
        'is_branch_admin': is_branch_admin,
        'is_current_month': is_current_month,
        'branches_list': User.Branch.choices,
    })


@payroll_admin_required
def superadmin_worker_daily_breakdown(request, worker_id):
    """
    Buxgalteriya uchun xodimning tanlangan oydagi har bir kunlik ishi va olgan avanslari tafsiloti (AJAX).
    """
    worker = get_object_or_404(Worker, id=worker_id)
    if request.user.role == User.Role.BRANCH_ADMIN and worker.branch != request.user.branch:
        return JsonResponse({'status': 'FORBIDDEN', 'message': "Ruxsat berilmagan!"}, status=403)

    today = timezone.localdate()
    try:
        year = int(request.GET.get('year', today.year))
        month = int(request.GET.get('month', today.month))
    except (ValueError, TypeError):
        year, month = today.year, today.month

    # Ushbu oyda skanerlangan biletlar
    tickets = worker.tickets.filter(
        status=Ticket.Status.SCANNED,
        scanned_at__year=year,
        scanned_at__month=month
    ).select_related(
        'article_operation__operation',
        'box'
    ).order_by('scanned_at')

    # Barcha ish kunlari
    current_tz = timezone.get_current_timezone()
    ticket_dates = set(t.scanned_at.astimezone(current_tz).date() for t in tickets)

    payouts = worker.payouts.filter(
        payout_date__year=year,
        payout_date__month=month
    )
    payout_dates = set(p.payout_date for p in payouts)
    # Taxlovchi puli kunlar bo'yicha (sanoqchi yuborgan kun) — kunlik ish haqiga qo'shiladi, sariqda alohida
    from accounts.freeze_services import month_bounds
    from production.taxlov_pay import taxlov_by_worker_day
    taxlov_days = {day: t for (_wid, day), t in taxlov_by_worker_day(*month_bounds(year, month), worker_ids=[worker.id]).items()}
    all_dates = sorted(list(ticket_dates | payout_dates | set(taxlov_days)))

    UZ_DAYS = {
        0: 'Dushanba',
        1: 'Seshanba',
        2: 'Chorshanba',
        3: 'Payshanba',
        4: 'Juma',
        5: 'Shanba',
        6: 'Yakshanba'
    }

    daily_rows = []
    total_units_sum = 0
    total_earned_sum = Decimal('0.00')
    total_advance_sum = Decimal('0.00')

    for d in all_dates:
        d_tickets = [t for t in tickets if t.scanned_at.astimezone(current_tz).date() == d]
        d_units = sum(t.quantity for t in d_tickets)
        d_taxlov = taxlov_days.get(d) or {'units': 0, 'amount': Decimal('0.00')}
        d_earned = sum(t.total_amount for t in d_tickets) + d_taxlov['amount']
        d_count = len(d_tickets)

        # Operatsiyalar xulosasi
        op_counts = {}
        for t in d_tickets:
            op_name = "Noma'lum"
            if t.article_operation and t.article_operation.operation:
                op_name = t.article_operation.operation.name
            op_counts[op_name] = op_counts.get(op_name, 0) + (t.quantity or 0)
        sorted_ops = sorted(op_counts.items(), key=lambda x: x[1], reverse=True)
        ops_summary = ", ".join(f"{name}: {qty} ta" for name, qty in sorted_ops)
        ops_list = [{'name': name, 'quantity': qty} for name, qty in sorted_ops]

        boxes_count = len(set(t.box_id for t in d_tickets if t.box_id))
        compact_stickers = compact_ticket_ids(d_tickets) if d_tickets else "—"
        ticket_ids = [t.stiker_id for t in d_tickets]

        d_payouts = [p for p in payouts if p.payout_date == d]
        d_advance = sum(p.amount for p in d_payouts if p.payout_type == WorkerPayout.PayoutType.ADVANCE)

        total_units_sum += d_units
        total_earned_sum += d_earned
        total_advance_sum += d_advance

        is_closed = DailyWorkerClosing.objects.filter(worker=worker, date=d).exists()

        daily_rows.append({
            'date_str': d.strftime("%d.%m.%Y"),
            'date_iso': d.strftime("%Y-%m-%d"),
            'day_name': UZ_DAYS.get(d.weekday(), ''),
            'units': d_units,
            'amount': float(d_earned),
            'amount_formatted': f"{int(d_earned):,} UZS".replace(",", " "),
            'ticket_count': d_count,
            'boxes_count': boxes_count,
            'operations_summary': ops_summary,
            'operations_list': ops_list,
            'compact_stickers': compact_stickers,
            'ticket_ids': ticket_ids,
            'advance_amount': float(d_advance),
            'advance_formatted': f"{int(d_advance):,} UZS".replace(",", " ") if d_advance > 0 else "—",
            'is_closed': is_closed,
            'taxlov_units': d_taxlov['units'],
            'taxlov_amount': float(d_taxlov['amount']),
            'taxlov_formatted': f"{int(d_taxlov['amount']):,} UZS".replace(",", " "),
        })

    net_sum = total_earned_sum - total_advance_sum

    return JsonResponse({
        'worker_id': worker.worker_id,
        'worker_pk': worker.id,
        'full_name': worker.full_name,
        'uid': worker.user.uid if worker.user else "—",
        'year': year,
        'month': month,
        'total_units': total_units_sum,
        'total_earned': float(total_earned_sum),
        'total_earned_formatted': f"{int(total_earned_sum):,} UZS".replace(",", " "),
        'total_advance': float(total_advance_sum),
        'total_advance_formatted': f"{int(total_advance_sum):,} UZS".replace(",", " "),
        'net_payable': float(net_sum),
        'net_payable_formatted': f"{int(net_sum):,} UZS".replace(",", " "),
        'days_count': len(all_dates),
        'rows': daily_rows
    })


@payroll_admin_required
def superadmin_close_daily_now(request):
    """
    Superadmin yoki Buxgalteriya panelidan turib kunlik hisobotni qo'lda yopish va balansga muhrlash.
    """
    if request.method == 'POST':
        date_str = request.POST.get('date')
        if date_str:
            try:
                target_date = datetime.datetime.strptime(date_str, "%Y-%m-%d").date()
            except ValueError:
                target_date = timezone.localdate()
        else:
            target_date = timezone.localdate()

        from accounts.management.commands.close_daily_payroll import perform_daily_closing
        res = perform_daily_closing(target_date)

        messages.success(
            request,
            f"✓ {target_date.strftime('%d.%m.%Y')} sanasi bo'yicha kunlik hisob muvaffaqiyatli yopildi: "
            f"{res['workers_count']} nafar xodim, {res['total_units']:,} dona, {int(res['total_amount']):,} UZS umumiy balansga qo'shildi!"
        )
    return redirect('superadmin_payroll')


@payroll_admin_required
def superadmin_payout_create(request):
    if request.method == 'POST':
        worker_id = request.POST.get('worker_id')
        amount = request.POST.get('amount')
        payout_type = request.POST.get('payout_type', WorkerPayout.PayoutType.ADVANCE)
        payout_date = request.POST.get('payout_date') or timezone.localdate()
        note = request.POST.get('note', '').strip()
        month = request.POST.get('selected_month')
        year = request.POST.get('selected_year')

        if not worker_id or not amount:
            messages.error(request, "Xodim va to'lov summasi kiritilishi shart!")
        else:
            worker = get_object_or_404(Worker, id=worker_id)
            if request.user.role == User.Role.BRANCH_ADMIN and worker.branch != request.user.branch:
                messages.error(request, "Siz faqat o'z filialingizdagi xodimlarga to'lov qila olasiz!")
                return redirect('superadmin_payroll')

            with transaction.atomic():
                payout = WorkerPayout.objects.create(
                    worker=worker,
                    amount=Decimal(amount),
                    payout_type=payout_type,
                    payout_date=payout_date,
                    note=note,
                    created_by=request.user
                )

                auto_freeze = request.POST.get('auto_freeze') == '1' or payout_type == WorkerPayout.PayoutType.SALARY
                if auto_freeze and month and year:
                    try:
                        m_int = int(month)
                        y_int = int(year)
                        today_ld = timezone.localdate()
                        is_past_month = (y_int < today_ld.year) or (y_int == today_ld.year and m_int < today_ld.month)
                        # Faqat o'tgan (yakunlangan) oylardagi biletlar muzlatiladi! Joriy oy biletlari aslo muzlatilmaydi!
                        if is_past_month:
                            now = timezone.now()
                            worker.tickets.filter(
                                status=Ticket.Status.SCANNED,
                                scanned_at__year=y_int,
                                scanned_at__month=m_int,
                                is_frozen=False
                            ).update(
                                is_frozen=True,
                                frozen_at=now,
                                frozen_payout=payout
                            )
                    except (ValueError, TypeError):
                        pass

            messages.success(request, f"{worker.full_name} ga {int(payout.amount):,} UZS ({payout.get_payout_type_display()}) muvaffaqiyatli to'landi!")

        if month and year:
            return redirect(f"/superadmin/payroll/?year={year}&month={month}")
        return redirect('superadmin_payroll')

    return redirect('superadmin_payroll')


@payroll_admin_required
def superadmin_payroll_export_csv(request):
    """
    Buxgalteriya uchun tanlangan oy bo'yicha sdelshina ish haqi hisobotini Excel/CSV formatida yuklab olish.
    """
    today = timezone.localdate()
    try:
        selected_year = int(request.GET.get('year', today.year))
    except (ValueError, TypeError):
        selected_year = today.year
    try:
        selected_month = int(request.GET.get('month', today.month))
    except (ValueError, TypeError):
        selected_month = today.month

    selected_month_name = dict(MONTHS_LIST).get(selected_month, str(selected_month))

    response = HttpResponse(content_type='text/csv; charset=utf-8-sig')
    filename = f"buxgalteriya_oylik_tabel_{selected_year}_{selected_month:02d}.csv"
    response['Content-Disposition'] = f'attachment; filename="{filename}"'

    writer = csv.writer(response)
    writer.writerow([
        "№",
        "Xodim ID",
        "6-Xonali UID",
        "F.I.SH",
        "Filial",
        "Telefon",
        f"Ishlagan Kunlari ({selected_month_name})",
        f"Tikilgan Dona ({selected_month_name})",
        f"Hisoblangan Maosh Brutto ({selected_month_name}, UZS)",
        f"shundan Taxlov puli ({selected_month_name}, UZS)",
        f"Berilgan Avanslar ({selected_month_name}, UZS)",
        f"To'langan Oylik ({selected_month_name}, UZS)",
        f"Qo'lga Tegishi Kerak Sof Oylik ({selected_month_name}, UZS)",
        "Umumiy Balans Qoldiq (UZS)",
        "Holati"
    ])

    workers_qs = Worker.objects.all().select_related('user').order_by('worker_id')
    if request.user.role == User.Role.BRANCH_ADMIN:
        user_branch = request.user.branch or User.Branch.UYCHI
        workers_qs = workers_qs.filter(branch=user_branch)
    else:
        branch_filter = request.GET.get('branch', 'ALL').strip().upper()
        if branch_filter and branch_filter in User.Branch.values:
            workers_qs = workers_qs.filter(branch=branch_filter)

    workers = list(workers_qs)
    worker_ids = [w.id for w in workers]

    # Batch SQL agregatsiya (faqat tanlangan filial xodimlari)
    month_ticket_qs = Ticket.objects.filter(
        status=Ticket.Status.SCANNED,
        scanned_at__year=selected_year,
        scanned_at__month=selected_month,
        worker_id__in=worker_ids
    ).values('worker_id').annotate(
        units=Sum('quantity'),
        gross=Sum('total_amount'),
        days_worked=Count('scanned_at__date', distinct=True)
    )
    month_ticket_map = {item['worker_id']: item for item in month_ticket_qs}
    # Taxlovchi puli (sanoqchi yuborgan ro'yxatlar) — brutto va balans ichida, alohida ustunda ham
    from accounts.freeze_services import month_bounds
    from production.taxlov_pay import taxlov_by_worker
    taxlov_month_map = taxlov_by_worker(*month_bounds(selected_year, selected_month), worker_ids=worker_ids)

    month_payout_qs = WorkerPayout.objects.filter(
        payout_date__year=selected_year,
        payout_date__month=selected_month,
        worker_id__in=worker_ids
    ).values('worker_id').annotate(
        advances=Sum('amount', filter=Q(payout_type=WorkerPayout.PayoutType.ADVANCE)),
        salaries=Sum('amount', filter=Q(payout_type=WorkerPayout.PayoutType.SALARY)),
    )
    month_payout_map = {item['worker_id']: item for item in month_payout_qs}

    lifetime_earnings_qs = Ticket.objects.filter(
        status=Ticket.Status.SCANNED,
        worker_id__in=worker_ids
    ).values('worker_id').annotate(total=Sum('total_amount'))
    lifetime_earned_map = {item['worker_id']: (item['total'] or Decimal('0.00')) for item in lifetime_earnings_qs}
    for worker_id, taxlov in taxlov_by_worker(worker_ids=worker_ids).items():
        lifetime_earned_map[worker_id] = lifetime_earned_map.get(worker_id, Decimal('0.00')) + taxlov['amount']

    lifetime_paid_qs = WorkerPayout.objects.filter(
        worker_id__in=worker_ids
    ).values('worker_id').annotate(total=Sum('amount'))
    lifetime_paid_map = {item['worker_id']: (item['total'] or Decimal('0.00')) for item in lifetime_paid_qs}

    for idx, w in enumerate(workers, start=1):
        t_stat = month_ticket_map.get(w.id, {})
        month_units = t_stat.get('units') or 0
        month_gross = t_stat.get('gross') or Decimal('0.00')
        days_worked = t_stat.get('days_worked') or 0
        taxlov = taxlov_month_map.get(w.id) or {'amount': Decimal('0.00'), 'days': 0}
        month_gross += taxlov['amount']
        days_worked = max(days_worked, taxlov['days'])

        p_stat = month_payout_map.get(w.id, {})
        advances = p_stat.get('advances') or Decimal('0.00')
        salaries = p_stat.get('salaries') or Decimal('0.00')

        net_payable = month_gross - advances - salaries

        lifetime_balance = lifetime_earned_map.get(w.id, Decimal('0.00')) - lifetime_paid_map.get(w.id, Decimal('0.00'))

        if month_gross == Decimal('0.00') and advances == Decimal('0.00') and salaries == Decimal('0.00'):
            status_text = "Ishlamagan"
        elif net_payable <= Decimal('0.00'):
            status_text = "To'liq to'langan"
        elif advances > Decimal('0.00'):
            status_text = "Avans berilgan (Qisman)"
        else:
            status_text = "To'lov kutilmoqda"

        uid_val = w.user.uid if w.user else ""

        writer.writerow([
            idx,
            w.worker_id,
            uid_val,
            w.full_name,
            w.get_branch_display(),
            w.phone_number or "—",
            days_worked,
            month_units,
            int(month_gross),
            int(taxlov['amount']),
            int(advances),
            int(salaries),
            int(net_payable),
            int(lifetime_balance),
            status_text
        ])

    return response


@payroll_admin_required
def superadmin_send_telegram_report(request):
    """
    Superadmin panelidan turib xodimlar va stikerlar bo'yicha joriy yoki tanlangan oy bo'yicha
    to'liq oylik Excel hisoboti va To'liq baza zaxira nusxasini (DB Backup)
    Telegram guruhga yuborish.
    Gunicorn worker va veb sahifa qotib qolmasligi uchun jarayon orqa fonda (background thread) bajariladi.
    """
    import threading
    import logging
    import calendar
    from django.db import connection

    chat_id = (request.POST.get('chat_id') or request.GET.get('chat_id') or '').strip() or None
    bot_token = (request.POST.get('bot_token') or request.GET.get('bot_token') or '').strip() or None

    today = timezone.localdate()
    year_val = request.POST.get('year') or request.GET.get('year')
    month_val = request.POST.get('month') or request.GET.get('month')

    if not (year_val and month_val):
        referer = request.META.get('HTTP_REFERER', '')
        if 'year=' in referer and 'month=' in referer:
            import urllib.parse
            parsed_url = urllib.parse.urlparse(referer)
            params = urllib.parse.parse_qs(parsed_url.query)
            if 'year' in params and 'month' in params:
                year_val = params['year'][0]
                month_val = params['month'][0]

    target_date = None
    if year_val and month_val:
        try:
            y = int(year_val)
            m = int(month_val)
            if y == today.year and m == today.month:
                target_date = today
            else:
                last_day = calendar.monthrange(y, m)[1]
                target_date = datetime.date(y, m, last_day)
        except (ValueError, TypeError):
            target_date = None

    def _send_report_worker(c_id, b_token, t_date):
        logger = logging.getLogger('production.telegram_reports')
        try:
            from production.telegram_reports import send_month_to_date_telegram_report
            logger.info("Fonda oylik hisobot va DB backup yuborish boshlandi...")
            res = send_month_to_date_telegram_report(target_date=t_date, chat_id=c_id, bot_token=b_token)
            logger.info(f"Fonda hisobot natijasi: {res}")
        except Exception as exc:
            logger.error(f"Fonda hisobot yuborishda xatolik: {exc}", exc_info=True)
        finally:
            connection.close()

    bg_thread = threading.Thread(target=_send_report_worker, args=(chat_id, bot_token, target_date), daemon=True)
    bg_thread.start()

    messages.success(
        request,
        "🚀 Oylik hisobot (Excel) va to'liq baza zaxira nusxasi (Backup) orqa fonda Telegram guruhga jo'natilmoqda. "
        "Fayllar 10-30 soniya ichida Telegramga yetib boradi."
    )

    referer = request.META.get('HTTP_REFERER')
    if referer and 'telegram-report' not in referer:
        return redirect(referer)
    return redirect('superadmin_payroll')


@payroll_admin_required
def superadmin_download_daily_excel(request):
    """
    Superadmin uchun kunlik xodimlar va stikerlar hisobotini brauzerda to'g'ridan-to'g'ri Excel (.xlsx) sifatida yuklab olish.
    """
    date_str = request.GET.get('date')
    if date_str:
        try:
            target_date = datetime.datetime.strptime(date_str, "%Y-%m-%d").date()
        except ValueError:
            target_date = timezone.localdate()
    else:
        target_date = timezone.localdate()

    try:
        from production.excel_reports import generate_daily_excel_report
        excel_buffer = generate_daily_excel_report(target_date=target_date)
    except Exception as e:
        messages.error(request, f"Excel fayl yaratishda xatolik: {str(e)}")
        return redirect('superadmin_payroll')

    import gc
    filename = f"Kunlik_Hisobot_{target_date.strftime('%Y_%m_%d')}.xlsx"
    payload = excel_buffer.getvalue()
    excel_buffer.close()
    del excel_buffer
    gc.collect()
    response = HttpResponse(
        payload,
        content_type='application/vnd.openxmlformats-officedocument.spreadsheetml.sheet'
    )
    response['Content-Disposition'] = f'attachment; filename="{filename}"'
    return response


@payroll_admin_required
def superadmin_download_monthly_excel(request):
    """
    Superadmin uchun oylik to'liq tabel va kunlik hisobotlarni brauzerda to'g'ridan-to'g'ri Excel (.xlsx) sifatida yuklab olish.
    """
    import calendar
    import gc
    today = timezone.localdate()
    try:
        y = int(request.GET.get('year', today.year))
    except (ValueError, TypeError):
        y = today.year
    try:
        m = int(request.GET.get('month', today.month))
    except (ValueError, TypeError):
        m = today.month

    if y == today.year and m == today.month:
        target_date = today
    else:
        last_day = calendar.monthrange(y, m)[1]
        target_date = datetime.date(y, m, last_day)

    try:
        from production.excel_reports import generate_month_to_date_excel_report
        excel_buffer = generate_month_to_date_excel_report(target_date=target_date)
    except Exception as e:
        messages.error(request, f"Oylik Excel fayl yaratishda xatolik: {str(e)}")
        return redirect('superadmin_payroll')

    filename = f"Oylik_Tabel_{y}_{m:02d}.xlsx"
    payload = excel_buffer.getvalue()
    excel_buffer.close()
    del excel_buffer
    gc.collect()
    response = HttpResponse(
        payload,
        content_type='application/vnd.openxmlformats-officedocument.spreadsheetml.sheet'
    )
    response['Content-Disposition'] = f'attachment; filename="{filename}"'
    return response


CYRILLIC_TO_LATIN = {
    'а': 'a', 'б': 'b', 'в': 'v', 'г': 'g', 'д': 'd', 'е': 'e', 'ё': 'yo', 'ж': 'j', 'з': 'z',
    'и': 'i', 'й': 'y', 'к': 'k', 'л': 'l', 'м': 'm', 'н': 'n', 'о': 'o', 'п': 'p', 'р': 'r',
    'с': 's', 'т': 't', 'у': 'u', 'ф': 'f', 'х': 'x', 'ц': 'ts', 'ч': 'ch', 'ш': 'sh', 'щ': 'sh',
    'ъ': '', 'ы': 'y', 'ь': '', 'э': 'e', 'ю': 'yu', 'я': 'ya', 'ў': 'o', 'қ': 'q', 'ғ': 'g', 'ҳ': 'h'
}


def get_or_create_operation_safely(name: str, code: str = None, difficulty: float = 1.0, description: str = "", order_number: int = None):
    """
    Yangi operatsiyani xavfsiz yaratish yoki mavjudini qaytarish:
    - Nomi bo'yicha takrorlanishdan saqlaydi.
    - Kod operatsiya nomi bilan bir xil va KATTA HARFLARDA bo'ladi (foydalanuvchi talabi).
    - Kod bazada mavjud bo'lsa, unga avtomatik 1, 2 sufiks qo'shadi.
    """
    name = (name or '').strip()
    if not name:
        return None

    existing = Operation.objects.filter(name__iexact=name).first()
    if existing:
        return existing

    raw_code = (code or '').strip()
    if raw_code:
        op_code = raw_code.upper()[:50]
    else:
        op_code = name.upper()[:50]

    if not op_code:
        op_code = "OP"

    final_code = op_code
    counter = 1
    while Operation.objects.filter(code=final_code).exists():
        suffix = f" {counter}"
        final_code = f"{op_code[:50-len(suffix)]}{suffix}"
        counter += 1

    if not order_number:
        max_order = Operation.objects.aggregate(m=Max('order_number'))['m'] or 0
        order_number = max_order + 1

    try:
        diff_val = float(difficulty) if difficulty else 1.0
    except (ValueError, TypeError):
        diff_val = 1.0

    return Operation.objects.create(
        code=final_code,
        name=name,
        description=description or "",
        default_difficulty=diff_val,
        order_number=order_number
    )


@superadmin_required
def superadmin_pricing(request):
    """
    Operatsiyalar Guruhi (Shablonlar) va Narxlar Matritsasi:
    - Guruhlar (shablonlar) ro'yxati (masalan: DC UZUN QOL KOYLAKCHA).
    - Har bir guruh ichidagi operatsiyalar, ularning tartibi, qiyinligi va narxi.
    - Guruhda narx o'zgarsa, unga ulangan barcha artikullar va barcha biletlar avtomatik yangilanadi.
    - Yangi guruh yaratish (katalogdagi barcha operatsiyalar checkbox bilan chiqadi).
    """
    if request.method == 'POST':
        action = request.POST.get('action')
        is_ajax = request.headers.get('x-requested-with') == 'XMLHttpRequest' or request.POST.get('ajax') == '1'

        # 0. TEZKOR AJAX ORQALI YANGI OPERATSIYA YARATISH (Modal ichida sahifani yangilamasdan)
        if action == 'quick_create_operation':
            op_name = request.POST.get('name', '').strip()
            op_code = request.POST.get('code', '').strip()
            diff_str = request.POST.get('difficulty', '1.0').strip()
            if not op_name:
                return JsonResponse({'success': False, 'error': "Operatsiya nomini kiritish shart!"}, status=400)
            try:
                diff_val = float(diff_str) if diff_str else 1.0
            except Exception:
                diff_val = 1.0
            op = get_or_create_operation_safely(op_name, code=op_code, difficulty=diff_val)
            return JsonResponse({
                'success': True,
                'operation': {
                    'id': op.id,
                    'code': op.code,
                    'name': op.name,
                    'default_difficulty': op.default_difficulty_display,
                    'order_number': op.order_number,
                }
            })

        # 0.1 KATALOGGA MUSTAQIL YANGI OPERATSIYA QO'SHISH
        elif action == 'create_catalog_operation':
            op_name = request.POST.get('name', '').strip()
            op_code = request.POST.get('code', '').strip()
            diff_str = request.POST.get('difficulty', '1.0').strip()
            desc = request.POST.get('description', '').strip()
            ord_str = request.POST.get('order_number', '').strip()
            if not op_name:
                messages.error(request, "Operatsiya nomini kiritish shart!")
                return redirect('superadmin_pricing')

            try:
                ord_val = int(ord_str) if ord_str else None
            except Exception:
                ord_val = None
            try:
                diff_val = float(diff_str) if diff_str else 1.0
            except Exception:
                diff_val = 1.0

            op = get_or_create_operation_safely(
                op_name,
                code=op_code,
                difficulty=diff_val,
                description=desc,
                order_number=ord_val
            )
            messages.success(request, f"'{op.name}' ({op.code}) operatsiyasi katalogga muvaffaqiyatli qo'shildi!")
            return redirect('superadmin_pricing')

        # 0.2 KATALOGDAN OPERATSIYANI O'CHIRISH
        elif action == 'delete_catalog_operation':
            op_id = request.POST.get('operation_id')
            op = get_object_or_404(Operation, id=op_id)
            op_name = op.name
            is_ajax = request.headers.get('x-requested-with') == 'XMLHttpRequest' or request.POST.get('ajax') == '1'

            # Biletlar mavjudligini tekshirish (Ticket -> ArticleOperation on_delete=PROTECT)
            tickets_count = Ticket.objects.filter(article_operation__operation=op).count()
            if tickets_count > 0:
                err_msg = f"'{op_name}' operatsiyasini o'chirib bo'lmaydi! Ushbu operatsiya bo'yicha ishlab chiqarishda {tickets_count} ta ishchi bileti mavjud."
                if is_ajax:
                    return JsonResponse({'success': False, 'error': err_msg}, status=400)
                messages.error(request, err_msg)
                return redirect('superadmin_pricing')

            try:
                affected_groups = list(OperationGroup.objects.filter(items__operation=op).distinct())
                op.delete()
                for grp in affected_groups:
                    grp.reorder_items()
                suc_msg = f"'{op_name}' operatsiyasi katalogdan muvaffaqiyatli o'chirildi."
                if is_ajax:
                    return JsonResponse({'success': True, 'message': suc_msg, 'operation_id': op_id})
                messages.success(request, suc_msg)
            except ProtectedError:
                err_msg = f"'{op_name}' operatsiyasini o'chirib bo'lmaydi, chunki unga bog'langan ma'lumotlar mavjud."
                if is_ajax:
                    return JsonResponse({'success': False, 'error': err_msg}, status=400)
                messages.error(request, err_msg)
            except Exception as e:
                err_msg = f"Xatolik yuz berdi: {str(e)}"
                if is_ajax:
                    return JsonResponse({'success': False, 'error': err_msg}, status=400)
                messages.error(request, err_msg)

            return redirect('superadmin_pricing')

        # 1. YANGI GURUH (SHABLON) YARATISH
        elif action == 'create_group':
            name = request.POST.get('name', '').strip()
            description = request.POST.get('description', '').strip()
            selected_ops = request.POST.getlist('selected_operations')

            if not name:
                messages.error(request, "Guruh nomini kiritish shart!")
                return redirect('superadmin_pricing')

            if OperationGroup.objects.filter(name__iexact=name).exists():
                messages.error(request, f"'{name}' nomli guruh allaqachon mavjud!")
                return redirect('superadmin_pricing')

            group = OperationGroup.objects.create(name=name, description=description)

            added_count = 0
            # Mavjud katalog operatsiyalaridan tanlanganlar
            for idx, op_id in enumerate(selected_ops, start=1):
                try:
                    op = Operation.objects.get(id=op_id)
                    seq_raw = request.POST.get(f'sequence_{op_id}', idx)
                    try:
                        seq = int(seq_raw)
                    except Exception:
                        seq = idx

                    price_raw = request.POST.get(f'price_{op_id}', '0').strip().replace(' ', '').replace(',', '.')
                    try:
                        price = Decimal(price_raw or '0')
                    except Exception:
                        price = Decimal('0.00')

                    diff_raw = request.POST.get(f'difficulty_{op_id}', '1.0').strip().replace(',', '.')
                    try:
                        diff = float(diff_raw or 1.0)
                    except Exception:
                        diff = 1.0

                    OperationGroupItem.objects.update_or_create(
                        group=group,
                        operation=op,
                        defaults={
                            'sequence': seq,
                            'price_per_unit': price,
                            'difficulty': diff,
                        }
                    )
                    added_count += 1
                except Exception:
                    pass

            # Shu paytning o'zida kiritilgan yangi maxsus operatsiyalar (inline formadan)
            inline_name = request.POST.get('inline_new_op_name', '').strip()
            if inline_name:
                inline_code = request.POST.get('inline_new_op_code', '').strip()
                inline_diff_raw = request.POST.get('inline_new_op_diff', '1.0').strip().replace(',', '.')
                inline_price_raw = request.POST.get('inline_new_op_price', '0').strip().replace(' ', '').replace(',', '.')
                try:
                    i_diff = float(inline_diff_raw or 1.0)
                except Exception:
                    i_diff = 1.0
                try:
                    i_price = Decimal(inline_price_raw or '0')
                except Exception:
                    i_price = Decimal('0.00')

                inline_op = get_or_create_operation_safely(inline_name, code=inline_code, difficulty=i_diff)
                if inline_op:
                    next_s = group.items.count() + 1
                    OperationGroupItem.objects.update_or_create(
                        group=group,
                        operation=inline_op,
                        defaults={
                            'sequence': next_s,
                            'price_per_unit': i_price,
                            'difficulty': i_diff,
                        }
                    )
                    added_count += 1

            # Massiv sifatida yuborilgan new_op_name[] bo'lsa
            new_op_names = request.POST.getlist('new_op_name[]')
            new_op_codes = request.POST.getlist('new_op_code[]')
            new_op_prices = request.POST.getlist('new_op_price[]')
            new_op_diffs = request.POST.getlist('new_op_difficulty[]')
            new_op_seqs = request.POST.getlist('new_op_sequence[]')

            for idx, n_name in enumerate(new_op_names):
                n_name = n_name.strip()
                if not n_name:
                    continue
                n_code = new_op_codes[idx].strip() if idx < len(new_op_codes) else ''
                n_price_str = (new_op_prices[idx].strip().replace(' ', '').replace(',', '.')) if idx < len(new_op_prices) else '0'
                n_diff_str = (new_op_diffs[idx].strip().replace(',', '.')) if idx < len(new_op_diffs) else '1.0'
                n_seq_str = new_op_seqs[idx].strip() if idx < len(new_op_seqs) else str(group.items.count() + 1)

                try:
                    d_val = float(n_diff_str or 1.0)
                except Exception:
                    d_val = 1.0

                new_op_obj = get_or_create_operation_safely(n_name, code=n_code, difficulty=d_val)
                if new_op_obj:
                    try:
                        p_val = Decimal(n_price_str or '0')
                    except Exception:
                        p_val = Decimal('0.00')
                    try:
                        s_val = int(n_seq_str)
                    except Exception:
                        s_val = group.items.count() + 1

                    OperationGroupItem.objects.update_or_create(
                        group=group,
                        operation=new_op_obj,
                        defaults={
                            'price_per_unit': p_val,
                            'sequence': s_val,
                            'difficulty': d_val,
                        }
                    )
                    added_count += 1

            group.reorder_items()
            messages.success(request, f"'{group.name}' operatsiyalar guruhi muvaffaqiyatli yaratildi ({added_count} ta operatsiya bilan).")
            return redirect('superadmin_pricing')

        # 1.1 GURUH NOMINI VA TAVSIFINI TAHRIRLASH
        elif action == 'update_group':
            group_id = request.POST.get('group_id')
            group = get_object_or_404(OperationGroup, id=group_id)
            new_name = request.POST.get('name', '').strip()
            new_desc = request.POST.get('description', '').strip()

            if not new_name:
                if is_ajax:
                    return JsonResponse({'success': False, 'error': "Guruh nomini kiritish shart!"}, status=400)
                messages.error(request, "Guruh nomini kiritish shart!")
                return redirect('superadmin_pricing')

            # Nom takrorlanmasligi kerak (boshqa guruhlarda)
            if OperationGroup.objects.filter(name__iexact=new_name).exclude(id=group.id).exists():
                if is_ajax:
                    return JsonResponse({'success': False, 'error': f"'{new_name}' nomli boshqa guruh allaqachon mavjud!"}, status=400)
                messages.error(request, f"'{new_name}' nomli boshqa guruh allaqachon mavjud!")
                return redirect('superadmin_pricing')

            old_name = group.name
            group.name = new_name
            group.description = new_desc
            group.save(update_fields=['name', 'description'])

            msg = f"Guruh nomi muvaffaqiyatli yangilandi: '{old_name}' ➔ '{group.name}'"
            if is_ajax:
                return JsonResponse({
                    'success': True,
                    'message': msg,
                    'group': {
                        'id': group.id,
                        'name': group.name,
                        'description': group.description or '',
                    }
                })
            messages.success(request, msg)
            return redirect('superadmin_pricing')

        # 2. GURUH OPERATSIYASI NARXINI / TARTIBINI O'ZGARTIRISH
        elif action == 'update_group_item':
            item_id = request.POST.get('item_id')
            item = get_object_or_404(OperationGroupItem, id=item_id)
            group = item.group
            price = request.POST.get('price_per_unit')
            seq = request.POST.get('sequence')
            diff = request.POST.get('difficulty')

            if price is not None:
                try:
                    item.price_per_unit = Decimal(price.strip().replace(' ', '').replace(',', '.') or '0')
                except Exception:
                    pass
            new_seq = None
            if seq:
                try:
                    new_seq = int(seq)
                except Exception:
                    pass
            if diff:
                try:
                    item.difficulty = float(diff.strip().replace(',', '.'))
                except Exception:
                    pass

            item.save()  # Bu avtomatik ravishda barcha bog'liq artikullar va biletlarni yangilaydi
            if new_seq is not None:
                group.reorder_items(target_item=item, desired_seq=new_seq)
            else:
                group.reorder_items()

            item.refresh_from_db()
            group.refresh_from_db()

            msg = f"'{item.group.name}' guruhi -> '{item.operation.name}' yangilandi (narxi {item.price_per_unit:,.0f} UZS, tartibi #{item.sequence}) va barcha joyda yangilandi!"
            if is_ajax:
                return JsonResponse({
                    'success': True,
                    'message': msg,
                    'item': {
                        'id': item.id,
                        'group_id': group.id,
                        'price': float(item.price_per_unit),
                        'price_formatted': f"{item.price_per_unit:,.0f}".replace(",", " "),
                        'sequence': item.sequence,
                        'difficulty': item.difficulty,
                        'group_total': f"{group.total_unit_rate:,.0f}".replace(",", " "),
                    }
                })
            messages.success(request, msg)
            return redirect('superadmin_pricing')

        # 3. MAVJUD GURUHGA OPERATSIYA QO'SHISH (Mavjudini tanlash yoki yangisini yaratish)
        elif action == 'add_op_to_group':
            group_id = request.POST.get('group_id')
            group = get_object_or_404(OperationGroup, id=group_id)

            price_raw = request.POST.get('price_per_unit', '0').strip().replace(' ', '').replace(',', '.')
            try:
                price = Decimal(price_raw or '0')
            except Exception:
                price = Decimal('0.00')

            try:
                seq = int(request.POST.get('sequence', group.items.count() + 1))
            except Exception:
                seq = group.items.count() + 1

            diff_raw = request.POST.get('difficulty', '1.0').strip().replace(',', '.')
            try:
                diff = float(diff_raw or 1.0)
            except Exception:
                diff = 1.0

            new_op_name = request.POST.get('new_op_name', '').strip()
            if new_op_name:
                new_op_code = request.POST.get('new_op_code', '').strip()
                op = get_or_create_operation_safely(new_op_name, code=new_op_code, difficulty=diff)
            else:
                op_id = request.POST.get('operation_id')
                op = get_object_or_404(Operation, id=op_id)

            item, created = OperationGroupItem.objects.update_or_create(
                group=group,
                operation=op,
                defaults={
                    'price_per_unit': price,
                    'sequence': seq,
                    'difficulty': diff,
                }
            )
            group.reorder_items(target_item=item, desired_seq=seq)
            item.refresh_from_db()
            group.refresh_from_db()

            if created:
                msg = f"'{op.name}' operatsiyasi '{group.name}' guruhiga #{item.sequence} tartibda qo'shildi ({price:,.0f} UZS). Pastdagi operatsiyalar avtomatik surildi."
            else:
                msg = f"'{op.name}' operatsiyasi '{group.name}' guruhida #{item.sequence} tartib raqamiga yangilandi."

            if is_ajax:
                return JsonResponse({
                    'success': True,
                    'message': msg,
                    'item': {
                        'id': item.id,
                        'group_id': group.id,
                        'group_name': group.name,
                        'operation_name': op.name,
                        'operation_code': op.code,
                        'price': float(item.price_per_unit),
                        'price_formatted': f"{item.price_per_unit:,.0f}".replace(",", " "),
                        'sequence': item.sequence,
                        'difficulty': item.difficulty,
                        'group_items_count': group.items.count(),
                        'group_total': f"{group.total_unit_rate:,.0f}".replace(",", " "),
                    }
                })

            if created:
                messages.success(request, msg)
            else:
                messages.info(request, msg)
            return redirect('superadmin_pricing')

        # 3.1 OPERATSIYANI TO'XTATISH / BEKOR QILISH YOKI QAYTA FAOL QILISH
        elif action == 'toggle_group_item_status':
            item_id = request.POST.get('item_id')
            item = get_object_or_404(OperationGroupItem, id=item_id)
            group = item.group
            item.is_active = not item.is_active
            item.save()
            group.refresh_from_db()
            status_text = "qayta faollashtirildi" if item.is_active else "to'xtatildi (bekor qilindi)"
            msg = (
                f"'{item.operation.name}' operatsiyasi muvaffaqiyatli {status_text}! "
                f"Barcha skanerlanmagan stikerlar avtomatik yangilandi va Control sifat nazorati talabidan chiqarildi."
            )
            if is_ajax:
                return JsonResponse({
                    'success': True,
                    'message': msg,
                    'item': {
                        'id': item.id,
                        'group_id': group.id,
                        'is_active': item.is_active,
                        'group_total': f"{group.total_unit_rate:,.0f}".replace(",", " "),
                    }
                })
            messages.success(request, msg)
            return redirect('superadmin_pricing')

        # 4. GURUHDAN OPERATSIYANI O'CHIRISH
        elif action == 'delete_group_item':
            item_id = request.POST.get('item_id')
            item = get_object_or_404(OperationGroupItem, id=item_id)
            group = item.group
            group_id = group.id
            group_name = group.name
            op = item.operation
            op_name = op.name
            delete_from_catalog = request.POST.get('delete_from_catalog') == '1'

            item.delete()
            group.reorder_items()
            group.refresh_from_db()

            if delete_from_catalog:
                tickets_count = Ticket.objects.filter(article_operation__operation=op).count()
                other_groups_count = OperationGroupItem.objects.filter(operation=op).count()

                if tickets_count > 0:
                    warn_msg = f"'{op_name}' guruhdan olib tashlandi, ammo katalogdan o'chirilmadi, chunki tizimda unga tegishli {tickets_count} ta bilet mavjud."
                    if is_ajax:
                        return JsonResponse({
                            'success': True,
                            'message': warn_msg,
                            'item_id': item_id,
                            'group_id': group_id,
                            'group_items_count': group.items.count(),
                            'group_total': f"{group.total_unit_rate:,.0f}".replace(",", " "),
                        })
                    messages.warning(request, warn_msg)
                elif other_groups_count > 0:
                    info_msg = f"'{op_name}' ushbu guruhdan olib tashlandi, ammo boshqa {other_groups_count} ta guruhda mavjud bo'lgani uchun katalogda saqlandi."
                    if is_ajax:
                        return JsonResponse({
                            'success': True,
                            'message': info_msg,
                            'item_id': item_id,
                            'group_id': group_id,
                            'group_items_count': group.items.count(),
                            'group_total': f"{group.total_unit_rate:,.0f}".replace(",", " "),
                        })
                    messages.info(request, info_msg)
                else:
                    try:
                        op.delete()
                        suc_del_msg = f"'{op_name}' operatsiyasi guruhdan ham, umumiy katalogdan ham butunlay o'chirildi."
                        if is_ajax:
                            return JsonResponse({
                                'success': True,
                                'message': suc_del_msg,
                                'item_id': item_id,
                                'group_id': group_id,
                                'group_items_count': group.items.count(),
                                'group_total': f"{group.total_unit_rate:,.0f}".replace(",", " "),
                            })
                        messages.success(request, suc_del_msg)
                        return redirect('superadmin_pricing')
                    except Exception as e:
                        if not is_ajax:
                            messages.warning(request, f"Katalogdan o'chirishda xatolik yuz berdi: {e}")

            msg = f"'{op_name}' operatsiyasi '{group_name}' guruhidan olib tashlandi va qolgan operatsiyalar tartib raqamlari qayta tartiblandi."
            if is_ajax:
                return JsonResponse({
                    'success': True,
                    'message': msg,
                    'item_id': item_id,
                    'group_id': group_id,
                    'group_items_count': group.items.count(),
                    'group_total': f"{group.total_unit_rate:,.0f}".replace(",", " "),
                })
            messages.success(request, msg)
            return redirect('superadmin_pricing')

        # 4b. BETA QADOQLASH TARTIBI (egasi talabi 2026-11-14): shablonga belgi + sariq "OTK Control/Taxlov" qatori.
        # Bu operatsiya artikul operatsiyalariga qo'shilmaydi — stikerlar o'zgarmaydi; faqat belgi birinchi yoqilgandan
        # keyin yaratilgan qutilar yangi tartibda ishlaydi (beta_since qayta yoqilganda o'zgarmaydi).
        elif action == 'update_group_beta':
            group = get_object_or_404(OperationGroup, id=request.POST.get('group_id'))
            try:
                price = Decimal(str(request.POST.get('taxlov_price', group.taxlov_price)).replace(',', '.').strip())
                difficulty = float(str(request.POST.get('taxlov_difficulty', group.taxlov_difficulty)).replace(',', '.').strip())
                if price < 0 or difficulty <= 0:
                    raise ValueError
            except (ValueError, ArithmeticError):
                messages.error(request, "Control/Taxlov narxi manfiy bo'lmasin, qiyinlik 0 dan katta bo'lsin.")
                return redirect('superadmin_pricing')
            group.is_beta = request.POST.get('is_beta') == '1'
            if group.is_beta and not group.beta_since:
                group.beta_since = timezone.now()
            price_changed = price != group.taxlov_price
            group.taxlov_price, group.taxlov_difficulty = price, difficulty
            group.save(update_fields=['is_beta', 'beta_since', 'taxlov_price', 'taxlov_difficulty'])
            state = "yoqilgan" if group.is_beta else "o'chirilgan"
            msg = f"'{group.name}': beta tartib {state}, Control/Taxlov {price:,.0f} so'm".replace(',', ' ')
            if price_changed:
                # chevar stikerlari kabi: muzlatilmagan taxlov yozuvlari yangi narxga o'tadi
                from production.taxlov_pay import reprice_taxlov
                repriced = reprice_taxlov(group)
                if repriced:
                    msg += f" — {repriced} ta taxlov yozuvi yangi narxga o'tdi"
            messages.success(request, msg)
            return redirect('superadmin_pricing')

        # 5. GURUHNI TO'LIQ O'CHIRISH
        elif action == 'delete_group':
            group_id = request.POST.get('group_id')
            group = get_object_or_404(OperationGroup, id=group_id)
            group_name = group.name
            group.delete()
            messages.success(request, f"'{group_name}' guruhi o'chirildi.")
            return redirect('superadmin_pricing')

        # 6. ARTIKULGA GURUHNI BIRIKTIRISH
        elif action == 'assign_group_to_article':
            article_id = request.POST.get('article_id')
            group_id = request.POST.get('group_id')
            article = get_object_or_404(Article, id=article_id)

            if group_id:
                group = get_object_or_404(OperationGroup, id=group_id)
                article.operation_group = group
                article.save()
                messages.success(request, f"'{article.code}' artikuliga '{group.name}' guruhi biriktirildi va operatsiyalar sinxronlandi.")
            else:
                article.operation_group = None
                article.save()
                messages.success(request, f"'{article.code}' artikulidan guruh biriktiruvi olib tashlandi.")
            return redirect('superadmin_pricing')

        # 7. ESKI MOSLIK: ARTIKUL NORMASINI YANGILASH
        elif action == 'update_article_norm' or ('daily_norm' in request.POST and not request.POST.get('article_operation_id')):
            article_id = request.POST.get('article_id')
            article = get_object_or_404(Article, id=article_id)
            norm_val = request.POST.get('daily_norm')
            if norm_val:
                try:
                    article.daily_norm = max(1, int(norm_val))
                    article.save(update_fields=['daily_norm'])
                    messages.success(request, f"'{article.code}' uchun kunlik norma {article.daily_norm} ball qilib belgilandi.")
                except (ValueError, TypeError):
                    messages.error(request, "Norma butun musbat son bo'lishi kerak.")
            return redirect('superadmin_pricing')

        # 8. ESKI MOSLIK: BEVOSITA ARTIKUL OPERATSIYASI NARXINI YANGILASH
        elif request.POST.get('article_operation_id'):
            art_op_id = request.POST.get('article_operation_id')
            art_op = get_object_or_404(ArticleOperation, id=art_op_id)
            price = request.POST.get('price_per_unit')
            seq = request.POST.get('sequence')
            diff = request.POST.get('difficulty')
            if price:
                art_op.price_per_unit = Decimal(price)
            if seq:
                art_op.sequence = int(seq)
            if diff:
                try:
                    art_op.difficulty = float(diff)
                except (ValueError, TypeError):
                    pass
            art_op.save()
            messages.success(request, f"{art_op.article.code} -> '{art_op.operation.name}' yangilandi.")
            return redirect('superadmin_pricing')

    groups = OperationGroup.objects.prefetch_related('items__operation', 'articles').order_by('name')
    catalog_operations = Operation.objects.prefetch_related('group_items__group').order_by('order_number', 'code')
    articles = Article.objects.all().select_related('operation_group').prefetch_related('article_operations__operation').order_by('code')
    next_order_number = (Operation.objects.aggregate(m=Max('order_number'))['m'] or 0) + 1

    return render(request, 'superadmin/pricing.html', {
        'groups': groups,
        'catalog_operations': catalog_operations,
        'articles': articles,
        'next_order_number': next_order_number,
    })


@superadmin_required
def superadmin_orders_list(request):
    """
    Zakazlar va Modellar bosh sahifasi:
    - Barcha oldin yaratilgan zakazlar ro'yxati.
    - Zakaz raqami, mijoz, ichidagi modellar soni, kiyim donalari, holati.
    - Yuqori o'ngda Yangi Zakaz va Model qo'shish formasi (modal):
      - Soni, ptichka bilan operatsiyalar, har biriga narx kiritish.
    """
    if request.method == 'POST':
        order_number = request.POST.get('order_number', '').strip()
        client_name = request.POST.get('client_name', '').strip()
        customer_id = request.POST.get('customer_id')
        deadline = request.POST.get('deadline') or None

        customer = None
        if customer_id:
            customer = Customer.objects.filter(id=customer_id).first()
        if not customer and client_name:
            customer, _ = Customer.objects.get_or_create(name=client_name)

        product_model_id = request.POST.get('product_model_id')
        product_model = None
        if product_model_id:
            product_model = ProductModel.objects.filter(id=product_model_id).first()

        model_name = request.POST.get('model_name', '').strip()
        model_code = request.POST.get('model_code', '').strip().upper()
        quantity_str = request.POST.get('quantity', '0').strip()
        norm_str = request.POST.get('norm', '').strip()
        try:
            norm = max(1, int(norm_str)) if norm_str else (product_model.daily_norm if product_model else 1000)
        except Exception:
            norm = product_model.daily_norm if product_model else 1000

        checked_operations = request.POST.getlist('selected_operations')

        if not order_number or not model_name or not model_code or not quantity_str:
            messages.error(request, "Iltimos, Zakaz raqami, Model nomi, kodi va sonini kiriting!")
        elif Order.objects.filter(order_number=order_number).exists():
            messages.error(request, f"'{order_number}' raqamli zakaz allaqachon mavjud!")
        else:
            try:
                quantity = int(quantity_str)
                with transaction.atomic():
                    article, _ = Article.objects.get_or_create(
                        code=model_code,
                        defaults={'name': model_name, 'daily_norm': norm}
                    )
                    if product_model and article.model != product_model:
                        article.model = product_model
                        article.save()

                    order = Order.objects.create(
                        order_number=order_number,
                        customer=customer,
                        client_name=customer.name if customer else client_name,
                        deadline=deadline,
                        article=article,
                        total_quantity=quantity,
                        status=Order.Status.IN_PROGRESS
                    )
                    OrderItem.objects.create(
                        order=order,
                        article=article,
                        quantity=quantity,
                        norm=norm
                    )
                    seq_counter = 1
                    for op_id in checked_operations:
                        price_val = request.POST.get(f"price_{op_id}", "0").strip()
                        diff_val = request.POST.get(f"diff_{op_id}", "1").strip()
                        try:
                            price = Decimal(price_val)
                        except Exception:
                            price = Decimal("0.00")
                        try:
                            diff = float(diff_val) if diff_val else 1.0
                        except Exception:
                            diff = 1.0
                        
                        op_obj = Operation.objects.filter(id=op_id).first()
                        if op_obj:
                            ArticleOperation.objects.update_or_create(
                                article=article,
                                operation=op_obj,
                                defaults={'price_per_unit': price, 'sequence': seq_counter, 'difficulty': diff}
                            )
                            seq_counter += 1

                    messages.success(request, f"'{order.order_number}' zakazi va '{article.name}' modeli muvaffaqiyatli yaratildi!")
                    return redirect('superadmin_order_detail', order_id=order.id)
            except Exception as e:
                messages.error(request, f"Xatolik yuz berdi: {str(e)}")

    search_q = request.GET.get('q', '').strip()
    orders = Order.objects.exclude(is_new_flow=True, status__in=[Order.Status.DRAFT, Order.Status.CANCELLED]).annotate(
        annotated_completed_tickets=Count('boxes__tickets', filter=Q(boxes__tickets__status=Ticket.Status.SCANNED), distinct=True),
        annotated_total_tickets=Count('boxes__tickets', distinct=True),
        annotated_total_boxes_qty=Sum('boxes__quantity', distinct=True)
    ).select_related('customer', 'article', 'article__model').prefetch_related('items__article__article_operations__operation', 'boxes').order_by('-created_at')
    if search_q:
        orders = orders.filter(
            Q(order_number__icontains=search_q) |
            Q(customer__name__icontains=search_q) |
            Q(client_name__icontains=search_q) |
            Q(article__name__icontains=search_q) |
            Q(article__code__icontains=search_q) |
            Q(boxes__box_code__icontains=search_q)
        ).distinct()

    all_operations = Operation.objects.all().order_by('code')
    all_articles = Article.objects.all().select_related('model').prefetch_related('article_operations__operation').order_by('code')
    all_customers = Customer.objects.all().order_by('name')
    all_product_models = ProductModel.objects.all().prefetch_related('model_operations__operation').order_by('code')

    # Serialize articles with operations for client-side auto-fill
    articles_data = []
    for art in all_articles:
        ops = []
        for ao in art.article_operations.all():
            ops.append({
                'op_id': ao.operation.id,
                'code': ao.operation.code,
                'name': ao.operation.name,
                'price': float(ao.price_per_unit),
                'sequence': ao.sequence,
                'difficulty': ao.difficulty_display,
            })
        articles_data.append({
            'id': art.id,
            'code': art.code,
            'name': art.name,
            'model_id': art.model_id or '',
            'norm': art.daily_norm or (art.model.daily_norm if art.model else 1000),
            'description': art.description or '',
            'operations': ops
        })

    return render(request, 'superadmin/orders_list.html', {
        'orders': orders,
        'all_operations': all_operations,
        'all_articles': all_articles,
        'all_customers': all_customers,
        'all_product_models': all_product_models,
        'articles_json': json.dumps(articles_data),
        'search_q': search_q,
    })


@superadmin_required
def superadmin_order_detail(request, order_id: int):
    """
    Zakaz ustiga bosganda:
    - Zakazning umumiy KPI ko'rsatkichlari (Jami dona, jami fond, o'rtacha dona narxi, modellar soni).
    - Ichidagi modellar kartochkalari (reja soni, 1 dona narxi, jami fondi, foiz ulushi).
    - Model bosilganda operatsiyalar va narxlari to'liq hisoblangan matritsasi.
    """
    order = get_object_or_404(Order.objects.prefetch_related(
        'items__article__article_operations__operation',
        'boxes__tickets'
    ), id=order_id)

    items = list(order.items.all().select_related('article').prefetch_related('article__article_operations__operation'))
    for item in items:
        item.operations_list = item.get_operations_with_totals()

    all_operations = Operation.objects.all().order_by('code')
    all_articles = Article.objects.all().prefetch_related('article_operations__operation').order_by('code')

    articles_data = []
    for art in all_articles:
        ops = []
        for ao in art.article_operations.all():
            ops.append({
                'op_id': ao.operation.id,
                'code': ao.operation.code,
                'name': ao.operation.name,
                'price': float(ao.price_per_unit),
                'sequence': ao.sequence,
                'difficulty': ao.difficulty_display,
            })
        articles_data.append({
            'id': art.id,
            'code': art.code,
            'name': art.name,
            'description': art.description or '',
            'operations': ops
        })

    return render(request, 'superadmin/order_detail.html', {
        'order': order,
        'items': items,
        'all_operations': all_operations,
        'all_articles': all_articles,
        'articles_json': json.dumps(articles_data),
    })


@superadmin_required
def superadmin_order_edit(request, order_id: int):
    """Zakaz asosiy ma'lumotlarini (mijoz, muddat, holat) tahrirlash"""
    order = get_object_or_404(Order, id=order_id)
    if request.method == 'POST':
        client_name = request.POST.get('client_name', '').strip()
        customer_id = request.POST.get('customer_id')
        deadline = request.POST.get('deadline') or None
        status = request.POST.get('status', order.status)
        
        if customer_id:
            order.customer = Customer.objects.filter(id=customer_id).first()
            if order.customer:
                order.client_name = order.customer.name
        elif client_name:
            order.client_name = client_name
            cust, _ = Customer.objects.get_or_create(name=client_name)
            order.customer = cust

        order.deadline = deadline
        if status in dict(Order.Status.choices):
            order.status = status
        order.save()
        if order.status == Order.Status.CANCELLED:
            order.boxes.exclude(status=Box.Status.CANCELLED).update(status=Box.Status.CANCELLED)
            Ticket.objects.filter(box__order=order, status=Ticket.Status.PENDING).update(status=Ticket.Status.CANCELLED)
        messages.success(request, f"'{order.order_number}' zakazi ma'lumotlari yangilandi.")
    return redirect('superadmin_order_detail', order_id=order.id)


@superadmin_required
def superadmin_order_add_model(request, order_id: int):
    """
    Mavjud Zakaz ichiga yana qo'shimcha Model qo'shish.
    """
    order = get_object_or_404(Order, id=order_id)
    if request.method == 'POST':
        product_model_id = request.POST.get('product_model_id')
        product_model = None
        if product_model_id:
            product_model = ProductModel.objects.filter(id=product_model_id).first()

        model_name = request.POST.get('model_name', '').strip()
        model_code = request.POST.get('model_code', '').strip().upper()
        quantity_str = request.POST.get('quantity', '0').strip()
        norm_str = request.POST.get('norm', '').strip()
        try:
            norm = max(1, int(norm_str)) if norm_str else (product_model.daily_norm if product_model else 1000)
        except Exception:
            norm = product_model.daily_norm if product_model else 1000
        checked_operations = request.POST.getlist('selected_operations')

        if not model_name or not model_code or not quantity_str:
            messages.error(request, "Model nomi, kodi va soni to'ldirilishi shart!")
        else:
            try:
                quantity = int(quantity_str)
                with transaction.atomic():
                    article, _ = Article.objects.get_or_create(
                        code=model_code,
                        defaults={'name': model_name}
                    )
                    item, created = OrderItem.objects.update_or_create(
                        order=order,
                        article=article,
                        defaults={'quantity': quantity, 'norm': norm}
                    )
                    seq = 1
                    for op_id in checked_operations:
                        price_val = request.POST.get(f"price_{op_id}", "0").strip()
                        diff_val = request.POST.get(f"diff_{op_id}", "1").strip()
                        try:
                            price = Decimal(price_val)
                        except Exception:
                            price = Decimal("0.00")
                        try:
                            diff = float(diff_val) if diff_val else 1.0
                        except Exception:
                            diff = 1.0
                        op_obj = Operation.objects.filter(id=op_id).first()
                        if op_obj:
                            ArticleOperation.objects.update_or_create(
                                article=article,
                                operation=op_obj,
                                defaults={'price_per_unit': price, 'sequence': seq, 'difficulty': diff}
                            )
                            seq += 1

                    messages.success(request, f"Zakazga yangi '{article.name}' ({quantity} dona, norma: {norm} ball) modeli qo'shildi!")
            except Exception as e:
                messages.error(request, f"Xatolik: {str(e)}")

    return redirect('superadmin_order_detail', order_id=order.id)


@superadmin_required
def superadmin_order_model_edit(request, order_id: int, item_id: int):
    """Model soni (quantity), normasi va nomini tahrirlash"""
    order = get_object_or_404(Order, id=order_id)
    item = get_object_or_404(OrderItem, id=item_id, order=order)
    if request.method == 'POST':
        model_name = request.POST.get('model_name', '').strip()
        quantity_str = request.POST.get('quantity', '').strip()
        norm_str = request.POST.get('norm', '').strip()
        try:
            quantity = int(quantity_str)
            if quantity <= 0:
                raise ValueError("Soni musbat son bo'lishi kerak")
            item.quantity = quantity
            if norm_str:
                try:
                    item.norm = max(1, int(norm_str))
                except Exception:
                    pass
            item.save()
            if model_name:
                item.article.name = model_name
                item.article.save()
            messages.success(request, f"'{item.article.code}' modeli muvaffaqiyatli yangilandi ({item.quantity} dona, norma: {item.norm} ball).")
        except Exception as e:
            messages.error(request, f"Xatolik: {str(e)}")
    return redirect('superadmin_order_detail', order_id=order.id)


@superadmin_required
def superadmin_order_model_delete(request, order_id: int, item_id: int):
    """Modelni zakazdan to'liq o'chirish"""
    order = get_object_or_404(Order, id=order_id)
    item = get_object_or_404(OrderItem, id=item_id, order=order)
    if request.method == 'POST':
        art_code = item.article.code
        
        # 1. Skanerlangan biletlar borligini tekshirish
        scanned_tickets = Ticket.objects.filter(box__order=order, box__article=item.article, status=Ticket.Status.SCANNED)
        if scanned_tickets.exists():
            messages.error(request, f"'{art_code}' modeliga tegishli biletlar allaqachon skanerlangan! Uni o'chirib bo'lmaydi.")
            return redirect('superadmin_order_detail', order_id=order.id)

        # 2. Ushbu modelning skanerlanmagan qutilarini tozalash
        order.boxes.filter(article=item.article).delete()

        # 3. Zakazning asosiy article maydonini tozalash yoki keyingi modelga o'tkazish
        remaining_item = order.items.exclude(id=item.id).first()
        order.article = remaining_item.article if remaining_item else None

        # 4. OrderItem ni o'chirish
        item.delete()

        # 5. Jami zakaz miqdorini yangilash
        new_total = order.items.aggregate(s=Sum('quantity'))['s'] or 0
        order.total_quantity = new_total
        order.save(update_fields=['article', 'total_quantity'])

        messages.success(request, f"'{art_code}' modeli ushbu zakazdan to'liq o'chirildi.")
    return redirect('superadmin_order_detail', order_id=order.id)


@superadmin_required
def superadmin_order_delete(request, order_id: int):
    """Zakazni butunlay o'chirish"""
    order = get_object_or_404(Order, id=order_id)
    if request.method == 'POST':
        scanned_tickets = Ticket.objects.filter(box__order=order, status=Ticket.Status.SCANNED)
        if scanned_tickets.exists():
            messages.error(request, f"'{order.order_number}' zakazida allaqachon skanerlangan biletlar mavjud! Uni o'chirib bo'lmaydi.")
            return redirect('superadmin_order_detail', order_id=order.id)

        order_num = order.order_number
        order.delete()
        messages.success(request, f"'{order_num}' zakazi muvaffaqiyatli o'chirildi.")
        return redirect('superadmin_orders_list')
    return redirect('superadmin_order_detail', order_id=order.id)



@superadmin_required
def superadmin_order_model_update_operation(request, order_id: int, item_id: int):
    """Modeldagi mavjud operatsiyaning dona narxi va ketma-ketligini yangilash"""
    order = get_object_or_404(Order, id=order_id)
    item = get_object_or_404(OrderItem, id=item_id, order=order)
    if request.method == 'POST':
        ao_id = request.POST.get('article_operation_id')
        price_val = request.POST.get('price_per_unit', '').strip()
        sequence_val = request.POST.get('sequence', '').strip()
        diff_val = request.POST.get('difficulty', '').strip()
        
        ao = get_object_or_404(ArticleOperation, id=ao_id, article=item.article)
        try:
            if price_val:
                ao.price_per_unit = Decimal(price_val)
            if sequence_val:
                ao.sequence = int(sequence_val)
            if diff_val:
                ao.difficulty = float(diff_val)
            ao.save()
            messages.success(request, f"'{ao.operation.name}' operatsiyasi ma'lumotlari (narxi: {ao.price_per_unit:,.0f} UZS, qiyinlik: {ao.difficulty_display}) yangilandi.")
        except Exception as e:
            messages.error(request, f"Xatolik: {str(e)}")
    return redirect('superadmin_order_detail', order_id=order.id)


@superadmin_required
def superadmin_order_model_add_operation(request, order_id: int, item_id: int):
    """Modelga qo'shimcha operatsiya biriktirish"""
    order = get_object_or_404(Order, id=order_id)
    item = get_object_or_404(OrderItem, id=item_id, order=order)
    if request.method == 'POST':
        operation_id = request.POST.get('operation_id')
        price_val = request.POST.get('price_per_unit', '0').strip()
        sequence_val = request.POST.get('sequence', '1').strip()
        diff_val = request.POST.get('difficulty', '').strip()
        
        op = get_object_or_404(Operation, id=operation_id)
        try:
            price = Decimal(price_val)
            seq = int(sequence_val) if sequence_val else (item.article.article_operations.count() + 1)
            diff = float(diff_val) if diff_val else getattr(op, 'default_difficulty', 1.0)
            ArticleOperation.objects.update_or_create(
                article=item.article,
                operation=op,
                defaults={'price_per_unit': price, 'sequence': seq, 'difficulty': diff}
            )
            messages.success(request, f"'{item.article.code}' modeliga '{op.name}' operatsiyasi qo'shildi ({price:,.0f} UZS, qiyinlik: {diff:g}).")
        except Exception as e:
            messages.error(request, f"Xatolik: {str(e)}")
    return redirect('superadmin_order_detail', order_id=order.id)


@superadmin_required
def superadmin_order_model_delete_operation(request, order_id: int, item_id: int, ao_id: int):
    """Modeldan biror operatsiyani olib tashlash"""
    order = get_object_or_404(Order, id=order_id)
    item = get_object_or_404(OrderItem, id=item_id, order=order)
    ao = get_object_or_404(ArticleOperation, id=ao_id, article=item.article)
    if request.method == 'POST':
        op_name = ao.operation.name
        ao.delete()
        messages.success(request, f"'{op_name}' operatsiyasi modeldan olib tashlandi.")
    return redirect('superadmin_order_detail', order_id=order.id)


@payroll_admin_required
def superadmin_worker_history(request, worker_id: int):
    """
    Ishchining kunlik normasi, foizi, ishlab topgan sdelshina haqi, 
    100% dan oshganda +30000 bonus va o'sha kuni qilgan barcha operatsiyalari (stikerlari).
    """
    worker = get_object_or_404(Worker, id=worker_id)
    if request.user.role == User.Role.BRANCH_ADMIN and worker.branch != request.user.branch:
        messages.error(request, "Siz faqat o'z filialingizdagi xodimlarning tarixini ko'ra olasiz!")
        return redirect('superadmin_payroll')

    today = timezone.localdate()
    current_tz = timezone.get_current_timezone()

    date_range = request.GET.get('range', 'this_month')
    start_date_str = request.GET.get('start_date', '')
    end_date_str = request.GET.get('end_date', '')

    if date_range == 'today':
        start_date = today
        end_date = today
    elif date_range == 'last_month':
        first_day_this_month = today.replace(day=1)
        last_day_prev_month = first_day_this_month - datetime.timedelta(days=1)
        start_date = last_day_prev_month.replace(day=1)
        end_date = last_day_prev_month
    elif date_range == 'custom' and start_date_str and end_date_str:
        try:
            start_date = datetime.datetime.strptime(start_date_str, "%Y-%m-%d").date()
            end_date = datetime.datetime.strptime(end_date_str, "%Y-%m-%d").date()
        except ValueError:
            start_date = today.replace(day=1)
            end_date = today
    else:  # 'this_month' (default)
        start_date = today.replace(day=1)
        end_date = today
        date_range = 'this_month'

    # Filter tickets
    tickets = worker.tickets.filter(
        status=Ticket.Status.SCANNED,
        scanned_at__date__gte=start_date,
        scanned_at__date__lte=end_date
    ).select_related(
        'article_operation__article__model',
        'article_operation__operation',
        'box__order',
        'scanned_by'
    ).order_by('-scanned_at')

    ticket_dates = sorted(
        list(set(t.scanned_at.astimezone(current_tz).date() for t in tickets)),
        reverse=True
    )

    daily_bonus_amount = getattr(settings, 'DAILY_BONUS_AMOUNT', 0)

    UZ_DAYS = {
        0: 'Dushanba',
        1: 'Seshanba',
        2: 'Chorshanba',
        3: 'Payshanba',
        4: 'Juma',
        5: 'Shanba',
        6: 'Yakshanba'
    }

    daily_history = []
    total_period_units = 0
    total_period_piece_rate = Decimal('0.00')
    total_period_bonus = Decimal('0.00')
    days_with_bonus_count = 0

    for d in ticket_dates:
        d_tickets = [t for t in tickets if t.scanned_at.astimezone(current_tz).date() == d]
        d_units = sum(t.quantity for t in d_tickets)
        d_earned = sum(t.total_amount for t in d_tickets)

        # Multi-model norma foizi: sum((points_model / norm_model) * 100)
        model_stats = {}
        for t in d_tickets:
            ao = t.article_operation
            art = ao.article if ao else None
            pmodel = art.model if art else None
            norm = (pmodel.daily_norm if (pmodel and pmodel.daily_norm) else (art.daily_norm if (art and art.daily_norm) else 1000)) or 1000
            diff = float(ao.difficulty) if (ao and ao.difficulty) else 1.0
            pts = t.quantity * diff
            model_key = f"m_{pmodel.id}" if pmodel else (f"art_{art.id}" if art else "0")
            model_name = pmodel.name if pmodel else (art.name if art else "Noma'lum")

            if model_key not in model_stats:
                model_stats[model_key] = {
                    'name': model_name,
                    'norm': norm,
                    'points': 0.0,
                }
            model_stats[model_key]['points'] += pts

        total_day_pct = Decimal('0.0')
        norms_list = []
        for mk, mdata in model_stats.items():
            if mdata['norm'] > 0:
                pct = (Decimal(str(mdata['points'])) / Decimal(str(mdata['norm']))) * Decimal('100.0')
                total_day_pct += pct
                norms_list.append(f"{mdata['name']} ({mdata['norm']} dona)")

        total_day_pct = round(total_day_pct, 1)

        # Bonus sharti: qat'iy > 100.0% va bonus miqdori > 0 bo'lgandagina (100% bo'lsa hisob emas!)
        has_bonus = (total_day_pct > Decimal('100.0')) and (daily_bonus_amount > 0)
        d_bonus = Decimal(str(daily_bonus_amount)) if has_bonus else Decimal('0.00')

        if has_bonus:
            days_with_bonus_count += 1
            total_period_bonus += d_bonus

        total_day_income = d_earned + d_bonus
        total_period_units += d_units
        total_period_piece_rate += d_earned

        # Operatsiyalar xulosasi
        op_counts = {}
        for t in d_tickets:
            op_name = "Noma'lum"
            if t.article_operation and t.article_operation.operation:
                op_name = t.article_operation.operation.name
            op_counts[op_name] = op_counts.get(op_name, 0) + (t.quantity or 0)
        sorted_ops = sorted(op_counts.items(), key=lambda x: x[1], reverse=True)
        ops_summary = ", ".join(f"{name}: {qty} ta" for name, qty in sorted_ops)
        ops_list = [{'name': name, 'quantity': qty} for name, qty in sorted_ops]

        boxes_count = len(set(t.box_id for t in d_tickets if t.box_id))
        compact_stickers = compact_ticket_ids(d_tickets) if d_tickets else "—"
        ticket_ids_list = [t.stiker_id for t in d_tickets]

        tickets_list = []
        for t in d_tickets:
            tickets_list.append({
                'id': t.id,
                'stiker_code': t.stiker_code or f"ID{t.id}",
                'stiker_id': t.stiker_id,
                'box_number': t.box.box_number if t.box else "—",
                'box_code': t.box.box_code if t.box else "—",
                'order_number': t.box.order.order_number if (t.box and t.box.order) else "—",
                'model_name': t.article_operation.article.model.name if (t.article_operation and t.article_operation.article and t.article_operation.article.model) else (t.article_operation.article.name if (t.article_operation and t.article_operation.article) else "—"),
                'article_name': t.article_operation.article.name if (t.article_operation and t.article_operation.article) else "—",
                'operation_name': t.article_operation.operation.name if (t.article_operation and t.article_operation.operation) else "—",
                'quantity': t.quantity,
                'total_amount': int(t.total_amount) if t.total_amount else 0,
                'total_amount_formatted': f"{int(t.total_amount):,} UZS".replace(",", " ") if t.total_amount else "0 UZS",
                'time': t.scanned_at.astimezone(current_tz).strftime("%H:%M:%S") if t.scanned_at else "—",
                'master': (t.scanned_by.get_full_name() or t.scanned_by.username) if t.scanned_by else "—",
            })

        daily_history.append({
            'date': d,
            'date_str': d.strftime("%d.%m.%Y"),
            'date_iso': d.strftime("%Y-%m-%d"),
            'day_name': UZ_DAYS.get(d.weekday(), ''),
            'units': d_units,
            'ticket_count': len(d_tickets),
            'boxes_count': boxes_count,
            'operations_summary': ops_summary,
            'operations_list': ops_list,
            'compact_stickers': compact_stickers,
            'ticket_ids_list': ticket_ids_list,
            'ticket_ids_str': ", ".join(ticket_ids_list),
            'norm_display': ", ".join(norms_list) if norms_list else "1 000 dona",
            'percentage': float(total_day_pct),
            'percentage_display': f"{total_day_pct:.1f}%",
            'piece_rate': d_earned,
            'piece_rate_formatted': f"{int(d_earned):,} UZS".replace(",", " "),
            'has_bonus': has_bonus,
            'bonus': d_bonus,
            'bonus_formatted': f"+{int(d_bonus):,} UZS".replace(",", " ") if has_bonus else "—",
            'total_income': total_day_income,
            'total_income_formatted': f"{int(total_day_income):,} UZS".replace(",", " "),
            'tickets': tickets_list,
        })

    grand_total_income = total_period_piece_rate + total_period_bonus

    context = {
        'worker': worker,
        'date_range': date_range,
        'start_date': start_date,
        'end_date': end_date,
        'start_date_str': start_date.strftime("%Y-%m-%d"),
        'end_date_str': end_date.strftime("%Y-%m-%d"),
        'daily_history': daily_history,
        'days_worked_count': len(daily_history),
        'total_period_units': total_period_units,
        'total_period_piece_rate': total_period_piece_rate,
        'total_period_bonus': total_period_bonus,
        'days_with_bonus_count': days_with_bonus_count,
        'grand_total_income': grand_total_income,
        'daily_bonus_amount': daily_bonus_amount,
    }
    # TV ekrandagi "Ta'mir" sonining tafsiloti (egasi 2026-12-11): bugungi holat, joriy oy — TV bilan bir xil manba
    from production.repair_stats import open_repairs_for_worker
    open_repairs = open_repairs_for_worker(worker.id)
    context['open_repairs'] = open_repairs
    context['open_repairs_total'] = sum(r['pieces'] for r in open_repairs)
    return render(request, 'superadmin/worker_history.html', context)


@payroll_admin_required
def api_worker_tickets_by_date(request, worker_id: int):
    worker = get_object_or_404(Worker, id=worker_id)
    if request.user.role == User.Role.BRANCH_ADMIN and worker.branch != request.user.branch:
        return JsonResponse({'success': False, 'error': "Ruxsat berilmagan!"}, status=403)

    date_str = request.GET.get('date')
    if not date_str:
        return JsonResponse({'success': False, 'error': 'Sana kiritilmadi'}, status=400)
    try:
        target_date = datetime.datetime.strptime(date_str, "%Y-%m-%d").date()
    except ValueError:
        return JsonResponse({'success': False, 'error': "Sana formati noto'g'ri (YYYY-MM-DD)"}, status=400)

    current_tz = timezone.get_current_timezone()
    tickets = worker.tickets.filter(
        status=Ticket.Status.SCANNED,
        scanned_at__date=target_date
    ).select_related(
        'article_operation__article__model',
        'article_operation__operation',
        'box__order',
        'scanned_by'
    ).order_by('scanned_at')

    # Operatsiyalar xulosasi
    op_counts = {}
    for t in tickets:
        op_name = "Noma'lum"
        if t.article_operation and t.article_operation.operation:
            op_name = t.article_operation.operation.name
        op_counts[op_name] = op_counts.get(op_name, 0) + (t.quantity or 0)
    sorted_ops = sorted(op_counts.items(), key=lambda x: x[1], reverse=True)
    ops_summary = ", ".join(f"{name}: {qty} ta" for name, qty in sorted_ops)
    ops_list = [{'name': name, 'quantity': qty} for name, qty in sorted_ops]

    boxes_count = len(set(t.box_id for t in tickets if t.box_id))
    compact_stickers = compact_ticket_ids(tickets) if tickets else "—"
    ticket_ids = [t.stiker_id for t in tickets]

    items = []
    for t in tickets:
        items.append({
            'id': t.id,
            'stiker_code': t.stiker_code or f"ID{t.id}",
            'stiker_id': t.stiker_id,
            'ticket_code': t.ticket_code,
            'box_number': t.box.box_number if t.box else "—",
            'box_code': t.box.box_code if t.box else "—",
            'order_number': t.box.order.order_number if (t.box and t.box.order) else "—",
            'model_name': t.article_operation.article.model.name if (t.article_operation and t.article_operation.article and t.article_operation.article.model) else (t.article_operation.article.name if (t.article_operation and t.article_operation.article) else "—"),
            'article_name': t.article_operation.article.name if (t.article_operation and t.article_operation.article) else "—",
            'operation_name': t.article_operation.operation.name if (t.article_operation and t.article_operation.operation) else "—",
            'quantity': t.quantity,
            'total_amount': int(t.total_amount) if t.total_amount else 0,
            'total_amount_formatted': f"{int(t.total_amount):,} UZS".replace(",", " ") if t.total_amount else "0 UZS",
            'time': t.scanned_at.astimezone(current_tz).strftime("%H:%M:%S") if t.scanned_at else "—",
            'master': (t.scanned_by.get_full_name() or t.scanned_by.username) if t.scanned_by else "—",
        })

    return JsonResponse({
        'success': True,
        'worker_name': worker.full_name,
        'date': date_str,
        'total_units': sum(t.quantity for t in tickets),
        'total_amount': float(sum(t.total_amount for t in tickets)),
        'count': len(items),
        'boxes_count': boxes_count,
        'compact_stickers': compact_stickers,
        'ticket_ids': ticket_ids,
        'operations_summary': ops_summary,
        'operations_list': ops_list,
        'tickets': items
    })


@payroll_admin_required
def superadmin_payroll_bulk_pay(request):
    """
    Buxgalteriya tabelidan tanlangan bir nechta xodimlarga oylik maoshni guruhlab to'lash (yopish).
    To'langan xodimlarning shu oydagi barcha ochiq biletlari avtomatik muzlatiladi (freeze).
    """
    if request.method != 'POST':
        return redirect('superadmin_payroll')

    worker_ids = request.POST.getlist('selected_worker_ids')
    if request.user.role == User.Role.BRANCH_ADMIN:
        user_branch = request.user.branch or User.Branch.UYCHI
        worker_ids = list(Worker.objects.filter(id__in=worker_ids, branch=user_branch).values_list('id', flat=True))

    import calendar
    year = int(request.POST.get('selected_year', timezone.localdate().year))
    month = int(request.POST.get('selected_month', timezone.localdate().month))
    today = timezone.localdate()
    is_past_month = (year < today.year) or (year == today.year and month < today.month)
    if is_past_month:
        effective_payout_date = datetime.date(year, month, calendar.monthrange(year, month)[1])
    else:
        effective_payout_date = today

    if not worker_ids:
        messages.warning(request, "Hech qanday xodim tanlanmadi!")
        return redirect(f"{reverse('superadmin_payroll')}?year={year}&month={month}")

    paid_count = 0
    total_paid_sum = Decimal('0.00')

    with transaction.atomic():
        for wid in worker_ids:
            try:
                worker = Worker.objects.get(id=wid)
            except Worker.DoesNotExist:
                continue

            month_gross = worker.tickets.filter(
                status=Ticket.Status.SCANNED,
                scanned_at__year=year,
                scanned_at__month=month
            ).aggregate(s=Sum('total_amount'))['s'] or Decimal('0.00')

            payouts = worker.payouts.filter(
                payout_date__year=year,
                payout_date__month=month
            )
            advances = payouts.filter(payout_type=WorkerPayout.PayoutType.ADVANCE).aggregate(s=Sum('amount'))['s'] or Decimal('0.00')
            salaries_paid = payouts.filter(payout_type=WorkerPayout.PayoutType.SALARY).aggregate(s=Sum('amount'))['s'] or Decimal('0.00')

            net_payable = month_gross - advances - salaries_paid

            if net_payable > Decimal('0.00'):
                payout = WorkerPayout.objects.create(
                    worker=worker,
                    amount=net_payable,
                    payout_type=WorkerPayout.PayoutType.SALARY,
                    payout_date=effective_payout_date,
                    note=f"{year}-{month:02d} oylik maoshi to'liq yopildi",
                    created_by=request.user
                )
                paid_count += 1
                total_paid_sum += net_payable

    if paid_count > 0:
        if is_past_month:
            from accounts.freeze_services import start_monthly_freeze_timer
            closing, _ = start_monthly_freeze_timer(year=year, month=month, user=request.user)

            deadline_str = timezone.localtime(closing.freeze_deadline).strftime('%d.%m.%Y %H:%M') if (closing and closing.freeze_deadline) else "7 kun"
            messages.success(
                request, 
                f"Muvaffaqiyatli! {paid_count} nafar xodimga jami {int(total_paid_sum):,} UZS oylik to'landi. "
                f"O'tgan oy ({year}-{month:02d}) uchun 7 kunlik muzlatish taymeri ishga tushdi (Muddati: {deadline_str}).".replace(",", " ")
            )
        else:
            messages.success(
                request,
                f"Muvaffaqiyatli! {paid_count} nafar xodimga jami {int(total_paid_sum):,} UZS oylik to'landi. "
                f"Joriy oy ({year}-{month:02d}) davom etayotgani sababli biletlar faol (muzlatilmagan) holatda saqlandi.".replace(",", " ")
            )
    else:
        messages.info(request, "Tanlangan xodimlarda to'lanishi kerak bo'lgan maosh qoldig'i yo'q.")

    return redirect(f"{reverse('superadmin_payroll')}?year={year}&month={month}")


@payroll_admin_required
def superadmin_start_month_freeze_timer(request):
    """
    Buxgalter qo'lda 'Ushbu oy uchun 7 kunlik taymerni boshlash' tugmasini bosganda chaqiriladi.
    Faqat o'tgan (yakunlangan) oylar uchun ruxsat etiladi!
    """
    if request.method != 'POST':
        return redirect('superadmin_payroll')
    try:
        year = int(request.POST.get('year', timezone.localdate().year))
        month = int(request.POST.get('month', timezone.localdate().month))
    except (ValueError, TypeError):
        year, month = timezone.localdate().year, timezone.localdate().month

    today = timezone.localdate()
    is_past_month = (year < today.year) or (year == today.year and month < today.month)
    if not is_past_month:
        messages.warning(request, "Davom etayotgan joriy oyni muzlatib bo'lmaydi! Faqat o'tgan (yakunlangan) oylarni muzlatish mumkin.")
        return redirect(f"{reverse('superadmin_payroll')}?year={year}&month={month}")

    from accounts.freeze_services import start_monthly_freeze_timer
    closing, started = start_monthly_freeze_timer(year=year, month=month, user=request.user)

    if started:
        deadline_str = timezone.localtime(closing.freeze_deadline).strftime('%d.%m.%Y %H:%M')
        messages.success(
            request,
            f"⏳ {year}-yil {month:02d}-oy uchun 7 kunlik muzlatish taymeri ishga tushirildi! "
            f"Muddati: {deadline_str}. 7 kundan so'ng barcha stikerlar avtomatik muzlatiladi."
        )
    else:
        messages.warning(request, f"Ushbu oy allaqachon muzlatilgan ({closing.get_status_display() if closing else 'FROZEN'})!")

    return redirect(f"{reverse('superadmin_payroll')}?year={year}&month={month}")


@payroll_admin_required
def superadmin_month_freeze_toggle(request):
    """
    Superadmin uchun oyni darhol muzlatish yoki muzdan chiqarish (Manual override).
    Faqat o'tgan (yakunlangan) oylarni muzlatish mumkin!
    """
    if request.method != 'POST':
        return redirect('superadmin_payroll')
    try:
        year = int(request.POST.get('year', timezone.localdate().year))
        month = int(request.POST.get('month', timezone.localdate().month))
    except (ValueError, TypeError):
        year, month = timezone.localdate().year, timezone.localdate().month

    action = request.POST.get('action', 'freeze')  # 'freeze' or 'unfreeze'
    today = timezone.localdate()
    is_past_month = (year < today.year) or (year == today.year and month < today.month)

    if action == 'freeze' and not is_past_month:
        messages.warning(request, "Davom etayotgan joriy oyni muzlatib bo'lmaydi! Faqat o'tgan (yakunlangan) oylarni muzlatish mumkin.")
        return redirect(f"{reverse('superadmin_payroll')}?year={year}&month={month}")

    from accounts.models import MonthlyClosing
    from accounts.freeze_services import freeze_month_tickets, month_bounds, run_in_background, unfreeze_month_tickets
    closing, _ = MonthlyClosing.objects.get_or_create(year=year, month=month)

    # Holat darhol o'zgaradi, stikerlar esa fonda 5000 tadan muzlatiladi / ochiladi — sayt to'xtamaydi
    # (2026-11-11: oktyabrni so'rov ichida bir yo'la muzlatish butun saytni 504 qilgan)
    now = timezone.now()
    month_start, month_end = month_bounds(year, month)
    month_tickets = Ticket.objects.filter(
        status=Ticket.Status.SCANNED, scanned_at__gte=month_start, scanned_at__lt=month_end
    )
    if action == 'freeze':
        cnt = month_tickets.filter(is_frozen=False).count()
        closing.status = MonthlyClosing.Status.FROZEN
        closing.frozen_at = now
        closing.save()
        run_in_background(freeze_month_tickets, year, month, now)
        messages.success(request, f"🔒 {year}-yil {month:02d}-oy muzlatildi: {cnt} ta stiker fonda qulflanmoqda "
                                  f"(bir necha daqiqa, sayt ishlashda davom etadi).")
    else:
        cnt = month_tickets.filter(is_frozen=True).count()
        closing.status = MonthlyClosing.Status.OPEN
        closing.freeze_deadline = None
        closing.frozen_at = None
        closing.save()
        run_in_background(unfreeze_month_tickets, year, month)
        messages.warning(request, f"🔓 {year}-yil {month:02d}-oy muzdan chiqarildi: {cnt} ta stiker fonda ochilmoqda "
                                  f"(bir necha daqiqa, sayt ishlashda davom etadi).")

    return redirect(f"{reverse('superadmin_payroll')}?year={year}&month={month}")


@payroll_admin_required
def superadmin_ticket_freeze_toggle(request):
    """
    Xodimning tanlangan oy bo'yicha biletlarini qo'lda qulflash (freeze) yoki ochish (unfreeze).
    """
    if request.method == 'POST':
        worker_id = request.POST.get('worker_id')
        year = int(request.POST.get('year', timezone.localdate().year))
        month = int(request.POST.get('month', timezone.localdate().month))
        action_type = request.POST.get('action_type', 'freeze')  # 'freeze' yoki 'unfreeze'

        today = timezone.localdate()
        is_past_month = (year < today.year) or (year == today.year and month < today.month)
        if action_type == 'freeze' and not is_past_month:
            messages.warning(request, "Davom etayotgan joriy oy biletlarini muzlatib bo'lmaydi! Faqat o'tgan oylarni muzlatish mumkin.")
            return redirect(f"{reverse('superadmin_payroll')}?year={year}&month={month}")

        worker = get_object_or_404(Worker, id=worker_id)
        if request.user.role == User.Role.BRANCH_ADMIN and worker.branch != request.user.branch:
            messages.error(request, "Siz faqat o'z filialingizdagi xodimlar stikerlarini boshqara olasiz!")
            return redirect('superadmin_payroll')

        tickets_qs = worker.tickets.filter(
            status=Ticket.Status.SCANNED,
            scanned_at__year=year,
            scanned_at__month=month
        )

        if action_type == 'freeze':
            cnt = tickets_qs.filter(is_frozen=False).update(
                is_frozen=True,
                frozen_at=timezone.now()
            )
            messages.success(request, f"🔒 {worker.full_name}: {cnt} ta bilet muzlatildi (qulflondi).")
        else:
            cnt = tickets_qs.filter(is_frozen=True).update(
                is_frozen=False,
                frozen_at=None,
                frozen_payout=None
            )
            messages.warning(request, f"🔓 {worker.full_name}: {cnt} ta bilet muzdan chiqarildi (ochildi).")

        return redirect(f"{reverse('superadmin_payroll')}?year={year}&month={month}")

    return redirect('superadmin_payroll')


@superadmin_required
def superadmin_recalculate_unfrozen_tickets(request):
    """
    Tizimdagi barcha biletlarni operatsiyalarning eng so'nggi narxlari bilan
    to'liq qayta hisoblash (re-sync). Faqat Super Admin huquqi bilan bajariladi.
    Avval o'tgan barcha oylar to'liq muzlatiladi, shunda faqat joriy oydagi biletlar yangilanadi!
    """
    if request.method == 'POST':
        from accounts.freeze_services import auto_freeze_past_months, check_and_apply_freeze_timers
        auto_freeze_past_months()
        check_and_apply_freeze_timers()

        total_updated = 0
        for ao in ArticleOperation.objects.all():
            cnt = ao.sync_price_to_tickets()
            total_updated += cnt

        messages.success(
            request,
            f"✓ Muvaffaqiyatli! Barcha muzlatilmagan biletlar operatsiyalarning eng so'nggi narxlariga tekshirildi: "
            f"{total_updated} ta biletning narxi yangilandi (qolganlari allaqachon to'g'ri narxda edi). "
            f"O'tgan oylardagi muzlatilgan stikerlar daxlsiz saqlandi."
        )

        year = request.POST.get('year')
        month = request.POST.get('month')
        if year and month:
            return redirect(f"{reverse('superadmin_payroll')}?year={year}&month={month}")
        return redirect('superadmin_payroll')

    return redirect('superadmin_payroll')


@superadmin_required
def superadmin_update_worker_branch(request):
    """
    Super Admin (HQ) xodimning ish joyini (Filialini) HQ yoki Uychiga o'zgartirishi uchun.
    """
    if request.method == 'POST':
        worker_id = request.POST.get('worker_id')
        new_branch = request.POST.get('branch', '').strip().upper()
        worker = get_object_or_404(Worker, id=worker_id)
        if new_branch in User.Branch.values:
            worker.branch = new_branch
            worker.save(update_fields=['branch'])
            if worker.user:
                worker.user.branch = new_branch
                worker.user.save(update_fields=['branch'])
            msg = f"✓ {worker.full_name} ({worker.worker_id}) ning filiali '{worker.get_branch_display()}' ga o'zgartirildi."
            messages.success(request, msg)
            return JsonResponse({
                'status': 'ok',
                'branch': worker.branch,
                'branch_display': worker.get_branch_display(),
                'message': msg,
            })
        else:
            return JsonResponse({
                'status': 'error',
                'message': "Noto'g'ri filial tanlandi!"
            }, status=400)
    return JsonResponse({'status': 'error', 'message': 'Invalid method'}, status=405)


# ==============================================================================
# SIFAT NAZORATI (OTK): BRAK / NUQSON SABABLARI SHABLONLARI BOSHQARUVI
# ==============================================================================

@superadmin_required
def superadmin_defect_reasons(request):
    """
    Super Admin uchun Sifat Nazorati (OTK) brak sabablari shablonlari ro'yxati va filtrlash.
    """
    search_q = request.GET.get('q', '').strip()
    category_filter = request.GET.get('category', '').strip()
    defect_type_filter = request.GET.get('defect_type', '').strip()
    status_filter = request.GET.get('status', '').strip()

    qs = DefectReason.objects.all()

    if search_q:
        qs = qs.filter(
            Q(name__icontains=search_q) |
            Q(code__icontains=search_q) |
            Q(description__icontains=search_q)
        )

    if category_filter and category_filter in DefectReason.Category.values:
        qs = qs.filter(category=category_filter)

    if defect_type_filter and defect_type_filter in DefectReason.DefectType.values:
        qs = qs.filter(defect_type=defect_type_filter)

    if status_filter == 'active':
        qs = qs.filter(is_active=True)
    elif status_filter == 'inactive':
        qs = qs.filter(is_active=False)

    defect_reasons = qs.order_by('order', 'id')

    total_count = DefectReason.objects.count()
    active_count = DefectReason.objects.filter(is_active=True).count()
    repairable_count = DefectReason.objects.filter(defect_type__in=[DefectReason.DefectType.REPAIRABLE, DefectReason.DefectType.BOTH]).count()
    non_repairable_count = DefectReason.objects.filter(defect_type__in=[DefectReason.DefectType.NON_REPAIRABLE, DefectReason.DefectType.BOTH]).count()

    context = {
        'control_setting': ControlSetting.get_settings(),
        'defect_reasons': defect_reasons,
        'total_count': total_count,
        'active_count': active_count,
        'repairable_count': repairable_count,
        'non_repairable_count': non_repairable_count,
        'search_q': search_q,
        'category_filter': category_filter,
        'defect_type_filter': defect_type_filter,
        'status_filter': status_filter,
        'categories': DefectReason.Category.choices,
        'defect_types': DefectReason.DefectType.choices,
    }
    return render(request, 'superadmin/defect_reasons.html', context)


@superadmin_required
def superadmin_toggle_require_all_operations_scanned(request):
    """
    Qutini qabul qilishda barcha operatsiyalar skanerlangan bo'lishi shartligi qoidasini yoqish/o'chirish
    """
    if request.method == 'POST':
        setting = ControlSetting.get_settings()
        setting.require_all_operations_scanned = not setting.require_all_operations_scanned
        setting.updated_by = request.user
        setting.save(update_fields=['require_all_operations_scanned', 'updated_by', 'updated_at'])

        is_ajax = (
            request.headers.get('x-requested-with') == 'XMLHttpRequest' or
            request.headers.get('X-Requested-With') == 'XMLHttpRequest' or
            request.META.get('HTTP_X_REQUESTED_WITH') == 'XMLHttpRequest' or
            'application/json' in request.META.get('HTTP_ACCEPT', '')
        )
        if is_ajax:
            return JsonResponse({
                'status': 'OK',
                'success': True,
                'require_all_operations_scanned': setting.require_all_operations_scanned,
                'message': "Qat'iy qabul qilish qoidasi muvaffaqiyatli yangilandi."
            })

        status_text = "yoqildi (Qat'iy nazorat)" if setting.require_all_operations_scanned else "o'chirildi (Erkin qabul qilish)"
        messages.success(request, f"✓ Qutini qabul qilishda barcha operatsiyalar skanerlangan bo'lishi talabi {status_text}.")
        return redirect('superadmin_defect_reasons')

    return redirect('superadmin_defect_reasons')


@superadmin_required
def superadmin_update_otk_daily_norm(request):
    """
    OTK nazoratchisi uchun kunlik normani (jami tekshirilgan: 1-sort + 2-sort + ta'mir) saqlash.
    """
    next_url = (request.POST.get('next') or request.GET.get('next') or '').strip()
    is_safe_next = next_url.startswith('/') and not next_url.startswith('//')

    if request.method == 'POST':
        raw_val = request.POST.get('otk_daily_norm', '').strip()
        is_ajax = (
            request.headers.get('x-requested-with') == 'XMLHttpRequest' or
            request.headers.get('X-Requested-With') == 'XMLHttpRequest' or
            request.META.get('HTTP_X_REQUESTED_WITH') == 'XMLHttpRequest' or
            'application/json' in request.META.get('HTTP_ACCEPT', '')
        )
        try:
            norm_val = int(raw_val)
            if norm_val < 0 or norm_val > 100000:
                raise ValueError("Out of range")
        except (ValueError, TypeError):
            err_msg = "OTK kunlik normasi 0 dan 100000 gacha butun son bo'lishi kerak."
            if is_ajax:
                return JsonResponse({'status': 'ERROR', 'success': False, 'message': err_msg}, status=400)
            messages.error(request, err_msg)
            return redirect(next_url if is_safe_next else 'superadmin_defect_reasons')

        setting = ControlSetting.get_settings()
        setting.otk_daily_norm = norm_val
        setting.updated_by = request.user
        setting.save(update_fields=['otk_daily_norm', 'updated_by', 'updated_at'])

        ok_msg = (
            f"✓ OTK nazoratchisi kunlik normasi {norm_val} dona qilib belgilandi."
            if norm_val > 0 else
            "✓ OTK kunlik normasi o'chirildi (0 dona)."
        )
        if is_ajax:
            return JsonResponse({
                'status': 'OK',
                'success': True,
                'otk_daily_norm': setting.otk_daily_norm,
                'message': ok_msg,
            })

        messages.success(request, ok_msg)
        return redirect(next_url if is_safe_next else 'superadmin_defect_reasons')

    return redirect(next_url if is_safe_next else 'superadmin_defect_reasons')


@superadmin_required
def superadmin_defect_reason_create(request):
    """
    Yangi brak sababi shablonini yaratish
    """
    if request.method == 'POST':
        name = request.POST.get('name', '').strip()
        code = request.POST.get('code', '').strip().upper()
        category = request.POST.get('category', DefectReason.Category.SEWING)
        defect_type = request.POST.get('defect_type', DefectReason.DefectType.REPAIRABLE)
        description = request.POST.get('description', '').strip()
        is_active = request.POST.get('is_active') in ['1', 'true', 'on', True]

        try:
            order = int(request.POST.get('order', 1) or 1)
        except (ValueError, TypeError):
            order = 1

        if not name:
            messages.error(request, "Brak sababi nomi kiritilishi shart!")
            return redirect('superadmin_defect_reasons')

        if code and DefectReason.objects.filter(code=code).exists():
            messages.error(request, f"'{code}' kodi bilan shablon allaqachon mavjud!")
            return redirect('superadmin_defect_reasons')

        reason = DefectReason.objects.create(
            name=name,
            code=code,
            category=category,
            defect_type=defect_type,
            description=description,
            order=order,
            is_active=is_active,
            created_by=request.user
        )
        messages.success(request, f"✓ '{reason.name}' shabloni yaratildi (Kod: {reason.code}).")
        return redirect('superadmin_defect_reasons')

    return redirect('superadmin_defect_reasons')


@superadmin_required
def superadmin_defect_reason_edit(request, reason_id):
    """
    Mavjud brak sababi shablonini tahrirlash
    """
    reason = get_object_or_404(DefectReason, id=reason_id)

    if request.method == 'POST':
        name = request.POST.get('name', '').strip()
        code = request.POST.get('code', '').strip().upper()
        category = request.POST.get('category', reason.category)
        defect_type = request.POST.get('defect_type', reason.defect_type)
        description = request.POST.get('description', '').strip()
        is_active = request.POST.get('is_active') in ['1', 'true', 'on', True]

        try:
            order = int(request.POST.get('order', reason.order) or 1)
        except (ValueError, TypeError):
            order = reason.order

        if not name:
            messages.error(request, "Brak sababi nomi bo'sh bo'lishi mumkin emas!")
            return redirect('superadmin_defect_reasons')

        if code and DefectReason.objects.filter(code=code).exclude(id=reason.id).exists():
            messages.error(request, f"'{code}' kodi boshqa shablonda ishlatilgan!")
            return redirect('superadmin_defect_reasons')

        reason.name = name
        if code:
            reason.code = code
        reason.category = category
        reason.defect_type = defect_type
        reason.description = description
        reason.order = order
        reason.is_active = is_active
        reason.save()

        messages.success(request, f"✓ '{reason.name}' ({reason.code}) shabloni muvaffaqiyatli yangilandi.")
        return redirect('superadmin_defect_reasons')

    return redirect('superadmin_defect_reasons')


@superadmin_required
def superadmin_defect_reason_toggle(request, reason_id):
    """
    Shablonni faol / nofaol holatini almashtirish (toggle)
    """
    if request.method == 'POST':
        reason = get_object_or_404(DefectReason, id=reason_id)
        reason.is_active = not reason.is_active
        reason.save(update_fields=['is_active', 'updated_at'])

        if request.headers.get('x-requested-with') == 'XMLHttpRequest' or 'application/json' in request.META.get('HTTP_ACCEPT', ''):
            return JsonResponse({
                'status': 'OK',
                'id': reason.id,
                'is_active': reason.is_active,
                'message': f"'{reason.name}' holati yangilandi."
            })

        status_text = "faollashtirildi" if reason.is_active else "nofaol qilindi"
        messages.success(request, f"✓ '{reason.name}' shabloni {status_text}.")
        return redirect('superadmin_defect_reasons')

    return redirect('superadmin_defect_reasons')


@superadmin_required
def superadmin_defect_reason_delete(request, reason_id):
    """
    Shablonni o'chirish
    """
    if request.method == 'POST':
        reason = get_object_or_404(DefectReason, id=reason_id)
        name = reason.name
        code = reason.code
        reason.delete()
        messages.success(request, f"✓ '{name}' ({code}) shabloni o'chirildi.")
        return redirect('superadmin_defect_reasons')

    return redirect('superadmin_defect_reasons')


@superadmin_required
def superadmin_defect_reason_seed_defaults(request):
    """
    Trikotaj / Tikuvchilik fabrikasi uchun standart brak sabablari shablonlarini avtomatik yuklash.
    """
    if request.method == 'POST':
        default_templates = [
            {
                'name': "Chok qiyshiq yoki to'lqinsimon",
                'code': "BRK-001",
                'category': DefectReason.Category.SEWING,
                'defect_type': DefectReason.DefectType.REPAIRABLE,
                'order': 1,
                'description': "Tikuv chizig'i standart bo'yicha to'g'ri emas, qiyshaygan yoki to'lqinlanib qolgan."
            },
            {
                'name': "Chok qadami tashlab ketgan (propusk)",
                'code': "BRK-002",
                'category': DefectReason.Category.SEWING,
                'defect_type': DefectReason.DefectType.REPAIRABLE,
                'order': 2,
                'description': "Igna ipni ilmasdan o'tib ketgan, chok orasida bo'shliq hosil bo'lgan."
            },
            {
                'name': "Ip uzilgan yoki tortilib qolgan",
                'code': "BRK-003",
                'category': DefectReason.Category.SEWING,
                'defect_type': DefectReason.DefectType.REPAIRABLE,
                'order': 3,
                'description': "Chok ipi uzilgan, tarangligi noto'g'ri (juda qattiq yoki bo'sh)."
            },
            {
                'name': "Detallar simmetriyasi buzilgan",
                'code': "BRK-004",
                'category': DefectReason.Category.SEWING,
                'defect_type': DefectReason.DefectType.REPAIRABLE,
                'order': 4,
                'description': "O'ng va chap tomon (yeng, cho'ntak, yoqa) o'lchami yoki joylashuvi teng emas."
            },
            {
                'name': "Cho'ntak yoki yoqa qiyshiq o'rnatilgan",
                'code': "BRK-005",
                'category': DefectReason.Category.SEWING,
                'defect_type': DefectReason.DefectType.REPAIRABLE,
                'order': 5,
                'description': "Belgilangan andaza chizig'iga mos kelmaydigan burchak ostida tikilgan."
            },
            {
                'name': "Mato ignadan yoki pichoqdan teshilgan",
                'code': "BRK-006",
                'category': DefectReason.Category.FABRIC,
                'defect_type': DefectReason.DefectType.NON_REPAIRABLE,
                'order': 6,
                'description': "Bichuv pichog'i yoki noto'g'ri igna tufayli mato tolalari kesilib teshilgan."
            },
            {
                'name': "Mato rangida dog' yoki yog' izlari",
                'code': "BRK-007",
                'category': DefectReason.Category.IRONING,
                'defect_type': DefectReason.DefectType.REPAIRABLE,
                'order': 7,
                'description': "Mashina moyi, kir yoki boshqa dog'lar tushgan (yuvish yoki kimyoviy tozalash talab qilinadi)."
            },
            {
                'name': "O'lcham / Razmer mos kelmaydi",
                'code': "BRK-008",
                'category': DefectReason.Category.CUTTING,
                'defect_type': DefectReason.DefectType.NON_REPAIRABLE,
                'order': 8,
                'description': "Bichuv andazasi xato kesilgan yoki noto'g'ri razmer detallari birlashtirilgan."
            },
            {
                'name': "Furnitura / Tugma noto'g'ri qadalgan",
                'code': "BRK-009",
                'category': DefectReason.Category.ACCESSORY,
                'defect_type': DefectReason.DefectType.REPAIRABLE,
                'order': 9,
                'description': "Tugma, zamok (molniya) yoki knopka noto'g'ri o'rnatilgan yoki ishlamaydi."
            },
            {
                'name': "Mato to'qilishi yoki rang tuslanishi (xomashyo nuqsoni)",
                'code': "BRK-010",
                'category': DefectReason.Category.FABRIC,
                'defect_type': DefectReason.DefectType.NON_REPAIRABLE,
                'order': 10,
                'description': "Xomashyo nuqsoni: mato to'qilishidagi chiziqlar yoki rang ohangining tafovuti."
            }
        ]

        created_count = 0
        for item in default_templates:
            if not DefectReason.objects.filter(Q(code=item['code']) | Q(name=item['name'])).exists():
                DefectReason.objects.create(
                    name=item['name'],
                    code=item['code'],
                    category=item['category'],
                    defect_type=item['defect_type'],
                    order=item['order'],
                    description=item['description'],
                    is_active=True,
                    created_by=request.user
                )
                created_count += 1

        if created_count > 0:
            messages.success(request, f"✓ {created_count} ta standart namuna shablonlari muvaffaqiyatli yuklandi.")
        else:
            messages.info(request, "Barcha standart shablonlar allaqachon mavjud.")

        return redirect('superadmin_defect_reasons')

    return redirect('superadmin_defect_reasons')


_UZ_MONTHS = {
    1: "Yanvar", 2: "Fevral", 3: "Mart", 4: "Aprel", 5: "May", 6: "Iyun",
    7: "Iyul", 8: "Avgust", 9: "Sentabr", 10: "Oktabr", 11: "Noyabr", 12: "Dekabr",
}


def _parse_balance_month(raw_value):
    val = (raw_value or '').strip()
    if not val or val == 'all':
        return None
    parts = val.split('-')
    if len(parts) != 2 or not (parts[0].isdigit() and parts[1].isdigit()):
        return None
    year, month = int(parts[0]), int(parts[1])
    if 2020 <= year <= 2100 and 1 <= month <= 12:
        return (year, month)
    return None


def _format_uz_month(year, month):
    return f"{_UZ_MONTHS.get(month, month)} {year}"


def _get_balance_available_months():
    """Skanerlangan biletlar mavjud bo'lgan oylar va ularning umumiy sarflangan summasi (yangi -> eski)."""
    tz = timezone.get_current_timezone()
    rows = (
        Ticket.objects.filter(status=Ticket.Status.SCANNED, scanned_at__isnull=False)
        .exclude(box__status=Box.Status.CANCELLED)
        .exclude(box__order__is_new_flow=True, box__order__status__in=[Order.Status.DRAFT, Order.Status.CANCELLED])
        .order_by()
        .annotate(month_dt=TruncMonth('scanned_at', tzinfo=tz))
        .values('month_dt')
        .annotate(
            total_money=Sum('total_amount'),
            orders_cnt=Count('box__order_id', distinct=True),
        )
        .order_by('-month_dt')
    )
    by_ym = {}
    for row in rows:
        m_dt = row['month_dt']
        if not m_dt:
            continue
        if hasattr(m_dt, 'tzinfo') and m_dt.tzinfo is not None:
            m_dt = timezone.localtime(m_dt, tz)
        ym = (m_dt.year, m_dt.month)
        prev = by_ym.get(ym)
        money_val = float(row['total_money'] or 0.0)
        cnt_val = int(row['orders_cnt'] or 0)
        if prev:
            prev['total_money'] += money_val
            prev['orders_cnt'] += cnt_val
        else:
            by_ym[ym] = {'total_money': money_val, 'orders_cnt': cnt_val}

    today = timezone.localdate()
    by_ym.setdefault((today.year, today.month), {'total_money': 0.0, 'orders_cnt': 0})

    result = []
    for (year, month) in sorted(by_ym.keys(), reverse=True):
        info = by_ym[(year, month)]
        money_round = round(info['total_money'])
        result.append({
            'value': f"{year:04d}-{month:02d}",
            'label': _format_uz_month(year, month),
            'total_money': money_round,
            'total_money_fmt': f"{money_round:,.0f}".replace(",", " "),
            'orders_cnt': info['orders_cnt'],
        })
    return result


def _build_orders_balance_data(orders_qs, month_tuple=None):
    """
    Zakazlar va ularning har bir modeli (Artikul) kesimida balans hisob-kitobi:
    1. cut_qty: Shu modelga jami nechta kesildi (CuttingBatchItem real/effective soni yoki faol qutilar soni)
    2. patok_qty: Patokdagi qutilardan hali dazmol bo'lmaganlarining soni
    3. dazmol_qty: Dazmoldan o'tgan shu modelning umumiy (yoki tanlangan oydagi) soni
    4. unit_price: 1 ta ish summasi (modelning faol operatsiyalari narxi yig'indisi)
    5. total_sum: Shu patokka kirgan hamma ishga qancha pul sarflandi (skanerlangan biletlar summasi — umumiy yoki tanlangan oy)
    """
    is_monthly = month_tuple is not None
    selected_month = ""
    selected_month_label = "Barcha vaqt"
    month_start = month_end = None

    order_ids = list(orders_qs.values_list('id', flat=True))

    if is_monthly:
        sel_year, sel_month = month_tuple
        selected_month = f"{sel_year:04d}-{sel_month:02d}"
        selected_month_label = _format_uz_month(sel_year, sel_month)
        from accounts.freeze_services import month_bounds
        month_start, month_end = month_bounds(sel_year, sel_month)
        if order_ids:
            order_ids = list(
                Ticket.objects.filter(
                    box__order_id__in=order_ids,
                    status=Ticket.Status.SCANNED,
                    scanned_at__gte=month_start,
                    scanned_at__lt=month_end,
                )
                .exclude(box__status=Box.Status.CANCELLED)
                .order_by()
                .values_list('box__order_id', flat=True)
                .distinct()
            )
            orders_qs = orders_qs.filter(id__in=order_ids) if order_ids else orders_qs.none()

    # 1. Dazmol operatsiyalari ID lari
    from production.daily_dazmol import main_dazmol_operation_ids
    dazmol_op_ids = main_dazmol_operation_ids()   # faqat yakuniy "DAZMOL"

    # 2. Kesilgan son (CuttingBatchItem bo'yicha: Meto tasdiqlagan real_quantity yoki kesim quantity)
    cut_batch_map = {}
    if order_ids:
        for row in (
            CuttingBatchItem.objects.filter(batch__order_item__order_id__in=order_ids)
            .annotate(eff_qty=Coalesce('real_quantity', 'quantity'))
            .values('batch__order_item__order_id', 'batch__order_item__article_id')
            .annotate(s=Sum('eff_qty'))
        ):
            key = (row['batch__order_item__order_id'], row['batch__order_item__article_id'])
            cut_batch_map[key] = int(row['s'] or 0)

    # 3. Kamida 1 ta bileti skanerlangan faol qutilar va Dazmoldan o'tgan faol qutilar
    scanned_box_ids = set()
    dazmol_box_ids = set()
    month_dazmol_box_ids = set()
    box_ticket_art_map = {}

    if order_ids:
        scanned_box_ids = set(
            Ticket.objects.filter(
                box__order_id__in=order_ids,
                status=Ticket.Status.SCANNED,
            )
            .exclude(box__status=Box.Status.CANCELLED)
            .values_list('box_id', flat=True)
        )
        if dazmol_op_ids:
            dazmol_box_ids = set(
                Ticket.objects.filter(
                    box__order_id__in=order_ids,
                    status=Ticket.Status.SCANNED,
                    article_operation__operation_id__in=dazmol_op_ids,
                )
                .exclude(box__status=Box.Status.CANCELLED)
                .values_list('box_id', flat=True)
            )
            if is_monthly:
                month_dazmol_box_ids = set(
                    Ticket.objects.filter(
                        box__order_id__in=order_ids,
                        status=Ticket.Status.SCANNED,
                        article_operation__operation_id__in=dazmol_op_ids,
                        scanned_at__gte=month_start,
                        scanned_at__lt=month_end,
                    )
                    .exclude(box__status=Box.Status.CANCELLED)
                    .values_list('box_id', flat=True)
                )
        for row in (
            Ticket.objects.filter(
                box__order_id__in=order_ids,
                box__article_id__isnull=True,
                box__cutting_batch_item__isnull=True,
                box__order__article_id__isnull=True,
            )
            .values('box_id', 'article_operation__article_id')
            .distinct()
        ):
            if row['box_id'] not in box_ticket_art_map and row['article_operation__article_id']:
                box_ticket_art_map[row['box_id']] = row['article_operation__article_id']

    # 4. Faol qutilar bo'yicha:
    # - active_box_map: jami faol qutilardagi son
    # - patok_box_map: patokka kirgan, lekin HALI DAZMOL BO'LMAGAN qutilardagi son
    # - dazmol_map / month_dazmol_map: dazmoldan o'tgan qutilardagi son
    active_box_map = {}
    patok_box_map = {}
    dazmol_map = {}
    month_dazmol_map = {}

    if order_ids:
        active_boxes = (
            Box.objects.filter(order_id__in=order_ids)
            .exclude(status=Box.Status.CANCELLED)
            .annotate(
                eff_article_id=Coalesce(
                    'article_id',
                    'cutting_batch_item__batch__order_item__article_id',
                    'order__article_id',
                ),
                batch_dispatch_status=F('cutting_batch_item__batch__dispatch_status'),
            )
            .values('id', 'order_id', 'eff_article_id', 'quantity', 'status', 'is_received_by_patok', 'batch_dispatch_status')
        )
        for b in active_boxes:
            art_id = b['eff_article_id'] or box_ticket_art_map.get(b['id'])
            if not art_id:
                continue
            key = (b['order_id'], art_id)
            qty = int(b['quantity'] or 0)
            active_box_map[key] = active_box_map.get(key, 0) + qty

            box_id = b['id']
            if box_id in dazmol_box_ids:
                dazmol_map[key] = dazmol_map.get(key, 0) + qty
            else:
                in_patok = (
                    box_id in scanned_box_ids
                    or b['is_received_by_patok']
                    or b['batch_dispatch_status'] == CuttingBatch.DispatchStatus.ACCEPTED
                    or b['status'] in (Box.Status.IN_PROGRESS, Box.Status.COMPLETED)
                )
                if in_patok:
                    patok_box_map[key] = patok_box_map.get(key, 0) + qty
            if is_monthly and box_id in month_dazmol_box_ids:
                month_dazmol_map[key] = month_dazmol_map.get(key, 0) + qty

    # 5. Har bir buyurtma va artikul bo'yicha chevarlarga sarflangan jami summa (order_id, article_id)
    earned_money_map = {}
    month_money_map = {}
    if order_ids:
        for row in (
            Ticket.objects.filter(
                box__order_id__in=order_ids,
                status=Ticket.Status.SCANNED,
            )
            .exclude(box__status=Box.Status.CANCELLED)
            .order_by()
            .values('box__order_id', 'article_operation__article_id')
            .annotate(s=Sum('total_amount'))
        ):
            earned_money_map[(row['box__order_id'], row['article_operation__article_id'])] = float(row['s'] or 0.0)

        if is_monthly:
            for row in (
                Ticket.objects.filter(
                    box__order_id__in=order_ids,
                    status=Ticket.Status.SCANNED,
                    scanned_at__gte=month_start,
                    scanned_at__lt=month_end,
                )
                .exclude(box__status=Box.Status.CANCELLED)
                .order_by()
                .values('box__order_id', 'article_operation__article_id')
                .annotate(s=Sum('total_amount'))
            ):
                month_money_map[(row['box__order_id'], row['article_operation__article_id'])] = float(row['s'] or 0.0)

    # 6. 1 dona mahsulotning sdelshina narxi (barcha faol operatsiyalar summasi)
    unit_price_map = {}
    for row in ArticleOperation.objects.filter(is_active=True).values('article_id').annotate(s=Sum('price_per_unit')):
        unit_price_map[row['article_id']] = float(row['s'] or 0.0)

    orders_data = []
    grand_cut_total = 0
    grand_patok_total = 0
    grand_dazmol_total = 0
    grand_all_time_dazmol = 0
    grand_sum_total = 0
    grand_all_time_sum = 0

    for idx, order in enumerate(orders_qs, start=1):
        articles_data = []
        seen_art_ids = set()

        order_items = list(order.items.all())
        if order_items:
            for it in order_items:
                art = it.article
                if art.id not in seen_art_ids:
                    seen_art_ids.add(art.id)
                    articles_data.append({
                        'article_id': art.id,
                        'article_code': art.code,
                        'article_name': art.name,
                        'model_name': art.model.name if art.model else "",
                        'plan_qty': it.quantity,
                    })
        elif order.article:
            art = order.article
            seen_art_ids.add(art.id)
            articles_data.append({
                'article_id': art.id,
                'article_code': art.code,
                'article_name': art.name,
                'model_name': art.model.name if art.model else "",
                'plan_qty': order.total_quantity,
            })

        extra_art_ids = set(
            [aid for (oid, aid) in cut_batch_map.keys() if oid == order.id and aid and aid not in seen_art_ids] +
            [aid for (oid, aid) in active_box_map.keys() if oid == order.id and aid and aid not in seen_art_ids] +
            [aid for (oid, aid) in earned_money_map.keys() if oid == order.id and aid and aid not in seen_art_ids]
        )
        if extra_art_ids:
            for extra_art in Article.objects.filter(id__in=extra_art_ids).select_related('model'):
                seen_art_ids.add(extra_art.id)
                articles_data.append({
                    'article_id': extra_art.id,
                    'article_code': extra_art.code,
                    'article_name': extra_art.name,
                    'model_name': extra_art.model.name if extra_art.model else "",
                    'plan_qty': 0,
                })

        if not articles_data:
            articles_data.append({
                'article_id': None,
                'article_code': "—",
                'article_name': "Model biriktirilmagan",
                'model_name': "",
                'plan_qty': order.total_quantity,
            })

        order_cut_sum = 0
        order_patok_sum = 0
        order_dazmol_sum = 0
        order_all_time_dazmol_sum = 0
        order_money_sum = 0
        order_all_time_money_sum = 0

        rows = []
        for a in articles_data:
            art_id = a['article_id']
            key = (order.id, art_id)
            cut_qty = max(cut_batch_map.get(key, 0), active_box_map.get(key, 0)) if art_id else 0
            patok_qty = patok_box_map.get(key, 0) if art_id else 0
            all_time_dazmol_qty = dazmol_map.get(key, 0) if art_id else 0
            unit_price = unit_price_map.get(art_id, 0.0) if art_id else 0.0
            all_time_sum = round(earned_money_map.get(key, 0.0)) if art_id else 0

            if is_monthly:
                dazmol_qty = month_dazmol_map.get(key, 0) if art_id else 0
                total_sum = round(month_money_map.get(key, 0.0)) if art_id else 0
                if total_sum == 0 and dazmol_qty == 0:
                    continue
            else:
                dazmol_qty = all_time_dazmol_qty
                total_sum = all_time_sum

            progress_pct = round((all_time_dazmol_qty / cut_qty) * 100, 1) if cut_qty > 0 else (100.0 if all_time_dazmol_qty > 0 else 0.0)

            order_cut_sum += cut_qty
            order_patok_sum += patok_qty
            order_dazmol_sum += dazmol_qty
            order_all_time_dazmol_sum += all_time_dazmol_qty
            order_money_sum += total_sum
            order_all_time_money_sum += all_time_sum

            rows.append({
                'article_code': a['article_code'],
                'article_name': a['article_name'],
                'model_name': a['model_name'],
                'cut_qty': cut_qty,
                'cut_qty_fmt': f"{cut_qty:,}".replace(",", " "),
                'patok_qty': patok_qty,
                'patok_qty_fmt': f"{patok_qty:,}".replace(",", " "),
                'dazmol_qty': dazmol_qty,
                'dazmol_qty_fmt': f"{dazmol_qty:,}".replace(",", " "),
                'all_time_dazmol_qty': all_time_dazmol_qty,
                'all_time_dazmol_qty_fmt': f"{all_time_dazmol_qty:,}".replace(",", " "),
                'unit_price': unit_price,
                'unit_price_fmt': f"{unit_price:,.0f}".replace(",", " "),
                'total_sum': total_sum,
                'total_sum_fmt': f"{total_sum:,.0f}".replace(",", " "),
                'all_time_sum': all_time_sum,
                'all_time_sum_fmt': f"{all_time_sum:,.0f}".replace(",", " "),
                'progress_pct': progress_pct,
                'share_pct': 0.0,
            })

        if is_monthly and not rows:
            continue

        if is_monthly:
            rows.sort(key=lambda r: (r['total_sum'], r['dazmol_qty']), reverse=True)

        order_progress_pct = round((order_all_time_dazmol_sum / order_cut_sum) * 100, 1) if order_cut_sum > 0 else 0.0

        grand_cut_total += order_cut_sum
        grand_patok_total += order_patok_sum
        grand_dazmol_total += order_dazmol_sum
        grand_all_time_dazmol += order_all_time_dazmol_sum
        grand_sum_total += order_money_sum
        grand_all_time_sum += order_all_time_money_sum

        client_display = order.client_name or (order.customer.name if order.customer else "") or "Buyurtmachi ko'rsatilmagan"

        orders_data.append({
            'index': idx,
            'order': order,
            'client_display': client_display,
            'articles_count': len(rows),
            'rowspan': len(rows) + 1,  # Qatorlar soni: barcha artikullar + 1 ta buyurtma jami qatori
            'first_row': rows[0] if rows else None,
            'other_rows': rows[1:] if len(rows) > 1 else [],
            'all_rows': rows,
            'order_cut_sum': order_cut_sum,
            'order_cut_sum_fmt': f"{order_cut_sum:,}".replace(",", " "),
            'order_patok_sum': order_patok_sum,
            'order_patok_sum_fmt': f"{order_patok_sum:,}".replace(",", " "),
            'order_dazmol_sum': order_dazmol_sum,
            'order_dazmol_sum_fmt': f"{order_dazmol_sum:,}".replace(",", " "),
            'order_all_time_dazmol_sum': order_all_time_dazmol_sum,
            'order_all_time_dazmol_sum_fmt': f"{order_all_time_dazmol_sum:,}".replace(",", " "),
            'order_money_sum': order_money_sum,
            'order_money_sum_fmt': f"{order_money_sum:,.0f}".replace(",", " "),
            'order_all_time_money_sum': order_all_time_money_sum,
            'order_all_time_money_sum_fmt': f"{order_all_time_money_sum:,.0f}".replace(",", " "),
            'order_progress_pct': order_progress_pct,
            'order_share_pct': 0.0,
        })

    if is_monthly:
        orders_data.sort(key=lambda o: (o['order_money_sum'], o['order_dazmol_sum']), reverse=True)
        for new_idx, o in enumerate(orders_data, start=1):
            o['index'] = new_idx
            o['first_row'] = o['all_rows'][0] if o['all_rows'] else None
            o['other_rows'] = o['all_rows'][1:] if len(o['all_rows']) > 1 else []
            o['rowspan'] = len(o['all_rows']) + 1

    models_agg = {}
    for o in orders_data:
        o['order_share_pct'] = round((o['order_money_sum'] / grand_sum_total) * 100, 1) if grand_sum_total > 0 else 0.0
        ord_num = f"#{o['order'].order_number}"
        for r in o['all_rows']:
            r['share_pct'] = round((r['total_sum'] / grand_sum_total) * 100, 1) if grand_sum_total > 0 else 0.0
            if is_monthly and r['total_sum'] == 0 and r['dazmol_qty'] == 0:
                continue
            label = r['model_name'] or r['article_name']
            entry = models_agg.setdefault(label, {
                'model_label': label,
                'money_sum': 0,
                'all_time_money_sum': 0,
                'dazmol_qty': 0,
                'articles_count': 0,
                'orders_list': [],
            })
            entry['money_sum'] += r['total_sum']
            entry['all_time_money_sum'] += r['all_time_sum']
            entry['dazmol_qty'] += r['dazmol_qty']
            entry['articles_count'] += 1
            if ord_num not in entry['orders_list']:
                entry['orders_list'].append(ord_num)

    models_breakdown = sorted(
        models_agg.values(),
        key=lambda m: (m['money_sum'], m['dazmol_qty']),
        reverse=True,
    )
    max_model_money = max((m['money_sum'] for m in models_breakdown), default=0)
    for m in models_breakdown:
        m['money_sum_fmt'] = f"{m['money_sum']:,.0f}".replace(",", " ")
        m['all_time_money_sum_fmt'] = f"{m['all_time_money_sum']:,.0f}".replace(",", " ")
        m['dazmol_qty_fmt'] = f"{m['dazmol_qty']:,}".replace(",", " ")
        m['share_pct'] = round((m['money_sum'] / grand_sum_total) * 100, 1) if grand_sum_total > 0 else 0.0
        m['bar_pct'] = round((m['money_sum'] / max_model_money) * 100, 1) if max_model_money > 0 else 0.0

    grand_progress_pct = round((grand_all_time_dazmol / grand_cut_total) * 100, 1) if grand_cut_total > 0 else 0.0

    return {
        'orders_data': orders_data,
        'models_breakdown': models_breakdown,
        'is_monthly': is_monthly,
        'selected_month': selected_month,
        'selected_month_label': selected_month_label,
        'grand_cut_total': grand_cut_total,
        'grand_cut_total_fmt': f"{grand_cut_total:,}".replace(",", " "),
        'grand_patok_total': grand_patok_total,
        'grand_patok_total_fmt': f"{grand_patok_total:,}".replace(",", " "),
        'grand_dazmol_total': grand_dazmol_total,
        'grand_dazmol_total_fmt': f"{grand_dazmol_total:,}".replace(",", " "),
        'grand_all_time_dazmol': grand_all_time_dazmol,
        'grand_all_time_dazmol_fmt': f"{grand_all_time_dazmol:,}".replace(",", " "),
        'grand_sum_total': grand_sum_total,
        'grand_sum_total_fmt': f"{grand_sum_total:,.0f}".replace(",", " "),
        'grand_all_time_sum': grand_all_time_sum,
        'grand_all_time_sum_fmt': f"{grand_all_time_sum:,.0f}".replace(",", " "),
        'grand_progress_pct': grand_progress_pct,
        'total_orders_count': len(orders_data),
    }


@superadmin_required
def superadmin_orders_balance(request):
    """
    Zakazlar Balansi:
    Har bir buyurtma va undagi modellar (artikullar) kesimida:
    - Kesildi (Shu modelga nechta kesilgani)
    - Patokdagi son (Patokdagi qutilardan hali dazmol bo'lmaganlari soni)
    - Dazmoldan o'tgan son (Dazmoldan o'tgan shu modelning umumiy yoki oylik soni)
    - 1 ta ish summasi (To'liq tikuv sdelshina summasi)
    - Sarflangan summa (Shu patokka kirgan hamma ishga chevarlar uchun qancha pul sarflangani)
    """
    search_query = request.GET.get('q', '').strip()
    status_filter = request.GET.get('status', '').strip()
    month_tuple = _parse_balance_month(request.GET.get('month', ''))

    orders_qs = Order.objects.exclude(
        is_new_flow=True, status__in=[Order.Status.DRAFT, Order.Status.CANCELLED]
    ).select_related('customer', 'article__model').prefetch_related(
        'items__article__model'
    ).order_by('-created_at')

    if search_query:
        orders_qs = orders_qs.filter(
            Q(order_number__icontains=search_query) |
            Q(client_name__icontains=search_query) |
            Q(customer__name__icontains=search_query) |
            Q(items__article__code__icontains=search_query) |
            Q(items__article__name__icontains=search_query) |
            Q(article__code__icontains=search_query) |
            Q(article__name__icontains=search_query)
        ).distinct()

    if status_filter:
        orders_qs = orders_qs.filter(status=status_filter)

    context = _build_orders_balance_data(orders_qs, month_tuple=month_tuple)
    available_months = _get_balance_available_months()
    base_params = {}
    if search_query:
        base_params['q'] = search_query
    if status_filter:
        base_params['status'] = status_filter
    export_params = dict(base_params)
    if context['selected_month']:
        export_params['month'] = context['selected_month']

    context.update({
        'search_query': search_query,
        'status_filter': status_filter,
        'available_months': available_months,
        'base_filter_query': urlencode(base_params),
        'export_query_string': urlencode(export_params),
    })
    return render(request, 'superadmin/orders_balance.html', context)


@superadmin_required
def superadmin_orders_balance_export_excel(request):
    """
    Zakazlar Balansi jadvalini Excel (.xlsx) formatida eksport qilish (oylik va modellar kesimi bilan)
    """
    import openpyxl
    from openpyxl.styles import Font, PatternFill, Alignment, Border, Side
    from openpyxl.utils import get_column_letter

    search_query = request.GET.get('q', '').strip()
    status_filter = request.GET.get('status', '').strip()
    month_tuple = _parse_balance_month(request.GET.get('month', ''))

    orders_qs = Order.objects.exclude(
        is_new_flow=True, status__in=[Order.Status.DRAFT, Order.Status.CANCELLED]
    ).select_related('customer', 'article__model').prefetch_related(
        'items__article__model'
    ).order_by('-created_at')

    if search_query:
        orders_qs = orders_qs.filter(
            Q(order_number__icontains=search_query) |
            Q(client_name__icontains=search_query) |
            Q(customer__name__icontains=search_query) |
            Q(items__article__code__icontains=search_query) |
            Q(items__article__name__icontains=search_query) |
            Q(article__code__icontains=search_query) |
            Q(article__name__icontains=search_query)
        ).distinct()

    if status_filter:
        orders_qs = orders_qs.filter(status=status_filter)

    balance_data = _build_orders_balance_data(orders_qs, month_tuple=month_tuple)
    orders_data = balance_data['orders_data']
    is_monthly = balance_data['is_monthly']

    wb = openpyxl.Workbook()
    ws = wb.active
    ws.title = "Zakazlar Balansi"

    title_font = Font(name="Calibri", size=16, bold=True, color="1E293B")
    subtitle_font = Font(name="Calibri", size=10, italic=True, color="64748B")
    header_font = Font(name="Calibri", size=11, bold=True, color="FFFFFF")
    header_fill = PatternFill(start_color="1E293B", end_color="1E293B", fill_type="solid")
    subtotal_font = Font(name="Calibri", size=11, bold=True, color="0F172A")
    subtotal_fill = PatternFill(start_color="FEF3C7", end_color="FEF3C7", fill_type="solid")
    grand_font = Font(name="Calibri", size=12, bold=True, color="FFFFFF")
    grand_fill = PatternFill(start_color="0F172A", end_color="0F172A", fill_type="solid")
    thin_border = Border(
        left=Side(style='thin', color='CBD5E1'),
        right=Side(style='thin', color='CBD5E1'),
        top=Side(style='thin', color='CBD5E1'),
        bottom=Side(style='thin', color='CBD5E1')
    )

    if is_monthly:
        last_col_letter = "J"
        total_cols = 10
        title_text = f"TERRY JAR — ZAKAZLAR BALANSI (OYLIK KESIM: {balance_data['selected_month_label'].upper()})"
        headers = [
            "№", "ZAKAZ + NOMERI", "MODEL / ARTIKUL", "KESILDI (DONA)",
            "PATOKDAGI SON (DAZMOL BO'LMAGAN)", "SHU OYDA DAZMOL",
            "1 TA ISH SUMMASI (UZS)", "SHU OYDA SARFLANGAN (UZS)",
            "UMUMIY SARFLANGAN (UZS)", "OYLIK ULUSH (%)",
        ]
    else:
        last_col_letter = "I"
        total_cols = 9
        title_text = "TERRY JAR — ZAKAZLAR BALANSI VA ISHLAB CHIQARISH HISOBOTI"
        headers = [
            "№", "ZAKAZ + NOMERI", "MODEL / ARTIKUL", "KESILDI (DONA)",
            "PATOKDAGI SON (DAZMOL BO'LMAGAN)", "DAZMOLDAN O'TGAN SON",
            "1 TA ISH SUMMASI (UZS)", "SARFLANGAN SUMMA (UZS)", "BAJARILISH (%)",
        ]

    ws.merge_cells(f"A1:{last_col_letter}1")
    ws["A1"] = title_text
    ws["A1"].font = title_font
    ws["A1"].alignment = Alignment(horizontal="center", vertical="center")

    ws.merge_cells(f"A2:{last_col_letter}2")
    ws["A2"] = f"Eksport qilingan vaqt: {timezone.localtime().strftime('%d.%m.%Y %H:%M')}"
    ws["A2"].font = subtitle_font
    ws["A2"].alignment = Alignment(horizontal="center", vertical="center")

    ws.row_dimensions[4].height = 28
    for col_idx, h_text in enumerate(headers, start=1):
        cell = ws.cell(row=4, column=col_idx, value=h_text)
        cell.font = header_font
        cell.fill = header_fill
        cell.alignment = Alignment(horizontal="center", vertical="center", wrap_text=True)
        cell.border = thin_border

    current_row = 5

    for o in orders_data:
        order = o['order']
        start_row = current_row

        for row in o['all_rows']:
            ws.cell(row=current_row, column=3, value=f"{row['article_code']} - {row['article_name']}").border = thin_border
            ws.cell(row=current_row, column=4, value=row['cut_qty']).border = thin_border
            ws.cell(row=current_row, column=5, value=row['patok_qty']).border = thin_border
            ws.cell(row=current_row, column=6, value=row['dazmol_qty']).border = thin_border
            ws.cell(row=current_row, column=7, value=row['unit_price']).border = thin_border
            ws.cell(row=current_row, column=8, value=row['total_sum']).border = thin_border
            if is_monthly:
                ws.cell(row=current_row, column=9, value=row['all_time_sum']).border = thin_border
                ws.cell(row=current_row, column=10, value=f"{row['share_pct']}%").border = thin_border
            else:
                ws.cell(row=current_row, column=9, value=f"{row['progress_pct']}%").border = thin_border

            for num_col in ([4, 5, 6, 7, 8, 9] if is_monthly else [4, 5, 6, 7, 8]):
                ws.cell(row=current_row, column=num_col).number_format = '#,##0'
            ws.cell(row=current_row, column=total_cols).alignment = Alignment(horizontal="center")

            current_row += 1

        end_row = current_row - 1
        ws.cell(row=start_row, column=1, value=o['index']).border = thin_border
        ws.cell(row=start_row, column=2, value=f"#{order.order_number} ({o['client_display']})").border = thin_border
        if end_row > start_row:
            ws.merge_cells(start_row=start_row, start_column=1, end_row=end_row, end_column=1)
            ws.merge_cells(start_row=start_row, start_column=2, end_row=end_row, end_column=2)
        ws.cell(row=start_row, column=1).alignment = Alignment(horizontal="center", vertical="center")
        ws.cell(row=start_row, column=2).alignment = Alignment(horizontal="left", vertical="center")

        # Subtotal row for Order
        ws.cell(row=current_row, column=1, value="").border = thin_border
        ws.cell(row=current_row, column=2, value="").border = thin_border
        ws.cell(row=current_row, column=3, value=f"#{order.order_number} JAMI:").border = thin_border
        ws.cell(row=current_row, column=4, value=o['order_cut_sum']).border = thin_border
        ws.cell(row=current_row, column=5, value=o['order_patok_sum']).border = thin_border
        ws.cell(row=current_row, column=6, value=o['order_dazmol_sum']).border = thin_border
        ws.cell(row=current_row, column=7, value="").border = thin_border
        ws.cell(row=current_row, column=8, value=o['order_money_sum']).border = thin_border
        if is_monthly:
            ws.cell(row=current_row, column=9, value=o['order_all_time_money_sum']).border = thin_border
            ws.cell(row=current_row, column=10, value=f"{o['order_share_pct']}%").border = thin_border
        else:
            ws.cell(row=current_row, column=9, value=f"{o['order_progress_pct']}%").border = thin_border

        for c_idx in range(1, total_cols + 1):
            c = ws.cell(row=current_row, column=c_idx)
            c.font = subtotal_font
            c.fill = subtotal_fill
            if c_idx in ([4, 5, 6, 8, 9] if is_monthly else [4, 5, 6, 8]):
                c.number_format = '#,##0'
            if c_idx == total_cols:
                c.alignment = Alignment(horizontal="center")

        current_row += 1

    # Grand Total row
    ws.cell(row=current_row, column=1, value="").border = thin_border
    ws.cell(row=current_row, column=2, value="").border = thin_border
    ws.cell(row=current_row, column=3, value="UMUMIY FABRIKA JAMI:").border = thin_border
    ws.cell(row=current_row, column=4, value=balance_data['grand_cut_total']).border = thin_border
    ws.cell(row=current_row, column=5, value=balance_data['grand_patok_total']).border = thin_border
    ws.cell(row=current_row, column=6, value=balance_data['grand_dazmol_total']).border = thin_border
    ws.cell(row=current_row, column=7, value="—").border = thin_border
    ws.cell(row=current_row, column=8, value=balance_data['grand_sum_total']).border = thin_border
    if is_monthly:
        ws.cell(row=current_row, column=9, value=balance_data['grand_all_time_sum']).border = thin_border
        ws.cell(row=current_row, column=10, value="100.0%" if balance_data['grand_sum_total'] > 0 else "0.0%").border = thin_border
    else:
        ws.cell(row=current_row, column=9, value=f"{balance_data['grand_progress_pct']}%").border = thin_border

    for c_idx in range(1, total_cols + 1):
        c = ws.cell(row=current_row, column=c_idx)
        c.font = grand_font
        c.fill = grand_fill
        if c_idx in ([4, 5, 6, 8, 9] if is_monthly else [4, 5, 6, 8]):
            c.number_format = '#,##0'
        if c_idx == total_cols:
            c.alignment = Alignment(horizontal="center")

    for col in ws.columns:
        max_len = max(len(str(cell.value or '')) for cell in col)
        col_letter = get_column_letter(col[0].column)
        ws.column_dimensions[col_letter].width = max(max_len + 3, 12)
    ws.column_dimensions['A'].width = 6
    ws.column_dimensions['B'].width = 24
    ws.column_dimensions['C'].width = 32

    if is_monthly:
        ws_m = wb.create_sheet("Modellar kesimi")
        ws_m.merge_cells("A1:G1")
        ws_m["A1"] = f"TERRY JAR — MODELLAR KESIMIDA SARFLANGAN PUL ({balance_data['selected_month_label'].upper()})"
        ws_m["A1"].font = title_font
        ws_m["A1"].alignment = Alignment(horizontal="center", vertical="center")

        ws_m.merge_cells("A2:G2")
        ws_m["A2"] = f"Eksport qilingan vaqt: {timezone.localtime().strftime('%d.%m.%Y %H:%M')}"
        ws_m["A2"].font = subtitle_font
        ws_m["A2"].alignment = Alignment(horizontal="center", vertical="center")

        m_headers = ["№", "MODEL", "ZAKAZLAR", "ARTIKULLAR SONI", "SHU OYDA DAZMOL", "SHU OYDA SARFLANGAN (UZS)", "ULUSH (%)"]
        ws_m.row_dimensions[4].height = 28
        for col_idx, h_text in enumerate(m_headers, start=1):
            c = ws_m.cell(row=4, column=col_idx, value=h_text)
            c.font = header_font
            c.fill = header_fill
            c.alignment = Alignment(horizontal="center", vertical="center", wrap_text=True)
            c.border = thin_border

        m_row = 5
        total_articles = 0
        for m_idx, m in enumerate(balance_data['models_breakdown'], start=1):
            total_articles += m['articles_count']
            ws_m.cell(row=m_row, column=1, value=m_idx).border = thin_border
            ws_m.cell(row=m_row, column=1).alignment = Alignment(horizontal="center")
            ws_m.cell(row=m_row, column=2, value=m['model_label']).border = thin_border
            ws_m.cell(row=m_row, column=3, value=", ".join(m['orders_list'])).border = thin_border
            ws_m.cell(row=m_row, column=4, value=m['articles_count']).border = thin_border
            ws_m.cell(row=m_row, column=5, value=m['dazmol_qty']).border = thin_border
            ws_m.cell(row=m_row, column=6, value=m['money_sum']).border = thin_border
            ws_m.cell(row=m_row, column=7, value=f"{m['share_pct']}%").border = thin_border
            for num_col in (4, 5, 6):
                ws_m.cell(row=m_row, column=num_col).number_format = '#,##0'
            ws_m.cell(row=m_row, column=7).alignment = Alignment(horizontal="center")
            m_row += 1

        ws_m.cell(row=m_row, column=1, value="").border = thin_border
        ws_m.cell(row=m_row, column=2, value="UMUMIY JAMI:").border = thin_border
        ws_m.cell(row=m_row, column=3, value="").border = thin_border
        ws_m.cell(row=m_row, column=4, value=total_articles).border = thin_border
        ws_m.cell(row=m_row, column=5, value=balance_data['grand_dazmol_total']).border = thin_border
        ws_m.cell(row=m_row, column=6, value=balance_data['grand_sum_total']).border = thin_border
        ws_m.cell(row=m_row, column=7, value="100.0%" if balance_data['grand_sum_total'] > 0 else "0.0%").border = thin_border
        for c_idx in range(1, 8):
            c = ws_m.cell(row=m_row, column=c_idx)
            c.font = grand_font
            c.fill = grand_fill
            if c_idx in (4, 5, 6):
                c.number_format = '#,##0'
            if c_idx == 7:
                c.alignment = Alignment(horizontal="center")

        for col in ws_m.columns:
            max_len = max(len(str(cell.value or '')) for cell in col)
            ws_m.column_dimensions[get_column_letter(col[0].column)].width = max(max_len + 3, 14)
        ws_m.column_dimensions['A'].width = 6
        ws_m.column_dimensions['B'].width = 30
        ws_m.column_dimensions['C'].width = 24

    file_suffix = balance_data['selected_month'] if is_monthly else timezone.localdate().isoformat()
    response = HttpResponse(content_type='application/vnd.openxmlformats-officedocument.spreadsheetml.sheet')
    response['Content-Disposition'] = f'attachment; filename="Zakazlar_Balansi_{file_suffix}.xlsx"'
    wb.save(response)
    return response





