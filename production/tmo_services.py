"""
Tayyor Mato Ombori (TMO) xizmatlari (egasi talabi 2026-12-09):
- 2 oqimda kirim: Zakazlar bo'yicha (Asosiy zakaz / Namuna balansi) va Ostatka (boshlang'ich qoldiq / qaytish / o'tkazma);
- Bitta partiyada Asosiy mato va alohida Aksesuarlar (hammasini to'ldirish majburiy emas);
- Kesimga berishdan oldin 2 ta gramaj va 3 ta en o'lchovi majburiy ("Tindirilmoqda" -> "Tayyor");
- Kesimga chiqim 2 bosqichli ("Orada" -> Kesimchi qabul/rad qiladi);
- Kesimdan ortib qaytgan mato o'sha partiyaga qaytadi (ostatkaga tushmaydi; faqat maxsus "Ostatkaga o'tkazish" amali bilan).
"""
import datetime
from decimal import Decimal, InvalidOperation

from django.db import transaction
from django.db.models import Sum
from django.utils import timezone
from django.utils.text import slugify

from production.models import (
    OrderChangeLog,
    OrderFabricReceipt,
    OrderItem,
    OrderItemFabric,
    TmoBalance,
    TmoLot,
    TmoLotLine,
    TmoMovement,
)

ZERO = Decimal('0')


class TmoError(Exception):
    """Foydalanuvchiga ko'rsatiladigan TMO biznes xatosi."""


def ensure_default_tmo_balances():
    """Standart 'Ostatka' va 'Namuna' tizim balanslarini mavjudligini kafolatlaydi."""
    leftover_bal, _ = TmoBalance.objects.get_or_create(
        code='LEFTOVER',
        defaults={
            'name': 'Ostatka',
            'description': "Boshlang'ich qoldiq, bo'limlardan qaytgan va ostatkaga o'tkazilgan matolar",
            'color_theme': TmoBalance.ColorTheme.AMBER,
            'is_system': True,
            'is_active': True,
        },
    )
    sample_bal, _ = TmoBalance.objects.get_or_create(
        code='SAMPLE',
        defaults={
            'name': 'Namuna',
            'description': "Namuna (obrazets) va modelxona uchun tushgan matolar",
            'color_theme': TmoBalance.ColorTheme.PURPLE,
            'is_system': True,
            'is_active': True,
        },
    )
    return leftover_bal, sample_bal


def get_active_other_balances():
    """Barcha faol 'Boshqa balans'lar (Ostatka, Namuna va sklad masteri yaratgan balanslar)."""
    ensure_default_tmo_balances()
    return TmoBalance.objects.filter(is_active=True).order_by('-is_system', 'id')


def _balance_type_for_custom(balance):
    if balance.code == 'LEFTOVER':
        return TmoLot.BalanceType.LEFTOVER
    if balance.code == 'SAMPLE':
        return TmoLot.BalanceType.SAMPLE
    return TmoLot.BalanceType.CUSTOM


def balance_stock_summary(balance):
    """Balansdagi qoldiq va faol harakatlar yig'indisi hamda o'chirish ruxsati (faqat 0 bo'lsa)."""
    lines_agg = TmoLotLine.objects.filter(lot__custom_balance=balance).aggregate(
        kg=Sum('current_kg'),
        rolls=Sum('current_rolls'),
    )
    current_kg = lines_agg['kg'] or ZERO
    current_rolls = int(lines_agg['rolls'] or 0)
    active_lines = TmoLotLine.objects.filter(lot__custom_balance=balance, current_kg__gt=0).count()

    pending_count = TmoMovement.objects.filter(
        line__lot__custom_balance=balance,
        status=TmoMovement.Status.PENDING,
    ).count()
    sent_cutting = TmoMovement.objects.filter(
        line__lot__custom_balance=balance,
        kind=TmoMovement.Kind.TO_CUTTING,
        status=TmoMovement.Status.ACCEPTED,
    ).aggregate(s=Sum('kg'))['s'] or ZERO
    ret_cutting = TmoMovement.objects.filter(
        line__lot__custom_balance=balance,
        kind=TmoMovement.Kind.RETURN_FROM_CUTTING,
    ).exclude(status=TmoMovement.Status.REJECTED).aggregate(s=Sum('kg'))['s'] or ZERO
    in_cutting_kg = max(ZERO, sent_cutting - ret_cutting)

    can_delete = (
        not balance.is_system
        and balance.is_active
        and current_kg <= ZERO
        and current_rolls == 0
        and pending_count == 0
        and in_cutting_kg <= ZERO
    )
    return {
        'current_kg': current_kg,
        'current_rolls': current_rolls,
        'active_lines': active_lines,
        'pending_count': pending_count,
        'in_cutting_kg': in_cutting_kg,
        'can_delete': can_delete,
    }


def create_tmo_balance(*, name, description='', color_theme='indigo', user=None):
    """Sklad masteri tomonidan erkin yangi balans yaratish."""
    ensure_default_tmo_balances()
    clean_name = str(name or '').strip()
    if len(clean_name) < 2 or len(clean_name) > 120:
        raise TmoError("Balans nomi 2 tadan 120 tagacha belgidan iborat bo'lishi kerak.")
    if clean_name.lower() == 'asosiy zakaz':
        raise TmoError("«Asosiy zakaz» tizim nomi sifatida band.")
    if TmoBalance.objects.filter(is_active=True, name__iexact=clean_name).exists():
        raise TmoError(f"«{clean_name}» nomli balans allaqachon mavjud.")

    clean_desc = str(description or '').strip()[:250]
    theme = str(color_theme or 'indigo').strip()
    if theme not in TmoBalance.ColorTheme.values:
        theme = TmoBalance.ColorTheme.INDIGO

    base_slug = slugify(clean_name).upper().replace('-', '_')
    base_code = (base_slug or 'BAL')[:42]
    code = base_code
    suffix = 2
    while TmoBalance.objects.filter(code=code).exists():
        code = f"{base_code}_{suffix}"[:50]
        suffix += 1

    return TmoBalance.objects.create(
        name=clean_name,
        code=code,
        description=clean_desc,
        color_theme=theme,
        is_system=False,
        is_active=True,
        created_by=user,
    )


def delete_tmo_balance(balance, *, user=None):
    """Erkin balansni o'chirish: faqat qoldiq va orada/kesimdagi matolar 0 bo'lsagina ruxsat."""
    with transaction.atomic():
        locked = TmoBalance.objects.select_for_update().get(id=balance.id)
        if locked.is_system:
            raise TmoError("Asosiy tizim balansini (Ostatka / Namuna) o'chirib bo'lmaydi.")
        if not locked.is_active:
            raise TmoError("Bu balans allaqachon o'chirilgan.")

        summary = balance_stock_summary(locked)
        if summary['current_kg'] > ZERO or summary['current_rolls'] > 0:
            raise TmoError(
                f"«{locked.name}» balansida qoldiq bor ({summary['current_kg']} kg) — faqat 0 bo'lsagina o'chirish mumkin."
            )
        if summary['pending_count'] > 0 or summary['in_cutting_kg'] > ZERO:
            raise TmoError(
                f"«{locked.name}» balansidagi mato hali kesimda yoki tasdiq kutilmoqda — 0 bo'lmaguncha o'chirib bo'lmaydi."
            )

        if TmoLot.objects.filter(custom_balance=locked).exists():
            locked.is_active = False
            locked.deleted_at = timezone.now()
            locked.save(update_fields=['is_active', 'deleted_at'])
            return 'soft'
        locked.delete()
        return 'hard'


def parse_decimal(value, label, *, required=True, min_val=None, max_val=None, max_digits=10, decimal_places=2):
    text = str(value if value is not None else '').strip().replace(' ', '').replace('\u00a0', '').replace(',', '.')
    if not text:
        if required:
            raise TmoError(f"{label}ni kiriting.")
        return None
    try:
        num = Decimal(text)
    except InvalidOperation:
        raise TmoError(f"{label} to'g'ri son bo'lishi kerak.")
    if not num.is_finite():
        raise TmoError(f"{label} to'g'ri son bo'lishi kerak.")
    if num.normalize().as_tuple().exponent < -decimal_places:
        raise TmoError(f"{label}: verguldan keyin ko'pi bilan {decimal_places} ta raqam bo'lsin.")
    limit = Decimal(10) ** (max_digits - decimal_places)
    if abs(num) >= limit:
        raise TmoError(f"{label} juda katta.")
    if min_val is not None and num < Decimal(min_val):
        raise TmoError(f"{label} kamida {min_val} bo'lishi kerak.")
    if max_val is not None and num > Decimal(max_val):
        raise TmoError(f"{label} ko'pi bilan {max_val} bo'lishi kerak.")
    return num


def parse_kg(value, label="Og'irlik (kg)", *, required=True):
    kg = parse_decimal(value, label, required=required, max_digits=10, decimal_places=2)
    if kg is not None and kg <= ZERO:
        raise TmoError(f"{label} 0 dan katta bo'lishi kerak.")
    return kg


def parse_rolls(value, label="Rulon soni"):
    text = str(value if value is not None else '').strip()
    if not text:
        return 0
    if not text.isdigit():
        raise TmoError(f"{label} butun musbat son bo'lishi kerak.")
    rolls = int(text)
    if rolls > 100_000:
        raise TmoError(f"{label} juda katta.")
    return rolls


def parse_date_or_today(value, label="Sana"):
    text = str(value or '').strip()
    if not text:
        return timezone.localdate()
    try:
        return datetime.date.fromisoformat(text)
    except ValueError:
        raise TmoError(f"{label} noto'g'ri formatda.")


def _validate_and_normalize_lines(lines_data):
    """Qatorlar ro'yxatidan kamida 1 ta kg > 0 qatorni ajratib oladi; bo'shlarini tashlaydi."""
    normalized = []
    for idx, raw in enumerate(lines_data or [], start=1):
        kg_raw = str(raw.get('received_kg') if raw.get('received_kg') is not None else '').strip()
        rolls_raw = str(raw.get('received_rolls') if raw.get('received_rolls') is not None else '').strip()
        if not kg_raw and (not rolls_raw or rolls_raw == '0'):
            continue

        fabric_name = str(raw.get('fabric_name') or '').strip()
        if not kg_raw and rolls_raw:
            raise TmoError(f"{fabric_name or f'{idx}-qator'}: rulon yozilgan, lekin kg kiritilmagan.")
        kg = parse_kg(kg_raw, label=f"{fabric_name or f'{idx}-qator'} kg")
        rolls = parse_rolls(rolls_raw, label=f"{fabric_name or f'{idx}-qator'} rulon soni")
        if not fabric_name:
            raise TmoError(f"{idx}-qator: mato / aksesuar nomini kiriting.")
        if len(fabric_name) > 160:
            raise TmoError(f"{idx}-qator: nom 160 belgidan oshmasin.")

        fabric_type = raw.get('fabric_type') or OrderItemFabric.FabricType.MAIN
        if fabric_type not in OrderItemFabric.FabricType.values:
            fabric_type = OrderItemFabric.FabricType.MAIN

        width_cm = raw.get('planned_width_cm')
        gsm = raw.get('planned_gsm')
        oi_raw = str(raw.get('order_item_id') or '').strip()
        normalized.append({
            'order_item_id': int(oi_raw) if oi_raw.isdigit() else None,
            'batch_key': str(raw.get('batch_key') or '').strip()[:320],
            'fabric_type': fabric_type,
            'fabric_name': fabric_name,
            'color': str(raw.get('color') or '').strip()[:120],
            'factory_color_code': str(raw.get('factory_color_code') or '').strip()[:60],
            'composition': str(raw.get('composition') or '').strip()[:150],
            'planned_width_cm': int(width_cm) if width_cm not in (None, '') else None,
            'planned_gsm': int(gsm) if gsm not in (None, '') else None,
            'received_kg': kg,
            'received_rolls': rolls,
        })

    if not normalized:
        raise TmoError("Kamida bitta mato yoki aksesuar qatoriga kg kiriting.")
    return normalized


def _create_lot_and_lines(
    *,
    order,
    lot_code,
    stream,
    balance_type,
    source,
    lines_data,
    user,
    supplier_name='',
    received_date=None,
    note='',
    sync_order_receipts=False,
    custom_balance=None,
):
    clean_lot = str(lot_code or '').strip()[:100]
    if not clean_lot:
        raise TmoError("Partiya / Barkas raqamini kiriting.")
    if custom_balance is not None:
        if not custom_balance.is_active:
            raise TmoError(f"«{custom_balance.name}» balansi faol emas.")
        balance_type = _balance_type_for_custom(custom_balance)
    elif balance_type in (TmoLot.BalanceType.LEFTOVER, TmoLot.BalanceType.SAMPLE):
        leftover_bal, sample_bal = ensure_default_tmo_balances()
        custom_balance = leftover_bal if balance_type == TmoLot.BalanceType.LEFTOVER else sample_bal

    clean_supplier = str(supplier_name or '').strip()[:150]
    clean_note = str(note or '').strip()[:300]
    r_date = received_date if isinstance(received_date, datetime.date) else parse_date_or_today(received_date)
    cleaned_lines = _validate_and_normalize_lines(lines_data)

    with transaction.atomic():
        lot = TmoLot.objects.create(
            order=order,
            lot_code=clean_lot,
            stream=stream,
            balance_type=balance_type,
            custom_balance=custom_balance,
            source=source,
            supplier_name=clean_supplier,
            received_date=r_date,
            note=clean_note,
            created_by=user,
        )
        order_items_by_id = {}
        if order is not None:
            oi_ids = [e['order_item_id'] for e in cleaned_lines if e.get('order_item_id')]
            if oi_ids:
                order_items_by_id = {
                    oi.id: oi for oi in OrderItem.objects.filter(order=order, id__in=oi_ids)
                }
        created_lines = []
        total_kg = ZERO
        for entry in cleaned_lines:
            receipt = None
            if sync_order_receipts and order is not None and entry['batch_key']:
                label_color = entry['factory_color_code'] or entry['color']
                batch_label = f"{entry['fabric_name']} · {label_color}" if label_color else entry['fabric_name']
                receipt_note = lot.get_source_display()
                if clean_supplier:
                    receipt_note = f"{receipt_note}: {clean_supplier}"
                receipt = OrderFabricReceipt.objects.create(
                    order=order,
                    batch_key=entry['batch_key'],
                    batch_label=batch_label[:250],
                    received_kg=entry['received_kg'],
                    lot_code=clean_lot,
                    received_date=r_date,
                    note=receipt_note[:250],
                    received_by=user,
                )

            line = TmoLotLine.objects.create(
                lot=lot,
                order_item=order_items_by_id.get(entry.get('order_item_id')),
                batch_key=entry['batch_key'],
                fabric_type=entry['fabric_type'],
                fabric_name=entry['fabric_name'],
                color=entry['color'],
                factory_color_code=entry['factory_color_code'],
                composition=entry['composition'],
                planned_width_cm=entry['planned_width_cm'],
                planned_gsm=entry['planned_gsm'],
                received_kg=entry['received_kg'],
                received_rolls=entry['received_rolls'],
                current_kg=entry['received_kg'],
                current_rolls=entry['received_rolls'],
                order_receipt=receipt,
            )
            created_lines.append(line)
            total_kg += entry['received_kg']

        if order is not None:
            OrderChangeLog.objects.create(
                order=order,
                user=user,
                message=f"TMO qabuli ({lot.balance_label}): {clean_lot} — {total_kg} kg ({len(created_lines)} qator)"[:300],
            )
    return lot, created_lines


def receive_order_lot(
    order,
    *,
    lot_code,
    balance_type=TmoLot.BalanceType.MAIN_ORDER,
    custom_balance=None,
    source,
    lines_data,
    user,
    supplier_name='',
    received_date=None,
    note='',
):
    """Zakaz bo'yicha partiya qabuli: faqat «Jarayonda» zakazlar uchun Asosiy zakaz yoki Boshqa balansga tushadi."""
    if order is None:
        raise TmoError("Zakaz tanlanishi shart.")
    if order.status != TmoLot._meta.get_field('order').remote_field.model.Status.IN_PROGRESS:
        raise TmoError("Faqat menejer tomonidan «Jarayonda» deb belgilangan zakazlarga partiya qabul qilish mumkin.")
    if source not in (TmoLot.Source.DYE_HOUSE, TmoLot.Source.PURCHASE):
        raise TmoError("Manba 'Bo'yoqxona (Barkas)' yoki 'Ko'chadan sotib olingan' bo'lishi kerak.")

    if custom_balance is not None:
        resolved_balance_type = _balance_type_for_custom(custom_balance)
        sync_receipts = False
    else:
        if balance_type not in (TmoLot.BalanceType.MAIN_ORDER, TmoLot.BalanceType.SAMPLE):
            raise TmoError("Zakaz partiyasi uchun balans 'Asosiy zakaz' yoki 'Boshqa balans' bo'lishi kerak.")
        resolved_balance_type = balance_type
        sync_receipts = (balance_type == TmoLot.BalanceType.MAIN_ORDER)

    return _create_lot_and_lines(
        order=order,
        lot_code=lot_code,
        stream=TmoLot.Stream.ORDER,
        balance_type=resolved_balance_type,
        custom_balance=custom_balance,
        source=source,
        lines_data=lines_data,
        user=user,
        supplier_name=supplier_name,
        received_date=received_date,
        note=note,
        sync_order_receipts=sync_receipts,
    )


_AUTO_LOT_PREFIX = {'LEFTOVER': 'OST', 'SAMPLE': 'NAM'}


def _auto_balance_lot_code(balance, r_date):
    """Partiya raqami kiritilmasa (ostatkada muhim emas): <balans>-<YYMMDD>-<n>, masalan OST-261209-3."""
    prefix = _AUTO_LOT_PREFIX.get(balance.code) or (balance.code or 'BAL').split('_')[0][:12] or 'BAL'
    base = f"{prefix}-{r_date.strftime('%y%m%d')}-"
    used = TmoLot.objects.filter(custom_balance=balance, lot_code__startswith=base).values_list('lot_code', flat=True)
    numbers = [int(code[len(base):]) for code in used if code[len(base):].isdigit()]
    return f"{base}{max(numbers, default=0) + 1}"


def receive_balance_lot(
    *,
    balance,
    lot_code,
    source,
    lines_data,
    user,
    supplier_name='',
    received_date=None,
    note='',
    order=None,
    require_origin=False,
):
    """Istalgan faol 'Boshqa balans' ga kirim (Ostatka, Namuna yoki sklad masteri ochgan erkin balans).
    Egasi 2026-12-09: ostatkada mato tarkibi va partiya raqami muhim emas — muhimi qayerdan kelgani va kg.
    Shuning uchun partiya raqami bo'sh bo'lsa avtomatik beriladi, mato nomi bo'sh bo'lsa balans nomi yoziladi;
    `require_origin` (balans sahifasidagi qabul) bo'lsa «qayerdan keldi» (supplier_name) majburiy."""
    if balance is None or not balance.is_active:
        raise TmoError("Faol balans tanlanishi shart.")
    if order is not None and order.status != TmoLot._meta.get_field('order').remote_field.model.Status.IN_PROGRESS:
        raise TmoError("Faqat menejer tomonidan «Jarayonda» deb belgilangan zakazni tanlash mumkin.")
    if require_origin and not str(supplier_name or '').strip():
        raise TmoError("Qayerdan kelganini yozing (masalan: Kesim bo'limi, K3 patok, ombor).")
    r_date = received_date if isinstance(received_date, datetime.date) else parse_date_or_today(received_date)
    if not str(lot_code or '').strip():
        lot_code = _auto_balance_lot_code(balance, r_date)
    lines_data = [
        {**row, 'fabric_name': balance.name}
        if not str(row.get('fabric_name') or '').strip() and str(row.get('received_kg') or '').strip() else row
        for row in (lines_data or [])
    ]
    allowed_sources = (
        TmoLot.Source.INITIAL_STOCK,
        TmoLot.Source.DEPARTMENT_RETURN,
        TmoLot.Source.PURCHASE,
        TmoLot.Source.DYE_HOUSE,
    )
    if source not in allowed_sources:
        raise TmoError("Manba noto'g'ri tanlandi.")

    stream = TmoLot.Stream.ORDER if (order is not None and balance.code == 'SAMPLE') else TmoLot.Stream.LEFTOVER
    return _create_lot_and_lines(
        order=order,
        lot_code=lot_code,
        stream=stream,
        balance_type=_balance_type_for_custom(balance),
        custom_balance=balance,
        source=source,
        lines_data=lines_data,
        user=user,
        supplier_name=supplier_name,
        received_date=r_date,
        note=note,
        sync_order_receipts=False,
    )


def receive_leftover_lot(
    *,
    lot_code,
    source,
    lines_data,
    user,
    supplier_name='',
    received_date=None,
    note='',
    order=None,
):
    """Ostatka oqimi: boshlang'ich qoldiq, bo'limlardan qaytish yoki ko'chadan xarid."""
    allowed_sources = (
        TmoLot.Source.INITIAL_STOCK,
        TmoLot.Source.DEPARTMENT_RETURN,
        TmoLot.Source.PURCHASE,
    )
    if source not in allowed_sources:
        raise TmoError("Ostatka uchun manba noto'g'ri tanlandi.")
    leftover_bal, _ = ensure_default_tmo_balances()
    return receive_balance_lot(
        balance=leftover_bal,
        lot_code=lot_code,
        source=source,
        lines_data=lines_data,
        user=user,
        supplier_name=supplier_name,
        received_date=received_date,
        note=note,
        order=order,
    )


def save_measurements(line, *, gsm_1, gsm_2, width_1, width_2, width_3, user):
    """Partiya qatoriga 2 ta namuna gramaj (gr/m2) va 3 ta en (sm) kiritish."""
    g1 = parse_decimal(gsm_1, "Gramaj #1", min_val='10', max_val='2000', max_digits=7, decimal_places=2)
    g2 = parse_decimal(gsm_2, "Gramaj #2", min_val='10', max_val='2000', max_digits=7, decimal_places=2)
    w1 = parse_decimal(width_1, "En #1", min_val='10', max_val='1000', max_digits=6, decimal_places=2)
    w2 = parse_decimal(width_2, "En #2", min_val='10', max_val='1000', max_digits=6, decimal_places=2)
    w3 = parse_decimal(width_3, "En #3", min_val='10', max_val='1000', max_digits=6, decimal_places=2)

    with transaction.atomic():
        locked = TmoLotLine.objects.select_for_update().get(id=line.id)
        locked.gsm_sample_1 = g1
        locked.gsm_sample_2 = g2
        locked.width_sample_1 = w1
        locked.width_sample_2 = w2
        locked.width_sample_3 = w3
        locked.measured_at = timezone.now()
        locked.measured_by = user
        locked.save(update_fields=[
            'gsm_sample_1', 'gsm_sample_2',
            'width_sample_1', 'width_sample_2', 'width_sample_3',
            'measured_at', 'measured_by',
        ])
    return locked


def _deduct_line_stock(locked_line, kg, rolls):
    if kg > (locked_line.current_kg or ZERO):
        raise TmoError(f"Omborda yetarli qoldiq yo'q (bor: {locked_line.current_kg} kg, so'raldi: {kg} kg).")
    if rolls > 0 and locked_line.current_rolls > 0 and rolls > locked_line.current_rolls:
        raise TmoError(f"Rulon soni qoldiqdan ko'p (bor: {locked_line.current_rolls} rulon).")
    locked_line.current_kg = (locked_line.current_kg or ZERO) - kg
    locked_line.current_rolls = max(0, (locked_line.current_rolls or 0) - rolls)
    locked_line.save(update_fields=['current_kg', 'current_rolls'])


def send_to_cutting(line, *, kg, rolls=0, user, target_order=None, note=''):
    """Kesimga chiqim: en va gramaj o'lchovi bo'lmasa ruxsat yo'q; status 'Qabul kutilmoqda (Orada)' bo'ladi."""
    qty = parse_kg(kg, label="Kesimga beriladigan kg")
    roll_cnt = parse_rolls(rolls)
    clean_note = str(note or '').strip()[:300]

    with transaction.atomic():
        locked = TmoLotLine.objects.select_for_update(of=('self',)).select_related('lot').get(id=line.id)
        if not locked.is_measured:
            raise TmoError("Kesimga berishdan oldin 2 ta gramaj va 3 ta en o'lchovini kiriting (hali tindirilmoqda)!")
        _deduct_line_stock(locked, qty, roll_cnt)
        movement = TmoMovement.objects.create(
            line=locked,
            kind=TmoMovement.Kind.TO_CUTTING,
            status=TmoMovement.Status.PENDING,
            kg=qty,
            rolls=roll_cnt,
            target_order=target_order or locked.lot.order,
            note=clean_note,
            created_by=user,
        )
    return movement


def cutting_accept_dispatch(movement, user):
    """Kesimchi orada turgan matoni tasdiqlab qabul qiladi."""
    with transaction.atomic():
        locked = TmoMovement.objects.select_for_update().get(id=movement.id)
        if locked.kind != TmoMovement.Kind.TO_CUTTING:
            raise TmoError("Bu harakat kesimga berish emas.")
        if locked.status != TmoMovement.Status.PENDING:
            raise TmoError("Bu yuk allaqachon ko'rib chiqilgan.")
        locked.status = TmoMovement.Status.ACCEPTED
        locked.resolved_by = user
        locked.resolved_at = timezone.now()
        locked.save(update_fields=['status', 'resolved_by', 'resolved_at'])
    return locked


def cutting_reject_dispatch(movement, user, reason=''):
    """Kesimchi rad etsa mato yana o'sha TMO partiyasi qoldig'iga qaytadi."""
    clean_reason = str(reason or '').strip()[:300]
    with transaction.atomic():
        locked = TmoMovement.objects.select_for_update().get(id=movement.id)
        if locked.kind != TmoMovement.Kind.TO_CUTTING:
            raise TmoError("Bu harakat kesimga berish emas.")
        if locked.status != TmoMovement.Status.PENDING:
            raise TmoError("Bu yuk allaqachon ko'rib chiqilgan.")
        line = TmoLotLine.objects.select_for_update().get(id=locked.line_id)
        line.current_kg = (line.current_kg or ZERO) + locked.kg
        line.current_rolls = (line.current_rolls or 0) + (locked.rolls or 0)
        line.save(update_fields=['current_kg', 'current_rolls'])

        locked.status = TmoMovement.Status.REJECTED
        locked.reject_reason = clean_reason
        locked.resolved_by = user
        locked.resolved_at = timezone.now()
        locked.save(update_fields=['status', 'reject_reason', 'resolved_by', 'resolved_at'])
    return locked


def net_cutting_kg_for_line(line):
    """Kesim qo'lida qolgan (qaytarish mumkin bo'lgan) sof kg = qabul qilingan − qaytarilgan (kutilayotgan + tasdiqlangan)."""
    sent = TmoMovement.objects.filter(
        line=line, kind=TmoMovement.Kind.TO_CUTTING, status=TmoMovement.Status.ACCEPTED,
    ).aggregate(s=Sum('kg'))['s'] or ZERO
    returned = TmoMovement.objects.filter(
        line=line, kind=TmoMovement.Kind.RETURN_FROM_CUTTING,
    ).exclude(status=TmoMovement.Status.REJECTED).aggregate(s=Sum('kg'))['s'] or ZERO
    return max(ZERO, sent - returned)


def return_from_cutting(line, *, kg, rolls=0, user, note='', auto_accept=False):
    """
    Kesimdan ortib qaytish: OSTATKAGA EMAS, aynan o'sha partiya qatoriga qaytadi.
    auto_accept=True (TMO to'g'ridan-to'g'ri kiritsa) darhol qoldiqqa qo'shiladi;
    auto_accept=False (Kesimchi yuborsa) TMO tasdig'ini kutadi (PENDING).
    """
    qty = parse_kg(kg, label="Qaytgan kg")
    roll_cnt = parse_rolls(rolls)
    clean_note = str(note or '').strip()[:300]

    with transaction.atomic():
        locked = TmoLotLine.objects.select_for_update().get(id=line.id)
        held = net_cutting_kg_for_line(locked)
        if held <= ZERO:
            raise TmoError("Ushbu partiyadan kesimda qabul qilingan qoldiq yo'q.")
        if qty > held:
            raise TmoError(f"Qaytgan kg kesimda turgandan ko'p (kesimda: {held} kg, kiritildi: {qty} kg).")

        now = timezone.now()
        if auto_accept:
            locked.current_kg = (locked.current_kg or ZERO) + qty
            locked.current_rolls = (locked.current_rolls or 0) + roll_cnt
            locked.save(update_fields=['current_kg', 'current_rolls'])

        movement = TmoMovement.objects.create(
            line=locked,
            kind=TmoMovement.Kind.RETURN_FROM_CUTTING,
            status=TmoMovement.Status.ACCEPTED if auto_accept else TmoMovement.Status.PENDING,
            kg=qty,
            rolls=roll_cnt,
            note=clean_note,
            created_by=user,
            resolved_by=user if auto_accept else None,
            resolved_at=now if auto_accept else None,
        )
    return movement


def tmo_accept_return(movement, user):
    """TMO kesimdan qaytgan matoni tasdiqlab, o'sha partiya qoldig'iga qo'shadi."""
    with transaction.atomic():
        locked = TmoMovement.objects.select_for_update().get(id=movement.id)
        if locked.kind != TmoMovement.Kind.RETURN_FROM_CUTTING:
            raise TmoError("Bu harakat kesimdan qaytish emas.")
        if locked.status != TmoMovement.Status.PENDING:
            raise TmoError("Bu qaytish allaqachon ko'rib chiqilgan.")
        line = TmoLotLine.objects.select_for_update().get(id=locked.line_id)
        line.current_kg = (line.current_kg or ZERO) + locked.kg
        line.current_rolls = (line.current_rolls or 0) + (locked.rolls or 0)
        line.save(update_fields=['current_kg', 'current_rolls'])

        locked.status = TmoMovement.Status.ACCEPTED
        locked.resolved_by = user
        locked.resolved_at = timezone.now()
        locked.save(update_fields=['status', 'resolved_by', 'resolved_at'])
    return locked


def tmo_reject_return(movement, user, reason=''):
    """TMO kesimdan qaytish so'rovini rad etadi."""
    clean_reason = str(reason or '').strip()[:300]
    with transaction.atomic():
        locked = TmoMovement.objects.select_for_update().get(id=movement.id)
        if locked.kind != TmoMovement.Kind.RETURN_FROM_CUTTING:
            raise TmoError("Bu harakat kesimdan qaytish emas.")
        if locked.status != TmoMovement.Status.PENDING:
            raise TmoError("Bu qaytish allaqachon ko'rib chiqilgan.")
        locked.status = TmoMovement.Status.REJECTED
        locked.reject_reason = clean_reason
        locked.resolved_by = user
        locked.resolved_at = timezone.now()
        locked.save(update_fields=['status', 'reject_reason', 'resolved_by', 'resolved_at'])
    return locked


def issue_direct(line, *, kind, kg, rolls=0, user, counterparty='', note=''):
    """Sotishga, Modelxona/Namunaga yoki hisobdan chiqarishga berish (o'lchov majburiy emas)."""
    allowed = (TmoMovement.Kind.TO_SALE, TmoMovement.Kind.TO_SAMPLE, TmoMovement.Kind.WRITE_OFF)
    if kind not in allowed:
        raise TmoError("Chiqim turi noto'g'ri.")
    qty = parse_kg(kg, label="Chiqim kg")
    roll_cnt = parse_rolls(rolls)
    clean_cp = str(counterparty or '').strip()[:150]
    clean_note = str(note or '').strip()[:300]

    with transaction.atomic():
        locked = TmoLotLine.objects.select_for_update().get(id=line.id)
        _deduct_line_stock(locked, qty, roll_cnt)
        movement = TmoMovement.objects.create(
            line=locked,
            kind=kind,
            status=TmoMovement.Status.ACCEPTED,
            kg=qty,
            rolls=roll_cnt,
            counterparty=clean_cp,
            note=clean_note,
            created_by=user,
            resolved_by=user,
            resolved_at=timezone.now(),
        )
    return movement


def transfer_to_leftover(line, *, kg, rolls=0, user, note='', target_balance=None):
    """Maxsus amal: partiyadagi qoldiqni tanlangan Boshqa balansga (default Ostatka) ko'chirish."""
    qty = parse_kg(kg, label="Boshqa balansga o'tkaziladigan kg")
    roll_cnt = parse_rolls(rolls)
    clean_note = str(note or '').strip()[:300]

    if target_balance is None:
        target_balance, _ = ensure_default_tmo_balances()

    with transaction.atomic():
        locked_target = TmoBalance.objects.select_for_update().get(id=target_balance.id)
        if not locked_target.is_active:
            raise TmoError("Tanlangan balans faol emas.")

        locked = TmoLotLine.objects.select_for_update(of=('self',)).select_related('lot', 'lot__custom_balance').get(id=line.id)
        if locked.lot.custom_balance_id == locked_target.id or (
            locked_target.code == 'LEFTOVER' and locked.lot.balance_type == TmoLot.BalanceType.LEFTOVER
        ):
            raise TmoError(f"Bu mato allaqachon «{locked_target.name}» balansida turibdi.")
        _deduct_line_stock(locked, qty, roll_cnt)

        prefix = 'OST' if locked_target.code == 'LEFTOVER' else locked_target.code[:8]
        leftover_lot = TmoLot.objects.create(
            order=locked.lot.order,
            lot_code=f"{prefix}-{locked.lot.lot_code}"[:100],
            stream=TmoLot.Stream.LEFTOVER,
            balance_type=_balance_type_for_custom(locked_target),
            custom_balance=locked_target,
            source=TmoLot.Source.ORDER_TRANSFER,
            supplier_name=locked.lot.supplier_name,
            received_date=timezone.localdate(),
            note=(clean_note or f"{locked.lot.lot_code} partiyasidan «{locked_target.name}» balansiga o'tkazildi")[:300],
            created_by=user,
        )
        new_line = TmoLotLine.objects.create(
            lot=leftover_lot,
            order_item=locked.order_item,
            batch_key=locked.batch_key,
            fabric_type=locked.fabric_type,
            fabric_name=locked.fabric_name,
            color=locked.color,
            factory_color_code=locked.factory_color_code,
            composition=locked.composition,
            planned_width_cm=locked.planned_width_cm,
            planned_gsm=locked.planned_gsm,
            received_kg=qty,
            received_rolls=roll_cnt,
            current_kg=qty,
            current_rolls=roll_cnt,
            gsm_sample_1=locked.gsm_sample_1,
            gsm_sample_2=locked.gsm_sample_2,
            width_sample_1=locked.width_sample_1,
            width_sample_2=locked.width_sample_2,
            width_sample_3=locked.width_sample_3,
            measured_at=locked.measured_at,
            measured_by=locked.measured_by,
        )
        movement = TmoMovement.objects.create(
            line=locked,
            kind=TmoMovement.Kind.TO_LEFTOVER,
            status=TmoMovement.Status.ACCEPTED,
            kg=qty,
            rolls=roll_cnt,
            target_leftover_line=new_line,
            note=clean_note,
            created_by=user,
            resolved_by=user,
            resolved_at=timezone.now(),
        )
    return movement, new_line
