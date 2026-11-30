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
