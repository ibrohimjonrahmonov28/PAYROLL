import datetime
import io
import json
from types import SimpleNamespace
from unittest.mock import patch

from django.core.management import call_command
from django.test import Client, TestCase

from accounts.models import User
from production.management.commands import run_scheduler


class SchedulerMemoryIsolationTests(TestCase):
    def setUp(self):
        self.superadmin = User.objects.create_superuser(
            username='sa_sched_mem',
            password='pw',
        )

    def test_run_freeze_cli_emits_structured_marker(self):
        out = io.StringIO()
        with patch('accounts.freeze_services.check_and_apply_freeze_timers', return_value=(1, 25)):
            call_command('run_scheduler', '--run-freeze', stdout=out)
        output = out.getvalue().strip()
        self.assertIn(run_scheduler._JOB_RESULT_MARKER, output)
        payload = json.loads(output.split(run_scheduler._JOB_RESULT_MARKER, 1)[1])
        self.assertTrue(payload['success'])
        self.assertEqual(payload['months'], 1)
        self.assertEqual(payload['tickets'], 25)

    def test_run_1800_cli_only_runs_for_requested_date_and_emits_marker(self):
        out = io.StringIO()
        with patch(
            'production.daily_image_reports.send_daily_1800_reports',
            return_value={'success': True, 'HQ': {'success': True}, 'UYCHI': {'success': True}},
        ) as mock_1800:
            call_command('run_scheduler', '--run-1800', '--date', '2026-11-30', stdout=out)
        mock_1800.assert_called_once_with(datetime.date(2026, 11, 30))
        payload = json.loads(out.getvalue().split(run_scheduler._JOB_RESULT_MARKER, 1)[1])
        self.assertTrue(payload['success'])

    def test_run_nightly_cli_runs_closing_and_report_and_emits_marker(self):
        out = io.StringIO()
        with (
            patch(
                'accounts.management.commands.close_daily_payroll.perform_daily_closing',
                return_value={'workers_count': 12, 'total_units': 500, 'total_amount': 100000},
            ) as mock_close,
            patch(
                'production.telegram_reports.send_month_to_date_telegram_report',
                return_value={'success': True, 'message': 'OK'},
            ) as mock_rep,
        ):
            call_command('run_scheduler', '--run-nightly', '--date', '2026-11-29', stdout=out)
        mock_close.assert_called_once_with(datetime.date(2026, 11, 29))
        mock_rep.assert_called_once_with(target_date=datetime.date(2026, 11, 29))
        payload = json.loads(out.getvalue().split(run_scheduler._JOB_RESULT_MARKER, 1)[1])
        self.assertTrue(payload['closing']['success'])
        self.assertTrue(payload['report']['success'])

    def test_run_isolated_job_parses_subprocess_result_and_sets_malloc_arena(self):
        fake_proc = SimpleNamespace(
            returncode=0,
            stdout=f"some log\n{run_scheduler._JOB_RESULT_MARKER}{{\"success\": true, \"months\": 0, \"tickets\": 0}}\n",
            stderr="",
        )
        with patch.object(run_scheduler.subprocess, 'run', return_value=fake_proc) as mock_run:
            res = run_scheduler._run_isolated_job('--run-1800', target_date=datetime.date(2026, 11, 30), timeout=120)
        self.assertTrue(res['success'])
        called_cmd = mock_run.call_args.args[0]
        self.assertIn('--run-1800', called_cmd)
        self.assertIn('2026-11-30', called_cmd)
        self.assertEqual(mock_run.call_args.kwargs['env']['MALLOC_ARENA_MAX'], '2')

    def test_daily_report_page_does_not_eagerly_load_preview_png(self):
        client = Client()
        client.force_login(self.superadmin)
        res = client.get('/sewing-statistics/daily-report/')
        self.assertEqual(res.status_code, 200)
        html = res.content.decode('utf-8')
        # Preview <img> sahifa ochilganda avtomatik PNG so'rovini yubormasligi kerak — faqat data-src!
        self.assertIn('id="reportImagePreview"', html)
        img_tag = html.split('id="reportImagePreview"', 1)[1].split('>', 1)[0]
        self.assertIn('data-src=', img_tag)
        self.assertNotIn(' src=', img_tag)

    def test_month_to_date_excel_streaming_multiday_and_bonus(self):
        from decimal import Decimal
        import openpyxl
        from django.test import override_settings
        from django.utils import timezone
        from accounts.models import Worker, WorkerPayout
        from production.excel_reports import generate_month_to_date_excel_report
        from production.models import (
            Article, ArticleOperation, Box, Customer, Operation, Order, ProductModel, Ticket,
        )

        worker = Worker.objects.create(worker_id='W-777', first_name='Hasan', last_name='Husanov', is_active=True)
        cust = Customer.objects.create(name='Excel Stream Cust')
        pm = ProductModel.objects.create(name='Model S', code='MS-1', daily_norm=50)
        art = Article.objects.create(name='Art S', code='AS-1', model=pm, daily_norm=50)
        op = Operation.objects.create(name='Yoqa tikish', code='OP-S1')
        aop = ArticleOperation.objects.create(article=art, operation=op, sequence=1, price_per_unit=Decimal('500.00'), difficulty=1.0)
        order = Order.objects.create(order_number='ORD-S1', customer=cust)
        box = Box.objects.create(order=order, article=art, box_number=7, quantity=100)

        tz = timezone.get_current_timezone()
        d1 = datetime.date(2026, 11, 1)
        d2 = datetime.date(2026, 11, 3)

        Ticket.objects.create(
            ticket_code='TK-S1', stiker_code='1001', box=box, article_operation=aop,
            quantity=60, price_per_unit=Decimal('500.00'), total_amount=Decimal('30000.00'),
            status=Ticket.Status.SCANNED, worker=worker, screen_number=2,
            scanned_at=timezone.make_aware(datetime.datetime(2026, 11, 1, 10, 0), tz),
        )
        Ticket.objects.create(
            ticket_code='TK-S2', stiker_code='1002', box=box, article_operation=aop,
            quantity=40, price_per_unit=Decimal('500.00'), total_amount=Decimal('20000.00'),
            status=Ticket.Status.SCANNED, worker=worker, screen_number=2,
            scanned_at=timezone.make_aware(datetime.datetime(2026, 11, 3, 14, 0), tz),
        )
        WorkerPayout.objects.create(
            worker=worker,
            payout_type=WorkerPayout.PayoutType.ADVANCE,
            amount=Decimal('10000.00'),
            payout_date=d1,
        )

        with override_settings(DAILY_BONUS_AMOUNT=5000):
            buf = generate_month_to_date_excel_report(target_date=d2)

        wb = openpyxl.load_workbook(buf, data_only=False)
        self.assertEqual(wb.sheetnames, ['Oylik Umumiy Tabel', '01.11', '02.11', '03.11', 'Stikerlar Xulosasi'])

        # 01.11 varag'i: 30 000 ish haqi, kechagi balans 0, stiker #1001, Quti #7, K2-Patok
        ws_d1 = wb['01.11']
        row_d1 = [ws_d1.cell(row=5, column=c).value for c in range(1, 13)]
        self.assertEqual(row_d1[2], 'Hasan Husanov')
        self.assertEqual(row_d1[3], 'K2-Patok')
        self.assertEqual(row_d1[4], 1)
        self.assertIn('Yoqa tikish: 60 ta', row_d1[5])
        self.assertEqual(row_d1[6], 30000.0)
        self.assertEqual(row_d1[7], 0.0)
        self.assertEqual(row_d1[8], '=H5+G5')
        self.assertIn('#1001', row_d1[11])
        self.assertIn('Quti: #7', row_d1[11])

        # 03.11 varag'i: kechagi balans = 30000 - 10000 avans = 20000, ishlagan kunlar = 2
        ws_d3 = wb['03.11']
        row_d3 = [ws_d3.cell(row=5, column=c).value for c in range(1, 13)]
        self.assertEqual(row_d3[4], 2)
        self.assertEqual(row_d3[6], 20000.0)
        self.assertEqual(row_d3[7], 20000.0)

        # Stikerlar Xulosasi: 2 ta bilet, 100 dona, 50 000 UZS
        ws_sum = wb['Stikerlar Xulosasi']
        self.assertEqual(ws_sum.cell(row=5, column=5).value, 2)
        self.assertEqual(ws_sum.cell(row=5, column=6).value, 100)
        self.assertEqual(ws_sum.cell(row=5, column=7).value, 50000.0)
        wb.close()
