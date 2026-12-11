"""AI yordamchi ishchisi (ai_worker konteyneri): navbatdagi savollarni (AiChatJob PENDING) birma-bir oladi va javob
tayyorlaydi (production/ai_assistant.ask). Sayt (gunicorn) jarayonlari qayta ishga tushsa ham javob uzilmaydi.

    python manage.py run_ai_worker           # doimiy
    python manage.py run_ai_worker --once    # navbatdagi bitta savol (sinov)
"""
import time

from django.core.management.base import BaseCommand
from django.db import close_old_connections

from production import ai_assistant


class Command(BaseCommand):
    help = "AI yordamchi savollariga javob tayyorlovchi doimiy jarayon."

    def add_arguments(self, parser):
        parser.add_argument('--once', action='store_true')
        parser.add_argument('--sleep', type=float, default=1.0)

    def handle(self, *args, **options):
        reset = ai_assistant.reset_interrupted_jobs()
        self.stdout.write(f"AI ishchisi ishga tushdi (uzilib qolgan savollar yopildi: {reset}).")
        while True:
            job = ai_assistant.claim_next_job()
            if job is not None:
                ai_assistant.ask(job)
                self.stdout.write(f"#{job.id} {job.status} ({len(job.tool_calls or [])} funksiya)")
            if options['once']:
                return
            if job is None:
                time.sleep(options['sleep'])
            close_old_connections()   # uzoq ishlaydigan jarayon: eskirgan / uzilgan DB ulanishi yangilanadi
