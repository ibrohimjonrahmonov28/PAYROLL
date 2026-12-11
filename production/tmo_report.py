"""
TMO oylik "Qayerdan qancha" hisoboti (egasi talabi C20, 2026-11-11; qurildi 2026-12-11).

- Tashqaridan kelgan mato: Bo'yoqxona (Barkas) va ko'chadan sotib olingan — yetkazib beruvchi bo'yicha. Hisobotning
  asosiy raqami shu (ulush % shundan).
- Ichki kirim (boshlang'ich qoldiq, bo'limdan qaytgan, zakazdan o'tkazma) — alohida, "kelgan" ga qo'shilmaydi
  (aks holda bir mato ikki marta sanaladi).
- Kg = partiya qatorlarining qabul qilingan og'irligi (received_kg), sana — partiyaning qabul sanasi (received_date).
- Zakazlar bo'yicha bajarilish % — zakaz sahifalaridagi bilan bir xil (order_fabric_closure_map).
"""
import calendar
import datetime
from collections import OrderedDict
from decimal import Decimal

from production.manager_new_fabrics import order_fabric_closure_map
from production.models import OrderItemFabric, TmoLot, TmoLotLine

ZERO = Decimal('0')
HUNDRED = Decimal('100')
EXTERNAL_SOURCES = (TmoLot.Source.DYE_HOUSE, TmoLot.Source.PURCHASE)
UZ_MONTHS = ['', 'Yanvar', 'Fevral', 'Mart', 'Aprel', 'May', 'Iyun', 'Iyul', 'Avgust', 'Sentabr', 'Oktabr',
             'Noyabr', 'Dekabr']


def parse_month(value, today=None):
    """'2026-12' -> date(2026, 12, 1); noto'g'ri yoki bo'sh bo'lsa joriy oy."""
    today = today or datetime.date.today()
    try:
        year, month = (int(x) for x in str(value or '').split('-')[:2])
        return datetime.date(year, month, 1)
    except (TypeError, ValueError):
        return today.replace(day=1)


def month_label(first):
    return f"{UZ_MONTHS[first.month]} {first.year}"


def _pct(part, whole):
    return (part / whole * HUNDRED).quantize(Decimal('0.1')) if whole > ZERO else Decimal('0.0')


def _source_label(source, supplier):
    if source == TmoLot.Source.DYE_HOUSE:
        return supplier or "Bo'yoqxona (Barkas)"
    if source == TmoLot.Source.PURCHASE:
        return supplier or "Ko'chadan (nomi yozilmagan)"
    return TmoLot.Source(source).label + (f" · {supplier}" if supplier else '')


def build_source_report(first):
    """Bitta oy (first = oyning 1-kuni) bo'yicha hisobot ma'lumoti."""
    last = first.replace(day=calendar.monthrange(first.year, first.month)[1])
    lines = (TmoLotLine.objects.filter(lot__received_date__range=(first, last))
             .select_related('lot__order').order_by('lot__received_date', 'lot_id', 'id'))

    groups = OrderedDict()
    orders = OrderedDict()
    for line in lines:
        lot = line.lot
        supplier = ' '.join((lot.supplier_name or '').split())
        external = lot.source in EXTERNAL_SOURCES
        key = (external, lot.source, supplier.lower())
        g = groups.get(key)
        if g is None:
            g = groups[key] = {
                'external': external, 'source': lot.source, 'source_display': lot.get_source_display(),
                'label': _source_label(lot.source, supplier), 'lots': set(),
                'rolls': 0, 'main_kg': ZERO, 'acc_kg': ZERO, 'total_kg': ZERO,
            }
        kg = line.received_kg or ZERO
        g['lots'].add(lot.id)
        g['rolls'] += line.received_rolls or 0
        if line.fabric_type == OrderItemFabric.FabricType.ACCESSORY:
            g['acc_kg'] += kg
        else:
            g['main_kg'] += kg
        g['total_kg'] += kg

        if external and lot.order_id:
            o = orders.get(lot.order_id)
            if o is None:
                o = orders[lot.order_id] = {
                    'order': lot.order, 'dye_kg': ZERO, 'purchase_kg': ZERO, 'month_kg': ZERO, 'lots': set(),
                }
            if lot.source == TmoLot.Source.DYE_HOUSE:
                o['dye_kg'] += kg
            else:
                o['purchase_kg'] += kg
            o['month_kg'] += kg
            o['lots'].add(lot.id)

    external_rows = [g for g in groups.values() if g['external']]
    internal_rows = [g for g in groups.values() if not g['external']]
    external_rows.sort(key=lambda g: (g['source'] != TmoLot.Source.DYE_HOUSE, -g['total_kg']))
    internal_rows.sort(key=lambda g: -g['total_kg'])

    ext_total = sum((g['total_kg'] for g in external_rows), ZERO)
    for g in external_rows:
        g['share_pct'] = _pct(g['total_kg'], ext_total)
    for g in groups.values():
        g['lots_count'] = len(g.pop('lots'))

    dye_kg = sum((g['total_kg'] for g in external_rows if g['source'] == TmoLot.Source.DYE_HOUSE), ZERO)
    purchase_kg = ext_total - dye_kg
    closure = order_fabric_closure_map(list(orders))
    order_rows = []
    for oid, o in orders.items():
        o['lots_count'] = len(o.pop('lots'))
        o['closure'] = closure.get(oid)
        order_rows.append(o)
    order_rows.sort(key=lambda o: -o['month_kg'])

    return {
        'first': first, 'last': last, 'label': month_label(first),
        'external_rows': external_rows, 'internal_rows': internal_rows, 'order_rows': order_rows,
        'totals': {
            'external_kg': ext_total,
            'external_lots': sum(g['lots_count'] for g in external_rows),
            'external_rolls': sum(g['rolls'] for g in external_rows),
            'external_main_kg': sum((g['main_kg'] for g in external_rows), ZERO),
            'external_acc_kg': sum((g['acc_kg'] for g in external_rows), ZERO),
            'dye_kg': dye_kg, 'dye_pct': _pct(dye_kg, ext_total),
            'purchase_kg': purchase_kg, 'purchase_pct': _pct(purchase_kg, ext_total),
            'internal_kg': sum((g['total_kg'] for g in internal_rows), ZERO),
        },
    }


def source_report_xlsx(report):
    """Hisobotni Excel (xlsx) baytlariga aylantiradi: 1-varaq manbalar, 2-varaq zakazlar."""
    from io import BytesIO

    from openpyxl import Workbook
    from openpyxl.styles import Alignment, Border, Font, PatternFill, Side
    from openpyxl.utils import get_column_letter

    head_fill = PatternFill('solid', fgColor='0B3B5C')
    sub_fill = PatternFill('solid', fgColor='E8F1F8')
    total_fill = PatternFill('solid', fgColor='FFF4D6')
    thin = Side(style='thin', color='B7C4D1')
    border = Border(left=thin, right=thin, top=thin, bottom=thin)
    white_bold = Font(bold=True, color='FFFFFF')
    bold = Font(bold=True)
    kg_fmt = '#,##0.00'

    def table(ws, start_row, headers, rows, widths=None):
        for col, text in enumerate(headers, 1):
            c = ws.cell(row=start_row, column=col, value=text)
            c.fill, c.font, c.border = head_fill, white_bold, border
            c.alignment = Alignment(horizontal='center', vertical='center', wrap_text=True)
        for r, values in enumerate(rows, start_row + 1):
            for col, value in enumerate(values, 1):
                c = ws.cell(row=r, column=col, value=float(value) if isinstance(value, Decimal) else value)
                c.border = border
                if isinstance(value, Decimal):
                    c.number_format = kg_fmt
        if widths:
            for col, w in enumerate(widths, 1):
                ws.column_dimensions[get_column_letter(col)].width = w
        return start_row + len(rows) + 1

    wb = Workbook()
    ws = wb.active
    ws.title = 'Qayerdan qancha'
    ws['A1'] = f"TMO — qayerdan qancha mato keldi · {report['label']}"
    ws['A1'].font = Font(bold=True, size=14)
    t = report['totals']
    ws['A2'] = (f"Tashqaridan jami: {t['external_kg']:,.2f} kg · Bo'yoqxona {t['dye_pct']}% · "
                f"Tashqaridan sotib olingan {t['purchase_pct']}%").replace(',', ' ')
    rows = [[g['label'], g['source_display'], g['lots_count'], g['rolls'], g['main_kg'], g['acc_kg'],
             g['total_kg'], float(g['share_pct'])] for g in report['external_rows']]
    row = table(ws, 4, ['Manba / Yetkazib beruvchi', 'Turi', 'Partiyalar', 'Rulon', 'Asosiy mato (kg)',
                        'Aksesuar (kg)', 'Jami (kg)', 'Ulush (%)'], rows, [34, 24, 12, 10, 16, 14, 14, 11])
    for col, value in enumerate(['JAMI', '', t['external_lots'], t['external_rolls'], t['external_main_kg'],
                                 t['external_acc_kg'], t['external_kg'], 100.0 if t['external_kg'] else 0], 1):
        c = ws.cell(row=row, column=col, value=float(value) if isinstance(value, Decimal) else value)
        c.font, c.fill, c.border = bold, total_fill, border
        if isinstance(value, Decimal):
            c.number_format = kg_fmt

    if report['internal_rows']:
        row += 2
        ws.cell(row=row, column=1, value="Ichki kirim (tashqaridan kelganga qo'shilmagan)").font = bold
        ws.cell(row=row, column=1).fill = sub_fill
        rows = [[g['label'], g['source_display'], g['lots_count'], g['rolls'], g['main_kg'], g['acc_kg'],
                 g['total_kg']] for g in report['internal_rows']]
        table(ws, row + 1, ['Manba', 'Turi', 'Partiyalar', 'Rulon', 'Asosiy mato (kg)', 'Aksesuar (kg)',
                            'Jami (kg)'], rows)

    ws2 = wb.create_sheet('Zakazlar')
    ws2['A1'] = f"Zakazlar bo'yicha · {report['label']}"
    ws2['A1'].font = Font(bold=True, size=14)
    rows = []
    for o in report['order_rows']:
        cl = o['closure'] or {}
        rows.append([o['order'].order_number, o['order'].client_name or '', o['lots_count'], o['dye_kg'],
                     o['purchase_kg'], o['month_kg'], cl.get('planned_kg', ZERO), cl.get('received_kg', ZERO),
                     float(cl.get('closure_pct', 0))])
    table(ws2, 3, ['Zakaz', 'Mijoz', 'Partiyalar', "Bo'yoqxona (kg)", 'Sotib olingan (kg)', 'Shu oy jami (kg)',
                   'Reja (kg)', 'Jami kelgan (kg)', 'Bajarilish (%)'], rows, [16, 24, 11, 15, 16, 15, 13, 15, 13])

    buf = BytesIO()
    wb.save(buf)
    return buf.getvalue()
