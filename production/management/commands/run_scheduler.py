"""
Management Command: python manage.py run_scheduler

Har kuni tunda (Toshkent vaqti bilan 00:00 da) avtomatik ravishda:
1. O'tgan kun uchun barcha xodimlarning ish haqini yopish (close_daily_payroll)
2. Kunlik to'liq Excel hisobotini Telegram guruhga yuborish (send_daily_report)

Doimiy ravishda fonda (daemon) ishlaydi va Docker orqali nazorat qilinadi.
Server vaqti UTC bo'lishidan qat'i nazar, Django'ning Asia/Tashkent vaqti bilan ishlaydi.
"""

import gc
import json
import os
import subprocess
import sys
import time
import datetime
import logging
from django.conf import settings
from django.core.management.base import BaseCommand
from django.db import close_old_connections, connections
from django.utils import timezone

logger = logging.getLogger(__name__)

_JOB_RESULT_MARKER = "__SCHEDULER_JOB_RESULT__:"


def run_freeze_check() -> dict:
    """
    O'tgan oylarni muzlatish va 7 kunlik taymerlar (avval oylik sahifasi har ochilganda ishlardi va 2026-11-11 da
    butun saytni 504 qilgan). Endi shu yerda har soatda, 5000 tadan bo'lib bajariladi; ish yo'q bo'lsa tez o'tadi.
    """
    close_old_connections()
    try:
        from accounts.freeze_services import check_and_apply_freeze_timers
        months, tickets = check_and_apply_freeze_timers()
        return {'success': True, 'months': months, 'tickets': tickets}
    except Exception as e:
        logger.error(f"Muzlatish tekshiruvida xatolik: {e}", exc_info=True)
        return {'success': False, 'error': str(e)}
    finally:
        close_old_connections()
        gc.collect()


def execute_nightly_jobs(target_date: datetime.date) -> dict:
    """
    O'tgan kun uchun tungi operatsiyalarni ketma-ket bajarish:
    1. Ish haqini yopish va balansga muhrlash (perform_daily_closing)
    2. Oylik hisobot (Excel) va to'liq ma'lumotlar bazasi zaxira nusxasini (.sql.gz) Telegramga yuborish
    """
    close_old_connections()
    results = {}

    # 1. Kunlik ish haqini yopish
    try:
        from accounts.management.commands.close_daily_payroll import perform_daily_closing
        closing_res = perform_daily_closing(target_date)
        results['closing'] = {
            'success': True,
            'workers_count': closing_res.get('workers_count', 0),
            'total_units': closing_res.get('total_units', 0),
            'total_amount': float(closing_res.get('total_amount', 0) or 0),
        }
    except Exception as e:
        logger.error(f"Kunlik hisobni yopishda xatolik: {e}", exc_info=True)
        results['closing'] = {'success': False, 'error': str(e)}

    # 2. Telegramga Oylik hisobot (Excel) va to'liq Baza Zaxira nusxasini (.sql.gz) yuborish
    try:
        from production.telegram_reports import send_month_to_date_telegram_report
        report_res = send_month_to_date_telegram_report(target_date=target_date)
        results['report'] = report_res
    except Exception as e:
        logger.error(f"Telegram oylik hisobot va baza zaxirasini yuborishda xatolik: {e}", exc_info=True)
        results['report'] = {'success': False, 'message': str(e)}

    close_old_connections()
    gc.collect()
    return results


def _run_isolated_job(flag: str, target_date: datetime.date = None, timeout: int = 300) -> dict:
    """
    Og'ir hisobot/muzlatish vazifasini alohida qisqa umrli subprocess'da ishga tushiradi.
    Vazifa tugashi bilan bola jarayon yopiladi va band qilingan 100% RAM darhol OS'ga qaytadi.
    """
    manage_py = os.path.join(str(settings.BASE_DIR), 'manage.py')
    cmd = [sys.executable, manage_py, 'run_scheduler', flag]
    if target_date is not None:
        cmd.extend(['--date', target_date.isoformat()])

    env = os.environ.copy()
    env.setdefault('MALLOC_ARENA_MAX', '2')

    # Bola jarayon ishlayotganda asosiy scheduler bo'sh ulanish ushlab turmasin
    connections.close_all()

    try:
        proc = subprocess.run(
            cmd,
            capture_output=True,
            text=True,
            timeout=timeout,
            env=env,
            cwd=str(settings.BASE_DIR),
        )
    except subprocess.TimeoutExpired:
        logger.error("Scheduler subprocess (%s) vaqt limiti (%ss) dan oshdi", flag, timeout)
        return {'success': False, 'message': f"Timeout ({timeout}s)"}
    except Exception as exc:
        logger.error("Scheduler subprocess (%s) ishga tushmadi: %s", flag, exc, exc_info=True)
        return {'success': False, 'message': str(exc)}

    for line in reversed((proc.stdout or '').splitlines()):
        if line.startswith(_JOB_RESULT_MARKER):
            payload = line[len(_JOB_RESULT_MARKER):].strip()
            try:
                return json.loads(payload)
            except ValueError:
                break

    err_tail = (proc.stderr or proc.stdout or '').strip()[-400:]
    if proc.returncode != 0:
        logger.error("Scheduler subprocess (%s) xato bilan tugadi (rc=%s): %s", flag, proc.returncode, err_tail)
        return {'success': False, 'message': err_tail or f"Exit code {proc.returncode}"}
    return {'success': True, 'message': err_tail}


def _emit_job_result(stdout, payload: dict) -> None:
    stdout.write(_JOB_RESULT_MARKER + json.dumps(payload, default=str, ensure_ascii=False))


class Command(BaseCommand):
    help = "Kunlik tungi avtomatik hisobot va ish haqi yopish rejalashtiruvchisi (Scheduler)"

    def add_arguments(self, parser):
        parser.add_argument(
            '--now',
            action='store_true',
            help="Kutmasdan darhol hisobotni generatsiya qilib Telegramga jo'natish (Test uchun)"
        )
        parser.add_argument(
            '--date',
            type=str,
            help="Muayyan sana bo'yicha darhol jo'natish (YYYY-MM-DD)"
        )
        parser.add_argument(
            '--run-freeze',
            action='store_true',
            help="Faqat muzlatish tekshiruvini bir marta bajarib chiqish (subprocess rejimi)"
        )
        parser.add_argument(
            '--run-1800',
            action='store_true',
            help="Faqat 18:00 filial rasm-hisobotlarini bir marta bajarib chiqish (subprocess rejimi)"
        )
        parser.add_argument(
            '--run-nightly',
            action='store_true',
            help="Faqat 00:00 tungi yopish, Excel va DB backup vazifasini bir marta bajarib chiqish (subprocess rejimi)"
        )

    def _parse_date(self, date_str, default_date):
        if date_str:
            return datetime.datetime.strptime(date_str, "%Y-%m-%d").date()
        return default_date

    def handle(self, *args, **options):
        run_now = options.get('now')
        date_str = options.get('date')

        # SUBPROCESS REJIMLARI: faqat kerakli vaqtda ishga tushib, tugagach RAM'ni OS'ga qaytaradi
        if options.get('run_freeze'):
            res = run_freeze_check()
            _emit_job_result(self.stdout, res)
            return

        if options.get('run_1800'):
            target_date = self._parse_date(date_str, timezone.localdate())
            close_old_connections()
            try:
                from production.daily_image_reports import send_daily_1800_reports
                res = send_daily_1800_reports(target_date)
            except Exception as e:
                logger.error("18:00 hisobot subprocess xatoligi: %s", e, exc_info=True)
                res = {'success': False, 'message': str(e)}
            finally:
                close_old_connections()
                gc.collect()
            _emit_job_result(self.stdout, res)
            return

        if options.get('run_nightly'):
            now = timezone.localtime()
            default_date = now.date() - datetime.timedelta(days=1) if now.hour < 5 else now.date()
            target_date = self._parse_date(date_str, default_date)
            res = execute_nightly_jobs(target_date)
            _emit_job_result(self.stdout, res)
            return

        # TEST / DARHOL ISHGA TUSHIRISH REJIMI
        if run_now or date_str:
            now = timezone.localtime()
            default_date = now.date() - datetime.timedelta(days=1) if now.hour < 5 else now.date()
            target_date = self._parse_date(date_str, default_date)

            self.stdout.write(self.style.SUCCESS(f"🚀 Tungi hisobot darhol ishga tushirilmoqda (Sana: {target_date})..."))
            res = execute_nightly_jobs(target_date)
            self.stdout.write(f"1. Ish haqini yopish natijasi: {res.get('closing')}")
            self.stdout.write(f"2. Telegram hisoboti natijasi: {res.get('report')}")
            return

        # DOIMIY SCHEDULER REJIMI (bo'sh paytda minimal RAM, og'ir ishlar faqat vaqti kelganda subprocess'da)
        self.stdout.write(self.style.SUCCESS("⏰ TERRY JAR Avtomatik Scheduler ishga tushdi (RAM-izolyatsiya rejimi)..."))
        self.stdout.write("📅 1. Har kuni 18:00 da (Toshkent vaqti): Filiallar kunlik rasm-hisobotlari (alohida subprocess)")
        self.stdout.write("📅 2. Har kuni 00:00 da (Toshkent vaqti): Kunlik ish haqi yopish, oylik Excel va DB Backup (alohida subprocess)")
        self.stdout.write("📅 3. Har soatda: o'tgan oylarni muzlatish va 7 kunlik taymerlar (alohida subprocess)")

        last_executed_date = None
        last_1800_executed_date = None
        last_freeze_check = None

        # Bo'sh holatda hech qanday DB ulanishini ochiq ushlab turmaymiz
        connections.close_all()

        while True:
            try:
                now = timezone.localtime()
                today = now.date()
                yesterday = today - datetime.timedelta(days=1)

                # 3. Har soatda: muzlatish tekshiruvi (subprocess -> RAM qaytadi)
                if last_freeze_check != (today, now.hour):
                    last_freeze_check = (today, now.hour)
                    res_freeze = _run_isolated_job('--run-freeze', timeout=180)
                    self.stdout.write(f"[{now.strftime('%Y-%m-%d %H:%M:%S')}] 🔒 Muzlatish tekshiruvi: {res_freeze}")

                # 1. Faqat 18:00–18:15 oralig'ida: Filiallar Kunlik Rasm-Hisobotlari (subprocess -> RAM qaytadi)
                if now.hour == 18 and now.minute <= 15 and last_1800_executed_date != today:
                    self.stdout.write(self.style.NOTICE(
                        f"[{now.strftime('%Y-%m-%d %H:%M:%S')}] ⏰ 18:00 Filiallar hisobot vaqti keldi! "
                        f"Alohida jarayonda Bosh bino va Uychi hisobot rasmlari jo'natilmoqda..."
                    ))

                    res_1800 = _run_isolated_job('--run-1800', target_date=today, timeout=300)
                    if res_1800.get('success'):
                        last_1800_executed_date = today
                        self.stdout.write(self.style.SUCCESS(
                            f"[{now.strftime('%Y-%m-%d %H:%M:%S')}] ✅ 18:00 hisobot rasmlari muvaffaqiyatli jo'natildi."
                        ))
                    else:
                        self.stdout.write(self.style.WARNING(
                            f"[{now.strftime('%Y-%m-%d %H:%M:%S')}] ⚠️ 18:00 hisobotida ogohlantirish: {res_1800}. "
                            f"Keyingi daqiqada qayta urinib ko'riladi..."
                        ))
                        time.sleep(60)
                        continue

                # 2. Faqat 00:00–00:45 oralig'ida: Tungi ish haqi yopish, Oylik Excel va DB Backup (subprocess -> RAM qaytadi)
                if now.hour == 0 and now.minute <= 45 and last_executed_date != yesterday:
                    self.stdout.write(self.style.NOTICE(
                        f"[{now.strftime('%Y-%m-%d %H:%M:%S')}] Tungi hisobot va baza backup vaqti keldi! "
                        f"Alohida jarayonda kechagi kun ({yesterday}) uchun oylik hisobot va DB backup yuborilmoqda..."
                    ))

                    res = _run_isolated_job('--run-nightly', target_date=yesterday, timeout=900)
                    report_status = res.get('report', {}) if isinstance(res, dict) else {}

                    if report_status.get('success'):
                        last_executed_date = yesterday
                        self.stdout.write(self.style.SUCCESS(
                            f"[{now.strftime('%Y-%m-%d %H:%M:%S')}] ✅ Tungi oylik hisobot va baza backup muvaffaqiyatli yuborildi: {report_status.get('message')}"
                        ))
                    else:
                        msg = report_status.get('message') or (res.get('message') if isinstance(res, dict) else str(res))
                        self.stdout.write(self.style.WARNING(
                            f"[{now.strftime('%Y-%m-%d %H:%M:%S')}] ⚠️ Tungi hisobot yuborishda muammo bo'ldi: {msg}. "
                            f"Keyingi daqiqada qayta urinib ko'riladi..."
                        ))
                        time.sleep(60)
                        continue

                # 30 soniya uxlab turish
                time.sleep(30)

            except Exception as e:
                logger.error(f"Scheduler siklida kutilmagan xatolik: {e}", exc_info=True)
                time.sleep(30)
