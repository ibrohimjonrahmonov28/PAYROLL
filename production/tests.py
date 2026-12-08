from decimal import Decimal
from django.test import TestCase
from django.utils import timezone
from .models import (
    Article, Operation, ArticleOperation, Order, OrderItem, Box, Ticket,
    Customer, ProductModel, OrderItemSize, CuttingBatch, CuttingBatchItem,
    OperationGroup, OperationGroupItem, ControlSetting, DailyPatokProgress
)
from .services import allocate_ticket_quantities, generate_box_tickets
from accounts.models import User, Worker


class AllocationAlgorithmTest(TestCase):
    def test_srs_exact_allocation_100_units_3_splits(self):
        # 100 units split into 3: 100 // 3 = 33, remainder 1 -> [34, 33, 33]
        allocations = allocate_ticket_quantities(100, 3)
        self.assertEqual(allocations, [34, 33, 33])
        self.assertEqual(sum(allocations), 100)

    def test_srs_exact_allocation_1000_units_7_splits(self):
        # 1000 // 7 = 142, remainder 6 -> 6 splits of 143 and 1 split of 142
        allocations = allocate_ticket_quantities(1000, 7)
        self.assertEqual(len(allocations), 7)
        self.assertEqual(sum(allocations), 1000)
        self.assertEqual(allocations, [143, 143, 143, 143, 143, 143, 142])

    def test_srs_single_split(self):
        allocations = allocate_ticket_quantities(50, 1)
        self.assertEqual(allocations, [50])
        self.assertEqual(sum(allocations), 50)

    def test_no_fractional_garments(self):
        # Tests various quantities and splits
        for q in [1, 5, 17, 53, 100, 250, 1000]:
            for n in [1, 2, 3, 4, 5, 8, 10]:
                res = allocate_ticket_quantities(q, n)
                self.assertEqual(sum(res), q, f"Failed for Q={q}, N={n}")
                self.assertTrue(all(isinstance(x, int) for x in res))


class BoxTicketGenerationTest(TestCase):
    def setUp(self):
        self.article = Article.objects.create(code="ART-TDD", name="Test T-Shirt")
        self.op1 = Operation.objects.create(code="OP-01", name="Yoqa tikish")
        self.op2 = Operation.objects.create(code="OP-02", name="Yeng ulash")

        self.art_op1 = ArticleOperation.objects.create(
            article=self.article,
            operation=self.op1,
            price_per_unit=Decimal("500.00"),
            sequence=1
        )
        self.art_op2 = ArticleOperation.objects.create(
            article=self.article,
            operation=self.op2,
            price_per_unit=Decimal("800.00"),
            sequence=2
        )

        self.order = Order.objects.create(
            order_number="ORD-TEST-01",
            article=self.article,
            total_quantity=100
        )
        self.box = Box.objects.create(
            order=self.order,
            box_number=1,
            quantity=100
        )

    def test_generate_tickets_with_splits(self):
        # Split OP-01 into 2 splits (50 + 50)
        # Split OP-02 into 3 splits (34 + 33 + 33)
        splits = {
            self.art_op1.id: 2,
            self.art_op2.id: 3,
        }
        tickets = generate_box_tickets(self.box, splits)
        self.assertEqual(len(tickets), 5) # 2 + 3 = 5 tickets

        op1_tickets = [t for t in tickets if t.article_operation == self.art_op1]
        self.assertEqual([t.quantity for t in op1_tickets], [50, 50])
        self.assertEqual(op1_tickets[0].total_amount, Decimal("25000.00")) # 50 * 500

        op2_tickets = [t for t in tickets if t.article_operation == self.art_op2]
        self.assertEqual([t.quantity for t in op2_tickets], [34, 33, 33])
        self.assertEqual(sum(t.quantity for t in op2_tickets), 100)
        
        # QR code is generated dynamically in memory
        self.assertTrue(bool(tickets[0].qr_code_data_uri))
        self.assertTrue(tickets[0].qr_code_data_uri.startswith("data:image/png;base64,"))
        self.assertTrue(tickets[0].ticket_code.startswith("TK-ORD-TEST-01-1-"))

    def test_create_box_when_gaps_exist(self):
        from production.services import create_box_with_tickets
        # Box 1 already exists. Create box 2 and box 3.
        boxes = create_box_with_tickets(order=self.order, article=self.article, quantity=50, count=2)
        self.assertEqual([b.box_number for b in boxes], [2, 3])
        # Delete box 1 and box 2. Only box 3 remains (count = 1).
        self.box.delete()
        boxes[0].delete()
        self.assertEqual(self.order.boxes.count(), 1)
        self.assertEqual(self.order.boxes.first().box_number, 3)
        # Creating a new box should get box_number 4, NOT box_number 2 (which count+1 would give)
        new_boxes = create_box_with_tickets(order=self.order, article=self.article, quantity=50, count=1)
        self.assertEqual(new_boxes[0].box_number, 4)


import json
from django.urls import reverse
from accounts.models import User


class OrdersAdminAccessTest(TestCase):
    def setUp(self):
        self.article = Article.objects.create(code="ART-TEST-ADMIN", name="Test Model")
        self.order_admin = User.objects.create_user(
            username='test_order_admin',
            password='test_password123',
            role=User.Role.ADMIN,
            is_staff=False,
            is_superuser=False
        )
        self.client.login(username='test_order_admin', password='test_password123')

    def test_orders_admin_can_access_orders_html(self):
        response = self.client.get(reverse('production:order_list'))
        self.assertEqual(response.status_code, 200)

    def test_orders_admin_can_access_orders_json_api(self):
        response = self.client.get(reverse('production:order_list'), HTTP_ACCEPT='application/json')
        self.assertEqual(response.status_code, 200)
        data = response.json()
        self.assertEqual(data['status'], 'SUCCESS')
        self.assertIn('orders', data)

    def test_orders_admin_can_create_order_via_json_api(self):
        payload = {
            'order_number': 'ORD-API-TEST-999',
            'article_id': self.article.id,
            'total_quantity': 500,
            'client_name': 'Test Client'
        }
        response = self.client.post(
            reverse('production:order_list'),
            data=json.dumps(payload),
            content_type='application/json'
        )
        self.assertEqual(response.status_code, 201)
        data = response.json()
        self.assertEqual(data['status'], 'SUCCESS')
        self.assertTrue(Order.objects.filter(order_number='ORD-API-TEST-999').exists())

    def test_orders_admin_cannot_access_terminal(self):
        # Browser request should be redirected to /orders/
        response = self.client.get(reverse('production:terminal_home'))
        self.assertRedirects(response, reverse('production:order_list'))

        # API / AJAX request to terminal should return 403 Forbidden
        response_api = self.client.get(reverse('production:terminal_home'), HTTP_ACCEPT='application/json')
        self.assertEqual(response_api.status_code, 403)
        self.assertEqual(response_api.json()['status'], 'FORBIDDEN')

    def test_orders_admin_cannot_access_superadmin(self):
        response = self.client.get('/superadmin/')
        self.assertRedirects(response, reverse('production:order_list'))

    def test_orders_admin_cannot_access_screens(self):
        response = self.client.get('/screens/monitor/')
        self.assertRedirects(response, reverse('production:order_list'))


class OrderPrintSeparationTest(TestCase):
    def setUp(self):
        self.admin = User.objects.create_superuser(
            username='super_admin',
            password='super_password123',
            role=User.Role.SUPER_ADMIN
        )
        self.client.login(username='super_admin', password='super_password123')

        self.art1 = Article.objects.create(code="ART-01", name="Model Bir")
        self.art2 = Article.objects.create(code="ART-02", name="Model Ikki")

        self.op1 = Operation.objects.create(code="OP-A", name="Tikish A")
        self.op2 = Operation.objects.create(code="OP-B", name="Tikish B")

        self.ao1 = ArticleOperation.objects.create(article=self.art1, operation=self.op1, price_per_unit=Decimal("500"), sequence=1)
        self.ao2 = ArticleOperation.objects.create(article=self.art2, operation=self.op2, price_per_unit=Decimal("600"), sequence=1)

        self.order = Order.objects.create(order_number="ORD-SEP-01", total_quantity=200)

        # Create 1 box for art1 and 1 box for art2
        self.box1 = Box.objects.create(order=self.order, article=self.art1, box_number=1, quantity=100)
        self.box2 = Box.objects.create(order=self.order, article=self.art2, box_number=2, quantity=100)

        generate_box_tickets(self.box1, {self.ao1.id: 1})
        generate_box_tickets(self.box2, {self.ao2.id: 1})

    def test_print_all_stickers_view_unfiltered(self):
        url = reverse('production:order_print_all_stickers', args=[self.order.id])
        res = self.client.get(url)
        self.assertEqual(res.status_code, 200)
        self.assertIn('articles_grouped_list', res.context)
        # Should have 2 article groups
        self.assertEqual(len(res.context['articles_grouped_list']), 2)
        # Total tickets = 2
        self.assertEqual(len(res.context['tickets']), 2)

    def test_print_all_stickers_filtered_by_article(self):
        url = reverse('production:order_print_all_stickers', args=[self.order.id])
        res = self.client.get(url, {'article_id': self.art1.id})
        self.assertEqual(res.status_code, 200)
        self.assertEqual(len(res.context['articles_grouped_list']), 1)
        self.assertEqual(res.context['articles_grouped_list'][0]['article_code'], "ART-01")
        self.assertEqual(len(res.context['tickets']), 1)
        self.assertEqual(res.context['tickets'][0].box.box_number, 1)

    def test_download_all_stickers_pdf_filtered(self):
        url = reverse('production:order_download_all_stickers_pdf', args=[self.order.id])
        res = self.client.get(url, {'article_id': self.art1.id})
        self.assertEqual(res.status_code, 200)
        self.assertEqual(res['Content-Type'], 'application/pdf')
        self.assertIn('ART-01_BARCHA_QUTILAR', res['Content-Disposition'])

    def test_single_box_print_title_and_pdf_filename(self):
        # 1. Print page should have title containing Artikul and Box Number
        url_print = reverse('production:box_print_stickers', args=[self.box1.id])
        res_print = self.client.get(url_print)
        self.assertContains(res_print, "<title>ART-01_QUTI_1</title>")


        # 2. PDF download filename should begin with Artikul and Box number
        url_pdf = reverse('production:box_download_stickers_pdf', args=[self.box1.id])
        res_pdf = self.client.get(url_pdf)
        self.assertEqual(res_pdf.status_code, 200)
        self.assertEqual(res_pdf['Content-Type'], 'application/pdf')
        self.assertIn(f'ART-01_QUTI_1_{self.box1.box_code}_ORD-SEP-01.pdf', res_pdf['Content-Disposition'])

    def test_multiple_tickets_all_rendered_individually_with_control_sticker(self):
        # Qo'shimcha 3 ta operatsiya qo'shamiz
        op2 = Operation.objects.create(code="OP_TEST_2", name="Yoqa tikish")
        op3 = Operation.objects.create(code="OP_TEST_3", name="Yeng tikish")
        ao2 = ArticleOperation.objects.create(article=self.art1, operation=op2, price_per_unit=100, sequence=2)
        ao3 = ArticleOperation.objects.create(article=self.art1, operation=op3, price_per_unit=100, sequence=3)

        generate_box_tickets(self.box1, {ao2.id: 1, ao3.id: 1})
        self.assertEqual(self.box1.tickets.count(), 3)

        url = reverse('production:order_print_all_stickers', args=[self.order.id]) + f"?article_id={self.art1.id}"
        res = self.client.get(url)
        self.assertEqual(res.status_code, 200)

        content = res.content.decode('utf-8')
        # Barcha 3 ta operatsiya chiqishi kerak
        self.assertIn("Tikish A", content)
        self.assertIn("Yoqa tikish", content)
        self.assertIn("Yeng tikish", content)
        # CONTROL stikeri ham chiqishi kerak
        self.assertIn("CONTROL STIKER", content)

        # 3 ta bilet + 1 ta CONTROL stikeri = jami 4 ta sticker-card bo'lishi shart!
        self.assertEqual(content.count('class="sticker-card'), 4)


class BoxRazmerFeatureTest(TestCase):
    def setUp(self):
        from accounts.models import User
        self.user = User.objects.create_superuser(username="admin_test", password="password123")
        self.client.force_login(self.user)

        self.article = Article.objects.create(code="ART-RZ", name="Razmerli Polo")
        self.op = Operation.objects.create(code="OP-RZ", name="Asosiy tikish")
        self.ao = ArticleOperation.objects.create(
            article=self.article,
            operation=self.op,
            price_per_unit=Decimal("1200.00"),
            sequence=1
        )
        self.order = Order.objects.create(
            order_number="ORD-RZ-01",
            article=self.article,
            total_quantity=500
        )

    def test_create_box_with_razmer_service(self):
        from production.services import create_box_with_tickets
        boxes = create_box_with_tickets(
            order=self.order,
            article=self.article,
            quantity=100,
            count=1,
            razmer="XL"
        )
        self.assertEqual(len(boxes), 1)
        box = boxes[0]
        self.assertEqual(box.razmer, "XL")
        self.assertEqual(box.tickets.count(), 1)
        ticket = box.tickets.first()
        self.assertEqual(ticket.box.razmer, "XL")

        # HTML print view contains RAZMER: XL
        url_print = reverse('production:box_print_stickers', args=[box.id])
        res_print = self.client.get(url_print)
        self.assertEqual(res_print.status_code, 200)
        self.assertContains(res_print, "RAZMER: XL")

        # PDF download generation
        url_pdf = reverse('production:box_download_stickers_pdf', args=[box.id])
        res_pdf = self.client.get(url_pdf)
        self.assertEqual(res_pdf.status_code, 200)
        self.assertEqual(res_pdf['Content-Type'], 'application/pdf')

    def test_order_detail_view_create_box_with_razmer(self):
        url = reverse('production:order_detail', args=[self.order.id])
        res = self.client.post(url, {
            'action': 'create_boxes',
            'article_id': self.article.id,
            'box_size': '150',
            'box_count': '2',
            'razmer': '42'
        })
        self.assertEqual(res.status_code, 302)
        created_boxes = self.order.boxes.filter(razmer="42")
        self.assertEqual(created_boxes.count(), 2)
        for b in created_boxes:
            self.assertEqual(b.quantity, 150)
            self.assertEqual(b.razmer, "42")

    def test_box_split_wizard_updates_razmer(self):
        from production.services import create_box_with_tickets
        boxes = create_box_with_tickets(
            order=self.order,
            article=self.article,
            quantity=100,
            count=1,
            razmer="M"
        )
        box = boxes[0]
        url = reverse('production:box_split_wizard', args=[box.id])
        res = self.client.post(url, {
            'razmer': 'L',
            f'split_{self.ao.id}': '2'
        })
        self.assertEqual(res.status_code, 302)
        box.refresh_from_db()
        self.assertEqual(box.razmer, "L")
        self.assertEqual(box.tickets.count(), 2)

    def test_stiker_code_alphanumeric_and_legacy_compatibility(self):
        from production.services import create_box_with_tickets
        # 1. Yangi biletlar 8 xonali unikal harf/raqam aralashgan stiker kodi oladi
        boxes = create_box_with_tickets(
            order=self.order,
            article=self.article,
            quantity=50,
            count=1,
            razmer="S"
        )
        box = boxes[0]
        ticket_new = box.tickets.first()
        self.assertIsNotNone(ticket_new.stiker_code)
        self.assertEqual(len(ticket_new.stiker_code), 8)
        self.assertTrue(ticket_new.stiker_code.isalnum())
        self.assertEqual(ticket_new.stiker_id, f"#{ticket_new.stiker_code}")

        # 2. Eskilari odatiy qoladi: stiker_code yo'q bo'lsa #id qaytadi
        ticket_old = Ticket.objects.create(
            box=box,
            article_operation=self.ao,
            quantity=25,
            price_per_unit=Decimal("1200.00")
        )
        Ticket.objects.filter(id=ticket_old.id).update(stiker_code=None)
        ticket_old.refresh_from_db()
        self.assertIsNone(ticket_old.stiker_code)
        self.assertEqual(ticket_old.stiker_id, f"#{ticket_old.id}")

        # 3. Terminalda 8 xonali stiker kodi orqali topish
        from accounts.models import Worker
        worker = Worker.objects.create(worker_id="W-STIKER-TEST", first_name="Nodira", last_name="Aliyeva")
        self.client.force_login(self.user)
        session = self.client.session
        session['terminal_worker_id'] = worker.id
        session.save()

        url_scan = reverse('production:terminal_scan_ticket')
        res_new = self.client.post(url_scan, {
            'code': ticket_new.stiker_code,
        })
        self.assertEqual(res_new.status_code, 200)
        data_new = res_new.json()
        self.assertEqual(data_new['status'], 'OK')
        self.assertEqual(data_new['scanned_ticket']['id'], ticket_new.id)

        # 4. Terminalda eski odatiy #id orqali topish
        res_old = self.client.post(url_scan, {
            'code': f"#{ticket_old.id}",
        })
        self.assertEqual(res_old.status_code, 200)
        data_old = res_old.json()
        self.assertEqual(data_old['status'], 'OK')
        self.assertEqual(data_old['scanned_ticket']['id'], ticket_old.id)


class CustomerAndProductModelTest(TestCase):
    def test_customer_creation_and_order_sync(self):
        from .models import Customer, Order, Article
        customer = Customer.objects.create(name="DC Monetka", code="DCM", phone_number="+998901234567")
        article = Article.objects.create(code="ART-CUST", name="Customer Article")
        order = Order.objects.create(
            order_number="ORD-CUST-01",
            customer=customer,
            article=article,
            total_quantity=50
        )
        self.assertEqual(order.client_name, "DC Monetka")
        self.assertEqual(order.customer.code, "DCM")

    def test_product_model_and_article_operations_sync(self):
        from .models import ProductModel, ProductModelOperation, Operation, Article
        pm = ProductModel.objects.create(code="PM-DRESS", name="Ko'ylakcha", daily_norm=800)
        op1 = Operation.objects.create(code="OP-D1", name="Yelka biriktirish")
        op2 = Operation.objects.create(code="OP-D2", name="Etak tikish")
        ProductModelOperation.objects.create(model=pm, operation=op1, price_per_unit=Decimal("1500.00"), sequence=1, difficulty=1.2)
        ProductModelOperation.objects.create(model=pm, operation=op2, price_per_unit=Decimal("2000.00"), sequence=2, difficulty=1.0)

        # Create article linked to product model
        art = Article.objects.create(code="ART-D-RED", name="Qizil Ko'ylak", model=pm)
        self.assertEqual(art.daily_norm, 800)
        self.assertEqual(art.article_operations.count(), 2)

        ao1 = art.article_operations.get(operation=op1)
        self.assertEqual(ao1.price_per_unit, Decimal("1500.00"))
        self.assertEqual(ao1.difficulty, 1.2)


class BoxPipelineStatisticsTest(TestCase):
    def setUp(self):
        from accounts.models import User, Worker
        from .models import Customer, ProductModel, Operation, Article, ArticleOperation, Order, Box, Ticket

        self.user = User.objects.create_superuser(username="stat_admin", password="password123", role=User.Role.SUPER_ADMIN)
        self.client.force_login(self.user)

        self.worker = Worker.objects.create(worker_id="W-STAT", first_name="Nargiza", last_name="Karimova")
        self.customer = Customer.objects.create(name="Terry Dreams", code="TD")
        self.model = ProductModel.objects.create(code="PM-STAT", name="Sport Kiyim", daily_norm=1000)
        self.op1 = Operation.objects.create(code="OP-S1", name="Bichish")
        self.op2 = Operation.objects.create(code="OP-S2", name="Tikish")

        self.article = Article.objects.create(code="ART-STAT-01", name="Ko'k Sport", model=self.model)
        self.ao1 = ArticleOperation.objects.create(article=self.article, operation=self.op1, price_per_unit=Decimal("1000"), sequence=1)
        self.ao2 = ArticleOperation.objects.create(article=self.article, operation=self.op2, price_per_unit=Decimal("2000"), sequence=2)

        self.order = Order.objects.create(order_number="ORD-STAT-99", customer=self.customer, article=self.article, total_quantity=100)
        self.box = Box.objects.create(order=self.order, article=self.article, box_number=1, quantity=50, razmer="XL")

        # Ticket 1: Scanned by worker
        self.t1 = Ticket.objects.create(
            box=self.box,
            article_operation=self.ao1,
            quantity=50,
            price_per_unit=Decimal("1000"),
            total_amount=Decimal("50000"),
            status=Ticket.Status.SCANNED,
            worker=self.worker,
            scanned_by=self.user,
            scanned_at=timezone.now(),
            screen_number=2
        )
        # Ticket 2: Pending
        self.t2 = Ticket.objects.create(
            box=self.box,
            article_operation=self.ao2,
            quantity=50,
            price_per_unit=Decimal("2000"),
            total_amount=Decimal("100000"),
            status=Ticket.Status.PENDING
        )

    def test_statistics_pipeline_view_renders_boxes_and_circles(self):
        url = reverse('production:statistics_pipeline')
        res = self.client.get(url)
        self.assertEqual(res.status_code, 200)
        self.assertContains(res, "Qutilar Vizual Statistikasi")
        self.assertContains(res, "ORD-STAT-99")
        self.assertContains(res, "Terry Dreams")
        self.assertContains(res, "XL")
        # Ticket 1 is scanned (blue)
        self.assertContains(res, self.t1.stiker_id)
        # Ticket 2 is pending (red)
        self.assertContains(res, self.t2.stiker_id)

    def test_statistics_search_by_sticker_id(self):
        url = reverse('production:statistics_pipeline') + f"?q={self.t1.stiker_code}"
        res = self.client.get(url)
        self.assertEqual(res.status_code, 200)
        self.assertContains(res, self.t1.stiker_id)

    def test_api_ticket_scan_detail(self):
        url = reverse('production:api_ticket_scan_detail', kwargs={'code_or_id': self.t1.stiker_code})
        res = self.client.get(url)
        self.assertEqual(res.status_code, 200)
        data = res.json()
        self.assertTrue(data['success'])
        self.assertEqual(data['worker_name'], "Nargiza Karimova")
        self.assertEqual(data['worker_id'], "W-STAT")
        self.assertEqual(data['status'], "SCANNED")
        self.assertEqual(data['screen_number'], 2)

    def test_statistics_filter_by_article_pastal_and_unscanned(self):
        # Create Article 2 with Pastal 202
        art2 = Article.objects.create(code="ART-STAT-02", name="Qizil Futbolka", model=self.model)
        ao2_1 = ArticleOperation.objects.create(article=art2, operation=self.op1, price_per_unit=Decimal("500"), sequence=1)

        # Box A for Art 2: Pastal 202, unscanned (0 scanned tickets)
        box_unscanned = Box.objects.create(
            order=self.order,
            article=art2,
            box_number=10,
            quantity=40,
            razmer="S",
            pastal_number="202"
        )
        Ticket.objects.create(
            box=box_unscanned,
            article_operation=ao2_1,
            quantity=40,
            price_per_unit=Decimal("500"),
            status=Ticket.Status.PENDING
        )

        # Box B for Art 2: Pastal 202, scanned (1 scanned ticket)
        box_scanned = Box.objects.create(
            order=self.order,
            article=art2,
            box_number=11,
            quantity=40,
            razmer="M",
            pastal_number="202"
        )
        Ticket.objects.create(
            box=box_scanned,
            article_operation=ao2_1,
            quantity=40,
            price_per_unit=Decimal("500"),
            status=Ticket.Status.SCANNED,
            worker=self.worker,
            scanned_by=self.user,
            scanned_at=timezone.now()
        )

        # 1. Filter by article_id and pastal (unscanned_only is NOT forced, shows all boxes of that article and pastal)
        url = reverse('production:statistics_pipeline') + f"?article_id={art2.id}&pastal=202"
        res = self.client.get(url)
        self.assertEqual(res.status_code, 200)
        self.assertContains(res, box_unscanned.box_code)
        self.assertContains(res, box_scanned.box_code) # Not filtered out because user didn't check unscanned!
        self.assertNotContains(res, self.box.box_code) # self.box is ART-STAT-01

        # 2. Filter with unscanned_only=1 explicitly checked
        url_unscanned = reverse('production:statistics_pipeline') + f"?article_id={art2.id}&pastal=202&unscanned_only=1"
        res_unscanned = self.client.get(url_unscanned)
        self.assertEqual(res_unscanned.status_code, 200)
        self.assertContains(res_unscanned, box_unscanned.box_code)
        self.assertNotContains(res_unscanned, box_scanned.box_code)

        # 3. Filter with status=UNSCANNED explicitly
        url_status_unscanned = reverse('production:statistics_pipeline') + "?status=UNSCANNED"
        res_status = self.client.get(url_status_unscanned)
        self.assertEqual(res_status.status_code, 200)
        self.assertContains(res_status, box_unscanned.box_code)
        self.assertNotContains(res_status, box_scanned.box_code)

        # 4. Filter by razmer="S"
        url_size_s = reverse('production:statistics_pipeline') + f"?article_id={art2.id}&razmer=S"
        res_s = self.client.get(url_size_s)
        self.assertEqual(res_s.status_code, 200)
        self.assertContains(res_s, box_unscanned.box_code)
        self.assertNotContains(res_s, box_scanned.box_code)

        # 5. Filter by razmer="M"
        url_size_m = reverse('production:statistics_pipeline') + f"?article_id={art2.id}&razmer=M"
        res_m = self.client.get(url_size_m)
        self.assertEqual(res_m.status_code, 200)
        self.assertContains(res_m, box_scanned.box_code)
        self.assertNotContains(res_m, box_unscanned.box_code)

        # 6. Check context variables
        self.assertIn('articles_list', res.context)
        self.assertIn('pastals_by_article_json', res.context)
        self.assertIn('available_sizes', res.context)
        self.assertIn('sizes_by_article_json', res.context)
        self.assertIn('unscanned_boxes_count', res.context)
        self.assertEqual(res.context['selected_pastal'], "202")
        self.assertEqual(res.context['selected_article_id'], str(art2.id))
        self.assertFalse(res.context['unscanned_only']) # Unscanned is False by default!
        self.assertTrue(res_unscanned.context['unscanned_only']) # Only True when explicitly requested!


class ManagerAndCuttingWorkflowTest(TestCase):
    def setUp(self):
        self.superadmin = User.objects.create_superuser(
            username="superadmin_test",
            password="password123",
            role=User.Role.SUPER_ADMIN
        )
        self.manager = User.objects.create_user(
            username="manager_user",
            password="password123",
            role=User.Role.MANAGER
        )
        self.cutter = User.objects.create_user(
            username="cutter_user",
            password="password123",
            role=User.Role.CUTTER
        )
        self.model = ProductModel.objects.create(
            name="Polo futbolka",
            daily_norm=1500
        )
        self.customer = Customer.objects.create(
            name="TEX STYLE LLC"
        )
        self.op = Operation.objects.create(code="OP-SEW", name="Tikish")

    def test_manager_order_create_with_sizes(self):
        # Eski /managers/ bo'limi endi superadmin uchun (menejer faqat Managerlar NEW ni ko'radi, 2026-11-11)
        self.client.login(username="superadmin_test", password="password123")
        url = reverse('manager_order_create')
        data = {
            'order_number': 'ORD-MGR-101',
            'client_name': 'TEX STYLE LLC',
            'customer_id': self.customer.id,
            'product_model_id': self.model.id,
            'article_code[]': ['ART-POLO-01'],
            'article_name[]': ['Polo Classic Navy'],
            'size_name_0[]': ['S', 'M', 'L'],
            'size_qty_0[]': ['100', '250', '150'],
        }
        res = self.client.post(url, data, follow=True)
        self.assertEqual(res.status_code, 200)

        order = Order.objects.get(order_number='ORD-MGR-101')
        self.assertEqual(order.total_quantity, 500)
        item = order.items.first()
        self.assertEqual(item.article.code, 'ART-POLO-01')
        self.assertEqual(item.article.model, self.model)
        self.assertEqual(item.sizes.count(), 3)
        s_s = item.sizes.get(size_name='S')
        s_m = item.sizes.get(size_name='M')
        s_l = item.sizes.get(size_name='L')
        self.assertEqual(s_s.planned_quantity, 100)
        self.assertEqual(s_m.planned_quantity, 250)
        self.assertEqual(s_l.planned_quantity, 150)
        self.assertEqual(item.total_planned_quantity, 500)
        self.assertEqual(item.total_cut_quantity, 0)
        self.assertEqual(item.overall_cut_percentage, 0.0)

        # Verify manager order detail page displays sizes and 0%
        detail_url = reverse('manager_order_detail', kwargs={'order_id': order.id})
        res_detail = self.client.get(detail_url)
        self.assertEqual(res_detail.status_code, 200)
        self.assertContains(res_detail, "ORD-MGR-101")
        self.assertContains(res_detail, "ART-POLO-01")
        self.assertContains(res_detail, "Polo futbolka")

    def test_manager_order_status_lifecycle_and_filtering(self):
        # Eski /managers/ bo'limi endi superadmin uchun (menejer faqat Managerlar NEW ni ko'radi, 2026-11-11)
        self.client.login(username="superadmin_test", password="password123")

        # 1. Create order with DRAFT status
        url_create = reverse('manager_order_create')
        data = {
            'order_number': 'ORD-STATUS-001',
            'client_name': 'TEX STYLE LLC',
            'customer_id': self.customer.id,
            'status': Order.Status.DRAFT,
            'article_code[]': ['ART-DRAFT-01'],
            'article_name[]': ['Draft Article'],
            'article_qty_0': '100',
        }
        res = self.client.post(url_create, data, follow=True)
        self.assertEqual(res.status_code, 200)

        order = Order.objects.get(order_number='ORD-STATUS-001')
        self.assertEqual(order.status, Order.Status.DRAFT)
        self.assertEqual(order.get_status_display(), 'Tayyorlanmoqda')

        # 2. Update status to IN_PROGRESS
        url_status = reverse('manager_order_update_status', kwargs={'order_id': order.id})
        res_update = self.client.post(url_status, {'status': Order.Status.IN_PROGRESS}, follow=True)
        self.assertEqual(res_update.status_code, 200)
        order.refresh_from_db()
        self.assertEqual(order.status, Order.Status.IN_PROGRESS)
        self.assertEqual(order.get_status_display(), 'Jarayonda')

        # 3. Update status to COMPLETED
        self.client.post(url_status, {'status': Order.Status.COMPLETED}, follow=True)
        order.refresh_from_db()
        self.assertEqual(order.status, Order.Status.COMPLETED)
        self.assertEqual(order.get_status_display(), 'Tugatildi')

        # 4. Update status to ARCHIVED
        self.client.post(url_status, {'status': Order.Status.ARCHIVED}, follow=True)
        order.refresh_from_db()
        self.assertEqual(order.status, Order.Status.ARCHIVED)
        self.assertEqual(order.get_status_display(), 'Arxivlandi')

        # 5. Check Dashboard filtering by status
        url_dash = reverse('manager_dashboard')
        res_dash_all = self.client.get(url_dash)
        self.assertContains(res_dash_all, 'ORD-STATUS-001')
        self.assertContains(res_dash_all, 'Arxivlandi')

        res_dash_archived = self.client.get(url_dash, {'status': 'ARCHIVED'})
        self.assertContains(res_dash_archived, 'ORD-STATUS-001')

        res_dash_in_progress = self.client.get(url_dash, {'status': 'IN_PROGRESS'})
        self.assertNotContains(res_dash_in_progress, 'ORD-STATUS-001')

        # 6. Delete order
        url_delete = reverse('manager_order_delete', kwargs={'order_id': order.id})
        res_delete = self.client.post(url_delete, follow=True)
        self.assertEqual(res_delete.status_code, 200)
        self.assertFalse(Order.objects.filter(id=order.id).exists())

    def test_cutting_add_batches_and_progress_tracking(self):
        # Setup order with S: 100, M: 200
        order = Order.objects.create(order_number="ORD-CUT-01", customer=self.customer, client_name=self.customer.name)
        art = Article.objects.create(code="ART-CUT-01", name="Shirt", model=self.model)
        ArticleOperation.objects.create(article=art, operation=self.op, price_per_unit=Decimal("1000"), sequence=1)
        item = OrderItem.objects.create(order=order, article=art, quantity=300)
        size_s = OrderItemSize.objects.create(order_item=item, size_name="S", planned_quantity=100)
        size_m = OrderItemSize.objects.create(order_item=item, size_name="M", planned_quantity=200)

        meto_user = User.objects.create_user(username="meto_worker", password="password123", role=User.Role.METO)
        sticker_user = User.objects.create_user(username="sticker_worker", password="password123", role=User.Role.STICKER)

        self.client.login(username="cutter_user", password="password123")

        # 1. Kesimchi enters Kesim 1 (S: 50, M: 100) with pastal_code, partiya_number, and fabric info
        add_url = reverse('cutting_add_batch', kwargs={'order_id': order.id, 'order_item_id': item.id})
        
        # Test required pastal_code validation
        res_no_pastal = self.client.post(add_url, {
            'cutter_name': 'Ali Cutter',
            f'size_qty_{size_s.id}': '50',
        }, follow=True)
        self.assertContains(res_no_pastal, "Pastal kodi kiritilishi majburiy!")
        self.assertEqual(CuttingBatch.objects.filter(order_item=item).count(), 0)

        res1 = self.client.post(add_url, {
            'pastal_code': 'P-01',
            'partiya_number': '9-26-190',
            'cutter_name': 'Ali Cutter',
            'fabric_weight_kg': '200.50',
            'fabric_batch_code': 'DC-1001/TKDL102',
            'notes': 'Part 1 started',
            f'size_qty_{size_s.id}': '50',
            f'size_qty_{size_m.id}': '100',
        }, follow=True)
        self.assertEqual(res1.status_code, 200)

        b1 = CuttingBatch.objects.get(order_item=item, batch_number=1)
        self.assertEqual(b1.name, "Kesim 1")
        self.assertEqual(b1.pastal_code, "P-01")
        self.assertEqual(b1.partiya_number, "9-26-190")
        self.assertEqual(b1.fabric_weight_kg, Decimal("200.50"))
        self.assertEqual(b1.fabric_batch_code, 'DC-1001/TKDL102')
        self.assertEqual(b1.total_quantity, 150)
        size_s.refresh_from_db()
        size_m.refresh_from_db()
        self.assertEqual(size_s.total_cut_quantity, 50)
        self.assertEqual(size_m.total_cut_quantity, 100)

        # 2. Kesimchi edits batch before Meto confirms (M changed to 95)
        edit_url = reverse('cutting_edit_batch', kwargs={'order_id': order.id, 'batch_id': b1.id})
        b1_item_s = b1.items.get(order_item_size=size_s)
        b1_item_m = b1.items.get(order_item_size=size_m)
        res_edit = self.client.post(edit_url, {
            'pastal_code': 'P-01',
            'partiya_number': '9-26-190',
            'cutter_name': 'Ali Cutter',
            'fabric_weight_kg': '200.50',
            'fabric_batch_code': 'DC-1001/TKDL102',
            'notes': 'Corrected count',
            f'size_qty_{b1_item_s.id}': '50',
            f'size_qty_{b1_item_m.id}': '95',
        }, follow=True)
        self.assertEqual(res_edit.status_code, 200)
        b1_item_m.refresh_from_db()
        self.assertEqual(b1_item_m.quantity, 95)

        # 3. Metochi logs in, checks order detail and confirms M (with 5 brak -> real: 90, split into 2 boxes)
        self.client.login(username="meto_worker", password="password123")
        meto_detail_url = reverse('meto_order_detail', kwargs={'order_id': order.id})
        res_meto_detail = self.client.get(meto_detail_url)
        self.assertEqual(res_meto_detail.status_code, 200)
        self.assertContains(res_meto_detail, "DC-1001/TKDL102")
        self.assertContains(res_meto_detail, "P-01")
        self.assertContains(res_meto_detail, "9-26-190")

        confirm_url = reverse('meto_confirm_item', kwargs={'item_id': b1_item_m.id})
        res_confirm = self.client.post(confirm_url, {
            'real_quantity': '90',
            'meto_number_start': '1',
            'meto_number_end': '90',
            'meto_worker_name': 'Dilshod Meto',
            'meto_notes': '5 dona brak olindi',
            'split_mode': 'split_2',
        }, follow=True)
        self.assertEqual(res_confirm.status_code, 200)

        b1_item_m.refresh_from_db()
        self.assertEqual(b1_item_m.status, CuttingBatchItem.Status.METO_CONFIRMED)
        self.assertEqual(b1_item_m.real_quantity, 90)
        self.assertEqual(b1_item_m.meto_number_start, '1')
        self.assertEqual(b1_item_m.meto_number_end, '90')

        # Check 2 boxes automatically created with 45 units each and pastal_number == 'P-01'
        boxes = Box.objects.filter(cutting_batch_item=b1_item_m)
        self.assertEqual(boxes.count(), 2)
        for b in boxes:
            self.assertEqual(b.quantity, 45)
            self.assertEqual(b.razmer, 'M')
            self.assertEqual(b.meto_range, '#1-#90')
            self.assertEqual(b.pastal_number, 'P-01')
            self.assertEqual(b.tickets.count(), 1)
            self.assertEqual(b.tickets.first().box.razmer, 'M')

        # 4. Kesimchi tries to edit after Meto confirmed -> blocked!
        self.client.login(username="cutter_user", password="password123")
        res_edit_blocked = self.client.post(edit_url, {
            'cutter_name': 'Ali Cutter',
            f'size_qty_{b1_item_m.id}': '110',
        }, follow=True)
        self.assertEqual(res_edit_blocked.status_code, 200)
        b1_item_m.refresh_from_db()
        self.assertEqual(b1_item_m.quantity, 95)  # unchanged

        # 5. Sticker department views boxes and marks box 1 as printed (sewing dispatch)
        self.client.login(username="sticker_worker", password="password123")
        sticker_url = reverse('sticker_order_boxes', kwargs={'order_id': order.id})
        res_stk = self.client.get(sticker_url)
        self.assertEqual(res_stk.status_code, 200)
        self.assertContains(res_stk, "#1-#90")

        for b in boxes:
            mark_url = reverse('sticker_mark_box_printed', kwargs={'box_id': b.id})
            res_mark = self.client.post(mark_url, follow=True)
            self.assertEqual(res_mark.status_code, 200)
        box_1 = boxes.first()
        box_1.refresh_from_db()
        self.assertTrue(box_1.is_printed)
        b1_item_m.refresh_from_db()
        self.assertEqual(b1_item_m.status, CuttingBatchItem.Status.STICKERS_PRINTED)

    def test_pastal_code_duplicate_validation_and_api(self):
        order = Order.objects.create(order_number="ORD-DUP-01", customer=self.customer, client_name=self.customer.name)
        art1 = Article.objects.create(code="ART-DUP-01", name="Shirt 1", model=self.model)
        art2 = Article.objects.create(code="ART-DUP-02", name="Shirt 2", model=self.model)
        item1 = OrderItem.objects.create(order=order, article=art1, quantity=100)
        item2 = OrderItem.objects.create(order=order, article=art2, quantity=100)
        s1 = OrderItemSize.objects.create(order_item=item1, size_name="L", planned_quantity=100)
        s2 = OrderItemSize.objects.create(order_item=item2, size_name="L", planned_quantity=100)

        self.client.login(username="cutter_user", password="password123")

        # 1. API: Initial check for 'P-10' on item1 returns exists=False
        check_url = reverse('api_cutting_check_pastal')
        res_api_1 = self.client.get(check_url, {'order_item_id': item1.id, 'pastal_code': 'P-10'})
        self.assertEqual(res_api_1.status_code, 200)
        self.assertFalse(res_api_1.json()['exists'])
        self.assertTrue(res_api_1.json()['valid'])

        # 2. Add first batch with pastal_code 'P-10'
        add_url_1 = reverse('cutting_add_batch', kwargs={'order_id': order.id, 'order_item_id': item1.id})
        res_add_1 = self.client.post(add_url_1, {
            'pastal_code': 'P-10',
            f'size_qty_{s1.id}': '50',
        }, follow=True)
        self.assertEqual(res_add_1.status_code, 200)
        self.assertEqual(CuttingBatch.objects.filter(order_item=item1, pastal_code='P-10').count(), 1)
        b1 = CuttingBatch.objects.get(order_item=item1, pastal_code='P-10')

        # 3. API: check 'P-10' and case-insensitive 'p-10' on item1 returns exists=True
        res_api_dup = self.client.get(check_url, {'order_item_id': item1.id, 'pastal_code': 'p-10'})
        self.assertEqual(res_api_dup.status_code, 200)
        self.assertTrue(res_api_dup.json()['exists'])
        self.assertFalse(res_api_dup.json()['valid'])
        self.assertIn("allaqachon mavjud", res_api_dup.json()['message'])

        # With exclude_batch_id=b1.id: returns exists=False (editing self)
        res_api_exclude = self.client.get(check_url, {'order_item_id': item1.id, 'pastal_code': 'p-10', 'exclude_batch_id': b1.id})
        self.assertEqual(res_api_exclude.status_code, 200)
        self.assertFalse(res_api_exclude.json()['exists'])
        self.assertTrue(res_api_exclude.json()['valid'])

        # Different article (item2) allows 'P-10'
        res_api_item2 = self.client.get(check_url, {'order_item_id': item2.id, 'pastal_code': 'P-10'})
        self.assertEqual(res_api_item2.status_code, 200)
        self.assertFalse(res_api_item2.json()['exists'])

        # 4. Attempt to add duplicate pastal_code 'p-10' to item1 via POST -> BLOCKED!
        res_add_dup = self.client.post(add_url_1, {
            'pastal_code': 'p-10',
            f'size_qty_{s1.id}': '20',
        }, follow=True)
        self.assertEqual(res_add_dup.status_code, 200)
        self.assertContains(res_add_dup, "allaqachon mavjud! Bitta model uchun bir xil pastal kodini 2 marta kiritish taqiqlanadi")
        self.assertEqual(CuttingBatch.objects.filter(order_item=item1).count(), 1)

        # 5. Add second batch with unique pastal_code 'P-20'
        res_add_2 = self.client.post(add_url_1, {
            'pastal_code': 'P-20',
            f'size_qty_{s1.id}': '30',
        }, follow=True)
        self.assertEqual(res_add_2.status_code, 200)
        self.assertEqual(CuttingBatch.objects.filter(order_item=item1).count(), 2)
        b2 = CuttingBatch.objects.get(order_item=item1, pastal_code='P-20')

        # 6. Edit b2: try to rename pastal to 'P-10' -> BLOCKED!
        edit_url_b2 = reverse('cutting_edit_batch', kwargs={'order_id': order.id, 'batch_id': b2.id})
        b2_it = b2.items.first()
        res_edit_dup = self.client.post(edit_url_b2, {
            'pastal_code': 'P-10',
            f'size_qty_{b2_it.id}': '30',
        }, follow=True)
        self.assertEqual(res_edit_dup.status_code, 200)
        self.assertContains(res_edit_dup, "allaqachon mavjud! Bitta model uchun bir xil pastal kodini 2 marta kiritish taqiqlanadi")
        b2.refresh_from_db()
        self.assertEqual(b2.pastal_code, 'P-20')

        # 7. Edit b2: keep 'P-20' -> ALLOWED
        res_edit_ok = self.client.post(edit_url_b2, {
            'pastal_code': 'P-20',
            f'size_qty_{b2_it.id}': '35',
        }, follow=True)
        self.assertEqual(res_edit_ok.status_code, 200)
        b2_it.refresh_from_db()
        self.assertEqual(b2_it.quantity, 35)

    def test_meto_lazy_load_reset_and_pastal_print(self):
        # 1. Setup Order, Article, Operations, Batch
        meto_user = User.objects.create_user(username="meto_test_user", password="password123", role=User.Role.METO)
        self.client.login(username="meto_test_user", password="password123")
        order = Order.objects.create(order_number="ORD-TEST-PASTAL", status=Order.Status.IN_PROGRESS)
        art = Article.objects.create(code="ART-PST", name="Pastal Test Model")
        op = Operation.objects.create(code="OP-PST", name="Pastal Tikish")
        ArticleOperation.objects.create(article=art, operation=op, price_per_unit=Decimal("400.00"), sequence=1)
        ord_item = OrderItem.objects.create(order=order, article=art, quantity=100)
        size_m = OrderItemSize.objects.create(order_item=ord_item, size_name="L", planned_quantity=100)

        batch = CuttingBatch.objects.create(
            order_item=ord_item,
            batch_number=99,
            name="Kesim Pastal 99",
            pastal_code="P-99",
            partiya_number="12"
        )
        batch_item = CuttingBatchItem.objects.create(
            batch=batch,
            order_item_size=size_m,
            quantity=100
        )

        # 2. Meto confirms into 4 boxes
        confirm_url = reverse('meto_confirm_item', kwargs={'item_id': batch_item.id})
        res_conf = self.client.post(confirm_url, {
            'real_quantity': '100',
            'box_count': '4',
            'meto_number_start': '1',
            'meto_number_end': '100',
        }, follow=True)
        self.assertEqual(res_conf.status_code, 200)

        batch_item.refresh_from_db()
        self.assertEqual(batch_item.status, CuttingBatchItem.Status.METO_CONFIRMED)
        self.assertEqual(batch_item.boxes.count(), 4)

        # 3. Test meto_order_detail and meto_batch_items (lazy load)
        detail_url = reverse('meto_order_detail', kwargs={'order_id': order.id})
        res_detail = self.client.get(detail_url)
        self.assertEqual(res_detail.status_code, 200)
        self.assertContains(res_detail, "PC: P-99")

        batch_items_url = reverse('meto_batch_items', kwargs={'batch_id': batch.id})
        res_batch_items = self.client.get(batch_items_url)
        self.assertEqual(res_batch_items.status_code, 200)
        self.assertContains(res_batch_items, "4 ta quti yaratilgan")
        self.assertIn("O'zgartirish", res_batch_items.content.decode('utf-8'))

        # 4. User made a mistake in box count! Test reset before stickers are printed
        reset_url = reverse('meto_reset_item', kwargs={'item_id': batch_item.id})
        res_reset = self.client.post(reset_url, follow=True)
        self.assertEqual(res_reset.status_code, 200)

        batch_item.refresh_from_db()
        self.assertEqual(batch_item.status, CuttingBatchItem.Status.CUT_ENTERED)
        self.assertEqual(batch_item.boxes.exclude(status=Box.Status.CANCELLED).count(), 0)  # Active boxes cancelled
        self.assertEqual(batch_item.boxes.filter(status=Box.Status.CANCELLED).count(), 4)

        # 5. Re-confirm with 2 boxes
        res_reconf = self.client.post(confirm_url, {
            'real_quantity': '100',
            'box_count': '2',
            'meto_number_start': '1',
            'meto_number_end': '100',
        }, follow=True)
        self.assertEqual(res_reconf.status_code, 200)
        batch_item.refresh_from_db()
        self.assertEqual(batch_item.boxes.exclude(status=Box.Status.CANCELLED).count(), 2)

        # 6. Test pastal-specific print and PDF
        print_pastal_url = reverse('production:order_print_all_stickers', kwargs={'order_id': order.id}) + "?pastal=P-99"
        res_print = self.client.get(print_pastal_url)
        self.assertEqual(res_print.status_code, 200)
        self.assertContains(res_print, "PASTAL: P-99")

        pdf_pastal_url = reverse('production:order_download_all_stickers_pdf', kwargs={'order_id': order.id}) + "?pastal=P-99"
        res_pdf = self.client.get(pdf_pastal_url)
        self.assertEqual(res_pdf.status_code, 200)
        self.assertIn("PASTAL_P-99", res_pdf['Content-Disposition'])

        # 7. When scanned by workers, reset is blocked!
        box_to_scan = batch_item.boxes.exclude(status=Box.Status.CANCELLED).first()
        ticket_to_scan = box_to_scan.tickets.first()
        ticket_to_scan.status = Ticket.Status.SCANNED
        ticket_to_scan.save(update_fields=['status'])

        res_reset_blocked = self.client.post(reset_url, follow=True)
        self.assertEqual(res_reset_blocked.status_code, 200)
        self.assertContains(res_reset_blocked, "allaqachon skanerlangan")
        self.assertEqual(batch_item.boxes.exclude(status=Box.Status.CANCELLED).count(), 2)  # Not changed!

    def test_sticker_lazy_load_by_pastal_and_batch_mark_printed(self):
        sticker_user = User.objects.create_user(username="sticker_lazy_user", password="password123", role=User.Role.STICKER)
        self.client.login(username="sticker_lazy_user", password="password123")

        order = Order.objects.create(order_number="ORD-STK-LAZY", status=Order.Status.IN_PROGRESS)
        art = Article.objects.create(code="ART-STK", name="Sticker Lazy Model")
        op = Operation.objects.create(code="OP-STK", name="Sticker Op")
        ArticleOperation.objects.create(article=art, operation=op, price_per_unit=Decimal("500.00"), sequence=1)
        ord_item = OrderItem.objects.create(order=order, article=art, quantity=200)
        size_xl = OrderItemSize.objects.create(order_item=ord_item, size_name="XL", planned_quantity=200)

        batch = CuttingBatch.objects.create(
            order_item=ord_item,
            batch_number=55,
            pastal_code="09-LAZY",
            name="Partiya 55"
        )
        batch_item = CuttingBatchItem.objects.create(
            batch=batch,
            order_item_size=size_xl,
            quantity=200,
            real_quantity=200,
            meto_number_start="1",
            meto_number_end="200",
            status=CuttingBatchItem.Status.METO_CONFIRMED
        )
        from production.services import auto_split_boxes_for_batch_item
        auto_split_boxes_for_batch_item(batch_item, box_count=4)

        # 1. Main sticker page loads without dumping all boxes
        stk_url = reverse('sticker_order_boxes', kwargs={'order_id': order.id})
        res_main = self.client.get(stk_url)
        self.assertEqual(res_main.status_code, 200)
        self.assertContains(res_main, "09-LAZY")
        self.assertContains(res_main, "4 ta quti")
        self.assertContains(res_main, "#1-#200")

        # 2. Ajax partial endpoint loads boxes for the batch
        boxes_url = reverse('sticker_batch_boxes', kwargs={'order_id': order.id, 'batch_id': batch.id})
        res_boxes = self.client.get(boxes_url)
        self.assertEqual(res_boxes.status_code, 200)
        self.assertContains(res_boxes, "XL")
        self.assertContains(res_boxes, "50 dona")
        self.assertContains(res_boxes, "Chop etilmagan")

        # 3. Mark entire batch printed
        mark_batch_url = reverse('sticker_mark_batch_printed', kwargs={'order_id': order.id, 'batch_id': batch.id})
        res_mark = self.client.post(mark_batch_url, follow=True)
        self.assertEqual(res_mark.status_code, 200)
        for b in batch_item.boxes.all():
            self.assertTrue(b.is_printed)

        # 4. Pastal passport view
        passport_url = reverse('production:pastal_passport', kwargs={'batch_id': batch.id})
        res_passport = self.client.get(passport_url)
        self.assertEqual(res_passport.status_code, 200)
        self.assertContains(res_passport, "PASTAL PASPORTI (A4 MARSHRUT VARAQASI)")
        self.assertContains(res_passport, "09-LAZY")
        self.assertContains(res_passport, "XL")

    def test_permissions_manager_and_cutter(self):
        user = User.objects.create_user(username="normal_user", password="password123", role=User.Role.USER)
        self.client.login(username="normal_user", password="password123")

        self.assertEqual(self.client.get(reverse('manager_dashboard')).status_code, 302)
        self.assertEqual(self.client.get(reverse('cutting_dashboard')).status_code, 302)
        self.assertEqual(self.client.get(reverse('meto_dashboard')).status_code, 302)
        self.assertEqual(self.client.get(reverse('sticker_dashboard')).status_code, 302)

        # Superadmin can access all
        self.client.login(username="superadmin_test", password="password123")
        self.assertEqual(self.client.get(reverse('manager_dashboard')).status_code, 200)
        self.assertEqual(self.client.get(reverse('cutting_dashboard')).status_code, 200)
        self.assertEqual(self.client.get(reverse('meto_dashboard')).status_code, 200)
        self.assertEqual(self.client.get(reverse('sticker_dashboard')).status_code, 200)
        self.assertEqual(self.client.get(reverse('norma_dashboard')).status_code, 200)

    def test_cutter_role_restricted_to_cutting_only(self):
        """
        CUTTER roli egasi faqat /cutting/ va uning ichki sahifalarida ishlay oladi.
        Boshqa sahifalarga kirish qat'iy cheklanadi (middleware orqali /cutting/ ga qaytariladi).
        """
        self.client.login(username="cutter_user", password="password123")
        
        # 1. /cutting/ sahifasi - 200 OK
        res_cutting = self.client.get(reverse('cutting_dashboard'))
        self.assertEqual(res_cutting.status_code, 200)

        # 2. Boshqa bo'limlarga kirish - /cutting/ ga redirect
        res_orders = self.client.get(reverse('production:order_list'))
        self.assertEqual(res_orders.status_code, 302)
        self.assertEqual(res_orders.url, reverse('cutting_dashboard'))

        res_term = self.client.get(reverse('production:terminal_home'))
        self.assertEqual(res_term.status_code, 302)
        self.assertEqual(res_term.url, reverse('cutting_dashboard'))

        # AJAX so'rovlar uchun 403 Forbidden
        res_ajax = self.client.get(reverse('production:order_list'), HTTP_X_REQUESTED_WITH='XMLHttpRequest')
        self.assertEqual(res_ajax.status_code, 403)
        self.assertIn("Kesimchi hisobi faqat Kesim", res_ajax.json().get('message', ''))

    def test_auto_pastal_code_generation_and_api(self):
        """
        Avtomatik unikal Pastal kodi generatsiyasi:
        - P{MM}-1 dan boshlanadi.
        - Saqlanmaguncha raqam olinmaydi / yo'qolmaydi.
        - 999 dan oshsa 1000..9999 gacha davom etadi.
        - API orqali so'ralganda to'g'ri qaytadi.
        """
        from production.services import generate_next_pastal_code
        from django.utils import timezone

        month_prefix = f"P{timezone.now().strftime('%m')}-"

        # 1. Boshida 1-raqam beriladi
        code1 = generate_next_pastal_code()
        self.assertEqual(code1, f"{month_prefix}1")

        # 2. Saqlanmaguncha yana qayta so'ralsa ham 1 beriladi (saqlasa olsin, saqlamasa olmasin)
        code1_again = generate_next_pastal_code()
        self.assertEqual(code1_again, f"{month_prefix}1")

        # API endpoint tekshiruvi
        self.client.login(username="cutter_user", password="password123")
        res_api = self.client.get(reverse('api_cutting_next_pastal'))
        self.assertEqual(res_api.status_code, 200)
        self.assertEqual(res_api.json()['status'], 'SUCCESS')
        self.assertEqual(res_api.json()['pastal_code'], f"{month_prefix}1")

        # 3. Bazaga 1-pastal saqlanganda keyingi raqam 2 bo'ladi
        order = Order.objects.create(order_number="ORD-AUTO-PST", status=Order.Status.IN_PROGRESS)
        art = Article.objects.create(code="ART-AUTO", name="Auto Model")
        ord_item = OrderItem.objects.create(order=order, article=art, quantity=100)
        CuttingBatch.objects.create(order_item=ord_item, batch_number=1, pastal_code=code1)

        code2 = generate_next_pastal_code()
        self.assertEqual(code2, f"{month_prefix}2")

        # 4. 119 bo'lsa -> 120 (misol: P10-120)
        CuttingBatch.objects.create(order_item=ord_item, batch_number=2, pastal_code=f"{month_prefix}119")
        self.assertEqual(generate_next_pastal_code(), f"{month_prefix}120")

        # 5. 999 bo'lsa -> 1000 (999 dan oshsa avtomatik 1000 bolaversin)
        CuttingBatch.objects.create(order_item=ord_item, batch_number=3, pastal_code=f"{month_prefix}999")
        self.assertEqual(generate_next_pastal_code(), f"{month_prefix}1000")

        # 6. 1000 bo'lsa -> 1001 (toki 9999 gacha)
        CuttingBatch.objects.create(order_item=ord_item, batch_number=4, pastal_code=f"{month_prefix}1000")
        self.assertEqual(generate_next_pastal_code(), f"{month_prefix}1001")


class NormaModuleTests(TestCase):
    def setUp(self):
        from accounts.models import User, Worker
        from production.models import ProductModel, Article, Operation, ArticleOperation, Order, Box, Ticket
        self.user = User.objects.create_superuser(username="super_norma", password="password123")
        self.client.force_login(self.user)

        self.model = ProductModel.objects.create(code="MOD-TEST-01", name="Test Model", daily_norm=1500)
        self.article = Article.objects.create(code="ART-TEST-01", name="Test Article", model=self.model, daily_norm=1500)
        self.op = Operation.objects.create(code="OP-TEST-01", name="Tikish")
        self.ao = ArticleOperation.objects.create(article=self.article, operation=self.op, price_per_unit=Decimal("500.00"), sequence=1)
        self.order = Order.objects.create(order_number="ORD-TEST-NORM", article=self.article, total_quantity=3000)
        self.box = Box.objects.create(order=self.order, article=self.article, box_number=1, quantity=1200)

        self.worker_user = User.objects.create_user(username="sewer_norma", password="password123", role=User.Role.USER, first_name="Norma", last_name="Tikuvchi")
        self.worker = Worker.objects.create(user=self.worker_user, worker_id="W-NORM-01")

    def test_norma_dashboard_and_models_list(self):
        res_dash = self.client.get(reverse('norma_dashboard'))
        self.assertEqual(res_dash.status_code, 200)
        self.assertContains(res_dash, "Jonli Norma Monitoringi")

        res_models = self.client.get(reverse('norma_models_list'))
        self.assertEqual(res_models.status_code, 200)
        self.assertContains(res_models, "MOD-TEST-01")

    def test_calculate_daily_model_progress_and_carryover(self):
        from production.norma_services import calculate_daily_model_progress
        import datetime

        day1 = datetime.date(2026, 9, 1)
        day2 = datetime.date(2026, 9, 2)

        # Day 1: 1200 dona tikildi (1200 / 1500 = 80%)
        t1 = Ticket.objects.create(
            box=self.box,
            article_operation=self.ao,
            quantity=1200,
            status=Ticket.Status.SCANNED,
            scanned_by=self.worker_user,
            scanned_at=datetime.datetime(2026, 9, 1, 14, 0, tzinfo=datetime.timezone.utc)
        )

        p1 = calculate_daily_model_progress(self.model, day1)
        self.assertEqual(p1.completed_units, 1200)
        self.assertEqual(p1.completion_percentage, Decimal('80.00'))
        self.assertEqual(p1.carried_over_percentage, Decimal('0.00'))
        self.assertEqual(p1.total_percentage, Decimal('80.00'))
        self.assertFalse(p1.is_completed)

        # Day 2: 1500 dona tikildi (100% + 20% qoldiq = 120%)
        t2 = Ticket.objects.create(
            box=self.box,
            article_operation=self.ao,
            quantity=1500,
            status=Ticket.Status.SCANNED,
            scanned_by=self.worker_user,
            scanned_at=datetime.datetime(2026, 9, 2, 14, 0, tzinfo=datetime.timezone.utc)
        )

        p2 = calculate_daily_model_progress(self.model, day2)
        self.assertEqual(p2.completed_units, 1500)
        self.assertEqual(p2.completion_percentage, Decimal('100.00'))
        self.assertEqual(p2.carried_over_percentage, Decimal('20.00'))
        self.assertEqual(p2.total_percentage, Decimal('120.00'))
        self.assertTrue(p2.is_completed)


class ModelOperationsAndSequenceTest(TestCase):
    def setUp(self):
        self.admin = User.objects.create_superuser('admin_norma', 'admin_norma@test.com', 'password123')
        self.client.force_login(self.admin)

        self.model = ProductModel.objects.create(
            code="MOD-SEQ-01",
            name="Test Model Sequence",
            daily_norm=1000
        )
        self.article = Article.objects.create(
            code="ART-SEQ-01",
            name="Test Article Sequence",
            model=self.model
        )
        self.op1 = Operation.objects.create(code="OP-SEQ-1", name="Yoqa tikish", order_number=1)
        self.op2 = Operation.objects.create(code="OP-SEQ-2", name="Yeng ulash", order_number=2)

    def test_model_operations_management_and_sync(self):
        from django.urls import reverse
        from production.models import ProductModelOperation, ArticleOperation

        # Modelga 1-operatsiyani biriktirish
        res_add1 = self.client.post(reverse('norma_model_add_operation', kwargs={'model_id': self.model.id}), {
            'operation_id': self.op1.id,
            'sequence': 1,
            'price_per_unit': '500',
            'difficulty': '1.0'
        })
        self.assertEqual(res_add1.status_code, 302)

        # Modelga 2-operatsiyani biriktirish
        res_add2 = self.client.post(reverse('norma_model_add_operation', kwargs={'model_id': self.model.id}), {
            'operation_id': self.op2.id,
            'sequence': 2,
            'price_per_unit': '800',
            'difficulty': '1.2'
        })
        self.assertEqual(res_add2.status_code, 302)

        # Tekshirish: ProductModelOperation 2 ta yaratildi
        self.assertEqual(self.model.model_operations.count(), 2)
        mo1 = self.model.model_operations.get(operation=self.op1)
        mo2 = self.model.model_operations.get(operation=self.op2)
        self.assertEqual(mo1.sequence, 1)
        self.assertEqual(mo2.sequence, 2)

        # Tekshirish: ArticleOperation larga ham sinxronlandi
        self.assertEqual(self.article.article_operations.count(), 2)
        ao1 = self.article.article_operations.get(operation=self.op1)
        ao2 = self.article.article_operations.get(operation=self.op2)
        self.assertEqual(ao1.sequence, 1)
        self.assertEqual(ao2.sequence, 2)

        # Quti va biletlar yaratilganda tartib bo'yicha chiqishi
        order = Order.objects.create(order_number="ORD-SEQ-101", article=self.article, total_quantity=100)
        box = Box.objects.create(order=order, article=self.article, box_number=1, quantity=100)
        tickets = generate_box_tickets(box)
        self.assertEqual(len(tickets), 2)
        self.assertEqual(tickets[0].article_operation.sequence, 1)
        self.assertEqual(tickets[1].article_operation.sequence, 2)

        # Stiker generatorida tartib raqami ko'rinishi
        from production.sticker_generator import render_single_box_ticket_100x60
        img = render_single_box_ticket_100x60(tickets[0])
        self.assertIsNotNone(img)

        # Bulk update orqali tartibni o'zgartirish (masalan 2 va 1 ga almashtirish)
        res_bulk = self.client.post(reverse('norma_model_update_operations', kwargs={'model_id': self.model.id}), {
            'mo_id': [mo1.id, mo2.id],
            f'sequence_{mo1.id}': 2,
            f'price_{mo1.id}': '600',
            f'difficulty_{mo1.id}': '1.1',
            f'sequence_{mo2.id}': 1,
            f'price_{mo2.id}': '900',
            f'difficulty_{mo2.id}': '1.3',
        })
        self.assertEqual(res_bulk.status_code, 302)

        mo1.refresh_from_db()
        mo2.refresh_from_db()
        self.assertEqual(mo1.sequence, 2)
        self.assertEqual(mo2.sequence, 1)

        # ArticleOperation larga ham o'tganini tekshirish
        ao1.refresh_from_db()
        ao2.refresh_from_db()
        self.assertEqual(ao1.sequence, 2)
        self.assertEqual(ao2.sequence, 1)


class NormaCanvasTest(TestCase):
    def setUp(self):
        User.objects.filter(username='admin_canvas_test').delete()
        self.admin = User.objects.create_superuser('admin_canvas_test', 'admin_canvas_test@test.com', 'password123')
        self.client.force_login(self.admin)

        self.model = ProductModel.objects.create(
            code="MOD-CANVAS-01",
            name="Canvas Test Model",
            daily_norm=0  # hali belgilanmagan
        )
        self.article = Article.objects.create(
            code="ART-CANVAS-01",
            name="Canvas Test Article",
            model=self.model,
            daily_norm=0
        )
        self.order = Order.objects.create(
            order_number="ORD-CANVAS-100",
            client_name="Canvas Client",
            status=Order.Status.IN_PROGRESS,
            total_quantity=200
        )
        self.order_item = OrderItem.objects.create(
            order=self.order,
            article=self.article,
            quantity=200,
            norm=0
        )

    def test_canvas_view_renders_correctly(self):
        from django.urls import reverse
        res = self.client.get(reverse('norma_canvas'))
        self.assertEqual(res.status_code, 200)
        self.assertContains(res, "DB Sxema")
        self.assertContains(res, "ORD-CANVAS-100")
        self.assertContains(res, "ART-CANVAS-01")

    def test_canvas_save_validation_rejects_missing_norm_or_operations(self):
        import json
        from django.urls import reverse

        # 1. Normasiz so'rov
        res_no_norm = self.client.post(
            reverse('norma_canvas_save'),
            data=json.dumps({
                'article_ids': [self.article.id],
                'daily_norm': 0,
                'operations': [{'name': 'Yoqa tikish', 'sequence': 1, 'price': 500, 'difficulty': 1.0}]
            }),
            content_type='application/json'
        )
        self.assertEqual(res_no_norm.status_code, 400)
        self.assertFalse(res_no_norm.json()['success'])
        self.assertIn("norma soni", res_no_norm.json()['error'].lower())

        # 2. Operatsiyalarsiz so'rov
        res_no_ops = self.client.post(
            reverse('norma_canvas_save'),
            data=json.dumps({
                'article_ids': [self.article.id],
                'daily_norm': 1500,
                'operations': []
            }),
            content_type='application/json'
        )
        self.assertEqual(res_no_ops.status_code, 400)
        self.assertFalse(res_no_ops.json()['success'])
        self.assertIn("operatsiya", res_no_ops.json()['error'].lower())

    def test_canvas_save_success_updates_norm_operations_and_status(self):
        import json
        from django.urls import reverse

        payload = {
            'article_ids': [self.article.id],
            'daily_norm': 1500,
            'operations': [
                {'name': 'Yoqa tikish', 'sequence': 1, 'price': 450, 'difficulty': 1.0},
                {'name': 'Yeng ulash', 'sequence': 2, 'price': 600, 'difficulty': 1.2},
            ]
        }

        res = self.client.post(
            reverse('norma_canvas_save'),
            data=json.dumps(payload),
            content_type='application/json'
        )
        self.assertEqual(res.status_code, 200)
        data = res.json()
        self.assertTrue(data['success'])
        self.assertEqual(data['daily_norm'], 1500)
        self.assertEqual(data['operations_count'], 2)

        # Bazadagi o'zgarishlarni tekshirish
        self.article.refresh_from_db()
        self.model.refresh_from_db()
        self.order_item.refresh_from_db()

        self.assertEqual(self.article.daily_norm, 1500)
        self.assertEqual(self.model.daily_norm, 1500)
        self.assertEqual(self.order_item.norm, 1500)

        self.assertEqual(self.article.article_operations.count(), 2)
        self.assertEqual(self.model.model_operations.count(), 2)

    def test_canvas_2_step_save_operations_and_save_norma(self):
        import json
        from django.urls import reverse

        # 1-BOSQICH: Faqat operatsiyalarni saqlash (kunlik normasiz)
        ops_payload = {
            'action': 'save_operations',
            'article_ids': [self.article.id],
            'operations': [
                {'name': '1 TOMON YELKA', 'code': 'YELKA_1', 'sequence': 1, 'price': 300, 'difficulty': 1.0},
                {'name': 'BEYKA', 'code': 'BEYKA', 'sequence': 2, 'price': 400, 'difficulty': 1.1},
            ]
        }
        res_ops = self.client.post(
            reverse('norma_canvas_save'),
            data=json.dumps(ops_payload),
            content_type='application/json'
        )
        self.assertEqual(res_ops.status_code, 200)
        data_ops = res_ops.json()
        self.assertTrue(data_ops['success'])
        self.assertEqual(data_ops['operations_count'], 2)
        self.assertEqual(data_ops['unit_total_rate'], 700.0)

        self.article.refresh_from_db()
        self.model.refresh_from_db()
        self.assertEqual(self.article.article_operations.count(), 2)
        self.assertEqual(self.model.model_operations.count(), 2)

        # 2-BOSQICH: Kunlik normani saqlash va tasdiqlash
        norma_payload = {
            'action': 'save_norma',
            'article_ids': [self.article.id],
            'daily_norm': 1200,
        }
        res_norma = self.client.post(
            reverse('norma_canvas_save'),
            data=json.dumps(norma_payload),
            content_type='application/json'
        )
        self.assertEqual(res_norma.status_code, 200)
        data_norma = res_norma.json()
        self.assertTrue(data_norma['success'])
        self.assertEqual(data_norma['daily_norm'], 1200)

        self.article.refresh_from_db()
        self.model.refresh_from_db()
        self.order_item.refresh_from_db()
        self.assertEqual(self.article.daily_norm, 1200)
        self.assertEqual(self.model.daily_norm, 1200)
        self.assertEqual(self.order_item.norm, 1200)

    def test_delete_operations_when_not_in_sewing(self):
        import json
        from django.urls import reverse

        # Avval operatsiyalarni yaratish
        op = Operation.objects.create(code="OP-DEL-01", name="Delete Test Op")
        ao = ArticleOperation.objects.create(article=self.article, operation=op, sequence=1, price_per_unit=Decimal('500.00'))
        
        # PENDING bilet yaratish (hali tikuvga kirmagan)
        box = Box.objects.create(order=self.order, box_number=1, quantity=100)
        ticket = Ticket.objects.create(
            ticket_code="TK-TEST-DEL-01",
            box=box,
            article_operation=ao,
            quantity=100,
            price_per_unit=Decimal('500.00'),
            total_amount=Decimal('50000.00'),
            status=Ticket.Status.PENDING
        )

        # O'chirish so'rovi
        del_payload = {
            'action': 'delete_operations',
            'article_ids': [self.article.id],
        }
        res = self.client.post(
            reverse('norma_canvas_save'),
            data=json.dumps(del_payload),
            content_type='application/json'
        )
        self.assertEqual(res.status_code, 200)
        data = res.json()
        self.assertTrue(data['success'])
        self.assertEqual(data['operations_count'], 0)

        # Bazada o'chirilganligini tekshirish
        self.assertEqual(ArticleOperation.objects.filter(article=self.article).count(), 0)
        self.assertEqual(Ticket.objects.filter(id=ticket.id).count(), 0)

    def test_delete_operations_blocked_when_in_sewing(self):
        import json
        from django.urls import reverse

        # Operatsiya va SKANERLANGAN bilet (tikuvga kirgan)
        op = Operation.objects.create(code="OP-SCAN-01", name="Scanned Op")
        ao = ArticleOperation.objects.create(article=self.article, operation=op, sequence=1, price_per_unit=Decimal('500.00'))
        
        box = Box.objects.create(order=self.order, box_number=2, quantity=100)
        Ticket.objects.create(
            ticket_code="TK-TEST-SCAN-01",
            box=box,
            article_operation=ao,
            quantity=100,
            price_per_unit=Decimal('500.00'),
            total_amount=Decimal('50000.00'),
            status=Ticket.Status.SCANNED, # Tikuvda bajarilgan!
            scanned_at=timezone.now()
        )

        # O'chirish so'rovi bloklanishi shart
        del_payload = {
            'action': 'delete_operations',
            'article_ids': [self.article.id],
        }
        res = self.client.post(
            reverse('norma_canvas_save'),
            data=json.dumps(del_payload),
            content_type='application/json'
        )
        self.assertEqual(res.status_code, 400)
        data = res.json()
        self.assertFalse(data['success'])
        self.assertIn("tikuv jarayoniga kirgan", data['error'])

        # Operatsiya bazada o'chmasdan saqlanib qolishi kerak
        self.assertEqual(ArticleOperation.objects.filter(article=self.article).count(), 1)

    def test_delete_norma(self):
        import json
        from django.urls import reverse

        # Normani avval belgilash
        self.article.daily_norm = 1000
        self.article.save()
        self.model.daily_norm = 1000
        self.model.save()
        self.order_item.norm = 1000
        self.order_item.save()

        # Normani o'chirish
        del_payload = {
            'action': 'delete_norma',
            'article_ids': [self.article.id],
        }
        res = self.client.post(
            reverse('norma_canvas_save'),
            data=json.dumps(del_payload),
            content_type='application/json'
        )
        self.assertEqual(res.status_code, 200)
        data = res.json()
        self.assertTrue(data['success'])
        self.assertEqual(data['daily_norm'], 0)

        # Bazada 0 bo'lganini tekshirish
        self.article.refresh_from_db()
        self.model.refresh_from_db()
        self.order_item.refresh_from_db()
        self.assertEqual(self.article.daily_norm, 0)
        self.assertEqual(self.model.daily_norm, 0)
        self.assertEqual(self.order_item.norm, 0)

    def test_save_operations_with_group_template(self):
        import json
        from django.urls import reverse
        from production.models import OperationGroup, OperationGroupItem

        group = OperationGroup.objects.create(name="Shablon 1")
        op1 = Operation.objects.create(code="SHAB-01", name="Shablon Op 1")
        op2 = Operation.objects.create(code="SHAB-02", name="Shablon Op 2")
        OperationGroupItem.objects.create(group=group, operation=op1, sequence=1, price_per_unit=Decimal('600.00'))
        OperationGroupItem.objects.create(group=group, operation=op2, sequence=2, price_per_unit=Decimal('900.00'))

        # Quti va unga tegishli bilet yaratish
        box = Box.objects.create(order=self.order, article=self.article, box_number=10, quantity=50)

        payload = {
            'action': 'save_operations',
            'article_ids': [self.article.id],
            'group_id': group.id,
            'operations': [
                {'sequence': 1, 'name': op1.name, 'code': op1.code, 'price': 600, 'difficulty': 1.0},
                {'sequence': 2, 'name': op2.name, 'code': op2.code, 'price': 900, 'difficulty': 1.0},
            ]
        }
        res = self.client.post(
            reverse('norma_canvas_save'),
            data=json.dumps(payload),
            content_type='application/json'
        )
        self.assertEqual(res.status_code, 200)
        data = res.json()
        self.assertTrue(data['success'])
        self.assertEqual(data['group_id'], group.id)

        self.article.refresh_from_db()
        self.assertEqual(self.article.operation_group_id, group.id)
        self.assertEqual(self.article.article_operations.count(), 2)

        # Qutida biletlar to'g'ri yaratilganini tekshirish
        box.refresh_from_db()
        self.assertEqual(box.tickets.filter(status=Ticket.Status.PENDING).count(), 2)


class DailyExcelReportAndPricingSyncTest(TestCase):
    def setUp(self):
        from accounts.models import Worker
        from production.models import (
            ProductModel, Article, Operation, ArticleOperation,
            ModelOperation, Order, Box, Ticket
        )
        self.worker = Worker.objects.create(
            worker_id="TK-999",
            first_name="Nodirbek",
            last_name="Qodirov",
            phone_number="+998901234567"
        )
        self.model = ProductModel.objects.create(name="T-Shirt Classic", code="TS-001")
        self.article = Article.objects.create(code="ART-TS-01", name="White M", model=self.model)
        self.op1 = Operation.objects.create(code="OP-DAZMOL", name="Dazmol")
        self.op2 = Operation.objects.create(code="OP-METO", name="Meto")

        self.ao1 = ArticleOperation.objects.create(
            article=self.article,
            operation=self.op1,
            price_per_unit=Decimal('500.00'),
            sequence=1
        )
        self.ao2 = ArticleOperation.objects.create(
            article=self.article,
            operation=self.op2,
            price_per_unit=Decimal('300.00'),
            sequence=2
        )

        self.order = Order.objects.create(order_number="ORD-2026-99")
        self.box = Box.objects.create(order=self.order, box_number=1, quantity=100)

        # Bugungi sana
        self.today = timezone.localdate()
        self.now = timezone.localtime()

        self.t1 = Ticket.objects.create(
            ticket_code="TK-TEST-001",
            box=self.box,
            article_operation=self.ao1,
            quantity=100,
            price_per_unit=Decimal('500.00'),
            total_amount=Decimal('50000.00'),
            status=Ticket.Status.SCANNED,
            worker=self.worker,
            scanned_at=self.now
        )
        self.t2 = Ticket.objects.create(
            ticket_code="TK-TEST-002",
            box=self.box,
            article_operation=self.ao2,
            quantity=200,
            price_per_unit=Decimal('300.00'),
            total_amount=Decimal('60000.00'),
            status=Ticket.Status.SCANNED,
            worker=self.worker,
            scanned_at=self.now
        )

    def test_pricing_sync_updates_tickets_and_worker_balance(self):
        """Ratsenka (narx) o'zgarganda barcha biletlar va xodim balansi avtomatik yangilanishi kerak"""
        # Boshlang'ich balans: 50,000 + 60,000 = 110,000 UZS
        self.assertEqual(self.worker.balance, Decimal('110000.00'))

        # ao1 narxini 500 dan 800 ga o'zgartiramiz
        self.ao1.price_per_unit = Decimal('800.00')
        self.ao1.save()

        self.t1.refresh_from_db()
        self.assertEqual(self.t1.price_per_unit, Decimal('800.00'))
        self.assertEqual(self.t1.total_amount, Decimal('80000.00'))

        # Xodim balansi ham avtomatik 80,000 + 60,000 = 140,000 UZS bo'lishi kerak
        self.assertEqual(self.worker.balance, Decimal('140000.00'))

    def test_model_operation_save_cascades_to_tickets(self):
        """ModelOperation narxi o'zgarganda barcha artikullardagi biletlar narxi yangilanishi kerak"""
        from production.models import ModelOperation
        m_op = ModelOperation.objects.create(
            model=self.model,
            operation=self.op1,
            price_per_unit=Decimal('1200.00'),
            sequence=1
        )
        m_op.save()

        self.ao1.refresh_from_db()
        self.assertEqual(self.ao1.price_per_unit, Decimal('1200.00'))

        self.t1.refresh_from_db()
        self.assertEqual(self.t1.price_per_unit, Decimal('1200.00'))
        self.assertEqual(self.t1.total_amount, Decimal('120000.00'))

    def test_compact_ticket_ids(self):
        """Stikerlar ro'yxati qisqa va ixcham ko'rinishda formatlanishi kerak"""
        from production.excel_reports import compact_ticket_ids
        # Ketma-ket biletlar
        compacted = compact_ticket_ids([self.t1, self.t2])
        self.assertIn("Quti: #1", compacted)
        self.assertIn("jami 2 ta", compacted)

    def test_excel_report_structure_and_formula(self):
        """Excel hisobotidagi 11 ta ustun va Joriy Balans formulasi =G{row}+F{row} to'g'ri ishlashi kerak"""
        import openpyxl
        from production.excel_reports import generate_month_to_date_excel_report

        buf = generate_month_to_date_excel_report(self.today)
        wb = openpyxl.load_workbook(buf, data_only=False)

        # Varaqlar mavjudligi
        self.assertIn("Oylik Umumiy Tabel", wb.sheetnames)
        day_sheet_name = f"{self.today.day:02d}.{self.today.month:02d}"
        self.assertIn(day_sheet_name, wb.sheetnames)
        self.assertIn("Barcha Stikerlar", wb.sheetnames)

        ws_day = wb[day_sheet_name]
        # 4-qatordagi 12 ta ustun sarlavhalari
        expected_headers = [
            "№", "Xodim UID", "F.I.SH", "Patok", "Ishlagan Kunlari",
            "Tikilgan Ishlar (Operatsiyalar)", "Bugungi Ish Haqi (UZS)",
            "Kechagi Balans (UZS)", "Joriy Balans (UZS)",
            "Qutilar Soni", "Stikerlar Soni", "Skanerlangan Stikerlar"
        ]
        actual_headers = [ws_day.cell(row=4, column=col).value for col in range(1, 13)]
        self.assertEqual(actual_headers, expected_headers)

        # Nodirbek Qodirov qatorini topish
        target_row = None
        for r in range(5, ws_day.max_row + 1):
            if ws_day.cell(row=r, column=3).value == "Nodirbek Qodirov":
                target_row = r
                break
        self.assertIsNotNone(target_row, "Nodirbek Qodirov xodimi varaqda topilmadi")
        expected_uid = str(self.worker.user.uid) if (self.worker.user and self.worker.user.uid) else "TK-999"
        self.assertEqual(ws_day.cell(row=target_row, column=2).value, expected_uid)
        # Operatsiyalar xulosasi
        ops_cell_val = ws_day.cell(row=target_row, column=6).value
        self.assertIn("Dazmol", ops_cell_val)
        self.assertIn("Meto", ops_cell_val)
        # Bugungi ish haqi (UZS)
        self.assertEqual(ws_day.cell(row=target_row, column=7).value, 110000.0)
        # Joriy Balans formulasi: =H{target_row}+G{target_row}
        formula_val = ws_day.cell(row=target_row, column=9).value
        self.assertEqual(formula_val, f"=H{target_row}+G{target_row}")

        # 1-varaq: Oylik Umumiy Tabel tekshiruvi (foydalanuvchi talabi bo'yicha 10 ta ustun)
        ws_month = wb["Oylik Umumiy Tabel"]
        expected_month_headers = [
            "№", "Xodim UID", "F.I.SH", "Ishlagan Kunlari",
            "Hisoblangan Ish Haqi (UZS)", "Bonus (UZS)", "Berilgan Avans (UZS)",
            "Magazin (UZS)", "To'langan Oylik (UZS)", "To'lanishi Kerak Qoldiq (UZS)"
        ]
        actual_month_headers = [ws_month.cell(row=4, column=col).value for col in range(1, 11)]
        self.assertEqual(actual_month_headers, expected_month_headers)

        target_m_row = None
        for r in range(5, ws_month.max_row + 1):
            if ws_month.cell(row=r, column=3).value == "Nodirbek Qodirov":
                target_m_row = r
                break
        self.assertIsNotNone(target_m_row, "Nodirbek Qodirov oylik tabelda topilmadi")
        self.assertEqual(ws_month.cell(row=target_m_row, column=2).value, expected_uid)
        self.assertEqual(ws_month.cell(row=target_m_row, column=5).value, 110000.0)  # Hisoblangan Ish Haqi
        self.assertEqual(ws_month.cell(row=target_m_row, column=8).value, 0)         # Magazin
        self.assertEqual(ws_month.cell(row=target_m_row, column=10).value, f"=E{target_m_row}+F{target_m_row}-G{target_m_row}-H{target_m_row}-I{target_m_row}")  # Qoldiq formulasi

        # Oxirgi qator: JAMI qatori formulalari
        last_row = ws_month.max_row
        self.assertEqual(ws_month.cell(row=last_row, column=1).value, "JAMI / BARCHASI:")
        self.assertIn("SUM(E5:", ws_month.cell(row=last_row, column=5).value)
        self.assertIn("SUM(J5:", ws_month.cell(row=last_row, column=10).value)


class ControlQualityInspectionWorkflowTest(TestCase):
    def setUp(self):
        import json
        from django.urls import reverse
        from accounts.models import Worker

        self.control_user = User.objects.create_user(
            username="inspector_otk", password="password123", role=User.Role.CONTROL
        )
        self.worker1 = Worker.objects.create(worker_id="TK-101", first_name="Zuhra", last_name="Karimova")
        self.worker2 = Worker.objects.create(worker_id="TK-102", first_name="Fotima", last_name="Karimova")

        self.article = Article.objects.create(code="ART-OTK-01", name="Palto Qishki")
        self.op1 = Operation.objects.create(code="OP-01", name="Bichish tekshiruvi")
        self.op2 = Operation.objects.create(code="OP-02", name="Tugma qadash")

        self.art_op1 = ArticleOperation.objects.create(
            article=self.article, operation=self.op1, price_per_unit=Decimal("1500.00"), sequence=1
        )
        self.art_op2 = ArticleOperation.objects.create(
            article=self.article, operation=self.op2, price_per_unit=Decimal("2000.00"), sequence=2
        )

        self.order = Order.objects.create(order_number="ORD-OTK-99", article=self.article, total_quantity=50)
        self.box = Box.objects.create(
            order=self.order,
            article=self.article,
            box_number=1,
            box_code="A9-777",
            quantity=50,
            razmer="XXL"
        )

        # 2 tickets: 1 is scanned by worker1, 2 is pending (no worker)
        self.t1 = Ticket.objects.create(
            ticket_code="TK-OTK-1",
            stiker_code="STK00001",
            box=self.box,
            article_operation=self.art_op1,
            quantity=50,
            price_per_unit=Decimal("1500.00"),
            total_amount=Decimal("75000.00"),
            status=Ticket.Status.SCANNED,
            worker=self.worker1,
            scanned_at=timezone.now()
        )
        self.t2 = Ticket.objects.create(
            ticket_code="TK-OTK-2",
            stiker_code="STK00002",
            box=self.box,
            article_operation=self.art_op2,
            quantity=50,
            price_per_unit=Decimal("2000.00"),
            total_amount=Decimal("100000.00"),
            status=Ticket.Status.PENDING,
            worker=None
        )

    def test_lookup_by_box_code_and_by_stiker_code(self):
        from django.urls import reverse
        self.client.login(username="inspector_otk", password="password123")
        lookup_url = reverse('control:api_lookup')

        # 1. Box code bo'yicha qidiruv (CONTROL stikeri yoki Quti kodi)
        res1 = self.client.get(f"{lookup_url}?code=CONTROL:A9-777")
        self.assertEqual(res1.status_code, 200)
        data1 = res1.json()
        self.assertEqual(data1['status'], 'OK')
        self.assertEqual(data1['box']['box_code'], 'A9-777')
        self.assertEqual(data1['box']['total_tickets_count'], 2)
        self.assertEqual(data1['box']['scanned_tickets_count'], 1)
        self.assertEqual(data1['box']['missing_tickets_count'], 1)
        self.assertFalse(data1['box']['all_tickets_scanned'])

        # 2. Quti ID / raqami bo'yicha qidiruv
        res_id = self.client.get(f"{lookup_url}?code={self.box.id}")
        self.assertEqual(res_id.status_code, 200)
        self.assertEqual(res_id.json()['box']['box_code'], 'A9-777')

        # 3. Tikuvchi stiker kodi bo'yicha qidiruv (operatsiya stikeri) — TAQIQLANISHI SHART!
        res2 = self.client.get(f"{lookup_url}?code=STK00002")
        self.assertEqual(res2.status_code, 403)
        data2 = res2.json()
        self.assertEqual(data2['status'], 'PERMISSION_DENIED')
        self.assertIn("Sizda bunday huquq yo'q", data2['message'])

        # 4. TK- prefiksli bilet kodi bo'yicha ham taqiqlanishi shart
        res3 = self.client.get(f"{lookup_url}?code=TK-OTK-1")
        self.assertEqual(res3.status_code, 403)
        self.assertEqual(res3.json()['status'], 'PERMISSION_DENIED')

    def test_submit_blocked_when_operations_unscanned(self):
        import json
        from django.urls import reverse
        self.client.login(username="inspector_otk", password="password123")
        submit_url = reverse('control:api_submit')

        # 1. Standart (yumshoq) rejimda: barcha operatsiyalar skanerlanmagan bo'lsa ham qabul qilinadi
        setting = ControlSetting.get_settings()
        setting.require_all_operations_scanned = False
        setting.save()

        res_soft = self.client.post(
            submit_url,
            data=json.dumps({
                'box_id': self.box.id,
                'mode': 'INITIAL',
                'total_qty': 50,
                'second_sort_qty': 0,
                'repair_qty': 0
            }),
            content_type='application/json'
        )
        self.assertEqual(res_soft.status_code, 200)

        # Qutini qayta tekshiruv uchun ochamiz
        self.box.is_controlled = False
        self.box.save()

        # 2. Qat'iy rejim yoqilganda: egasi yo'q operatsiya (Tugma qadash) bo'lganda tasdiqlash bloklanishi shart!
        setting.require_all_operations_scanned = True
        setting.save()

        res = self.client.post(
            submit_url,
            data=json.dumps({
                'box_id': self.box.id,
                'mode': 'INITIAL',
                'total_qty': 50,
                'second_sort_qty': 0,
                'repair_qty': 0
            }),
            content_type='application/json'
        )
        self.assertEqual(res.status_code, 400)
        data = res.json()
        self.assertEqual(data['status'], 'UNSCANNED_OPERATIONS')
        self.assertIn("Tugma qadash", data['message'])
        self.assertIn("hech qaysi tikuvchini ayblab bo'lmaydi", data['message'])

        # Quti yopilmaganligini tekshirish
        self.box.refresh_from_db()
        self.assertFalse(self.box.is_controlled)

    def test_submit_success_when_all_operations_scanned(self):
        import json
        from django.urls import reverse
        self.client.login(username="inspector_otk", password="password123")
        submit_url = reverse('control:api_submit')

        # 2-operatsiyani ham tikuvchi skaner qildi
        self.t2.status = Ticket.Status.SCANNED
        self.t2.worker = self.worker2
        self.t2.scanned_at = timezone.now()
        self.t2.save()

        # Endi tasdiqlash va real sonni to'g'irlash (masalan 48 dona, 1 ta 2-sort)
        res = self.client.post(
            submit_url,
            data=json.dumps({
                'box_id': self.box.id,
                'mode': 'INITIAL',
                'total_qty': 48,
                'second_sort_qty': 1,
                'repair_qty': 0
            }),
            content_type='application/json'
        )
        self.assertEqual(res.status_code, 200)
        data = res.json()
        self.assertEqual(data['status'], 'OK')
        self.assertTrue(data['is_closed'])

        self.box.refresh_from_db()
        self.assertTrue(self.box.is_controlled)
        # box.quantity stiker/meto asl soni (50) bo'lib qoladi; OTK sanog'i (48) va -2 farq controlled_* da saqlanadi
        self.assertEqual(self.box.quantity, 50)
        self.assertEqual(self.box.controlled_first_sort_qty, 47)
        self.assertEqual(self.box.controlled_second_sort_qty, 1)
        self.assertEqual(self.box.status, Box.Status.COMPLETED)
        from production.models import BoxQualityInspectionLog
        log = BoxQualityInspectionLog.objects.filter(box=self.box).latest('id')
        self.assertEqual(log.inspected_qty, 48)

    def test_lookup_includes_defect_reasons(self):
        from django.urls import reverse
        self.client.login(username="inspector_otk", password="password123")
        lookup_url = reverse('control:api_lookup')

        res = self.client.get(f"{lookup_url}?code=CONTROL:A9-777")
        self.assertEqual(res.status_code, 200)
        data = res.json()
        self.assertIn('defect_reasons', data['box'])
        self.assertTrue(len(data['box']['defect_reasons']) > 0)
        reasons_names = [r['name'] for r in data['box']['defect_reasons']]
        self.assertTrue(any("Mato" in name for name in reasons_names))

    def test_submit_with_defect_details_recorded_in_notes(self):
        import json
        from django.urls import reverse
        from production.models import BoxQualityInspectionLog
        self.client.login(username="inspector_otk", password="password123")
        submit_url = reverse('control:api_submit')

        # Tickets scanned
        self.t1.status = Ticket.Status.SCANNED
        self.t1.worker = self.worker1
        self.t1.save()
        self.t2.status = Ticket.Status.SCANNED
        self.t2.worker = self.worker2
        self.t2.save()

        # Submit 2-sort with defect reasons
        res = self.client.post(
            submit_url,
            data=json.dumps({
                'box_id': self.box.id,
                'mode': 'INITIAL',
                'total_qty': 50,
                'second_sort_qty': 2,
                'repair_qty': 3,
                'defect_details': [
                    {
                        'item_number': 1,
                        'operation_ids': [self.t1.id],
                        'operation_names': ["Bichish tekshiruvi"],
                        'workers': ["Zuhra Karimova"],
                        'reason_ids': [1],
                        'reason_names': ["Mato rangida dog' yoki yog' izlari"],
                        'notes': "Old cho'ntak yonida dog'"
                    },
                    {
                        'item_number': 2,
                        'operation_ids': [],
                        'operation_names': [],
                        'workers': [],
                        'reason_ids': [2],
                        'reason_names': ["Mato ignadan yoki pichoqdan teshilgan"],
                        'notes': ""
                    }
                ],
                'repair_details': [
                    {
                        'item_number': 1,
                        'operation_ids': [self.t2.id],
                        'operation_names': ["Tugma qadash"],
                        'workers': ["Fotima Karimova"],
                        'notes': "Tugma qiyshiq"
                    }
                ]
            }),
            content_type='application/json'
        )
        self.assertEqual(res.status_code, 200)
        data = res.json()
        self.assertEqual(data['status'], 'OK')
        self.assertFalse(data['is_closed']) # repair_qty=3, so not closed

        # Check inspection log
        log = BoxQualityInspectionLog.objects.filter(box=self.box).latest('created_at')
        self.assertEqual(log.first_sort_qty, 45) # 50 - 2 - 3
        self.assertEqual(log.second_sort_qty, 2)
        self.assertEqual(log.repair_qty, 3)
        self.assertIn("--- 2-SORT SABABLARI ---", log.notes)
        self.assertIn("Mato rangida dog'", log.notes)
        self.assertIn("Bichish tekshiruvi", log.notes)
        self.assertIn("Zuhra Karimova", log.notes)
        self.assertIn("Mato ignadan yoki pichoqdan teshilgan", log.notes)
        self.assertIn("--- TA'MIR OPERATSIYALARI ---", log.notes)
        self.assertIn("Tugma qadash", log.notes)
        self.assertIn("Fotima Karimova", log.notes)
        self.assertIn("Tugma qiyshiq", log.notes)

    def test_repair_return_cycle_until_closed_and_completed_mode(self):
        import json
        from django.urls import reverse
        from production.models import BoxQualityInspectionLog
        self.client.login(username="inspector_otk", password="password123")
        lookup_url = reverse('control:api_lookup')
        submit_url = reverse('control:api_submit')

        # 1. Quti ta'mirda (3 dona ta'mirda)
        self.box.quantity = 50
        self.box.controlled_first_sort_qty = 45
        self.box.controlled_second_sort_qty = 2
        self.box.controlled_repair_qty = 3
        self.box.is_controlled = False
        self.box.status = Box.Status.IN_PROGRESS
        self.box.save()

        # Lookup REPAIR_RETURN rejimini qaytaradi
        res_lookup = self.client.get(f"{lookup_url}?code=CONTROL:A9-777")
        self.assertEqual(res_lookup.status_code, 200)
        data_lookup = res_lookup.json()
        self.assertEqual(data_lookup['box']['mode'], 'REPAIR_RETURN')
        self.assertEqual(data_lookup['box']['controlled_repair_qty'], 3)

        # 2. 1-marta ta'mirdan qaytish: 3 tadan 1 ta tuzaldi, 1 ta 2-sort, 1 ta qayta ta'mir
        res_sub1 = self.client.post(
            submit_url,
            data=json.dumps({
                'box_id': self.box.id,
                'mode': 'REPAIR_RETURN',
                'second_sort_qty': 1,
                'repair_qty': 1,
                'defect_details': [{
                    'item_number': 1,
                    'operation_names': ["Tugma qadash"],
                    'reason_names': ["Mato ignadan yoki pichoqdan teshilgan"],
                    'workers': ["Fotima Karimova"],
                    'notes': "Tuzatib bo'lmadi"
                }],
                'repair_details': [{
                    'item_number': 1,
                    'operation_names': ["Bichish tekshiruvi"],
                    'workers': ["Zuhra Karimova"],
                    'notes': "Qayta tikish kerak"
                }]
            }),
            content_type='application/json'
        )
        self.assertEqual(res_sub1.status_code, 200)
        data_sub1 = res_sub1.json()
        self.assertFalse(data_sub1['is_closed'])
        self.assertEqual(data_sub1['repair_qty'], 1)

        self.box.refresh_from_db()
        self.assertFalse(self.box.is_controlled)
        self.assertEqual(self.box.controlled_first_sort_qty, 46) # 45 + 1 tuzaldi
        self.assertEqual(self.box.controlled_second_sort_qty, 3) # 2 + 1 nuqson
        self.assertEqual(self.box.controlled_repair_qty, 1)

        # Jurnal yozuvlarini tekshirish
        log1 = BoxQualityInspectionLog.objects.filter(box=self.box).latest('created_at')
        self.assertEqual(log1.action_type, BoxQualityInspectionLog.ActionType.REPAIR_RETURN)
        self.assertIn("--- TA'MIRDAN 2-SORTGA O'TGANLAR ---", log1.notes)
        self.assertIn("--- QAYTA TA'MIRGA YUBORILGANLAR ---", log1.notes)

        # 3. 2-marta ta'mirdan qaytish: oxirgi 1 dona ham tuzaldi (0 nuqson, 0 ta'mir)
        res_sub2 = self.client.post(
            submit_url,
            data=json.dumps({
                'box_id': self.box.id,
                'mode': 'REPAIR_RETURN',
                'second_sort_qty': 0,
                'repair_qty': 0,
            }),
            content_type='application/json'
        )
        self.assertEqual(res_sub2.status_code, 200)
        data_sub2 = res_sub2.json()
        self.assertTrue(data_sub2['is_closed'])
        self.assertEqual(data_sub2['repair_qty'], 0)

        self.box.refresh_from_db()
        self.assertTrue(self.box.is_controlled)
        self.assertEqual(self.box.status, Box.Status.COMPLETED)
        self.assertEqual(self.box.controlled_first_sort_qty, 47) # 46 + 1 = 47
        self.assertEqual(self.box.controlled_second_sort_qty, 3)
        self.assertEqual(self.box.controlled_repair_qty, 0)
        self.assertEqual(self.box.controlled_first_sort_qty + self.box.controlled_second_sort_qty, 50)

        # 4. Yopilgan qutini qayta skanerlaganda COMPLETED rejimida chiqadi
        res_lookup2 = self.client.get(f"{lookup_url}?code=CONTROL:A9-777")
        self.assertEqual(res_lookup2.status_code, 200)
        data_lookup2 = res_lookup2.json()
        self.assertEqual(data_lookup2['box']['mode'], 'COMPLETED')

    def test_operator_shift_identification_and_exit_flow(self):
        import json
        from django.urls import reverse
        from accounts.models import Worker, User

        self.client.login(username="inspector_otk", password="password123")
        control_home_url = reverse('production:control_home')
        identify_url = reverse('control:api_identify_operator')
        logout_op_url = reverse('control:api_logout_operator')
        root_logout_url = reverse('root_logout')

        # 1. Dastlab xodimsiz sahifa ochiladi
        res_init = self.client.get(control_home_url)
        self.assertEqual(res_init.status_code, 200)
        self.assertIsNone(res_init.context['active_operator'])
        self.assertContains(res_init, 'start-shift-screen')
        self.assertContains(res_init, "KUNLIK SMENANI BOSHLASH")
        self.assertContains(res_init, "ISHNI BOSHLASH")

        # 2. Xodim birkasini skaner qilish (Identify operator)
        w_user = User.objects.create_user(username="worker_otk_op", password="pass", first_name="Nodir", last_name="Karimov")
        worker = Worker.objects.create(worker_id="W-105", user=w_user, first_name="Nodir", last_name="Karimov")

        res_id = self.client.post(
            identify_url,
            data=json.dumps({'code': 'WORKER:W-105'}),
            content_type='application/json'
        )
        self.assertEqual(res_id.status_code, 200)
        data_id = res_id.json()
        self.assertEqual(data_id['status'], 'OK')
        self.assertEqual(data_id['operator']['worker_id'], 'W-105')
        self.assertEqual(data_id['operator']['full_name'], 'Nodir Karimov')

        # 3. Sahifada endi xodim faol ko'rinadi
        res_active = self.client.get(control_home_url)
        self.assertEqual(res_active.status_code, 200)
        self.assertIsNotNone(res_active.context['active_operator'])
        self.assertEqual(res_active.context['active_operator']['worker_id'], 'W-105')
        self.assertContains(res_active, 'ID: W-105')
        self.assertContains(res_active, 'Nodir Karimov')
        self.assertContains(res_active, 'btn-header-logout')

        # 4. Chiqish (Exit / Logout Operator) API chaqirilganda
        res_logout = self.client.post(logout_op_url)
        self.assertEqual(res_logout.status_code, 200)
        data_logout = res_logout.json()
        self.assertEqual(data_logout['status'], 'OK')

        # 5. Chiqishdan keyin tekshiruv: xodim sessiyasi bo'shagan, lekin planshet akkaunti tizimda qolgan
        res_after = self.client.get(control_home_url)
        self.assertEqual(res_after.status_code, 200)
        self.assertIsNone(res_after.context['active_operator'])
        self.assertEqual(res_after.context['inspector'].username, "inspector_otk")
        self.assertContains(res_after, 'start-shift-screen')

        # 6. To'liq tizimdan chiqish (root_logout)
        res_root = self.client.get(root_logout_url)
        self.assertEqual(res_root.status_code, 302)
        res_unauth = self.client.get(control_home_url)
        self.assertEqual(res_unauth.status_code, 302)


class SewingStatisticsFeatureTest(TestCase):
    def setUp(self):
        self.superadmin = User.objects.create_user(
            username="superadmin_stat",
            password="password123",
            role=User.Role.SUPER_ADMIN
        )
        self.manager = User.objects.create_user(
            username="manager_stat",
            password="password123",
            role=User.Role.MANAGER
        )
        self.cutter = User.objects.create_user(
            username="cutter_stat",
            password="password123",
            role=User.Role.CUTTER
        )
        self.customer = Customer.objects.create(name="Stat Customer LLC")
        self.model = ProductModel.objects.create(name="Stat Model")
        self.article = Article.objects.create(
            code="STAT-ART-01",
            name="Polo Shirt Stat",
            model=self.model,
            daily_norm=200
        )
        # Operations: Op1 (Tikuv), Op2 (Dazmol)
        self.op1 = Operation.objects.create(name="Bichim Tikish", code="OP_TIK_01")
        self.op2 = Operation.objects.create(name="DAZMOL", code="OP_DAZMOL_01")   # yakuniy dazmol faqat aynan "DAZMOL"
        self.ao1 = ArticleOperation.objects.create(article=self.article, operation=self.op1, sequence=1, price_per_unit=500)
        self.ao2 = ArticleOperation.objects.create(article=self.article, operation=self.op2, sequence=2, price_per_unit=300)

        # Worker
        self.worker = Worker.objects.create(first_name="Malika", last_name="Tikuvchi", worker_id="999111")

        # Order & OrderItem
        self.order = Order.objects.create(order_number="ORD-STAT-001", customer=self.customer, client_name=self.customer.name, status=Order.Status.IN_PROGRESS)
        self.item = OrderItem.objects.create(order=self.order, article=self.article, quantity=100)
        self.size_m = OrderItemSize.objects.create(order_item=self.item, size_name="M", planned_quantity=60)
        self.size_l = OrderItemSize.objects.create(order_item=self.item, size_name="L", planned_quantity=40)

        # Boxes for Size M:
        # Box 1: 30 qty, 1 ticket scanned (sewing entered, not dazmol, not controlled)
        self.box1 = Box.objects.create(
            order=self.order,
            article=self.article,
            razmer="M",
            box_number=1,
            box_code="STAT-BX-01",
            quantity=30,
            pastal_number="P-STAT-1"
        )
        self.t1_1 = Ticket.objects.create(box=self.box1, article_operation=self.ao1, quantity=30, price_per_unit=500, worker=self.worker, status=Ticket.Status.SCANNED, screen_number=2, scanned_at=timezone.now())
        self.t1_2 = Ticket.objects.create(box=self.box1, article_operation=self.ao2, quantity=30, price_per_unit=300, status=Ticket.Status.PENDING)

        # Box 2: 30 qty, 2 tickets scanned (both Op1 and Op2 Dazmol scanned -> waiting control)
        self.box2 = Box.objects.create(
            order=self.order,
            article=self.article,
            razmer="M",
            box_number=2,
            box_code="STAT-BX-02",
            quantity=30,
            pastal_number="P-STAT-1"
        )
        self.t2_1 = Ticket.objects.create(box=self.box2, article_operation=self.ao1, quantity=30, price_per_unit=500, worker=self.worker, status=Ticket.Status.SCANNED, screen_number=2, scanned_at=timezone.now())
        self.t2_2 = Ticket.objects.create(box=self.box2, article_operation=self.ao2, quantity=30, price_per_unit=300, worker=self.worker, status=Ticket.Status.SCANNED, screen_number=3, scanned_at=timezone.now())

        # Box 3 for Size L: 40 qty, fully controlled (1-sort 38, 2-sort 2)
        self.box3 = Box.objects.create(
            order=self.order,
            article=self.article,
            razmer="L",
            box_number=3,
            box_code="STAT-BX-03",
            quantity=40,
            pastal_number="P-STAT-2",
            is_controlled=True,
            controlled_first_sort_qty=38,
            controlled_second_sort_qty=2,
            controlled_by=self.superadmin,
            controlled_at=timezone.now(),
            status=Box.Status.COMPLETED
        )
        self.t3_1 = Ticket.objects.create(box=self.box3, article_operation=self.ao1, quantity=40, price_per_unit=500, worker=self.worker, status=Ticket.Status.SCANNED, screen_number=1, scanned_at=timezone.now())
        self.t3_2 = Ticket.objects.create(box=self.box3, article_operation=self.ao2, quantity=40, price_per_unit=300, worker=self.worker, status=Ticket.Status.SCANNED, screen_number=1, scanned_at=timezone.now())

    def test_permission_denied_for_regular_and_anonymous(self):
        # Anonymous user redirected to login
        res_anon = self.client.get(reverse('production:sewing_statistics_orders'))
        self.assertEqual(res_anon.status_code, 302)

        # Cutter redirected
        self.client.login(username="cutter_stat", password="password123")
        res_cutter = self.client.get(reverse('production:sewing_statistics_orders'))
        self.assertEqual(res_cutter.status_code, 302)

        # Menejer endi faqat "Managerlar NEW" bo'limini ko'radi (egasi qarori 2026-11-11)
        self.client.login(username="manager_stat", password="password123")
        res_mgr = self.client.get(reverse('production:sewing_statistics_orders'))
        self.assertRedirects(res_mgr, reverse('managers_new:order_list'), fetch_redirect_response=False)

        # Superadmin allowed
        self.client.login(username="superadmin_stat", password="password123")
        res_admin = self.client.get(reverse('production:sewing_statistics_orders'))
        self.assertEqual(res_admin.status_code, 200)

    def test_sewing_statistics_orders_view_kpis(self):
        self.client.login(username="superadmin_stat", password="password123")
        url = reverse('production:sewing_statistics_orders')
        res = self.client.get(url)
        self.assertEqual(res.status_code, 200)
        self.assertContains(res, "ORD-STAT-001")
        self.assertContains(res, "Stat Customer LLC")

        # Context KPI checks
        kpis = res.context['overall_kpis']
        self.assertEqual(kpis['total_orders'], 1)
        self.assertEqual(kpis['total_planned'], 100) # 60 M + 40 L
        self.assertEqual(kpis['total_boxed'], 100)   # 30 + 30 + 40
        self.assertEqual(kpis['total_entered_sewing'], 100) # all 3 boxes have >=1 scanned ticket
        self.assertEqual(kpis['total_dazmol'], 70)   # box2 (30) + box3 (40)
        self.assertEqual(kpis['total_waiting_control'], 30) # box2 is 100% scanned but not yet controlled
        self.assertEqual(kpis['total_first_sort'], 38)
        self.assertEqual(kpis['total_second_sort'], 2)

    def test_sewing_statistics_order_models_view(self):
        self.client.login(username="superadmin_stat", password="password123")
        url = reverse('production:sewing_statistics_order_models', kwargs={'order_id': self.order.id})
        res = self.client.get(url)
        self.assertEqual(res.status_code, 200)
        self.assertContains(res, "STAT-ART-01")
        self.assertContains(res, "Polo Shirt Stat")

        models_data = res.context['models_data']
        self.assertEqual(len(models_data), 1)
        m0 = models_data[0]
        self.assertEqual(m0['planned_qty'], 100)
        self.assertEqual(m0['entered_sewing_qty'], 100)
        self.assertEqual(m0['dazmol_qty'], 70)
        self.assertEqual(m0['waiting_control_qty'], 30)
        self.assertEqual(m0['first_sort_qty'], 38)
        self.assertEqual(m0['second_sort_qty'], 2)

    def test_sewing_statistics_model_detail_view(self):
        self.client.login(username="superadmin_stat", password="password123")
        url = reverse('production:sewing_statistics_model_detail', kwargs={'order_id': self.order.id, 'order_item_id': self.item.id})
        res = self.client.get(url)
        self.assertEqual(res.status_code, 200)
        self.assertContains(res, "STAT-ART-01")

        sizes = res.context['sizes_breakdown']
        self.assertEqual(len(sizes), 2)

        # Find Size M and Size L
        size_m_data = next(s for s in sizes if s['size_name'] == 'M')
        self.assertEqual(size_m_data['planned_qty'], 60)
        self.assertEqual(size_m_data['total_boxed_qty'], 60) # 2 boxes * 30
        self.assertEqual(size_m_data['entered_sewing_qty'], 60)
        self.assertEqual(size_m_data['dazmol_qty'], 30)      # only box2 reached dazmol
        self.assertEqual(size_m_data['waiting_control_qty'], 30) # box2 is waiting control
        self.assertEqual(size_m_data['first_sort_qty'], 0)

        size_l_data = next(s for s in sizes if s['size_name'] == 'L')
        self.assertEqual(size_l_data['planned_qty'], 40)
        self.assertEqual(size_l_data['entered_sewing_qty'], 40)
        self.assertEqual(size_l_data['dazmol_qty'], 40)
        self.assertEqual(size_l_data['waiting_control_qty'], 0)
        self.assertEqual(size_l_data['first_sort_qty'], 38)
        self.assertEqual(size_l_data['second_sort_qty'], 2)

    def test_sewing_statistics_model_detail_shows_boxed_real_qty_next_to_cut(self):
        """Kesimchi 60 dona kiritgan, OTK bitta qutini 33 dona deb sanagan -> qutilarda 63 (+3)."""
        batch = CuttingBatch.objects.create(order_item=self.item, batch_number=901, pastal_code='BX-901')
        CuttingBatchItem.objects.create(batch=batch, order_item_size=self.size_m, quantity=60, real_quantity=60)
        Box.objects.filter(pk=self.box2.pk).update(quantity=33)

        self.client.login(username="superadmin_stat", password="password123")
        url = reverse('production:sewing_statistics_model_detail', kwargs={'order_id': self.order.id, 'order_item_id': self.item.id})
        res = self.client.get(url)
        self.assertEqual(res.status_code, 200)

        size_m = next(s for s in res.context['sizes_breakdown'] if s['size_name'] == 'M')
        self.assertEqual((size_m['cut_total'], size_m['meto_qty'], size_m['total_boxed_qty'], size_m['boxed_diff']), (60, 60, 63, 3))
        totals = res.context['model_totals']
        self.assertEqual((totals['cut_total'], totals['boxed'], totals['boxed_diff']), (100, 103, 3))
        self.assertContains(res, 'Qutilarda:')
        self.assertContains(res, 'Kesim / Qutida')

    def test_sewing_statistics_model_detail_date_progression(self):
        from datetime import timedelta
        self.client.login(username="superadmin_stat", password="password123")
        base_url = reverse('production:sewing_statistics_model_detail', kwargs={'order_id': self.order.id, 'order_item_id': self.item.id})

        today = timezone.localdate()
        today_str = today.strftime('%Y-%m-%d')
        tomorrow_str = (today + timedelta(days=1)).strftime('%Y-%m-%d')
        yesterday_str = (today - timedelta(days=1)).strftime('%Y-%m-%d')

        # 1. Bugungi sana bo'yicha: barcha bajarilgan ishlar today (shu kunda)
        res_today = self.client.get(f"{base_url}?date={today_str}")
        self.assertEqual(res_today.status_code, 200)
        self.assertContains(res_today, "Hisob formulasi")
        self.assertContains(res_today, "Sana hisoboti")

        mt_today = res_today.context['model_totals']
        self.assertEqual(mt_today['planned'], 100)
        self.assertEqual(mt_today['cut_prior'], 0)
        self.assertEqual(mt_today['cut_today'], 100)
        self.assertEqual(mt_today['cut_total'], 100)
        self.assertEqual(mt_today['sewing_prior'], 0)
        self.assertEqual(mt_today['sewing_today'], 100)
        self.assertEqual(mt_today['sewing_total'], 100)
        self.assertEqual(mt_today['dazmol_prior'], 0)
        self.assertEqual(mt_today['dazmol_today'], 70)
        self.assertEqual(mt_today['dazmol_total'], 70)
        self.assertEqual(mt_today['first_sort_prior'], 0)
        self.assertEqual(mt_today['first_sort_today'], 38)
        self.assertEqual(mt_today['first_sort_total'], 38)

        # 2. Ertangi sana bo'yicha: bugungi ishlar prior (oldingi) bo'ladi, bugun yangi qo'shilmagan (today=0)
        res_tomorrow = self.client.get(f"{base_url}?date={tomorrow_str}")
        self.assertEqual(res_tomorrow.status_code, 200)
        mt_tomorrow = res_tomorrow.context['model_totals']
        self.assertEqual(mt_tomorrow['cut_prior'], 100)
        self.assertEqual(mt_tomorrow['cut_today'], 0)
        self.assertEqual(mt_tomorrow['cut_total'], 100)
        self.assertEqual(mt_tomorrow['sewing_prior'], 100)
        self.assertEqual(mt_tomorrow['sewing_today'], 0)
        self.assertEqual(mt_tomorrow['sewing_total'], 100)
        self.assertEqual(mt_tomorrow['dazmol_prior'], 70)
        self.assertEqual(mt_tomorrow['dazmol_today'], 0)
        self.assertEqual(mt_tomorrow['dazmol_total'], 70)
        self.assertEqual(mt_tomorrow['first_sort_prior'], 38)
        self.assertEqual(mt_tomorrow['first_sort_today'], 0)
        self.assertEqual(mt_tomorrow['first_sort_total'], 38)

        # 3. Kechagi sana bo'yicha: hali hech qanday ish boshlanmagan (hamma qiymatlar 0)
        res_yesterday = self.client.get(f"{base_url}?date={yesterday_str}")
        self.assertEqual(res_yesterday.status_code, 200)
        mt_yesterday = res_yesterday.context['model_totals']
        self.assertEqual(mt_yesterday['cut_prior'], 0)
        self.assertEqual(mt_yesterday['cut_today'], 0)
        self.assertEqual(mt_yesterday['cut_total'], 0)
        self.assertEqual(mt_yesterday['sewing_prior'], 0)
        self.assertEqual(mt_yesterday['sewing_today'], 0)
        self.assertEqual(mt_yesterday['sewing_total'], 0)
        self.assertEqual(mt_yesterday['dazmol_prior'], 0)
        self.assertEqual(mt_yesterday['dazmol_today'], 0)
        self.assertEqual(mt_yesterday['dazmol_total'], 0)
        self.assertEqual(mt_yesterday['first_sort_prior'], 0)
        self.assertEqual(mt_yesterday['first_sort_today'], 0)
        self.assertEqual(mt_yesterday['first_sort_total'], 0)

    def test_sewing_statistics_model_detail_wip_patoks_breakdown(self):
        # box1 (M, 30) allaqachon K2 (screen=2) patogida tikuvda (pre-dazmol)
        # 1) K2 ga ta'mirdagi quti qo'shamiz (qty=20, controlled_repair_qty=6 -> 6 ta'mir WIP)
        box_rep = Box.objects.create(
            order=self.order, article=self.article, razmer="L", box_number=4,
            box_code="STAT-BX-04", quantity=20, pastal_number="P-STAT-4",
            controlled_first_sort_qty=14, controlled_repair_qty=6,
            controlled_by=self.superadmin, controlled_at=timezone.now(),
        )
        Ticket.objects.create(box=box_rep, article_operation=self.ao1, quantity=20, price_per_unit=500, worker=self.worker, status=Ticket.Status.SCANNED, screen_number=2, scanned_at=timezone.now())
        Ticket.objects.create(box=box_rep, article_operation=self.ao2, quantity=20, price_per_unit=300, worker=self.worker, status=Ticket.Status.SCANNED, screen_number=2, scanned_at=timezone.now())

        # 2) U4 (screen=17) patogiga assigned_screen orqali pre-dazmol quti (M, 45)
        box_u4 = Box.objects.create(
            order=self.order, article=self.article, razmer="M", box_number=5,
            box_code="STAT-BX-05", quantity=45, pastal_number="P-STAT-5",
            assigned_screen=17,
        )
        Ticket.objects.create(box=box_u4, article_operation=self.ao1, quantity=45, price_per_unit=500, worker=self.worker, status=Ticket.Status.SCANNED, screen_number=None, scanned_at=timezone.now())
        Ticket.objects.create(box=box_u4, article_operation=self.ao2, quantity=45, price_per_unit=300, status=Ticket.Status.PENDING)

        # 3) Hisobga kirmasligi kerak: kutayotgan (0 skan) va bekor qilingan (CANCELLED) qutilar
        box_wait = Box.objects.create(
            order=self.order, article=self.article, razmer="M", box_number=6,
            box_code="STAT-BX-06", quantity=25, pastal_number="P-STAT-6", assigned_screen=5,
        )
        Ticket.objects.create(box=box_wait, article_operation=self.ao1, quantity=25, price_per_unit=500, status=Ticket.Status.PENDING)
        Ticket.objects.create(box=box_wait, article_operation=self.ao2, quantity=25, price_per_unit=300, status=Ticket.Status.PENDING)

        box_cancelled = Box.objects.create(
            order=self.order, article=self.article, razmer="M", box_number=7,
            box_code="STAT-BX-07", quantity=50, pastal_number="P-STAT-7",
            assigned_screen=6, status=Box.Status.CANCELLED,
        )
        Ticket.objects.create(box=box_cancelled, article_operation=self.ao1, quantity=50, price_per_unit=500, worker=self.worker, status=Ticket.Status.SCANNED, screen_number=6, scanned_at=timezone.now())

        self.client.login(username="superadmin_stat", password="password123")
        url = reverse('production:sewing_statistics_model_detail', kwargs={'order_id': self.order.id, 'order_item_id': self.item.id})
        res = self.client.get(url)
        self.assertEqual(res.status_code, 200)

        mt = res.context['model_totals']
        self.assertEqual(mt['wip_patoks_count'], 2)
        self.assertEqual(mt['real_wip_sewing'], 81)
        self.assertEqual(mt['real_wip_sewing_boxes'], 3)

        patoks = mt['wip_patoks']
        self.assertEqual([p['patok_code'] for p in patoks], ['U4', 'K2'])

        u4, k2 = patoks[0], patoks[1]
        self.assertEqual((u4['branch_label'], u4['in_sewing_qty'], u4['in_repair_qty'], u4['total_wip_qty'], u4['total_wip_boxes']),
                         ('Uychi', 45, 0, 45, 1))
        self.assertEqual(u4['sizes_list'], [{'size': 'M', 'qty': 45}])
        self.assertEqual(u4['pastals'], ['P-STAT-5'])

        self.assertEqual((k2['branch_label'], k2['in_sewing_qty'], k2['in_repair_qty'], k2['total_wip_qty'], k2['total_wip_boxes']),
                         ('Koson', 30, 6, 36, 2))
        self.assertEqual(k2['sizes_list'], [{'size': 'M', 'qty': 30}, {'size': 'L', 'qty': 6}])
        self.assertEqual(k2['pastals'], ['P-STAT-1', 'P-STAT-4'])

        # Patoklar yig'indisi har doim model_totals.real_wip_sewing bilan aynan teng
        self.assertEqual(sum(p['total_wip_qty'] for p in patoks), mt['real_wip_sewing'])
        self.assertEqual(sum(p['total_wip_boxes'] for p in patoks), mt['real_wip_sewing_boxes'])
        self.assertEqual((mt['wip_branches']['koson_qty'], mt['wip_branches']['uychi_qty']), (36, 45))

        html = res.content.decode()
        self.assertIn('openWipPatoksModal()', html)
        self.assertIn('modal-wip-patoks', html)
        self.assertIn('U4', html)
        self.assertIn('K2', html)
        self.assertIn('Koson', html)
        self.assertIn('Uychi', html)

    def test_api_sewing_statistics_size_boxes_html_and_json(self):
        self.client.login(username="superadmin_stat", password="password123")
        url = reverse('production:api_sewing_statistics_size_boxes')

        # 1. HTML partial for Size M
        res_html = self.client.get(url, {'order_item_id': self.item.id, 'size_name': 'M'})
        self.assertEqual(res_html.status_code, 200)
        self.assertContains(res_html, "STAT-BX-01")
        self.assertContains(res_html, "STAT-BX-02")
        self.assertContains(res_html, "Malika Tikuvchi")
        self.assertContains(res_html, "Bichim Tikish")
        self.assertContains(res_html, "DAZMOL")
        self.assertContains(res_html, "OTK Kutmoqda") # box 2 has this badge

        # 2. JSON format for Size M
        res_json = self.client.get(url, {'order_item_id': self.item.id, 'size_name': 'M', 'format': 'json'})
        self.assertEqual(res_json.status_code, 200)
        data = res_json.json()
        self.assertEqual(data['status'], 'OK')
        self.assertEqual(data['size_name'], 'M')
        self.assertEqual(data['summary']['total_boxes'], 2)
        self.assertEqual(data['summary']['entered_sewing_boxes'], 2)
        self.assertEqual(data['summary']['passed_dazmol_boxes'], 1)
        self.assertEqual(data['summary']['waiting_control_boxes'], 1)

        # 3. HTML partial for Size L
        res_l = self.client.get(url, {'order_item_id': self.item.id, 'size_name': 'L'})
        self.assertEqual(res_l.status_code, 200)
        self.assertContains(res_l, "STAT-BX-03")
        self.assertContains(res_l, "1-sort: 38 ta")
        self.assertContains(res_l, "2-sort: 2 ta")

    def test_plan_user_role_and_permissions(self):
        plan_user = User.objects.create_user(
            username="planner_user",
            password="password123",
            role=User.Role.PLAN
        )
        self.client.login(username="planner_user", password="password123")

        # 1. Kunlik patoklar sahifasiga kirishga to'liq ruxsat (200 OK)
        res_daily = self.client.get(reverse('production:sewing_statistics_daily'))
        self.assertEqual(res_daily.status_code, 200)

        # 2. Zakazlar statistikasi sahifasiga (/sewing-statistics/) to'g'ridan-to'g'ri kirishga to'liq ruxsat (200 OK)
        res_orders = self.client.get(reverse('production:sewing_statistics_orders'))
        self.assertEqual(res_orders.status_code, 200)

        # 3. Middleware orqali boshqa bo'limlarga (/orders/, /terminal/) kirish qat'iy cheklanadi
        res_orders_list = self.client.get(reverse('production:order_list'))
        self.assertEqual(res_orders_list.status_code, 302)
        self.assertIn(reverse('production:sewing_statistics_daily'), res_orders_list.url)

    def test_sewing_statistics_daily_view_data(self):
        self.client.login(username="superadmin_stat", password="password123")
        url = reverse('production:sewing_statistics_daily')
        res = self.client.get(url)
        self.assertEqual(res.status_code, 200)

        self.assertIn('patoks_data', res.context)
        self.assertIn('kpis', res.context)

        patoks = res.context['patoks_data']
        # 1, 2, 3 ekranlarda bugun skanerlangan biletlar bor
        p_screens = {p['screen_number']: p for p in patoks}
        self.assertIn(1, p_screens)
        self.assertIn(2, p_screens)
        self.assertIn(3, p_screens)

        # K1-Patok (screen 1): box3 (40 dona) tikilgan va Dazmol (40 dona)
        k1 = p_screens[1]
        self.assertEqual(k1['patok_code'], 'K1')
        self.assertEqual(k1['patok_name'], 'K1-Patok')
        self.assertEqual(k1['dazmol_qty'], 40)
        self.assertEqual(k1['controlled_qty'], 40)
        self.assertEqual(k1['first_sort_qty'], 38)
        self.assertEqual(k1['second_sort_qty'], 2)

        # Modellar ro'yxati tekshiruvi (ORD-STAT-001 va Polo Shirt Stat)
        self.assertTrue(len(k1['models']) >= 1)
        m0 = k1['models'][0]
        self.assertEqual(m0['order_number'], 'ORD-STAT-001')
        self.assertEqual(m0['model_name'], 'Polo Shirt Stat')

        # Batafsil operatsiyalar ro'yxati (ism familiyasiz)
        self.assertTrue(len(k1['operations']) >= 2)
        op_names = [o['operation_name'] for o in k1['operations']]
        self.assertIn('Bichim Tikish', op_names)
        self.assertIn('DAZMOL', op_names)

        # Kunlik norma va bajarilish ko'rsatkichlari tekshiruvi
        self.assertGreater(k1['daily_norm'], 0)
        self.assertEqual(k1['completed_norm_units'], 40)
        self.assertGreater(k1['norm_percentage'], Decimal('0.0'))
        self.assertIn('total_planned_norm', res.context['kpis'])
        self.assertIn('total_completed_norm', res.context['kpis'])
        self.assertIn('avg_norm_pct', res.context['kpis'])

        # DailyPatokProgress bazaga snapshot saqlanganligini tekshirish
        progress = DailyPatokProgress.objects.filter(screen_number=1, patok_code='K1').first()
        self.assertIsNotNone(progress)
        self.assertEqual(progress.completed_units, 40)
        self.assertEqual(progress.dazmol_qty, 40)

    def test_api_sewing_statistics_daily_operations(self):
        self.client.login(username="superadmin_stat", password="password123")
        url = reverse('production:api_sewing_statistics_daily_operations')
        res = self.client.get(url, {'screen_number': 1})
        self.assertEqual(res.status_code, 200)
        data = res.json()
        self.assertEqual(data['status'], 'OK')
        self.assertEqual(data['patok_code'], 'K1')
        self.assertTrue(len(data['operations']) >= 2)
        self.assertTrue(data['total_units'] > 0)

    def test_calculate_pipeline_balance_and_variance_reconciliation(self):
        from production.sewing_statistics_views import calculate_pipeline_balance, get_dazmol_operation_ids_for_article

        # Box 1: 30 dona, tikimga kirgan, dazmoldan o'tmagan
        # Box 2: 30 dona, dazmoldan o'tgan, 100% tikilgan -> kontrolda kutmoqda
        # Box 3: 40 dona, kontroldan o'tgan -> 38 ta 1-sort, 2 ta 2-sort (jami 40 ta yopilgan)

        # Yangi Box 4: 50 dona, dazmoldan o'tgan, lekin ticket 1 ta pending -> kontrolgacha yetib bormagan (oraliqda)
        box4 = Box.objects.create(
            order=self.order,
            article=self.article,
            razmer="XL",
            box_number=4,
            box_code="STAT-BX-04",
            quantity=50
        )
        Ticket.objects.create(box=box4, article_operation=self.ao1, quantity=50, price_per_unit=500, worker=self.worker, status=Ticket.Status.SCANNED, screen_number=10, scanned_at=timezone.now())
        Ticket.objects.create(box=box4, article_operation=self.ao2, quantity=50, price_per_unit=300, worker=self.worker, status=Ticket.Status.SCANNED, screen_number=10, scanned_at=timezone.now())
        # Op 3: pending operatsiya (dazmol o'tgan, lekin kontrolga hali yetmagan)
        op3 = Operation.objects.create(name="Upakovka Oldi", code="OP_UPAK_01")
        ao3 = ArticleOperation.objects.create(article=self.article, operation=op3, sequence=3, price_per_unit=200)
        Ticket.objects.create(box=box4, article_operation=ao3, quantity=50, price_per_unit=200, status=Ticket.Status.PENDING)

        dazmol_ids = get_dazmol_operation_ids_for_article(self.article)
        balance = calculate_pipeline_balance([self.box1, self.box2, self.box3, box4], planned_qty=150, cut_qty=150, dazmol_ao_ids=dazmol_ids)

        # 1. Kesim: 150 ta
        self.assertEqual(balance['cut_qty'], 150)
        # 2. Tikimga kirgan: 150 ta (barcha 4 ta qutida stiker urilgan)
        self.assertEqual(balance['entered_sewing_qty'], 150)
        # 3. Dazmolgacha bo'lgan tikuvdagi ishlar: Box 1 (30 ta)
        self.assertEqual(balance['in_sewing_pre_dazmol_qty'], 30)
        # 4. Hozir Patokda (Real WIP): in_sewing_pre_dazmol (30) + in_repair (0) = 30 ta
        self.assertEqual(balance['real_wip_sewing_qty'], 30)
        # 5. Dazmoldan o'tdi: Box 2 (30) + Box 3 (40) + Box 4 (50) = 120 ta
        self.assertEqual(balance['dazmol_qty'], 120)
        # Tikuv sexi balansi saqlanishi: Tikimga kirgan (150) = Dazmolgacha qolgan (30) + Dazmoldan o'tgan (120)
        self.assertEqual(balance['entered_sewing_qty'], balance['in_sewing_pre_dazmol_qty'] + balance['dazmol_qty'])

        # 6. OTK kutmoqda (Jami): Box 2 (30 ta) + Box 4 (50 ta) = 80 ta
        self.assertEqual(balance['waiting_control_qty'], 80)
        self.assertEqual(balance['waiting_control_boxes'], 2)
        # 6a. OTKga tayyor (100% stikeri urilgan - OTKchi javobgar): Box 2 (30 ta)
        self.assertEqual(balance['waiting_control_ready_qty'], 30)
        self.assertEqual(balance['waiting_control_ready_boxes'], 1)
        # 6b. Stikeri chala (oraliq stikeri qolib ketgan - Tikuvchi javobgar): Box 4 (50 ta)
        self.assertEqual(balance['waiting_control_missing_ops_qty'], 50)
        self.assertEqual(balance['waiting_control_missing_ops_boxes'], 1)
        self.assertEqual(balance['unreached_control_qty'], 50)

        # 7. Controldan o'tib yopilgan: Box 3 (1-sort: 38, 2-sort: 2)
        self.assertEqual(balance['controlled_boxes_count'], 1)
        self.assertEqual(balance['first_sort_qty'], 38)
        self.assertEqual(balance['second_sort_qty'], 2)
        self.assertEqual(balance['total_closed_qty'], 40)
        # OTK stoli balansi saqlanishi: Dazmoldan o'tgan (120) = OTK kutmoqda (80) + Yopilgan (40) + Ta'mir (0)
        self.assertEqual(balance['dazmol_qty'], balance['waiting_control_qty'] + balance['total_closed_qty'] + balance['in_repair_qty'])

        # 8. Farq (Variance): nominal 40, actual 40 -> 0
        self.assertEqual(balance['net_variance'], 0)

    def test_repair_monitoring_and_cycles_and_10_percent_warning(self):
        from production.models import BoxQualityInspectionLog
        from production.sewing_statistics_views import calculate_pipeline_balance, get_patoks_scrap_and_warning_report

        # Box 5 yaratish: 50 dona, 10 dona ta'mirga ketgan
        box5 = Box.objects.create(
            order=self.order,
            article=self.article,
            razmer="XXL",
            box_number=5,
            box_code="STAT-BX-05",
            quantity=50,
            controlled_repair_qty=10,
            controlled_first_sort_qty=35,
            controlled_second_sort_qty=5
        )
        Ticket.objects.create(box=box5, article_operation=self.ao1, quantity=50, price_per_unit=500, worker=self.worker, status=Ticket.Status.SCANNED, screen_number=10, scanned_at=timezone.now())

        # 1-marta ta'mirga borgan log
        log1 = BoxQualityInspectionLog.objects.create(
            box=box5,
            inspector=self.superadmin,
            action_type=BoxQualityInspectionLog.ActionType.INITIAL,
            inspected_qty=50,
            first_sort_qty=35,
            second_sort_qty=5,
            repair_qty=10,
            notes="Nuqson: Yeng choki qiyshiq"
        )

        # 2-marta ta'mirdan qaytib, qayta ta'mirga tushgan log (Re-repair)
        log2 = BoxQualityInspectionLog.objects.create(
            box=box5,
            inspector=self.superadmin,
            action_type=BoxQualityInspectionLog.ActionType.REPAIR_RETURN,
            inspected_qty=10,
            first_sort_qty=0,
            second_sort_qty=2,
            repair_qty=8,
            notes="Qayta ta'mir: Yoqa choki ochilib ketgan"
        )

        # Patoklar hisoboti (Oxirgi 7 kunlik)
        report = get_patoks_scrap_and_warning_report(time_filter='week', order_id=self.order.id)
        report_list = report['report_list']
        self.assertTrue(len(report_list) >= 1)

        # Patok 10 (K10) ni tekshirish
        p10 = next((p for p in report_list if p['patok_code'] == 'K10'), None)
        self.assertIsNotNone(p10)
        self.assertEqual(p10['patok_name'], "K10-Patok")
        self.assertEqual(p10['first_sort_qty'], 35)
        # second_sort_qty: 5 (birlamchi) + 2 (ta'mir qaytishidagi) = 7 ta
        self.assertEqual(p10['second_sort_qty'], 7)
        # total evaluated: 35 + 7 = 42 ta
        # brak foizi: 7 / 42 * 100 = 16.7% (>= 10.0%) -> Ogohlantirish chiqishi shart!
        self.assertGreaterEqual(p10['brak_rate_pct'], 10.0)
        self.assertTrue(p10['is_warning'])
        self.assertTrue(report['has_any_warning'])

    def test_sewing_statistics_repairs_view_and_filters(self):
        from production.models import BoxQualityInspectionLog

        # Ta'mirdagi quti yaratish
        box_rep = Box.objects.create(
            order=self.order,
            article=self.article,
            razmer="S",
            box_number=6,
            box_code="STAT-BX-REP-01",
            quantity=40,
            controlled_repair_qty=6
        )
        Ticket.objects.create(box=box_rep, article_operation=self.ao1, quantity=40, price_per_unit=500, worker=self.worker, status=Ticket.Status.SCANNED, screen_number=10, scanned_at=timezone.now())

        BoxQualityInspectionLog.objects.create(
            box=box_rep,
            inspector=self.superadmin,
            action_type=BoxQualityInspectionLog.ActionType.INITIAL,
            inspected_qty=40,
            first_sort_qty=30,
            second_sort_qty=4,
            repair_qty=6,
            notes="Ta'mir operatsiyasi: Yoqa tikish"
        )

        self.client.login(username="superadmin_stat", password="password123")
        url = reverse('production:sewing_statistics_repairs')

        # 1. Bosh sahifa (active repairs)
        res = self.client.get(url)
        self.assertEqual(res.status_code, 200)
        self.assertIn("Ta'mir Jarayoni", res.content.decode('utf-8'))
        self.assertContains(res, "STAT-BX-REP-01")
        self.assertContains(res, "Yoqa tikish")
        self.assertContains(res, "K10-Patok")

        # 2. Context KPI lari
        self.assertGreaterEqual(res.context['active_repair_boxes_count'], 1)
        self.assertGreaterEqual(res.context['active_repair_units_count'], 6)

        # 3. Status filter: resolved
        res_resolved = self.client.get(url, {'status': 'resolved'})
        self.assertEqual(res_resolved.status_code, 200)

        # 4. Search query
        res_search = self.client.get(url, {'q': 'STAT-BX-REP-01'})
        self.assertEqual(res_search.status_code, 200)
        self.assertContains(res_search, "STAT-BX-REP-01")

    def test_patok_logins_and_inline_repair_boxes_details(self):
        """Patok loginlari (patokk1..patokk13, patoku1..patoku27) va ta'mirdagi qutilar batafsil tafsiloti tekshiruvi"""
        from production.models import BoxQualityInspectionLog
        from production.services import get_patok_login, parse_patok_number
        from production.sewing_statistics_views import get_patoks_scrap_and_warning_report

        # 1. Login nomlash funksiyalari
        self.assertEqual(get_patok_login(1), "patokk1")
        self.assertEqual(get_patok_login(10), "patokk10")
        self.assertEqual(get_patok_login(13), "patokk13")
        self.assertEqual(get_patok_login(14), "patoku1")
        self.assertEqual(get_patok_login(15), "patoku2")
        self.assertEqual(get_patok_login(40), "patoku27")

        # 2. Parsing tekshiruvi
        self.assertEqual(parse_patok_number("patokk1"), 1)
        self.assertEqual(parse_patok_number("patokk10"), 10)
        self.assertEqual(parse_patok_number("patokk13"), 13)
        self.assertEqual(parse_patok_number("patoku1"), 14)
        self.assertEqual(parse_patok_number("patoku27"), 40)
        self.assertEqual(parse_patok_number("EKRAN1"), 1)
        self.assertEqual(parse_patok_number("K10"), 10)
        self.assertEqual(parse_patok_number("U1"), 14)

        # Ta'mirdagi test qutisi yaratish (K10 uchun)
        box_rep = Box.objects.create(
            order=self.order,
            article=self.article,
            razmer="S",
            box_number=106,
            box_code="STAT-BX-REP-10",
            quantity=40,
            controlled_repair_qty=6
        )
        Ticket.objects.create(
            box=box_rep,
            article_operation=self.ao1,
            quantity=40,
            price_per_unit=500,
            worker=self.worker,
            status=Ticket.Status.SCANNED,
            screen_number=10,
            scanned_at=timezone.now()
        )
        BoxQualityInspectionLog.objects.create(
            box=box_rep,
            inspector=self.superadmin,
            action_type=BoxQualityInspectionLog.ActionType.INITIAL,
            inspected_qty=40,
            first_sort_qty=30,
            second_sort_qty=4,
            repair_qty=6,
            notes="Ta'mir operatsiyasi: Yoqa tikish"
        )

        # 3. Hisobotda repair_boxes va patok_login mavjudligi
        rep = get_patoks_scrap_and_warning_report(time_filter='all')
        self.assertTrue(len(rep['report_list']) > 0)
        
        # K10 patokini tekshiramiz
        k10_item = next((item for item in rep['report_list'] if item['patok_code'] == 'K10'), None)
        self.assertIsNotNone(k10_item)
        self.assertEqual(k10_item['patok_login'], "patokk10")
        self.assertGreaterEqual(len(k10_item['repair_boxes']), 1)
        
        rb = k10_item['repair_boxes'][0]
        self.assertEqual(rb['repair_qty'], 6)
        self.assertIn("Stat Model", rb['model_name'])
        self.assertGreaterEqual(rb['repair_cycles'], 1)
        self.assertIn("Yoqa tikish", rb['notes'])

        # 4. Web sahifada login va batafsil drawer ko'rinishi
        self.client.login(username="superadmin_stat", password="password123")
        res = self.client.get(reverse('production:sewing_statistics_repairs'))
        self.assertEqual(res.status_code, 200)
        self.assertContains(res, "patokk10")
        self.assertContains(res, "patok-drawer-K10")
        self.assertContains(res, "Batafsil")

    def test_waiting_sewing_pastals_and_modal(self):
        """
        Tikim kutayotgan pastallar (0 stiker skanerlangan) va modal tahlili:
        - Pastal ichidagi kamida bitta stiker skanerlangan bo'lsa -> Tikimga Kirgan
        - Hech qaysi stikeri skanerlanmagan pastal -> Tikim Kutmoqda
        - Skanerlanganda avtomatik 'Tikim Kutmoqda'dan chiqishi
        - Sahifada '3. Tikim Kutmoqda' va modalning render bo'lishi
        """
        from production.sewing_statistics_views import get_model_pastals_analysis

        # Yangi pastal: P-WAIT-01 (20 dona, barcha stikerlar PENDING)
        box_wait = Box.objects.create(
            order=self.order,
            article=self.article,
            razmer="M",
            box_number=10,
            box_code="STAT-BX-WAIT-01",
            quantity=20,
            pastal_number="P-WAIT-01"
        )
        t_wait1 = Ticket.objects.create(
            box=box_wait,
            article_operation=self.ao1,
            quantity=20,
            price_per_unit=500,
            status=Ticket.Status.PENDING
        )
        t_wait2 = Ticket.objects.create(
            box=box_wait,
            article_operation=self.ao2,
            quantity=20,
            price_per_unit=300,
            status=Ticket.Status.PENDING
        )

        boxes = list(self.order.boxes.filter(article=self.article).prefetch_related('tickets'))
        analysis = get_model_pastals_analysis(boxes)

        # P-WAIT-01 kutayotgan pastal sifatida aniqlanishi kerak
        self.assertEqual(analysis['waiting_pastals_count'], 1)
        self.assertEqual(analysis['waiting_sewing_qty'], 20)
        self.assertEqual(analysis['waiting_sewing_boxes'], 1)
        self.assertEqual(analysis['waiting_by_size']['M'], 20)

        # Bekor qilingan (CANCELLED) quti yaratamiz - u umuman hisobga olinmasligi shart!
        box_cancelled = Box.objects.create(
            order=self.order,
            article=self.article,
            razmer="M",
            box_number=11,
            box_code="STAT-BX-CANCELLED-01",
            quantity=999,
            pastal_number="P-CANCELLED",
            status=Box.Status.CANCELLED
        )
        Ticket.objects.create(
            box=box_cancelled,
            article_operation=self.ao1,
            quantity=999,
            price_per_unit=500,
            status=Ticket.Status.PENDING
        )

        boxes_with_cancelled = list(self.order.boxes.filter(article=self.article).prefetch_related('tickets'))
        analysis_with_cancelled = get_model_pastals_analysis(boxes_with_cancelled)
        # Cancelled quti va uning 999 soni umuman hisobga kirmasligi kerak!
        self.assertEqual(analysis_with_cancelled['waiting_sewing_qty'], 20)
        self.assertEqual(analysis_with_cancelled['waiting_sewing_boxes'], 1)

        # Sahifani so'rab ko'ramiz
        self.client.login(username="superadmin_stat", password="password123")
        url = reverse('production:sewing_statistics_model_detail', kwargs={'order_id': self.order.id, 'order_item_id': self.item.id})
        res = self.client.get(url)
        self.assertEqual(res.status_code, 200)
        self.assertContains(res, "3. Tikim Kutmoqda")
        self.assertContains(res, "modal-waiting-pastals")
        self.assertContains(res, "P-WAIT-01")
        self.assertNotContains(res, "P-CANCELLED")

        # Endi kutayotgan qutidan 1 dona stikerni skanerlaymiz -> Avtomatik kutmoqtadan chiqadi!
        t_wait1.status = Ticket.Status.SCANNED
        t_wait1.scanned_at = timezone.now()
        t_wait1.worker = self.worker
        t_wait1.save()

        boxes_updated = list(self.order.boxes.filter(article=self.article).prefetch_related('tickets'))
        analysis_updated = get_model_pastals_analysis(boxes_updated)
        self.assertEqual(analysis_updated['waiting_pastals_count'], 0)
        self.assertEqual(analysis_updated['waiting_sewing_qty'], 0)


class PricingMatrixAutoSyncStickerTests(TestCase):
    def setUp(self):
        self.user = User.objects.create_superuser('test_matrix_admin', 'admin@test.com', 'pass123')
        self.client.login(username='test_matrix_admin', password='pass123')
        
        self.customer = Customer.objects.create(name="Matrix Test Customer")
        self.group = OperationGroup.objects.create(name="Guruh 100 Test")
        
        self.op1 = Operation.objects.create(code="OP1", name="Op Birinchi", order_number=1)
        self.op2 = Operation.objects.create(code="OP2", name="Op Ikkinchi", order_number=2)
        self.op3 = Operation.objects.create(code="OP3", name="Op Uchinchi", order_number=3)
        self.op4 = Operation.objects.create(code="OP4", name="Op To'rtinchi", order_number=4)
        
        self.gi1 = OperationGroupItem.objects.create(group=self.group, operation=self.op1, sequence=1, price_per_unit=Decimal('100.00'))
        self.gi2 = OperationGroupItem.objects.create(group=self.group, operation=self.op2, sequence=2, price_per_unit=Decimal('200.00'))
        self.gi3 = OperationGroupItem.objects.create(group=self.group, operation=self.op3, sequence=3, price_per_unit=Decimal('300.00'))
        
        self.article = Article.objects.create(code="ART-TEST-MX", name="Artikul Test", operation_group=self.group)
        self.order = Order.objects.create(order_number="ORD-MX-1", customer=self.customer, article=self.article, total_quantity=100)

    def test_pricing_matrix_auto_sync_on_print_and_create(self):
        # 1. Quti va stikerlar yaratiladi
        from production.services import create_box_with_tickets, ensure_box_tickets_fresh
        boxes = create_box_with_tickets(order=self.order, article=self.article, quantity=50, count=1)
        self.assertEqual(len(boxes), 1)
        box = boxes[0]
        
        # Boshlang'ich biletlar: 3 ta (100, 200, 300)
        tickets = list(box.tickets.order_by('article_operation__sequence'))
        self.assertEqual(len(tickets), 3)
        self.assertEqual(tickets[0].price_per_unit, Decimal('100.00'))
        self.assertEqual(tickets[1].price_per_unit, Decimal('200.00'))
        self.assertEqual(tickets[2].price_per_unit, Decimal('300.00'))
        
        # 2. Narxlar matritsasida o'zgarish bo'ladi:
        # Op1 narxi 150 ga ko'tariladi
        self.gi1.price_per_unit = Decimal('150.00')
        self.gi1.save()
        
        # Op3 o'chiriladi
        self.gi3.delete()
        self.group.sync_to_articles()
        
        # Op4 qo'shiladi
        OperationGroupItem.objects.create(group=self.group, operation=self.op4, sequence=3, price_per_unit=Decimal('450.00'))
        
        # 3. Chop etish sahifasi ochilganda avtomatik eng so'nggi matritsaga 1-ga-1 moslashini tekshirish
        res_box_print = self.client.get(reverse('production:box_print_stickers', kwargs={'box_id': box.id}))
        self.assertEqual(res_box_print.status_code, 200)
        
        # Qutidagi yangilangan biletlarni tekshirish
        box.refresh_from_db()
        updated_tickets = list(box.tickets.exclude(status=Ticket.Status.CANCELLED).order_by('article_operation__sequence'))
        self.assertEqual(len(updated_tickets), 3)
        
        # Op1 narxi 150 bo'lishi kerak va stiker_code saqlanib qolishi shart!
        self.assertEqual(updated_tickets[0].article_operation.operation, self.op1)
        self.assertEqual(updated_tickets[0].price_per_unit, Decimal('150.00'))
        self.assertEqual(updated_tickets[0].stiker_code, tickets[0].stiker_code)
        self.assertEqual(updated_tickets[0].ticket_code, tickets[0].ticket_code)
        
        # Op2 narxi 200 va stiker_code saqlanib qolishi shart!
        self.assertEqual(updated_tickets[1].article_operation.operation, self.op2)
        self.assertEqual(updated_tickets[1].price_per_unit, Decimal('200.00'))
        self.assertEqual(updated_tickets[1].stiker_code, tickets[1].stiker_code)
        self.assertEqual(updated_tickets[1].ticket_code, tickets[1].ticket_code)
        
        # Op3 bekor qilingan (CANCELLED), o'rniga Op4 (450) kelgan
        self.assertEqual(updated_tickets[2].article_operation.operation, self.op4)
        self.assertEqual(updated_tickets[2].price_per_unit, Decimal('450.00'))
        
        # 4. Buyurtma bo'yicha barcha stikerlarni chop etish sahifasida ham xuddi shunday
        res_order_print = self.client.get(reverse('production:order_print_all_stickers', kwargs={'order_id': self.order.id}))
        self.assertEqual(res_order_print.status_code, 200)
        self.assertContains(res_order_print, "Op To&#x27;rtinchi")
        self.assertNotContains(res_order_print, "Op Uchinchi")

    def test_deactivate_operation_and_control_pass(self):
        import json
        from production.services import create_box_with_tickets
        boxes = create_box_with_tickets(order=self.order, article=self.article, quantity=50, count=1)
        box = boxes[0]
        self.assertEqual(box.tickets.count(), 3)
        
        t1 = box.tickets.get(article_operation__operation=self.op1)
        t2 = box.tickets.get(article_operation__operation=self.op2)
        t3 = box.tickets.get(article_operation__operation=self.op3)
        
        worker1 = Worker.objects.create(worker_id="WRK-MX-1", first_name="Zulxumor", last_name="Tikuvchi", is_active=True)
        worker2 = Worker.objects.create(worker_id="WRK-MX-2", first_name="Malohat", last_name="Dazmolchi", is_active=True)
        
        # Op1 va Op2 skanerlandi
        t1.worker = worker1
        t1.status = Ticket.Status.SCANNED
        t1.scanned_at = timezone.now()
        t1.save()
        
        t2.worker = worker2
        t2.status = Ticket.Status.SCANNED
        t2.scanned_at = timezone.now()
        t2.save()
        
        # Op3 skanerlanmadi (chunki xatolik bilan qo'shilgan, ish bajarilmaydi)
        # 1. To'xtatishdan avval Control tekshiruvi: Op3 yo'qligi uchun bloklashi kerak
        res_lookup_before = self.client.get(reverse('control:api_lookup') + f"?code={box.box_code}")
        self.assertEqual(res_lookup_before.status_code, 200)
        data_before = res_lookup_before.json()['box']
        self.assertFalse(data_before['all_tickets_scanned'])
        self.assertEqual(len(data_before['missing_operations']), 1)
        self.assertEqual(data_before['missing_operations'][0]['operation_name'], self.op3.name)
        
        # 2. Superadmin Op3 ni to'xtatadi (toggle_group_item_status)
        res_toggle = self.client.post(reverse('superadmin_pricing'), {
            'action': 'toggle_group_item_status',
            'item_id': self.gi3.id,
        })
        self.assertEqual(res_toggle.status_code, 302)
        
        self.gi3.refresh_from_db()
        self.assertFalse(self.gi3.is_active)
        
        # Qutidagi t3 stikeri avtomatik CANCELLED bo'lishi kerak
        t3.refresh_from_db()
        self.assertEqual(t3.status, Ticket.Status.CANCELLED)
        
        # 3. Tikuvchi ushbu to'xtatilgan stikerni skanerlashga uringanda bloklanishi kerak
        session = self.client.session
        session['terminal_worker_id'] = worker1.id
        session.save()

        res_scan_disabled = self.client.post(reverse('production:terminal_scan_ticket'), {
            'code': t3.ticket_code
        })
        self.assertEqual(res_scan_disabled.json()['status'], 'CANCELLED_TICKET')
        self.assertIn("TO'XTATILGAN", res_scan_disabled.json()['message'])
        
        # 4. Endi Control (OTK) ushbu qutini skaner qilganda faqat faol operatsiyalarni tekshiradi
        res_lookup_after = self.client.get(reverse('control:api_lookup') + f"?code={box.box_code}")
        self.assertEqual(res_lookup_after.status_code, 200)
        data_after = res_lookup_after.json()['box']
        self.assertTrue(data_after['all_tickets_scanned'])
        self.assertEqual(len(data_after['missing_operations']), 0)
        
        # 5. Control tasdiqlaganda (submit) to'siqsiz muvaffaqiyatli qabul qilinishi kerak
        res_submit = self.client.post(
            reverse('control:api_submit'),
            data=json.dumps({
                'box_id': box.id,
                'mode': 'INITIAL',
                'first_sort_qty': 48,
                'second_sort_qty': 2,
                'defect_qty': 0,
                'repair_qty': 0,
                'defects': [],
                'repairs': [],
                'notes': "Op3 to'xtatilgan quti qabul qilindi"
            }),
            content_type='application/json'
        )
        self.assertEqual(res_submit.status_code, 200)
        box.refresh_from_db()
        self.assertTrue(box.is_controlled)
        self.assertEqual(box.controlled_first_sort_qty, 48)




class RestoreStickersFromBackupTests(TestCase):
    def test_restore_stickers_from_backup_command(self):
        import os, io, tempfile
        from django.core.management import call_command

        art = Article.objects.create(code="ART-RESTORE", name="Tiklash Modeli")
        op1 = Operation.objects.create(code="OP-R1", name="Op R1")
        op2 = Operation.objects.create(code="OP-R2", name="Op R2")
        ao1 = ArticleOperation.objects.create(article=art, operation=op1, price_per_unit=Decimal("200"), sequence=1)
        ao2 = ArticleOperation.objects.create(article=art, operation=op2, price_per_unit=Decimal("300"), sequence=2)

        order = Order.objects.create(order_number="ORD-RESTORE-99", total_quantity=50)
        box = Box.objects.create(order=order, article=art, box_number=1, quantity=50)

        # 1. Asl biletlar
        t1 = Ticket.objects.create(
            box=box, article_operation=ao1, quantity=50, split_index=1, total_splits=1,
            ticket_code="TK-ORIGINAL-OP1", stiker_code="ORIGOP11", price_per_unit=Decimal("200")
        )
        t2 = Ticket.objects.create(
            box=box, article_operation=ao2, quantity=50, split_index=1, total_splits=1,
            ticket_code="TK-ORIGINAL-OP2", stiker_code="ORIGOP22", price_per_unit=Decimal("300")
        )

        # 2. Keyinroq kodlar adashib yangilanib qoldi deylik:
        t1.ticket_code = "TK-NEW-WRONG-1"
        t1.stiker_code = "WRONG001"
        t1.save()
        t2.ticket_code = "TK-NEW-WRONG-2"
        t2.stiker_code = "WRONG002"
        t2.save()

        # 3. Zaxira nusxasi (SQL formatida)
        dump_content = (
            "COPY public.production_ticket (id, ticket_code, quantity, split_index, total_splits, "
            "price_per_unit, total_amount, status, screen_number, scanned_at, qr_code_image, "
            "article_operation_id, box_id, scanned_by_id, worker_id, stiker_code) FROM stdin;\n"
            f"101\tTK-ORIGINAL-OP1\t50\t1\t1\t200.00\t10000.00\tPENDING\t\\N\t\\N\t\t{ao1.id}\t{box.id}\t\\N\t\\N\tORIGOP11\n"
            f"102\tTK-ORIGINAL-OP2\t50\t1\t1\t300.00\t15000.00\tPENDING\t\\N\t\\N\t\t{ao2.id}\t{box.id}\t\\N\t\\N\tORIGOP22\n"
            "\\.\n"
        )
        with tempfile.NamedTemporaryFile('w', suffix='.sql', delete=False) as tf:
            tf.write(dump_content)
            temp_path = tf.name

        try:
            # A) Dry-run tekshiruvi: bazaga tegilmasligi kerak
            out_dry = io.StringIO()
            call_command('restore_stickers_from_backup', dump_file=temp_path, dry_run=True, stdout=out_dry)
            t1.refresh_from_db()
            self.assertEqual(t1.stiker_code, "WRONG001")

            # B) Haqiqiy tiklash
            out = io.StringIO()
            call_command('restore_stickers_from_backup', dump_file=temp_path, yes=True, stdout=out)
            self.assertIn("MUVAFFAQIShIYATLI", out.getvalue())

            t1.refresh_from_db()
            t2.refresh_from_db()
            self.assertEqual(t1.ticket_code, "TK-ORIGINAL-OP1")
            self.assertEqual(t1.stiker_code, "ORIGOP11")
            self.assertEqual(t2.ticket_code, "TK-ORIGINAL-OP2")
            self.assertEqual(t2.stiker_code, "ORIGOP22")
        finally:
            if os.path.exists(temp_path):
                os.remove(temp_path)


class SewingStatisticsPastalPipelineTests(TestCase):
    def setUp(self):
        from accounts.models import User
        self.user = User.objects.create_superuser(
            username='admin_pastal_test',
            password='admin_password123',
            role=User.Role.SUPER_ADMIN
        )
        self.client.login(username='admin_pastal_test', password='admin_password123')

        self.art = Article.objects.create(code="ART-PST-01", name="Pastal Test Ko'ylak")
        self.op1 = Operation.objects.create(code="OP-SEW", name="Tikuv operatsiyasi")
        self.op_dazmol = Operation.objects.create(code="OP-DAZ", name="Dazmol")
        self.ao1 = ArticleOperation.objects.create(article=self.art, operation=self.op1, sequence=1, price_per_unit=Decimal("100"))
        self.ao_daz = ArticleOperation.objects.create(article=self.art, operation=self.op_dazmol, sequence=2, price_per_unit=Decimal("150"))

        self.order = Order.objects.create(order_number="ORD-PST-100", total_quantity=1000)

        # 20 ta quti (har biri 50 tadan, jami 1000 dona) - Pastal P10-99
        self.boxes = []
        for i in range(1, 21):
            b = Box.objects.create(
                order=self.order,
                article=self.art,
                box_number=i,
                quantity=50,
                razmer="M",
                pastal_number="P10-99"
            )
            generate_box_tickets(b)
            self.boxes.append(b)

    def test_four_stage_pipeline_and_closure(self):
        now = timezone.localtime()
        target_date_str = timezone.localdate().strftime('%Y-%m-%d')

        # 1-Bosqich: Box 1..4 (4 quti, 200 dona) -> Hali tikimda (Dazmol skanerlanmagan, faqat tikuv 1 skanerlandi)
        for b in self.boxes[0:4]:
            t = b.tickets.filter(article_operation=self.ao1).first()
            t.status = Ticket.Status.SCANNED
            t.screen_number = 9
            t.scanned_at = now
            t.save()

        # 2-Bosqich: Box 5..12 (8 quti, 400 dona) -> Dazmoldan o'tgan, lekin hali OTK tekshirmagan (ORALIQDA KUTMOQDA)
        for b in self.boxes[4:12]:
            for t in b.tickets.all():
                t.status = Ticket.Status.SCANNED
                t.screen_number = 9
                t.scanned_at = now
                t.save()

        # 3-Bosqich: Box 13..20 (8 quti, 400 dona) -> Dazmoldan o'tgan va OTK tekshirgan:
        # - Box 13..18 (6 quti, 300 dona): 1-sort, yopilgan
        # - Box 19 (1 quti, 50 dona): 40 ta 1-sort, 10 ta brak, yopilgan
        # - Box 20 (1 quti, 50 dona): 50 ta ta'mirga qaytgan, hali yopilmagan (ta'mirda)
        for b in self.boxes[12:20]:
            for t in b.tickets.all():
                t.status = Ticket.Status.SCANNED
                t.screen_number = 9
                t.scanned_at = now
                t.save()

        for b in self.boxes[12:18]:
            b.is_controlled = True
            b.controlled_first_sort_qty = 50
            b.controlled_second_sort_qty = 0
            b.controlled_repair_qty = 0
            b.controlled_defect_qty = 0
            b.controlled_at = now
            b.save()

        b19 = self.boxes[18]
        b19.is_controlled = True
        b19.controlled_first_sort_qty = 40
        b19.controlled_second_sort_qty = 0
        b19.controlled_repair_qty = 0
        b19.controlled_defect_qty = 10
        b19.controlled_at = now
        b19.save()

        b20 = self.boxes[19]
        b20.is_controlled = False
        b20.controlled_first_sort_qty = 0
        b20.controlled_second_sort_qty = 0
        b20.controlled_repair_qty = 50
        b20.controlled_defect_qty = 0
        b20.controlled_at = now
        b20.save()

        # View chaqirish
        url = reverse('production:sewing_statistics_daily')
        response = self.client.get(url, {'date': target_date_str})
        self.assertEqual(response.status_code, 200)

        patoks_data = response.context['patoks_data']
        p9 = next((p for p in patoks_data if p['screen_number'] == 9), None)
        self.assertIsNotNone(p9)

        pastal_info = next((p for p in p9['pastals'] if p['pastal_code'] == 'P10-99'), None)
        self.assertIsNotNone(pastal_info)

        # Tekshiruvlar:
        # 1. Jami kirgan reja: 1000 dona (20 quti)
        self.assertEqual(pastal_info['total_qty'], 1000)
        self.assertEqual(pastal_info['total_boxes'], 20)

        # 2. Hali tikimda (Pre-dazmol): 200 dona (4 quti)
        self.assertEqual(pastal_info['in_sewing_qty'], 200)
        self.assertEqual(pastal_info['in_sewing_boxes'], 4)

        # 3. Dazmoldan o'tgan: 800 dona (16 quti)
        self.assertEqual(pastal_info['dazmol_qty'], 800)
        self.assertEqual(pastal_info['dazmol_boxes'], 16)

        # 4. Oraliqda (Dazmoldan o'tgan, lekin hali OTK ga kirmagan): 400 dona (8 quti)
        self.assertEqual(pastal_info['waiting_otk_qty'], 400)
        self.assertEqual(pastal_info['waiting_otk_boxes'], 8)

        # 5. Ta'mirda turgan: 50 dona (1 quti)
        self.assertEqual(pastal_info['repair_qty'], 50)
        self.assertEqual(pastal_info['repair_boxes'], 1)

        # 6. OTK o'tgan / yopilgan: 350 dona (7 quti)
        self.assertEqual(pastal_info['controlled_qty'], 350)
        self.assertEqual(pastal_info['closed_boxes'], 7)
        self.assertEqual(pastal_info['first_sort_qty'], 340)  # 6*50 + 40 = 340
        self.assertEqual(pastal_info['defect_qty'], 10)

        # 7. Hali to'liq yopilmagan (100% emas, chunki 7/20 yopilgan, 1 quti ta'mirda, 8 quti oraliqda, 4 quti tikimda)
        self.assertFalse(pastal_info['is_closed'])
        self.assertEqual(pastal_info['completion_pct'], 35.0)

        # Endi barcha qutilarni to'liq yopamiz (20/20 yopilganda 100% muhrlanish testi)
        for b in self.boxes:
            b.is_controlled = True
            b.controlled_repair_qty = 0
            b.controlled_first_sort_qty = b.quantity
            b.controlled_at = now
            b.save()

        res2 = self.client.get(url, {'date': now.strftime('%Y-%m-%d')})
        p9_closed = next((p for p in res2.context['patoks_data'] if p['screen_number'] == 9), None)
        pastal_closed = next((p for p in p9_closed['pastals'] if p['pastal_code'] == 'P10-99'), None)

        self.assertTrue(pastal_closed['is_closed'])
        self.assertEqual(pastal_closed['closed_boxes'], 20)
        self.assertEqual(pastal_closed['completion_pct'], 100.0)
        self.assertEqual(pastal_closed['in_sewing_boxes'], 0)
        self.assertEqual(pastal_closed['waiting_otk_boxes'], 0)
        self.assertEqual(pastal_closed['repair_boxes'], 0)


class TelegramDailyReportApiTest(TestCase):
    def setUp(self):
        from accounts.models import User
        self.manager = User.objects.create_user(
            username='manager_report_test',
            password='testpassword123',
            role='MANAGER'
        )
        self.regular_user = User.objects.create_user(
            username='user_report_test',
            password='testpassword123',
            role='USER'
        )

    def test_api_send_telegram_daily_report_permissions(self):
        from django.urls import reverse
        url = reverse('production:api_send_telegram_daily_report')

        # 1. Unauthenticated user should be redirected to login
        res = self.client.post(url, {'branch': 'HQ', 'date': '2026-10-14'})
        self.assertEqual(res.status_code, 302)

        # 2. Regular non-manager user should be forbidden / redirected
        self.client.login(username='user_report_test', password='testpassword123')
        res = self.client.post(url, {'branch': 'HQ', 'date': '2026-10-14'})
        self.assertIn(res.status_code, [302, 403])

    def test_api_send_telegram_daily_report_success_mocked(self):
        from unittest.mock import patch
        from django.urls import reverse

        # Menejer endi faqat "Managerlar NEW" bo'limini ko'radi (2026-11-11), hisobotni superadmin yuboradi
        User.objects.create_superuser(username='superadmin_report_test', password='testpassword123', role='SUPER_ADMIN')
        self.client.login(username='superadmin_report_test', password='testpassword123')
        url = reverse('production:api_send_telegram_daily_report')

        with patch('production.daily_image_reports.send_single_branch_report') as mock_send_single, \
             patch('production.daily_image_reports.send_daily_1800_reports') as mock_send_all:

            mock_send_single.return_value = {
                'success': True,
                'chat_id': '-1004425170756',
                'message': 'Rasm muvaffaqiyatli yuborildi'
            }
            mock_send_all.return_value = {
                'HQ': {'success': True, 'chat_id': '-1004425170756'},
                'UYCHI': {'success': True, 'chat_id': '-1003903019133'}
            }

            # Test single branch HQ
            res_hq = self.client.post(url, {'branch': 'HQ', 'date': '2026-10-14'})
            self.assertEqual(res_hq.status_code, 200)
            data_hq = res_hq.json()
            self.assertEqual(data_hq['status'], 'OK')

            # Test branch ALL
            res_all = self.client.post(url, {'branch': 'ALL', 'date': '2026-10-14'})
            self.assertEqual(res_all.status_code, 200)
            data_all = res_all.json()
            self.assertEqual(data_all['status'], 'OK')
            self.assertIn('Kosonsoy filiali', data_all['message'])
            self.assertIn('Uychi filiali', data_all['message'])

    def test_daily_image_report_pure_photo_no_caption(self):
        from unittest.mock import patch, MagicMock
        from production.daily_image_reports import send_single_branch_report

        mock_post = MagicMock()
        mock_resp = MagicMock()
        mock_resp.status_code = 200
        mock_resp.json.return_value = {'ok': True, 'result': {'message_id': 12345}}
        mock_post.return_value = mock_resp

        with patch('httpx.Client.post', mock_post):
            res = send_single_branch_report('HQ', target_date=timezone.localdate())
            self.assertTrue(res['success'])
            # Verify payload does NOT have 'caption' (chatga faqat rasm yuboriladi)
            called_kwargs = mock_post.call_args[1]
            payload = called_kwargs.get('data', {})
            self.assertNotIn('caption', payload)
            self.assertNotIn('parse_mode', payload)
            self.assertIn('chat_id', payload)


class IntermediateIroningExclusionTest(TestCase):
    def test_is_main_dazmol_operation_logic(self):
        from production.sewing_statistics_views import is_main_dazmol_operation

        # Yakuniy dazmol — faqat aynan "DAZMOL" operatsiyasi (egasi qoidasi, 2026-10-30)
        self.assertTrue(is_main_dazmol_operation("DAZMOL", "DAZMOL"))
        self.assertTrue(is_main_dazmol_operation("Dazmol", "OP-DAZ"))
        self.assertTrue(is_main_dazmol_operation(" dazmol ", None))
        self.assertTrue(is_main_dazmol_operation("", "DAZMOL"))          # nom bo'lmasa kod

        # Boshqa har qanday "... DAZMOL" — oraliq amal, tayyor ish emas
        self.assertFalse(is_main_dazmol_operation("YAKUNIY DAZMOL", "DAZMOL-01"))
        self.assertFalse(is_main_dazmol_operation("PLANKA DAZMOL", "OP-PL"))
        self.assertFalse(is_main_dazmol_operation("TASMA DAZMOL", "TASMA DAZMOL"))
        self.assertFalse(is_main_dazmol_operation("CHO'NTAK DAZMOL", "CHO'NTAK DAZMOL"))
        self.assertFalse(is_main_dazmol_operation("CHONTAK DAZMOL", "CHONTAK DAZMOL"))
        self.assertFalse(is_main_dazmol_operation("DAZMOL QILISH", "DAZMOL"))

        # Dazmol bo'lmagan amallar
        self.assertFalse(is_main_dazmol_operation("OLDI AVERLO", "AVERLO-01"))
        self.assertFalse(is_main_dazmol_operation("", ""))
        self.assertFalse(is_main_dazmol_operation(None, None))


class MasterTabletWorkflowTest(TestCase):
    """
    Master Plansheti (/master-tablet/) uchun to'liq avtomatlashtirilgan testlar to'plami:
    1. Beydjik identifikatsiyasi (USER:, WORKER:, kirill klaviaturasi) va Chiqish (Logout)
    2. Patoklar ro'yxati (HQ va UYCHI), pastalni qabul qilish va qaytarish
    3. Bekor qilingan (CANCELLED) quti va faolsiz operatsiya stikerlari pastal yopilishini to'sib qo'ymasligi
    4. Bo'sh pastal_code ('') boshqa kesim qutilarini tortib ketmasligi
    5. Adashib qabul qilingan (ACCEPTED) pastalni 0 stiker urilganda qaytarish va stiker urilgach bloklash
    6. Pastal pasporti QR kodi orqali tezkor qidiruv (/master-tablet/api/lookup-pastal/)
    7. Oylik ishlar hisoboti va qutilar nazorati modali (pending_operations bilan)
    """

    def setUp(self):
        from accounts.models import User, Worker
        from production.models import (
            Customer, ProductModel, Article, Operation, ArticleOperation,
            Order, OrderItem, OrderItemSize, CuttingBatch, CuttingBatchItem, Box, Ticket
        )

        self.master_hq = User.objects.create_user(
            username='master_hq_tab',
            password='password123',
            first_name='Sardor',
            last_name='Master',
            role=User.Role.MASTER,
            branch=User.Branch.HQ,
            uid='778899'
        )
        self.master_worker = Worker.objects.create(
            user=self.master_hq,
            worker_id='W-9988',
            first_name='Sardor',
            last_name='Master',
            branch=User.Branch.HQ
        )
        self.branch_admin_uychi = User.objects.create_user(
            username='badmin_uychi_tab',
            password='password123',
            first_name='Uychi',
            last_name='Admin',
            role=User.Role.BRANCH_ADMIN,
            branch=User.Branch.UYCHI,
            uid='665544'
        )

        self.customer = Customer.objects.create(name='Tablet Test Client')
        self.pmodel = ProductModel.objects.create(name='Polo Shirt', code='MD-TAB')
        self.article = Article.objects.create(name='Polo White', code='ART-TAB', model=self.pmodel)

        self.op1 = Operation.objects.create(name='Yelka tikish', code='OP-YELKA')
        self.op2 = Operation.objects.create(name='Yoqa tikish', code='OP-YOQA')
        self.op_inactive = Operation.objects.create(name='Eski amal', code='OP-OLD')

        self.aop1 = ArticleOperation.objects.create(article=self.article, operation=self.op1, price_per_unit=Decimal('500.00'), is_active=True)
        self.aop2 = ArticleOperation.objects.create(article=self.article, operation=self.op2, price_per_unit=Decimal('700.00'), is_active=True)
        self.aop_inactive = ArticleOperation.objects.create(article=self.article, operation=self.op_inactive, price_per_unit=Decimal('300.00'), is_active=False)

        self.order = Order.objects.create(
            order_number='ORD-TAB-01',
            customer=self.customer,
            status=Order.Status.IN_PROGRESS
        )
        self.order_item = OrderItem.objects.create(
            order=self.order,
            article=self.article,
            quantity=200
        )
        self.item_size = OrderItemSize.objects.create(
            order_item=self.order_item,
            size_name='XL',
            planned_quantity=200
        )

        # 1-Pastal (bo'sh pastal_code bilan — xavfsizlikni tekshirish uchun)
        self.batch1 = CuttingBatch.objects.create(
            order_item=self.order_item,
            batch_number=1,
            pastal_code='',
            actual_weight_kg=Decimal('45.50'),
            assigned_branch='HQ',
            assigned_screen=3,
            dispatch_status=CuttingBatch.DispatchStatus.DISPATCHED,
            dispatched_at=timezone.now(),
            dispatched_by='Bichuvchi Ali'
        )
        self.cbi1 = CuttingBatchItem.objects.create(
            batch=self.batch1,
            order_item_size=self.item_size,
            quantity=100,
            status=CuttingBatchItem.Status.METO_CONFIRMED
        )
        # 2 ta aktiv quti + 1 ta BEKOR QILINGAN (CANCELLED) quti
        self.box1 = Box.objects.create(
            order=self.order,
            article=self.article,
            cutting_batch_item=self.cbi1,
            box_number=1,
            box_code='T1-001',
            razmer='XL',
            quantity=50,
            pastal_number='',
            status=Box.Status.CREATED
        )
        self.box2 = Box.objects.create(
            order=self.order,
            article=self.article,
            cutting_batch_item=self.cbi1,
            box_number=2,
            box_code='T1-002',
            razmer='XL',
            quantity=50,
            pastal_number='',
            status=Box.Status.CREATED
        )
        self.box_cancelled = Box.objects.create(
            order=self.order,
            article=self.article,
            cutting_batch_item=self.cbi1,
            box_number=3,
            box_code='T1-003-CNC',
            razmer='XL',
            quantity=50,
            pastal_number='',
            status=Box.Status.CANCELLED
        )

        # Stikerlar yaratish (shu jumladan CANCELLED va faolsiz operatsiya stikerlari)
        for bx in (self.box1, self.box2):
            Ticket.objects.create(box=bx, article_operation=self.aop1, quantity=50, status=Ticket.Status.PENDING, price_per_unit=Decimal('500'), total_amount=Decimal('25000'))
            Ticket.objects.create(box=bx, article_operation=self.aop2, quantity=50, status=Ticket.Status.PENDING, price_per_unit=Decimal('700'), total_amount=Decimal('35000'))
            Ticket.objects.create(box=bx, article_operation=self.aop_inactive, quantity=50, status=Ticket.Status.PENDING, price_per_unit=Decimal('300'), total_amount=Decimal('15000'))
        Ticket.objects.create(box=self.box_cancelled, article_operation=self.aop1, quantity=50, status=Ticket.Status.CANCELLED, price_per_unit=Decimal('500'), total_amount=Decimal('25000'))

        # 2-Pastal (shu zakazda, u ham pastal_code='' bo'lgan boshqa pastal)
        self.batch2 = CuttingBatch.objects.create(
            order_item=self.order_item,
            batch_number=2,
            pastal_code='',
            dispatch_status=CuttingBatch.DispatchStatus.WAITING
        )
        self.cbi2 = CuttingBatchItem.objects.create(
            batch=self.batch2,
            order_item_size=self.item_size,
            quantity=50,
            status=CuttingBatchItem.Status.METO_CONFIRMED
        )
        self.box_other_batch = Box.objects.create(
            order=self.order,
            article=self.article,
            cutting_batch_item=self.cbi2,
            box_number=4,
            box_code='T2-004',
            razmer='XL',
            quantity=50,
            pastal_number='',
            status=Box.Status.CREATED
        )

    def test_identify_master_formats_and_logout_persistence(self):
        url_id = reverse('production:master_tablet_identify')
        url_logout = reverse('production:master_tablet_logout')

        # 1. Kirill klaviaturasida skanerlangan USER:778899 -> ГЫУКЖ778899
        res_cyr = self.client.post(url_id, data=json.dumps({'code': 'ГЫУКЖ778899'}), content_type='application/json')
        self.assertEqual(res_cyr.status_code, 200)
        self.assertTrue(res_cyr.json()['success'])
        self.assertEqual(res_cyr.json()['master']['id'], self.master_hq.id)

        # 2. WORKER:W-9988 orqali aniqlash
        res_wrk = self.client.post(url_id, data=json.dumps({'code': 'WORKER:W-9988'}), content_type='application/json')
        self.assertEqual(res_wrk.status_code, 200)
        self.assertTrue(res_wrk.json()['success'])

        # 3. Brauzerda login qilingan holatda Chiqish (Logout) bosilganda, sessiya chindan yopilishi
        self.client.force_login(self.master_hq)
        res_out = self.client.post(url_logout)
        self.assertEqual(res_out.status_code, 200)

        # Logoutdan keyin accept chaqirilsa 401 qaytishi shart (request.user ga qaytib qolmasligi kerak!)
        res_acc = self.client.post(
            reverse('production:master_tablet_accept'),
            data=json.dumps({'batch_id': self.batch1.id, 'screen_number': 3}),
            content_type='application/json'
        )
        self.assertEqual(res_acc.status_code, 401)

    def test_accept_pastal_excludes_cancelled_and_other_empty_pastal_boxes(self):
        # Master beydjik urib kiradi
        self.client.post(
            reverse('production:master_tablet_identify'),
            data=json.dumps({'code': 'USER:778899'}),
            content_type='application/json'
        )

        # Patok 3 detail: faqat 2 ta aktiv quti ko'rinishi kerak (box_cancelled va box_other_batch qo'shilmasligi kerak)
        res_det = self.client.get(reverse('production:master_tablet_patok_detail', args=[3]))
        self.assertEqual(res_det.status_code, 200)
        det_data = res_det.json()
        self.assertEqual(len(det_data['waiting_pastals']), 1)
        self.assertEqual(det_data['waiting_pastals'][0]['boxes_count'], 2)

        # Pastal 1 ni qabul qilish
        res_acc = self.client.post(
            reverse('production:master_tablet_accept'),
            data=json.dumps({'batch_id': self.batch1.id, 'screen_number': 3}),
            content_type='application/json'
        )
        self.assertEqual(res_acc.status_code, 200)
        self.assertTrue(res_acc.json()['success'])

        self.box1.refresh_from_db()
        self.box2.refresh_from_db()
        self.box_cancelled.refresh_from_db()
        self.box_other_batch.refresh_from_db()

        self.assertTrue(self.box1.is_received_by_patok)
        self.assertEqual(self.box1.assigned_screen, 3)
        self.assertTrue(self.box2.is_received_by_patok)
        # Bekor qilingan quti va boshqa pastalning bo'sh pastal_number li qutisi o'zgarmasligi shart!
        self.assertFalse(self.box_cancelled.is_received_by_patok)
        self.assertFalse(self.box_other_batch.is_received_by_patok)
        self.assertIsNone(self.box_other_batch.assigned_screen)

    def test_pastal_closure_and_boxes_modal_ignores_cancelled_boxes_and_inactive_ops(self):
        self.client.post(
            reverse('production:master_tablet_identify'),
            data=json.dumps({'code': 'USER:778899'}),
            content_type='application/json'
        )
        self.client.post(
            reverse('production:master_tablet_accept'),
            data=json.dumps({'batch_id': self.batch1.id, 'screen_number': 3}),
            content_type='application/json'
        )

        # Box 1 da faqat 1-operatsiya urilgan -> Qolgan urilmagan operatsiya: 'Yoqa tikish'
        t1 = Ticket.objects.get(box=self.box1, article_operation=self.aop1)
        t1.status = Ticket.Status.SCANNED
        t1.save()

        res_boxes = self.client.get(reverse('production:master_tablet_pastal_boxes', args=[self.batch1.id]))
        self.assertEqual(res_boxes.status_code, 200)
        bdata = res_boxes.json()
        self.assertEqual(bdata['pastal']['total_boxes'], 2)
        self.assertFalse(bdata['pastal']['is_pastal_closed'])
        # Stiker urilgani uchun endi can_reject False bo'lishi kerak
        self.assertFalse(bdata['pastal']['can_reject'])

        bx1_info = next(x for x in bdata['boxes'] if x['box_id'] == self.box1.id)
        self.assertEqual(bx1_info['scanned_tickets_count'], 1)
        self.assertEqual(bx1_info['total_tickets_count'], 2)  # faolsiz aop_inactive kirmaydi!
        self.assertIn('Yoqa tikish', bx1_info['pending_operations'])

        # Endi stiker urilgan pastalni qaytarishga urinib ko'ramiz -> 400 xato berishi shart!
        res_rej_fail = self.client.post(
            reverse('production:master_tablet_reject'),
            data=json.dumps({'batch_id': self.batch1.id, 'reason': 'Xato'}),
            content_type='application/json'
        )
        self.assertEqual(res_rej_fail.status_code, 400)

        # Endi ikkala aktiv qutini OTK dan o'tkazamiz (controlled_repair_qty=0)
        for bx in (self.box1, self.box2):
            bx.is_controlled = True
            bx.controlled_first_sort_qty = 50
            bx.controlled_repair_qty = 0
            bx.save()

        # box_cancelled CANCELLED bo'lishiga qaramay, pastal 100% YOPILGAN (is_pastal_closed=True) bo'lishi shart!
        res_monthly = self.client.get(reverse('production:master_tablet_monthly_work'))
        self.assertEqual(res_monthly.status_code, 200)
        mdata = res_monthly.json()
        self.assertEqual(mdata['stats']['total_pastals'], 1)
        self.assertEqual(mdata['stats']['closed_pastals'], 1)
        self.assertEqual(mdata['stats']['unclosed_pastals'], 0)
        self.assertTrue(mdata['pastals'][0]['is_pastal_closed'])

    def test_accidental_accept_can_be_rejected_when_zero_scans_and_lookup_api(self):
        self.client.force_login(self.branch_admin_uychi)
        # BRANCH_ADMIN /master-tablet/ ga kira olishi shart
        res_page = self.client.get(reverse('production:master_tablet'))
        self.assertEqual(res_page.status_code, 200)

        # Pastal 1 ni qabul qilamiz (0 stiker urilgan)
        self.client.post(
            reverse('production:master_tablet_accept'),
            data=json.dumps({'batch_id': self.batch1.id, 'screen_number': 3}),
            content_type='application/json'
        )
        # Lookup API tekshiruvi (PASTAL:<id>)
        res_lkp = self.client.post(
            reverse('production:master_tablet_lookup_pastal'),
            data=json.dumps({'code': f'PASTAL:{self.batch1.id}'}),
            content_type='application/json'
        )
        self.assertEqual(res_lkp.status_code, 200)
        self.assertEqual(res_lkp.json()['dispatch_status'], CuttingBatch.DispatchStatus.ACCEPTED)

        # 0 ta stiker urilgani uchun ACCEPTED holatidan ham Qaytarish (WAITING holatiga o'tkazish) ishlashi shart
        res_rej = self.client.post(
            reverse('production:master_tablet_reject'),
            data=json.dumps({'batch_id': self.batch1.id, 'reason': 'Adashib bosildi'}),
            content_type='application/json'
        )
        self.assertEqual(res_rej.status_code, 200)
        self.batch1.refresh_from_db()
        self.assertEqual(self.batch1.dispatch_status, CuttingBatch.DispatchStatus.WAITING)
        self.assertIsNone(self.batch1.assigned_screen)
        self.assertIsNone(self.batch1.accepted_by)

    def test_patok_control_cancelled_box_guard_and_cyrillic_badges(self):
        from production.terminal_views import extract_worker_code
        from production.passport_bot_service import verify_pastal_for_sewing

        # 1. Beydjik (USER:554433)
        self.assertEqual(extract_worker_code('USER:554433'), '554433')
        self.assertEqual(extract_worker_code('WORKER:W-001'), 'W-001')

        # 2. Patok Kontrol: operator identifikatsiyasi va quti lookup
        ctrl_user = User.objects.create_user(
            username='ctrl_test_op', password='p', role=User.Role.CONTROL
        )
        self.client.force_login(ctrl_user)

        res_op = self.client.post(
            reverse('control:api_identify_operator'),
            data=json.dumps({'code': f'USER:{ctrl_user.uid}'}),
            content_type='application/json'
        )
        self.assertEqual(res_op.status_code, 200)
        self.assertEqual(res_op.json()['status'], 'OK')

        # 3. Bekor qilingan (CANCELLED) qutini Patok Kontrolda skanerlash va topshirish BLOKLANISHI SHART!
        res_cancel_lookup = self.client.get(reverse('control:api_lookup'), {'code': f'CONTROL:{self.box_cancelled.box_code}'})
        self.assertEqual(res_cancel_lookup.status_code, 400)
        self.assertEqual(res_cancel_lookup.json()['status'], 'CANCELLED_BOX')

        res_cancel_submit = self.client.post(
            reverse('control:api_submit'),
            data=json.dumps({
                'box_id': self.box_cancelled.id,
                'mode': 'INITIAL',
                'total_qty': 50,
                'second_sort_qty': 0,
                'repair_qty': 0,
            }),
            content_type='application/json'
        )
        self.assertEqual(res_cancel_submit.status_code, 400)

        # 4. Oddiy aktiv qutini bir marta INITIAL tekshiruvdan o'tkazish va ikkinchi marta ustma-ust yozishni bloklash
        w = Worker.objects.create(worker_id='W-777', first_name='Test', last_name='Tikuvchi', is_active=True)
        Ticket.objects.filter(box=self.box1).update(status=Ticket.Status.SCANNED, worker=w, scanned_at=timezone.now())

        res_ok_submit = self.client.post(
            reverse('control:api_submit'),
            data=json.dumps({
                'box_id': self.box1.id,
                'mode': 'INITIAL',
                'total_qty': 50,
                'second_sort_qty': 2,
                'repair_qty': 0,
            }),
            content_type='application/json'
        )
        self.assertEqual(res_ok_submit.status_code, 200)

        # Ikkinchi marta INITIAL yuborilganda bloklanishi shart
        res_dup_submit = self.client.post(
            reverse('control:api_submit'),
            data=json.dumps({
                'box_id': self.box1.id,
                'mode': 'INITIAL',
                'total_qty': 50,
                'second_sort_qty': 10,
                'repair_qty': 0,
            }),
            content_type='application/json'
        )
        self.assertEqual(res_dup_submit.status_code, 400)
        self.box1.refresh_from_db()
        self.assertEqual(self.box1.controlled_first_sort_qty, 48)

        # 5. PassportBot: Bekor bo'lgan quti va to'g'ri PASTAL:<id> tekshiruvi
        res_bot_warn = verify_pastal_for_sewing(f'CONTROL:{self.box_cancelled.box_code}')
        self.assertIn("taqsimlangan", res_bot_warn['message'].lower())

        self.box_cancelled.delete()
        res_bot = verify_pastal_for_sewing(f'PASTAL:{self.batch1.id}')
        self.assertTrue(res_bot['success'])
        self.assertTrue(res_bot['can_release'])


class MetoBatchSplitAndCancelledBoxesTest(TestCase):
    def setUp(self):
        from accounts.models import User
        from django.test import RequestFactory
        from production.models import (
            Customer, ProductModel, Article, Operation, ArticleOperation,
            Order, OrderItem, OrderItemSize, CuttingBatch, CuttingBatchItem, Box, Ticket
        )
        self.rf = RequestFactory()
        self.user = User.objects.create_user(
            username='meto_test_user',
            password='password123',
            role=User.Role.METO,
            first_name='Meto',
            last_name='Operator'
        )
        self.customer = Customer.objects.create(name='Test Customer')
        self.pmodel = ProductModel.objects.create(name='Test Model', code='TM-01')
        self.article = Article.objects.create(name='Test Article', code='ART-01', model=self.pmodel)
        self.op = Operation.objects.create(name='Bichish', code='OP-BICH')
        self.aop = ArticleOperation.objects.create(article=self.article, operation=self.op, price_per_unit=Decimal('200.00'), is_active=True)

        self.order = Order.objects.create(order_number='ORD-METO-01', customer=self.customer, status=Order.Status.IN_PROGRESS)
        self.order_item = OrderItem.objects.create(order=self.order, article=self.article, quantity=100)
        self.size = OrderItemSize.objects.create(order_item=self.order_item, size_name='M', planned_quantity=100)

        self.batch = CuttingBatch.objects.create(
            order_item=self.order_item,
            batch_number=1,
            pastal_code='PC-01'
        )
        self.batch_item = CuttingBatchItem.objects.create(
            batch=self.batch,
            order_item_size=self.size,
            quantity=80,
            real_quantity=80,
            status=CuttingBatchItem.Status.METO_CONFIRMED,
            meto_worker_name='Ibrohim Rahmonov',
            meto_completed_at=timezone.now()
        )

        # Cancelled box
        self.box_cancelled = Box.objects.create(
            order=self.order,
            article=self.article,
            cutting_batch_item=self.batch_item,
            box_number=1,
            box_code='B-OLD',
            quantity=40,
            status=Box.Status.CANCELLED
        )
        Ticket.objects.create(box=self.box_cancelled, article_operation=self.aop, ticket_code='TK-OLD-1', quantity=40, status=Ticket.Status.CANCELLED)

        # Active boxes
        self.box_active1 = Box.objects.create(
            order=self.order,
            article=self.article,
            cutting_batch_item=self.batch_item,
            box_number=2,
            box_code='B-NEW-1',
            quantity=40,
            status=Box.Status.CREATED
        )
        Ticket.objects.create(box=self.box_active1, article_operation=self.aop, ticket_code='TK-NEW-1', quantity=40, status=Ticket.Status.PENDING)

        self.box_active2 = Box.objects.create(
            order=self.order,
            article=self.article,
            cutting_batch_item=self.batch_item,
            box_number=3,
            box_code='B-NEW-2',
            quantity=40,
            status=Box.Status.CREATED
        )
        Ticket.objects.create(box=self.box_active2, article_operation=self.aop, ticket_code='TK-NEW-2', quantity=40, status=Ticket.Status.PENDING)

    def test_meto_batch_items_view_renders_split_audit_and_cancelled_boxes(self):
        from production.meto_views import meto_batch_items_view

        req = self.rf.get(f'/meto/batches/{self.batch.id}/items/')
        req.user = self.user

        res = meto_batch_items_view(req, self.batch.id)
        self.assertEqual(res.status_code, 200)

        html = res.content.decode('utf-8')
        # Check operator and re-split warnings
        self.assertIn('Ibrohim Rahmonov', html)
        self.assertIn('Qayta taqsimlangan', html)
        self.assertIn('Bekor qilingan qutilar', html)
        self.assertIn('B-OLD', html)
        self.assertIn('B-NEW-1', html)
        self.assertIn('B-NEW-2', html)
        self.assertIn('2 ta faol quti', html)


class DailySewingStatisticsAsosiyDazmolTest(TestCase):
    def setUp(self):
        from accounts.models import User
        from django.test import RequestFactory
        from production.models import (
            Customer, ProductModel, Article, Operation, ArticleOperation,
            Order, OrderItem, OrderItemSize, CuttingBatch, CuttingBatchItem, Box, Ticket
        )
        self.rf = RequestFactory()
        self.superadmin = User.objects.create_superuser(
            username='admin_stats_test',
            password='password123',
            first_name='Admin',
            last_name='User'
        )
        self.customer = Customer.objects.create(name='Test Customer Dazmol')
        self.pmodel = ProductModel.objects.create(name='Model Dazmol', code='MD-01')
        self.article = Article.objects.create(name='Article Dazmol', code='AD-01', model=self.pmodel)
        self.op_tikuv = Operation.objects.create(name='Tikuv', code='OP-TIKUV')
        self.op_dazmol = Operation.objects.create(name='DAZMOL', code='OP-DAZMOL')

        self.aop_tikuv = ArticleOperation.objects.create(article=self.article, operation=self.op_tikuv, sequence=1, price_per_unit=Decimal('100.00'), is_active=True)
        self.aop_dazmol = ArticleOperation.objects.create(article=self.article, operation=self.op_dazmol, sequence=2, price_per_unit=Decimal('50.00'), is_active=True)

        self.order = Order.objects.create(order_number='ORD-DAZMOL-01', customer=self.customer, status=Order.Status.IN_PROGRESS)
        self.order_item = OrderItem.objects.create(order=self.order, article=self.article, quantity=200)
        self.size = OrderItemSize.objects.create(order_item=self.order_item, size_name='L', planned_quantity=200)

        # Batch 1 assigned to screen 1 (K1)
        self.batch1 = CuttingBatch.objects.create(
            order_item=self.order_item,
            batch_number=101,
            pastal_code='P-101',
            assigned_screen=1,
            dispatch_status=CuttingBatch.DispatchStatus.ACCEPTED
        )
        self.bitem1 = CuttingBatchItem.objects.create(batch=self.batch1, order_item_size=self.size, quantity=100, real_quantity=100)
        self.box1 = Box.objects.create(order=self.order, article=self.article, cutting_batch_item=self.bitem1, box_number=1, quantity=50, pastal_number='P-101', assigned_screen=1, is_received_by_patok=True)
        self.box2 = Box.objects.create(order=self.order, article=self.article, cutting_batch_item=self.bitem1, box_number=2, quantity=50, pastal_number='P-101', assigned_screen=1, is_received_by_patok=True)

        # Batch 2 assigned to screen 1 (K1)
        self.batch2 = CuttingBatch.objects.create(
            order_item=self.order_item,
            batch_number=102,
            pastal_code='P-102',
            assigned_screen=1,
            dispatch_status=CuttingBatch.DispatchStatus.ACCEPTED
        )
        self.bitem2 = CuttingBatchItem.objects.create(batch=self.batch2, order_item_size=self.size, quantity=100, real_quantity=100)
        self.box3 = Box.objects.create(order=self.order, article=self.article, cutting_batch_item=self.bitem2, box_number=3, quantity=60, pastal_number='P-102', assigned_screen=1, is_received_by_patok=True)

        now = timezone.now()
        # Scan tikuv and dazmol on box 1 (P-101): 50 pcs
        Ticket.objects.create(box=self.box1, article_operation=self.aop_tikuv, ticket_code='T-T1', quantity=50, status=Ticket.Status.SCANNED, screen_number=1, scanned_at=now)
        Ticket.objects.create(box=self.box1, article_operation=self.aop_dazmol, ticket_code='T-D1', quantity=50, status=Ticket.Status.SCANNED, screen_number=1, scanned_at=now)

        # Scan dazmol on box 3 (P-102): 60 pcs
        Ticket.objects.create(box=self.box3, article_operation=self.aop_dazmol, ticket_code='T-D3', quantity=60, status=Ticket.Status.SCANNED, screen_number=1, scanned_at=now)

    def test_sewing_statistics_daily_view_calculates_primary_dazmol_total(self):
        from production.sewing_statistics_views import sewing_statistics_daily_view
        today_str = timezone.localdate().isoformat()
        req = self.rf.get(f'/sewing-statistics/daily/?date={today_str}')
        req.user = self.superadmin

        res = sewing_statistics_daily_view(req)
        self.assertEqual(res.status_code, 200)

        html = res.content.decode('utf-8')
        self.assertIn('Asosiy Dazmol', html)
        self.assertIn('Patok Dazmoli', html)
        # Sum of P-101 (50) and P-102 (60) is 110 dona
        self.assertIn('110', html)
        self.assertIn('50/P-101', html)
        self.assertIn('60/P-102', html)

    def test_sewing_statistics_daily_view_pulls_otk_and_repair_for_prior_day_boxes(self):
        from production.sewing_statistics_views import sewing_statistics_daily_view
        from production.models import BoxQualityInspectionLog, Ticket
        from datetime import timedelta

        # Box 2 was sewn 2 days ago (scanned on screen 1)
        prior_time = timezone.now() - timedelta(days=2)
        Ticket.objects.create(
            box=self.box2,
            article_operation=self.aop_tikuv,
            ticket_code='T-PRIOR-DAY',
            quantity=50,
            status=Ticket.Status.SCANNED,
            screen_number=1,
            scanned_at=prior_time
        )

        # OTK inspects Box 2 TODAY
        BoxQualityInspectionLog.objects.create(
            box=self.box2,
            inspector=self.superadmin,
            action_type=BoxQualityInspectionLog.ActionType.INITIAL,
            inspected_qty=50,
            first_sort_qty=46,
            second_sort_qty=1,
            repair_qty=3,
            defect_qty=0
        )

        today_str = timezone.localdate().isoformat()
        req = self.rf.get(f'/sewing-statistics/daily/?date={today_str}')
        req.user = self.superadmin

        res = sewing_statistics_daily_view(req)
        self.assertEqual(res.status_code, 200)

        html = res.content.decode('utf-8')
        # OTK numbers must show up in today's daily statistics!
        self.assertIn('47', html)   # 46 first sort + 1 second sort = 47 controlled
        self.assertIn('46 1-s', html)
        self.assertIn('3 ta\'mir', html)


class MetoHubAndWaybillLogisticsTest(TestCase):
    def setUp(self):
        from accounts.models import User
        from django.test import RequestFactory
        from django.contrib.sessions.middleware import SessionMiddleware
        from django.contrib.messages.middleware import MessageMiddleware
        from production.models import (
            Customer, ProductModel, Article, Operation, ArticleOperation,
            Order, OrderItem, OrderItemSize, CuttingBatch, CuttingBatchItem, Box, Waybill
        )
        self.rf = RequestFactory()
        self.superadmin = User.objects.create_superuser(
            username='admin_metohub_test',
            password='password123',
            first_name='Admin',
            last_name='Hub'
        )
        self.customer = Customer.objects.create(name='Customer Hub')
        self.pmodel = ProductModel.objects.create(name='Model Hub', code='MH-02')
        self.article = Article.objects.create(name='Article Hub', code='AH-02', model=self.pmodel)

        self.order = Order.objects.create(order_number='ORD-HUB-02', customer=self.customer, status=Order.Status.IN_PROGRESS)
        self.order_item = OrderItem.objects.create(order=self.order, article=self.article, quantity=200)
        self.size = OrderItemSize.objects.create(order_item=self.order_item, size_name='M', planned_quantity=200)

        # Batch 1 (Meto Skladida turgan tayyor pastal)
        self.batch1 = CuttingBatch.objects.create(
            order_item=self.order_item,
            batch_number=201,
            pastal_code='HUB-201',
            actual_weight_kg=Decimal('48.50')
        )
        self.bitem1 = CuttingBatchItem.objects.create(
            batch=self.batch1,
            order_item_size=self.size,
            quantity=100,
            real_quantity=100,
            status=CuttingBatchItem.Status.STICKERS_PRINTED
        )
        self.box1 = Box.objects.create(
            order=self.order,
            article=self.article,
            cutting_batch_item=self.bitem1,
            box_number=1,
            quantity=100,
            is_printed=True
        )

    def _process_req(self, req, session_dict=None):
        from django.contrib.sessions.middleware import SessionMiddleware
        from django.contrib.messages.middleware import MessageMiddleware
        req.user = self.superadmin
        sm = SessionMiddleware(lambda r: None)
        sm.process_request(req)
        if session_dict:
            for k, v in session_dict.items():
                req.session[k] = v
        req.session.save()
        mm = MessageMiddleware(lambda r: None)
        mm.process_request(req)
        return req

    def test_full_cart_waybill_and_receipt_lifecycle(self):
        from production.models import Waybill
        from production.meto_hub_views import (
            meto_hub_dashboard_view,
            meto_hub_cart_add_view,
            meto_hub_waybill_create_view,
            meto_hub_waybill_accept_view,
            meto_hub_dispatch_uychi_view,
        )

        # 1. Meto Skladida ko'rinishini tekshirish
        req = self._process_req(self.rf.get('/meto-hub/?tab=sklad'))
        res = meto_hub_dashboard_view(req)
        self.assertEqual(res.status_code, 200)
        self.assertIn('HUB-201', res.content.decode('utf-8'))

        # 2. Savatchaga qo'shish
        req = self._process_req(self.rf.post(f'/meto-hub/cart/add/{self.batch1.id}/'))
        res_add = meto_hub_cart_add_view(req, self.batch1.id)
        self.assertIn(self.batch1.id, req.session['waybill_cart'])

        # 3. Yuk Xati yaratish
        req = self._process_req(self.rf.post('/meto-hub/waybill/create/', {
            'vehicle_number': '50 B 999 BB',
            'driver_name': 'Sobir',
            'destination_branch': 'UYCHI'
        }), session_dict={'waybill_cart': [self.batch1.id]})
        res_wb = meto_hub_waybill_create_view(req)
        self.assertEqual(res_wb.status_code, 302)

        wb = Waybill.objects.filter(vehicle_number='50 B 999 BB').first()
        self.assertIsNotNone(wb)
        self.assertEqual(wb.status, Waybill.Status.IN_TRANSIT)

        # 4. Uychi qabul qilishi
        req = self._process_req(self.rf.post(f'/meto-hub/waybill/{wb.id}/accept/'))
        res_acc = meto_hub_waybill_accept_view(req, wb.id)
        self.assertEqual(res_acc.status_code, 302)
        wb.refresh_from_db()
        self.assertEqual(wb.status, Waybill.Status.RECEIVED)

        self.batch1.refresh_from_db()
        self.assertEqual(self.batch1.dispatch_status, CuttingBatch.DispatchStatus.ACCEPTED)

        # 5. Uychi patogiga berish (U1 -> Screen 14)
        req = self._process_req(self.rf.post(f'/meto-hub/uychi/dispatch/{self.batch1.id}/', {'screen_number': '14'}))
        res_disp = meto_hub_dispatch_uychi_view(req, self.batch1.id)
        self.assertEqual(res_disp.status_code, 302)

        self.batch1.refresh_from_db()
        self.assertEqual(self.batch1.assigned_screen, 14)

    def test_uychi_warehouse_can_hand_out_to_all_uychi_patoks(self):
        from production.meto_hub_views import meto_hub_uychi_view, meto_hub_dispatch_uychi_view

        CuttingBatch.objects.filter(pk=self.batch1.pk).update(
            assigned_branch='UYCHI', dispatch_status=CuttingBatch.DispatchStatus.ACCEPTED)

        # Ombor oynasida U15..U27 (28..40-ekran) ham tanlanadi
        html = meto_hub_uychi_view(self._process_req(self.rf.get('/meto-hub/uychi/'))).content.decode('utf-8')
        self.assertIn('name="screen_number" value="28"', html)
        self.assertIn('name="screen_number" value="40"', html)
        self.assertNotIn('name="screen_number" value="41"', html)

        # 41-ekran yo'q — rad etiladi
        meto_hub_dispatch_uychi_view(self._process_req(self.rf.post('/x/', {'screen_number': '41'})), self.batch1.id)
        self.batch1.refresh_from_db()
        self.assertIsNone(self.batch1.assigned_screen)

        # U17 (30-ekran) ga topshirish
        res = meto_hub_dispatch_uychi_view(self._process_req(self.rf.post('/x/', {'screen_number': '30'})), self.batch1.id)
        self.assertEqual(res.status_code, 302)
        self.batch1.refresh_from_db()
        self.box1.refresh_from_db()
        self.assertEqual(self.batch1.assigned_screen, 30)
        self.assertEqual(self.box1.assigned_screen, 30)


class SewingStatisticsOtkViewTest(TestCase):
    def setUp(self):
        from accounts.models import User
        from django.test import Client
        from decimal import Decimal
        from production.models import (
            Customer, ProductModel, Article, Operation, ArticleOperation,
            Order, OrderItem, OrderItemSize, CuttingBatch, CuttingBatchItem, Box, Ticket,
            BoxQualityInspectionLog
        )
        self.client = Client()
        self.superadmin = User.objects.create_superuser(
            username='admin_otk_stats',
            password='password123',
            first_name='Super',
            last_name='Admin'
        )
        self.uychi_admin = User.objects.create_user(
            username='uychi_admin_otk',
            password='password123',
            first_name='Uychi',
            last_name='Admin',
            role=User.Role.BRANCH_ADMIN,
            branch=User.Branch.UYCHI
        )
        self.inspector = User.objects.create_user(
            username='shoira_otk',
            password='password123',
            first_name='Shoira',
            last_name='Nazarova',
            role=User.Role.CONTROL,
            branch=User.Branch.HQ
        )

        self.customer = Customer.objects.create(name='OTK Test Client')
        self.pmodel = ProductModel.objects.create(name='Model OTK', code='M-OTK-1')
        self.article = Article.objects.create(name='Article OTK', code='A-OTK-1', model=self.pmodel)
        self.op = Operation.objects.create(name='Tikuv', code='OP-OTK-T')
        self.aop = ArticleOperation.objects.create(article=self.article, operation=self.op, sequence=1, price_per_unit=Decimal('100.00'), is_active=True)

        self.order = Order.objects.create(order_number='ORD-OTK-01', customer=self.customer, status=Order.Status.IN_PROGRESS)
        self.order_item = OrderItem.objects.create(order=self.order, article=self.article, quantity=200)
        self.size = OrderItemSize.objects.create(order_item=self.order_item, size_name='M', planned_quantity=200)

        # Batch 1 (Screen 1 => K1, HQ)
        self.batch1 = CuttingBatch.objects.create(
            order_item=self.order_item,
            batch_number=901,
            pastal_code='P-901',
            assigned_screen=1,
            dispatch_status=CuttingBatch.DispatchStatus.ACCEPTED
        )
        self.bitem1 = CuttingBatchItem.objects.create(batch=self.batch1, order_item_size=self.size, quantity=100, real_quantity=100)
        self.box1 = Box.objects.create(
            order=self.order, article=self.article, cutting_batch_item=self.bitem1,
            box_number=1, quantity=50, pastal_number='P-901', assigned_screen=1
        )
        self.ticket1 = Ticket.objects.create(
            box=self.box1, article_operation=self.aop, ticket_code='TC-001',
            quantity=50, price_per_unit=Decimal('100.00'), total_amount=Decimal('5000.00'), screen_number=1
        )

        # Batch 2 (Screen 14 => U1, UYCHI)
        self.batch2 = CuttingBatch.objects.create(
            order_item=self.order_item,
            batch_number=902,
            pastal_code='P-902',
            assigned_screen=14,
            dispatch_status=CuttingBatch.DispatchStatus.ACCEPTED
        )
        self.bitem2 = CuttingBatchItem.objects.create(batch=self.batch2, order_item_size=self.size, quantity=100, real_quantity=100)
        self.box2 = Box.objects.create(
            order=self.order, article=self.article, cutting_batch_item=self.bitem2,
            box_number=2, quantity=40, pastal_number='P-902', assigned_screen=14
        )
        self.ticket2 = Ticket.objects.create(
            box=self.box2, article_operation=self.aop, ticket_code='TC-002',
            quantity=40, price_per_unit=Decimal('100.00'), total_amount=Decimal('4000.00'), screen_number=14
        )

        # Inspection Logs
        self.log1 = BoxQualityInspectionLog.objects.create(
            box=self.box1,
            inspector=self.inspector,
            action_type=BoxQualityInspectionLog.ActionType.INITIAL,
            inspected_qty=50,
            first_sort_qty=45,
            second_sort_qty=2,
            repair_qty=3,
            defect_qty=0,
            notes='[Nazoratchi: Shoira Nazarova (UID: 777)]'
        )
        self.log2 = BoxQualityInspectionLog.objects.create(
            box=self.box2,
            inspector=self.inspector,
            action_type=BoxQualityInspectionLog.ActionType.INITIAL,
            inspected_qty=40,
            first_sort_qty=38,
            second_sort_qty=0,
            repair_qty=2,
            defect_qty=0,
            notes='[Nazoratchi: Shoira Nazarova (UID: 777)]'
        )

    def test_sewing_statistics_otk_view_authenticated_superadmin(self):
        self.client.force_login(self.superadmin)
        response = self.client.get('/sewing-statistics/otk/')
        self.assertEqual(response.status_code, 200)

        kpis = response.context['kpis']
        self.assertEqual(kpis['total_inspected_qty'], 90)
        self.assertEqual(kpis['total_first_sort_qty'], 83)
        self.assertEqual(kpis['total_repair_qty'], 5)
        self.assertEqual(kpis['total_second_sort_qty'], 2)
        self.assertEqual(kpis['active_inspectors'], 1)

        inspectors = response.context['inspectors_list']
        self.assertEqual(len(inspectors), 1)
        inspector_data = inspectors[0]
        self.assertEqual(inspector_data['name'], 'Shoira Nazarova')
        self.assertEqual(inspector_data['total_inspected'], 90)
        self.assertEqual(inspector_data['first_sort'], 83)
        self.assertEqual(inspector_data['repair'], 5)
        self.assertEqual(inspector_data['second_sort'], 2)
        self.assertEqual(len(inspector_data['patoks']), 2)

    def test_sewing_statistics_otk_patoks_tab(self):
        self.client.force_login(self.superadmin)
        response = self.client.get('/sewing-statistics/otk/?tab=patoks')
        self.assertEqual(response.status_code, 200)

        patoks = response.context['patoks_list']
        patok_codes = [p['patok_code'] for p in patoks]
        self.assertIn('K1', patok_codes)
        self.assertIn('U1', patok_codes)

        k1_data = next(p for p in patoks if p['patok_code'] == 'K1')
        self.assertEqual(k1_data['total_inspected'], 50)
        self.assertEqual(k1_data['first_sort'], 45)
        self.assertEqual(k1_data['repair'], 3)
        self.assertEqual(k1_data['second_sort'], 2)

        u1_data = next(p for p in patoks if p['patok_code'] == 'U1')
        self.assertEqual(u1_data['total_inspected'], 40)
        self.assertEqual(u1_data['first_sort'], 38)
        self.assertEqual(u1_data['repair'], 2)

    def test_sewing_statistics_otk_branch_filter(self):
        self.client.force_login(self.superadmin)

        # HQ only
        res_hq = self.client.get('/sewing-statistics/otk/?branch=HQ')
        self.assertEqual(res_hq.status_code, 200)
        self.assertEqual(res_hq.context['kpis']['total_inspected_qty'], 50)

        # UYCHI only
        res_uychi = self.client.get('/sewing-statistics/otk/?branch=UYCHI')
        self.assertEqual(res_uychi.status_code, 200)
        self.assertEqual(res_uychi.context['kpis']['total_inspected_qty'], 40)

    def test_sewing_statistics_otk_uychi_admin_restriction(self):
        self.client.force_login(self.uychi_admin)
        response = self.client.get('/sewing-statistics/otk/')
        self.assertEqual(response.status_code, 200)
        self.assertTrue(response.context['is_uychi_admin'])
        # Restricted automatically to Uychi
        self.assertEqual(response.context['kpis']['total_inspected_qty'], 40)
        self.assertEqual(response.context['kpis']['total_first_sort_qty'], 38)
        self.assertEqual(response.context['kpis']['total_repair_qty'], 2)

    def test_sewing_statistics_otk_search_filter(self):
        self.client.force_login(self.superadmin)
        res_found = self.client.get('/sewing-statistics/otk/?q=Shoira')
        self.assertEqual(res_found.status_code, 200)
        self.assertEqual(len(res_found.context['inspectors_list']), 1)

        res_not_found = self.client.get('/sewing-statistics/otk/?q=NomalumXodim')
        self.assertEqual(res_not_found.status_code, 200)
        self.assertEqual(len(res_not_found.context['inspectors_list']), 0)

    def test_daily_and_otk_statistics_perfect_synchronization(self):
        """
        Verify that sewing-statistics/daily/ and sewing-statistics/otk/ produce
        100% identical totals for OTK, First Sort, Second Sort, and Repair quantities,
        as requested by the user: OTK + Ta'mir = A'lo + 2-sort + Ta'mir across daily and otk.
        """
        self.client.force_login(self.superadmin)
        res_daily = self.client.get('/sewing-statistics/daily/')
        res_otk = self.client.get('/sewing-statistics/otk/')

        self.assertEqual(res_daily.status_code, 200)
        self.assertEqual(res_otk.status_code, 200)

        daily_kpis = res_daily.context['kpis']
        otk_kpis = res_otk.context['kpis']

        # Total inspected volume matches 100%
        self.assertEqual(daily_kpis['total_inspected_qty'], 90)
        self.assertEqual(otk_kpis['total_inspected_qty'], 90)
        self.assertEqual(daily_kpis['controlled_qty'], 90)

        # Breakdowns match
        self.assertEqual(daily_kpis['first_sort_qty'], otk_kpis['total_first_sort_qty'])
        self.assertEqual(daily_kpis['second_sort_qty'], otk_kpis['total_second_sort_qty'])
        self.assertEqual(daily_kpis['repair_qty'], otk_kpis['total_repair_qty'])
        self.assertEqual(daily_kpis['first_sort_qty'], 83)
        self.assertEqual(daily_kpis['second_sort_qty'], 2)
        self.assertEqual(daily_kpis['repair_qty'], 5)

        # Per-patok match for K1
        k1_daily = next(p for p in res_daily.context['patoks_data'] if p['patok_code'] == 'K1')
        k1_otk = next(p for p in res_otk.context['patoks_list'] if p['patok_code'] == 'K1')
        self.assertEqual(k1_daily['daily_total_inspected_qty'], k1_otk['total_inspected'])
        self.assertEqual(k1_daily['daily_total_inspected_qty'], 50)
        self.assertEqual(k1_daily['daily_first_sort_qty'], 45)
        self.assertEqual(k1_daily['daily_second_sort_qty'], 2)
        self.assertEqual(k1_daily['daily_repair_qty'], 3)

        # Per-patok match for U1
        u1_daily = next(p for p in res_daily.context['patoks_data'] if p['patok_code'] == 'U1')
        u1_otk = next(p for p in res_otk.context['patoks_list'] if p['patok_code'] == 'U1')
        self.assertEqual(u1_daily['daily_total_inspected_qty'], u1_otk['total_inspected'])
        self.assertEqual(u1_daily['daily_total_inspected_qty'], 40)
        self.assertEqual(u1_daily['daily_first_sort_qty'], 38)
        self.assertEqual(u1_daily['daily_second_sort_qty'], 0)
        self.assertEqual(u1_daily['daily_repair_qty'], 2)

    def test_sewing_statistics_daily_report_renders(self):
        from django.test import RequestFactory
        from production.sewing_statistics_views import sewing_statistics_daily_report_view
        rf = RequestFactory()
        req = rf.get('/sewing-statistics/daily-report/?tab=koson')
        req.user = self.superadmin
        res_koson = sewing_statistics_daily_report_view(req)
        self.assertEqual(res_koson.status_code, 200)
        self.assertIn("Косонсой тумани", res_koson.content.decode('utf-8'))

        req_uychi = rf.get('/sewing-statistics/daily-report/?tab=uychi')
        req_uychi.user = self.superadmin
        res_uychi = sewing_statistics_daily_report_view(req_uychi)
        self.assertEqual(res_uychi.status_code, 200)
        self.assertIn("Уйчи тумани", res_uychi.content.decode('utf-8'))

    def test_daily_report_image_preview_endpoint(self):
        self.client.force_login(self.superadmin)
        res = self.client.get('/sewing-statistics/daily-report/image-preview/?branch=HQ')
        self.assertEqual(res.status_code, 200)
        self.assertEqual(res['Content-Type'], 'image/png')
        self.assertTrue(len(res.content) > 1000)

    def test_daily_report_monthly_excel_export(self):
        self.client.force_login(self.superadmin)
        now = timezone.localdate()
        res = self.client.get(f'/sewing-statistics/daily-report/export-monthly/?year={now.year}&month={now.month}')
        self.assertEqual(res.status_code, 200)
        self.assertIn('application/vnd.openxmlformats-officedocument.spreadsheetml.sheet', res['Content-Type'])
        self.assertTrue(len(res.content) > 5000)

    def test_cyrillic_font_and_report_image_generation(self):
        from production.daily_image_reports import get_branch_daily_report_data, generate_branch_report_image, _get_font
        from PIL import ImageFont
        font = _get_font(16, bold=True)
        # Shrift FreeType TrueType bo'lishi kerak, load_default emas
        self.assertTrue(isinstance(font, ImageFont.FreeTypeFont))

        now = timezone.localdate()
        hq_data = get_branch_daily_report_data('HQ', now)
        hq_buf = generate_branch_report_image(hq_data)
        self.assertTrue(hq_buf.getvalue().startswith(b'\x89PNG\r\n\x1a\n'))
        self.assertGreater(len(hq_buf.getvalue()), 25000)

        uychi_data = get_branch_daily_report_data('UYCHI', now)
        uychi_buf = generate_branch_report_image(uychi_data)
        self.assertTrue(uychi_buf.getvalue().startswith(b'\x89PNG\r\n\x1a\n'))
        self.assertGreater(len(uychi_buf.getvalue()), 25000)

    def test_send_single_branch_report_handles_kicked_bot(self):
        from unittest.mock import patch, MagicMock
        from production.daily_image_reports import send_single_branch_report

        mock_resp = MagicMock()
        mock_resp.status_code = 403
        mock_resp.json.return_value = {
            'ok': False,
            'error_code': 403,
            'description': 'Forbidden: bot was kicked from the supergroup chat'
        }

        with patch('httpx.Client.post', return_value=mock_resp):
            result = send_single_branch_report('HQ')
            self.assertFalse(result['success'])
            self.assertIn("botini tekshiring", result['message'])
            self.assertIn("xabar/rasm yuborish ruxsati", result['message'])

    def test_daily_report_shablon_breakdown_matches_total(self):
        from production.daily_image_reports import get_branch_daily_report_data
        from production.models import OperationGroup, OperationGroupItem, Operation, ArticleOperation, Article, Order, OrderItem, CuttingBatch, CuttingBatchItem, Box, Ticket

        today = timezone.localdate()

        # 1. Shablonlar
        grp_futbolka = OperationGroup.objects.create(name="Futbolka Test Shablon")
        grp_xalat = OperationGroup.objects.create(name="Xalat Test Shablon")

        art_f = Article.objects.create(name="Futbolka Art", code="ART-TEST-F-1", operation_group=grp_futbolka)
        art_x = Article.objects.create(name="Xalat Art", code="ART-TEST-X-1", operation_group=grp_xalat)

        op_dazmol = Operation.objects.create(name="DAZMOL", code="DZ-TEST-1")
        ao_f = ArticleOperation.objects.create(article=art_f, operation=op_dazmol, price_per_unit=500, difficulty=18.0)
        ao_x = ArticleOperation.objects.create(article=art_x, operation=op_dazmol, price_per_unit=600, difficulty=22.0)

        # 2. Pastallar (4-patok uchun 2 ta Futbolka, 1 ta Xalat)
        ord_obj = Order.objects.create(order_number="ORD-TEST-DZ-99")
        oi_f = OrderItem.objects.create(order=ord_obj, article=art_f, quantity=1000)
        oi_x = OrderItem.objects.create(order=ord_obj, article=art_x, quantity=500)

        ois_f = OrderItemSize.objects.create(order_item=oi_f, size_name="L")
        ois_x = OrderItemSize.objects.create(order_item=oi_x, size_name="M")

        batch_f1 = CuttingBatch.objects.create(pastal_code="10-F1", assigned_screen=4, dispatch_status=CuttingBatch.DispatchStatus.ACCEPTED, order_item=oi_f)
        batch_f2 = CuttingBatch.objects.create(pastal_code="10-F2", assigned_screen=4, dispatch_status=CuttingBatch.DispatchStatus.ACCEPTED, order_item=oi_f)
        batch_x = CuttingBatch.objects.create(pastal_code="10-X1", assigned_screen=4, dispatch_status=CuttingBatch.DispatchStatus.ACCEPTED, order_item=oi_x)

        # 3. Begona pastal (7-patokniki, lekin 4-patok terminalida skanerlangan)
        batch_other = CuttingBatch.objects.create(pastal_code="10-OTHER", assigned_screen=7, dispatch_status=CuttingBatch.DispatchStatus.ACCEPTED, order_item=oi_x)

        # Qutilar
        cbi_f1 = CuttingBatchItem.objects.create(batch=batch_f1, order_item_size=ois_f, quantity=300)
        cbi_f2 = CuttingBatchItem.objects.create(batch=batch_f2, order_item_size=ois_f, quantity=200)
        cbi_x = CuttingBatchItem.objects.create(batch=batch_x, order_item_size=ois_x, quantity=500)
        cbi_other = CuttingBatchItem.objects.create(batch=batch_other, order_item_size=ois_x, quantity=150)

        box_f1 = Box.objects.create(order=ord_obj, cutting_batch_item=cbi_f1, box_number=1, quantity=300, assigned_screen=4, is_received_by_patok=True)
        box_f2 = Box.objects.create(order=ord_obj, cutting_batch_item=cbi_f2, box_number=2, quantity=200, assigned_screen=4, is_received_by_patok=True)
        box_x = Box.objects.create(order=ord_obj, cutting_batch_item=cbi_x, box_number=3, quantity=500, assigned_screen=4, is_received_by_patok=True)
        box_other = Box.objects.create(order=ord_obj, cutting_batch_item=cbi_other, box_number=4, quantity=150, assigned_screen=7, is_received_by_patok=True)

        # Biletlar (Dazmol stikerlari)
        Ticket.objects.create(box=box_f1, article_operation=ao_f, quantity=300, status=Ticket.Status.SCANNED, scanned_at=timezone.now(), screen_number=4)
        Ticket.objects.create(box=box_f2, article_operation=ao_f, quantity=200, status=Ticket.Status.SCANNED, scanned_at=timezone.now(), screen_number=4)
        Ticket.objects.create(box=box_x, article_operation=ao_x, quantity=500, status=Ticket.Status.SCANNED, scanned_at=timezone.now(), screen_number=4)
        # Begona quti 4-terminalda urilgan bo'lsa ham:
        Ticket.objects.create(box=box_other, article_operation=ao_x, quantity=150, status=Ticket.Status.SCANNED, scanned_at=timezone.now(), screen_number=4)

        # Hisobotni chaqiramiz
        data = get_branch_daily_report_data('HQ', today)
        row_4 = next(r for r in data['rows'] if r['screen_number'] == 4)

        # 4-patokda: 300 + 200 = 500 Futbolka, 500 Xalat bo'lishi kerak, jami = 1000! Begona 150 kirmaydi!
        self.assertEqual(row_4['dazmol_total'], 1000)
        self.assertEqual(len(row_4['products']), 2)
        prod_map = {p['shablon_name']: p['dazmol_qty'] for p in row_4['products']}
        self.assertEqual(prod_map['Futbolka Test Shablon'], 500)
        self.assertEqual(prod_map['Xalat Test Shablon'], 500)

        # Yig'indilar tengligi
        self.assertEqual(sum(p['dazmol_qty'] for p in row_4['products']), row_4['dazmol_total'])










