"""
Beta (2026-11-12): bitta /beta/ sahifasi — sanoqchi 1-sort (CONTROL/TAMIRn qismlari) va 2-sorti, upakovka,
rollar bo'yicha tablar. Muzlatilgan /control/ sahifasi o'zgarmaydi.
"""
import json

from django.test import TestCase
from django.urls import reverse
from django.utils import timezone

from accounts.models import User, Worker
from production.models import (Article, Box, BoxQualityInspectionLog, Order, PackingScan,
                               RepairReceipt, SecondSortBatch)


class PackingBetaTest(TestCase):
    def setUp(self):
        self.admin = User.objects.create_superuser(username='pk_admin', password='x', role=User.Role.SUPER_ADMIN)
        self.otk = User.objects.create_user(username='patokk1', password='x', role=User.Role.CONTROL, assigned_screen=1)
        self.packing = User.objects.create_user(username='upakovka1', password='x', role=User.Role.PACKING)
        self.counter = User.objects.create_user(username='sanoqchi1', password='x', role=User.Role.COUNTER)
        self.master = User.objects.create_user(username='upakovka_master', password='x', role=User.Role.PACKING_MASTER)
        self.packer = Worker.objects.create(worker_id='W-900', first_name='Taxlovchi', last_name='Bir')
        self.article = Article.objects.create(code='ART-PK', name='Futbolka')
        self.order = Order.objects.create(order_number='ORD-PK', article=self.article, packing_beta=True)
        self.box = Box.objects.create(order=self.order, article=self.article, box_number=1, quantity=50,
                                      razmer='M', assigned_screen=1)
        self.hub = reverse('packing:hub')

    def post_json(self, user, url, payload):
        self.client.force_login(user)
        return self.client.post(url, json.dumps(payload), content_type='application/json')

    def otk_submit(self, box, **payload):
        res = self.post_json(self.admin, reverse('control:api_submit'), dict(box_id=box.id, **payload))
        self.assertEqual(res.status_code, 200, res.content)
        return res.json()

    def initial(self, box=None):
        return self.otk_submit(box or self.box, mode='INITIAL', total_qty=50, second_sort_qty=3, repair_qty=7,
                               repair_details=[{'item_number': 1, 'operation_names': ['Yoqa'], 'workers': ['Malika (W-1)']}])

    def repair_return(self, defect=0, re_repair=0):
        return self.otk_submit(self.box, mode='REPAIR_RETURN', defect_qty=defect, re_repair_qty=re_repair)

    def scan(self, code):
        """Qog'ozni sanoqchi uradi (taxlovchi tizimda hech narsa urmaydi, 2026-11-14) va darhol yuboradi."""
        data = self.post_json(self.counter, reverse('packing:api_counter_paper'), {'code': code, 'worker_id': self.packer.id}).json()
        if data.get('status') == 'OK':
            data['scan'] = data['line']
            self.post_json(self.counter, reverse('packing:api_counter_send'), {'worker_id': self.packer.id})
        return data

    def test_otk_tab_and_endpoints_removed_from_beta(self):
        self.client.force_login(self.admin)
        page = self.client.get(self.hub, {'tab': 'otk'})
        self.assertEqual(page.status_code, 200)
        self.assertEqual([key for key, _ in page.context['tabs']], ['sanoqchi', 'upakovka', 'zakazlar'])
        self.assertEqual(page.context['tab'], 'sanoqchi')
        self.assertNotContains(page, '?tab=otk')
        self.assertEqual(self.client.get('/beta/api/otk/lookup/').status_code, 404)
        self.assertEqual(self.client.post('/beta/api/otk/submit/').status_code, 404)
        self.assertEqual(self.client.get('/beta/tamir-cheki/1/').status_code, 404)

    def test_control_page_unchanged_but_beta_box_still_gets_receipt(self):
        res = self.post_json(self.otk, reverse('control:api_submit'),
                             {'box_id': self.box.id, 'mode': 'INITIAL', 'total_qty': 50, 'repair_qty': 2})
        self.assertNotIn('receipt_url', res.json())
        self.assertEqual(RepairReceipt.objects.get(box=self.box).quantity, 2)
        self.assertNotContains(self.client.get(reverse('control:home')), 'receipt_url')

    def test_otk_tablet_reads_tamir_receipt_with_scanner_plus_error(self):
        # Planshet /control/ sahifasi: skaner ":" va "-" o'rniga "+" yuborsa, sahifa "+" ni "-" ga aylantiradi
        self.post_json(self.otk, reverse('control:api_submit'),
                       {'box_id': self.box.id, 'mode': 'INITIAL', 'total_qty': 50, 'repair_qty': 2})
        code = self.box.box_code
        for scanned in (f"TAMIR1:{code}", f"tamir1:{code}", f"TAMIR1+{code.replace('-', '+')}", f"TAMIR1-{code}",
                        f"TAMIR:{code}", code):
            res = self.client.get(reverse('control:api_lookup'), {'code': scanned})
            self.assertEqual((res.status_code, res.json()['box']['mode']), (200, 'REPAIR_RETURN'), scanned)
        from production.packing_services import parse_packing_code
        self.assertEqual(parse_packing_code(f"TAMIR2-{code}"), (PackingScan.Source.TAMIR, code, 2))
        self.assertEqual(parse_packing_code(f"TAMIR2+{code.replace('-', '+')}"), (PackingScan.Source.TAMIR, code, 2))

    def test_each_paper_gets_only_its_own_portion(self):
        # Egasi misoli: 40 ta 1-sort, 7 ta ta'mir; ta'mirdan 4 tasi 1-sort, 3 tasi qayta ta'mirga — TAMIR2 cheki chiqadi
        self.initial()
        self.repair_return(re_repair=3)
        second = RepairReceipt.objects.get(box=self.box, cycle=2)
        self.assertEqual((second.quantity, second.qr_text), (3, f"TAMIR2:{self.box.box_code}"))
        first = RepairReceipt.objects.get(box=self.box, cycle=1)
        self.assertEqual((first.first_sort_qty, first.is_open), (4, False))
        identified = self.post_json(self.counter, reverse('packing:api_counter_packer'), {'code': 'WORKER:W-900'}).json()
        self.assertEqual(identified['worker']['id'], self.packer.id)

        self.assertEqual(self.scan(f"TAMIR1:{self.box.box_code}")['scan']['quantity'], 4)   # chekda 7, bazada 4
        self.assertEqual(self.scan(f"CONTROL:{self.box.box_code}")['scan']['quantity'], 40)
        self.assertEqual(self.scan(f"CONTROL+{self.box.box_code}")['status'], 'NOTHING')   # qayta urish hech narsa qo'shmaydi
        self.assertEqual(self.scan(f"TAMIR:{self.box.box_code}")['status'], 'NOTHING')     # eski kod = TAMIR1
        self.assertEqual(self.scan(f"TAMIR2:{self.box.box_code}")['status'], 'NOTHING')    # hali ta'mirdan qaytmagan
        self.assertEqual(self.scan(f"TAMIR3:{self.box.box_code}")['status'], 'NOT_FOUND')

        self.repair_return(re_repair=0)   # 2-chekdagi 3 tasi tuzaldi
        self.assertEqual(self.scan(f"TAMIR2:{self.box.box_code}")['scan']['quantity'], 3)
        self.client.force_login(self.admin)
        self.assertEqual(self.client.get(self.hub, {'tab': 'upakovka'}).context['waiting_total'], 47)
        self.assertEqual(RepairReceipt.objects.filter(box=self.box).count(), 2)

    def test_typed_box_code_counts_as_control_sticker(self):
        # Taxlovchi quti kodini qo'lda yozadi (stiker ustidagi yozuv) — CONTROL stikeri bilan bir xil
        self.initial()
        self.assertEqual(self.scan(self.box.box_code.lower())['scan']['quantity'], 40)
        self.assertEqual(self.scan(f"CONTROL:{self.box.box_code}")['status'], 'NOTHING')
        self.assertEqual(self.scan(f"BOX:{self.box.box_code}")['status'], 'NOTHING')
        self.assertEqual(self.scan('TK-12345678')['status'], 'BAD_CODE')
        self.assertEqual(self.scan('ZZ-404')['status'], 'NOT_FOUND')
        self.client.force_login(self.counter)
        listed = self.client.get(self.hub, {'tab': 'sanoqchi', 'cancel': self.box.box_code}).context['cancel_scans']
        self.assertEqual(len(listed), 1)

    def test_scan_errors(self):
        self.initial()
        no_worker = self.post_json(self.counter, reverse('packing:api_counter_paper'), {'code': f"CONTROL:{self.box.box_code}"})
        self.assertEqual(no_worker.json()['status'], 'NO_WORKER')
        self.assertEqual(self.scan('TICKET:TK-1')['status'], 'BAD_CODE')
        self.order.packing_beta = False
        self.order.save(update_fields=['packing_beta'])
        self.assertEqual(self.scan(f"CONTROL:{self.box.box_code}")['status'], 'NOT_BETA')

    def test_counter_counts_second_sort_and_cancels_scans(self):
        self.initial()                              # 3 ta 2-sort
        self.repair_return(defect=1, re_repair=0)   # ta'mirdan 1 ta brak (2-sort)
        admin_key = f"u-{self.admin.id}"
        self.client.force_login(self.counter)
        page = self.client.get(self.hub, {'tab': 'sanoqchi'})
        self.assertEqual([(p['key'], p['patoks_label'], p['qty']) for p in page.context['otk_people']],
                         [(admin_key, 'K1', 4)])
        self.assertEqual(self.client.get(self.hub, {'tab': 'sanoqchi', 'branch': 'hq', 'otk': admin_key}).context['cards'][0]['total'], 4)

        res = self.client.post(reverse('packing:counter_accept'), {      # zakaz × model × razmer qatori, son OTK'dan
            'branch': 'hq', 'otk': admin_key, 'order_id': self.order.id, 'article_id': self.article.id, 'size': 'M'})
        self.assertRedirects(res, f"{self.hub}?tab=sanoqchi&branch=hq&otk={admin_key}", fetch_redirect_response=False)
        basket = SecondSortBatch.objects.get(counter=self.counter)
        self.assertEqual(basket.status, SecondSortBatch.Status.BASKET)
        self.assertRegex(basket.code, r'^SV-\d{6}$')
        after_take = self.client.get(self.hub, {'tab': 'sanoqchi', 'branch': 'hq'})
        self.assertEqual(after_take.context['otk_people'], [])
        self.assertEqual(after_take.context['selected_branch_qty'], 0)

        self.client.post(reverse('packing:counter_send'))
        basket.refresh_from_db()
        self.assertEqual(basket.status, SecondSortBatch.Status.SENT)
        self.client.force_login(self.packing)
        page = self.client.get(self.hub, {'tab': 'upakovka'})
        self.assertEqual((page.context['second_sort_total'], page.context['waiting_baskets_total']), (0, 4))  # master kutmoqda
        self.client.post(reverse('packing:master_accept'), {'basket_id': basket.id})       # upakovkachi qabul qila olmaydi
        basket.refresh_from_db()
        self.assertEqual(basket.status, SecondSortBatch.Status.SENT)
        self.client.force_login(self.master)
        self.client.post(reverse('packing:master_accept'), {'basket_id': basket.id})
        basket.refresh_from_db()
        self.assertEqual((basket.status, basket.accepted_by), (SecondSortBatch.Status.ACCEPTED, self.master))
        self.assertEqual(self.client.get(self.hub, {'tab': 'upakovka'}).context['second_sort_total'], 4)

        # xato urilgan taxlovchi skani sanoqchida bekor qilinadi va qog'oz qayta urilishi mumkin
        self.scan(f"CONTROL:{self.box.box_code}")
        scan = PackingScan.objects.get(source='CONTROL')
        code = f"CONTROL:{self.box.box_code}"
        self.client.force_login(self.counter)
        listed = self.client.get(self.hub, {'tab': 'sanoqchi', 'cancel': code}).context['cancel_scans']
        self.assertEqual([s.id for s in listed], [scan.id])
        self.client.post(reverse('packing:counter_cancel'), {'scan_id': scan.id, 'code': code})
        scan.refresh_from_db()
        self.assertTrue(scan.is_cancelled)
        self.assertEqual(self.scan(code)['scan']['quantity'], 40)

    def test_tabs_follow_roles(self):
        self.client.force_login(self.packing)
        page = self.client.get(self.hub, {'tab': 'otk'})
        self.assertEqual([key for key, _ in page.context['tabs']], ['upakovka'])   # eski taxlovchi tabi yo'q
        self.assertEqual(page.context['tab'], 'upakovka')
        self.assertFalse(page.context['can_accept'])
        self.client.force_login(self.master)
        master_page = self.client.get(self.hub)
        self.assertEqual(([key for key, _ in master_page.context['tabs']], master_page.context['can_accept']), (['upakovka'], True))
        self.client.force_login(self.packing)
        self.assertRedirects(self.client.get(reverse('production:order_list')), self.hub, fetch_redirect_response=False)

        self.client.force_login(self.counter)
        self.assertEqual([key for key, _ in self.client.get(self.hub).context['tabs']], ['sanoqchi'])
        self.assertEqual(self.post_json(self.packing, reverse('packing:api_counter_paper'), {'code': 'CONTROL:X'}).status_code, 403)
        self.client.force_login(self.counter)
        self.client.post(reverse('packing:beta_toggle'), {'order_id': self.order.id})
        self.order.refresh_from_db()
        self.assertTrue(self.order.packing_beta)   # sanoqchi o'zgartira olmaydi

        self.client.force_login(self.admin)
        tabs = [key for key, _ in self.client.get(self.hub).context['tabs']]
        self.assertEqual(tabs, ['sanoqchi', 'upakovka', 'zakazlar'])
        self.client.post(reverse('packing:beta_toggle'), {'order_id': self.order.id})
        self.order.refresh_from_db()
        self.assertFalse(self.order.packing_beta)

    def test_all_tabs_render_for_superadmin(self):
        self.initial()
        self.repair_return(defect=1)
        self.scan(f"CONTROL:{self.box.box_code}")
        self.client.force_login(self.admin)
        for params in ({'tab': 'otk'}, {'tab': 'upakovka'}, {'tab': 'zakazlar', 'q': 'ORD-PK'},
                       {'tab': 'sanoqchi', 'branch': 'hq', 'otk': f"u-{self.admin.id}", 'cancel': f"CONTROL:{self.box.box_code}"},
                       {'tab': 'sanoqchi', 'branch': 'uychi'},
                       {'tab': 'sanoqchi', 'cancel': 'TICKET:1'}):
            self.assertEqual(self.client.get(self.hub, params).status_code, 200, params)
        self.assertContains(self.client.get(self.hub, {'tab': 'zakazlar', 'q': 'ORD-PK'}), 'ORD-PK')

    def test_login_redirects_to_beta_page(self):
        for user in (self.packing, self.counter, self.master):
            self.client.logout()
            res = self.client.post(reverse('root_login'), {'username': user.username, 'password': 'x'})
            self.assertRedirects(res, self.hub, fetch_redirect_response=False)

    def test_counter_basket_remove_and_box_breakdown(self):
        self.initial()
        admin_key = f"u-{self.admin.id}"
        self.client.force_login(self.counter)
        person_page = self.client.get(self.hub, {'tab': 'sanoqchi', 'branch': 'hq', 'otk': admin_key})
        card = person_page.context['cards'][0]
        self.assertEqual(card['box_count'], 1)
        self.assertEqual(card['boxes'][0]['box_code'], self.box.box_code)
        self.assertEqual(card['boxes'][0]['patok_code'], 'K1')
        self.assertEqual(card['boxes'][0]['qty'], 3)

        self.client.post(reverse('packing:counter_accept'), {
            'branch': 'hq', 'otk': admin_key, 'order_id': self.order.id, 'article_id': self.article.id, 'size': 'M',
        })
        self.assertEqual(self.client.get(self.hub, {'tab': 'sanoqchi'}).context['basket_total'], 3)

        res = self.client.post(reverse('packing:counter_remove'), {
            'order_id': self.order.id, 'article_id': self.article.id, 'size': 'M', 'branch': 'hq', 'otk': admin_key,
        })
        self.assertRedirects(res, f"{self.hub}?tab=sanoqchi&branch=hq&otk={admin_key}", fetch_redirect_response=False)
        after = self.client.get(self.hub, {'tab': 'sanoqchi', 'branch': 'hq'})
        self.assertEqual(after.context['basket_total'], 0)
        self.assertEqual([(p['key'], p['patoks_label'], p['qty']) for p in after.context['otk_people']],
                         [(admin_key, 'K1', 3)])

    def test_second_sort_grouped_by_filial_and_otk_people(self):
        # Koson K3 (patokk3) planshetida Aziz (5 ta) va Vali (2 ta), Uychi U2 (patoku2) planshetida Dilnoza (4 ta)
        patokk3 = User.objects.create_user(username='patokk3', password='x', role=User.Role.CONTROL, branch=User.Branch.HQ)
        patoku2 = User.objects.create_user(username='patoku2', password='x', role=User.Role.CONTROL, branch=User.Branch.UYCHI)
        aziz = Worker.objects.create(worker_id='W-910', first_name='Aziz', last_name='Karimov')
        vali = Worker.objects.create(worker_id='W-912', first_name='Vali', last_name='Olimov')
        dilnoza = Worker.objects.create(worker_id='W-911', first_name='Dilnoza', last_name='Aliyeva')

        box_k3_a = Box.objects.create(order=self.order, article=self.article, box_number=10, quantity=50,
                                      razmer='M', assigned_screen=3)
        box_k3_v = Box.objects.create(order=self.order, article=self.article, box_number=11, quantity=50,
                                      razmer='L', assigned_screen=3)
        box_u2_d = Box.objects.create(order=self.order, article=self.article, box_number=12, quantity=50,
                                      razmer='XL', assigned_screen=15)

        # Aziz K3 da birkasini urib 5 ta 2-sort qiladi
        self.post_json(patokk3, reverse('control:api_identify_operator'), {'code': f'WORKER:{aziz.worker_id}'})
        self.post_json(patokk3, reverse('control:api_submit'),
                       {'box_id': box_k3_a.id, 'mode': 'INITIAL', 'total_qty': 50, 'second_sort_qty': 5})

        # Vali ham K3 da birkasini urib 2 ta 2-sort qiladi
        self.post_json(patokk3, reverse('control:api_identify_operator'), {'code': f'WORKER:{vali.worker_id}'})
        self.post_json(patokk3, reverse('control:api_submit'),
                       {'box_id': box_k3_v.id, 'mode': 'INITIAL', 'total_qty': 50, 'second_sort_qty': 2})

        # Dilnoza Uychi U2 da birkasini urib 4 ta 2-sort qiladi
        self.post_json(patoku2, reverse('control:api_identify_operator'), {'code': f'WORKER:{dilnoza.worker_id}'})
        self.post_json(patoku2, reverse('control:api_submit'),
                       {'box_id': box_u2_d.id, 'mode': 'INITIAL', 'total_qty': 50, 'second_sort_qty': 4})

        self.client.force_login(self.counter)

        # 1. Koson tanlanganda faqat Koson OTK patogida ishlagan odamlar (Aziz va Vali) chiqadi
        koson_page = self.client.get(self.hub, {'tab': 'sanoqchi', 'branch': 'hq'})
        self.assertEqual(koson_page.context['selected_branch'], 'hq')
        self.assertEqual(koson_page.context['selected_branch_qty'], 7)
        self.assertEqual(
            [(p['name'], p['patoks_label'], p['qty']) for p in koson_page.context['otk_people']],
            [('Aziz Karimov', 'K3', 5), ('Vali Olimov', 'K3', 2)],
        )
        self.assertNotContains(koson_page, 'Dilnoza Aliyeva')

        # 2. Uychi tanlanganda faqat Uychi OTK patogida ishlagan Dilnoza chiqadi
        uychi_page = self.client.get(self.hub, {'tab': 'sanoqchi', 'branch': 'uychi'})
        self.assertEqual(uychi_page.context['selected_branch'], 'uychi')
        self.assertEqual(uychi_page.context['selected_branch_qty'], 4)
        self.assertEqual(
            [(p['name'], p['patoks_label'], p['qty']) for p in uychi_page.context['otk_people']],
            [('Dilnoza Aliyeva', 'U2', 4)],
        )
        self.assertNotContains(uychi_page, 'Aziz Karimov')

        # 3. Aziz tanlanib uning 5 tasi savatga olinsa, Aziz yo'qoladi, Kosonda Vali (2 ta) va Uychida Dilnoza (4 ta) qoladi
        aziz_key = koson_page.context['otk_people'][0]['key']
        vali_key = koson_page.context['otk_people'][1]['key']
        self.client.post(reverse('packing:counter_accept'), {'branch': 'hq', 'otk': aziz_key, 'all': '1'})
        after_aziz = self.client.get(self.hub, {'tab': 'sanoqchi', 'branch': 'hq'})
        self.assertEqual(after_aziz.context['selected_branch_qty'], 2)
        self.assertEqual([(p['name'], p['qty']) for p in after_aziz.context['otk_people']], [('Vali Olimov', 2)])

        # 4. Valining ham 2 tasini olsa, Koson bo'limi 0 bo'ladi
        self.client.post(reverse('packing:counter_accept'), {'branch': 'hq', 'otk': vali_key, 'all': '1'})
        after_all_koson = self.client.get(self.hub, {'tab': 'sanoqchi', 'branch': 'hq'})
        self.assertEqual(after_all_koson.context['selected_branch_qty'], 0)
        self.assertEqual(after_all_koson.context['otk_people'], [])
        self.assertEqual(after_all_koson.context['basket_total'], 7)
        # Uychidagi 4 ta o'z joyida turadi
        self.assertEqual(self.client.get(self.hub, {'tab': 'sanoqchi', 'branch': 'uychi'}).context['selected_branch_qty'], 4)

    def test_zakazlar_filter_modes(self):
        Order.objects.create(order_number='ORD-NONBETA', article=self.article, packing_beta=False)
        self.client.force_login(self.admin)
        beta_page = self.client.get(self.hub, {'tab': 'zakazlar', 'filter': 'beta'})
        self.assertEqual([o.order_number for o in beta_page.context['orders']], ['ORD-PK'])
        off_page = self.client.get(self.hub, {'tab': 'zakazlar', 'filter': 'off'})
        self.assertEqual([o.order_number for o in off_page.context['orders']], ['ORD-NONBETA'])

    def test_upakovka_ignores_non_beta_second_sort(self):
        non_beta = Order.objects.create(order_number='ORD-OLD', article=self.article, packing_beta=False)
        old_box = Box.objects.create(order=non_beta, article=self.article, box_number=1, quantity=20, razmer='L')
        sent = SecondSortBatch.objects.create(counter=self.counter, status=SecondSortBatch.Status.SENT)
        BoxQualityInspectionLog.objects.create(box=old_box, second_sort_qty=5, second_sort_batch=sent)
        self.client.force_login(self.packing)
        self.assertEqual(self.client.get(self.hub, {'tab': 'upakovka'}).context['second_sort_total'], 0)



    def test_master_returns_basket_counter_fixes_and_resends_and_search(self):
        self.initial()                                                       # 3 ta 2-sort, razmer M
        other = Box.objects.create(order=self.order, article=self.article, box_number=2, quantity=10, razmer='L',
                                   assigned_screen=1)
        self.otk_submit(other, mode='INITIAL', total_qty=10, second_sort_qty=2)
        admin_key = f"u-{self.admin.id}"
        self.client.force_login(self.counter)
        self.client.post(reverse('packing:counter_accept'), {'branch': 'hq', 'otk': admin_key, 'all': '1'})   # hammasini savatga
        basket = SecondSortBatch.objects.get()
        self.assertEqual(self.client.get(self.hub, {'tab': 'sanoqchi'}).context['basket_total'], 5)
        self.client.post(reverse('packing:counter_send'))

        self.client.force_login(self.master)
        self.client.post(reverse('packing:master_return'), {'basket_id': basket.id, 'reason': ''})   # sababsiz bo'lmaydi
        basket.refresh_from_db()
        self.assertEqual(basket.status, SecondSortBatch.Status.SENT)
        self.client.post(reverse('packing:master_return'), {'basket_id': basket.id, 'reason': "L razmerdan 1 ta kam"})
        basket.refresh_from_db()
        self.assertEqual((basket.status, basket.return_reason), (SecondSortBatch.Status.RETURNED, "L razmerdan 1 ta kam"))

        self.client.force_login(self.counter)
        page = self.client.get(self.hub, {'tab': 'sanoqchi'})
        self.assertEqual([view['basket'].code for view in page.context['returned_baskets']], [basket.code])
        self.client.post(reverse('packing:counter_remove'), {'basket_id': basket.id, 'order_id': self.order.id,
                                                             'article_id': self.article.id, 'size': 'L'})
        self.assertEqual(self.client.get(self.hub, {'tab': 'sanoqchi', 'branch': 'hq'}).context['otk_people'][0]['qty'], 2)
        self.client.post(reverse('packing:counter_send'), {'basket_id': basket.id})       # tuzatib qayta jo'natish
        basket.refresh_from_db()
        self.assertEqual(basket.status, SecondSortBatch.Status.SENT)

        digits = basket.code[3:]
        for query in (basket.code, basket.code.lower(), digits):
            found = self.client.get(self.hub, {'tab': 'sanoqchi', 'sv': query}).context['search_basket']
            self.assertEqual((found['basket'], found['total']), (basket, 3), query)
        self.assertIsNone(self.client.get(self.hub, {'tab': 'sanoqchi', 'sv': 'SV-000000'}).context['search_basket'])

    def test_pages_render_with_migrated_basket_without_master(self):
        # 0047: avvalgi "jo'natilgan" savatlar qabul qilingan (ACCEPTED) bo'ldi, lekin qabul qilgan masteri yo'q —
        # serverda "Oxirgi savatlar" va qidiruv shu sabab 500 bergan (2026-11-16)
        self.initial()
        basket = SecondSortBatch.objects.create(counter=self.counter, status=SecondSortBatch.Status.ACCEPTED,
                                                sent_at=timezone.now(), accepted_at=timezone.now())
        BoxQualityInspectionLog.objects.filter(box=self.box).update(second_sort_batch=basket)
        for user in (self.admin, self.master, self.packing):
            self.client.force_login(user)
            self.assertEqual(self.client.get(self.hub, {'tab': 'upakovka'}).status_code, 200, user.role)
            self.assertEqual(self.client.get(self.hub, {'tab': 'upakovka', 'sv': basket.code}).status_code, 200, user.role)
        self.client.force_login(self.counter)
        self.assertEqual(self.client.get(self.hub, {'tab': 'sanoqchi', 'sv': basket.code}).status_code, 200)
