"""
Managerlar NEW: matolarni "Asosiy mato" va "Aksesuar" bo'yicha ajratish,
zakaz ichida eni + gr/m2 + rang kodi + tarkibi bir xil bo'lgan mato va aksesuarlarni
bitta bo'yoqxona / sklad partiyasiga birlashtirish hamda sklad qabulini (% yopilish) hisoblash.
"""
import hashlib
import re
from collections import OrderedDict, defaultdict
from decimal import Decimal

from django.db.models import Sum

from production.models import OrderFabricReceipt, OrderItemFabric

ZERO = Decimal('0')
HUNDRED = Decimal('100')
PCT_QUANT = Decimal('0.1')


def _norm_text(value):
    return re.sub(r'\s+', ' ', (value or '').strip()).lower()


def fabric_batch_key(fabric):
    """
    Bir xil bo'yoqxona partiyasi kalitini qaytaradi: (key, can_merge).
    Shart (egasi 2026-12-08): eni + gr/m2 + fabrika rang kodi (bo'lmasa rang nomi) + tarkibi bir xil bo'lsa
    butun zakaz bo'yicha (asosiy + aksesuar) bitta partiya bo'lib birlashadi.
    Eni, gr/m2 yoki rang kodi/rangi kiritilmagan qatorlar xato bilan birlashib ketmasligi uchun alohida qoladi.
    """
    width = fabric.width_cm
    gsm = fabric.density_gsm
    code_norm = _norm_text(fabric.factory_color_code)
    color_norm = _norm_text(fabric.color)
    color_key = f"code:{code_norm}" if code_norm else (f"color:{color_norm}" if color_norm else "")
    comp_norm = _norm_text(fabric.composition)

    if width is not None and gsm is not None and color_key:
        raw_key = f"w:{width}|g:{gsm}|c:{color_key}|t:{comp_norm}"
        if len(raw_key) > 300:
            raw_key = f"w:{width}|g:{gsm}|h:{hashlib.sha1(raw_key.encode()).hexdigest()}"
        return raw_key, True
    return f"single:{fabric.id}", False


def compute_closure(planned_kg, received_kg):
    """Reja (tayyor mato kg) va fakt (sklad qabuli kg) asosida yopilish foizi, farq va holatni hisoblaydi."""
    planned = Decimal(planned_kg or 0)
    received = Decimal(received_kg or 0)
    diff_kg = received - planned
    if planned > ZERO:
        closure_pct = (received / planned * HUNDRED).quantize(PCT_QUANT)
        diff_pct = (closure_pct - Decimal('100.0')).quantize(PCT_QUANT) if received > ZERO else Decimal('0.0')
    else:
        closure_pct = Decimal('0.0')
        diff_pct = Decimal('0.0')
    remaining_kg = max(ZERO, planned - received)
    bar_pct = min(HUNDRED, closure_pct) if closure_pct > ZERO else ZERO

    if received <= ZERO:
        status = 'waiting'
    elif planned <= ZERO or received > planned:
        status = 'over'
    elif received == planned:
        status = 'exact'
    else:
        status = 'partial'

    return {
        'planned_kg': planned,
        'received_kg': received,
        'diff_kg': diff_kg,
        'closure_pct': closure_pct,
        'diff_pct': diff_pct,
        'remaining_kg': remaining_kg,
        'bar_pct': bar_pct,
        'has_receipts': received > ZERO,
        'status': status,
    }


def _unique_ordered(values):
    seen = []
    for val in values:
        if val and val not in seen:
            seen.append(val)
    return seen


def build_order_fabric_batches(order, items=None):
    """
    Zakazning barcha artikullaridan mato/aksesuar qismlarini bo'yoqxona partiyalari bo'yicha birlashtiradi
    va `OrderFabricReceipt` qabullari bilan solishtiradi.
    """
    if items is None:
        items = list(order.items.select_related('article').prefetch_related('fabrics').order_by('id'))
    receipts = list(order.fabric_receipts.select_related('received_by').order_by('-received_date', '-id'))

    receipts_by_key = defaultdict(list)
    for receipt in receipts:
        receipts_by_key[receipt.batch_key].append(receipt)

    groups = OrderedDict()
    main_finished_kg = ZERO
    accessory_finished_kg = ZERO

    for item in items:
        for fabric in item.fabrics.all():
            fin_kg = fabric.finished_kg
            raw_kg = fabric.raw_kg
            if fabric.fabric_type == OrderItemFabric.FabricType.ACCESSORY:
                accessory_finished_kg += fin_kg
            else:
                main_finished_kg += fin_kg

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
                    'parts': [],
                    'planned_finished_kg': ZERO,
                    'planned_raw_kg': ZERO,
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

            group['parts'].append({
                'fabric_id': fabric.id,
                'article_code': item.article_code,
                'article_name': item.article.name if item.article_id else '',
                'fabric_type': fabric.fabric_type,
                'fabric_type_label': fabric.get_fabric_type_display(),
                'name': fabric.name,
                'finished_kg': fin_kg,
                'raw_kg': raw_kg,
            })
            group['planned_finished_kg'] += fin_kg
            group['planned_raw_kg'] += raw_kg
            if fabric.fabric_type == OrderItemFabric.FabricType.ACCESSORY:
                group['has_accessory'] = True
            else:
                group['has_main'] = True

    batches = []
    matched_keys = set()
    planned_total = ZERO
    planned_raw_total = ZERO
    received_total = ZERO
    closed_count = 0
    merged_count = 0

    for idx, (key, group) in enumerate(groups.items(), start=1):
        matched_keys.add(key)
        batch_receipts = receipts_by_key.get(key, [])
        batch_received_kg = sum((r.received_kg or ZERO for r in batch_receipts), ZERO)
        closure = compute_closure(group['planned_finished_kg'], batch_received_kg)

        names = ' + '.join(_unique_ordered(p['name'] for p in group['parts']))
        color_tag = group['factory_color_code'] or group['color']
        label = f"{names} · {color_tag}" if color_tag else names
        article_codes = _unique_ordered(p['article_code'] for p in group['parts'])
        is_merged = len(group['parts']) > 1

        if is_merged:
            merged_count += 1
        if batch_received_kg >= group['planned_finished_kg'] > ZERO:
            closed_count += 1

        planned_total += group['planned_finished_kg']
        planned_raw_total += group['planned_raw_kg']
        received_total += batch_received_kg

        batches.append({
            'index': idx,
            'key': key,
            'can_merge': group['can_merge'],
            'is_merged': is_merged,
            'parts': group['parts'],
            'names': names,
            'label': label[:250],
            'article_codes': article_codes,
            'has_main': group['has_main'],
            'has_accessory': group['has_accessory'],
            'width_cm': group['width_cm'],
            'density_gsm': group['density_gsm'],
            'color': group['color'],
            'factory_color_code': group['factory_color_code'],
            'composition': group['composition'],
            'planned_finished_kg': group['planned_finished_kg'],
            'planned_raw_kg': group['planned_raw_kg'],
            'receipts': batch_receipts,
            **closure,
        })

    unmatched_receipts = [r for r in receipts if r.batch_key not in matched_keys]
    for r in unmatched_receipts:
        received_total += r.received_kg or ZERO

    summary_closure = compute_closure(planned_total, received_total)
    summary = {
        'batch_count': len(batches),
        'merged_batch_count': merged_count,
        'closed_batches_count': closed_count,
        'main_finished_kg': main_finished_kg,
        'accessory_finished_kg': accessory_finished_kg,
        'planned_finished_kg': planned_total,
        'planned_raw_kg': planned_raw_total,
        **summary_closure,
    }

    return {
        'batches': batches,
        'unmatched_receipts': unmatched_receipts,
        'summary': summary,
    }


def order_fabric_closure_map(order_ids):
    """Zakazlar ro'yxati uchun barcha zakazlarning mato yopilish foizini 2 ta so'rovda hisoblaydi."""
    ids = list(order_ids or [])
    if not ids:
        return {}

    planned_by_order = defaultdict(Decimal)
    fabrics = OrderItemFabric.objects.filter(order_item__order_id__in=ids).select_related('order_item')
    for fabric in fabrics:
        planned_by_order[fabric.order_item.order_id] += fabric.finished_kg

    received_by_order = {
        row['order_id']: row['s'] or ZERO
        for row in OrderFabricReceipt.objects.filter(order_id__in=ids).values('order_id').annotate(s=Sum('received_kg'))
    }

    result = {}
    for oid in ids:
        planned = planned_by_order.get(oid, ZERO)
        received = received_by_order.get(oid, ZERO)
        result[oid] = compute_closure(planned, received)
    return result
