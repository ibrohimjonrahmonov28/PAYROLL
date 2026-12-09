"""
Tayyor Mato Ombori (TMO) views:
- /tmo/ — Zakazlar kesimida TMO boshqaruv paneli;
- /tmo/orders/<id>/ — Zakaz partiyalari va yangi barkas/partiya qabuli (Asosiy mato + Aksesuar, Asosiy zakaz / Namuna);
- /tmo/lots/ — Barcha partiya qatorlari, en/gramaj o'lchovi, kesimga/sotuvga/ostatkaga harakatlar;
- /tmo/dispatches/ — Kesim bilan "Orada" turgan yuklar va qaytish tasdiqlari;
- /tmo/leftovers/ — Alohida Ostatka matolar balansi;
- /tmo/samples/ — Alohida Namuna matolar balansi.
"""
import functools
from collections import defaultdict
from decimal import Decimal

from django.contrib import messages
from django.db.models import Q, Sum
from django.shortcuts import get_object_or_404, redirect, render
from django.urls import reverse
from django.utils import timezone
from django.views.decorators.http import require_POST

from production.manager_new_fabrics import build_order_fabric_batches, order_fabric_closure_map
from production.models import Order, OrderItemFabric, TmoLot, TmoLotLine, TmoMovement
from production.tmo_services import (
    TmoError,
    _create_lot_and_lines,
    issue_direct,
    net_cutting_kg_for_line,
    parse_date_or_today,
    receive_leftover_lot,
    receive_order_lot,
    return_from_cutting,
    save_measurements,
    send_to_cutting,
    tmo_accept_return,
    tmo_reject_return,
    transfer_to_leftover,
)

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
    return {
        'main_stock_kg': by_bal[TmoLot.BalanceType.MAIN_ORDER],
        'sample_stock_kg': by_bal[TmoLot.BalanceType.SAMPLE],
        'leftover_stock_kg': by_bal[TmoLot.BalanceType.LEFTOVER],
        'resting_lines_count': resting_cnt,
        'pending_cutting_kg': pending_cutting_kg,
    }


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
    rows = []
    for idx in request.POST.getlist('line_idx'):
        rows.append({
            'batch_key': (request.POST.get(f'line-{idx}-batch_key') or '').strip(),
            'fabric_type': (request.POST.get(f'line-{idx}-fabric_type') or default_type).strip(),
            'fabric_name': (request.POST.get(f'line-{idx}-fabric_name') or '').strip(),
            'color': (request.POST.get(f'line-{idx}-color') or '').strip(),
            'factory_color_code': (request.POST.get(f'line-{idx}-factory_color_code') or '').strip(),
            'composition': (request.POST.get(f'line-{idx}-composition') or '').strip(),
            'planned_width_cm': (request.POST.get(f'line-{idx}-planned_width_cm') or '').strip(),
            'planned_gsm': (request.POST.get(f'line-{idx}-planned_gsm') or '').strip(),
            'received_kg': (request.POST.get(f'line-{idx}-received_kg') or '').strip(),
            'received_rolls': (request.POST.get(f'line-{idx}-received_rolls') or '').strip(),
        })
    return rows


@tmo_required
def tmo_dashboard(request):
    search = request.GET.get('q', '').strip()
    status_filter = request.GET.get('status', 'active').strip()

    orders_qs = Order.objects.filter(is_new_flow=True).select_related('manager')
    if status_filter == 'completed':
        orders_qs = orders_qs.filter(status=Order.Status.COMPLETED)
    elif status_filter == 'all':
        orders_qs = orders_qs.exclude(status__in=[Order.Status.ARCHIVED, Order.Status.CANCELLED])
    else:
        status_filter = 'active'
        orders_qs = orders_qs.filter(
            status__in=[Order.Status.IN_PROGRESS, Order.Status.CONFIRMED, Order.Status.IN_CUTTING, Order.Status.IN_SEWING]
        )

    if search:
        orders_qs = orders_qs.filter(
            Q(order_number__icontains=search) | Q(client_name__icontains=search) | Q(items__article_code__icontains=search)
        ).distinct()

    orders = list(orders_qs.order_by('-created_at', '-id')[:100])
    order_ids = [o.id for o in orders]
    closure_map = order_fabric_closure_map(order_ids)

    stock_by_order = defaultdict(lambda: {'stock_kg': ZERO, 'sample_kg': ZERO, 'resting': 0, 'ready': 0, 'lots_count': 0})
    if order_ids:
        seen_lots = set()
        for ln in TmoLotLine.objects.filter(lot__order_id__in=order_ids).select_related('lot'):
            st = stock_by_order[ln.lot.order_id]
            if ln.lot_id not in seen_lots:
                seen_lots.add(ln.lot_id)
                st['lots_count'] += 1
            if ln.lot.balance_type == TmoLot.BalanceType.SAMPLE:
                st['sample_kg'] += ln.current_kg or ZERO
            elif ln.lot.balance_type == TmoLot.BalanceType.MAIN_ORDER:
                st['stock_kg'] += ln.current_kg or ZERO
                if (ln.current_kg or ZERO) > ZERO:
                    if ln.is_measured:
                        st['ready'] += 1
                    else:
                        st['resting'] += 1

    for o in orders:
        o.fabric_closure = closure_map.get(o.id)
        o.tmo_stats = stock_by_order[o.id]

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
    fabric_plan = build_order_fabric_batches(order)

    lines_qs = (
        TmoLotLine.objects.filter(lot__order=order)
        .select_related('lot', 'lot__created_by', 'measured_by')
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

    sample_kg = sum((ln.current_kg or ZERO for ln in lines if ln.lot.balance_type == TmoLot.BalanceType.SAMPLE), ZERO)
    order_stock_kg = sum((ln.current_kg or ZERO for ln in lines if ln.lot.balance_type == TmoLot.BalanceType.MAIN_ORDER), ZERO)
    recent_movements = (
        TmoMovement.objects.filter(line__lot__order=order)
        .select_related('line', 'line__lot', 'created_by', 'resolved_by')
        .order_by('-created_at', '-id')[:40]
    )

    return render(request, 'tmo/order_detail.html', {
        'order': order,
        'fabric_batches': fabric_plan['batches'],
        'fabric_summary': fabric_plan['summary'],
        'intake_rows': intake_rows,
        'lines': lines,
        'order_stock_kg': order_stock_kg,
        'sample_kg': sample_kg,
        'recent_movements': recent_movements,
        'today_iso': timezone.localdate().isoformat(),
        'badges': _nav_badges(),
    })


@tmo_required
@require_POST
def tmo_receive_order_lot(request, order_id):
    order = get_object_or_404(Order, id=order_id, is_new_flow=True)
    lot_code = (request.POST.get('lot_code') or '').strip()
    balance_type = (request.POST.get('balance_type') or TmoLot.BalanceType.MAIN_ORDER).strip()
    source = (request.POST.get('source') or TmoLot.Source.DYE_HOUSE).strip()
    supplier_name = (request.POST.get('supplier_name') or '').strip()
    note = (request.POST.get('note') or '').strip()
    lines_data = _extract_post_lines(request)

    try:
        r_date = parse_date_or_today(request.POST.get('received_date'), label="Qabul sanasi")
        lot, created_lines = receive_order_lot(
            order,
            lot_code=lot_code,
            balance_type=balance_type,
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
            f"Partiya «{lot.lot_code}» ({lot.get_balance_type_display()}) qabul qilindi: "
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

    qs = TmoLotLine.objects.select_related('lot', 'lot__order', 'measured_by').order_by('-lot__received_date', '-id')
    if balance in TmoLot.BalanceType.values:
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
    return render(request, 'tmo/lots_list.html', {
        'lines': lines,
        'balance': balance,
        'state': state,
        'q': q,
        'balance_choices': TmoLot.BalanceType.choices,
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
    try:
        mv, new_line = transfer_to_leftover(
            line,
            kg=request.POST.get('kg'),
            rolls=request.POST.get('rolls'),
            user=request.user,
            note=request.POST.get('note', ''),
        )
        messages.success(
            request,
            f"«{line.fabric_name}» dan {mv.kg} kg Ostatka balansiga («{new_line.lot.lot_code}») o'tkazildi.",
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


@tmo_required
def tmo_leftovers_view(request):
    show_empty = request.GET.get('hammasi') == '1'
    q = request.GET.get('q', '').strip()
    qs = (
        TmoLotLine.objects.filter(lot__balance_type=TmoLot.BalanceType.LEFTOVER)
        .select_related('lot', 'lot__order', 'measured_by')
        .order_by('-lot__received_date', '-id')
    )
    if not show_empty:
        qs = qs.filter(current_kg__gt=0)
    if q:
        qs = qs.filter(
            Q(lot__lot_code__icontains=q) | Q(fabric_name__icontains=q) | Q(color__icontains=q)
            | Q(factory_color_code__icontains=q) | Q(lot__supplier_name__icontains=q)
        )
    lines = _annotate_lines(qs[:200])
    stock_total = sum((ln.current_kg or ZERO for ln in lines if ln.current_kg > 0), ZERO)

    return render(request, 'tmo/leftovers.html', {
        'lines': lines,
        'stock_total': stock_total,
        'show_empty': show_empty,
        'q': q,
        'today_iso': timezone.localdate().isoformat(),
        'leftover_sources': [
            (TmoLot.Source.INITIAL_STOCK, "Boshlang'ich qoldiq (1 martalik)"),
            (TmoLot.Source.DEPARTMENT_RETURN, "Bo'limdan qaytgan"),
            (TmoLot.Source.PURCHASE, "Ko'chadan sotib olingan"),
        ],
        'fabric_types': OrderItemFabric.FabricType.choices,
        'badges': _nav_badges(),
    })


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
    show_empty = request.GET.get('hammasi') == '1'
    q = request.GET.get('q', '').strip()
    qs = (
        TmoLotLine.objects.filter(lot__balance_type=TmoLot.BalanceType.SAMPLE)
        .select_related('lot', 'lot__order', 'measured_by')
        .order_by('-lot__received_date', '-id')
    )
    if not show_empty:
        qs = qs.filter(current_kg__gt=0)
    if q:
        qs = qs.filter(
            Q(lot__lot_code__icontains=q) | Q(lot__order__order_number__icontains=q)
            | Q(fabric_name__icontains=q) | Q(color__icontains=q)
        )
    lines = _annotate_lines(qs[:200])
    stock_total = sum((ln.current_kg or ZERO for ln in lines if ln.current_kg > 0), ZERO)
    orders = Order.objects.filter(is_new_flow=True).exclude(
        status__in=[Order.Status.ARCHIVED, Order.Status.CANCELLED]
    ).order_by('-created_at')[:100]

    return render(request, 'tmo/samples.html', {
        'lines': lines,
        'stock_total': stock_total,
        'show_empty': show_empty,
        'q': q,
        'orders': orders,
        'today_iso': timezone.localdate().isoformat(),
        'sample_sources': [
            (TmoLot.Source.DYE_HOUSE, "Bo'yoqxona (Barkas)"),
            (TmoLot.Source.PURCHASE, "Ko'chadan sotib olingan"),
        ],
        'fabric_types': OrderItemFabric.FabricType.choices,
        'badges': _nav_badges(),
    })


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
