from django.db import migrations
from django.db.models import Q


def _release_containers(Container, ContainerEvent, qs, note):
    for container in qs:
        box = container.box
        container.box = None
        container.repair_receipt = None
        container.linked_at = None
        container.status = 'EMPTY'
        container.save(update_fields=['box', 'repair_receipt', 'linked_at', 'status'])
        ContainerEvent.objects.create(
            container=container,
            action='RELEASED',
            branch=container.branch,
            box=box,
            user=None,
            note=note[:200],
        )


def release_stuck_otk_containers(apps, schema_editor):
    """OTK dan allaqachon o'tgan, bekor qilingan yoki qutisi o'chib ketgan (yetim) konteynerlarni bo'shatish."""
    Container = apps.get_model('production', 'Container')
    ContainerEvent = apps.get_model('production', 'ContainerEvent')

    # 1. OTK dan o'tgan (yoki ta'mirda bo'lgan) qutilarga biriktirilgan konteynerlar
    _release_containers(
        Container,
        ContainerEvent,
        Container.objects.select_related('box')
        .filter(box__isnull=False)
        .filter(Q(box__is_controlled=True) | Q(box__controlled_at__isnull=False) | Q(box__controlled_repair_qty__gt=0)),
        "OTK dan o'tgan quti — avtomatik bo'shatildi",
    )

    # 2. Bekor qilingan qutilarga bog'lanib qolgan konteynerlar
    _release_containers(
        Container,
        ContainerEvent,
        Container.objects.select_related('box').filter(box__status='CANCELLED'),
        "Bekor qilingan quti — avtomatik bo'shatildi",
    )

    # 3. Quti va cheki yo'q, lekin bo'sh holatga tushmagan yetim konteynerlar
    _release_containers(
        Container,
        ContainerEvent,
        Container.objects.filter(box__isnull=True, repair_receipt__isnull=True).exclude(status='EMPTY'),
        "Yetim konteyner — avtomatik bo'shatildi",
    )


class Migration(migrations.Migration):

    dependencies = [
        ('production', '0062_restore_box_quantity_from_tickets'),
    ]

    operations = [
        migrations.RunPython(release_stuck_otk_containers, migrations.RunPython.noop),
    ]
