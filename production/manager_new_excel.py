"""
Managerlar NEW: "Zakaz list" va "Mato zakazi" Excel fayllari (fabrika namunalari asosida, ruscha sarlavhalar bilan).
Qadoqlash (upakovka) alohida bo'lim sifatida keyinroq qo'shiladi.
"""
import io
import math
from collections import OrderedDict
from decimal import Decimal

from openpyxl import Workbook
from openpyxl.drawing.image import Image as XLImage
from openpyxl.drawing.spreadsheet_drawing import AnchorMarker, OneCellAnchor
from openpyxl.drawing.xdr import XDRPositiveSize2D
from openpyxl.styles import Alignment, Border, Font, PatternFill, Side
from openpyxl.utils import get_column_letter
from openpyxl.utils.units import pixels_to_EMU
from PIL import Image as PILImage

PRODUCER = 'ООО "ТЕРРИ ЖАР ТЕКСТИЛЬ"'

# Chegaralar
THIN_SIDE = Side(style='thin', color='9CA3AF')
MED_DARK = Side(style='medium', color='1F2937')

# Shriftlar (yagona Arial oilasi)
FONT_TITLE = Font(name='Arial', size=13, bold=True, color='FFFFFF')
FONT_HEAD_DARK = Font(name='Arial', size=9.5, bold=True, color='FFFFFF')
FONT_HEAD_LIGHT = Font(name='Arial', size=9, bold=True, color='1F3864')
FONT_BODY = Font(name='Arial', size=9.5, bold=False, color='111827')
FONT_BODY_BOLD = Font(name='Arial', size=10, bold=True, color='111827')
FONT_TITLE_CARD = Font(name='Arial', size=11, bold=True, color='111827')
FONT_RED_HEADER = Font(name='Arial', size=9, bold=True, color='C00000')
FONT_RED_QTY = Font(name='Arial', size=11, bold=True, color='C00000')
FONT_RED_CODE = Font(name='Arial', size=9, bold=True, color='C00000')
FONT_VERT_ART = Font(name='Arial', size=11, bold=True, color='111827')
FONT_SMALL = Font(name='Arial', size=9, bold=False, color='1F2937')
FONT_COMMENT = Font(name='Arial', size=9, bold=False, color='111827')
FONT_GREEN_BOLD = Font(name='Arial', size=10, bold=True, color='1E4620')
FONT_NAVY_BOLD = Font(name='Arial', size=10, bold=True, color='1F3864')

# Ranglar
FILL_NAVY = PatternFill('solid', fgColor='1F3864')
FILL_HEAD_BLUE = PatternFill('solid', fgColor='D9E1F2')
FILL_GREEN_ART = PatternFill('solid', fgColor='92D050')
FILL_SUBHEAD_GRAY = PatternFill('solid', fgColor='F2F4F8')
FILL_SUBHEAD_LIGHT = PatternFill('solid', fgColor='F8FAFC')
FILL_ORANGE = PatternFill('solid', fgColor='F4B084')
FILL_ORANGE_SOFT = PatternFill('solid', fgColor='FCE4D6')
FILL_COMMENT_HEAD = PatternFill('solid', fgColor='DDEBF7')
FILL_GREEN_SOFT = PatternFill('solid', fgColor='EBF5EB')
FILL_BLUE_SOFT = PatternFill('solid', fgColor='EDF3FB')
FILL_RED_SOFT = PatternFill('solid', fgColor='FFF5F5')
FILL_WHITE = PatternFill('solid', fgColor='FFFFFF')
FILL_ZEBRA = PatternFill('solid', fgColor='F7F9FC')
FILL_UNUSED = PatternFill('solid', fgColor='F9FAFB')

# Tekislash
CENTER = Alignment(horizontal='center', vertical='center', wrap_text=True)
LEFT = Alignment(horizontal='left', vertical='center', wrap_text=True)
LEFT_TOP = Alignment(horizontal='left', vertical='top', wrap_text=True)
RIGHT = Alignment(horizontal='right', vertical='center', wrap_text=True)
VERT_CENTER = Alignment(horizontal='center', vertical='center', textRotation=90, wrap_text=True)

FABRIC_HEADERS = (
    "№", "Артикул", "Модел номи", "Фото", "Лаб. карта", "Клиент ранг коди", "Фабрика ранг коди",
    "Мато номи", "Таркиб", "Эн", "Гр/м2", "Мато кг тайёр", "Мато кг хом", "Битта иш учун кг",
    "Иш сони", "Просчет", "Просчет %", "Экспорт санаси",
)   # artikul sanasi yo'q (egasi qarori 2026-11-11)
ARTICLE_COLS = (1, 2, 3, 4, 15, 16)   # artikul darajasidagi ustunlar mato qatorlari bo'ylab birlashtiriladi


def _items(order):
    return list(order.items.select_related('article').prefetch_related('sizes', 'fabrics').order_by('id'))


def _manager_name(order):
    if not order.manager:
        return ''
    return order.manager.get_full_name() or order.manager.username


def _sheet_title(order):
    title = ''.join(ch for ch in order.order_number if ch not in '[]:*?/\\')[:31]
    return title or 'Zakaz'


def _style_range(ws, r1, c1, r2, c2, *, fill=None, inner_border=THIN_SIDE, outer_border=None):
    """Har bir katakka (merged ichidagilarga ham) fon va chegara beradi — chiziq uzilib qolmasligi uchun."""
    for r in range(r1, r2 + 1):
        for c in range(c1, c2 + 1):
            cell = ws.cell(row=r, column=c)
            if fill is not None:
                cell.fill = fill
            if inner_border is not None or outer_border is not None:
                prev = cell.border
                top = (outer_border if r == r1 and outer_border is not None else inner_border) or prev.top
                bottom = (outer_border if r == r2 and outer_border is not None else inner_border) or prev.bottom
                left = (outer_border if c == c1 and outer_border is not None else inner_border) or prev.left
                right = (outer_border if c == c2 and outer_border is not None else inner_border) or prev.right
                cell.border = Border(left=left, right=right, top=top, bottom=bottom)


def _apply_outer_border(ws, r1, c1, r2, c2, border_side=MED_DARK):
    """Diapazonning faqat tashqi perimetriga qalin chegara qo'yadi, ichki chiziqlarni saqlab qoladi."""
    for r in range(r1, r2 + 1):
        for c in range(c1, c2 + 1):
            if r not in (r1, r2) and c not in (c1, c2):
                continue
            cell = ws.cell(row=r, column=c)
            prev = cell.border
            cell.border = Border(
                left=border_side if c == c1 else prev.left,
                right=border_side if c == c2 else prev.right,
                top=border_side if r == r1 else prev.top,
                bottom=border_side if r == r2 else prev.bottom,
            )


def _merge_and_style(
    ws, r1, c1, r2, c2, value=None, *, font=FONT_BODY, fill=None, align=CENTER, fmt=None,
    inner_border=THIN_SIDE, outer_border=None,
):
    if r2 > r1 or c2 > c1:
        ws.merge_cells(start_row=r1, start_column=c1, end_row=r2, end_column=c2)
    cell = ws.cell(row=r1, column=c1, value=value)
    if font is not None:
        cell.font = font
    if align is not None:
        cell.alignment = align
    if fmt is not None:
        cell.number_format = fmt
    _style_range(ws, r1, c1, r2, c2, fill=fill, inner_border=inner_border, outer_border=outer_border)
    return cell


def _cell(ws, row, col, value, *, font=FONT_BODY, fill=None, fmt=None, align=CENTER, border_side=THIN_SIDE):
    cell = ws.cell(row=row, column=col, value=value)
    cell.alignment = align
    if font is not None:
        cell.font = font
    if fill is not None:
        cell.fill = fill
    if fmt is not None:
        cell.number_format = fmt
    if border_side is not None:
        cell.border = Border(left=border_side, right=border_side, top=border_side, bottom=border_side)
    return cell


def _calc_row_height(pairs, *, min_height=20.0, line_height=14.5, pad=6.0):
    """(matn, ustun_eni) juftliklaridan o'ralgan qatorlar sonini taxminlab qator balandligini hisoblaydi."""
    max_lines = 1
    for text, col_width in pairs:
        if text is None:
            continue
        s = str(text)
        if not s:
            continue
        chars_per_line = max(4, int(col_width * 0.9))
        lines = 0
        for part in s.splitlines() or ['']:
            lines += max(1, math.ceil(len(part) / chars_per_line))
        if lines > max_lines:
            max_lines = lines
    return max(min_height, max_lines * line_height + pad)


def _add_image_centered(
    ws, image_field, col_idx, row_start, row_end, col_width_chars, row_heights_map, *, pad_px=6, slot=None,
):
    """Rasmni katak (yoki birlashtirilgan blok) markaziga proporsiyasini saqlab joylaydi."""
    if not image_field:
        return False
    pic = None
    rgba = None
    bg = None
    try:
        with image_field.open('rb') as fh:
            pic = PILImage.open(fh)
            pic.load()
        if pic.mode in ('RGBA', 'LA', 'P'):
            rgba = pic.convert('RGBA')
            bg = PILImage.new('RGB', rgba.size, (255, 255, 255))
            bg.paste(rgba, mask=rgba.split()[3])
            out_img = bg
        else:
            out_img = pic.convert('RGB')
        orig_w, orig_h = out_img.size
        if orig_w <= 0 or orig_h <= 0:
            return False

        out_img.thumbnail((600, 600))
        buffer = io.BytesIO()
        out_img.save(buffer, 'PNG')
        buffer.seek(0)
    except Exception:
        return False
    finally:
        for obj in (bg, rgba, pic):
            if obj is not None:
                try:
                    obj.close()
                except Exception:
                    pass

    box_w = max(40.0, float(col_width_chars) * 7.0 + 5.0)
    box_h = sum(float(row_heights_map.get(r, 20.0)) * 4.0 / 3.0 for r in range(row_start, row_end + 1))

    if slot == 'top':
        usable_h = max(40.0, box_h - 2.0 * pad_px - 4.0)
        region_top = float(pad_px)
        region_h = usable_h * 0.60
    elif slot == 'bottom':
        usable_h = max(40.0, box_h - 2.0 * pad_px - 4.0)
        region_h = usable_h * 0.40
        region_top = float(pad_px) + usable_h * 0.60 + 4.0
    else:
        region_top = float(pad_px)
        region_h = max(20.0, box_h - 2.0 * pad_px)

    avail_w = max(20.0, box_w - 2.0 * pad_px)
    avail_h = max(20.0, region_h)
    scale = min(avail_w / float(orig_w), avail_h / float(orig_h))
    draw_w = max(1, int(round(orig_w * scale)))
    draw_h = max(1, int(round(orig_h * scale)))

    left_px = max(float(pad_px), (box_w - draw_w) / 2.0)
    top_px = region_top + max(0.0, (region_h - draw_h) / 2.0)

    anchor_row = row_start
    row_off_px = 0.0
    rem_px = top_px
    for r in range(row_start, row_end + 1):
        rh_px = float(row_heights_map.get(r, 20.0)) * 4.0 / 3.0
        if rem_px < rh_px or r == row_end:
            anchor_row = r
            row_off_px = max(0.0, rem_px)
            break
        rem_px -= rh_px

    image = XLImage(buffer)
    image.width = draw_w
    image.height = draw_h
    marker = AnchorMarker(
        col=col_idx - 1,
        colOff=pixels_to_EMU(left_px),
        row=anchor_row - 1,
        rowOff=pixels_to_EMU(row_off_px),
    )
    image.anchor = OneCellAnchor(
        _from=marker,
        ext=XDRPositiveSize2D(pixels_to_EMU(draw_w), pixels_to_EMU(draw_h)),
    )
    ws.add_image(image)
    return True


def _configure_print(ws, *, landscape=True, title_rows=None):
    ws.page_setup.paperSize = ws.PAPERSIZE_A4
    ws.page_setup.orientation = ws.ORIENTATION_LANDSCAPE if landscape else ws.ORIENTATION_PORTRAIT
    ws.sheet_properties.pageSetUpPr.fitToPage = True
    ws.page_setup.fitToWidth = 1
    ws.page_setup.fitToHeight = 0
    ws.page_margins.left = 0.25
    ws.page_margins.right = 0.25
    ws.page_margins.top = 0.35
    ws.page_margins.bottom = 0.35
    ws.page_margins.header = 0.15
    ws.page_margins.footer = 0.15
    ws.views.sheetView[0].showGridLines = True
    if title_rows:
        ws.print_title_rows = title_rows


def _summary_card(ws, row, col_label_start, col_label_end, col_val_start, col_val_end, title, lines):
    _merge_and_style(
        ws, row, col_label_start, row, col_val_end, title,
        font=FONT_HEAD_DARK, fill=FILL_NAVY, align=CENTER,
    )
    ws.row_dimensions[row].height = 22
    start_row = row
    row += 1
    for label, value, fmt, fill, val_font in lines:
        _merge_and_style(
            ws, row, col_label_start, row, col_label_end, label,
            font=FONT_BODY_BOLD, fill=fill, align=LEFT,
        )
        _merge_and_style(
            ws, row, col_val_start, row, col_val_end, value,
            font=val_font, fill=fill, align=RIGHT, fmt=fmt,
        )
        ws.row_dimensions[row].height = 20
        row += 1
    _apply_outer_border(ws, start_row, col_label_start, row - 1, col_val_end, MED_DARK)
    return row


def build_order_list_xlsx(order):
    items = _items(order)
    wb = Workbook()
    ws = wb.active
    ws.title = _sheet_title(order)

    first_size_col = 12   # L ustuni
    max_sizes = max(4, max((len(item.size_list) for item in items), default=4))
    total_col = first_size_col + max_sizes

    # Ustun enlarini hisoblash
    all_fabrics = [f for item in items for f in item.fabrics.all()]
    has_any_barcode = any(s.barcode for item in items for s in item.sizes.all())
    has_long_sub = any(len(s.sub_article or '') > 10 for item in items for s in item.sizes.all())
    size_col_width = 15.5 if (has_any_barcode or has_long_sub) else 11.0

    col_widths = {
        1: 5.0,
        2: 6.5,
        3: float(max(20, min(28, max((len(f.name or '') for f in all_fabrics), default=14) + 4))),
        4: float(max(18, min(26, max((len(f.color or '') for f in all_fabrics), default=14) + 4))),
        5: 10.5,
        6: 10.5,
        7: float(max(18, min(26, max((len(f.composition or '') for f in all_fabrics), default=14) + 4))),
        8: 11.0,
        9: 11.5,
        10: 24.0,
        11: 13.0,
        total_col: 12.0,
    }
    for c in range(first_size_col, total_col):
        col_widths[c] = size_col_width

    # 1-2 qator: To'liq kenglikdagi yuqori sarlavha
    header_blocks = [
        (1, 3, "Заказчик:", order.client_name, None),
        (4, 5, "№", order.order_number, None),
        (6, 8, "Производитель:", PRODUCER, None),
        (9, 10, "Дата заказа:", order.order_date, 'DD.MM.YYYY'),
        (11, 12, "Дата экспорта:", order.export_dates, None),
        (13, total_col, "Таблицу подготовил:", _manager_name(order), None),
    ]
    for c1, c2, label, val, fmt in header_blocks:
        _merge_and_style(ws, 1, c1, 1, c2, label, font=FONT_HEAD_LIGHT, fill=FILL_HEAD_BLUE, align=CENTER)
        _merge_and_style(ws, 2, c1, 2, c2, val, font=FONT_BODY_BOLD, fill=FILL_WHITE, align=CENTER, fmt=fmt)
    _apply_outer_border(ws, 1, 1, 2, total_col, MED_DARK)
    ws.row_dimensions[1].height = 20
    ws.row_dimensions[2].height = 22
    ws.row_dimensions[3].height = 10

    finished_total = Decimal('0')
    raw_total = Decimal('0')
    prosjyot_total = 0
    by_model = OrderedDict()

    comment_span_width = sum(col_widths[c] for c in range(3, 10))
    row = 4

    for number, item in enumerate(items, start=1):
        fabrics = list(item.fabrics.all())
        sizes = item.size_list
        size_objs = {s.size_name: s for s in item.sizes.all()}
        has_sub = any(size_objs.get(s) and size_objs[s].sub_article for s in sizes)
        has_bc = any(size_objs.get(s) and size_objs[s].barcode for s in sizes)
        comment_text = (item.comment or '').strip()
        has_comment = bool(comment_text)

        fab_count = max(len(fabrics), 1)
        left_rows = 3 + fab_count + (2 if has_comment else 0)
        right_rows = 2 + 2 + (1 if has_sub else 0) + (1 if has_bc else 0)
        block_rows = max(6, left_rows, right_rows)
        end_row = row + block_rows - 1

        # Qator balandliklarini oldindan hisoblash
        row_heights = {row: 24.0, row + 1: 24.0, row + 2: 26.0}
        for r in range(row + 3, end_row + 1):
            row_heights[r] = 20.0

        for idx, fabric in enumerate(fabrics):
            fr = row + 3 + idx
            row_heights[fr] = _calc_row_height(
                [
                    (fabric.name, col_widths[3]),
                    (fabric.color, col_widths[4]),
                    (fabric.composition, col_widths[7]),
                ],
                min_height=20.0,
            )

        if has_comment:
            comment_hdr_row = row + 3 + fab_count
            comment_body_row = comment_hdr_row + 1
            row_heights[comment_hdr_row] = 19.0
            extra_rows = end_row - comment_body_row
            needed_comment_h = _calc_row_height([(comment_text, comment_span_width)], min_height=28.0, line_height=14.0, pad=8.0)
            if extra_rows > 0:
                per_row = max(20.0, needed_comment_h / (extra_rows + 1))
                for r in range(comment_body_row, end_row + 1):
                    row_heights[r] = max(row_heights[r], per_row)
            else:
                row_heights[comment_body_row] = max(row_heights[comment_body_row], needed_comment_h)

        # Foto ustunidagi rasm sig'ishi uchun minimal balandlikni ta'minlash
        has_model_img = bool(item.article.image)
        has_print_img = bool(item.print_image)
        if has_model_img or has_print_img:
            min_photo_h = 190.0 if (has_model_img and has_print_img) else 135.0
            cur_photo_h = sum(row_heights[r] for r in range(row + 1, end_row + 1))
            if cur_photo_h < min_photo_h:
                deficit = min_photo_h - cur_photo_h
                span = end_row - row
                add_per_row = deficit / span
                for r in range(row + 1, end_row + 1):
                    row_heights[r] += add_per_row

        for r, h in row_heights.items():
            ws.row_dimensions[r].height = round(h, 1)

        # A ustuni (№) va B ustuni (vertikal yashil Артикул)
        _merge_and_style(ws, row, 1, end_row, 1, number, font=FONT_BODY_BOLD, fill=FILL_WHITE, align=CENTER)
        _merge_and_style(
            ws, row, 2, end_row, 2, item.article_code,
            font=FONT_VERT_ART, fill=FILL_GREEN_ART, align=VERT_CENTER,
        )

        # Chap blok (C..I): model, son, prosjyot, mato jadvali, kommentariy
        _merge_and_style(
            ws, row, 3, row, 9, item.article.name,
            font=FONT_TITLE_CARD, fill=FILL_SUBHEAD_GRAY, align=CENTER,
        )
        _cell(ws, row + 1, 3, "Количество", font=FONT_BODY_BOLD, fill=FILL_SUBHEAD_LIGHT, align=CENTER)
        _merge_and_style(
            ws, row + 1, 4, row + 1, 5, item.quantity,
            font=FONT_TITLE_CARD, fill=FILL_WHITE, align=CENTER, fmt='#,##0',
        )
        _cell(ws, row + 1, 6, "Просчет", font=FONT_BODY_BOLD, fill=FILL_SUBHEAD_LIGHT, align=CENTER)
        _cell(ws, row + 1, 7, item.prosjyot or item.quantity, font=FONT_BODY_BOLD, fill=FILL_WHITE, fmt='#,##0')
        _cell(ws, row + 1, 8, "Итого кг", font=FONT_BODY_BOLD, fill=FILL_SUBHEAD_LIGHT, align=CENTER)
        fab_start_row = row + 3
        fab_end_row = fab_start_row + len(fabrics) - 1
        sum_formula = f"=SUM(I{fab_start_row}:I{fab_end_row})" if fabrics else 0
        _cell(ws, row + 1, 9, sum_formula, font=FONT_GREEN_BOLD, fill=FILL_GREEN_SOFT, fmt='#,##0.0')

        fab_headers = ("Детали", "Цвет", "Просчет %", "Плотность гр/м2", "Состав", "Вес изд. кг", "Общий кг")
        for col_offset, title in enumerate(fab_headers, start=3):
            _cell(ws, row + 2, col_offset, title, font=FONT_RED_HEADER, fill=FILL_SUBHEAD_LIGHT, align=CENTER)

        if fabrics:
            for idx, fabric in enumerate(fabrics):
                fr = row + 3 + idx
                row_fill = FILL_WHITE if idx % 2 == 0 else FILL_ZEBRA
                _cell(ws, fr, 3, fabric.name, font=FONT_BODY, fill=row_fill, align=LEFT)
                _cell(ws, fr, 4, fabric.color, font=FONT_BODY, fill=row_fill, align=LEFT)
                _cell(ws, fr, 5, float(fabric.prosjyot_percent / 100), font=FONT_BODY, fill=row_fill, fmt='0.00%')
                _cell(ws, fr, 6, fabric.density_gsm, font=FONT_BODY, fill=row_fill)
                _cell(ws, fr, 7, fabric.composition, font=FONT_BODY, fill=row_fill, align=LEFT)
                _cell(ws, fr, 8, float(fabric.kg_per_piece), font=FONT_BODY, fill=row_fill, fmt='0.000')
                _cell(ws, fr, 9, float(fabric.finished_kg), font=FONT_BODY_BOLD, fill=FILL_GREEN_SOFT, fmt='#,##0.0')
                finished_total += fabric.finished_kg
                raw_total += fabric.raw_kg
        else:
            for c in range(3, 10):
                _cell(ws, row + 3, c, None, fill=FILL_WHITE)

        if has_comment:
            comment_hdr_row = row + 3 + fab_count
            comment_body_row = comment_hdr_row + 1
            _merge_and_style(
                ws, comment_hdr_row, 3, comment_hdr_row, 9, "КОММЕНТАРИЙ",
                font=FONT_HEAD_LIGHT, fill=FILL_COMMENT_HEAD, align=CENTER,
            )
            _merge_and_style(
                ws, comment_body_row, 3, end_row, 9, comment_text,
                font=FONT_COMMENT, fill=FILL_WHITE, align=LEFT_TOP,
            )
        else:
            left_end = row + 3 + fab_count - 1
            if left_end < end_row:
                _style_range(ws, left_end + 1, 3, end_row, 9, fill=FILL_WHITE)

        # Foto ustuni (J)
        _cell(ws, row, 10, "Фото", font=FONT_BODY_BOLD, fill=FILL_SUBHEAD_GRAY, align=CENTER)
        _merge_and_style(ws, row + 1, 10, end_row, 10, None, fill=FILL_WHITE, align=CENTER)
        if has_model_img and has_print_img:
            _add_image_centered(ws, item.article.image, 10, row + 1, end_row, col_widths[10], row_heights, slot='top')
            _add_image_centered(ws, item.print_image, 10, row + 1, end_row, col_widths[10], row_heights, slot='bottom')
        elif has_model_img:
            _add_image_centered(ws, item.article.image, 10, row + 1, end_row, col_widths[10], row_heights)
        elif has_print_img:
            _add_image_centered(ws, item.print_image, 10, row + 1, end_row, col_widths[10], row_heights)

        # O'ng blok (K..total_col): Заказ, razmerlar, bo'sh kataklar, Subartikul, ШК
        _merge_and_style(ws, row, 11, row + 1, 11, "Заказ", font=FONT_BODY_BOLD, fill=FILL_ORANGE, align=CENTER)
        for i in range(max_sizes):
            col = first_size_col + i
            if i < len(sizes):
                sz = sizes[i]
                qty_val = size_objs[sz].planned_quantity if sz in size_objs else 0
                _cell(ws, row, col, sz, font=FONT_BODY_BOLD, fill=FILL_ORANGE, align=CENTER)
                _cell(ws, row + 1, col, qty_val, font=FONT_RED_QTY, fill=FILL_WHITE, align=CENTER, fmt='#,##0')
            else:
                _cell(ws, row, col, None, fill=FILL_UNUSED)
                _cell(ws, row + 1, col, None, fill=FILL_UNUSED)

        _cell(ws, row, total_col, "Всего", font=FONT_BODY_BOLD, fill=FILL_ORANGE, align=CENTER)
        if sizes:
            first_sz_letter = get_column_letter(first_size_col)
            last_sz_letter = get_column_letter(first_size_col + len(sizes) - 1)
            qty_formula = f"=SUM({first_sz_letter}{row + 1}:{last_sz_letter}{row + 1})"
        else:
            qty_formula = item.quantity
        _cell(ws, row + 1, total_col, qty_formula, font=FONT_RED_QTY, fill=FILL_ORANGE_SOFT, align=CENTER, fmt='#,##0')

        bottom_code_rows = (1 if has_sub else 0) + (1 if has_bc else 0)
        blank_end_row = end_row - bottom_code_rows
        if blank_end_row >= row + 2:
            _style_range(ws, row + 2, 11, blank_end_row, total_col, fill=FILL_WHITE)

        code_row = blank_end_row + 1
        if has_sub:
            _cell(ws, code_row, 11, "Артикул:", font=FONT_SMALL, fill=FILL_SUBHEAD_GRAY, align=RIGHT)
            for i in range(max_sizes):
                col = first_size_col + i
                if i < len(sizes):
                    sub_val = size_objs[sizes[i]].sub_article if sizes[i] in size_objs else ''
                    _cell(ws, code_row, col, sub_val, font=FONT_SMALL, fill=FILL_SUBHEAD_LIGHT, align=CENTER)
                else:
                    _cell(ws, code_row, col, None, fill=FILL_UNUSED)
            _cell(ws, code_row, total_col, None, fill=FILL_SUBHEAD_LIGHT)
            code_row += 1

        if has_bc:
            _cell(ws, code_row, 11, "ШК:", font=FONT_SMALL, fill=FILL_SUBHEAD_GRAY, align=RIGHT)
            for i in range(max_sizes):
                col = first_size_col + i
                if i < len(sizes):
                    bc_val = size_objs[sizes[i]].barcode if sizes[i] in size_objs else ''
                    _cell(
                        ws, code_row, col, str(bc_val) if bc_val else '',
                        font=FONT_RED_CODE, fill=FILL_RED_SOFT, align=CENTER, fmt='@',
                    )
                else:
                    _cell(ws, code_row, col, None, fill=FILL_UNUSED)
            _cell(ws, code_row, total_col, None, fill=FILL_RED_SOFT)

        _apply_outer_border(ws, row, 1, end_row, total_col, MED_DARK)

        by_model[item.article.name] = by_model.get(item.article.name, 0) + item.quantity
        prosjyot_total += item.prosjyot or item.quantity

        spacer_row = end_row + 1
        ws.row_dimensions[spacer_row].height = 10
        row = spacer_row + 1

    # Pastki jami kartochkasi (C..I)
    summary_lines = [("Всего изделий (шт):", sum(by_model.values()), '#,##0', FILL_HEAD_BLUE, FONT_NAVY_BOLD)]
    summary_lines += [(f"  • {name} (шт):", qty, '#,##0', FILL_WHITE, FONT_BODY_BOLD) for name, qty in by_model.items()]
    summary_lines += [
        ("Всего Просчет (шт):", prosjyot_total, '#,##0', FILL_ZEBRA, FONT_BODY_BOLD),
        ("Всего кг тайёр:", float(finished_total), '#,##0.0', FILL_GREEN_SOFT, FONT_GREEN_BOLD),
        ("Всего кг хом:", float(raw_total), '#,##0.0', FILL_BLUE_SOFT, FONT_NAVY_BOLD),
    ]
    _summary_card(ws, row, 3, 7, 8, 9, "ИТОГО ПО ЗАКАЗУ", summary_lines)

    for col in range(1, total_col + 1):
        ws.column_dimensions[get_column_letter(col)].width = col_widths.get(col, 12.0)

    _configure_print(ws, landscape=True, title_rows='1:2')

    buffer = io.BytesIO()
    wb.save(buffer)
    return buffer.getvalue()


def build_fabric_order_xlsx(order):
    items = _items(order)
    wb = Workbook()
    ws = wb.active
    ws.title = _sheet_title(order)

    total_cols = len(FABRIC_HEADERS)   # 18 (A..R)
    all_fabrics = [f for item in items for f in item.fabrics.all()]

    col_widths = {
        1: 5.0,
        2: float(max(18, min(26, max((len(it.article_code or '') for it in items), default=14) + 4))),
        3: float(max(20, min(30, max((len(it.article.name or '') for it in items), default=16) + 4))),
        4: 18.0,
        5: 15.0,
        6: float(max(18, min(28, max((len(f.color or '') for f in all_fabrics), default=14) + 4))),
        7: float(max(14, min(20, max((len(f.factory_color_code or '') for f in all_fabrics), default=10) + 4))),
        8: float(max(20, min(30, max((len(f.name or '') for f in all_fabrics), default=16) + 4))),
        9: float(max(20, min(30, max((len(f.composition or '') for f in all_fabrics), default=16) + 4))),
        10: 8.5,
        11: 9.0,
        12: 13.0,
        13: 13.0,
        14: 12.0,
        15: 11.0,
        16: 11.0,
        17: 11.0,
        18: 13.5,
    }

    # 1-qator: asosiy banner
    _merge_and_style(
        ws, 1, 1, 1, total_cols, f"ЗАКАЗ НА ТКАНЬ — {order.order_number}",
        font=FONT_TITLE, fill=FILL_NAVY, align=CENTER,
    )
    ws.row_dimensions[1].height = 28

    # 2-3 qator: rekvizitlar
    meta_blocks = [
        (1, 4, "Производитель:", PRODUCER, None),
        (5, 7, "Заказчик:", order.client_name, None),
        (8, 9, "Номер заказа:", order.order_number, None),
        (10, 12, "Дата заказа:", order.order_date, 'DD.MM.YYYY'),
        (13, 15, "Дата экспорта:", order.export_dates, None),
        (16, 18, "Менеджер:", _manager_name(order), None),
    ]
    for c1, c2, label, val, fmt in meta_blocks:
        _merge_and_style(ws, 2, c1, 2, c2, label, font=FONT_HEAD_LIGHT, fill=FILL_HEAD_BLUE, align=CENTER)
        _merge_and_style(ws, 3, c1, 3, c2, val, font=FONT_BODY_BOLD, fill=FILL_WHITE, align=CENTER, fmt=fmt)
    _apply_outer_border(ws, 1, 1, 3, total_cols, MED_DARK)
    ws.row_dimensions[2].height = 20
    ws.row_dimensions[3].height = 22
    ws.row_dimensions[4].height = 8

    # 5-qator: jadval sarlavhasi
    for col, title in enumerate(FABRIC_HEADERS, start=1):
        _cell(ws, 5, col, title, font=FONT_HEAD_DARK, fill=FILL_NAVY, align=CENTER)
    _apply_outer_border(ws, 5, 1, 5, total_cols, MED_DARK)
    ws.row_dimensions[5].height = 34
    ws.freeze_panes = 'A6'

    finished_total = Decimal('0')
    raw_total = Decimal('0')
    prosjyot_total = 0
    by_model = OrderedDict()

    row = 6
    last_data_row = 5
    for number, item in enumerate(items, start=1):
        fabrics = list(item.fabrics.all()) or [None]
        first = row
        art_fill = FILL_WHITE if number % 2 == 1 else FILL_ZEBRA
        row_heights = {}

        for fabric in fabrics:
            if fabric is not None:
                values = {
                    6: fabric.color, 7: fabric.factory_color_code, 8: fabric.name, 9: fabric.composition,
                    10: fabric.width_cm, 11: fabric.density_gsm, 12: float(fabric.finished_kg),
                    13: float(fabric.raw_kg), 14: float(fabric.kg_per_piece),
                    17: float(fabric.prosjyot_percent / 100), 18: fabric.export_date,
                }
                formats = {12: '#,##0.0', 13: '#,##0.0', 14: '0.000', 17: '0.00%', 18: 'DD.MM.YYYY'}
                aligns = {6: LEFT, 8: LEFT, 9: LEFT}
                for col in range(5, total_cols + 1):
                    if col in ARTICLE_COLS:
                        continue
                    cell_fill = FILL_GREEN_SOFT if col == 12 else FILL_BLUE_SOFT if col == 13 else art_fill
                    cell_font = FONT_GREEN_BOLD if col == 12 else FONT_NAVY_BOLD if col == 13 else FONT_BODY
                    _cell(
                        ws, row, col, values.get(col),
                        font=cell_font, fill=cell_fill, fmt=formats.get(col), align=aligns.get(col, CENTER),
                    )
                rh = _calc_row_height(
                    [
                        (fabric.color, col_widths[6]),
                        (fabric.factory_color_code, col_widths[7]),
                        (fabric.name, col_widths[8]),
                        (fabric.composition, col_widths[9]),
                    ],
                    min_height=22.0,
                )
                if fabric.lab_card_image:
                    rh = max(rh, 74.0)
                finished_total += fabric.finished_kg
                raw_total += fabric.raw_kg
            else:
                for col in range(5, total_cols + 1):
                    if col not in ARTICLE_COLS:
                        _cell(ws, row, col, None, fill=art_fill)
                rh = 24.0

            row_heights[row] = rh
            row += 1

        last = row - 1
        last_data_row = last

        # Model rasmi sig'ishi uchun umumiy balandlikni tekshirish
        if item.article.image:
            span_h = sum(row_heights[r] for r in range(first, last + 1))
            if span_h < 92.0:
                add_each = (92.0 - span_h) / (last - first + 1)
                for r in range(first, last + 1):
                    row_heights[r] += add_each

        for r, h in row_heights.items():
            ws.row_dimensions[r].height = round(h, 1)

        # Lab karta rasmlari (markazlangan)
        for idx, fabric in enumerate(fabrics):
            if fabric is not None and fabric.lab_card_image:
                r_idx = first + idx
                _add_image_centered(ws, fabric.lab_card_image, 5, r_idx, r_idx, col_widths[5], row_heights)

        article_values = {
            1: number,
            2: item.article_code,
            3: item.article.name,
            4: None,
            15: item.quantity,
            16: item.prosjyot or item.quantity,
        }
        for col in ARTICLE_COLS:
            _merge_and_style(
                ws, first, col, last, col, article_values[col],
                font=FONT_BODY_BOLD if col in (1, 2, 15, 16) else FONT_BODY,
                fill=art_fill,
                align=LEFT if col == 3 else CENTER,
                fmt='#,##0' if col in (15, 16) else None,
            )

        if item.article.image:
            _add_image_centered(ws, item.article.image, 4, first, last, col_widths[4], row_heights)

        # Har artikul blokini pastidan qalin chegara bilan ajratish
        _apply_outer_border(ws, first, 1, last, total_cols, MED_DARK)

        by_model[item.article.name] = by_model.get(item.article.name, 0) + item.quantity
        prosjyot_total += item.prosjyot or item.quantity

    # Jadval ostida ИТОГО qatori (SUM formulalari bilan)
    if items and last_data_row >= 6:
        _merge_and_style(ws, row, 1, row, 11, "ИТОГО:", font=FONT_BODY_BOLD, fill=FILL_HEAD_BLUE, align=RIGHT)
        _cell(ws, row, 12, f"=SUM(L6:L{last_data_row})", font=FONT_GREEN_BOLD, fill=FILL_HEAD_BLUE, fmt='#,##0.0')
        _cell(ws, row, 13, f"=SUM(M6:M{last_data_row})", font=FONT_NAVY_BOLD, fill=FILL_HEAD_BLUE, fmt='#,##0.0')
        _cell(ws, row, 14, None, fill=FILL_HEAD_BLUE)
        _cell(ws, row, 15, f"=SUM(O6:O{last_data_row})", font=FONT_BODY_BOLD, fill=FILL_HEAD_BLUE, fmt='#,##0')
        _cell(ws, row, 16, f"=SUM(P6:P{last_data_row})", font=FONT_BODY_BOLD, fill=FILL_HEAD_BLUE, fmt='#,##0')
        _cell(ws, row, 17, None, fill=FILL_HEAD_BLUE)
        _cell(ws, row, 18, None, fill=FILL_HEAD_BLUE)
        _apply_outer_border(ws, row, 1, row, total_cols, MED_DARK)
        ws.row_dimensions[row].height = 24
        row += 2
    else:
        row += 1

    # Pastki model kesimidagi xulosa kartochkasi
    summary_lines = [("Всего изделий (шт):", sum(by_model.values()), '#,##0', FILL_HEAD_BLUE, FONT_NAVY_BOLD)]
    summary_lines += [(f"  • {name} (шт):", qty, '#,##0', FILL_WHITE, FONT_BODY_BOLD) for name, qty in by_model.items()]
    summary_lines += [
        ("Всего Просчет (шт):", prosjyot_total, '#,##0', FILL_ZEBRA, FONT_BODY_BOLD),
        ("Всего кг тайёр:", float(finished_total), '#,##0.0', FILL_GREEN_SOFT, FONT_GREEN_BOLD),
        ("Всего кг хом:", float(raw_total), '#,##0.0', FILL_BLUE_SOFT, FONT_NAVY_BOLD),
    ]
    _summary_card(ws, row, 2, 5, 6, 7, "СВОДКА ПО ЗАКАЗУ", summary_lines)

    for col in range(1, total_cols + 1):
        ws.column_dimensions[get_column_letter(col)].width = col_widths.get(col, 12.0)

    _configure_print(ws, landscape=True, title_rows='1:5')

    _build_fabric_batches_sheet(wb, order, items)

    buffer = io.BytesIO()
    wb.save(buffer)
    return buffer.getvalue()


BATCH_HEADERS = (
    "№", "Таркиб қисмлари (Асосий + Аксессуар)", "Артикуллар", "Ранг / Код",
    "Таркиб", "Эн (см)", "Гр/м2", "Режа тайёр (кг)", "Режа хом (кг)",
    "Тайёр мато омбори (кг)", "Фарқ (кг)", "Ёпилиш %", "Ҳолат",
)


def _build_fabric_batches_sheet(wb, order, items):
    """Mato zakazi 2-varaq: bo'yoqxona / tayyor mato ombori partiyalari (bir xil parametrlar birlashgan holda)."""
    from production.manager_new_fabrics import build_order_fabric_batches

    plan = build_order_fabric_batches(order, items=items)
    batches = plan['batches']

    ws = wb.create_sheet(title="Партии (Тайёр мато омбори)")
    cols_count = len(BATCH_HEADERS)  # 13 (A..M)

    _merge_and_style(
        ws, 1, 1, 1, cols_count,
        f"ПАРТИИ ТКАНИ (БОЁҚХОНА / ТАЙЁР МАТО ОМБОРИ) — {order.order_number}",
        font=FONT_TITLE, fill=FILL_NAVY, align=CENTER,
    )
    ws.row_dimensions[1].height = 28

    for col, title in enumerate(BATCH_HEADERS, start=1):
        _cell(ws, 3, col, title, font=FONT_HEAD_DARK, fill=FILL_NAVY, align=CENTER)
    _apply_outer_border(ws, 3, 1, 3, cols_count, MED_DARK)
    ws.row_dimensions[3].height = 30
    ws.freeze_panes = 'A4'

    col_widths = {
        1: 5.0, 2: 34.0, 3: 20.0, 4: 22.0, 5: 22.0, 6: 9.0, 7: 9.0,
        8: 14.0, 9: 14.0, 10: 15.0, 11: 13.0, 12: 12.0, 13: 18.0,
    }
    status_texts = {
        'over': "Ортиқча билан",
        'exact': "100% ёпилди",
        'partial': "Қисман қабул",
        'waiting': "Кутилмоқда",
    }

    r = 4
    last_data_row = 3
    for batch in batches:
        fill = FILL_WHITE if batch['index'] % 2 == 1 else FILL_ZEBRA
        parts_text = "\n".join(
            f"{p['fabric_type_label']}: {p['article_code']} · {p['name']} ({float(p['finished_kg']):.1f} кг)"
            for p in batch['parts']
        )
        color_text = " / ".join(x for x in (batch['factory_color_code'], batch['color']) if x) or "—"
        articles_text = ", ".join(batch['article_codes']) or "—"

        _cell(ws, r, 1, batch['index'], font=FONT_BODY_BOLD, fill=fill)
        _cell(ws, r, 2, parts_text, font=FONT_BODY, fill=fill, align=LEFT)
        _cell(ws, r, 3, articles_text, font=FONT_BODY, fill=fill, align=LEFT)
        _cell(ws, r, 4, color_text, font=FONT_BODY, fill=fill, align=LEFT)
        _cell(ws, r, 5, batch['composition'] or "—", font=FONT_BODY, fill=fill, align=LEFT)
        _cell(ws, r, 6, batch['width_cm'], font=FONT_BODY, fill=fill)
        _cell(ws, r, 7, batch['density_gsm'], font=FONT_BODY, fill=fill)
        _cell(ws, r, 8, float(batch['planned_finished_kg']), font=FONT_GREEN_BOLD, fill=FILL_GREEN_SOFT, fmt='#,##0.0')
        _cell(ws, r, 9, float(batch['planned_raw_kg']), font=FONT_NAVY_BOLD, fill=FILL_BLUE_SOFT, fmt='#,##0.0')
        _cell(ws, r, 10, float(batch['received_kg']), font=FONT_BODY_BOLD, fill=fill, fmt='#,##0.0')
        _cell(ws, r, 11, f"=J{r}-H{r}", font=FONT_BODY_BOLD, fill=fill, fmt='+#,##0.0;-#,##0.0;0.0')
        _cell(ws, r, 12, f"=IF(H{r}>0,J{r}/H{r},0)", font=FONT_BODY_BOLD, fill=fill, fmt='0.0%')
        _cell(ws, r, 13, status_texts.get(batch['status'], "—"), font=FONT_BODY, fill=fill)

        ws.row_dimensions[r].height = _calc_row_height(
            [(parts_text, col_widths[2]), (articles_text, col_widths[3]), (color_text, col_widths[4])],
            min_height=22.0,
        )
        last_data_row = r
        r += 1

    if batches:
        _merge_and_style(ws, r, 1, r, 7, "ИТОГО:", font=FONT_BODY_BOLD, fill=FILL_HEAD_BLUE, align=RIGHT)
        _cell(ws, r, 8, f"=SUM(H4:H{last_data_row})", font=FONT_GREEN_BOLD, fill=FILL_HEAD_BLUE, fmt='#,##0.0')
        _cell(ws, r, 9, f"=SUM(I4:I{last_data_row})", font=FONT_NAVY_BOLD, fill=FILL_HEAD_BLUE, fmt='#,##0.0')
        _cell(ws, r, 10, f"=SUM(J4:J{last_data_row})", font=FONT_BODY_BOLD, fill=FILL_HEAD_BLUE, fmt='#,##0.0')
        _cell(ws, r, 11, f"=J{r}-H{r}", font=FONT_BODY_BOLD, fill=FILL_HEAD_BLUE, fmt='+#,##0.0;-#,##0.0;0.0')
        _cell(ws, r, 12, f"=IF(H{r}>0,J{r}/H{r},0)", font=FONT_BODY_BOLD, fill=FILL_HEAD_BLUE, fmt='0.0%')
        _cell(ws, r, 13, status_texts.get(plan['summary']['status'], "—"), font=FONT_BODY_BOLD, fill=FILL_HEAD_BLUE)
        _apply_outer_border(ws, r, 1, r, cols_count, MED_DARK)
        ws.row_dimensions[r].height = 24

    for col in range(1, cols_count + 1):
        ws.column_dimensions[get_column_letter(col)].width = col_widths.get(col, 12.0)
    _configure_print(ws, landscape=True, title_rows='1:3')
