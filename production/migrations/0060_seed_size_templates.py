from django.db import migrations


DEFAULT_SIZE_TEMPLATES = [
    {
        'name': 'Kattalar: S (46) – 3XL (56)',
        'size_labels': 'S (46), M (48), L (50), XL (52), 2XL (54), 3XL (56)',
        'sort_order': 1,
    },
    {
        'name': 'Bolalar: 110 – 146',
        'size_labels': '110, 116, 122, 128, 134, 140, 146',
        'sort_order': 2,
    },
]


def seed_size_templates(apps, schema_editor):
    SizeTemplate = apps.get_model('production', 'SizeTemplate')
    for row in DEFAULT_SIZE_TEMPLATES:
        SizeTemplate.objects.get_or_create(
            name=row['name'],
            defaults={
                'size_labels': row['size_labels'],
                'sort_order': row['sort_order'],
            },
        )


class Migration(migrations.Migration):

    dependencies = [
        ('production', '0059_sizetemplate_orderitem_size_template'),
    ]

    operations = [
        migrations.RunPython(seed_size_templates, reverse_code=migrations.RunPython.noop),
    ]
