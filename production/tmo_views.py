"""
Tayyor Mato Ombori (TMO) views:
- /tmo/ — Zakazlar kesimida TMO boshqaruv paneli;
- /tmo/receive/ — Yangi partiya qabul qilish (Qo'lda kiritish + Bo'yoqxona avtomatik qabuli "Hali ishlanmoqda");
- /tmo/orders/<id>/ — Zakaz partiyalari va yangi barkas/partiya qabuli;
- /tmo/lots/ — Barcha partiya qatorlari, en/gramaj o'lchovi, kesimga/sotuvga/balansga harakatlar;
- /tmo/dispatches/ — Kesim bilan "Orada" turgan yuklar va qaytish tasdiqlari;
- /tmo/balances/ — Boshqa balanslar (Ostatka, Namuna va sklad masteri ochadigan erkin balanslar; 0 bo'lsagina o'chiriladi).
"""
import datetime
import functools
from collections import OrderedDict, defaultdict
from decimal import Decimal

from django.contrib import messages
from django.db.models import Count, Q, Sum
from django.http import JsonResponse
from django.shortcuts import get_object_or_404, redirect, render
from django.urls import reverse
from django.utils import timezone
from django.views.decorators.http import require_POST

from production.manager_new_fabrics import (
    _unique_ordered,
    build_order_fabric_batches,
    fabric_batch_key,
    order_fabric_closure_map,
)
from production.models import Order, OrderItemFabric, TmoBalance, TmoLot, TmoLotLine, TmoMovement
from production.tmo_services import (
    TmoError,
    _create_lot_and_lines,
    create_tmo_balance,
    delete_tmo_balance,
    ensure_default_tmo_balances,
    get_active_other_balances,
    issue_direct,
    parse_date_or_today,
    receive_balance_lot,
    receive_leftover_lot,
    receive_order_lot,
    return_from_cutting,
    save_measurements,
    send_to_cutting,
    tmo_accept_return,
    tmo_reject_return,
    transfer_to_leftover,
)

OTHER_RECEIVE_SOURCES = [
    (TmoLot.Source.INITIAL_STOCK, "Boshlang'ich qoldiq (1 martalik)"),
    (TmoLot.Source.DEPARTMENT_RETURN, "Bo'limdan qaytgan"),
    (TmoLot.Source.PURCHASE, "Ko'chadan sotib olingan"),
    (TmoLot.Source.DYE_HOUSE, "Bo'yoqxona (Barkas)"),
]

ZERO = Decimal('0')


def tmo_required(view):
    @functools.wraps(view)
    def wrapper(request, *args, **kwargs):
        if not request.user.is_authenticated:
            return redirect(f"{reverse('root_login')}?next={request.path}")
        if not request.user.is_tmo():
            messages.error(request, "Bu bo'lim faqat Tayyor mato ombori (TMO) xodimlari va admin uchun.")
            return redirect('root_login')
        return view(request, *args, **kwargs)
    return wrapper


def _safe_redirect(request, fallback):
    next_url = (request.POST.get('next') or request.GET.get('next') or '').strip()
    if next_url.startswith('/tmo/'):
        return redirect(next_url)
    return redirect(fallback)


def _nav_badges():
    return {
        'pending_dispatches': TmoMovement.objects.filter(
            kind=TmoMovement.Kind.TO_CUTTING, status=TmoMovement.Status.PENDING,
        ).count(),
        'pending_returns': TmoMovement.objects.filter(
            kind=TmoMovement.Kind.RETURN_FROM_CUTTING, status=TmoMovement.Status.PENDING,
        ).count(),
    }


def _global_kpis():
    by_bal = defaultdict(lambda: ZERO)
    resting_cnt = 0
    for row in TmoLotLine.objects.filter(current_kg__gt=0).select_related('lot').only(
        'current_kg', 'gsm_sample_1', 'gsm_sample_2', 'width_sample_1', 'width_sample_2', 'width_sample_3',
        'lot__balance_type',
    ):
        by_bal[row.lot.balance_type] += row.current_kg or ZERO
        if not row.is_measured:
            resting_cnt += 1
    pending_cutting_kg = TmoMovement.objects.filter(
        kind=TmoMovement.Kind.TO_CUTTING, status=TmoMovement.Status.PENDING,
    ).aggregate(s=Sum('kg'))['s'] or ZERO
    leftover_kg = by_bal[TmoLot.BalanceType.LEFTOVER]
    sample_kg = by_bal[TmoLot.BalanceType.SAMPLE]
    custom_kg = by_bal[TmoLot.BalanceType.CUSTOM]
    other_balances = list(get_active_other_balances())
    return {
        'main_stock_kg': by_bal[TmoLot.BalanceType.MAIN_ORDER],
        'other_balances_stock_kg': leftover_kg + sample_kg + custom_kg,
        'leftover_stock_kg': leftover_kg,
        'sample_stock_kg': sample_kg,
        'custom_stock_kg': custom_kg,
        'other_balances_count': len(other_balances),
        'resting_lines_count': resting_cnt,
        'pending_cutting_kg': pending_cutting_kg,
    }


def _resolve_balance_choice(raw_value):
    """Formadan kelgan balans tanlovini (`MAIN_ORDER`, `SAMPLE`, `LEFTOVER` yoki `BAL:<id>`) ajratadi."""
    val = (raw_value or TmoLot.BalanceType.MAIN_ORDER).strip()
    if val.startswith('BAL:'):
        bal_id = val[4:]
        if not bal_id.isdigit():
            raise TmoError("Tanlangan balans topilmadi.")
        bal = TmoBalance.objects.filter(id=int(bal_id), is_active=True).first()
        if not bal:
            raise TmoError("Tanlangan balans topilmadi yoki o'chirilgan.")
        return None, bal
    if val == TmoLot.BalanceType.SAMPLE:
        _, sample_bal = ensure_default_tmo_balances()
        return TmoLot.BalanceType.SAMPLE, sample_bal
    if val == TmoLot.BalanceType.LEFTOVER:
        leftover_bal, _ = ensure_default_tmo_balances()
        return TmoLot.BalanceType.LEFTOVER, leftover_bal
    return TmoLot.BalanceType.MAIN_ORDER, None


def _build_order_intake_rows(order, measured_by_batch=None):
    fabric_plan = build_order_fabric_batches(order)
    if measured_by_batch:
        for b in fabric_plan['batches']:
            b['measured'] = measured_by_batch.get(b['key'])

    intake_rows = []
    for b in fabric_plan['batches']:
        f_type = (
            OrderItemFabric.FabricType.ACCESSORY
            if b['has_accessory'] and not b['has_main']
            else OrderItemFabric.FabricType.MAIN
        )
        intake_rows.append({
            'idx': str(b['index']),
            'order_item_id': '',
            'batch_key': b['key'],
            'fabric_type': f_type,
            'fabric_type_label': 'Aksesuar' if f_type == OrderItemFabric.FabricType.ACCESSORY else 'Asosiy mato',
            'fabric_name': b['names'],
            'color': b['color'],
            'factory_color_code': b['factory_color_code'],
            'composition': b['composition'],
            'planned_width_cm': b['width_cm'] or '',
            'planned_gsm': b['density_gsm'] or '',
            'planned_finished_kg': b['planned_finished_kg'],
            'received_kg': b['received_kg'],
            'remaining_kg': b['remaining_kg'],
        })
    return fabric_plan, intake_rows


def _build_order_article_intake_groups(order):
    """
    Zakaz ichidagi artikullar (OrderItem) bo'yicha TMO qabul qatorlarini tayyorlaydi.
    Bitta artikul ichida bir xil (eni + gr/m2 + rang kodi + tarkib) mato va aksesuar birlashadi,
    lekin har bir artikul alohida guruh sifatida turadi (`order_item_id`).
    """
    items = list(order.items.select_related('article').prefetch_related('fabrics').order_by('id'))
    received_by_item_batch = defaultdict(lambda: ZERO)
    for row in (
        TmoLotLine.objects.filter(
            lot__order=order,
            lot__balance_type=TmoLot.BalanceType.MAIN_ORDER,
            order_item__isnull=False,
        )
        .values('order_item_id', 'batch_key')
        .annotate(s=Sum('received_kg'))
    ):
        received_by_item_batch[(row['order_item_id'], row['batch_key'])] += row['s'] or ZERO

    article_groups = []
    flat_rows = []
    row_counter = 0

    for art_idx, item in enumerate(items, start=1):
        groups = OrderedDict()
        for fabric in item.fabrics.all():
            key, can_merge = fabric_batch_key(fabric)
            group = groups.get(key)
            if group is None:
                group = {
                    'key': key,
                    'can_merge': can_merge,
                    'width_cm': fabric.width_cm,
                    'density_gsm': fabric.density_gsm,
                    'color': fabric.color or '',
                    'factory_color_code': fabric.factory_color_code or '',
                    'composition': fabric.composition or '',
                    'names': [],
                    'planned_finished_kg': ZERO,
                    'has_main': False,
                    'has_accessory': False,
                }
                groups[key] = group
            else:
                if not group['color'] and fabric.color:
                    group['color'] = fabric.color
                if not group['factory_color_code'] and fabric.factory_color_code:
                    group['factory_color_code'] = fabric.factory_color_code
                if not group['composition'] and fabric.composition:
                    group['composition'] = fabric.composition

            group['names'].append(fabric.name)
            group['planned_finished_kg'] += fabric.finished_kg
            if fabric.fabric_type == OrderItemFabric.FabricType.ACCESSORY:
                group['has_accessory'] = True
            else:
                group['has_main'] = True

        art_rows = []
        art_planned = ZERO
        art_received = ZERO
        for group in groups.values():
            row_counter += 1
            f_type = (
                OrderItemFabric.FabricType.ACCESSORY
                if group['has_accessory'] and not group['has_main']
                else OrderItemFabric.FabricType.MAIN
            )
            rec_kg = received_by_item_batch.get((item.id, group['key']), ZERO)
            planned_kg = group['planned_finished_kg']
            rem_kg = max(ZERO, planned_kg - rec_kg)
            art_planned += planned_kg
            art_received += rec_kg

            entry = {
                'idx': f"a{row_counter}",
                'order_item_id': item.id,
                'article_code': item.article_code,
                'article_name': item.article.name if item.article_id else '',
                'batch_key': group['key'],
                'fabric_type': f_type,
                'fabric_type_label': 'Aksesuar' if f_type == OrderItemFabric.FabricType.ACCESSORY else 'Asosiy mato',
                'fabric_name': ' + '.join(_unique_ordered(group['names'])),
                'is_merged': len(group['names']) > 1,
                'color': group['color'],
                'factory_color_code': group['factory_color_code'],
                'composition': group['composition'],
                'planned_width_cm': group['width_cm'] or '',
                'planned_gsm': group['density_gsm'] or '',
                'planned_finished_kg': planned_kg,
                'received_kg': rec_kg,
                'remaining_kg': rem_kg,
            }
            art_rows.append(entry)
            flat_rows.append(entry)

        article_groups.append({
            'index': art_idx,
            'item': item,
            'order_item_id': item.id,
            'article_code': item.article_code,
            'article_name': item.article.name if item.article_id else '',
            'quantity': item.quantity,
            'prosjyot': item.prosjyot or item.quantity,
            'planned_kg': art_planned,
            'received_kg': art_received,
            'remaining_kg': max(ZERO, art_planned - art_received),
            'rows': art_rows,
        })

    return article_groups, flat_rows


def _annotate_lines(lines):
    lines = list(lines)
    if not lines:
        return lines
    line_ids = [ln.id for ln in lines]
    sent_map = dict(
        TmoMovement.objects.filter(
            line_id__in=line_ids, kind=TmoMovement.Kind.TO_CUTTING, status=TmoMovement.Status.ACCEPTED,
        ).values('line_id').annotate(s=Sum('kg')).values_list('line_id', 's')
    )
    pending_map = dict(
        TmoMovement.objects.filter(
            line_id__in=line_ids, kind=TmoMovement.Kind.TO_CUTTING, status=TmoMovement.Status.PENDING,
        ).values('line_id').annotate(s=Sum('kg')).values_list('line_id', 's')
    )
    ret_map = dict(
        TmoMovement.objects.filter(
            line_id__in=line_ids, kind=TmoMovement.Kind.RETURN_FROM_CUTTING,
        ).exclude(status=TmoMovement.Status.REJECTED).values('line_id').annotate(s=Sum('kg')).values_list('line_id', 's')
    )
    for ln in lines:
        sent = sent_map.get(ln.id) or ZERO
        ret = ret_map.get(ln.id) or ZERO
        ln.in_cutting_kg = max(ZERO, sent - ret)
        ln.pending_cutting_kg = pending_map.get(ln.id) or ZERO
    return lines


def _extract_post_lines(request, default_type=OrderItemFabric.FabricType.MAIN):
    lot_color = (request.POST.get('lot_color') or '').strip()
    rows = []
    for idx in request.POST.getlist('line_idx'):
        line_color = (request.POST.get(f'line-{idx}-color') or '').strip() or lot_color
        rows.append({
            'order_item_id': (request.POST.get(f'line-{idx}-order_item_id') or '').strip(),
            'batch_key': (request.POST.get(f'line-{idx}-batch_key') or '').strip(),
            'fabric_type': (request.POST.get(f'line-{idx}-fabric_type') or default_type).strip(),
            'fabric_name': (request.POST.get(f'line-{idx}-fabric_name') or '').strip(),
            'color': line_color,
            'factory_color_code': (request.POST.get(f'line-{idx}-factory_color_code') or '').strip(),
            'composition': (request.POST.get(f'line-{idx}-composition') or '').strip(),
            'planned_width_cm': (request.POST.get(f'line-{idx}-planned_width_cm') or '').strip(),
            'planned_gsm': (request.POST.get(f'line-{idx}-planned_gsm') or '').strip(),
            'received_kg': (request.POST.get(f'line-{idx}-received_kg') or '').strip(),
            'received_rolls': (request.POST.get(f'line-{idx}-received_rolls') or '').strip(),
        })
    return rows


def _receivable_orders_qs():
    """Partiya qabul qilishda faqat menejer tomonidan «Jarayonda» (IN_PROGRESS) deb belgilangan zakazlar chiqadi."""
    return Order.objects.filter(
        is_new_flow=True,
        status=Order.Status.IN_PROGRESS,
    ).order_by('-created_at', '-id')


@tmo_required
def tmo_dashboard(request):
    search = request.GET.get('q', '').strip()
    status_filter = request.GET.get('status', 'active').strip()

    orders_qs = Order.objects.filter(is_new_flow=True).select_related('manager')
    if status_filter == 'completed':
        orders_qs = orders_qs.filter(status=Order.Status.COMPLETED)
    elif status_filter == 'all':
        orders_qs = (
            orders_qs.exclude(status__in=[Order.Status.DRAFT, Order.Status.CANCELLED])
            .filter(~Q(status=Order.Status.ARCHIVED) | Q(tmo_lots__isnull=False))
            .distinct()
        )
    else:
        status_filter = 'active'
        orders_qs = (
            orders_qs.exclude(status__in=[Order.Status.DRAFT, Order.Status.CANCELLED])
            .filter(
                Q(status=Order.Status.IN_PROGRESS)
                | Q(
                    tmo_lots__balance_type=TmoLot.BalanceType.MAIN_ORDER,
                    tmo_lots__lines__current_kg__gt=0,
                )
            )
            .distinct()
        )

    if search:
        orders_qs = orders_qs.filter(
            Q(order_number__icontains=search)
            | Q(client_name__icontains=search)
            | Q(items__article_code__icontains=search)
            | Q(tmo_lots__lines__color__icontains=search)
        ).distinct()

    orders = list(orders_qs.order_by('-created_at', '-id')[:100])
    order_ids = [o.id for o in orders]

    stock_by_order = defaultdict(
        lambda: {
            'balance_kg': ZERO,
            'active_colors': [],
            'all_colors': [],
            'resting': 0,
            'ready': 0,
            'lots_count': 0,
        }
    )
    if order_ids:
        seen_lots = set()
        for ln in (
            TmoLotLine.objects.filter(lot__order_id__in=order_ids)
            .select_related('lot')
            .order_by('-lot__received_date', '-id')
        ):
            st = stock_by_order[ln.lot.order_id]
            if ln.lot_id not in seen_lots:
                seen_lots.add(ln.lot_id)
                st['lots_count'] += 1
            if ln.lot.balance_type == TmoLot.BalanceType.MAIN_ORDER:
                cur_kg = ln.current_kg or ZERO
                st['balance_kg'] += cur_kg
                clean_color = (ln.color or '').strip()
                if clean_color:
                    if clean_color.lower() not in {c.lower() for c in st['all_colors']}:
                        st['all_colors'].append(clean_color)
                    if cur_kg > ZERO and clean_color.lower() not in {c.lower() for c in st['active_colors']}:
                        st['active_colors'].append(clean_color)
                if cur_kg > ZERO:
                    if ln.is_measured:
                        st['ready'] += 1
                    else:
                        st['resting'] += 1

    for o in orders:
        st = stock_by_order[o.id]
        st['colors'] = st['active_colors'] or st['all_colors']
        o.tmo_stats = st

    return render(request, 'tmo/dashboard.html', {
        'orders': orders,
        'search': search,
        'status_filter': status_filter,
        'kpis': _global_kpis(),
        'badges': _nav_badges(),
    })


@tmo_required
def tmo_order_detail(request, order_id):
    order = get_object_or_404(Order.objects.select_related('manager'), id=order_id, is_new_flow=True)

    lines_qs = (
        TmoLotLine.objects.filter(lot__order=order)
        .select_related('lot', 'lot__custom_balance', 'lot__created_by', 'order_item', 'order_item__article', 'measured_by')
        .order_by('-lot__received_date', '-lot_id', 'id')
    )
    lines = _annotate_lines(lines_qs)

    measured_by_batch = {}
    for ln in lines:
        if ln.batch_key and ln.is_measured and ln.batch_key not in measured_by_batch:
            measured_by_batch[ln.batch_key] = {
                'avg_gsm': ln.avg_gsm,
                'avg_width_cm': ln.avg_width_cm,
                'min_width_cm': ln.min_width_cm,
            }

    fabric_plan, _ = _build_order_intake_rows(order, measured_by_batch=measured_by_batch)
    intake_articles, intake_rows = _build_order_article_intake_groups(order)

    order_stock_kg = sum((ln.current_kg or ZERO for ln in lines if ln.lot.balance_type == TmoLot.BalanceType.MAIN_ORDER), ZERO)
    other_order_kg = sum((ln.current_kg or ZERO for ln in lines if ln.lot.balance_type != TmoLot.BalanceType.MAIN_ORDER), ZERO)
    recent_movements = (
        TmoMovement.objects.filter(line__lot__order=order)
        .select_related('line', 'line__lot', 'created_by', 'resolved_by')
        .order_by('-created_at', '-id')[:40]
    )

    return render(request, 'tmo/order_detail.html', {
        'order': order,
        'can_receive_lot': order.status == Order.Status.IN_PROGRESS,
        'fabric_batches': fabric_plan['batches'],
        'fabric_summary': fabric_plan['summary'],
        'intake_articles': intake_articles,
        'intake_rows': intake_rows,
        'lines': lines,
        'order_stock_kg': order_stock_kg,
        'other_order_kg': other_order_kg,
        'other_balances': list(get_active_other_balances()),
        'recent_movements': recent_movements,
        'today_iso': timezone.localdate().isoformat(),
        'badges': _nav_badges(),
    })


@tmo_required
@require_POST
def tmo_receive_order_lot(request, order_id):
    order = get_object_or_404(Order, id=order_id, is_new_flow=True)
    lot_code = (request.POST.get('lot_code') or '').strip()
    source = (request.POST.get('source') or TmoLot.Source.DYE_HOUSE).strip()
    supplier_name = (request.POST.get('supplier_name') or '').strip()
    note = (request.POST.get('note') or '').strip()
    lines_data = _extract_post_lines(request)

    try:
        balance_type, custom_balance = _resolve_balance_choice(request.POST.get('balance_type'))
        r_date = parse_date_or_today(request.POST.get('received_date'), label="Qabul sanasi")
        lot, created_lines = receive_order_lot(
            order,
            lot_code=lot_code,
            balance_type=balance_type or TmoLot.BalanceType.CUSTOM,
            custom_balance=custom_balance,
            source=source,
            lines_data=lines_data,
            user=request.user,
            supplier_name=supplier_name,
            received_date=r_date,
            note=note,
        )
        total_kg = sum((ln.received_kg for ln in created_lines), ZERO)
        messages.success(
            request,
            f"Partiya «{lot.lot_code}» ({lot.balance_label}) qabul qilindi: "
            f"{len(created_lines)} ta qator, jami {total_kg} kg. Endi tindirilib en/gramaj kiritiladi.",
        )
    except TmoError as exc:
        messages.error(request, str(exc))
    return redirect(f"{reverse('tmo:order_detail', args=[order.id])}#tmo-lots")


@tmo_required
def tmo_lots_list(request):
    balance = request.GET.get('balans', '').strip()
    state = request.GET.get('holat', '').strip()
    q = request.GET.get('q', '').strip()

    qs = TmoLotLine.objects.select_related('lot', 'lot__order', 'lot__custom_balance', 'order_item', 'order_item__article', 'measured_by').order_by('-lot__received_date', '-id')
    if balance == TmoLot.BalanceType.MAIN_ORDER:
        qs = qs.filter(lot__balance_type=TmoLot.BalanceType.MAIN_ORDER)
    elif balance.startswith('BAL:') and balance[4:].isdigit():
        qs = qs.filter(lot__custom_balance_id=int(balance[4:]))
    elif balance in TmoLot.BalanceType.values:
        qs = qs.filter(lot__balance_type=balance)
    if state == 'resting':
        qs = qs.filter(current_kg__gt=0).filter(
            Q(gsm_sample_1__isnull=True) | Q(gsm_sample_2__isnull=True)
            | Q(width_sample_1__isnull=True) | Q(width_sample_2__isnull=True) | Q(width_sample_3__isnull=True)
        )
    elif state == 'ready':
        qs = qs.filter(
            current_kg__gt=0,
            gsm_sample_1__isnull=False, gsm_sample_2__isnull=False,
            width_sample_1__isnull=False, width_sample_2__isnull=False, width_sample_3__isnull=False,
        )
    elif state == 'empty':
        qs = qs.filter(current_kg__lte=0)
    else:
        qs = qs.filter(current_kg__gt=0)

    if q:
        qs = qs.filter(
            Q(lot__lot_code__icontains=q)
            | Q(lot__order__order_number__icontains=q)
            | Q(fabric_name__icontains=q)
            | Q(color__icontains=q)
            | Q(factory_color_code__icontains=q)
        )

    lines = _annotate_lines(qs[:200])
    other_balances = list(get_active_other_balances())
    return render(request, 'tmo/lots_list.html', {
        'lines': lines,
        'balance': balance,
        'state': state,
        'q': q,
        'other_balances': other_balances,
        'badges': _nav_badges(),
    })


@tmo_required
@require_POST
def tmo_measure_line(request, line_id):
    line = get_object_or_404(TmoLotLine.objects.select_related('lot'), id=line_id)
    fallback = reverse('tmo:order_detail', args=[line.lot.order_id]) if line.lot.order_id else reverse('tmo:lots_list')
    try:
        updated = save_measurements(
            line,
            gsm_1=request.POST.get('gsm_sample_1'),
            gsm_2=request.POST.get('gsm_sample_2'),
            width_1=request.POST.get('width_sample_1'),
            width_2=request.POST.get('width_sample_2'),
            width_3=request.POST.get('width_sample_3'),
            user=request.user,
        )
        messages.success(
            request,
            f"«{updated.fabric_name}» ({updated.lot.lot_code}) o'lchovlari saqlandi: "
            f"o'rtacha {updated.avg_gsm} gr/m², eni {updated.avg_width_cm} sm. Endi kesimga berish mumkin!",
        )
    except TmoError as exc:
        messages.error(request, str(exc))
    return _safe_redirect(request, fallback)


@tmo_required
@require_POST
def tmo_dispatch_cutting(request, line_id):
    line = get_object_or_404(TmoLotLine.objects.select_related('lot'), id=line_id)
    fallback = reverse('tmo:order_detail', args=[line.lot.order_id]) if line.lot.order_id else reverse('tmo:lots_list')
    target_order_id = (request.POST.get('target_order_id') or '').strip()
    target_order = Order.objects.filter(id=target_order_id).first() if target_order_id.isdigit() else None
    try:
        mv = send_to_cutting(
            line,
            kg=request.POST.get('kg'),
            rolls=request.POST.get('rolls'),
            user=request.user,
            target_order=target_order,
            note=request.POST.get('note', ''),
        )
        messages.success(
            request,
            f"«{line.fabric_name}» ({mv.kg} kg) kesimga yuborildi — Kesimchi qabul qilguncha «Orada» holatida turadi.",
        )
    except TmoError as exc:
        messages.error(request, str(exc))
    return _safe_redirect(request, fallback)


@tmo_required
@require_POST
def tmo_issue_line(request, line_id):
    line = get_object_or_404(TmoLotLine.objects.select_related('lot'), id=line_id)
    fallback = reverse('tmo:order_detail', args=[line.lot.order_id]) if line.lot.order_id else reverse('tmo:lots_list')
    kind = (request.POST.get('kind') or '').strip()
    try:
        mv = issue_direct(
            line,
            kind=kind,
            kg=request.POST.get('kg'),
            rolls=request.POST.get('rolls'),
            user=request.user,
            counterparty=request.POST.get('counterparty', ''),
            note=request.POST.get('note', ''),
        )
        messages.success(request, f"{mv.get_kind_display()}: «{line.fabric_name}» — {mv.kg} kg.")
    except TmoError as exc:
        messages.error(request, str(exc))
    return _safe_redirect(request, fallback)


@tmo_required
@require_POST
def tmo_direct_return(request, line_id):
    line = get_object_or_404(TmoLotLine.objects.select_related('lot'), id=line_id)
    fallback = reverse('tmo:order_detail', args=[line.lot.order_id]) if line.lot.order_id else reverse('tmo:lots_list')
    try:
        mv = return_from_cutting(
            line,
            kg=request.POST.get('kg'),
            rolls=request.POST.get('rolls'),
            user=request.user,
            note=request.POST.get('note', ''),
            auto_accept=True,
        )
        messages.success(
            request,
            f"Kesimdan {mv.kg} kg mato o'sha partiya («{line.lot.lot_code}») qoldig'iga qaytdi.",
        )
    except TmoError as exc:
        messages.error(request, str(exc))
    return _safe_redirect(request, fallback)


@tmo_required
@require_POST
def tmo_transfer_to_leftover(request, line_id):
    line = get_object_or_404(TmoLotLine.objects.select_related('lot'), id=line_id)
    fallback = reverse('tmo:order_detail', args=[line.lot.order_id]) if line.lot.order_id else reverse('tmo:lots_list')
    target_balance = None
    target_id = (request.POST.get('target_balance_id') or '').strip()
    if target_id.isdigit():
        target_balance = get_object_or_404(TmoBalance, id=int(target_id), is_active=True)
    try:
        mv, new_line = transfer_to_leftover(
            line,
            kg=request.POST.get('kg'),
            rolls=request.POST.get('rolls'),
            user=request.user,
            note=request.POST.get('note', ''),
            target_balance=target_balance,
        )
        messages.success(
            request,
            f"«{line.fabric_name}» dan {mv.kg} kg «{new_line.lot.balance_label}» balansiga («{new_line.lot.lot_code}») o'tkazildi.",
        )
    except TmoError as exc:
        messages.error(request, str(exc))
    return _safe_redirect(request, fallback)


@tmo_required
def tmo_dispatches_view(request):
    pending_dispatches = (
        TmoMovement.objects.filter(kind=TmoMovement.Kind.TO_CUTTING, status=TmoMovement.Status.PENDING)
        .select_related('line', 'line__lot', 'line__lot__order', 'target_order', 'created_by')
        .order_by('-created_at', '-id')
    )
    pending_returns = (
        TmoMovement.objects.filter(kind=TmoMovement.Kind.RETURN_FROM_CUTTING, status=TmoMovement.Status.PENDING)
        .select_related('line', 'line__lot', 'line__lot__order', 'created_by')
        .order_by('-created_at', '-id')
    )
    kind_filter = request.GET.get('tur', '').strip()
    history_qs = TmoMovement.objects.select_related(
        'line', 'line__lot', 'line__lot__order', 'target_order', 'created_by', 'resolved_by',
    ).order_by('-created_at', '-id')
    if kind_filter in TmoMovement.Kind.values:
        history_qs = history_qs.filter(kind=kind_filter)

    return render(request, 'tmo/dispatches.html', {
        'pending_dispatches': pending_dispatches,
        'pending_returns': pending_returns,
        'history': history_qs[:100],
        'kind_filter': kind_filter,
        'kind_choices': TmoMovement.Kind.choices,
        'badges': _nav_badges(),
    })


@tmo_required
@require_POST
def tmo_accept_return_view(request, movement_id):
    movement = get_object_or_404(TmoMovement.objects.select_related('line', 'line__lot'), id=movement_id)
    try:
        mv = tmo_accept_return(movement, request.user)
        messages.success(
            request,
            f"Kesimdan qaytgan {mv.kg} kg tasdiqlandi va «{mv.line.lot.lot_code}» partiyasi qoldig'iga qo'shildi.",
        )
    except TmoError as exc:
        messages.error(request, str(exc))
    return redirect('tmo:dispatches')


@tmo_required
@require_POST
def tmo_reject_return_view(request, movement_id):
    movement = get_object_or_404(TmoMovement.objects.select_related('line', 'line__lot'), id=movement_id)
    try:
        tmo_reject_return(movement, request.user, reason=request.POST.get('reason', ''))
        messages.warning(request, "Kesimdan qaytish so'rovi rad etildi.")
    except TmoError as exc:
        messages.error(request, str(exc))
    return redirect('tmo:dispatches')


def _attach_balance_stats(balances):
    """Barcha faol balanslar uchun qoldiq va o'chirish mumkinligini 2 ta agregat query bilan biriktiradi."""
    bal_ids = [b.id for b in balances]
    if not bal_ids:
        return balances

    line_stats = {
        row['lot__custom_balance_id']: row
        for row in TmoLotLine.objects.filter(lot__custom_balance_id__in=bal_ids)
        .values('lot__custom_balance_id')
        .annotate(
            kg=Sum('current_kg'),
            rolls=Sum('current_rolls'),
            active_lines=Count('id', filter=Q(current_kg__gt=0)),
        )
    }
    mv_stats = {
        row['line__lot__custom_balance_id']: row
        for row in TmoMovement.objects.filter(line__lot__custom_balance_id__in=bal_ids)
        .values('line__lot__custom_balance_id')
        .annotate(
            pending_count=Count('id', filter=Q(status=TmoMovement.Status.PENDING)),
            sent_kg=Sum('kg', filter=Q(kind=TmoMovement.Kind.TO_CUTTING, status=TmoMovement.Status.ACCEPTED)),
            ret_kg=Sum(
                'kg',
                filter=Q(kind=TmoMovement.Kind.RETURN_FROM_CUTTING) & ~Q(status=TmoMovement.Status.REJECTED),
            ),
        )
    }

    for b in balances:
        ls = line_stats.get(b.id) or {}
        ms = mv_stats.get(b.id) or {}
        b.stock_kg = ls.get('kg') or ZERO
        b.stock_rolls = int(ls.get('rolls') or 0)
        b.active_lines = int(ls.get('active_lines') or 0)
        b.pending_count = int(ms.get('pending_count') or 0)
        sent = ms.get('sent_kg') or ZERO
        ret = ms.get('ret_kg') or ZERO
        b.in_cutting_kg = max(ZERO, sent - ret)
        b.can_delete = (
            not b.is_system
            and b.is_active
            and b.stock_kg <= ZERO
            and b.stock_rolls == 0
            and b.pending_count == 0
            and b.in_cutting_kg <= ZERO
        )
    return balances


@tmo_required
def tmo_other_balances_view(request, default_balance_code=None):
    balances = _attach_balance_stats(list(get_active_other_balances()))
    balans_param = request.GET.get('balans', '').strip()
    show_empty = request.GET.get('hammasi') == '1'
    q = request.GET.get('q', '').strip()

    selected_balance = None
    if balans_param.isdigit():
        target_id = int(balans_param)
        selected_balance = next((b for b in balances if b.id == target_id), None)
    elif not balans_param and default_balance_code:
        selected_balance = next((b for b in balances if b.code == default_balance_code), None)

    qs = (
        TmoLotLine.objects.filter(lot__custom_balance__isnull=False)
        .exclude(lot__balance_type=TmoLot.BalanceType.MAIN_ORDER)
        .select_related('lot', 'lot__order', 'lot__custom_balance', 'order_item', 'order_item__article', 'measured_by')
        .order_by('-lot__received_date', '-id')
    )
    if selected_balance is not None:
        qs = qs.filter(lot__custom_balance=selected_balance)
    if not show_empty:
        qs = qs.filter(current_kg__gt=0)
    if q:
        qs = qs.filter(
            Q(lot__lot_code__icontains=q)
            | Q(lot__order__order_number__icontains=q)
            | Q(fabric_name__icontains=q)
            | Q(color__icontains=q)
            | Q(factory_color_code__icontains=q)
            | Q(lot__supplier_name__icontains=q)
        )

    lines = _annotate_lines(qs[:200])
    all_stock_total = sum((b.stock_kg for b in balances), ZERO)
    stock_total = selected_balance.stock_kg if selected_balance is not None else all_stock_total
    orders = _receivable_orders_qs()[:300]

    return render(request, 'tmo/other_balances.html', {
        'balances': balances,
        'other_balances': balances,
        'selected_balance': selected_balance,
        'default_receive_balance': selected_balance or (balances[0] if balances else None),
        'all_stock_total': all_stock_total,
        'stock_total': stock_total,
        'lines': lines,
        'show_empty': show_empty,
        'q': q,
        'orders': orders,
        'today_iso': timezone.localdate().isoformat(),
        'other_sources': OTHER_RECEIVE_SOURCES,
        'fabric_types': OrderItemFabric.FabricType.choices,
        'color_themes': TmoBalance.ColorTheme.choices,
        'badges': _nav_badges(),
    })


@tmo_required
@require_POST
def tmo_create_balance_view(request):
    try:
        bal = create_tmo_balance(
            name=request.POST.get('name', ''),
            description=request.POST.get('description', ''),
            color_theme=request.POST.get('color_theme', 'indigo'),
            user=request.user,
        )
        messages.success(request, f"Yangi balans «{bal.name}» yaratildi.")
        return redirect(f"{reverse('tmo:other_balances')}?balans={bal.id}")
    except TmoError as exc:
        messages.error(request, str(exc))
    return redirect('tmo:other_balances')


@tmo_required
@require_POST
def tmo_delete_balance_view(request, balance_id):
    balance = get_object_or_404(TmoBalance, id=balance_id)
    try:
        name = balance.name
        delete_tmo_balance(balance, user=request.user)
        messages.success(request, f"«{name}» balansi o'chirildi (qoldig'i 0 edi).")
    except TmoError as exc:
        messages.error(request, str(exc))
        return redirect(f"{reverse('tmo:other_balances')}?balans={balance.id}")
    return redirect('tmo:other_balances')


@tmo_required
@require_POST
def tmo_receive_balance_lot(request, balance_id):
    target_id = (request.POST.get('balance_id') or '').strip()
    bal_id = int(target_id) if target_id.isdigit() else balance_id
    balance = get_object_or_404(TmoBalance, id=bal_id, is_active=True)

    lot_code = (request.POST.get('lot_code') or '').strip()
    source = (request.POST.get('source') or TmoLot.Source.INITIAL_STOCK).strip()
    order_id = (request.POST.get('order_id') or '').strip()
    order = Order.objects.filter(id=int(order_id), is_new_flow=True).first() if order_id.isdigit() else None
    lines_data = _extract_post_lines(request)

    try:
        r_date = parse_date_or_today(request.POST.get('received_date'), label="Sana")
        lot, created_lines = receive_balance_lot(
            balance=balance,
            lot_code=lot_code,
            source=source,
            lines_data=lines_data,
            user=request.user,
            supplier_name=(request.POST.get('supplier_name') or '').strip(),
            received_date=r_date,
            note=(request.POST.get('note') or '').strip(),
            order=order,
            require_origin=True,
        )
        total_kg = sum((ln.received_kg for ln in created_lines), ZERO)
        messages.success(request, f"«{balance.name}» balansiga «{lot.lot_code}» qabul qilindi: {total_kg} kg "
                                  f"({lot.supplier_name} dan).")
    except TmoError as exc:
        messages.error(request, str(exc))
    return redirect(f"{reverse('tmo:other_balances')}?balans={balance.id}")


@tmo_required
def tmo_receive_hub_view(request):
    tab = (request.GET.get('tab') or 'manual').strip()
    if tab not in ('manual', 'dyehouse'):
        tab = 'manual'
    mode = (request.GET.get('mode') or 'order').strip()
    if mode not in ('order', 'other'):
        mode = 'order'

    orders = list(_receivable_orders_qs()[:300])
    order_param = (request.GET.get('order') or '').strip()
    selected_order = None
    intake_articles = []
    intake_rows = []
    if order_param.isdigit():
        selected_order = _receivable_orders_qs().filter(id=int(order_param)).first()
        if selected_order is not None:
            intake_articles, intake_rows = _build_order_article_intake_groups(selected_order)

    other_balances = list(get_active_other_balances())
    bal_param = (request.GET.get('balans') or '').strip()
    selected_balance_id = int(bal_param) if bal_param.isdigit() else (other_balances[0].id if other_balances else None)

    return render(request, 'tmo/receive.html', {
        'tab': tab,
        'mode': mode,
        'orders': orders,
        'selected_order': selected_order,
        'intake_articles': intake_articles,
        'intake_rows': intake_rows,
        'other_balances': other_balances,
        'selected_balance_id': selected_balance_id,
        'today_iso': timezone.localdate().isoformat(),
        'fabric_types': OrderItemFabric.FabricType.choices,
        'other_sources': OTHER_RECEIVE_SOURCES,
        'badges': _nav_badges(),
    })


@tmo_required
def tmo_receive_context_api(request):
    """Headerdagi bloklovchi 'Partiya qabul qilish' modali uchun faqat «Jarayonda» zakazlar, artikullar va balanslar API."""
    orders_qs = _receivable_orders_qs()[:300]
    order_id = (request.GET.get('order_id') or '').strip()
    selected_order = _receivable_orders_qs().filter(id=int(order_id)).first() if order_id.isdigit() else None

    payload = {
        'today_iso': timezone.localdate().isoformat(),
        'orders': [
            {
                'id': o.id,
                'order_number': o.order_number,
                'client_name': o.client_name,
                'status_label': o.get_status_display(),
            }
            for o in orders_qs
        ],
        'other_balances': [
            {'id': b.id, 'name': b.name, 'code': b.code}
            for b in get_active_other_balances()
        ],
        'other_sources': [{'value': k, 'label': v} for k, v in OTHER_RECEIVE_SOURCES],
        'fabric_types': [{'value': k, 'label': v} for k, v in OrderItemFabric.FabricType.choices],
        'selected_order': None,
        'articles': [],
    }
    if selected_order is not None:
        article_groups, _ = _build_order_article_intake_groups(selected_order)
        payload['selected_order'] = {
            'id': selected_order.id,
            'order_number': selected_order.order_number,
            'client_name': selected_order.client_name,
        }
        payload['articles'] = [
            {
                'index': g['index'],
                'order_item_id': g['order_item_id'],
                'article_code': g['article_code'],
                'article_name': g['article_name'],
                'quantity': g['quantity'],
                'prosjyot': g['prosjyot'],
                'planned_kg': float(g['planned_kg']),
                'received_kg': float(g['received_kg']),
                'remaining_kg': float(g['remaining_kg']),
                'rows': [
                    {
                        'idx': r['idx'],
                        'order_item_id': r['order_item_id'],
                        'batch_key': r['batch_key'],
                        'fabric_type': r['fabric_type'],
                        'fabric_type_label': r['fabric_type_label'],
                        'fabric_name': r['fabric_name'],
                        'is_merged': r['is_merged'],
                        'color': r['color'],
                        'factory_color_code': r['factory_color_code'],
                        'composition': r['composition'],
                        'planned_width_cm': r['planned_width_cm'],
                        'planned_gsm': r['planned_gsm'],
                        'planned_finished_kg': float(r['planned_finished_kg']),
                        'received_kg': float(r['received_kg']),
                        'remaining_kg': float(r['remaining_kg']),
                    }
                    for r in g['rows']
                ],
            }
            for g in article_groups
        ]
    return JsonResponse(payload)


@tmo_required
@require_POST
def tmo_receive_manual_post(request):
    mode = (request.POST.get('mode') or 'order').strip()
    lot_code = (request.POST.get('lot_code') or '').strip()
    source = (request.POST.get('source') or TmoLot.Source.DYE_HOUSE).strip()
    supplier_name = (request.POST.get('supplier_name') or '').strip()
    note = (request.POST.get('note') or '').strip()
    lines_data = _extract_post_lines(request)
    order_id = (request.POST.get('order_id') or '').strip()
    next_url = (request.POST.get('next') or '').strip()
    keep_page = next_url.startswith('/tmo/') and not next_url.startswith('/tmo/receive')

    try:
        r_date = parse_date_or_today(request.POST.get('received_date'), label="Qabul sanasi")
        if mode == 'other':
            bal_id = (request.POST.get('balance_id') or '').strip()
            balance = TmoBalance.objects.filter(id=int(bal_id), is_active=True).first() if bal_id.isdigit() else None
            if balance is None:
                raise TmoError("Tushish balansini tanlang.")
            order = Order.objects.filter(id=int(order_id), is_new_flow=True).first() if order_id.isdigit() else None
            lot, created_lines = receive_balance_lot(
                balance=balance,
                lot_code=lot_code,
                source=source,
                lines_data=lines_data,
                user=request.user,
                supplier_name=supplier_name,
                received_date=r_date,
                note=note,
                order=order,
            )
            total_kg = sum((ln.received_kg for ln in created_lines), ZERO)
            messages.success(
                request,
                f"«{balance.name}» balansiga «{lot.lot_code}» qabul qilindi: {len(created_lines)} qator, {total_kg} kg.",
            )
            if keep_page:
                return redirect(next_url)
            return redirect(f"{reverse('tmo:other_balances')}?balans={balance.id}")

        order = Order.objects.filter(id=int(order_id), is_new_flow=True).first() if order_id.isdigit() else None
        if order is None:
            raise TmoError("Zakazni tanlang.")
        balance_type, custom_balance = _resolve_balance_choice(request.POST.get('balance_type'))
        lot, created_lines = receive_order_lot(
            order,
            lot_code=lot_code,
            balance_type=balance_type or TmoLot.BalanceType.CUSTOM,
            custom_balance=custom_balance,
            source=source,
            lines_data=lines_data,
            user=request.user,
            supplier_name=supplier_name,
            received_date=r_date,
            note=note,
        )
        total_kg = sum((ln.received_kg for ln in created_lines), ZERO)
        messages.success(
            request,
            f"Partiya «{lot.lot_code}» ({lot.balance_label}) qabul qilindi: "
            f"{len(created_lines)} ta qator, jami {total_kg} kg. Endi tindirilib en/gramaj kiritiladi.",
        )
        if keep_page:
            return redirect(next_url)
        if lot.balance_type == TmoLot.BalanceType.MAIN_ORDER:
            return redirect(f"{reverse('tmo:order_detail', args=[order.id])}#tmo-lots")
        return redirect(f"{reverse('tmo:other_balances')}?balans={lot.custom_balance_id}")
    except TmoError as exc:
        messages.error(request, str(exc))
    if keep_page:
        return redirect(next_url)
    err_url = f"{reverse('tmo:receive')}?mode={'other' if mode == 'other' else 'order'}"
    if order_id.isdigit() and mode != 'other':
        err_url += f"&order={order_id}"
    return redirect(err_url)


@tmo_required
def tmo_leftovers_view(request):
    return tmo_other_balances_view(request, default_balance_code='LEFTOVER')


@tmo_required
@require_POST
def tmo_receive_leftover(request):
    lot_code = (request.POST.get('lot_code') or '').strip()
    source = (request.POST.get('source') or TmoLot.Source.INITIAL_STOCK).strip()
    supplier_name = (request.POST.get('supplier_name') or '').strip()
    note = (request.POST.get('note') or '').strip()
    lines_data = _extract_post_lines(request)

    try:
        r_date = parse_date_or_today(request.POST.get('received_date'), label="Sana")
        lot, created_lines = receive_leftover_lot(
            lot_code=lot_code,
            source=source,
            lines_data=lines_data,
            user=request.user,
            supplier_name=supplier_name,
            received_date=r_date,
            note=note,
        )
        total_kg = sum((ln.received_kg for ln in created_lines), ZERO)
        messages.success(request, f"Ostatka «{lot.lot_code}» qabul qilindi: {total_kg} kg.")
    except TmoError as exc:
        messages.error(request, str(exc))
    return redirect('tmo:leftovers')


@tmo_required
def tmo_samples_view(request):
    return tmo_other_balances_view(request, default_balance_code='SAMPLE')


@tmo_required
@require_POST
def tmo_receive_sample(request):
    lot_code = (request.POST.get('lot_code') or '').strip()
    source = (request.POST.get('source') or TmoLot.Source.DYE_HOUSE).strip()
    if source not in (TmoLot.Source.DYE_HOUSE, TmoLot.Source.PURCHASE):
        source = TmoLot.Source.DYE_HOUSE
    order_id = (request.POST.get('order_id') or '').strip()
    order = Order.objects.filter(id=order_id, is_new_flow=True).first() if order_id.isdigit() else None
    lines_data = _extract_post_lines(request)

    try:
        r_date = parse_date_or_today(request.POST.get('received_date'), label="Sana")
        lot, created_lines = _create_lot_and_lines(
            order=order,
            lot_code=lot_code,
            stream=TmoLot.Stream.ORDER,
            balance_type=TmoLot.BalanceType.SAMPLE,
            source=source,
            lines_data=lines_data,
            user=request.user,
            supplier_name=(request.POST.get('supplier_name') or '').strip(),
            received_date=r_date,
            note=(request.POST.get('note') or '').strip(),
            sync_order_receipts=False,
        )
        total_kg = sum((ln.received_kg for ln in created_lines), ZERO)
        messages.success(request, f"Namuna matosi «{lot.lot_code}» qabul qilindi: {total_kg} kg.")
    except TmoError as exc:
        messages.error(request, str(exc))
    return redirect('tmo:samples')


@tmo_required
def tmo_source_report(request):
    """Oylik "Qayerdan qancha" hisoboti (egasi C20): manba/yetkazib beruvchi bo'yicha kg va zakazlar kesimi."""
    from django.http import HttpResponse

    from production.tmo_report import build_source_report, parse_month, source_report_xlsx

    first = parse_month(request.GET.get('oy'), today=timezone.localdate())
    report = build_source_report(first)
    if request.GET.get('format') == 'xlsx':
        response = HttpResponse(
            source_report_xlsx(report),
            content_type='application/vnd.openxmlformats-officedocument.spreadsheetml.sheet',
        )
        response['Content-Disposition'] = f'attachment; filename="TMO_qayerdan_qancha_{first:%Y-%m}.xlsx"'
        return response

    prev_month = (first - datetime.timedelta(days=1)).replace(day=1)
    next_month = (first + datetime.timedelta(days=32)).replace(day=1)
    this_month = timezone.localdate().replace(day=1)
    return render(request, 'tmo/source_report.html', {
        'report': report,
        'month_value': f"{first:%Y-%m}",
        'prev_month': f"{prev_month:%Y-%m}",
        'next_month': f"{next_month:%Y-%m}" if next_month <= this_month else '',
        'badges': _nav_badges(),
    })
