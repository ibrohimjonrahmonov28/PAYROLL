"""
Oylik "Patoklar kesimida kunlik norma" Excel hisoboti (egasi talabi 2026-12-11).

Qatorlar — patoklar (K1–K13, U1–U21 va ma'lumoti bor keyingi U patoklar), ustunlar — oyning har kuni, har kun ichida
Norma | Dazmol | Foiz; oxirida oy bo'yicha o'rtacha norma, jami dazmol va o'rtacha foiz.
Har kun 18:00 hisobotining o'z funksiyalari bilan hisoblanadi (faqat o'qiydi, bazaga yozmaydi):
- Norma: asosiy dazmol shablon qatorlari normalarining o'rtachasi (daily_dazmol.template_lines); dazmol bo'lmagan, lekin
  patok ishlagan kuni — o'sha kungacha patok qabul qilgan oxirgi pastal modeli normasi;
- Dazmol: asosiy dazmol (compute_daily_dazmol, to'liq kun; joriy kun — hozirgacha);
- Foiz: Dazmol / Norma (= daily_image_reports.patok_foiz).
"""
import calendar
import datetime
import io

from django.utils import timezone
from openpyxl import Workbook
from openpyxl.comments import Comment
from openpyxl.formatting.rule import CellIsRule
from openpyxl.styles import Alignment, Border, Font, PatternFill, Side
from openpyxl.utils import get_column_letter as L

from production.daily_dazmol import compute_daily_dazmol, get_article_norm, get_day_window
from production.daily_image_reports import patok_foiz
from production.models import CuttingBatch, Ticket
from production.services import get_patok_code

MONTHS = ['', 'Yanvar', 'Fevral', 'Mart', 'Aprel', 'May', 'Iyun', 'Iyul', 'Avgust', 'Sentabr', 'Oktyabr', 'Noyabr',
          'Dekabr']
WEEKDAYS = ['Du', 'Se', 'Ch', 'Pa', 'Ju', 'Sh', 'Ya']
KOSON = list(range(1, 14))
UYCHI_ALWAYS = list(range(14, 35))   # U1..U21
MAX_SCREEN = 40


def month_days(year, month):
    """Oy kunlari — joriy oy uchun bugungacha, kelajak oy uchun bo'sh."""
    today = timezone.localdate()
    last = calendar.monthrange(year, month)[1]
    return [datetime.date(year, month, d) for d in range(1, last + 1) if datetime.date(year, month, d) <= today]


def _day_values(day):
    """{patok: {'norm', 'qty', 'foiz', 'names'}} — bitta kun, 18:00 hisobot qoidasi bilan."""
    start, end = get_day_window(day)
    dazmol = compute_daily_dazmol(start, end)
    scanned = set(Ticket.objects.filter(status=Ticket.Status.SCANNED, scanned_at__range=(start, end),
                                        screen_number__isnull=False).values_list('screen_number', flat=True).distinct())
    values = {}
    for sn in range(1, MAX_SCREEN + 1):
        lines = [ln for ln in dazmol.template_lines(sn) if ln['qty'] > 0]
        if lines:
            norms = [ln['norm'] for ln in lines if ln['norm']]
            values[sn] = {
                'norm': sum(norms) / len(norms) if norms else 0,
                'qty': sum(ln['qty'] for ln in lines),
                'foiz': patok_foiz([{'norm': ln['norm'], 'dazmol_qty': ln['qty']} for ln in lines]),
                'names': [f"{ln['name']} ({ln['norm']})" for ln in lines],
            }
        elif sn in scanned:
            batch = (CuttingBatch.objects.filter(assigned_screen=sn, dispatch_status=CuttingBatch.DispatchStatus.ACCEPTED,
                                                 accepted_at__lte=end)
                     .select_related('order_item__article__model', 'order_item__article__operation_group')
                     .order_by('-accepted_at', '-id').first())
            article = batch.order_item.article if batch and batch.order_item else None
            if article:
                norm = get_article_norm(article)
                name = article.operation_group.name if article.operation_group else article.name
                values[sn] = {'norm': norm, 'qty': 0, 'foiz': 0.0, 'names': [f"{name} ({norm})"]}
    return values


def collect_month(year, month):
    """{date: {patok: {...}}} — oyning har kuni uchun."""
    return {day: _day_values(day) for day in month_days(year, month)}


def build_workbook(year, month, data=None):
    """Excel fayl (bytes)."""
    data = collect_month(year, month) if data is None else data
    days = sorted(data)
    used = {sn for values in data.values() for sn in values}
    uychi = UYCHI_ALWAYS + [sn for sn in range(35, MAX_SCREEN + 1) if sn in used]

    wb = Workbook()
    ws = wb.active
    ws.title = f"{MONTHS[month]} {year}"
    font = lambda **kw: Font(name='Arial', **kw)   # noqa: E731
    thin = Side(style='thin', color='BFBFBF')
    box = Border(left=thin, right=thin, top=thin, bottom=thin)
    center = Alignment(horizontal='center', vertical='center', wrap_text=True)
    fills = {k: PatternFill('solid', fgColor=v) for k, v in {
        'hdr': '1F3864', 'sub': 'D9E1F2', 'sec': 'FCE4D6', 'tot': 'E2EFDA', 'fab': 'C6E0B4', 'sun': 'F2F2F2',
        'month': 'FFF2CC'}.items()}

    ws['A1'] = f"Patoklar kesimida kunlik norma, asosiy dazmol va patok foizi — {MONTHS[month]} {year}"
    ws['A1'].font = font(bold=True, size=14)
    ws['A2'] = ("18:00 hisobot qoidasi bilan: Norma = asosiy dazmol shablon qatorlari normalarining o'rtachasi (dazmol "
                "bo'lmagan kuni patok qabul qilgan oxirgi pastal modeli normasi); Dazmol = asosiy dazmol (to'liq kun "
                "00:00–23:59); Foiz = Dazmol / Norma. Bo'sh katak — patok o'sha kuni ishlamagan.")
    ws['A2'].font = font(italic=True, size=9, color='595959')

    h1, h2, first_row = 4, 5, 6
    ws.cell(h1, 1, "Patok")
    ws.merge_cells(start_row=h1, start_column=1, end_row=h2, end_column=1)
    day_cols, col = [], 2
    for day in days:
        ws.cell(h1, col, f"{day:%d.%m} ({WEEKDAYS[day.weekday()]})")
        ws.merge_cells(start_row=h1, start_column=col, end_row=h1, end_column=col + 2)
        for i, name in enumerate(("Norma", "Dazmol", "Foiz")):
            ws.cell(h2, col + i, name)
        day_cols.append((day, col))
        col += 3
    last_day_col = max(col - 1, 2)
    mc = col
    ws.cell(h1, mc, "OY BO'YICHA")
    ws.merge_cells(start_row=h1, start_column=mc, end_row=h1, end_column=mc + 2)
    for i, name in enumerate(("O'rt. norma", "Jami dazmol", "O'rt. foiz")):
        ws.cell(h2, mc + i, name)
    for r in (h1, h2):
        for c in range(1, mc + 3):
            cell = ws.cell(r, c)
            cell.alignment, cell.border = center, box
            cell.font = font(bold=True, color='FFFFFF' if r == h1 else '000000', size=10 if r == h1 else 9)
            cell.fill = fills['hdr'] if r == h1 else fills['sub']
    hdr = f"${L(2)}${h2}:${L(last_day_col)}${h2}"

    state = {'row': first_row}
    total_rows = []

    def paint(r, fill, bold=False):
        for c in range(1, mc + 3):
            ws.cell(r, c).fill = fill
            ws.cell(r, c).font = font(bold=bold, size=9)

    def branch(title, screens):
        r = state['row']
        ws.cell(r, 1, title)
        paint(r, fills['sec'], bold=True)
        r += 1
        top = r
        for sn in screens:
            ws.cell(r, 1, get_patok_code(sn))
            for day, c in day_cols:
                value = data[day].get(sn)
                norm_cell, qty_cell, foiz_cell = ws.cell(r, c), ws.cell(r, c + 1), ws.cell(r, c + 2)
                if value and value['norm']:
                    norm_cell.value, qty_cell.value = value['norm'], value['qty']
                    if value['names']:
                        norm_cell.comment = Comment("\n".join(value['names']), "18:00 hisobot")
                        norm_cell.comment.width, norm_cell.comment.height = 260, 90
                foiz_cell.value = f'=IF(N({L(c)}{r})>0,N({L(c + 1)}{r})/{L(c)}{r},"")'
                norm_cell.number_format, qty_cell.number_format, foiz_cell.number_format = '0', '#,##0', '0.0%'
            row_range = f"{L(2)}{r}:{L(last_day_col)}{r}"
            ws.cell(r, mc, f'=IFERROR(AVERAGEIF({hdr},"Norma",{row_range}),"")').number_format = '0'
            ws.cell(r, mc + 1, f'=SUMIF({hdr},"Dazmol",{row_range})').number_format = '#,##0'
            ws.cell(r, mc + 2, f'=IFERROR(AVERAGEIF({hdr},"Foiz",{row_range}),"")').number_format = '0.0%'
            r += 1
        bottom = r - 1
        ws.cell(r, 1, f"{title} jami")
        for day, c in day_cols + [(None, mc)]:
            ws.cell(r, c, f'=IFERROR(AVERAGE({L(c)}{top}:{L(c)}{bottom}),"")' if day is None
                    else f'=SUM({L(c)}{top}:{L(c)}{bottom})').number_format = '#,##0'
            ws.cell(r, c + 1, f'=SUM({L(c + 1)}{top}:{L(c + 1)}{bottom})').number_format = '#,##0'
            # filial foizi — faol patoklar foizining o'rtachasi (18:00 hisobotdagi kabi)
            ws.cell(r, c + 2, f'=IFERROR(AVERAGE({L(c + 2)}{top}:{L(c + 2)}{bottom}),"")').number_format = '0.0%'
        paint(r, fills['tot'], bold=True)
        total_rows.append(r)
        state['row'] = r + 1

    branch("KOSON", KOSON)
    branch("UYCHI", uychi)
    r = state['row']
    r1, r2 = total_rows
    ws.cell(r, 1, "FABRIKA")
    for day, c in day_cols + [(None, mc)]:
        ws.cell(r, c, f'=N({L(c)}{r1})+N({L(c)}{r2})').number_format = '#,##0'
        ws.cell(r, c + 1, f'=N({L(c + 1)}{r1})+N({L(c + 1)}{r2})').number_format = '#,##0'
        ws.cell(r, c + 2, f'=IFERROR(AVERAGE({L(c + 2)}{r1},{L(c + 2)}{r2}),"")').number_format = '0.0%'
    paint(r, fills['fab'], bold=True)
    last_row = r

    for row in ws.iter_rows(min_row=first_row, max_row=last_row, max_col=mc + 2):
        for cell in row:
            cell.border = box
            if cell.column > 1:
                cell.alignment = Alignment(horizontal='center', vertical='center')
            if cell.font.name != 'Arial' or cell.column == 1:
                cell.font = font(size=9, bold=cell.font.bold or cell.column == 1)
            if cell.fill.fgColor.rgb in (None, '00000000'):
                if cell.column >= mc:
                    cell.fill = fills['month']
                elif cell.column > 1 and days[(cell.column - 2) // 3].weekday() == 6:
                    cell.fill = fills['sun']
    ws.column_dimensions['A'].width = 12
    for c in range(2, mc + 3):
        ws.column_dimensions[L(c)].width = 7.5 if c < mc else 11
    ws.row_dimensions[h1].height = 22
    ws.freeze_panes = ws.cell(first_row, 2)

    green, amber, red = (PatternFill('solid', fgColor=x) for x in ('C6EFCE', 'FFEB9C', 'FFC7CE'))
    for _, c in day_cols + [(None, mc)]:
        rng = f"{L(c + 2)}{first_row}:{L(c + 2)}{last_row}"
        ws.conditional_formatting.add(rng, CellIsRule(operator='greaterThanOrEqual', formula=['1'], fill=green))
        ws.conditional_formatting.add(rng, CellIsRule(operator='between', formula=['0.8', '0.99999'], fill=amber))
        ws.conditional_formatting.add(rng, CellIsRule(operator='between', formula=['0.000001', '0.79999'], fill=red))

    notes = [
        "Norma katagidagi izohda o'sha kungi shablon qatorlari va ularning normasi bor.",
        "Filial jami: Norma va Dazmol — yig'indi, Foiz — faol patoklar foizining o'rtachasi; Fabrika foizi — ikki "
        "filial o'rtachasi.",
        "Oy bo'yicha: o'rtacha norma va foiz — patok ishlagan kunlar bo'yicha, jami dazmol — oy yig'indisi.",
        "Ranglar: yashil ≥100%, sariq 80–99%, qizil <80%. Kulrang ustunlar — yakshanba.",
        f"Manba: TERRY JAR tizimi (18:00 hisobot funksiyalari), {timezone.localtime():%d.%m.%Y %H:%M} holatida hisoblangan.",
    ]
    ws.cell(last_row + 2, 1, "Izoh:").font = font(bold=True, size=9)
    for i, text in enumerate(notes):
        ws.cell(last_row + 3 + i, 1, text).font = font(size=9, color='595959')
    ws.sheet_view.zoomScale = 90
    wb.calculation.fullCalcOnLoad = True

    buf = io.BytesIO()
    wb.save(buf)
    return buf.getvalue()
