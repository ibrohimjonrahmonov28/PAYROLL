"""
Tikuvchilarning ochiq ta'mirlari (TV ekranlar uchun, egasi talabi 2026-12-10).

OTK ta'mirga bergan, hali ta'mirdan qaytmagan (OTK'dan qayta o'tmagan) donalar — har dona o'sha nuqsonli operatsiyani
tikkan tikuvchi(lar)ga 1 tadan. Faqat joriy oy: ta'mir cheki shu oy ichida berilgan va tikuvchining o'sha ishi
(stiker skani) ham shu oyda qilingan — o'tgan oylar olinmaydi.

Manba — RepairReceipt (har ta'mir aylanmasiga bitta chek, details = har dona: operatsiyalar va tikuvchilar).
Dona tikuvchiga qutining stikerlari orqali bog'lanadi: yangi cheklarda ticket_ids (OTK tanlagan stikerlar) bor,
eskilarida operatsiya nomi + tikuvchi ismi qutidagi skanerlangan stiker bilan solishtiriladi.
"""
import calendar
from collections import defaultdict
from datetime import date, datetime, time

from django.core.cache import cache
from django.db.models import Q
from django.utils import timezone

from production.models import RepairReceipt, Ticket

CACHE_SECONDS = 30


def month_window(target_date):
    tz = timezone.get_current_timezone()
    last = calendar.monthrange(target_date.year, target_date.month)[1]
    start = timezone.make_aware(datetime.combine(date(target_date.year, target_date.month, 1), time.min), tz)
    day_end = timezone.make_aware(datetime.combine(target_date, time.max), tz)
    month_end = timezone.make_aware(datetime.combine(date(target_date.year, target_date.month, last), time.max), tz)
    return start, min(day_end, month_end)


def _piece_tickets(piece, box_tickets):
    """Bitta ta'mir donasining stikerlari (ticket_ids bo'yicha, bo'lmasa operatsiya nomi + tikuvchi ismi bo'yicha)."""
    ids = {int(i) for i in (piece.get('ticket_ids') or []) if str(i).isdigit()}
    if ids:
        return [t for t in box_tickets if t['id'] in ids]
    ops = {str(o).strip() for o in (piece.get('operations') or []) if str(o).strip()}
    names = {str(w).strip() for w in (piece.get('workers') or []) if str(w).strip()}
    if not names:
        return []
    return [t for t in box_tickets if t['name'] in names and (not ops or t['op'] in ops)]


def open_repairs_by_worker(target_date=None):
    """{worker_id: ochiq ta'mir donalari soni} — target_date oyining boshidan shu kun oxirigacha berilgan va shu kun
    oxirida hali ta'mirdan qaytmagan cheklar bo'yicha (barcha patoklar uchun bir marta, 30 soniya kesh)."""
    target_date = target_date or timezone.localdate()
    cache_key = f"open_repairs_by_worker_{target_date.isoformat()}"
    cached = cache.get(cache_key)
    if cached is not None:
        return cached

    start, end = month_window(target_date)
    receipts = list(RepairReceipt.objects.filter(created_at__range=(start, end))
                    .filter(Q(returned_at__isnull=True) | Q(returned_at__gt=end))
                    .values('box_id', 'details'))
    tickets_by_box = defaultdict(list)
    if receipts:
        rows = (Ticket.objects.filter(box_id__in={r['box_id'] for r in receipts}, status=Ticket.Status.SCANNED,
                                      worker__isnull=False, scanned_at__gte=start)
                .values('id', 'box_id', 'worker_id', 'worker__first_name', 'worker__last_name',
                        'article_operation__operation__name'))
        for t in rows:
            tickets_by_box[t['box_id']].append({
                'id': t['id'], 'worker_id': t['worker_id'],
                'name': f"{t['worker__first_name'] or ''} {t['worker__last_name'] or ''}".strip(),
                'op': (t['article_operation__operation__name'] or '').strip(),
            })

    counts = defaultdict(int)
    for receipt in receipts:
        box_tickets = tickets_by_box.get(receipt['box_id'])
        if not box_tickets:
            continue
        for piece in receipt['details'] or []:
            if not isinstance(piece, dict):
                continue
            for worker_id in {t['worker_id'] for t in _piece_tickets(piece, box_tickets)}:
                counts[worker_id] += 1
    result = dict(counts)
    cache.set(cache_key, result, timeout=CACHE_SECONDS)
    return result


def attach_repair_counts(data, target_date=None):
    """Ekran ma'lumotiga har tikuvchining ochiq ta'miri (repair_count) va patok jami (repair_total) qo'shiladi."""
    counts = open_repairs_by_worker(target_date)
    total = 0
    for worker in data.get('workers', []):
        worker['repair_count'] = counts.get(worker.get('db_id'), 0)
        total += worker['repair_count']
    data['repair_total'] = total
    return data
