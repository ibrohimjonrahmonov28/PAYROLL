from datetime import date, datetime, time
import calendar
from django.shortcuts import render, get_object_or_404
from django.http import JsonResponse
from django.urls import reverse
from django.utils import timezone
from django.db.models import Sum, Count, Max, F, FloatField, ExpressionWrapper, Value, Q
from django.db.models.functions import Coalesce
from production.models import Ticket, OrderItem, Operation, OperationGroupItem, ArticleOperation, Article
from production.services import get_patok_code, get_patok_name, parse_patok_number
from production.daily_dazmol import compute_daily_dazmol, get_day_window, main_dazmol_operation_ids
from production.repair_stats import attach_repair_counts
from accounts.models import Worker, User
from django.core.cache import cache


MAX_SCREENS = 40


def calculate_quvvat_color_info(quvvat: float):
    """Patok quvvati foizi bo'yicha rang va stil parametrlarini qaytarish"""
    if quvvat < 60.0:
        return {
            'color': 'red',
            'color_class': 'text-rose-400 glow-rose',
            'badge_bg': 'bg-rose-500/20 text-rose-400 border border-rose-500/30',
            'dot_color': 'bg-rose-500',
        }
    elif quvvat < 85.0:
        return {
            'color': 'amber',
            'color_class': 'text-amber-400 glow-amber',
            'badge_bg': 'bg-amber-500/20 text-amber-400 border border-amber-500/30',
            'dot_color': 'bg-amber-500',
        }
    elif quvvat < 100.0:
        return {
            'color': 'emerald',
            'color_class': 'text-emerald-400 glow-emerald',
            'badge_bg': 'bg-emerald-500/20 text-emerald-400 border border-emerald-500/30',
            'dot_color': 'bg-emerald-400',
        }
    else:
        return {
            'color': 'cyan',
            'color_class': 'text-cyan-300 glow-cyan',
            'badge_bg': 'bg-cyan-500/20 text-cyan-300 border border-cyan-500/30',
            'dot_color': 'bg-cyan-400',
        }


def calculate_screen_aniqlik(screen_number: int, patok_scans):
    """
    Ushbu patokka kirgan pastallar/biletlar qaysi narxlar shabloniga (OperationGroup) ulanganligini aniqlash.
    Operatsiyalar qiyinligi yig'indisi olinadi.
    Agar 2-3 xil shablonga ulangan bo'lsa:
      - Mutlaq ko'pchilik nima qilingan bo'lsa (eng ko'p skanerlangan shablon), o'shaning qiyinlik yig'indisi olinadi.
      - Agar teng bo'lib qolsa, o'rta arifmetik qilinadi va butun qilib yaxlitlanadi.
    """
    grp_stats = list(patok_scans.filter(
        article_operation__article__operation_group__isnull=False
    ).values('article_operation__article__operation_group_id').annotate(
        cnt=Count('id')
    ))

    art_stats = list(patok_scans.filter(
        article_operation__article__operation_group__isnull=True,
        article_operation__article__isnull=False
    ).values('article_operation__article_id').annotate(
        cnt=Count('id')
    ))

    # Agar bugun hali skan qilinmagan bo'lsa, ushbu ekranning oxirgi skanlaridan olamiz
    if not grp_stats and not art_stats:
        recent_ids = list(Ticket.objects.filter(
            screen_number=screen_number,
            status=Ticket.Status.SCANNED
        ).order_by('-scanned_at').values_list('id', flat=True)[:300])
        if recent_ids:
            recent_scans = Ticket.objects.filter(id__in=recent_ids)
            grp_stats = list(recent_scans.filter(
                article_operation__article__operation_group__isnull=False
            ).values('article_operation__article__operation_group_id').annotate(
                cnt=Count('id')
            ))
            art_stats = list(recent_scans.filter(
                article_operation__article__operation_group__isnull=True,
                article_operation__article__isnull=False
            ).values('article_operation__article_id').annotate(
                cnt=Count('id')
            ))

    if not grp_stats and not art_stats:
        return 0

    group_diffs = {}
    if grp_stats:
        grp_ids = [s['article_operation__article__operation_group_id'] for s in grp_stats]
        group_diffs = {
            row['group_id']: float(row['diff_sum'] or 0.0)
            for row in OperationGroupItem.objects.filter(
                group_id__in=grp_ids,
                is_active=True
            ).values('group_id').annotate(
                diff_sum=Sum(Coalesce(F('difficulty'), Value(1.0)))
            )
        }

    art_diffs = {}
    if art_stats:
        art_ids = [s['article_operation__article_id'] for s in art_stats]
        art_diffs = {
            row['article_id']: float(row['diff_sum'] or 0.0)
            for row in ArticleOperation.objects.filter(
                article_id__in=art_ids,
                is_active=True
            ).values('article_id').annotate(
                diff_sum=Sum(Coalesce(F('difficulty'), Value(1.0)))
            )
        }

    candidates = []
    for s in grp_stats:
        gid = s['article_operation__article__operation_group_id']
        diff = group_diffs.get(gid, 0.0)
        candidates.append({'cnt': s['cnt'], 'diff': diff})

    for s in art_stats:
        aid = s['article_operation__article_id']
        diff = art_diffs.get(aid, 0.0)
        candidates.append({'cnt': s['cnt'], 'diff': diff})

    if not candidates:
        return 0

    max_cnt = max(c['cnt'] for c in candidates)
    top_candidates = [c for c in candidates if c['cnt'] == max_cnt]

    if len(top_candidates) == 1:
        chosen_diff = top_candidates[0]['diff']
        return int(chosen_diff) if chosen_diff.is_integer() else round(chosen_diff, 2)
    else:
        avg_diff = sum(c['diff'] for c in top_candidates) / len(top_candidates)
        return int(round(avg_diff))


def get_screen_data(screen_number: int, target_date=None, preloaded=None):
    if target_date is None:
        target_date = timezone.localdate()

    tz = timezone.get_current_timezone()
    day_start = timezone.make_aware(datetime.combine(target_date, time.min), tz)
    day_end = timezone.make_aware(datetime.combine(target_date, time.max), tz)

    if preloaded is not None:
        worker_latest_screen = preloaded['worker_latest_screen']
        dazmol_op_ids = preloaded['dazmol_op_ids']
    else:
        # Bugun faol bo'lgan barcha xodimlarning oxirgi skanerlangan patokini aniqlash
        all_today_scans = Ticket.objects.filter(
            status=Ticket.Status.SCANNED,
            scanned_at__range=(day_start, day_end),
            worker__isnull=False
        ).values('worker_id', 'screen_number', 'scanned_at').order_by('scanned_at')

        worker_latest_screen = {}
        for scan in all_today_scans:
            worker_latest_screen[scan['worker_id']] = scan['screen_number']

        # Dazmol operatsiyalari ID lari
        dazmol_op_ids = main_dazmol_operation_ids()   # faqat yakuniy "DAZMOL"

    # Ushbu ekranga oxirgi stikeri to'g'ri kelgan xodimlar
    screen_worker_ids = [w_id for w_id, s_num in worker_latest_screen.items() if s_num == screen_number]

    # Overview sahifasi uchun faol bo'lmagan bo'sh patoklarda ortiqcha SQL so'rov yubormaslik
    if preloaded is not None and not screen_worker_ids and screen_number not in preloaded.get('active_screens', set()):
        quvvat_info = calculate_quvvat_color_info(0.0)
        return {
            'screen_number': screen_number,
            'screen_code': get_patok_code(screen_number),
            'screen_name': get_patok_name(screen_number),
            'patok_code': get_patok_code(screen_number),
            'patok_name': get_patok_name(screen_number),
            'date_str': target_date.strftime("%d.%m.%Y"),
            'workers': [],
            'grand_total_earnings': 0,
            'grand_total_earnings_formatted': "0",
            'grand_total_units': 0,
            'dazmol_units': 0,
            'units_label': "Tayyor:",
            'aniqlik': 0,
            'davomat': 0,
            'foiz': 0.0,
            'avg_screen_kpi': 0.0,
            'patok_kpi': 0.0,
            'patok_quvvati': 0.0,
            'quvvat_color': quvvat_info['color'],
            'quvvat_color_class': quvvat_info['color_class'],
            'quvvat_badge_bg': quvvat_info['badge_bg'],
            'active_workers_count': 0,
            'all_screens_list': list(range(1, MAX_SCREENS + 1)),
        }

    # Ushbu patokda bugun skanerlangan barcha biletlar
    patok_scans = Ticket.objects.filter(
        status=Ticket.Status.SCANNED,
        scanned_at__range=(day_start, day_end)
    ).filter(
        Q(screen_number=screen_number) | (Q(worker_id__in=screen_worker_ids) if screen_worker_ids else Q(pk__in=[]))
    )

    aniqlik = calculate_screen_aniqlik(screen_number, patok_scans)

    # Bugun dazmoldan o'tgan mahsulotlar soni
    if dazmol_op_ids:
        dazmol_qs = Ticket.objects.filter(
            Q(screen_number=screen_number) | (Q(worker_id__in=screen_worker_ids) if screen_worker_ids else Q(pk__in=[])),
            status=Ticket.Status.SCANNED,
            scanned_at__range=(day_start, day_end),
            article_operation__operation_id__in=dazmol_op_ids
        )
        dazmol_units = dazmol_qs.aggregate(s=Sum('quantity'))['s'] or 0
    else:
        dazmol_units = 0

    if not screen_worker_ids:
        quvvat_info = calculate_quvvat_color_info(0.0)
        return {
            'screen_number': screen_number,
            'screen_code': get_patok_code(screen_number),
            'screen_name': get_patok_name(screen_number),
            'patok_code': get_patok_code(screen_number),
            'patok_name': get_patok_name(screen_number),
            'date_str': target_date.strftime("%d.%m.%Y"),
            'workers': [],
            'grand_total_earnings': 0,
            'grand_total_earnings_formatted': "0",
            'grand_total_units': dazmol_units,
            'dazmol_units': dazmol_units,
            'units_label': "Dazmol:" if dazmol_units > 0 else "Tayyor:",
            'aniqlik': aniqlik,
            'davomat': 0,
            'foiz': 0.0,
            'avg_screen_kpi': 0.0,
            'patok_kpi': 0.0,
            'patok_quvvati': 0.0,
            'quvvat_color': quvvat_info['color'],
            'quvvat_color_class': quvvat_info['color_class'],
            'quvvat_badge_bg': quvvat_info['badge_bg'],
            'active_workers_count': 0,
            'all_screens_list': list(range(1, MAX_SCREENS + 1)),
        }

    # Ushbu xodimlarning bugungi barcha skanerlangan biletlari
    tickets = Ticket.objects.filter(
        worker_id__in=screen_worker_ids,
        status=Ticket.Status.SCANNED,
        scanned_at__range=(day_start, day_end)
    )

    # OrderItem lardan faqat bugun ishlangan tegishli order larning normasini olish (butun bazani emas!)
    order_ids = list(tickets.values_list('box__order_id', flat=True).distinct())
    order_item_norms = {
        (oi['order_id'], oi['article_id']): oi['norm']
        for oi in OrderItem.objects.filter(order_id__in=order_ids).values('order_id', 'article_id', 'norm')
    }

    points_expr = ExpressionWrapper(
        F('quantity') * Coalesce(F('article_operation__difficulty'), Value(1.0)),
        output_field=FloatField()
    )

    # Har bir model bo'yicha guruhlash
    model_stats = tickets.values(
        'worker__id',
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
    )

    worker_models_dict = {}
    for item in model_stats:
        w_id = item['worker__id']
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
                'orders': set(),
            }

        worker_models_dict[w_id][m_key]['units'] += units
        worker_models_dict[w_id][m_key]['points'] += pts
        if ord_num:
            worker_models_dict[w_id][m_key]['orders'].add(ord_num)

    worker_models_map = {}
    for w_id, m_dict in worker_models_dict.items():
        worker_models_map[w_id] = []
        for m_key, m_info in m_dict.items():
            norm = m_info['norm']
            pts = round(m_info['points'], 1)
            pts_display = int(pts) if pts.is_integer() else pts
            pct = round((pts / norm) * 100, 1) if norm > 0 else 0.0
            orders_str = ", ".join(sorted(m_info['orders']))

            worker_models_map[w_id].append({
                'model_code': m_info['model_code'],
                'model_name': m_info['model_name'],
                'order_number': orders_str,
                'units': m_info['units'],
                'points': pts_display,
                'norm': norm,
                'ratio_str': f"{pts_display}/{norm}",
                'percentage': pct,
            })

    # Har bir xodim bo'yicha umumiy agregatsiya
    worker_stats = tickets.values(
        'worker__id',
        'worker__worker_id',
        'worker__first_name',
        'worker__last_name'
    ).annotate(
        total_units=Sum('quantity'),
        total_earnings=Sum('total_amount'),
        ticket_count=Count('id'),
        last_scan=Max('scanned_at')
    )

    worker_ids = [stat['worker__id'] for stat in worker_stats]
    # Joriy oy bo'yicha har bir xodimning jami hisoblangan oylik maoshi (Index-friendly datetime range)
    _, last_day = calendar.monthrange(target_date.year, target_date.month)
    month_start = timezone.make_aware(datetime.combine(date(target_date.year, target_date.month, 1), time.min), tz)
    month_end = timezone.make_aware(datetime.combine(date(target_date.year, target_date.month, last_day), time.max), tz)

    month_stats = Ticket.objects.filter(
        worker_id__in=worker_ids,
        status=Ticket.Status.SCANNED,
        scanned_at__range=(month_start, month_end)
    ).values('worker_id').annotate(
        month_earnings=Sum('total_amount')
    )
    month_earnings_map = {item['worker_id']: (item['month_earnings'] or 0) for item in month_stats}

    workers_list = []
    grand_total_earnings = 0
    total_scanned_units = 0
    total_pct_sum = 0

    for stat in worker_stats:
        w_id = stat['worker__id']
        earnings = int(stat['total_earnings'] or 0)
        units = int(stat['total_units'] or 0)
        grand_total_earnings += earnings
        total_scanned_units += units

        month_earnings = int(month_earnings_map.get(w_id, earnings) or 0)
        month_earnings_formatted = f"{month_earnings:,.0f}".replace(",", " ")

        last_scan_time = ""
        if stat['last_scan']:
            last_scan_time = timezone.localtime(stat['last_scan']).strftime("%H:%M:%S")

        models = worker_models_map.get(w_id, [])
        total_points = sum(m['points'] for m in models)
        total_percentage = round(sum(m['percentage'] for m in models), 1)
        total_pct_sum += total_percentage

        models_display = []
        for m in models:
            models_display.append({
                'label': f"{m['model_code']}: {m['ratio_str']}",
                'ratio_str': m['ratio_str'],
                'model_code': m['model_code'],
                'model_name': m['model_name'],
                'percentage': m['percentage'],
            })

        workers_list.append({
            'db_id': w_id,
            'worker_id': stat['worker__worker_id'],
            'full_name': f"{stat['worker__first_name']} {stat['worker__last_name']}".strip(),
            'total_units': units,
            'total_points': total_points,
            'total_percentage': total_percentage,
            'is_above_norm': (total_percentage >= 100.0),
            'progress_width': min(100, int(total_percentage)),
            'models': models_display,
            'models_str': ", ".join(m['label'] for m in models_display),
            'total_earnings': earnings,
            'total_earnings_formatted': f"{earnings:,.0f}".replace(",", " "),
            'month_earnings': month_earnings,
            'month_earnings_formatted': month_earnings_formatted,
            'ticket_count': stat['ticket_count'],
            'last_scan': last_scan_time,
        })

    # Eng yuqori foiz va ball bo'yicha saralash
    workers_list.sort(key=lambda w: (w['total_percentage'], w['total_points']), reverse=True)

    for idx, w in enumerate(workers_list, start=1):
        w['rank'] = idx

    davomat = len(workers_list)
    foiz = round((davomat / aniqlik) * 100, 1) if (aniqlik and aniqlik > 0) else 0.0
    avg_screen_kpi = round(total_pct_sum / len(workers_list), 1) if workers_list else 0.0

    # ---------------------------------------------------------
    # PATOK QUVVATI HISOBLASH (Earned Value / Mehnat Qiymati):
    # 1. Bugun patokda ishlangan barcha artikullarning to'liq 1 dona narxi x normasi
    # 2. Bir nechta model bo'lsa, o'rtacha arifmetik reja olinadi
    # 3. Quvvat = (grand_total_earnings / avg_daily_target) * 100%
    # ---------------------------------------------------------
    patok_quvvati = 0.0
    article_ids = list(tickets.values_list('article_operation__article_id', flat=True).distinct())

    if grand_total_earnings > 0 and article_ids:
        art_unit_prices = {}
        for row in ArticleOperation.objects.filter(article_id__in=article_ids, is_active=True).values('article_id').annotate(tot_price=Sum('price_per_unit')):
            art_unit_prices[row['article_id']] = float(row['tot_price'] or 0.0)

        articles_qs = Article.objects.filter(id__in=article_ids).select_related('model')
        target_reja_values = []
        for art in articles_qs:
            u_price = art_unit_prices.get(art.id, 0.0)
            norm = art.daily_norm or (art.model.daily_norm if art.model else None) or 1000
            if u_price > 0 and norm > 0:
                target_reja_values.append(u_price * float(norm))

        if target_reja_values:
            avg_daily_target = sum(target_reja_values) / len(target_reja_values)
            if avg_daily_target > 0:
                patok_quvvati = round((grand_total_earnings / avg_daily_target) * 100, 1)

    quvvat_info = calculate_quvvat_color_info(patok_quvvati)
    patok_kpi = patok_quvvati  # To'liq moslik uchun

    if dazmol_units > 0:
        grand_total_units = dazmol_units
        units_label = "Dazmol:"
    else:
        last_sewing_units = 0
        if screen_worker_ids:
            non_dazmol_tickets = tickets.exclude(article_operation__operation_id__in=dazmol_op_ids)
            art_max_seq = non_dazmol_tickets.values('article_operation__article_id').annotate(
                max_seq=Max('article_operation__sequence')
            )
            if art_max_seq:
                q_filter = Q()
                for item in art_max_seq:
                    q_filter |= Q(
                        article_operation__article_id=item['article_operation__article_id'],
                        article_operation__sequence=item['max_seq']
                    )
                last_sewing_units = non_dazmol_tickets.filter(q_filter).aggregate(s=Sum('quantity'))['s'] or 0

        if last_sewing_units > 0:
            grand_total_units = last_sewing_units
            units_label = "Tikuv:"
        else:
            grand_total_units = 0
            units_label = "Tayyor:"

    return {
        'screen_number': screen_number,
        'screen_code': get_patok_code(screen_number),
        'screen_name': get_patok_name(screen_number),
        'patok_code': get_patok_code(screen_number),
        'patok_name': get_patok_name(screen_number),
        'date_str': target_date.strftime("%d.%m.%Y"),
        'workers': workers_list,
        'grand_total_earnings': grand_total_earnings,
        'grand_total_earnings_formatted': f"{grand_total_earnings:,.0f}".replace(",", " "),
        'grand_total_units': grand_total_units,
        'dazmol_units': dazmol_units,
        'units_label': units_label,
        'aniqlik': aniqlik,
        'davomat': davomat,
        'foiz': foiz,
        'avg_screen_kpi': avg_screen_kpi,
        'patok_kpi': patok_kpi,
        'patok_quvvati': patok_quvvati,
        'quvvat_color': quvvat_info['color'],
        'quvvat_color_class': quvvat_info['color_class'],
        'quvvat_badge_bg': quvvat_info['badge_bg'],
        'active_workers_count': len(workers_list),
        'all_screens_list': list(range(1, MAX_SCREENS + 1)),
    }


def get_screen_patok_metrics(screen_number: int, target_date):
    """
    TV ekran sarlavhasi (Patok quvvati o'rniga, egasi talabi 2026-11-04): patok normasi, asosiy dazmol va patok foizi —
    istalgan patok uchun 18:00 hisobot bilan bir xil. Hisobotning o'z funksiyalari ishlatiladi
    (daily_image_reports.patok_report_lines va patok_foiz):
    - Patok normasi: hisobot qatorlari (asosiy dazmolning shablon x norma qatorlari, dazmol bo'lmasa patok qabul qilgan
      oxirgi pastal modeli) normalarining o'rta arifmetigi — foizning maxraji;
    - Asosiy dazmol: 18:00 hisobot qoidasi (daily_dazmol.compute_daily_dazmol);
    - Patok foizi: asosiy dazmol / patok normasi * 100 (hisobotdagi "Фоиз").
    Kunlik hisob barcha 40 ekran uchun bir marta qilinib 30 soniya keshlanadi.
    """
    from production.daily_image_reports import get_assigned_batches_by_screen, patok_foiz, patok_report_lines

    cache_key = f"screens_patok_metrics_{target_date.isoformat()}"
    day = cache.get(cache_key)
    if day is None:
        start, end = get_day_window(target_date)
        dazmol = compute_daily_dazmol(start, end)
        screens = range(1, MAX_SCREENS + 1)
        assigned = get_assigned_batches_by_screen(screens)
        day = {
            sn: [{'name': ln['name'], 'norm': ln['norm'], 'qty': ln['qty']}
                 for ln in patok_report_lines(dazmol, sn, assigned.get(sn, []))]
            for sn in screens
        }
        cache.set(cache_key, day, timeout=30)

    lines = day.get(screen_number, [])
    norms = [ln['norm'] for ln in lines if ln['norm']]
    foiz = patok_foiz([{'norm': ln['norm'], 'dazmol_qty': ln['qty']} for ln in lines])
    return {
        'patok_norm': round(sum(norms) / len(norms)) if norms else 0,
        'patok_norm_lines': lines,
        'asosiy_dazmol': sum(ln['qty'] for ln in lines),
        'patok_foiz': foiz,
        'patok_foiz_color_class': calculate_quvvat_color_info(foiz)['color_class'],
    }


def get_screen_gift_badge(screen_number: int):
    """
    TV ekrandagi sovg'a belgisi (egasi talabi 2026-11-09): shu patok taqdirlash sahifasiga havola va taqdirlash
    kiritilgan eng oxirgi oydagi taqdirlashlar soni (TV sahifasi ham shu oyni ochadi).
    """
    from production.models import PatokAward
    last_month = PatokAward.objects.filter(screen_number=screen_number).aggregate(m=Max('month'))['m']
    count = PatokAward.objects.filter(screen_number=screen_number, month=last_month).count() if last_month else 0
    return {
        'gift_url': reverse('gifts:tv', args=[get_patok_code(screen_number).lower()]),
        'gift_count': count,
    }


def parse_date_param(val):
    if not val:
        return None
    val = val.strip()
    for fmt in ('%Y-%m-%d', '%d.%m.%Y', '%d-%m-%Y', '%Y/%m/%d', '%d/%m/%Y'):
        try:
            return datetime.strptime(val, fmt).date()
        except ValueError:
            pass
    return None


def screen_view(request, screen_number=None, screen_identifier=None):
    raw = screen_number if screen_number is not None else screen_identifier
    parsed = parse_patok_number(raw)
    sn = parsed if (parsed and 1 <= parsed <= MAX_SCREENS) else 1

    is_uychi_admin = (
        request.user.is_authenticated and
        getattr(request.user, 'role', None) == User.Role.BRANCH_ADMIN and
        getattr(request.user, 'branch', None) == 'UYCHI'
    )
    if is_uychi_admin and sn < 14:
        sn = 14

    date_param = request.GET.get('date')
    target_date = parse_date_param(date_param)

    data = get_screen_data(sn, target_date=target_date)
    effective_date = target_date or timezone.localdate()
    data['target_date_iso'] = effective_date.strftime('%Y-%m-%d')
    data['is_custom_date'] = bool(target_date and target_date != timezone.localdate())
    data.update(get_screen_patok_metrics(sn, effective_date))
    data.update(get_screen_gift_badge(sn))
    attach_repair_counts(data, effective_date)   # ochiq ta'mirlar (egasi 2026-12-10)
    return render(request, 'screens/monitor.html', data)


def screen_api_view(request, screen_number=None, screen_identifier=None):
    raw = screen_number if screen_number is not None else screen_identifier
    sn = parse_patok_number(raw)
    if not sn or not 1 <= sn <= MAX_SCREENS:
        return JsonResponse({'error': f'Invalid screen number or code (must be 1-{MAX_SCREENS}, K1-K13, U1-U27)'}, status=400)

    date_param = request.GET.get('date')
    target_date = parse_date_param(date_param)
    effective_date = target_date or timezone.localdate()

    cache_key = f"screen_api_data_{sn}_{effective_date.isoformat()}"
    cached_data = cache.get(cache_key)
    if cached_data is not None:
        return JsonResponse(cached_data)

    data = get_screen_data(sn, target_date=target_date)
    data['target_date_iso'] = effective_date.strftime('%Y-%m-%d')
    data['is_custom_date'] = bool(target_date and target_date != timezone.localdate())
    data.update(get_screen_patok_metrics(sn, effective_date))
    attach_repair_counts(data, effective_date)
    cache.set(cache_key, data, timeout=10)
    return JsonResponse(data)


def all_screens_overview(request):
    """Barcha 40 ta patok ekranini umumiy kuzatish sahifasi"""
    date_param = request.GET.get('date')
    target_date = parse_date_param(date_param)
    effective_date = target_date or timezone.localdate()

    is_uychi_admin = (
        request.user.is_authenticated and
        getattr(request.user, 'role', None) == User.Role.BRANCH_ADMIN and
        getattr(request.user, 'branch', None) == 'UYCHI'
    )

    if is_uychi_admin:
        cache_key = f"all_screens_overview_data_{effective_date.isoformat()}_UYCHI"
        screens_range = list(range(14, MAX_SCREENS + 1))
    else:
        cache_key = f"all_screens_overview_data_{effective_date.isoformat()}"
        screens_range = list(range(1, MAX_SCREENS + 1))

    # Taxlovchilar ekranlari — alohida bo'lim (egasi talabi 2026-11-14)
    packer_ctx = {
        'packer_screens': get_packer_overview(effective_date, uychi_only=is_uychi_admin),
        'can_configure_packers': request.user.is_authenticated and request.user.is_superadmin(),
    }

    cached_summary = cache.get(cache_key)
    if cached_summary is not None:
        return render(request, 'screens/overview.html', {
            'screens': cached_summary,
            'date_str': effective_date.strftime("%d.%m.%Y"),
            'target_date_iso': effective_date.strftime('%Y-%m-%d'),
            'is_custom_date': bool(target_date and target_date != timezone.localdate()),
            'max_screens': MAX_SCREENS,
            'is_uychi_admin': is_uychi_admin,
            **packer_ctx,
        })

    tz = timezone.get_current_timezone()
    day_start = timezone.make_aware(datetime.combine(effective_date, time.min), tz)
    day_end = timezone.make_aware(datetime.combine(effective_date, time.max), tz)

    all_today_scans = Ticket.objects.filter(
        status=Ticket.Status.SCANNED,
        scanned_at__range=(day_start, day_end),
        worker__isnull=False
    ).values('worker_id', 'screen_number', 'scanned_at').order_by('scanned_at')

    worker_latest_screen = {}
    active_screens = set()
    for scan in all_today_scans:
        worker_latest_screen[scan['worker_id']] = scan['screen_number']
        if scan['screen_number']:
            active_screens.add(scan['screen_number'])

    dazmol_op_ids = main_dazmol_operation_ids()   # faqat yakuniy "DAZMOL"

    preloaded = {
        'worker_latest_screen': worker_latest_screen,
        'dazmol_op_ids': dazmol_op_ids,
        'active_screens': active_screens,
    }

    screens_summary = []
    for s_num in screens_range:
        data = get_screen_data(s_num, effective_date, preloaded=preloaded)
        screens_summary.append(data)

    cache.set(cache_key, screens_summary, timeout=10)
    return render(request, 'screens/overview.html', {
        'screens': screens_summary,
        'date_str': effective_date.strftime("%d.%m.%Y"),
        'target_date_iso': effective_date.strftime('%Y-%m-%d'),
        'is_custom_date': bool(target_date and target_date != timezone.localdate()),
        'max_screens': MAX_SCREENS,
        'is_uychi_admin': is_uychi_admin,
        **packer_ctx,
    })


# ---------------------------------------------------------------------------------------------------------------------
# Taxlovchilar TV ekranlari (egasi talabi 2026-11-14): sex ekranlarida alohida, 3 ta. Chevarlar TV'si (40 ta, muzlatilgan)
# o'zgarmaydi — bu alohida sahifalar. Hisob: production/packer_screens.py.
# ---------------------------------------------------------------------------------------------------------------------

def packer_screen_view(request, number):
    from production.models import PackerScreen
    from production.packer_screens import packer_screen_data
    screen = get_object_or_404(PackerScreen, number=number)
    target_date = parse_date_param(request.GET.get('date'))
    data = packer_screen_data(screen, target_date)
    data['is_custom_date'] = bool(target_date and target_date != timezone.localdate())
    return render(request, 'screens/taxlov_monitor.html', data)


def packer_screen_api(request, number):
    from production.models import PackerScreen
    from production.packer_screens import packer_screen_data
    target_date = parse_date_param(request.GET.get('date')) or timezone.localdate()
    cache_key = f"packer_screen_api_{number}_{target_date.isoformat()}"
    data = cache.get(cache_key)
    if data is None:
        data = packer_screen_data(get_object_or_404(PackerScreen, number=number), target_date)
        cache.set(cache_key, data, timeout=10)
    return JsonResponse(data)


def get_packer_overview(target_date, uychi_only=False):
    """Sex ekranlari sahifasidagi alohida "Taxlovchilar ekranlari" bo'limi (10 soniya kesh)."""
    from production.models import PackerScreen
    from production.packer_screens import packer_screens_data
    cache_key = f"packer_screens_overview_{target_date.isoformat()}"
    data = cache.get(cache_key)
    if data is None:
        data = list(packer_screens_data(target_date).values())
        cache.set(cache_key, data, timeout=10)
    if uychi_only:
        data = [d for d in data if any(code.startswith('U') for code in d['patok_codes'])]
    return data


def packer_screens_settings(request):
    """Superadmin: har taxlovchi TV'siga nom beradi va har patokni bitta ekranga bir marta biriktiradi."""
    from django.contrib import messages
    from django.shortcuts import redirect
    from production.models import PackerScreen
    if not request.user.is_authenticated:
        return redirect(f"/login/?next={request.path}")
    if not request.user.is_superadmin():
        messages.error(request, "Taxlovchi ekranlarini faqat superadmin sozlaydi.")
        return redirect('screens:overview')
    screens = list(PackerScreen.objects.all())
    if request.method == 'POST':
        chosen = {screen.number: [] for screen in screens}
        for patok in range(1, MAX_SCREENS + 1):
            value = request.POST.get(f'tv-{patok}', '')
            if value.isdigit() and int(value) in chosen:
                chosen[int(value)].append(patok)
        for screen in screens:
            screen.name = (request.POST.get(f'name-{screen.number}') or '').strip()[:60]
            screen.patoks = ','.join(str(n) for n in chosen[screen.number])
            screen.save(update_fields=['name', 'patoks', 'updated_at'])
        messages.success(request, "Taxlovchi ekranlari saqlandi.")
        return redirect('screens:packer_settings')
    owner = {n: s.number for s in screens for n in s.patok_list}
    patoks = [{'number': n, 'code': get_patok_code(n), 'screen': owner.get(n)} for n in range(1, MAX_SCREENS + 1)]
    return render(request, 'screens/taxlov_settings.html', {
        'screens': screens,
        'hq_patoks': [p for p in patoks if p['number'] < 14],
        'uychi_patoks': [p for p in patoks if p['number'] >= 14],
    })
