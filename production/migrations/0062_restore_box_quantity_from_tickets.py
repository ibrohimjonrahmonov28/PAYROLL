from collections import defaultdict

from django.db import migrations
from django.db.models import Q, Sum


def restore_box_quantity_from_tickets(apps, schema_editor):
    """OTK (control_views.py) ilgari box.quantity = total_qty qilib qutining asl stiker/meto sonini o'zgartirib
    yuborgan, oqibatda OTK farqi 0 ga tushib, ortiqcha/kam sonlar Dazmol va Tikim statistikasiga o'tib ketgan.
    Stikerlardagi (Ticket.quantity) asl son o'zgarmagani uchun, OTK tekshirgan barcha qutilarning box.quantity sini
    asl stiker yig'indisiga qaytaramiz — endi Dazmol aniq, OTK farqi esa 8-ustunda (control_variance) aniq chiqadi."""
    Box = apps.get_model('production', 'Box')
    Ticket = apps.get_model('production', 'Ticket')

    inspected_ids = list(
        Box.objects.exclude(status='CANCELLED')
        .filter(Q(is_controlled=True) | Q(controlled_at__isnull=False))
        .values_list('id', flat=True)
    )
    if not inspected_ids:
        return

    box_op_qtys = defaultdict(set)
    # Chunked IN queries so both SQLite (999 var limit) and PostgreSQL run cleanly and fast
    for start in range(0, len(inspected_ids), 500):
        chunk = inspected_ids[start:start + 500]
        rows = (
            Ticket.objects.filter(box_id__in=chunk)
            .exclude(status='CANCELLED')
            .values('box_id', 'article_operation_id')
            .annotate(q=Sum('quantity'))
        )
        for row in rows:
            box_op_qtys[row['box_id']].add(row['q'])

    to_update = []
    for start in range(0, len(inspected_ids), 500):
        chunk = inspected_ids[start:start + 500]
        for box in Box.objects.filter(id__in=chunk).only('id', 'quantity'):
            qs = box_op_qtys.get(box.id)
            if not qs or len(qs) != 1:
                continue
            orig_qty = next(iter(qs))
            if orig_qty and orig_qty > 0 and box.quantity != orig_qty:
                box.quantity = orig_qty
                to_update.append(box)

    if to_update:
        Box.objects.bulk_update(to_update, ['quantity'], batch_size=500)


class Migration(migrations.Migration):

    dependencies = [
        ('production', '0061_orderitem_comment_and_size_codes'),
    ]

    operations = [
        migrations.RunPython(restore_box_quantity_from_tickets, migrations.RunPython.noop),
    ]
