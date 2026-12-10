"""Bot patokka bergan pastallar sinxronini (meto_flow.sync_bot_dispatched_flows) bekor qilish.

    python manage.py undo_bot_sync          # nechta pastal qaytishini ko'rsatadi (hech narsa o'zgarmaydi)
    python manage.py undo_bot_sync --yes    # qaytaradi

Pastallar avvalgi bosqich/filialga, yuk xati qatorlari va yuk xatlari avvalgi holatiga, konteynerlar avvalgi
holat/filialga qaytadi; bekor qilingan pastal qayta sinxronlanmaydi. Qutilar va stikerlarga tegilmaydi.
"""
from django.core.management.base import BaseCommand

from production import meto_flow
from production.models import PastalFlow


class Command(BaseCommand):
    help = "Bot sinxronini bekor qilish (pastallar avvalgi joyiga qaytadi)."

    def add_arguments(self, parser):
        parser.add_argument('--yes', action='store_true', help="Haqiqatan qaytarish (aks holda faqat sanaydi).")

    def handle(self, *args, **options):
        pending = (PastalFlow.objects.filter(stage=PastalFlow.Stage.AT_PATOK)
                   .exclude(bot_sync_prev__in=['', meto_flow.SYNC_UNDONE]).count())
        if not options['yes']:
            self.stdout.write(f"Qaytariladigan pastallar: {pending}. Qaytarish uchun: --yes")
            return
        result = meto_flow.undo_bot_sync()
        self.stdout.write(self.style.SUCCESS(
            f"Qaytarildi: {result['flows']} pastal, {result['lines']} yuk xati qatori, "
            f"{result['containers']} konteyner, {result['shipments']} bo'sh yuk xati qayta ochildi."))
