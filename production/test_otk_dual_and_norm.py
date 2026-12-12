import json
from datetime import timedelta
from decimal import Decimal

from django.test import Client, TestCase
from django.urls import reverse
from django.utils import timezone

from accounts.models import User, Worker
from production.models import (
    Article,
    ArticleOperation,
    Box,
    BoxQualityInspectionLog,
    ControlSetting,
    Customer,
    CuttingBatch,
    CuttingBatchItem,
    Operation,
    Order,
    OrderItem,
    OrderItemSize,
    PrintJob,
    ProductModel,
    ReceiptPrinter,
    Ticket,
)


class DualOtkAndNormTests(TestCase):
    def setUp(self):
        self.superadmin = User.objects.create_superuser(
            username='sa_otk_dual',
            password='pw',
            first_name='Super',
            last_name='Admin',
        )
        self.master = User.objects.create_user(
            username='master_otk_dual',
            password='pw',
            role=User.Role.MASTER,
        )
        # Bitta patokning yagona CONTROL logini (2 ta planshet shu bilan kiradi)
        self.patok_user = User.objects.create_user(
            username='patokk1',
            password='pw',
            role=User.Role.CONTROL,
            branch=User.Branch.HQ,
        )
        # 2 ta OTK xodimi — Worker.save() avtomatik User yaratishi mumkin, shuning uchun
        # atayin user=None holatini (bog'lanmagan xodim) ham real tekshiramiz
        self.worker_a = Worker.objects.create(
            worker_id='W-101',
            first_name='Ali',
            last_name='Valiyev',
            is_active=True,
        )
        self.worker_b = Worker.objects.create(
            worker_id='W-102',
            first_name='Vali',
            last_name='Olimov',
            is_active=True,
        )
        Worker.objects.filter(pk__in=[self.worker_a.pk, self.worker_b.pk]).update(user=None)
        self.worker_a.refresh_from_db()
        self.worker_b.refresh_from_db()
        self.assertIsNone(self.worker_a.user)
        self.assertIsNone(self.worker_b.user)
        # Patok K1 uchun yagona termo printer
        self.printer = ReceiptPrinter.objects.create(
            screen_number=1,
            host='tablet',
            is_active=True,
        )

        # OTK kunlik normasi = 500 dona
        setting = ControlSetting.get_settings()
        setting.otk_daily_norm = 500
        setting.require_all_operations_scanned = False
        setting.save()

        self.customer = Customer.objects.create(name='Dual OTK Client')
        self.pmodel = ProductModel.objects.create(name='Model Dual', code='M-DUAL')
        self.article = Article.objects.create(name='Art Dual', code='A-DUAL', model=self.pmodel)
        self.op = Operation.objects.create(name='Tikish', code='OP-DUAL')
        self.aop = ArticleOperation.objects.create(
            article=self.article,
            operation=self.op,
            sequence=1,
            price_per_unit=Decimal('100.00'),
            is_active=True,
        )
        self.order = Order.objects.create(
            order_number='ORD-DUAL-1',
            customer=self.customer,
            status=Order.Status.IN_PROGRESS,
        )
        self.order_item = OrderItem.objects.create(order=self.order, article=self.article, quantity=2000)
        self.size = OrderItemSize.objects.create(order_item=self.order_item, size_name='L', planned_quantity=2000)
        self.batch = CuttingBatch.objects.create(
            order_item=self.order_item,
            batch_number=701,
            pastal_code='P-701',
            assigned_screen=1,
            dispatch_status=CuttingBatch.DispatchStatus.ACCEPTED,
        )
        self.bitem = CuttingBatchItem.objects.create(
            batch=self.batch,
            order_item_size=self.size,
            quantity=2000,
            real_quantity=2000,
        )

    def _make_box(self, box_number, qty):
        box = Box.objects.create(
            order=self.order,
            article=self.article,
            cutting_batch_item=self.bitem,
            box_number=box_number,
            quantity=qty,
            pastal_number='P-701',
            assigned_screen=1,
        )
        Ticket.objects.create(
            box=box,
            article_operation=self.aop,
            ticket_code=f'TC-DUAL-{box_number}',
            quantity=qty,
            price_per_unit=Decimal('100.00'),
            total_amount=Decimal('100.00') * qty,
            screen_number=1,
        )
        return box

    def test_two_tablets_same_patok_login_independent_sessions_shared_printer_and_otk_report(self):
        box1 = self._make_box(1, 250)
        box2 = self._make_box(2, 500)

        # 2 ta mustaqil planshet (alohida sessiya), ikkalasi ham patokk1 bilan kiradi
        tablet1 = Client()
        tablet2 = Client()
        self.assertTrue(tablet1.login(username='patokk1', password='pw'))
        self.assertTrue(tablet2.login(username='patokk1', password='pw'))

        # Har bir planshet o'z OTK xodimining birkasini skaner qiladi
        r_id1 = tablet1.post(
            reverse('control:api_identify_operator'),
            data=json.dumps({'code': 'W-101'}),
            content_type='application/json',
        )
        r_id2 = tablet2.post(
            reverse('control:api_identify_operator'),
            data=json.dumps({'code': 'W-102'}),
            content_type='application/json',
        )
        self.assertEqual(r_id1.status_code, 200)
        self.assertEqual(r_id2.status_code, 200)
        self.assertEqual(r_id1.json()['operator']['worker_id'], 'W-101')
        self.assertEqual(r_id2.json()['operator']['worker_id'], 'W-102')

        # 1-planshet: 200 1-sort + 30 ta'mir + 20 2-sort = 250 jami (50% norma)
        r_sub1 = tablet1.post(
            reverse('control:api_submit'),
            data=json.dumps({
                'box_id': box1.id,
                'mode': 'INITIAL',
                'total_qty': 250,
                'second_sort_qty': 20,
                'repair_qty': 30,
                'repair_details': [],
                'defect_details': [],
            }),
            content_type='application/json',
        )
        self.assertEqual(r_sub1.status_code, 200)
        st1 = r_sub1.json()['today_stats']
        self.assertEqual(st1['first_sort'], 200)
        self.assertEqual(st1['repair'], 30)
        self.assertEqual(st1['second_sort'], 20)
        self.assertEqual(st1['total_inspected'], 250)
        self.assertEqual(st1['daily_norm'], 500)
        self.assertEqual(st1['norm_pct'], 50.0)
        self.assertFalse(st1['is_norm_completed'])

        # 2-planshet: 400 1-sort + 50 ta'mir + 50 2-sort = 500 jami (100% norma!)
        r_sub2 = tablet2.post(
            reverse('control:api_submit'),
            data=json.dumps({
                'box_id': box2.id,
                'mode': 'INITIAL',
                'total_qty': 500,
                'second_sort_qty': 50,
                'repair_qty': 50,
                'repair_details': [],
                'defect_details': [],
            }),
            content_type='application/json',
        )
        self.assertEqual(r_sub2.status_code, 200)
        st2 = r_sub2.json()['today_stats']
        self.assertEqual(st2['total_inspected'], 500)
        self.assertEqual(st2['norm_pct'], 100.0)
        self.assertTrue(st2['is_norm_completed'])

        # Ikkala ta'mir cheki ham bitta patok (screen=1) printeriga navbatga tushgan
        jobs = list(PrintJob.objects.filter(printer=self.printer).order_by('id'))
        self.assertEqual(len(jobs), 2)
        self.assertEqual(jobs[0].box_id, box1.id)
        self.assertEqual(jobs[1].box_id, box2.id)

        # Planshet 1 hali ham faqat o'zining (Ali) sonini ko'radi, Planshet 2 — Valinikini
        home1 = tablet1.get('/control/')
        home2 = tablet2.get('/control/')
        self.assertEqual(home1.status_code, 200)
        self.assertEqual(home2.status_code, 200)
        self.assertEqual(home1.context['today_total_inspected'], 250)
        self.assertEqual(home1.context['today_norm_pct'], 50.0)
        self.assertEqual(home2.context['today_total_inspected'], 500)
        self.assertEqual(home2.context['today_norm_pct'], 100.0)

        # /control/v2/ ham normani ko'rsatadi
        v2_home = tablet2.get('/control/v2/')
        self.assertEqual(v2_home.status_code, 200)
        self.assertEqual(v2_home.context['today_total_inspected'], 500)
        self.assertEqual(v2_home.context['otk_daily_norm'], 500)

        # /control/api/recent/ ham today_stats va norma maydonlarini qaytaradi
        rec1 = tablet1.get(reverse('control:api_recent')).json()
        self.assertEqual(rec1['today_total_inspected'], 250)
        self.assertEqual(rec1['otk_daily_norm'], 500)
        self.assertEqual(rec1['today_stats']['norm_pct'], 50.0)

        # Bazada ikkala log ham patokk1 (User bog'lanmagan) bilan yozilgan bo'lsa-da,
        # /sewing-statistics/otk/ ularni [Nazoratchi: ...] tegi orqali 2 ta alohida qatorga ajratishi shart!
        self.assertEqual(
            BoxQualityInspectionLog.objects.filter(inspector=self.patok_user).count(),
            2,
        )

        # /sewing-statistics/otk/ — Worker.user=None bo'lsa ham 2 ta alohida qator!
        admin_client = Client()
        admin_client.force_login(self.superadmin)
        res_otk = admin_client.get('/sewing-statistics/otk/')
        self.assertEqual(res_otk.status_code, 200)

        inspectors = res_otk.context['inspectors_list']
        self.assertEqual(len(inspectors), 2)
        # Reyting bo'yicha 1-o'rin Vali (500), 2-o'rin Ali (250)
        self.assertEqual(inspectors[0]['name'], 'Vali Olimov')
        self.assertEqual(inspectors[0]['uid'], 'W-102')
        self.assertEqual(inspectors[0]['total_inspected'], 500)
        self.assertEqual(inspectors[0]['norm_pct'], 100.0)
        self.assertEqual(inspectors[0]['norm_diff'], 0)
        self.assertTrue(inspectors[0]['is_norm_completed'])
        self.assertFalse(inspectors[0]['is_unbadged'])

        self.assertEqual(inspectors[1]['name'], 'Ali Valiyev')
        self.assertEqual(inspectors[1]['uid'], 'W-101')
        self.assertEqual(inspectors[1]['total_inspected'], 250)
        self.assertEqual(inspectors[1]['norm_pct'], 50.0)
        self.assertEqual(inspectors[1]['norm_diff'], -250)
        self.assertFalse(inspectors[1]['is_norm_completed'])

        kpis = res_otk.context['kpis']
        self.assertEqual(kpis['total_inspected_qty'], 750)
        self.assertEqual(kpis['badged_inspectors_count'], 2)
        self.assertEqual(kpis['unbadged_count'], 0)
        self.assertEqual(kpis['norm_completed_count'], 1)
        self.assertEqual(kpis['avg_norm_pct'], 75.0)

        # Tab 2: Patoklar kesimida — K1 ostida 2 ta OTK va har birining ulushi (%)
        res_patoks = admin_client.get('/sewing-statistics/otk/?tab=patoks')
        self.assertEqual(res_patoks.status_code, 200)
        k1 = next(p for p in res_patoks.context['patoks_list'] if p['patok_code'] == 'K1')
        self.assertEqual(k1['total_inspected'], 750)
        self.assertEqual(k1['inspectors_count'], 2)
        self.assertEqual(k1['inspectors'][0]['name'], 'Vali Olimov')
        self.assertEqual(k1['inspectors'][0]['share_pct'], 66.7)
        self.assertEqual(k1['inspectors'][1]['name'], 'Ali Valiyev')
        self.assertEqual(k1['inspectors'][1]['share_pct'], 33.3)
        # Drawer loglarida ham patokk1 emas, haqiqiy ismlar chiqadi
        log_names = {r['inspector_name'] for r in k1['recent_logs']}
        self.assertEqual(log_names, {'Ali Valiyev', 'Vali Olimov'})

    def test_unbadged_terminal_scans_flagged_separately_and_excluded_from_norm_kpis(self):
        b1 = self._make_box(11, 600)
        b2 = self._make_box(12, 100)

        BoxQualityInspectionLog.objects.create(
            box=b1,
            inspector=self.patok_user,
            action_type=BoxQualityInspectionLog.ActionType.INITIAL,
            inspected_qty=600,
            first_sort_qty=580,
            second_sort_qty=10,
            repair_qty=10,
            notes='[Nazoratchi: Ali Valiyev (W-101)]\n[Terminal: patokk1]',
        )
        # Birkasiz (Nazoratchi tegisiz) terminal yozuvi
        BoxQualityInspectionLog.objects.create(
            box=b2,
            inspector=self.patok_user,
            action_type=BoxQualityInspectionLog.ActionType.INITIAL,
            inspected_qty=100,
            first_sort_qty=100,
            second_sort_qty=0,
            repair_qty=0,
            notes='[Terminal: patokk1]',
        )

        client = Client()
        client.force_login(self.superadmin)
        res = client.get('/sewing-statistics/otk/')
        self.assertEqual(res.status_code, 200)

        inspectors = res.context['inspectors_list']
        self.assertEqual(len(inspectors), 2)
        # Birkali yuqorida, birkasiz pastda
        self.assertEqual(inspectors[0]['name'], 'Ali Valiyev')
        self.assertFalse(inspectors[0]['is_unbadged'])
        self.assertTrue(inspectors[0]['is_norm_completed'])

        self.assertEqual(inspectors[1]['name'], 'Birkasiz (patokk1)')
        self.assertTrue(inspectors[1]['is_unbadged'])
        self.assertFalse(inspectors[1]['is_norm_completed'])

        kpis = res.context['kpis']
        self.assertEqual(kpis['total_inspected_qty'], 700)
        self.assertEqual(kpis['badged_inspectors_count'], 1)
        self.assertEqual(kpis['unbadged_count'], 1)
        self.assertEqual(kpis['norm_completed_count'], 1)
        self.assertEqual(kpis['avg_norm_pct'], 120.0)

    def test_worker_linked_to_user_merges_old_and_new_logs_cleanly(self):
        # Xodimda User bor, lekin ertalabki log patokk1 bilan saqlangan, tushdan keyingi log worker.user bilan
        linked_user = User.objects.create_user(
            username='ali_personal',
            password='pw',
            first_name='Ali',
            last_name='Valiyev',
            uid='555111',
            role=User.Role.USER,
            branch=User.Branch.HQ,
        )
        self.worker_a.user = linked_user
        self.worker_a.save(update_fields=['user'])

        b1 = self._make_box(21, 120)
        b2 = self._make_box(22, 80)

        now = timezone.now()
        log1 = BoxQualityInspectionLog.objects.create(
            box=b1,
            inspector=self.patok_user,
            action_type=BoxQualityInspectionLog.ActionType.INITIAL,
            inspected_qty=120,
            first_sort_qty=120,
            notes='[Nazoratchi: Ali Valiyev (W-101)]\n[Terminal: patokk1]',
        )
        log2 = BoxQualityInspectionLog.objects.create(
            box=b2,
            inspector=linked_user,
            action_type=BoxQualityInspectionLog.ActionType.INITIAL,
            inspected_qty=80,
            first_sort_qty=80,
            notes='[Nazoratchi: Ali Valiyev (W-101)]\n[Terminal: patokk1]',
        )
        # 2 soatlik oraliq bilan soatlik tezlik = 200 / 2 = 100 dona/soat
        BoxQualityInspectionLog.objects.filter(pk=log1.pk).update(created_at=now - timedelta(hours=2))
        BoxQualityInspectionLog.objects.filter(pk=log2.pk).update(created_at=now)

        client = Client()
        client.force_login(self.superadmin)
        res = client.get('/sewing-statistics/otk/')
        self.assertEqual(res.status_code, 200)
        inspectors = res.context['inspectors_list']
        self.assertEqual(len(inspectors), 1)
        self.assertEqual(inspectors[0]['total_inspected'], 200)
        self.assertEqual(inspectors[0]['units_per_hour'], 100)
        self.assertIn('–', inspectors[0]['work_span_str'])

    def test_superadmin_update_otk_daily_norm_endpoint_and_zero_norm(self):
        url = reverse('superadmin_update_otk_daily_norm')

        # Master o'zgartira olmaydi
        m_client = Client()
        m_client.force_login(self.master)
        r_deny = m_client.post(url, {'otk_daily_norm': '800'})
        self.assertNotEqual(r_deny.status_code, 200)
        self.assertEqual(ControlSetting.get_otk_daily_norm(), 500)

        # Superadmin form POST + next redirect
        s_client = Client()
        s_client.force_login(self.superadmin)
        r_post = s_client.post(url, {'otk_daily_norm': '800', 'next': '/sewing-statistics/otk/?branch=HQ'})
        self.assertEqual(r_post.status_code, 302)
        self.assertEqual(r_post['Location'], '/sewing-statistics/otk/?branch=HQ')
        self.assertEqual(ControlSetting.get_otk_daily_norm(), 800)

        # Superadmin AJAX JSON
        r_ajax = s_client.post(
            url,
            {'otk_daily_norm': '0'},
            HTTP_X_REQUESTED_WITH='XMLHttpRequest',
        )
        self.assertEqual(r_ajax.status_code, 200)
        self.assertTrue(r_ajax.json()['success'])
        self.assertEqual(r_ajax.json()['otk_daily_norm'], 0)
        self.assertEqual(ControlSetting.get_otk_daily_norm(), 0)

        # Noto'g'ri qiymat rad etiladi
        r_bad = s_client.post(
            url,
            {'otk_daily_norm': '-5'},
            HTTP_X_REQUESTED_WITH='XMLHttpRequest',
        )
        self.assertEqual(r_bad.status_code, 400)

        # Norma = 0 bo'lganda sahifa xatosiz ochiladi
        b1 = self._make_box(31, 100)
        BoxQualityInspectionLog.objects.create(
            box=b1,
            inspector=self.patok_user,
            action_type=BoxQualityInspectionLog.ActionType.INITIAL,
            inspected_qty=100,
            first_sort_qty=100,
            notes='[Nazoratchi: Ali Valiyev (W-101)]',
        )
        res_zero = s_client.get('/sewing-statistics/otk/')
        self.assertEqual(res_zero.status_code, 200)
        self.assertEqual(res_zero.context['otk_daily_norm'], 0)
        self.assertEqual(res_zero.context['inspectors_list'][0]['norm_pct'], 0.0)

        # Superadmin defect_reasons sahifasi ham xatosiz ochiladi
        res_cfg = s_client.get(reverse('superadmin_defect_reasons'))
        self.assertEqual(res_cfg.status_code, 200)
        self.assertContains(res_cfg, 'OTK nazoratchisi kunlik normasi')

    def test_all_time_second_sort_reasons_percentages(self):
        from production.models import DefectReason

        DefectReason.objects.create(
            code='BRK-001',
            name="Chok qiyshiq yoki to'lqinsimon",
            category=DefectReason.Category.SEWING,
            defect_type=DefectReason.DefectType.REPAIRABLE,
        )
        DefectReason.objects.create(
            code='BRK-006',
            name="Mato ignadan yoki pichoqdan teshilgan",
            category=DefectReason.Category.FABRIC,
            defect_type=DefectReason.DefectType.NON_REPAIRABLE,
        )

        patok_uychi = User.objects.create_user(
            username='patoku2',
            password='pw',
            role=User.Role.CONTROL,
            branch=User.Branch.UYCHI,
        )

        b_old = self._make_box(41, 100)
        b_today = self._make_box(42, 100)
        b_uychi = Box.objects.create(
            order=self.order,
            article=self.article,
            box_number=43,
            quantity=50,
            razmer='L',
            assigned_screen=15,
        )

        # 30 kun oldingi log: 2 ta "Chok qiyshiq..." + 1 ta "Mato ignadan..." = 3 ta
        old_log = BoxQualityInspectionLog.objects.create(
            box=b_old,
            inspector=self.patok_user,
            action_type=BoxQualityInspectionLog.ActionType.INITIAL,
            inspected_qty=100,
            first_sort_qty=97,
            second_sort_qty=3,
            notes=(
                "--- 2-SORT SABABLARI ---\n"
                "• #1 dona: Sabab: [Chok qiyshiq yoki to'lqinsimon] | Operatsiya: [Yoqa tikish (Tikuvchi: Malika)]\n"
                "• #2 dona: Sabab: [Chok qiyshiq yoki to'lqinsimon] | Operatsiya: [Yoqa tikish]\n"
                "• #3 dona: Sabab: [Mato ignadan yoki pichoqdan teshilgan] | Operatsiya: [Tikishga aloqador emas]\n"
                "[Terminal: patokk1]"
            ),
        )
        BoxQualityInspectionLog.objects.filter(pk=old_log.pk).update(
            created_at=timezone.now() - timedelta(days=30)
        )

        # Bugungi ta'mirdan 2-sortga o'tgan log (izohsiz — "Sabab ko'rsatilmagan" bo'ladi): 1 ta
        BoxQualityInspectionLog.objects.create(
            box=b_today,
            inspector=self.patok_user,
            action_type=BoxQualityInspectionLog.ActionType.REPAIR_RETURN,
            inspected_qty=5,
            first_sort_qty=4,
            second_sort_qty=0,
            defect_qty=1,
            notes='[Terminal: patokk1]',
        )

        # Uychi filiali (U2): 1 ta "Chok qiyshiq..."
        BoxQualityInspectionLog.objects.create(
            box=b_uychi,
            inspector=patok_uychi,
            action_type=BoxQualityInspectionLog.ActionType.INITIAL,
            inspected_qty=50,
            first_sort_qty=49,
            second_sort_qty=1,
            notes=(
                "--- 2-SORT SABABLARI ---\n"
                "• #1 dona: Sabab: [Chok qiyshiq yoki to'lqinsimon] | Operatsiya: [Yon chok]\n"
                "[Terminal: patoku2]"
            ),
        )

        client = Client()
        client.force_login(self.superadmin)

        # 1. Barcha filiallar — butun davr (jami 5 dona: 3 ta Chok = 60.0%, 1 ta Mato = 20.0%, 1 ta Ko'rsatilmagan = 20.0%)
        res_all = client.get('/sewing-statistics/otk/?tab=reasons')
        self.assertEqual(res_all.status_code, 200)
        summary = res_all.context['reasons_summary']
        self.assertEqual(summary['total_qty'], 5)
        self.assertEqual(summary['initial_total'], 4)
        self.assertEqual(summary['repair_return_total'], 1)
        self.assertEqual(
            [(r['name'], r['qty'], r['pct']) for r in summary['reasons_list']],
            [
                ("Chok qiyshiq yoki to'lqinsimon", 3, 60.0),
                ("Mato ignadan yoki pichoqdan teshilgan", 1, 20.0),
                ("Sabab ko'rsatilmagan", 1, 20.0),
            ],
        )

        # 2. Faqat Uychi filiali — 1 ta (100.0%)
        res_uychi = client.get('/sewing-statistics/otk/?tab=reasons&branch=UYCHI')
        self.assertEqual(res_uychi.status_code, 200)
        u_summary = res_uychi.context['reasons_summary']
        self.assertEqual(u_summary['total_qty'], 1)
        self.assertEqual(u_summary['reasons_list'][0]['pct'], 100.0)
