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

from production.models import (
    OrderChangeLog,
    OrderFabricReceipt,
    OrderItemFabric,
    TmoLot,
    TmoLotLine,
    TmoMovement,
)

ZERO = Decimal('0')


class TmoError(Exception):
    """Foydalanuvchiga ko'rsatiladigan TMO biznes xatosi."""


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
        normalized.append({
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
):
    clean_lot = str(lot_code or '').strip()[:100]
    if not clean_lot:
        raise TmoError("Partiya / Barkas raqamini kiriting.")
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
            source=source,
            supplier_name=clean_supplier,
            received_date=r_date,
            note=clean_note,
            created_by=user,
        )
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
                message=f"TMO qabuli ({lot.get_balance_type_display()}): {clean_lot} — {total_kg} kg ({len(created_lines)} qator)"[:300],
            )
    return lot, created_lines


def receive_order_lot(
    order,
    *,
    lot_code,
    balance_type,
    source,
    lines_data,
    user,
    supplier_name='',
    received_date=None,
    note='',
):
    """Zakaz bo'yicha partiya qabuli: Asosiy zakaz yoki Namuna balansiga tushadi."""
    if order is None:
        raise TmoError("Zakaz tanlanishi shart.")
    if balance_type not in (TmoLot.BalanceType.MAIN_ORDER, TmoLot.BalanceType.SAMPLE):
        raise TmoError("Zakaz partiyasi uchun balans 'Asosiy zakaz' yoki 'Namuna' bo'lishi kerak.")
    if source not in (TmoLot.Source.DYE_HOUSE, TmoLot.Source.PURCHASE):
        raise TmoError("Manba 'Bo'yoqxona (Barkas)' yoki 'Ko'chadan sotib olingan' bo'lishi kerak.")

    return _create_lot_and_lines(
        order=order,
        lot_code=lot_code,
        stream=TmoLot.Stream.ORDER,
        balance_type=balance_type,
        source=source,
        lines_data=lines_data,
        user=user,
        supplier_name=supplier_name,
        received_date=received_date,
        note=note,
        sync_order_receipts=(balance_type == TmoLot.BalanceType.MAIN_ORDER),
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

    return _create_lot_and_lines(
        order=order,
        lot_code=lot_code,
        stream=TmoLot.Stream.LEFTOVER,
        balance_type=TmoLot.BalanceType.LEFTOVER,
        source=source,
        lines_data=lines_data,
        user=user,
        supplier_name=supplier_name,
        received_date=received_date,
        note=note,
        sync_order_receipts=False,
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


def transfer_to_leftover(line, *, kg, rolls=0, user, note=''):
    """Maxsus amal: zakaz/namuna partiyasidagi qoldiqni Ostatka balansiga ko'chirish."""
    qty = parse_kg(kg, label="Ostatkaga o'tkaziladigan kg")
    roll_cnt = parse_rolls(rolls)
    clean_note = str(note or '').strip()[:300]

    with transaction.atomic():
        locked = TmoLotLine.objects.select_for_update(of=('self',)).select_related('lot').get(id=line.id)
        if locked.lot.balance_type == TmoLot.BalanceType.LEFTOVER:
            raise TmoError("Bu mato allaqachon Ostatka balansida turibdi.")
        _deduct_line_stock(locked, qty, roll_cnt)

        leftover_lot = TmoLot.objects.create(
            order=locked.lot.order,
            lot_code=f"OST-{locked.lot.lot_code}"[:100],
            stream=TmoLot.Stream.LEFTOVER,
            balance_type=TmoLot.BalanceType.LEFTOVER,
            source=TmoLot.Source.ORDER_TRANSFER,
            supplier_name=locked.lot.supplier_name,
            received_date=timezone.localdate(),
            note=clean_note or f"{locked.lot.lot_code} partiyasidan ostatkaga o'tkazildi",
            created_by=user,
        )
        new_line = TmoLotLine.objects.create(
            lot=leftover_lot,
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
