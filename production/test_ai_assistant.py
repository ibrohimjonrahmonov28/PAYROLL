"""AI yordamchi (egasi 2026-12-11): Ollama soxta javoblar bilan — funksiya chaqirish, ruxsatlar, xatolar."""
import datetime
import json
from decimal import Decimal
from unittest import mock

from django.test import TestCase, override_settings
from django.urls import reverse
from django.utils import timezone

from accounts.models import User, Worker
from production import ai_assistant, ai_tools
from production.models import (AiChatJob, Article, ArticleOperation, Box, Container, CuttingBatch, CuttingBatchItem,
                               DailyPatokProgress, Operation, Order, OrderItem, OrderItemSize, Ticket)


def fake_ollama(*replies):
    """Ketma-ket javoblar: model avval funksiya so'raydi, keyin matn yozadi."""
    calls = []

    def _post(path, payload, timeout):
        calls.append(payload)
        return replies[len(calls) - 1]
    return _post, calls


@override_settings(AI_OLLAMA_URL='http://ai.test:11434', AI_MODEL='qwen3:14b', FREEZE_IN_BACKGROUND=False)
class AiAssistantTest(TestCase):
    def setUp(self):
        self.admin = User.objects.create_superuser(username='ai_admin', password='x', role=User.Role.SUPER_ADMIN)
        self.manager = User.objects.create_user(username='ai_mgr', password='x', role=User.Role.MANAGER)
        self.worker = Worker.objects.create(worker_id='W-AI-1', first_name='Muxlisa', last_name='Mallaboyeva')
        article = Article.objects.create(code='ART-AI', name='Futbolka', daily_norm=700)
        dazmol = ArticleOperation.objects.create(article=article, operation=Operation.objects.create(name='DAZMOL', code='DAZMOL'),
                                                 price_per_unit=Decimal('100'), sequence=9)
        self.order = Order.objects.create(order_number='ZAK-AI-1', article=article, total_quantity=600)
        item = OrderItem.objects.create(order=self.order, article=article, quantity=600)
        size = OrderItemSize.objects.create(order_item=item, size_name='M', planned_quantity=600)
        batch = CuttingBatch.objects.create(order_item=item, batch_number=1, pastal_code='P12-99', assigned_screen=5,
                                            assigned_branch='HQ', dispatch_status=CuttingBatch.DispatchStatus.ACCEPTED,
                                            accepted_at=timezone.now())
        cbi = CuttingBatchItem.objects.create(batch=batch, order_item_size=size, quantity=520, real_quantity=520)
        box = Box.objects.create(order=self.order, article=article, cutting_batch_item=cbi, box_number=1, quantity=520,
                                 assigned_screen=5, is_received_by_patok=True)
        Ticket.objects.create(box=box, article_operation=dazmol, quantity=520, worker=self.worker, total_amount=Decimal('52000'),
                              status=Ticket.Status.SCANNED, screen_number=5, scanned_at=timezone.now())

    # --- funksiyalar (bazadan, faqat o'qish) ---------------------------------------------------------------------
    def test_tools_read_real_numbers(self):
        day = ai_tools.patok_kunlik(patok='K5')
        self.assertEqual(day['patoklar'][0]['asosiy_dazmol'], 520)
        self.assertEqual(day['patoklar'][0]['norma'], 700)
        self.assertEqual(day['patoklar'][0]['foiz'], 74.3)
        self.assertEqual(ai_tools.zakaz_holati('ZAK-AI')['zakazlar'][0]['yakuniy_dazmol_dona'], 520)
        self.assertEqual(ai_tools.pastal_malumoti('P12-99')['pastallar'][0]['pastal_code'], 'P12-99')
        Container.objects.create(number=1)
        self.assertEqual(ai_tools.konteynerlar_holati()['jami'], 1)
        DailyPatokProgress.objects.create(screen_number=5, date=timezone.localdate(), patok_code='K5', dazmol_qty=520)
        self.assertEqual(ai_tools.patok_oylik()['patoklar'][0]['jami_dazmol'], 520)
        self.assertEqual(ai_tools.ishchi_maoshi('muxlisa')['ishchilar'][0]['tikuv_pul'], 52000)
        # xatolar AI'ga tushunarli matn bo'lib qaytadi
        self.assertIn('xato', ai_tools.run_tool('patok_kunlik', {'patok': 'Z99'}, self.admin))
        self.assertIn('xato', ai_tools.run_tool('yoq_funksiya', {}, self.admin))

    def test_salary_tool_only_for_superadmin(self):
        names = lambda user: {s['function']['name'] for s in ai_tools.tool_schemas(user)}   # noqa: E731
        self.assertIn('ishchi_maoshi', names(self.admin))
        self.assertNotIn('ishchi_maoshi', names(self.manager))
        self.assertEqual(ai_tools.run_tool('ishchi_maoshi', {'ism': 'Muxlisa'}, self.manager), {'xato': "Bu ma'lumotga ruxsat yo'q."})

    # --- suhbat oqimi --------------------------------------------------------------------------------------------
    def test_tool_call_then_answer(self):
        post, calls = fake_ollama(
            {'message': {'role': 'assistant', 'content': '', 'tool_calls': [
                {'function': {'name': 'patok_kunlik', 'arguments': {'patok': 'K5'}}}]}},
            {'message': {'role': 'assistant', 'content': "<think>hisob</think>K5 bugun 74,3%: 700 normadan 520 dona."}},
        )
        self.client.force_login(self.admin)
        with mock.patch.object(ai_assistant, '_post', post):
            res = self.client.post(reverse('ai_ask_api'), json.dumps({'question': 'Bugun K5 foizi?'}),
                                   content_type='application/json')
        job = res.json()['job']
        self.assertEqual((job['status'], job['answer'], job['tools']),
                         ('DONE', "K5 bugun 74,3%: 700 normadan 520 dona.", ['patok_kunlik']))
        tool_msg = calls[1]['messages'][-1]
        self.assertEqual(tool_msg['role'], 'tool')
        self.assertEqual(json.loads(tool_msg['content'])['patoklar'][0]['asosiy_dazmol'], 520)
        self.assertFalse(calls[0]['think'])
        # keyingi savolda oldingi savol-javob kontekst sifatida boradi
        post2, calls2 = fake_ollama({'message': {'role': 'assistant', 'content': 'Ha.'}})
        with mock.patch.object(ai_assistant, '_post', post2):
            self.client.post(reverse('ai_ask_api'), json.dumps({'question': 'Kechagi-chi?'}), content_type='application/json')
        self.assertIn('Bugun K5 foizi?', [m['content'] for m in calls2[0]['messages']])
        page = self.client.get(reverse('ai_chat'))
        self.assertContains(page, '74,3%')

    def test_ai_offline_gives_clear_message(self):
        self.client.force_login(self.admin)
        with override_settings(AI_OLLAMA_URL=''):
            job = self.client.post(reverse('ai_ask_api'), json.dumps({'question': 'Salom'}),
                                   content_type='application/json').json()['job']
        self.assertEqual(job['status'], 'ERROR')
        self.assertIn('AI hozir mavjud emas', job['answer'])
        with override_settings(AI_OLLAMA_URL=''):
            self.assertFalse(self.client.get(reverse('ai_status_api')).json()['online'])

    def test_access_only_superadmin(self):
        self.client.force_login(self.manager)
        self.assertEqual(self.client.post(reverse('ai_ask_api'), '{}', content_type='application/json').status_code, 403)
        self.assertEqual(self.client.get(reverse('ai_chat')).status_code, 302)
        self.client.logout()
        self.assertEqual(self.client.get(reverse('ai_chat')).status_code, 302)
        self.assertFalse(AiChatJob.objects.exists())

    def test_stale_running_job_is_closed(self):
        job = AiChatJob.objects.create(user=self.admin, question='?', status=AiChatJob.Status.RUNNING)
        AiChatJob.objects.filter(id=job.id).update(created_at=timezone.now() - datetime.timedelta(hours=2))
        self.client.force_login(self.admin)
        data = self.client.get(reverse('ai_job_api', args=[job.id])).json()['job']
        self.assertEqual(data['status'], 'ERROR')


@override_settings(AI_OLLAMA_URL='http://ai.test:11434', FREEZE_IN_BACKGROUND=True)
class AiWorkerQueueTest(TestCase):
    """Savol navbatga tushadi, javobni alohida ishchi (run_ai_worker) tayyorlaydi — sayt jarayoni qayta yonsa ham."""

    def setUp(self):
        self.admin = User.objects.create_superuser(username='ai_w_admin', password='x', role=User.Role.SUPER_ADMIN)

    def test_view_only_enqueues_and_worker_answers(self):
        from io import StringIO
        from django.core.management import call_command
        self.client.force_login(self.admin)
        job = self.client.post(reverse('ai_ask_api'), json.dumps({'question': 'Salom'}),
                               content_type='application/json').json()['job']
        self.assertEqual(job['status'], 'PENDING')
        post, _calls = fake_ollama({'message': {'role': 'assistant', 'content': 'Assalomu alaykum!'}})
        with mock.patch.object(ai_assistant, '_post', post):
            call_command('run_ai_worker', '--once', stdout=StringIO())
        data = self.client.get(reverse('ai_job_api', args=[job['id']])).json()['job']
        self.assertEqual((data['status'], data['answer']), ('DONE', 'Assalomu alaykum!'))

    def test_worker_restart_closes_interrupted_jobs(self):
        from io import StringIO
        from django.core.management import call_command
        job = AiChatJob.objects.create(user=self.admin, question='?', status=AiChatJob.Status.RUNNING)
        call_command('run_ai_worker', '--once', stdout=StringIO())
        job.refresh_from_db()
        self.assertEqual(job.status, AiChatJob.Status.ERROR)
        self.assertIn('qayta yuboring', job.answer)

    def test_branch_parameter_and_k1_k13_text(self):
        self.assertEqual(ai_tools.patok_kunlik(filial='Koson')['patoklar'], [])
        self.assertEqual(ai_tools.run_tool('patok_kunlik', {'patok': 'K1-K13'}, self.admin)['patoklar'], [])
        self.assertIn('xato', ai_tools.run_tool('patok_kunlik', {'filial': 'Toshkent'}, self.admin))
