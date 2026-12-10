from django.db import migrations
from django.db.models import Q
from django.utils import timezone


def return_p12_36_to_bosh_sklad(apps, schema_editor):
    """P12-36 pastalini xavfsiz tarzda Bosh skladga (SKLAD/HQ) qaytarish."""
    CuttingBatch = apps.get_model('production', 'CuttingBatch')
    Box = apps.get_model('production', 'Box')
    Ticket = apps.get_model('production', 'Ticket')
    PastalFlow = apps.get_model('production', 'PastalFlow')
    Shipment = apps.get_model('production', 'Shipment')
    ShipmentPastal = apps.get_model('production', 'ShipmentPastal')
    Container = apps.get_model('production', 'Container')
    ContainerEvent = apps.get_model('production', 'ContainerEvent')

    now = timezone.now()

    for batch in CuttingBatch.objects.filter(pastal_code__iexact='P12-36').order_by('id'):
        if Ticket.objects.filter(
            box__cutting_batch_item__batch_id=batch.id,
            status='SCANNED',
        ).exists():
            continue

        active_boxes = Box.objects.filter(cutting_batch_item__batch_id=batch.id).exclude(status='CANCELLED')
        if active_boxes.filter(
            Q(is_controlled=True) | Q(controlled_at__isnull=False) | Q(controlled_repair_qty__gt=0)
        ).exists():
            continue

        open_lines = list(
            ShipmentPastal.objects.select_related('shipment')
            .filter(batch_id=batch.id, status__in=('PENDING', 'IN_TRANSIT'))
            .order_by('id')
        )
        touched_shipment_ids = set()
        for line in open_lines:
            line.status = 'ACCEPTED' if line.shipment.destination_branch == 'HQ' else 'RETURNED'
            line.resolved_at = now
            line.note = 'Bosh skladga qaytarildi (P12-36)'
            line.save(update_fields=['status', 'resolved_at', 'note'])
            touched_shipment_ids.add(line.shipment_id)

        for shipment_id in touched_shipment_ids:
            if not ShipmentPastal.objects.filter(
                shipment_id=shipment_id, status__in=('PENDING', 'IN_TRANSIT')
            ).exists():
                Shipment.objects.filter(id=shipment_id).update(status='CLOSED', closed_at=now)

        flow, _ = PastalFlow.objects.get_or_create(batch_id=batch.id)
        flow.stage = 'SKLAD'
        flow.branch = 'HQ'
        flow.save(update_fields=['stage', 'branch', 'updated_at'])

        batch.dispatch_status = 'WAITING'
        batch.assigned_screen = None
        batch.assigned_branch = ''
        batch.waybill = None
        batch.save(update_fields=['dispatch_status', 'assigned_screen', 'assigned_branch', 'waybill'])

        active_boxes.filter(assigned_screen__isnull=False).update(assigned_screen=None)

        for container in Container.objects.filter(box__cutting_batch_item__batch_id=batch.id).order_by('id'):
            if container.status in ('IN_TRANSIT', 'AT_PATOK') or container.branch != 'HQ':
                container.status = 'FILLED'
                container.branch = 'HQ'
                container.save(update_fields=['status', 'branch'])
                ContainerEvent.objects.create(
                    container=container,
                    action='RETURNED',
                    branch='HQ',
                    box=container.box,
                    user=None,
                    note='P12-36 bosh skladga qaytarildi',
                )


class Migration(migrations.Migration):

    dependencies = [
        ('production', '0066_tmo_balances'),
    ]

    operations = [
        migrations.RunPython(return_p12_36_to_bosh_sklad, migrations.RunPython.noop),
    ]
