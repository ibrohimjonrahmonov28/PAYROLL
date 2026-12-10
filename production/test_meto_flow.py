"""
Yangi meto oqimi (beta, egasi talabi 2026-11-19): production/meto_flow.py, /meto-hub/yangi/ va OTK v2 (/control/v2/).
meto → tasnif → stiker → sklad (kg, konteyner) → Koson patogi yoki Uychi yuk xati (qaytarish bilan) → OTK v2 → sanoqchi.
"""
import datetime
import io
import json
from decimal import Decimal

from django.test import TestCase
from django.urls import reverse
from django.utils import timezone

from accounts.models import User, Worker
from production import meto_flow
from production.container_services import create_containers
from production.meto_flow import FlowError
from production.models import (Article, ArticleOperation, Box, Container, ContainerEvent, ControlSetting, CuttingBatch,
                               CuttingBatchItem, Operation, Order, OrderItem, OrderItemSize, PastalFlow, RepairReceipt,
                               Shipment, ShipmentPastal, Ticket)


class MetoFlowBase(TestCase):
    def setUp(self):
        self.admin = User.objects.create_superuser(username='mf_admin', password='x', role=User.Role.SUPER_ADMIN)
        self.meto = User.objects.create_user(username='mf_meto', password='x', role=User.Role.METO)
        self.tasnif = User.objects.create_user(username='mf_tasnif', password='x', role=User.Role.TASNIF)
        self.sticker = User.objects.create_user(username='mf_stiker', password='x', role=User.Role.STICKER)
        self.sklad = User.objects.create_user(username='mf_sklad', password='x', role=User.Role.METO_SKLAD)
        self.uychi = User.objects.create_user(username='mf_uychi', password='x', role=User.Role.UYCHI_SKLAD,
                                              branch=User.Branch.UYCHI)
        self.otk = User.objects.create_user(username='patokk3', password='x', role=User.Role.CONTROL, assigned_screen=3)
        self.article = Article.objects.create(code='ART-MF', name='Pijama')
        for seq, name in enumerate(('YON CHOK', 'DAZMOL'), start=1):
            operation = Operation.objects.create(name=name, code=name)
            ArticleOperation.objects.create(article=self.article, operation=operation,
                                            price_per_unit=Decimal('400'), sequence=seq)
        self.order = Order.objects.create(order_number='ZAK-MF', article=self.article, total_quantity=200,
                                          meto_beta=True, meto_beta_since=timezone.now() - datetime.timedelta(hours=1))
        self.order_item = OrderItem.objects.create(order=self.order, article=self.article, quantity=200)
        self.size_m = OrderItemSize.objects.create(order_item=self.order_item, size_name='M', planned_quantity=100)
        self.size_l = OrderItemSize.objects.create(order_item=self.order_item, size_name='L', planned_quantity=100)
        self.batch = self.cut('11-1')

    # ------------------------------------------------------------------ yordamchilar

    def cut(self, code, m=50, l=40, order_item=None):
        order_item = order_item or self.order_item
        batch = CuttingBatch.objects.create(order_item=order_item, pastal_code=code,
                                            batch_number=CuttingBatch.objects.filter(order_item=order_item).count() + 1)
        CuttingBatchItem.objects.create(batch=batch, order_item_size=self.size_m, quantity=m)
        CuttingBatchItem.objects.create(batch=batch, order_item_size=self.size_l, quantity=l)
        return batch

    def items(self, batch=None):
        return list((batch or self.batch).items.order_by('order_item_size__id', 'id'))

    def counts(self, m, l, batch=None):
        first, second = self.items(batch)
        return {first.id: m, second.id: l}

    def to_sklad(self, batch=None, meto=(49, 40), tasnif=(48, 40)):
        batch = batch or self.batch
        meto_flow.take_meto(batch, self.meto)
        meto_flow.finish_meto(batch, self.counts(*meto, batch=batch), self.meto)
        meto_flow.take_tasnif(batch, self.tasnif)
        meto_flow.finish_tasnif(batch, self.counts(*tasnif, batch=batch), self.tasnif)
        return meto_flow.get_flow(batch)

    def boxes(self, batch=None):
        return list(Box.objects.filter(cutting_batch_item__batch=batch or self.batch)
                    .exclude(status=Box.Status.CANCELLED).order_by('box_number'))

    def new_containers(self, count, kind='BIG'):
        first, last = create_containers(count, kind, self.sklad)
        return [Container.objects.get(number=n) for n in range(first, last + 1)]

    def ready(self, batch=None, kg='12.5'):
        """Skladda, bo'lingan, chop etilgan, kg yozilgan, hamma quti konteynerda -> konteyner kodlari."""
        batch = batch or self.batch
        self.to_sklad(batch)
        meto_flow.split_boxes(batch, {}, self.sticker)
        Box.objects.filter(cutting_batch_item__batch=batch).update(is_printed=True)
        meto_flow.sklad_receive(batch, kg, self.sklad)
        codes = []
        boxes = self.boxes(batch)
        for box, container in zip(boxes, self.new_containers(len(boxes))):
            meto_flow.link_container(f"CONTROL:{box.box_code}", container.code, self.sklad)
            codes.append(container.code)
        return codes

    def post_json(self, user, url, payload):
        self.client.force_login(user)
        return self.client.post(url, json.dumps(payload), content_type='application/json')


class MetoFlowStepsTest(MetoFlowBase):
    def test_new_flow_takes_unmetoed_beta_pastals_whenever_cut(self):
        # egasi 2026-11-25: har qanday faol zakaz sukut bo'yicha yangi tayyorlov oqimida;
        # eski oqim ishlagani (eski meto tasdiqlagan yoki bot patokka bergan), arxiv/bekor qilingan yoki
        # qo'lda eski oqimga o'tkazilgan (meto_beta=False) zakazlar eski oqimda qoladi
        untouched = self.cut('11-0')
        metoed = self.cut('11-7')
        metoed.items.update(status=CuttingBatchItem.Status.METO_CONFIRMED)
        dispatched = self.cut('11-8')
        CuttingBatch.objects.filter(id=dispatched.id).update(
            dispatch_status=CuttingBatch.DispatchStatus.DISPATCHED, assigned_screen=3)
        CuttingBatch.objects.filter(id__in=[untouched.id, metoed.id, dispatched.id]).update(
            created_at=self.order.meto_beta_since - datetime.timedelta(days=3))
        # Yangi yaratilgan oddiy zakaz (hech qanday belgi qo'yilmasdan) avtomatik yangi tayyorlov oqimida
        default_order = Order.objects.create(order_number='ZAK-AUTO', article=self.article)
        self.assertTrue(default_order.meto_beta and default_order.meto_beta_since)
        default_item = OrderItem.objects.create(order=default_order, article=self.article, quantity=10)
        auto_batch = CuttingBatch.objects.create(order_item=default_item, batch_number=1, pastal_code='11-10')
        # Arxivlangan zakaz va qo'lda eski oqimga o'tkazilgan zakaz yangi oqimga kirmaydi
        archived_order = Order.objects.create(order_number='ZAK-ARC', article=self.article, status=Order.Status.ARCHIVED)
        archived_item = OrderItem.objects.create(order=archived_order, article=self.article, quantity=10)
        archived_batch = CuttingBatch.objects.create(order_item=archived_item, batch_number=1, pastal_code='11-11')
        old_order = Order.objects.create(order_number='ZAK-OLD', article=self.article, meto_beta=False)
        old_item = OrderItem.objects.create(order=old_order, article=self.article, quantity=10)
        old_flow = CuttingBatch.objects.create(order_item=old_item, batch_number=1, pastal_code='11-9')

        self.assertEqual(set(meto_flow.v2_batches()), {self.batch, untouched, auto_batch})
        for batch in (untouched, auto_batch, metoed, dispatched, old_flow, archived_batch):
            batch.refresh_from_db()
            self.assertEqual(meto_flow.is_v2_batch(batch), batch in (untouched, auto_batch), batch.pastal_code)
        self.client.force_login(self.meto)
        res = self.client.get(reverse('meto_hub_flow_meto'))           # sahifa oqim yozuvlarini o'zi yaratadi
        self.assertEqual({c['batch'].id for c in res.context['waiting']}, {self.batch.id, untouched.id, auto_batch.id})
        self.assertEqual(set(PastalFlow.objects.values_list('batch_id', flat=True)),
                         {self.batch.id, untouched.id, auto_batch.id})

    def test_beta_toggle_since_resets_on_every_enable(self):
        order = Order.objects.create(order_number='ZAK-T', article=self.article)
        oi = OrderItem.objects.create(order=order, article=self.article, quantity=10)
        waiting_batch = CuttingBatch.objects.create(order_item=oi, batch_number=1, pastal_code='T-1')
        meto_flow.ensure_flows()
        self.assertTrue(order.meto_beta and order.meto_beta_since)
        self.assertTrue(PastalFlow.objects.filter(batch=waiting_batch, stage=PastalFlow.Stage.METO_WAIT).exists())
        since = order.meto_beta_since
        self.client.force_login(self.admin)
        url = reverse('meto_hub_flow_beta_toggle', args=[order.id])
        self.client.post(url)                                          # eski oqimga o'tkazildi
        order.refresh_from_db()
        self.assertFalse(order.meto_beta)
        # Hali olinmagan METO_WAIT yozuvi o'chadi — /tayyorlov/meto/ da ko'rinmaydi, eski /meto/ da qoladi
        self.assertFalse(PastalFlow.objects.filter(batch=waiting_batch).exists())
        self.assertFalse(meto_flow.is_v2_batch(waiting_batch))
        self.client.post(url)                                          # qayta yangi oqimga
        order.refresh_from_db()
        self.assertTrue(order.meto_beta)
        self.assertGreaterEqual(order.meto_beta_since, since)
        self.assertTrue(meto_flow.is_v2_batch(waiting_batch))
        self.client.force_login(self.meto)                             # faqat superadmin / admin
        self.client.post(url)
        order.refresh_from_db()
        self.assertTrue(order.meto_beta)

    def test_meto_then_tasnif_through_pages(self):
        flow_url = reverse('meto_hub_flow')
        self.client.force_login(self.meto)
        page = self.client.get(reverse('meto_hub_flow_meto'))
        self.assertEqual(page.context['tab'], 'meto')
        self.assertEqual([c['batch'].id for c in page.context['waiting']], [self.batch.id])
        self.client.post(reverse('meto_hub_flow_meto_take', args=[self.batch.id]))
        first, second = self.items()
        res = self.client.post(reverse('meto_hub_flow_meto_finish', args=[self.batch.id]), {f'qty_{first.id}': '49'},
                               follow=True)
        self.assertContains(res, 'L razmeri uchun sonni kiriting')   # bitta razmer bo'sh — saqlanmaydi
        self.client.post(reverse('meto_hub_flow_meto_finish', args=[self.batch.id]),
                         {f'qty_{first.id}': '49', f'qty_{second.id}': '40'})
        flow = meto_flow.get_flow(self.batch)
        self.assertEqual((flow.stage, flow.meto_done_by), (PastalFlow.Stage.TASNIF_WAIT, self.meto))
        self.assertEqual([i.flow_size.meto_qty for i in self.items()], [49, 40])

        # meto soni qulflangan: qayta tugatib bo'lmaydi; tasnifni metochi qila olmaydi
        with self.assertRaises(FlowError):
            meto_flow.finish_meto(self.batch, self.counts(10, 10), self.meto)
        self.client.post(reverse('meto_hub_flow_tasnif_take', args=[self.batch.id]))
        self.assertEqual(meto_flow.get_flow(self.batch).stage, PastalFlow.Stage.TASNIF_WAIT)

        self.client.force_login(self.tasnif)
        self.assertEqual([key for key, _ in self.client.get(flow_url).context['tabs']], ['tasnif'])
        self.client.post(reverse('meto_hub_flow_tasnif_take', args=[self.batch.id]))
        self.client.post(reverse('meto_hub_flow_tasnif_finish', args=[self.batch.id]),
                         {f'qty_{first.id}': '48', f'qty_{second.id}': '40'})
        flow = meto_flow.get_flow(self.batch)
        self.assertEqual((flow.stage, flow.branch, flow.tasnif_done_by), (PastalFlow.Stage.SKLAD, 'HQ', self.tasnif))
        self.assertEqual([(i.flow_size.meto_qty, i.flow_size.tasnif_qty) for i in self.items()], [(49, 48), (40, 40)])

    def test_split_uses_tasnif_count(self):
        self.to_sklad()
        self.client.force_login(self.sticker)
        first, second = self.items()
        self.client.post(reverse('meto_hub_flow_split', args=[self.batch.id]),
                         {f'boxes_{first.id}': '2', f'boxes_{second.id}': '1'})
        self.assertEqual([(b.razmer, b.quantity) for b in self.boxes()], [('M', 24), ('M', 24), ('L', 40)])
        first.refresh_from_db()
        self.assertEqual((first.real_quantity, first.status), (48, CuttingBatchItem.Status.METO_CONFIRMED))
        self.assertTrue(Ticket.objects.filter(box__in=self.boxes()).exists())
        with self.assertRaises(FlowError):   # ikkinchi marta bo'linmaydi
            meto_flow.split_boxes(self.batch, {}, self.sticker)

    def test_split_needs_article_operations(self):
        self.to_sklad()
        ArticleOperation.objects.filter(article=self.article).delete()
        with self.assertRaises(FlowError):
            meto_flow.split_boxes(self.batch, {}, self.sticker)
        self.assertFalse(self.boxes())

    def test_tasnif_count_editable_until_stickers_printed(self):
        self.to_sklad()
        meto_flow.split_boxes(self.batch, {}, self.sticker)
        old = self.boxes()
        meto_flow.update_tasnif_counts(self.batch, self.counts(45, 41), self.sticker)
        for box in old:   # chop etilmagan qutilar bekor — kodi o'zgarmaydi, o'chirilmaydi
            box.refresh_from_db()
            self.assertEqual(box.status, Box.Status.CANCELLED)
            self.assertFalse(box.tickets.exclude(status=Ticket.Status.CANCELLED).exists())
        meto_flow.split_boxes(self.batch, {}, self.sticker)
        self.assertEqual([b.quantity for b in self.boxes()], [45, 41])
        self.assertTrue(set(b.box_code for b in self.boxes()).isdisjoint(b.box_code for b in old))

        Box.objects.filter(id=self.boxes()[0].id).update(is_printed=True)
        with self.assertRaises(FlowError):
            meto_flow.update_tasnif_counts(self.batch, self.counts(40, 40), self.sticker)
        self.assertEqual([i.flow_size.tasnif_qty for i in self.items()], [45, 41])

    def test_sklad_receive_needs_valid_kg(self):
        self.to_sklad()
        for bad in ('', 'abc', '0', '-2', 'NaN', 'Infinity', '1e9'):
            with self.assertRaises(FlowError):
                meto_flow.sklad_receive(self.batch, bad, self.sklad)
        meto_flow.sklad_receive(self.batch, '12,5', self.sklad)
        self.batch.refresh_from_db()
        self.assertEqual(self.batch.actual_weight_kg, Decimal('12.5'))
        self.assertEqual(meto_flow.get_flow(self.batch).sklad_received_by, self.sklad)


class ContainerLinkTest(MetoFlowBase):
    def setUp(self):
        super().setUp()
        self.to_sklad()
        meto_flow.split_boxes(self.batch, {}, self.sticker)
        self.box_m, self.box_l = self.boxes()
        self.c1, self.c2, self.c3 = self.new_containers(3)

    def test_link_by_any_sticker_one_box_per_container(self):
        ticket = self.box_l.tickets.first()
        meto_flow.link_container(f"CONTROL:{self.box_m.box_code}", self.c1.code, self.sklad)
        meto_flow.link_container(ticket.stiker_code, f"kont-{self.c2.number}", self.sklad)
        self.c1.refresh_from_db()
        self.assertEqual((self.c1.box, self.c1.status), (self.box_m, Container.Status.FILLED))
        self.assertEqual(Container.objects.get(box=self.box_l), self.c2)
        self.assertTrue(ContainerEvent.objects.filter(container=self.c1, action=ContainerEvent.Action.LINKED,
                                                      box=self.box_m, user=self.sklad).exists())
        with self.assertRaises(FlowError):   # quti allaqachon konteynerda
            meto_flow.link_container(self.box_m.box_code, self.c3.code, self.sklad)
        with self.assertRaises(FlowError):   # konteyner bo'sh emas
            meto_flow.link_container(self.box_m.box_code, self.c2.code, self.sklad)

    def test_link_refuses_wrong_container_or_box(self):
        small = self.new_containers(1, 'SMALL')[0]
        uychi_busy = self.new_containers(1)[0]
        Container.objects.filter(id=uychi_busy.id).update(branch='UYCHI', status=Container.Status.IN_TRANSIT)
        old_order = Order.objects.create(order_number='ZAK-OLD', article=self.article)
        old_box = Box.objects.create(order=old_order, article=self.article, box_number=1, quantity=10, razmer='M')
        for box_code, container_code in ((self.box_m.box_code, small.code), (self.box_m.box_code, uychi_busy.code),
                                         (self.box_m.box_code, 'KONT-999999'), (old_box.box_code, self.c1.code),
                                         ('YOQ-123', self.c1.code)):
            with self.assertRaises(FlowError, msg=(box_code, container_code)):
                meto_flow.link_container(box_code, container_code, self.sklad)
        self.assertFalse(Container.objects.filter(box__isnull=False).exists())

    def test_empty_container_back_from_uychi_links_at_koson(self):
        # Uychida bo'shagan konteyner darhol mashinada Kosonga qaytadi (egasi 2026-11-21) — Kosonda uriladi
        returned = self.new_containers(1)[0]
        Container.objects.filter(id=returned.id).update(branch='UYCHI')
        meto_flow.link_container(self.box_m.box_code, returned.code, self.sklad)
        returned.refresh_from_db()
        self.assertEqual((returned.branch, returned.status, returned.box), ('HQ', Container.Status.FILLED, self.box_m))
        self.assertTrue(ContainerEvent.objects.filter(container=returned, action=ContainerEvent.Action.RECEIVED,
                                                      branch='HQ', note__contains="bo'sh qaytdi").exists())

    def test_lost_label_unlink_by_sticker_then_relink(self):
        meto_flow.link_container(self.box_m.box_code, self.c1.code, self.sklad)
        meto_flow.unlink(f"CONTROL:{self.box_m.box_code}", self.sklad)   # konteyner QR yo'qolgan — stiker uriladi
        self.c1.refresh_from_db()
        self.assertEqual((self.c1.box, self.c1.status), (None, Container.Status.EMPTY))
        self.assertTrue(ContainerEvent.objects.filter(container=self.c1, action=ContainerEvent.Action.UNLINKED).exists())
        meto_flow.link_container(self.box_m.box_code, self.c2.code, self.sklad)
        self.assertEqual(Container.objects.get(box=self.box_m), self.c2)

    def test_scanner_api_two_steps(self):
        self.client.force_login(self.sklad)
        resolved = self.client.get(reverse('meto_hub_flow_api_resolve'), {'code': f"CONTROL:{self.box_m.box_code}"}).json()
        self.assertEqual((resolved['kind'], resolved['box'], resolved['container']), ('box', self.box_m.box_code, None))
        res = self.post_json(self.sklad, reverse('meto_hub_flow_api_link'), {'box': self.box_m.box_code, 'container': self.c1.code})
        self.assertEqual(res.json()['status'], 'OK')
        resolved = self.client.get(reverse('meto_hub_flow_api_resolve'), {'code': self.c1.code}).json()
        self.assertEqual((resolved['kind'], resolved['box'], resolved['state']), ('container', self.box_m.box_code, 'Skladda'))
        res = self.post_json(self.sklad, reverse('meto_hub_flow_api_link'), {'box': self.box_l.box_code, 'container': self.c1.code})
        self.assertEqual(res.status_code, 400)
        res = self.post_json(self.sklad, reverse('meto_hub_flow_api_unlink'), {'code': self.c1.code})
        self.assertEqual(res.json()['status'], 'OK')
        # Uychi skladi Koson pastalini biriktira olmaydi
        res = self.post_json(self.uychi, reverse('meto_hub_flow_api_link'), {'box': self.box_m.box_code, 'container': self.c1.code})
        self.assertEqual(res.status_code, 400)
        self.assertFalse(Container.objects.filter(box__isnull=False).exists())

    def resolve(self, code):
        self.client.force_login(self.sklad)
        return self.client.get(reverse('meto_hub_flow_api_resolve'), {'code': code})

    def test_resolve_container_first_with_tablet_dash(self):
        # Planshet: avval konteyner (qo'lda yozilgan, klaviatura uzun chiziqcha qo'ygan), keyin stiker
        data = self.resolve(f"KONT–{self.c1.number:06d}").json()
        self.assertEqual((data['kind'], data['code'], data['problem']), ('container', self.c1.code, None))
        data = self.resolve(f"CONTROL:{self.box_m.box_code}").json()
        self.assertEqual((data['kind'], data['problem']), ('box', None))
        res = self.post_json(self.sklad, reverse('meto_hub_flow_api_link'), {'box': data['box'], 'container': self.c1.code})
        self.assertEqual(res.json()['status'], 'OK')
        self.assertIn('allaqachon', self.resolve(self.c1.code).json()['problem'])
        self.assertIn('allaqachon', self.resolve(self.box_m.box_code).json()['problem'])

    def test_resolve_explains_missing_container_and_cyrillic(self):
        res = self.resolve('KONT-000050')
        self.assertEqual(res.status_code, 400)
        self.assertIn("KONT-000050 konteyneri tizimda yo'q", res.json()['message'])
        self.assertIn(self.c3.code, res.json()['message'])   # oxirgi yaratilgani
        self.assertIn('kirill', self.resolve('ЛЩТЕ-000050').json()['message'])
        self.assertIn('«YOQ-123»', self.resolve('YOQ-123').json()['message'])

    def test_resolve_flags_unlinkable_container_or_box(self):
        small = self.new_containers(1, 'SMALL')[0]
        self.assertIn('kichik', self.resolve(small.code).json()['problem'])
        Container.objects.filter(id=self.c2.id).update(status=Container.Status.IN_TRANSIT)
        self.assertIn("bo'sh emas", self.resolve(self.c2.code).json()['problem'])
        old_order = Order.objects.create(order_number='ZAK-OLD2', article=self.article)
        old_box = Box.objects.create(order=old_order, article=self.article, box_number=1, quantity=10, razmer='M')
        self.assertIn('yangi meto oqimida emas', self.resolve(old_box.box_code).json()['problem'])
        Box.objects.filter(id=self.box_l.id).update(status=Box.Status.CANCELLED)
        self.assertIn('bekor qilingan', self.resolve(self.box_l.box_code).json()['problem'])
        PastalFlow.objects.filter(batch=self.batch).update(stage=PastalFlow.Stage.TASNIF_WORK)
        self.assertIn('skladda emas', self.resolve(self.box_m.box_code).json()['problem'])


class DispatchTest(MetoFlowBase):
    def test_give_to_koson_patok_needs_every_container(self):
        codes = self.ready()
        with self.assertRaises(FlowError):
            meto_flow.give_to_patok(self.batch, 3, codes[:1], self.sklad)
        with self.assertRaises(FlowError):   # Uychi patogi Koson skladidan berilmaydi
            meto_flow.give_to_patok(self.batch, 16, codes, self.sklad)
        self.assertEqual(meto_flow.get_flow(self.batch).stage, PastalFlow.Stage.SKLAD)

        meto_flow.give_to_patok(self.batch, 3, [c.lower() for c in codes], self.sklad)
        self.batch.refresh_from_db()
        self.assertEqual((self.batch.dispatch_status, self.batch.assigned_branch, self.batch.assigned_screen),
                         (CuttingBatch.DispatchStatus.DISPATCHED, 'HQ', 3))   # master planshetida qabul qiladi
        self.assertEqual({b.assigned_screen for b in self.boxes()}, {3})
        self.assertEqual(set(Container.objects.values_list('status', flat=True)), {Container.Status.AT_PATOK})
        self.assertEqual(meto_flow.get_flow(self.batch).stage, PastalFlow.Stage.AT_PATOK)

    def test_unlinked_box_or_missing_kg_stops_pastal(self):
        codes = self.ready()
        meto_flow.unlink(codes[0], self.sklad)
        with self.assertRaises(FlowError):
            meto_flow.give_to_patok(self.batch, 3, codes, self.sklad)
        other = self.cut('11-2')
        self.to_sklad(other)
        meto_flow.split_boxes(other, {}, self.sticker)
        Box.objects.filter(cutting_batch_item__batch=other).update(is_printed=True)
        with self.assertRaises(FlowError) as error:
            meto_flow.give_to_patok(other, 3, [], self.sklad)
        self.assertIn('kg', str(error.exception))

    def test_give_api_and_check_list(self):
        codes = self.ready()
        self.client.force_login(self.sklad)
        check = self.client.get(reverse('meto_hub_flow_api_check'), {'batches': str(self.batch.id)}).json()
        self.assertEqual([r['container'] for r in check['batches'][0]['rows']], codes)
        res = self.post_json(self.sklad, reverse('meto_hub_flow_api_give'),
                             {'batch_id': self.batch.id, 'screen': 3, 'scanned': codes[:1]})
        self.assertEqual(res.status_code, 400)
        self.assertIn('skaner qilinmagan', res.json()['message'])
        res = self.post_json(self.uychi, reverse('meto_hub_flow_api_give'),
                             {'batch_id': self.batch.id, 'screen': 3, 'scanned': codes})
        self.assertEqual(res.status_code, 400)   # Uychi skladi Koson patogiga bermaydi
        res = self.post_json(self.sklad, reverse('meto_hub_flow_api_give'),
                             {'batch_id': self.batch.id, 'screen': 3, 'scanned': codes})
        self.assertEqual(res.json()['status'], 'OK')

    def test_master_reject_returns_pastal_to_sklad(self):
        codes = self.ready()
        meto_flow.give_to_patok(self.batch, 3, codes, self.sklad)
        CuttingBatch.objects.filter(id=self.batch.id).update(
            dispatch_status=CuttingBatch.DispatchStatus.WAITING, assigned_screen=None, rejection_reason='Noto\'g\'ri model')
        meto_flow.sync_rejected_flows()
        self.assertEqual(meto_flow.get_flow(self.batch).stage, PastalFlow.Stage.SKLAD)
        self.assertEqual(set(Container.objects.values_list('status', flat=True)), {Container.Status.FILLED})
        self.assertEqual(ContainerEvent.objects.filter(action=ContainerEvent.Action.RETURNED).count(), len(codes))

    def test_container_state_patok_ichida_after_first_sticker_scan(self):
        codes = self.ready()
        meto_flow.give_to_patok(self.batch, 3, codes, self.sklad)
        container = Container.objects.get(box=self.boxes()[0])
        self.assertEqual(meto_flow.container_state(container), 'Patok oldida')
        Ticket.objects.filter(id=self.boxes()[0].tickets.first().id).update(status=Ticket.Status.SCANNED)
        self.assertEqual(meto_flow.container_state(container), 'Patok ichida')


class UychiShipmentTest(MetoFlowBase):
    def setUp(self):
        super().setUp()
        self.codes = self.ready()
        self.shipment = meto_flow.create_shipment([self.batch], self.codes, self.sklad, vehicle='01a123bc', driver='Ali')
        self.line = self.shipment.lines.get()

    def test_shipment_moves_containers(self):
        self.assertEqual((self.shipment.number, self.shipment.vehicle_number), ('YX-000001', '01A123BC'))
        self.assertEqual(meto_flow.get_flow(self.batch).stage, PastalFlow.Stage.IN_TRANSIT)
        self.assertEqual(set(Container.objects.values_list('status', flat=True)), {Container.Status.IN_TRANSIT})
        with self.assertRaises(FlowError):   # yo'ldagi pastal patokka berilmaydi
            meto_flow.give_to_patok(self.batch, 3, self.codes, self.sklad)

    def test_uychi_accepts_only_complete_then_gives_to_its_patok(self):
        with self.assertRaises(FlowError):
            meto_flow.receive_line(self.line, self.codes[:1], self.uychi)
        line, missing = meto_flow.receive_line(self.line, self.codes, self.uychi)
        self.assertEqual((line.status, missing), (ShipmentPastal.Status.ACCEPTED, []))
        self.shipment.refresh_from_db()
        self.assertEqual(self.shipment.status, Shipment.Status.CLOSED)
        flow = meto_flow.get_flow(self.batch)
        self.assertEqual((flow.stage, flow.branch), (PastalFlow.Stage.SKLAD, 'UYCHI'))
        self.assertEqual(set(Container.objects.values_list('status', 'branch')), {(Container.Status.FILLED, 'UYCHI')})

        with self.assertRaises(FlowError):   # Koson patogi emas
            meto_flow.give_to_patok(self.batch, 3, self.codes, self.uychi)
        meto_flow.give_to_patok(self.batch, 16, self.codes, self.uychi)   # U3
        self.batch.refresh_from_db()
        self.assertEqual((self.batch.dispatch_status, self.batch.assigned_branch, self.batch.accepted_by),
                         (CuttingBatch.DispatchStatus.ACCEPTED, 'UYCHI', self.uychi))   # berish = qabul
        self.assertEqual({b.assigned_screen for b in self.boxes()}, {16})

    def test_uychi_returns_incomplete_and_koson_takes_it_back(self):
        back = meto_flow.return_line(self.line, self.uychi, 'Bitta konteyner yo\'q')
        self.line.refresh_from_db()
        self.assertEqual(self.line.status, ShipmentPastal.Status.RETURNED)
        self.assertEqual((back.source_branch, back.destination_branch, back.status), ('UYCHI', 'HQ', Shipment.Status.IN_TRANSIT))
        back_line = back.lines.get()
        self.assertEqual(back_line.batch, self.batch)
        with self.assertRaises(FlowError):   # qaytarishni qaytarib bo'lmaydi
            meto_flow.return_line(back_line, self.uychi)

        line, missing = meto_flow.receive_line(back_line, self.codes[1:], self.sklad)   # Koson har holda qabul qiladi
        self.assertEqual(missing, self.codes[:1])
        flow = meto_flow.get_flow(self.batch)
        self.assertEqual((flow.stage, flow.branch), (PastalFlow.Stage.SKLAD, 'HQ'))
        self.assertEqual(set(Container.objects.values_list('status', 'branch')), {(Container.Status.FILLED, 'HQ')})
        self.assertTrue(ContainerEvent.objects.filter(container__number=Container.objects.get(box=self.boxes()[0]).number,
                                                      note__contains='skaner qilinmadi').exists())

    def test_receive_and_return_api_permissions(self):
        url = reverse('meto_hub_flow_api_receive', args=[self.line.id])
        self.assertEqual(self.post_json(self.sklad, url, {'scanned': self.codes}).status_code, 400)   # Uychi qabul qiladi
        self.assertEqual(self.post_json(self.uychi, url, {'scanned': self.codes}).json()['status'], 'OK')
        printed = self.client.get(reverse('meto_hub_shipment_print', args=[self.shipment.id]))
        self.assertContains(printed, 'YX-000001')
        self.assertContains(printed, '11-1')


class OtkV2Test(MetoFlowBase):
    def setUp(self):
        super().setUp()
        codes = self.ready()
        meto_flow.give_to_patok(self.batch, 3, codes, self.sklad)
        self.box = self.boxes()[0]                                  # M, 48 dona
        self.big = Container.objects.get(box=self.box)
        self.small, self.small2 = self.new_containers(2, 'SMALL')
        self.client.force_login(self.otk)

    def submit(self, **payload):
        return self.client.post(reverse('control:v2_api_submit'), json.dumps(dict(box_id=self.box.id, **payload)),
                                content_type='application/json')

    def test_page_and_lookup_show_containers(self):
        self.assertContains(self.client.get(reverse('control:v2_home')), 'OTK v2')
        data = self.client.get(reverse('control:v2_api_lookup'), {'code': f"CONTROL:{self.box.box_code}"}).json()
        self.assertEqual((data['box']['container_flow'], data['box']['big_container']), (True, self.big.code))

    def test_repair_needs_an_empty_small_container(self):
        for code in ('', self.big.code, 'KONT-999999'):
            res = self.submit(mode='INITIAL', total_qty=48, repair_qty=3, repair_container=code)
            self.assertEqual((res.status_code, res.json()['status']), (400, 'CONTAINER'), code)
        self.assertFalse(RepairReceipt.objects.exists())
        self.box.refresh_from_db()
        self.assertFalse(self.box.is_controlled or self.box.controlled_repair_qty)

        res = self.submit(mode='INITIAL', total_qty=48, repair_qty=3, repair_container=self.small.code)
        self.assertEqual(res.json()['status'], 'OK', res.content)
        receipt = RepairReceipt.objects.get(box=self.box)
        self.small.refresh_from_db()
        self.assertEqual((self.small.status, self.small.repair_receipt), (Container.Status.IN_REPAIR, receipt))
        self.big.refresh_from_db()
        # Egasi talabi (2026-11-25): OTK birinchi tekshiruvi bilan katta konteyner darhol bo'shaydi (1-sort bo'lsa ham)
        self.assertEqual((self.big.status, self.big.box), (Container.Status.EMPTY, None))
        self.assertEqual(
            ContainerEvent.objects.filter(container=self.big, action=ContainerEvent.Action.RELEASED).count(), 1
        )

    def test_no_first_sort_releases_big_container_at_once(self):
        res = self.submit(mode='INITIAL', total_qty=48, second_sort_qty=48)
        self.assertEqual(res.json()['status'], 'OK', res.content)
        self.big.refresh_from_db()
        self.assertEqual((self.big.status, self.big.box), (Container.Status.EMPTY, None))
        self.assertTrue(ContainerEvent.objects.filter(container=self.big, action=ContainerEvent.Action.RELEASED).exists())

    def test_re_repair_keeps_the_same_small_container(self):
        self.submit(mode='INITIAL', total_qty=48, repair_qty=3, repair_container=self.small.code)
        res = self.submit(mode='REPAIR_RETURN', defect_qty=0, re_repair_qty=1)
        self.assertEqual(res.json()['status'], 'OK', res.content)
        second = RepairReceipt.objects.get(box=self.box, cycle=2)
        self.small.refresh_from_db()
        self.assertEqual((self.small.status, self.small.repair_receipt), (Container.Status.IN_REPAIR, second))
        self.submit(mode='REPAIR_RETURN', defect_qty=0, re_repair_qty=0)   # oxirgisi tuzaldi — sanoqchini kutadi
        self.small.refresh_from_db()
        self.assertEqual((self.small.status, self.small.repair_receipt), (Container.Status.AT_PATOK, second))
        self.small2.refresh_from_db()
        self.assertEqual(self.small2.status, Container.Status.EMPTY)

    def test_repair_without_fixed_items_releases_small_container(self):
        self.submit(mode='INITIAL', total_qty=48, repair_qty=2, repair_container=self.small.code)
        self.submit(mode='REPAIR_RETURN', defect_qty=2, re_repair_qty=0)
        self.small.refresh_from_db()
        self.assertEqual((self.small.status, self.small.repair_receipt), (Container.Status.EMPTY, None))

    def test_old_box_works_like_control(self):
        old_order = Order.objects.create(order_number='ZAK-OLD', article=self.article)
        old_box = Box.objects.create(order=old_order, article=self.article, box_number=1, quantity=20, razmer='M',
                                     assigned_screen=3)
        res = self.client.post(reverse('control:v2_api_submit'),
                               json.dumps({'box_id': old_box.id, 'mode': 'INITIAL', 'total_qty': 20, 'repair_qty': 2}),
                               content_type='application/json')
        self.assertEqual(res.json()['status'], 'OK', res.content)
        self.assertTrue(RepairReceipt.objects.filter(box=old_box).exists())
        self.assertEqual(Container.objects.filter(status=Container.Status.IN_REPAIR).count(), 0)

    def test_counter_scan_releases_containers(self):
        from production.packing_services import take_paper
        Order.objects.filter(id=self.order.id).update(packing_beta=True)
        counter = User.objects.create_user(username='mf_sanoqchi', password='x', role=User.Role.COUNTER)
        packer = Worker.objects.create(worker_id='W-950', first_name='Taxlovchi', last_name='Bir')
        self.submit(mode='INITIAL', total_qty=48, repair_qty=3, repair_container=self.small.code)
        # Katta konteyner OTK da allaqachon bo'shagan bo'lishi kerak
        self.big.refresh_from_db()
        self.assertEqual((self.big.status, self.big.box), (Container.Status.EMPTY, None))
        # Sanoqchi CONTROL qog'ozini urganda xatosiz o'tadi; kichik ta'mir konteyneri esa hali qaytmagan
        scan, error = take_paper(f"CONTROL:{self.box.box_code}", packer, counter)
        self.assertIsNone(error)
        self.small.refresh_from_db()
        self.assertEqual(self.small.status, Container.Status.IN_REPAIR)   # ta'mir cheki hali qaytmagan

        self.submit(mode='REPAIR_RETURN', defect_qty=0, re_repair_qty=0)
        scan, error = take_paper(f"TAMIR1:{self.box.box_code}", packer, counter)
        self.assertIsNone(error)
        self.small.refresh_from_db()
        self.assertEqual((self.small.status, self.small.repair_receipt), (Container.Status.EMPTY, None))


class FlowAccessTest(MetoFlowBase):
    def test_role_tabs(self):
        expected = {
            self.meto: ['meto', 'sklad', 'yukxat'], self.tasnif: ['tasnif'], self.sticker: ['stiker'],
            self.sklad: ['sklad', 'yukxat'], self.uychi: ['uychi', 'yukxat'],
            self.admin: ['meto', 'tasnif', 'stiker', 'sklad', 'uychi', 'yukxat', 'zakazlar'],
        }
        for user, tabs in expected.items():
            self.client.force_login(user)
            hub = self.client.get(reverse('meto_hub_flow'))
            self.assertEqual([key for key, _ in hub.context['tabs']], tabs, user)
            for t in tabs:
                self.assertContains(hub, reverse(f'meto_hub_flow_{t}'))
        self.client.force_login(self.tasnif)
        self.assertRedirects(
            self.client.get(reverse('meto_hub_flow_sklad')),
            reverse('meto_hub_flow'),
            fetch_redirect_response=False,
        )
        self.assertRedirects(
            self.client.get(reverse('meto_hub_flow'), {'tab': 'sklad'}),
            reverse('meto_hub_flow'),
            fetch_redirect_response=False,
        )

    def test_new_roles_stay_inside_new_flow(self):
        for user in (self.tasnif, self.sklad, self.uychi):
            self.client.force_login(user)
            for path in ('/meto-hub/', reverse('production:order_list'), '/meto/'):
                self.assertRedirects(self.client.get(path), reverse('meto_hub_flow'), fetch_redirect_response=False)
        self.client.force_login(self.sklad)
        self.assertEqual(self.client.get(reverse('meto_hub_containers')).status_code, 200)
        self.client.force_login(self.uychi)
        self.assertNotContains(self.client.get(reverse('meto_hub_containers')), reverse('meto_hub_container_create'))
        self.client.force_login(self.tasnif)
        self.assertRedirects(self.client.get(reverse('meto_hub_containers')), reverse('meto_hub_flow'),
                             fetch_redirect_response=False)

    def test_branch_admin_reaches_uychi_tab(self):
        branch_admin = User.objects.create_user(username='mf_filial', password='x', role=User.Role.BRANCH_ADMIN,
                                                branch=User.Branch.UYCHI)
        self.client.force_login(branch_admin)
        hub = self.client.get(reverse('meto_hub_flow'))
        self.assertEqual([key for key, _ in hub.context['tabs']], ['uychi', 'yukxat'])
        res = self.client.get(reverse('meto_hub_flow_uychi'))
        self.assertEqual(res.context['tab'], 'uychi')
        self.assertRedirects(self.client.get('/meto-hub/'), reverse('superadmin_payroll'), fetch_redirect_response=False)

    def test_login_redirects_new_roles(self):
        self.client.logout()
        res = self.client.post(reverse('root_login'), {'username': 'mf_tasnif', 'password': 'x'})
        self.assertRedirects(res, reverse('meto_hub_flow'), fetch_redirect_response=False)

    def test_other_roles_cannot_open_flow(self):
        master = User.objects.create_user(username='mf_master', password='x', role=User.Role.MASTER)
        self.client.force_login(master)
        self.assertNotEqual(self.client.get(reverse('meto_hub_flow')).status_code, 200)
        self.assertNotEqual(self.client.get(reverse('meto_hub_flow_meto')).status_code, 200)
        self.assertEqual(self.post_json(master, reverse('meto_hub_flow_api_link'), {}).status_code, 403)

    def test_every_tab_renders_with_data(self):
        self.ready()
        second = self.cut('11-2')
        third = self.cut('11-3')
        meto_flow.take_meto(third, self.meto)
        codes = [c.code for c in Container.objects.filter(box__cutting_batch_item__batch=self.batch)]
        meto_flow.give_to_patok(self.batch, 3, codes, self.sklad)
        self.client.force_login(self.admin)
        for tab in ('meto', 'tasnif', 'stiker', 'sklad', 'uychi', 'yukxat', 'zakazlar'):
            res = self.client.get(reverse(f'meto_hub_flow_{tab}'))
            self.assertEqual((res.status_code, res.context['tab']), (200, tab))
        res = self.client.get(reverse('meto_hub_flow_meto'))
        self.assertEqual([c['batch'].id for c in res.context['waiting']], [second.id])
        self.assertEqual([c['batch'].id for c in res.context['working']], [third.id])
        res = self.client.get(reverse('meto_hub_flow_sklad'))
        self.assertEqual([c['patok_code'] for c in res.context['patok_rows']], ['K3'])
        self.assertContains(res, 'Patok oldida')
        detail = self.client.get(reverse('meto_hub_container_detail', args=[Container.objects.get(box=self.boxes()[0]).number]))
        self.assertContains(detail, self.boxes()[0].box_code)


class TayyorlovMetoUpgradeTest(MetoFlowBase):
    def test_tayyorlov_url_and_legacy_redirects(self):
        self.assertEqual(reverse('meto_hub_flow'), '/tayyorlov/')
        self.assertEqual(reverse('meto_hub_flow_meto'), '/tayyorlov/meto/')
        self.assertEqual(reverse('meto_hub_flow_tasnif'), '/tayyorlov/tasnif/')
        self.assertEqual(reverse('meto_hub_containers'), '/tayyorlov/konteynerlar/')
        self.client.force_login(self.admin)
        hub = self.client.get('/tayyorlov/')
        self.assertEqual([c['key'] for c in hub.context['bosh_cards']], ['meto', 'tasnif', 'stiker', 'sklad'])
        self.assertEqual([c['key'] for c in hub.context['filial_cards']], ['uychi', 'yukxat'])
        self.assertEqual([c['key'] for c in hub.context['utility_cards']], ['konteynerlar', 'zakazlar'])
        self.assertContains(hub, 'href="/tayyorlov/meto/" target="_blank"')
        self.assertContains(hub, 'href="/tayyorlov/tasnif/" target="_blank"')
        self.assertContains(hub, 'href="/tayyorlov/konteynerlar/" target="_blank"')

        # Alohida bo'lim sahifasida qolgan bo'limlarga havola bo'lmasligi shart
        meto_page = self.client.get('/tayyorlov/meto/')
        for forbidden in ('/tayyorlov/tasnif/', '/tayyorlov/stiker/', '/tayyorlov/sklad/', '/tayyorlov/uychi/',
                          '/tayyorlov/yukxat/', '/tayyorlov/zakazlar/', '/tayyorlov/konteynerlar/', '/meto-hub/'):
            self.assertNotContains(meto_page, f'href="{forbidden}"')
        cont_page = self.client.get('/tayyorlov/konteynerlar/')
        for forbidden in ('/tayyorlov/meto/', '/tayyorlov/tasnif/', '/meto-hub/'):
            self.assertNotContains(cont_page, f'href="{forbidden}"')

        self.assertRedirects(
            self.client.get('/tayyorlov/meto'),
            '/tayyorlov/meto/',
            status_code=301,
            fetch_redirect_response=False,
        )
        self.assertRedirects(
            self.client.get('/tayyorlov/?tab=meto&q=11-1'),
            '/tayyorlov/meto/?q=11-1',
            fetch_redirect_response=False,
        )
        self.assertRedirects(
            self.client.get('/meto-hub/yangi/?tab=meto&q=11-1'),
            '/tayyorlov/?tab=meto&q=11-1',
            fetch_redirect_response=False,
        )
        self.assertRedirects(
            self.client.get('/meto-hub/konteynerlar/?tur=BIG'),
            '/tayyorlov/konteynerlar/?tur=BIG',
            fetch_redirect_response=False,
        )
        self.client.force_login(self.tasnif)
        self.assertNotContains(self.client.get('/tayyorlov/'), '/tayyorlov/konteynerlar/')
        self.assertRedirects(
            self.client.get('/tayyorlov/konteynerlar/'),
            '/tayyorlov/',
            fetch_redirect_response=False,
        )

    def test_meto_cancel_note_and_typo_guard(self):
        self.client.force_login(self.meto)
        take_res = self.client.post(reverse('meto_hub_flow_meto_take', args=[self.batch.id]))
        self.assertRedirects(take_res, '/tayyorlov/meto/', fetch_redirect_response=False)
        self.assertEqual(meto_flow.get_flow(self.batch).stage, PastalFlow.Stage.METO_WORK)
        with self.assertRaises(FlowError):   # allaqachon qabul qilingan
            meto_flow.take_meto(self.batch, self.admin)

        self.client.post(reverse('meto_hub_flow_meto_cancel', args=[self.batch.id]))
        flow = meto_flow.get_flow(self.batch)
        self.assertEqual((flow.stage, flow.meto_taken_by), (PastalFlow.Stage.METO_WAIT, None))

        self.client.post(reverse('meto_hub_flow_meto_take', args=[self.batch.id]))
        first, second = self.items()
        from unittest.mock import patch
        with patch.object(meto_flow, 'ENFORCE_CUT_DIFF_LIMIT', True):
            with self.assertRaises(FlowError):   # cheklov yoqilganda 50 o'rniga 5000 yozishdan himoya
                meto_flow.finish_meto(self.batch, {first.id: 5000, second.id: 40}, self.meto)

        # Hozircha cheklov o'chiq — kesimdan katta farq qilsa ham qabul qilinadi
        big_batch = self.cut('P-BIG-DIFF', m=50, l=40)
        b_first, b_second = self.items(big_batch)
        meto_flow.take_meto(big_batch, self.meto)
        meto_flow.finish_meto(big_batch, {b_first.id: 5000, b_second.id: 40}, self.meto)
        self.assertEqual(meto_flow.get_flow(big_batch).stage, PastalFlow.Stage.TASNIF_WAIT)

        self.client.post(
            reverse('meto_hub_flow_meto_finish', args=[self.batch.id]),
            {f'qty_{first.id}': '48', f'qty_{second.id}': '40', 'meto_note': '2 qavat yetmadi'},
        )
        flow = meto_flow.get_flow(self.batch)
        self.assertEqual((flow.stage, flow.meto_note), (PastalFlow.Stage.TASNIF_WAIT, '2 qavat yetmadi'))

    def test_meto_search_and_pagination_for_thousands(self):
        for idx in range(2, 36):
            self.cut(f'P-{idx:03d}')
        self.client.force_login(self.meto)
        page1 = self.client.get(reverse('meto_hub_flow_meto'))
        self.assertEqual(page1.context['kpi']['wait_count'], 35)
        self.assertEqual(len(page1.context['waiting']), 30)
        page2 = self.client.get(reverse('meto_hub_flow_meto'), {'pw': 2})
        self.assertEqual(len(page2.context['waiting']), 5)
        filtered = self.client.get(reverse('meto_hub_flow_meto'), {'q': 'P-015'})
        self.assertEqual([c['batch'].pastal_code for c in filtered.context['waiting']], ['P-015'])

    def test_old_meto_blocks_taken_tayyorlov_batches_and_split_handles_zero_and_recount(self):
        self.client.force_login(self.meto)
        first, second = self.items()
        meto_flow.take_meto(self.batch, self.meto)          # yangi metoda olindi — endi faqat yangi oqimniki
        self.client.post(reverse('meto_confirm_item', args=[first.id]), {'real_quantity': '50'})
        first.refresh_from_db()
        self.assertEqual(first.status, CuttingBatchItem.Status.CUT_ENTERED)
        self.assertFalse(Box.objects.filter(cutting_batch_item=first).exists())
        meto_flow.cancel_meto(self.batch, self.meto)        # to_sklad o'zi qaytadan oladi

        self.to_sklad(tasnif=(45, 0))
        meto_flow.split_boxes(self.batch, {}, self.sticker)
        second.refresh_from_db()
        self.assertEqual((second.real_quantity, second.status), (0, CuttingBatchItem.Status.STICKERS_PRINTED))

        meto_flow.update_tasnif_counts(self.batch, self.counts(30, 10), self.sticker)
        meto_flow.split_boxes(self.batch, {}, self.sticker)
        first.refresh_from_db()
        self.assertEqual(first.boxes_created_qty, 30)


class MetoTwoShiftsTest(MetoFlowBase):
    def test_shift_boundary_calculations(self):
        from unittest.mock import patch
        import zoneinfo
        from production.shifts import get_shift_for_timestamp, get_shift_info, get_work_day_shifts, TASHKENT_TZ

        # 1-smena: 08:00 - 18:00
        s1_dt = datetime.datetime(2026, 11, 20, 10, 30, 0, tzinfo=TASHKENT_TZ)
        s1_info = get_shift_info(s1_dt)
        self.assertEqual(s1_info['shift_num'], 1)
        self.assertEqual(s1_info['shift_label'], '1-smena')
        self.assertEqual(s1_info['work_date'], datetime.date(2026, 11, 20))
        self.assertEqual(s1_info['shift_start'], datetime.datetime(2026, 11, 20, 8, 0, tzinfo=TASHKENT_TZ))
        self.assertEqual(s1_info['shift_end'], datetime.datetime(2026, 11, 20, 18, 0, tzinfo=TASHKENT_TZ))

        # 2-smena (kechqurun): 18:00 - 23:59
        s2_eve_dt = datetime.datetime(2026, 11, 20, 20, 0, 0, tzinfo=TASHKENT_TZ)
        s2_eve_info = get_shift_info(s2_eve_dt)
        self.assertEqual(s2_eve_info['shift_num'], 2)
        self.assertEqual(s2_eve_info['shift_label'], '2-smena')
        self.assertEqual(s2_eve_info['work_date'], datetime.date(2026, 11, 20))
        self.assertEqual(s2_eve_info['shift_start'], datetime.datetime(2026, 11, 20, 18, 0, tzinfo=TASHKENT_TZ))
        self.assertEqual(s2_eve_info['shift_end'], datetime.datetime(2026, 11, 21, 8, 0, tzinfo=TASHKENT_TZ))

        # 2-smena (yarim tundan keyin, masalan 21-kuni 03:00): 19/20-kunning tungi smenasiga tegishli!
        s2_morn_dt = datetime.datetime(2026, 11, 21, 3, 30, 0, tzinfo=TASHKENT_TZ)
        s2_morn_info = get_shift_info(s2_morn_dt)
        self.assertEqual(s2_morn_info['shift_num'], 2)
        self.assertEqual(s2_morn_info['shift_label'], '2-smena')
        self.assertEqual(s2_morn_info['work_date'], datetime.date(2026, 11, 20)) # 20-kunning ish kuni!
        self.assertEqual(s2_morn_info['shift_start'], datetime.datetime(2026, 11, 20, 18, 0, tzinfo=TASHKENT_TZ))
        self.assertEqual(s2_morn_info['shift_end'], datetime.datetime(2026, 11, 21, 8, 0, tzinfo=TASHKENT_TZ))

        # 21-kuni ertalab 08:00 dan yangi 1-smena boshlanadi
        s1_next_dt = datetime.datetime(2026, 11, 21, 8, 0, 0, tzinfo=TASHKENT_TZ)
        s1_next_info = get_shift_info(s1_next_dt)
        self.assertEqual(s1_next_info['shift_num'], 1)
        self.assertEqual(s1_next_info['work_date'], datetime.date(2026, 11, 21))

        # get_work_day_shifts
        day_shifts = get_work_day_shifts(datetime.date(2026, 11, 20))
        self.assertEqual(day_shifts['shift1']['start'], datetime.datetime(2026, 11, 20, 8, 0, tzinfo=TASHKENT_TZ))
        self.assertEqual(day_shifts['shift1']['end'], datetime.datetime(2026, 11, 20, 18, 0, tzinfo=TASHKENT_TZ))
        self.assertEqual(day_shifts['shift2']['start'], datetime.datetime(2026, 11, 20, 18, 0, tzinfo=TASHKENT_TZ))
        self.assertEqual(day_shifts['shift2']['end'], datetime.datetime(2026, 11, 21, 8, 0, tzinfo=TASHKENT_TZ))

    def test_meto_kpi_and_history_by_shifts(self):
        from unittest.mock import patch
        from production.shifts import TASHKENT_TZ
        from production.models import PastalFlowSize

        # 3 ta pastal tayyorlaymiz:
        # P1: 2026-11-20 10:00 da (1-smena: 50 + 40 = 90 dona)
        # P2: 2026-11-20 20:00 da (2-smena kechqurun: 48 + 40 = 88 dona)
        # P3: 2026-11-21 04:00 da (2-smena yarim tundan keyin: 50 + 40 = 90 dona -> 20-kunning 2-smenasiga kiradi!)
        b1 = self.cut('P-S1')
        b2 = self.cut('P-S2-EVE')
        b3 = self.cut('P-S2-NIGHT')

        f1 = meto_flow.take_meto(b1, self.meto)
        meto_flow.finish_meto(b1, self.counts(50, 40, batch=b1), self.meto)
        f1.meto_done_at = datetime.datetime(2026, 11, 20, 10, 0, 0, tzinfo=TASHKENT_TZ)
        f1.save(update_fields=['meto_done_at'])

        f2 = meto_flow.take_meto(b2, self.meto)
        meto_flow.finish_meto(b2, self.counts(48, 40, batch=b2), self.meto)
        f2.meto_done_at = datetime.datetime(2026, 11, 20, 20, 0, 0, tzinfo=TASHKENT_TZ)
        f2.save(update_fields=['meto_done_at'])

        f3 = meto_flow.take_meto(b3, self.meto)
        meto_flow.finish_meto(b3, self.counts(50, 40, batch=b3), self.meto)
        f3.meto_done_at = datetime.datetime(2026, 11, 21, 4, 0, 0, tzinfo=TASHKENT_TZ)
        f3.save(update_fields=['meto_done_at'])

        self.client.force_login(self.meto)

        # 1) Hozirgi vaqt 2026-11-20 14:00 (1-smena payti) bo'lsa:
        with patch('django.utils.timezone.localtime', return_value=datetime.datetime(2026, 11, 20, 14, 0, 0, tzinfo=TASHKENT_TZ)):
            res = self.client.get(reverse('meto_hub_flow_meto'))
            self.assertEqual(res.status_code, 200)
            kpi = res.context['kpi']
            # Joriy smena = 1-smena: faqat P1 (1 ta pastal, 90 dona)
            self.assertEqual(kpi['shift_done_count'], 1)
            self.assertEqual(kpi['shift_done_qty'], 90)
            self.assertEqual(kpi['today_done_count'], 1)
            # Kun jami (P1 + P2 + P3 = 3 ta pastal, 90 + 88 + 90 = 268 dona)
            self.assertEqual(kpi['day_done_count'], 3)
            self.assertEqual(kpi['day_done_qty'], 268)
            # Smena kesimida
            self.assertEqual(kpi['s1_done_count'], 1)
            self.assertEqual(kpi['s1_done_qty'], 90)
            self.assertEqual(kpi['s2_done_count'], 2)
            self.assertEqual(kpi['s2_done_qty'], 178)

            # HTML tekshiruvi: faol smena, ko'rsatkichlar va smena tanlagich
            content = res.content.decode('utf-8')
            self.assertIn("Faol: 1-smena (kunduzgi)", content)
            self.assertIn("1-smena: <b class=\"text-slate-200\">1</b> p", content)
            self.assertIn("2-smena: <b class=\"text-slate-200\">2</b> p", content)
            self.assertIn("Kun jami: <b class=\"text-white\">3</b> p", content)
            self.assertIn('name="smena"', content)

        # 2) Hozirgi vaqt 2026-11-21 02:00 (2-smena tungi vaqt) bo'lsa:
        with patch('django.utils.timezone.localtime', return_value=datetime.datetime(2026, 11, 21, 2, 0, 0, tzinfo=TASHKENT_TZ)):
            res = self.client.get(reverse('meto_hub_flow_meto'))
            kpi = res.context['kpi']
            # Joriy smena = 2-smena (20-kunning tungi smenasi): P2 va P3 (2 ta pastal, 178 dona)
            self.assertEqual(kpi['shift_done_count'], 2)
            self.assertEqual(kpi['shift_done_qty'], 178)
            self.assertEqual(kpi['today_done_count'], 2)
            self.assertIn("Faol: 2-smena (tungi)", res.content.decode('utf-8'))

        # 3) Filtrlar tekshiruvi (smena=current, s1, s2, day)
        with patch('django.utils.timezone.localtime', return_value=datetime.datetime(2026, 11, 20, 14, 0, 0, tzinfo=TASHKENT_TZ)):
            # Faqat 1-smena
            res_s1 = self.client.get(reverse('meto_hub_flow_meto'), {'smena': 's1'})
            done_codes_s1 = [c['batch'].pastal_code for c in res_s1.context['done_cards']]
            self.assertEqual(done_codes_s1, ['P-S1'])

            # Faqat 2-smena
            res_s2 = self.client.get(reverse('meto_hub_flow_meto'), {'smena': 's2'})
            done_codes_s2 = [c['batch'].pastal_code for c in res_s2.context['done_cards']]
            self.assertEqual(sorted(done_codes_s2), ['P-S2-EVE', 'P-S2-NIGHT'])

            # Joriy smena (14:00 da joriy smena = 1-smena)
            res_cur = self.client.get(reverse('meto_hub_flow_meto'), {'smena': 'current'})
            done_codes_cur = [c['batch'].pastal_code for c in res_cur.context['done_cards']]
            self.assertEqual(done_codes_cur, ['P-S1'])

            # Bugungi 24 soatlik ish kuni (hammasi)
            res_day = self.client.get(reverse('meto_hub_flow_meto'), {'smena': 'day'})
            done_codes_day = [c['batch'].pastal_code for c in res_day.context['done_cards']]
            self.assertEqual(sorted(done_codes_day), ['P-S1', 'P-S2-EVE', 'P-S2-NIGHT'])

    def test_meto_ui_steppers_chips_and_holat_visibility(self):
        b = self.cut('P-UI-1')
        meto_flow.take_meto(b, self.meto)
        self.client.force_login(self.meto)

        # Faol holatda: qidiruv, avto-yangilash, stepperlar, tezkor izohlar va tarix jadvali mavjud
        res_faol = self.client.get(reverse('meto_hub_flow_meto'))
        html_faol = res_faol.content.decode('utf-8')
        self.assertIn('id="meto-search-input"', html_faol)
        self.assertIn('id="btn-auto-refresh"', html_faol)
        self.assertIn('btn-step-minus', html_faol)
        self.assertIn('btn-step-plus', html_faol)
        self.assertIn('onfocus="this.select()"', html_faol)
        self.assertIn('meto-note-chips', html_faol)
        self.assertIn('Tugatilgan pastallar tarixi', html_faol)

        # Faqat kutmoqda holatida: tugatilganlar tarixi yashiriladi
        res_wait = self.client.get(reverse('meto_hub_flow_meto'), {'holat': 'wait'})
        html_wait = res_wait.content.decode('utf-8')
        self.assertNotIn('Tugatilgan pastallar tarixi', html_wait)

        # Faqat meto bo'lmoqda holatida: tugatilganlar tarixi yashiriladi
        res_work = self.client.get(reverse('meto_hub_flow_meto'), {'holat': 'work'})
        html_work = res_work.content.decode('utf-8')
        self.assertNotIn('Tugatilgan pastallar tarixi', html_work)

        # Tugatilganlar tarixi tanlanganda: tarix jadvali ko'rinadi
        res_done = self.client.get(reverse('meto_hub_flow_meto'), {'holat': 'done'})
        html_done = res_done.content.decode('utf-8')
        self.assertIn('Tugatilgan pastallar tarixi', html_done)

    def test_tasnif_lifecycle_take_cancel_finish(self):
        b = self.cut('T-LIFE-1', m=50, l=40)
        # Metoni yakunlaymiz -> pastal TASNIF_WAIT holatiga o'tadi
        meto_flow.take_meto(b, self.meto)
        meto_flow.finish_meto(b, self.counts(49, 39, batch=b), self.meto)
        flow = meto_flow.get_flow(b)
        self.assertEqual(flow.stage, PastalFlow.Stage.TASNIF_WAIT)

        # 1) Qabul qilish (take_tasnif)
        flow = meto_flow.take_tasnif(b, self.tasnif)
        self.assertEqual(flow.stage, PastalFlow.Stage.TASNIF_WORK)
        self.assertEqual(flow.tasnif_taken_by, self.tasnif)
        self.assertIsNotNone(flow.tasnif_taken_at)

        # 2) Bekor qilish (cancel_tasnif) -> yana TASNIF_WAIT ga qaytadi
        flow = meto_flow.cancel_tasnif(b, self.tasnif)
        self.assertEqual(flow.stage, PastalFlow.Stage.TASNIF_WAIT)
        self.assertIsNone(flow.tasnif_taken_by)
        self.assertIsNone(flow.tasnif_taken_at)

        # 3) Qayta qabul qilish: cheklov yoqilganda haddan tashqari katta son bloklanadi, o'chiq holatda qabul qilinadi
        from unittest.mock import patch
        meto_flow.take_tasnif(b, self.tasnif)
        with patch.object(meto_flow, 'ENFORCE_CUT_DIFF_LIMIT', True):
            with self.assertRaises(FlowError):
                meto_flow.finish_tasnif(b, self.counts(999999, 40, batch=b), self.tasnif)

        b_big = self.cut('T-LIFE-BIG', m=50, l=40)
        meto_flow.take_meto(b_big, self.meto)
        meto_flow.finish_meto(b_big, self.counts(500, 40, batch=b_big), self.meto)
        meto_flow.take_tasnif(b_big, self.tasnif)
        flow_big = meto_flow.finish_tasnif(b_big, self.counts(500, 40, batch=b_big), self.tasnif)
        self.assertEqual(flow_big.stage, PastalFlow.Stage.SKLAD)

        # 4) Aniq sonlar bilan tugatish -> SKLAD bosqichiga o'tadi (Meto ombori)
        flow = meto_flow.finish_tasnif(b, self.counts(48, 40, batch=b), self.tasnif)
        self.assertEqual(flow.stage, PastalFlow.Stage.SKLAD)
        self.assertEqual(flow.tasnif_done_by, self.tasnif)
        self.assertIsNotNone(flow.tasnif_done_at)

        # Razmerlar tekshiruvi: meto vs tasnif
        from production.models import PastalFlowSize
        sizes = {s.item.order_item_size.size_name: s for s in PastalFlowSize.objects.filter(item__batch=b)}
        self.assertEqual(sizes['M'].meto_qty, 49)
        self.assertEqual(sizes['M'].tasnif_qty, 48)
        self.assertEqual(sizes['L'].meto_qty, 39)
        self.assertEqual(sizes['L'].tasnif_qty, 40)

    def test_tasnif_two_shifts(self):
        from unittest.mock import patch
        from production.shifts import TASHKENT_TZ

        b1 = self.cut('T-S1', m=50, l=40)
        b2 = self.cut('T-S2-EVE', m=50, l=40)
        b3 = self.cut('T-S2-NIGHT', m=50, l=40)

        for b in (b1, b2, b3):
            meto_flow.take_meto(b, self.meto)
            meto_flow.finish_meto(b, self.counts(50, 40, batch=b), self.meto)

        f1 = meto_flow.take_tasnif(b1, self.tasnif)
        meto_flow.finish_tasnif(b1, self.counts(50, 40, batch=b1), self.tasnif)
        f1.tasnif_done_at = datetime.datetime(2026, 11, 20, 10, 0, 0, tzinfo=TASHKENT_TZ)
        f1.save(update_fields=['tasnif_done_at'])

        f2 = meto_flow.take_tasnif(b2, self.tasnif)
        meto_flow.finish_tasnif(b2, self.counts(48, 40, batch=b2), self.tasnif)
        f2.tasnif_done_at = datetime.datetime(2026, 11, 20, 20, 0, 0, tzinfo=TASHKENT_TZ)
        f2.save(update_fields=['tasnif_done_at'])

        f3 = meto_flow.take_tasnif(b3, self.tasnif)
        meto_flow.finish_tasnif(b3, self.counts(50, 40, batch=b3), self.tasnif)
        f3.tasnif_done_at = datetime.datetime(2026, 11, 21, 4, 0, 0, tzinfo=TASHKENT_TZ)
        f3.save(update_fields=['tasnif_done_at'])

        self.client.force_login(self.tasnif)

        # 1) Hozirgi vaqt 2026-11-20 14:00 (1-smena payti) bo'lsa:
        with patch('django.utils.timezone.localtime', return_value=datetime.datetime(2026, 11, 20, 14, 0, 0, tzinfo=TASHKENT_TZ)):
            res = self.client.get(reverse('meto_hub_flow_tasnif'))
            self.assertEqual(res.status_code, 200)
            kpi = res.context['kpi']
            # Joriy smena = 1-smena: b1 (1 ta pastal, 90 dona)
            self.assertEqual(kpi['shift_done_count'], 1)
            self.assertEqual(kpi['shift_done_qty'], 90)
            # Kun jami (b1 + b2 + b3 = 3 ta pastal, 90 + 88 + 90 = 268 dona)
            self.assertEqual(kpi['day_done_count'], 3)
            self.assertEqual(kpi['day_done_qty'], 268)
            # Smena kesimida
            self.assertEqual(kpi['s1_done_count'], 1)
            self.assertEqual(kpi['s1_done_qty'], 90)
            self.assertEqual(kpi['s2_done_count'], 2)
            self.assertEqual(kpi['s2_done_qty'], 178)

            content = res.content.decode('utf-8')
            self.assertIn("Faol: 1-smena (kunduzgi)", content)
            self.assertIn("1-smena: <b class=\"text-slate-200\">1</b> p", content)
            self.assertIn("2-smena: <b class=\"text-slate-200\">2</b> p", content)
            self.assertIn("Kun jami: <b class=\"text-white\">3</b> p", content)

        # 2) Smena filtrlari
        with patch('django.utils.timezone.localtime', return_value=datetime.datetime(2026, 11, 20, 14, 0, 0, tzinfo=TASHKENT_TZ)):
            # Faqat 1-smena
            res_s1 = self.client.get(reverse('meto_hub_flow_tasnif'), {'smena': 's1'})
            done_codes_s1 = [c['batch'].pastal_code for c in res_s1.context['done_cards']]
            self.assertEqual(done_codes_s1, ['T-S1'])

            # Faqat 2-smena
            res_s2 = self.client.get(reverse('meto_hub_flow_tasnif'), {'smena': 's2'})
            done_codes_s2 = [c['batch'].pastal_code for c in res_s2.context['done_cards']]
            self.assertEqual(sorted(done_codes_s2), ['T-S2-EVE', 'T-S2-NIGHT'])

    def test_tasnif_ui_elements_and_two_columns(self):
        # 1 ta kutmoqda, 1 ta ishda
        b_wait = self.cut('T-WAIT', m=50, l=40)
        meto_flow.take_meto(b_wait, self.meto)
        meto_flow.finish_meto(b_wait, self.counts(50, 40, batch=b_wait), self.meto)

        b_work = self.cut('T-WORK', m=50, l=40)
        meto_flow.take_meto(b_work, self.meto)
        meto_flow.finish_meto(b_work, self.counts(49, 39, batch=b_work), self.meto)
        meto_flow.take_tasnif(b_work, self.tasnif)

        self.client.force_login(self.tasnif)
        res = self.client.get(reverse('meto_hub_flow_tasnif'))
        self.assertEqual(res.status_code, 200)
        html = res.content.decode('utf-8')

        # 2 tomonli ekran: chapda Qabul qilish / Qaytarish, o'ngda Pastalni tugatish + butun ekran oynasi
        self.assertIn("Tasnif kutmoqda", html)
        self.assertIn("Tasnif bo'lmoqda", html)
        self.assertIn("Qabul qilish", html)
        self.assertIn("Qaytarish", html)
        self.assertIn("Qabulni bekor qilish", html)
        self.assertIn("Pastalni tugatish", html)
        self.assertIn('id="tasnif-finish-modal"', html)
        self.assertIn('id="tfm-btn-save"', html)
        self.assertIn('id="tfm-btn-cancel"', html)
        self.assertIn('id="tasnif-return-modal"', html)
        self.assertIn('id="tasnif-search-input"', html)
        # Egasi talabi: Tasnifda tugatilganlar tarixi kerak emas
        self.assertNotIn('Tugatilgan pastallar tarixi', html)

        # POST orqali bekor qilish (qabul qilingan pastal kutmoqda ga qaytadi)
        cancel_url = reverse('meto_hub_flow_tasnif_cancel', args=[b_work.id])
        res_cancel = self.client.post(cancel_url)
        self.assertEqual(res_cancel.status_code, 302)
        flow_work = meto_flow.get_flow(b_work)
        self.assertEqual(flow_work.stage, PastalFlow.Stage.TASNIF_WAIT)

        # POST orqali qabul qilish (kutmoqda -> ishda)
        take_url = reverse('meto_hub_flow_tasnif_take', args=[b_wait.id])
        res_take = self.client.post(take_url)
        self.assertEqual(res_take.status_code, 302)
        flow_wait = meto_flow.get_flow(b_wait)
        self.assertEqual(flow_wait.stage, PastalFlow.Stage.TASNIF_WORK)

        # POST orqali tugatish -> tasnif soni pastal ma'lumotlariga yoziladi va SKLAD / Stikerga o'tadi
        item_m, item_l = self.items(b_wait)
        finish_url = reverse('meto_hub_flow_tasnif_finish', args=[b_wait.id])
        res_finish = self.client.post(finish_url, {
            f'qty_{item_m.id}': 49,
            f'qty_{item_l.id}': 40,
        })
        self.assertEqual(res_finish.status_code, 302)
        flow_wait.refresh_from_db()
        self.assertEqual(flow_wait.stage, PastalFlow.Stage.SKLAD)
        item_m.refresh_from_db()
        item_l.refresh_from_db()
        self.assertEqual((item_m.real_quantity, item_l.real_quantity), (49, 40))

    def test_tasnif_return_to_meto_and_resubmit(self):
        b = self.cut('T-RET-1', m=50, l=40)
        meto_flow.take_meto(b, self.meto)
        meto_flow.finish_meto(b, self.counts(48, 39, batch=b), self.meto)
        self.assertEqual(meto_flow.get_flow(b).stage, PastalFlow.Stage.TASNIF_WAIT)

        # Tasnif masteri pastalni sabab bilan Metoga qaytaradi
        self.client.force_login(self.tasnif)
        res = self.client.post(
            reverse('meto_hub_flow_tasnif_return', args=[b.id]),
            {'reason': 'Nomerovka xato'},
        )
        self.assertEqual(res.status_code, 302)
        flow = meto_flow.get_flow(b)
        self.assertEqual(flow.stage, PastalFlow.Stage.METO_WAIT)
        self.assertIsNone(flow.meto_done_at)
        self.assertEqual(flow.tasnif_return_reason, 'Nomerovka xato')
        self.assertEqual(flow.tasnif_returned_by, self.tasnif)
        self.assertIsNotNone(flow.tasnif_returned_at)

        # Meto sahifasida «Tasnifdan qaytarildi» va sababi ko'rinadi
        self.client.force_login(self.meto)
        meto_page = self.client.get(reverse('meto_hub_flow_meto'))
        self.assertContains(meto_page, 'Tasnifdan qaytarildi')
        self.assertContains(meto_page, 'Nomerovka xato')

        # Meto qayta qabul qilib tugatganda qaytarish belgilari tozalanib, yana Tasnifga boradi
        meto_flow.take_meto(b, self.meto)
        meto_flow.finish_meto(b, self.counts(50, 40, batch=b), self.meto)
        flow.refresh_from_db()
        self.assertEqual(flow.stage, PastalFlow.Stage.TASNIF_WAIT)
        self.assertEqual(flow.tasnif_return_reason, '')
        self.assertIsNone(flow.tasnif_returned_at)

    def test_tayyorlov_stiker_1to1_flow_from_tasnif_split_edit_and_print(self):
        from production.pastal_info import build_pastal_info

        # 1) Meto → Tasnif: tasnif soni (48, 40) pastal ma'lumotlariga yoziladi
        self.to_sklad(meto=(49, 40), tasnif=(48, 40))
        first, second = self.items()
        first.refresh_from_db()
        second.refresh_from_db()
        self.assertEqual((first.real_quantity, second.real_quantity), (48, 40))

        # Pastal ma'lumotlarida (pastal_info) ham tasnif soni ko'rinadi
        pinfo = build_pastal_info(self.batch)
        self.assertEqual(pinfo['totals']['tasnif'], 88)
        self.assertEqual([s['tasnif_qty'] for s in pinfo['sizes']], [48, 40])
        self.assertIn("Tasnif tugatildi", [e['title'] for e in pinfo['timeline']])

        # 2) Stikerchi /tayyorlov/stiker/ ga kiradi (1 ga 1 nusxa — buyurtma avtomatik ro'yxatda!)
        self.client.force_login(self.sticker)
        dash = self.client.get(reverse('meto_hub_flow_stiker'))
        self.assertEqual(dash.status_code, 200)
        self.assertEqual(dash.context['total_unsplit_pastals'], 1)
        self.assertEqual(dash.context['unprinted_orders_count'], 1)
        self.assertEqual([row['order'].id for row in dash.context['orders_data']], [self.order.id])
        self.assertContains(dash, self.order.order_number)
        self.assertContains(dash, '88 dona')
        # Boshqa Tayyorlov bo'limlariga link yo'q
        for forbidden in ('/tayyorlov/meto/', '/tayyorlov/tasnif/', '/tayyorlov/sklad/', '/stickers/'):
            self.assertNotContains(dash, f'href="{forbidden}"')

        # 3) Buyurtma qutilari sahifasi (/tayyorlov/stiker/orders/<id>/)
        order_url = reverse('tayyorlov_stiker_order_boxes', args=[self.order.id])
        order_page = self.client.get(order_url)
        self.assertEqual(order_page.status_code, 200)
        self.assertEqual(order_page.context['unsplit_pastals_count'], 1)
        self.assertContains(order_page, 'PC: 11-1')
        self.assertContains(order_page, "Qutilarga bo'lish")
        for forbidden in ('/tayyorlov/meto/', '/tayyorlov/tasnif/', '/tayyorlov/sklad/', '/stickers/'):
            self.assertNotContains(order_page, f'href="{forbidden}"')

        # 4) Lazy-loading partial: hali bo'linmagan -> Tasnif soni (48, 40) bilan bo'lish oynasi
        partial_url = reverse('tayyorlov_stiker_batch_boxes', args=[self.order.id, self.batch.id])
        partial_before = self.client.get(partial_url)
        self.assertEqual(partial_before.status_code, 200)
        self.assertTrue(partial_before.context['can_split'])
        self.assertContains(partial_before, f'name="qty_{first.id}" value="48"')
        self.assertContains(partial_before, f'name="qty_{second.id}" value="40"')
        self.assertContains(partial_before, "Qutilarga bo'lish va stikerlarni yaratish")

        # 5) Stikerchi xato tufayli M razmerni 48 -> 47 ga qo'lda o'zgartirib 2 ta qutiga bo'ladi
        split_res = self.client.post(
            reverse('meto_hub_flow_split', args=[self.batch.id]),
            {
                f'qty_{first.id}': '47',
                f'qty_{second.id}': '40',
                f'boxes_{first.id}': '2',
                f'boxes_{second.id}': '1',
                'next': f"{order_url}?open_batch={self.batch.id}",
            },
        )
        self.assertRedirects(split_res, f"{order_url}?open_batch={self.batch.id}", fetch_redirect_response=False)
        self.assertEqual([(b.razmer, b.quantity) for b in self.boxes()], [('M', 24), ('M', 23), ('L', 40)])
        first.refresh_from_db()
        self.assertEqual((first.flow_size.tasnif_qty, first.real_quantity), (47, 47))

        # 6) Partial qayta yuklanganda qutilar jadvali va chop etilguncha o'zgartirish bloki ko'rinadi
        partial_after = self.client.get(partial_url)
        self.assertFalse(partial_after.context['can_split'])
        self.assertTrue(partial_after.context['can_edit_tasnif'])
        self.assertEqual(partial_after.context['total_boxes_count'], 3)
        self.assertContains(partial_after, "Tasnif sonini o'zgartirish va qutilarni qayta bo'lish")

        # 7) Bitta qutini AJAX orqali chop etildi belgilash -> endi tasnif sonini o'zgartirish qulflanadi
        b0 = self.boxes()[0]
        mark_box_res = self.client.post(
            reverse('tayyorlov_stiker_mark_box_printed', args=[b0.id]),
            HTTP_X_REQUESTED_WITH='XMLHttpRequest',
        )
        self.assertEqual(mark_box_res.status_code, 200)
        self.assertEqual(mark_box_res.json()['status'], 'ok')
        b0.refresh_from_db()
        self.assertTrue(b0.is_printed)

        partial_locked = self.client.get(partial_url)
        self.assertFalse(partial_locked.context['can_edit_tasnif'])

        # 8) Butun pastalni AJAX orqali chop etildi belgilash -> buyurtma Tikuvga Berilganlar ga o'tadi
        mark_batch_res = self.client.post(
            reverse('tayyorlov_stiker_mark_batch_printed', args=[self.order.id, self.batch.id]),
            HTTP_X_REQUESTED_WITH='XMLHttpRequest',
        )
        self.assertEqual(mark_batch_res.status_code, 200)
        self.assertEqual(mark_batch_res.json()['status'], 'ok')
        self.assertEqual(mark_batch_res.json()['count'], 2)

        dash_done = self.client.get(reverse('meto_hub_flow_stiker'), {'status': 'printed'})
        self.assertEqual([row['order'].id for row in dash_done.context['orders_data']], [self.order.id])
        dash_unprinted = self.client.get(reverse('meto_hub_flow_stiker'), {'status': 'unprinted'})
        self.assertEqual(dash_unprinted.context['orders_data'], [])

        # 9) Eski /stickers/ bo'limiga tegilmagan — o'z holicha ishlaydi
        old_stickers = self.client.get(reverse('sticker_dashboard'))
        self.assertEqual(old_stickers.status_code, 200)


class MetoTabletTest(MetoFlowBase):
    """Meto Planshet (Tablet) interfeysi va uning 3 ta asosiy funksiyasi testlari."""

    def test_tablet_access_and_views(self):
        # 1) Anonim foydalanuvchi loginga yo'naltiriladi
        resp = self.client.get(reverse('meto_hub_tablet'))
        self.assertEqual(resp.status_code, 302)

        # 2) Sklad xodimi planshetga kiradi — Kosonda 3 ta skaner bo'limi (ortiqcha bo'limlar olib tashlangan)
        self.client.force_login(self.sklad)
        res = self.client.get(reverse('meto_hub_tablet'))
        self.assertEqual(res.status_code, 200)
        self.assertContains(res, "METO PLANSHET")
        self.assertContains(res, "1. Biriktirish")
        self.assertContains(res, "2. Yuk Xati")
        self.assertContains(res, "3. Patokka Berish")
        self.assertNotContains(res, "Meto Sklad")
        self.assertNotContains(res, 'id="mode-storage"')
        self.assertNotContains(res, 'id="sub-ship-load-view"')
        self.assertNotContains(res, 'id="link-stepper"')
        self.assertNotContains(res, '(20/20)')
        self.assertNotContains(res, "20/20 to'liq")
        self.assertNotIn('patok_rows', res.context)
        self.assertNotIn('recent_events', res.context)
        self.assertEqual(self.client.get(f"{reverse('meto_hub_tablet')}?mode=storage").context['default_mode'], 'link')

        # 3) /tayyorlov/planshet/ alias ham 200 beradi
        res_alias = self.client.get(reverse('meto_hub_planshet'))
        self.assertEqual(res_alias.status_code, 200)

        # 4) State API JSON qaytaradi
        api_res = self.client.get(reverse('meto_hub_tablet_state'))
        self.assertEqual(api_res.status_code, 200)
        data = api_res.json()
        self.assertEqual(data['status'], 'OK')
        self.assertIn('empty_containers', data)
        self.assertIn('sklad_cards', data)

    def test_tablet_operations_link_and_unlink(self):
        self.client.force_login(self.sklad)
        self.to_sklad()
        meto_flow.split_boxes(self.batch, {self.items()[0].id: {'boxes': 1}, self.items()[1].id: {'boxes': 1}}, self.sticker)
        box = self.boxes()[0]
        c = Container.objects.create(number=901, branch='HQ')

        # 1) Skaner orqali qutini aniqlash (resolve)
        resolve_res = self.client.get(f"{reverse('meto_hub_flow_api_resolve')}?code={box.box_code}")
        self.assertEqual(resolve_res.status_code, 200)
        self.assertEqual(resolve_res.json()['kind'], 'box')
        self.assertEqual(resolve_res.json()['box'], box.box_code)

        # 2) Quti va konteynerni biriktirish (link)
        link_res = self.client.post(
            reverse('meto_hub_flow_api_link'),
            data={'box': box.box_code, 'container': c.code},
            content_type='application/json'
        )
        self.assertEqual(link_res.status_code, 200)
        self.assertEqual(link_res.json()['status'], 'OK')
        c.refresh_from_db()
        self.assertEqual(c.box_id, box.id)
        self.assertEqual(c.status, Container.Status.FILLED)

        # 3) Bekor qilish (unlink)
        unlink_res = self.client.post(
            reverse('meto_hub_flow_api_unlink'),
            data={'code': c.code},
            content_type='application/json'
        )
        self.assertEqual(unlink_res.status_code, 200)
        self.assertEqual(unlink_res.json()['status'], 'OK')
        c.refresh_from_db()
        self.assertIsNone(c.box_id)
        self.assertEqual(c.status, Container.Status.EMPTY)

    def test_tablet_operations_patok_dispatch(self):
        self.client.force_login(self.sklad)
        self.to_sklad()
        meto_flow.split_boxes(self.batch, {self.items()[0].id: {'boxes': 1}, self.items()[1].id: {'boxes': 1}}, self.sticker)
        boxes = self.boxes()
        for b in boxes:
            b.is_printed = True
            b.save(update_fields=['is_printed'])
        c1 = Container.objects.create(number=902, branch='HQ', box=boxes[0], status=Container.Status.FILLED)
        c2 = Container.objects.create(number=903, branch='HQ', box=boxes[1], status=Container.Status.FILLED)

        # Sklad qabul (kg)
        flow = meto_flow.get_flow(self.batch)
        flow.sklad_received_at = timezone.now()
        flow.sklad_received_by = self.sklad
        flow.save()
        self.batch.actual_weight_kg = Decimal('38.5')
        self.batch.save(update_fields=['actual_weight_kg'])

        # 1) api_check
        check_res = self.client.get(f"{reverse('meto_hub_flow_api_check')}?batches={self.batch.id}")
        self.assertEqual(check_res.status_code, 200)
        self.assertEqual(len(check_res.json()['batches'][0]['rows']), 2)

        # 2) Patokka berish (api_give)
        give_res = self.client.post(
            reverse('meto_hub_flow_api_give'),
            data={'batch_id': self.batch.id, 'screen': 3, 'scanned': [c1.code, c2.code]},
            content_type='application/json'
        )
        self.assertEqual(give_res.status_code, 200)
        self.assertEqual(give_res.json()['status'], 'OK')
        flow.refresh_from_db()
        self.assertEqual(flow.stage, PastalFlow.Stage.AT_PATOK)
        c1.refresh_from_db()
        self.assertEqual(c1.status, Container.Status.AT_PATOK)

    def test_tablet_uychi_branch_no_link_mode(self):
        # 1) Uychi filialida 2 ta bo'lim: 1. Yuk Qabuli va 2. Ombor / Patokka Berish (dublikat patok tabi yo'q)
        self.client.force_login(self.uychi)
        res = self.client.get(f"{reverse('meto_hub_tablet')}?branch=UYCHI")
        self.assertEqual(res.status_code, 200)
        self.assertContains(res, "Uychi Filiali")
        self.assertContains(res, "1. Yuk Qabuli")
        self.assertContains(res, "2. Ombor / Patokka Berish")
        self.assertNotContains(res, "1. Biriktirish")
        self.assertNotContains(res, 'id="mode-link"')
        self.assertNotContains(res, 'id="mode-patok"')
        self.assertContains(res, 'id="mode-storage"')
        self.assertEqual(self.client.get(f"{reverse('meto_hub_tablet')}?branch=UYCHI&mode=patok").context['default_mode'], 'storage')

        # 2) Uychi screens U1..U6 mavjud
        self.assertContains(res, "U1")
        self.assertContains(res, "U6")

    def test_tablet_patok_mode_shows_only_ready_pastals(self):
        # Tayyor pastal chiqadi, chala (konteynersiz) pastal Patokka Berish ro'yxatida chiqmaydi
        ready_batch = self.cut('PAT-READY')
        self.ready(ready_batch)
        partial_batch = self.cut('PAT-CHALA')
        self.to_sklad(partial_batch)
        meto_flow.split_boxes(partial_batch, {}, self.sticker)
        Box.objects.filter(cutting_batch_item__batch=partial_batch).update(is_printed=True)
        meto_flow.sklad_receive(partial_batch, '10.0', self.sklad)

        self.client.force_login(self.sklad)
        res = self.client.get(reverse('meto_hub_tablet'))
        self.assertEqual(res.status_code, 200)
        self.assertContains(res, 'PAT-READY')
        self.assertNotContains(res, 'PAT-CHALA')

    def test_pending_verification_full_cycle(self):
        # Tayyorlov master selects pastal -> Request verification -> Meto tablet checks & dispatches -> Master prints -> Uychi receives
        self.to_sklad()
        meto_flow.split_boxes(self.batch, {self.items()[0].id: {'boxes': 1}, self.items()[1].id: {'boxes': 1}}, self.sticker)
        boxes = self.boxes()
        for b in boxes:
            b.is_printed = True
            b.save(update_fields=['is_printed'])
        c1 = Container.objects.create(number=910, branch='HQ', box=boxes[0], status=Container.Status.FILLED)
        c2 = Container.objects.create(number=911, branch='HQ', box=boxes[1], status=Container.Status.FILLED)

        flow = self.batch.flow
        flow.stage = PastalFlow.Stage.SKLAD
        flow.branch = 'HQ'
        flow.sklad_received_at = timezone.now()
        flow.sklad_received_by = self.sklad
        flow.save()
        self.batch.actual_weight_kg = Decimal('38.5')
        self.batch.save(update_fields=['actual_weight_kg'])

        # 1. Tayyorlov bo'limidan tekshirishga yuborish
        self.client.force_login(self.sklad)
        req_res = self.client.post(
            reverse('meto_hub_flow_api_shipment_request_verification'),
            data={'batch_ids': [self.batch.id]},
            content_type='application/json'
        )
        self.assertEqual(req_res.status_code, 200)
        shipment_id = req_res.json()['shipment_id']
        shipment = Shipment.objects.get(id=shipment_id)
        self.assertEqual(shipment.status, Shipment.Status.PENDING)
        self.assertEqual(shipment.lines.first().status, ShipmentPastal.Status.PENDING)

        # Tayyorlov sklad sahifasida tekshiruv kutilayotgani ko'rinadi
        sklad_page = self.client.get(reverse('meto_hub_flow_sklad'))
        self.assertContains(sklad_page, shipment.number)
        self.assertContains(sklad_page, "Meto Planshetida tekshiruv kutayotgan")

        # Meto planshetida pending_shipments mavjud
        self.client.force_login(self.meto)
        tablet_page = self.client.get(reverse('meto_hub_tablet'))
        self.assertContains(tablet_page, shipment.number)
        self.assertContains(tablet_page, "Tekshirishni Boshlash")

        # 2. Meto planshetida konteynerlar tekshirilib jo'natiladi (dispatch)
        disp_res = self.client.post(
            reverse('meto_hub_flow_api_shipment_dispatch', args=[shipment.id]),
            data={'scanned': [c1.code, c2.code], 'driver': 'Ali', 'vehicle': '01A123BC'},
            content_type='application/json'
        )
        self.assertEqual(disp_res.status_code, 200)
        shipment.refresh_from_db()
        self.assertEqual(shipment.status, Shipment.Status.IN_TRANSIT)
        self.assertEqual(shipment.driver_name, 'Ali')

        # 3. Tayyorlov masterida chop etish tugmasi ochiladi
        self.client.force_login(self.sklad)
        sklad_page2 = self.client.get(reverse('meto_hub_flow_sklad'))
        self.assertContains(sklad_page2, "Chop etishga tayyor")
        self.assertContains(sklad_page2, reverse('meto_hub_shipment_print', args=[shipment.id]))

        # 4. Uychi planshetida kelgan yuk ko'rinadi va qabul qilinadi
        self.client.force_login(self.uychi)
        uychi_tablet = self.client.get(f"{reverse('meto_hub_tablet')}?branch=UYCHI")
        self.assertContains(uychi_tablet, shipment.number)
        self.assertContains(uychi_tablet, "Tekshiruvga Olish")

        # Uychida barcha konteynerlar skanerlanib balansga saqlanadi
        rec_res = self.client.post(
            reverse('meto_hub_flow_api_shipment_receive_all', args=[shipment.id]),
            data={'scanned': [c1.code, c2.code]},
            content_type='application/json'
        )
        self.assertEqual(rec_res.status_code, 200)
        shipment.refresh_from_db()
        self.assertEqual(shipment.status, Shipment.Status.CLOSED)

        flow.refresh_from_db()
        self.assertEqual(flow.branch, 'UYCHI')
        self.assertEqual(flow.stage, PastalFlow.Stage.SKLAD)

        c1.refresh_from_db()
        c2.refresh_from_db()
        self.assertEqual(c1.branch, 'UYCHI')
        self.assertEqual(c2.branch, 'UYCHI')

    def test_cancel_verification_flow(self):
        self.to_sklad()
        meto_flow.split_boxes(self.batch, {self.items()[0].id: {'boxes': 1}, self.items()[1].id: {'boxes': 1}}, self.sticker)
        boxes = self.boxes()
        for b in boxes:
            b.is_printed = True
            b.save(update_fields=['is_printed'])
        c1 = Container.objects.create(number=920, branch='HQ', box=boxes[0], status=Container.Status.FILLED)
        c2 = Container.objects.create(number=921, branch='HQ', box=boxes[1], status=Container.Status.FILLED)

        flow = self.batch.flow
        flow.stage = PastalFlow.Stage.SKLAD
        flow.branch = 'HQ'
        flow.sklad_received_at = timezone.now()
        flow.sklad_received_by = self.sklad
        flow.save()
        self.batch.actual_weight_kg = Decimal('38.5')
        self.batch.save(update_fields=['actual_weight_kg'])

        # Tekshirishga yuborish
        shipment = meto_flow.request_verification([self.batch], self.sklad)
        self.assertEqual(shipment.status, Shipment.Status.PENDING)

        # Bekor qilish
        self.client.force_login(self.sklad)
        cancel_res = self.client.post(
            reverse('meto_hub_flow_api_shipment_cancel_verification', args=[shipment.id]),
            content_type='application/json'
        )
        self.assertEqual(cancel_res.status_code, 200)
        self.assertFalse(Shipment.objects.filter(id=shipment.id).exists())
        self.assertFalse(ShipmentPastal.objects.filter(batch=self.batch).exists())

    def test_tablet_tasnif_kg_pending_and_packet_storage(self):
        # 1. Pastal tasnifdan chiqadi
        self.to_sklad()
        flow = self.batch.flow
        self.assertEqual(flow.stage, PastalFlow.Stage.SKLAD)
        self.assertEqual(flow.branch, 'HQ')
        self.assertIsNone(flow.sklad_received_at)
        self.assertIsNone(self.batch.actual_weight_kg)

        # 2. Meto Planshet sahifasi va state API da kg kiritiladiganlar ro'yxatida ko'rinadi
        self.client.force_login(self.sklad)
        state_res = self.client.get(reverse('meto_hub_tablet_state') + '?branch=HQ')
        self.assertEqual(state_res.status_code, 200)
        state_data = state_res.json()
        kg_pending = state_data['kg_pending_cards']
        self.assertTrue(any(c['batch_id'] == self.batch.id for c in kg_pending))

        # Pastal hali qutiga solinmagan (paketda)
        card = next(c for c in kg_pending if c['batch_id'] == self.batch.id)
        self.assertEqual(card['boxes_count'], 0)
        self.assertEqual(card['packaging_status'], 'packet')
        self.assertEqual(card['packaging_label'], 'Paketda (Qutisiz)')

        # 3. Planshet orqali kg kiritiladi va skladga qabul qilinadi
        receive_res = self.client.post(
            reverse('meto_hub_tablet_kg_receive'),
            data=json.dumps({'batch_id': self.batch.id, 'kg': '24.8'}),
            content_type='application/json'
        )
        self.assertEqual(receive_res.status_code, 200)
        receive_data = receive_res.json()
        self.assertEqual(receive_data['status'], 'OK')

        # 4. Endi pastal kg kiritiladiganlardan chiqib, Meto Skladga o'tdi
        self.batch.refresh_from_db()
        flow.refresh_from_db()
        self.assertEqual(self.batch.actual_weight_kg, Decimal('24.80'))
        self.assertIsNotNone(flow.sklad_received_at)

        state_res2 = self.client.get(reverse('meto_hub_tablet_state') + '?branch=HQ')
        state_data2 = state_res2.json()
        self.assertFalse(any(c['batch_id'] == self.batch.id for c in state_data2['kg_pending_cards']))
        stored = state_data2['stored_cards']
        self.assertTrue(any(c['batch_id'] == self.batch.id for c in stored))
        stored_card = next(c for c in stored if c['batch_id'] == self.batch.id)
        self.assertEqual(stored_card['packaging_status'], 'packet')

        # 5. Qutilar bo'linganda stiker kutilmoqda holatiga o'tadi
        meto_flow.split_boxes(self.batch, {self.items()[0].id: {'boxes': 1}, self.items()[1].id: {'boxes': 1}}, self.sticker)
        state_res3 = self.client.get(reverse('meto_hub_tablet_state') + '?branch=HQ')
        stored_card3 = next(c for c in state_res3.json()['stored_cards'] if c['batch_id'] == self.batch.id)
        self.assertEqual(stored_card3['packaging_status'], 'stiker_pending')

        # 6. Stiker chop etilgach, konteyner kutilmoqda holatiga o'tadi
        boxes = self.boxes()
        for b in boxes:
            b.is_printed = True
            b.save(update_fields=['is_printed'])
        state_res4 = self.client.get(reverse('meto_hub_tablet_state') + '?branch=HQ')
        stored_card4 = next(c for c in state_res4.json()['stored_cards'] if c['batch_id'] == self.batch.id)
        self.assertEqual(stored_card4['packaging_status'], 'container_pending')

        # 7. Konteyner biriktirilgach to'liq tayyor bo'ladi
        Container.objects.create(number=930, branch='HQ', box=boxes[0], status=Container.Status.FILLED)
        Container.objects.create(number=931, branch='HQ', box=boxes[1], status=Container.Status.FILLED)
        state_res5 = self.client.get(reverse('meto_hub_tablet_state') + '?branch=HQ')
        stored_card5 = next(c for c in state_res5.json()['stored_cards'] if c['batch_id'] == self.batch.id)
        self.assertEqual(stored_card5['packaging_status'], 'ready')
        self.assertTrue(stored_card5['ready'])









class TayyorlovReviewFixesTest(MetoFlowBase):
    """/tayyorlov/ tekshiruvidagi xatolar tuzatilgani (2026-11-21)."""

    def test_pending_shipment_blocks_patok_and_dispatch_rechecks(self):
        codes = self.ready()
        shipment = meto_flow.request_verification([self.batch], self.sklad)
        with self.assertRaises(FlowError) as error:
            meto_flow.give_to_patok(self.batch, 3, codes, self.sklad)
        self.assertIn(shipment.number, str(error.exception))
        self.client.force_login(self.sklad)
        card = next(c for c in self.client.get(reverse('meto_hub_tablet_state')).json()['stored_cards']
                    if c['batch_id'] == self.batch.id)
        self.assertEqual((card['ready'], card['pending_verification']), (False, shipment.number))
        # tekshiruv paytida pastal skladdan chiqib ketgan bo'lsa — yuk xati jo'natilmaydi
        PastalFlow.objects.filter(batch=self.batch).update(stage=PastalFlow.Stage.AT_PATOK)
        with self.assertRaises(FlowError):
            meto_flow.dispatch_shipment(shipment, codes, self.sklad)
        shipment.refresh_from_db()
        self.assertEqual(shipment.status, Shipment.Status.PENDING)

    def test_direct_ship_failure_leaves_no_pending_shipment(self):
        codes = self.ready()
        res = self.post_json(self.sklad, reverse('meto_hub_flow_api_ship'),
                             {'batch_ids': [self.batch.id], 'scanned': codes[:1]})
        self.assertEqual(res.status_code, 400)
        self.assertFalse(Shipment.objects.exists())
        res = self.post_json(self.sklad, reverse('meto_hub_flow_api_ship'), {'batch_ids': [self.batch.id], 'scanned': codes})
        self.assertEqual(res.json()['status'], 'OK')

    def test_kg_only_by_sklad_and_shipment_permissions(self):
        self.to_sklad()
        for user in (self.tasnif, self.sticker):
            res = self.post_json(user, reverse('meto_hub_tablet_kg_receive'), {'batch_id': self.batch.id, 'kg': '9'})
            self.assertEqual(res.status_code, 403)
        res = self.post_json(self.sklad, reverse('meto_hub_tablet_kg_receive'), {'batch_id': 'abc', 'kg': '9'})
        self.assertEqual(res.status_code, 400)
        self.batch.refresh_from_db()
        self.assertIsNone(self.batch.actual_weight_kg)

        other = self.cut('11-7')
        codes = self.ready(other)
        shipment = meto_flow.request_verification([other], self.sklad)
        url = reverse('meto_hub_flow_api_shipment_dispatch', args=[shipment.id])
        self.assertEqual(self.post_json(self.uychi, url, {'scanned': codes}).status_code, 403)
        self.assertEqual(self.post_json(self.sklad, url, {'scanned': codes}).json()['status'], 'OK')
        back = meto_flow.return_line(shipment.lines.get(), self.uychi, 'kam')
        url = reverse('meto_hub_flow_api_shipment_receive_all', args=[back.id])
        self.assertEqual(self.post_json(self.uychi, url, {'scanned': codes}).status_code, 400)   # Kosonga qaytayotgan yuk
        self.assertEqual(self.post_json(self.sklad, url, {'scanned': codes}).json()['status'], 'OK')
        self.assertEqual(meto_flow.get_flow(other).branch, 'HQ')

    def test_uychi_sklad_with_default_branch_gets_uychi_tablet(self):
        user = User.objects.create_user(username='mf_uychi_def', password='x', role=User.Role.UYCHI_SKLAD)
        self.assertEqual(user.branch, 'HQ')
        self.client.force_login(user)
        self.assertEqual(self.client.get(reverse('meto_hub_tablet')).context['branch'], 'UYCHI')

    def test_beta_off_keeps_started_pastals_and_on_takes_only_unmetoed_ones(self):
        self.to_sklad()
        url = reverse('meto_hub_flow_beta_toggle', args=[self.order.id])
        self.client.force_login(self.admin)
        self.client.post(url)                                        # o'chirildi
        self.order.refresh_from_db()
        self.assertFalse(self.order.meto_beta)
        res = self.client.post(reverse('meto_hub_flow_split', args=[self.batch.id]))
        self.assertEqual(res.status_code, 302)                       # 404 emas — ishi shu oqimda tugaydi
        self.assertTrue(self.boxes())
        off_batch = self.cut('11-5')                                 # o'chiq paytda kesildi va eski meto tasdiqladi
        off_batch.items.update(status=CuttingBatchItem.Status.METO_CONFIRMED)
        off_untouched = self.cut('11-6')                             # o'chiq paytda kesildi, hali meto qilinmagan
        self.client.post(url)                                        # qayta yoqildi
        off_batch, off_untouched = (CuttingBatch.objects.get(id=b.id) for b in (off_batch, off_untouched))  # yangi holat
        self.assertFalse(meto_flow.is_v2_batch(off_batch))
        self.assertTrue(meto_flow.is_v2_batch(off_untouched))        # egasi 2026-11-24: meto qilinmagani yangi oqimga
        meto_flow.ensure_flows()
        self.assertFalse(PastalFlow.objects.filter(batch=off_batch).exists())
        self.assertTrue(PastalFlow.objects.filter(batch=off_untouched).exists())
        self.assertTrue(meto_flow.is_v2_batch(self.batch))

    def test_give_api_bad_input_is_400(self):
        codes = self.ready()
        url = reverse('meto_hub_flow_api_give')
        self.assertEqual(self.post_json(self.sklad, url, {'batch_id': self.batch.id, 'screen': 'K3', 'scanned': codes}).status_code, 400)
        self.assertEqual(self.post_json(self.sklad, url, {'batch_id': 'x', 'screen': 3}).status_code, 400)
        res = self.post_json(self.sklad, reverse('meto_hub_flow_api_shipment_request_verification'), {'batch_ids': ['a', None]})
        self.assertEqual(res.status_code, 400)

    def test_container_states_bulk_equals_single(self):
        codes = self.ready()
        meto_flow.give_to_patok(self.batch, 3, codes, self.sklad)
        first = self.boxes()[0]
        Ticket.objects.filter(id=first.tickets.first().id).update(status=Ticket.Status.SCANNED)
        expected = {}
        for container in Container.objects.filter(box__cutting_batch_item__batch=self.batch).order_by('number'):
            state = meto_flow.container_state(container)
            expected[state] = expected.get(state, 0) + 1
        self.assertEqual(meto_flow.container_states_by_batch([self.batch.id]), {self.batch.id: list(expected.items())})

    def test_tablet_and_sklad_queries_do_not_grow_per_patok_pastal(self):
        from django.db import connection
        from django.test.utils import CaptureQueriesContext
        self.client.force_login(self.admin)

        def count(url):
            with CaptureQueriesContext(connection) as ctx:
                self.client.get(url)
            return len(ctx.captured_queries)

        counts = []
        for n in range(1, 5):
            batch = self.batch if n == 1 else self.cut(f'11-{n + 20}')
            meto_flow.give_to_patok(batch, 3, self.ready(batch), self.sklad)
            if n in (1, 4):
                counts.append((count(reverse('meto_hub_tablet')), count(reverse('meto_hub_flow_sklad'))))
        (tablet_1, sklad_1), (tablet_4, sklad_4) = counts
        self.assertLessEqual(tablet_4 - tablet_1, 3, counts)
        self.assertLessEqual(sklad_4 - sklad_1, 3, counts)

    def test_tablet_json_escapes_script_tags(self):
        Article.objects.filter(id=self.article.id).update(name='Pijama </script><b>')
        self.ready()
        meto_flow.request_verification([self.batch], self.sklad)
        self.client.force_login(self.sklad)
        page = self.client.get(reverse('meto_hub_tablet')).content.decode()
        self.assertNotIn('Pijama </script>', page)
        self.assertIn('Pijama \\u003C/script\\u003E', page)


class BoshSkladListTest(MetoFlowBase):
    """/tayyorlov/sklad/ — "Bosh sklad" (egasi 2026-11-21): ixcham ro'yxat, holat filtrlari, qidiruv, jonli yangilanish."""

    def setUp(self):
        super().setUp()
        self.tayyor = self.cut('SK-TAYYOR')
        self.tayyor_codes = self.ready(self.tayyor)
        self.stiker = self.cut('SK-STIKER')            # bo'lingan, chop etilmagan, kg yo'q, konteynersiz
        self.to_sklad(self.stiker)
        meto_flow.split_boxes(self.stiker, {}, self.sticker)
        self.kont = self.cut('SK-KONT')                # chop etilgan, kg bor, konteynersiz
        self.to_sklad(self.kont)
        meto_flow.split_boxes(self.kont, {}, self.sticker)
        Box.objects.filter(cutting_batch_item__batch=self.kont).update(is_printed=True)
        meto_flow.sklad_receive(self.kont, '9.5', self.sklad)
        self.paket = self.cut('SK-PAKET')              # tasnifdan chiqqan, hali qutilarga bo'linmagan
        self.to_sklad(self.paket)
        self.tekshir = self.cut('SK-TEKSHIR')          # tayyor va planshetga tekshiruvga yuborilgan
        self.ready(self.tekshir)
        meto_flow.request_verification([self.tekshir], self.sklad)
        self.client.force_login(self.sklad)

    def partial(self, url_name='meto_hub_flow_sklad', **params):
        res = self.client.get(reverse(url_name), {'partial': '1', **params})
        self.assertEqual(res.status_code, 200)
        return res.json()

    def shown(self, data):
        html = data['sections']['list']
        return {code for code in ('SK-TAYYOR', 'SK-STIKER', 'SK-KONT', 'SK-PAKET', 'SK-TEKSHIR') if code in html}

    def test_page_is_bosh_sklad_list(self):
        res = self.client.get(reverse('meto_hub_flow_sklad'))
        self.assertContains(res, 'Bosh skladdagi pastallar')
        self.assertContains(res, '<title>Bosh sklad')
        self.assertContains(res, 'id="sklad-list"')
        self.assertContains(res, f"givePatok({self.tayyor.id}")
        self.assertContains(res, f"sendOneToUychi({self.tayyor.id}")
        self.assertNotContains(res, f"givePatok({self.kont.id}")   # tayyor emas — tugma o'chiq
        self.assertEqual(res.context['tab_label'], 'Bosh sklad')

    def test_filter_counts_and_lists(self):
        data = self.partial()
        self.assertEqual(data['counts'], {'all': 5, 'kg': 2, 'stiker': 2, 'kont': 2, 'tayyor': 1, 'tekshiruv': 1})
        expected = {'kg': {'SK-STIKER', 'SK-PAKET'}, 'stiker': {'SK-STIKER', 'SK-PAKET'},
                    'kont': {'SK-STIKER', 'SK-KONT'}, 'tayyor': {'SK-TAYYOR'}, 'tekshiruv': {'SK-TEKSHIR'}}
        for key, codes in expected.items():
            self.assertEqual(self.shown(self.partial(f=key)), codes, key)
        self.assertEqual(len(self.shown(self.partial(f='nomalum'))), 5)   # noma'lum filtr = hammasi

    def test_search_by_pastal_container_or_box(self):
        self.assertEqual(self.shown(self.partial(q='sk-kont')), {'SK-KONT'})
        self.assertEqual(self.shown(self.partial(q=self.tayyor_codes[0])), {'SK-TAYYOR'})
        box = self.boxes(self.stiker)[0]
        self.assertEqual(self.shown(self.partial(q=box.box_code.lower())), {'SK-STIKER'})
        self.assertEqual(self.shown(self.partial(q=f"CONTROL:{box.box_code}")), {'SK-STIKER'})
        empty = self.partial(q='YOQ-PASTAL')
        self.assertEqual((self.shown(empty), empty['counts']['all']), (set(), 0))
        self.assertIn("pastal topilmadi", empty['sections']['list'])

    def test_list_refreshes_after_linking(self):
        # foydalanuvchi: "konteynerga qutini biriktirdim ammo sahifa o'zgarmasdan turibdi"
        before = self.partial()
        containers = self.new_containers(len(self.boxes(self.kont)))
        for box, container in zip(self.boxes(self.kont), containers):
            res = self.post_json(self.sklad, reverse('meto_hub_flow_api_link'), {'box': box.box_code, 'container': container.code})
            self.assertEqual(res.json()['status'], 'OK')
        after = self.partial()
        self.assertEqual((before['counts']['kont'], after['counts']['kont']), (2, 1))
        self.assertEqual((before['counts']['tayyor'], after['counts']['tayyor']), (1, 2))
        self.assertIn(containers[0].code, after['sections']['list'])
        self.assertIn(f"sendOneToUychi({self.kont.id}", after['sections']['list'])

    def test_kg_receive_and_fix_by_ajax(self):
        url = reverse('meto_hub_flow_sklad_receive', args=[self.paket.id])
        res = self.client.post(url, {'kg': '7,25'}, HTTP_X_REQUESTED_WITH='XMLHttpRequest')
        self.assertEqual(res.json()['status'], 'OK')
        self.assertEqual(self.partial()['counts']['kg'], 1)
        res = self.client.post(url, {'kg': '7.5'}, HTTP_X_REQUESTED_WITH='XMLHttpRequest')   # tuzatish
        self.paket.refresh_from_db()
        self.assertEqual((res.json()['status'], self.paket.actual_weight_kg), ('OK', Decimal('7.5')))
        self.assertEqual(self.client.post(url, {'kg': '0'}, HTTP_X_REQUESTED_WITH='XMLHttpRequest').status_code, 400)

    def test_uychi_list_has_no_kg_filter_and_access_is_checked(self):
        self.client.force_login(self.uychi)
        data = self.partial('meto_hub_flow_uychi')
        self.assertNotIn('kg', data['counts'])
        self.assertEqual(data['counts']['all'], 0)
        page = self.client.get(reverse('meto_hub_flow_uychi'))
        self.assertContains(page, 'Uychi skladidagi pastallar')
        self.client.force_login(self.tasnif)
        res = self.client.get(reverse('meto_hub_flow_sklad'), {'partial': '1'})
        self.assertEqual(res.status_code, 302)

    def test_header_shipment_buttons_and_live_modals(self):
        # Bosh sklad sahifasida header tugmalari va alohida modallar chiqadi; asosiy #sklad-top bo'sh bo'ladi
        page = self.client.get(reverse('meto_hub_flow_sklad'))
        self.assertContains(page, 'id="sklad-hdr-dispatched"')
        self.assertContains(page, 'id="sklad-hdr-pending"')
        self.assertContains(page, 'id="sklad-modal-dispatched"')
        self.assertContains(page, 'id="sklad-modal-pending"')
        self.assertEqual(page.context['pending_shipments_count'], 1)
        self.assertEqual(page.context['recent_dispatched_count'], 0)

        before = self.partial()
        self.assertEqual(before['ship_counts'], {'dispatched': 0, 'pending': 1})
        self.assertEqual(before['sections']['top'].strip(), '')
        self.assertIn('SK-TEKSHIR', before['sections']['pending-body'])
        self.assertNotIn('SK-TEKSHIR', before['sections']['dispatched-body'])

        # Planshetda yuk xati tasdiqlanib jo'natilgach: pending -> 0, dispatched -> 1
        shipment = Shipment.objects.get(status=Shipment.Status.PENDING)
        codes = [c.code for c in Container.objects.filter(box__cutting_batch_item__batch=self.tekshir)]
        disp = self.post_json(
            self.meto,
            reverse('meto_hub_flow_api_shipment_dispatch', args=[shipment.id]),
            {'scanned': codes, 'driver': 'Vali', 'vehicle': '01B777AA'},
        )
        self.assertEqual(disp.status_code, 200)

        self.client.force_login(self.sklad)
        after = self.partial()
        self.assertEqual(after['ship_counts'], {'dispatched': 1, 'pending': 0})
        self.assertIn(shipment.number, after['sections']['dispatched-body'])
        self.assertIn(reverse('meto_hub_shipment_print', args=[shipment.id]), after['sections']['dispatched-body'])
        self.assertNotIn(shipment.number, after['sections']['pending-body'])

        # Uychi sahifasida HQ header tugmalari ko'rinmaydi
        self.client.force_login(self.uychi)
        uychi_page = self.client.get(reverse('meto_hub_flow_uychi'))
        self.assertNotContains(uychi_page, 'id="sklad-hdr-dispatched"')
        self.assertNotContains(uychi_page, 'id="sklad-hdr-pending"')


class MetoTasnifKioskTest(MetoFlowBase):
    """Meto va Tasnif umumiy QR-birka plansheti (/tayyorlov/meto-tasnif/)."""

    def setUp(self):
        super().setUp()
        self.meto2 = User.objects.create_user(
            username='mf_meto_2', password='x', role=User.Role.METO,
            first_name='Dilshod', last_name='Karimov',
        )
        self.tasnif2 = User.objects.create_user(
            username='mf_tasnif_2', password='x', role=User.Role.TASNIF,
            first_name='Malika', last_name='Rustamova',
        )
        self.kiosk_url = reverse('meto_hub_flow_kiosk')
        self.scan_url = reverse('meto_hub_flow_kiosk_scan')
        self.ping_url = reverse('meto_hub_flow_kiosk_ping')
        self.exit_url = reverse('meto_hub_flow_kiosk_exit')

    def _scan(self, code):
        return self.client.post(self.scan_url, json.dumps({'code': code}), content_type='application/json')

    def test_login_free_standby_and_anonymous_full_cycle(self):
        # Login/parolsiz istalgan qurilmadan kutish ekrani to'g'ridan-to'g'ri ochiladi
        self.client.logout()
        res = self.client.get(self.kiosk_url)
        self.assertEqual(res.status_code, 200)
        self.assertContains(res, 'Birkangizni skanerlang')
        self.assertContains(res, 'btn-kiosk-fullscreen')
        self.assertIsNone(res.context['active_master'])

        # Oddiy kompyuter sahifalari va desktop POST esa baribir login talab qiladi
        self.assertEqual(self.client.get(reverse('meto_hub_flow_meto')).status_code, 302)
        self.assertIn('/login/', self.client.get(reverse('meto_hub_flow_meto')).url)
        desktop_post = self.client.post(reverse('meto_hub_flow_meto_take', args=[self.batch.id]))
        self.assertEqual(desktop_post.status_code, 302)
        self.assertIn('/login/', desktop_post.url)

        # Birka skanerlanmasdan kiosk POST ham rad etiladi
        unauth_kiosk = self.client.post(
            reverse('meto_hub_flow_meto_take', args=[self.batch.id]),
            {'kiosk': '1', 'next': self.kiosk_url},
            HTTP_X_REQUESTED_WITH='XMLHttpRequest',
        )
        self.assertEqual(unauth_kiosk.status_code, 401)

        # Loginsiz brauzerda Meto birkasini skanerlab to'liq ish bajara oladi
        self.assertEqual(self._scan(f"USER:{self.meto2.uid}").status_code, 200)
        res = self.client.post(
            reverse('meto_hub_flow_meto_take', args=[self.batch.id]),
            {'kiosk': '1', 'next': self.kiosk_url},
        )
        self.assertRedirects(res, self.kiosk_url)
        self.assertEqual(meto_flow.get_flow(self.batch).meto_taken_by, self.meto2)

        # Chiqish -> yana loginsiz kutish ekrani
        res = self.client.post(self.exit_url)
        self.assertRedirects(res, self.kiosk_url)
        self.assertIsNone(self.client.get(self.kiosk_url).context['active_master'])

    def test_scan_routes_by_role_and_blocks_other_roles_and_cyrillic(self):
        self.client.logout()

        # Kirill harf transliteratsiya qilinmaydi — ogohlantirish qaytadi
        res = self._scan('ЮЗЕР:123456')
        self.assertEqual(res.status_code, 400)
        self.assertIn('kirill', res.json()['message'].lower())

        # Boshqa rollar (stikerchi, sklad, superadmin) rad etiladi — faqat Meto va Tasnif
        for other in (self.sticker, self.sklad, self.admin, self.otk):
            res = self._scan(f"USER:{other.uid}")
            self.assertEqual(res.status_code, 403, other.role)
            self.assertIn('faqat Meto va Tasnif', res.json()['message'])

        # Nofaol master rad etiladi
        inactive = User.objects.create_user(username='mf_meto_off', password='x', role=User.Role.METO, is_active=False)
        res = self._scan(f"USER:{inactive.uid}")
        self.assertEqual(res.status_code, 403)

        # Meto birkasi (USER+ prefiksi bilan ham) -> Meto oynasi
        res = self._scan(f"USER+{self.meto2.uid}")
        self.assertEqual(res.status_code, 200)
        self.assertEqual(res.json()['master']['tab'], 'meto')
        page = self.client.get(self.kiosk_url)
        self.assertEqual(page.status_code, 200)
        self.assertContains(page, 'Dilshod Karimov')
        self.assertContains(page, 'METO MASTERI')
        self.assertContains(page, 'Meto kutmoqda')
        self.assertNotContains(page, 'Tasnif kutmoqda')

        # Tasnif birkasi (plain 6 xonali UID bilan ham) -> darhol Tasnif oynasiga o'tadi
        res = self._scan(self.tasnif2.uid)
        self.assertEqual(res.status_code, 200)
        self.assertEqual(res.json()['master']['tab'], 'tasnif')
        page = self.client.get(self.kiosk_url)
        self.assertEqual(page.status_code, 200)
        self.assertContains(page, 'Malika Rustamova')
        self.assertContains(page, 'TASNIF MASTERI')
        self.assertContains(page, 'Tasnif kutmoqda')
        self.assertNotContains(page, 'Meto kutmoqda')

    def test_cross_role_actions_attribute_exact_scanned_master(self):
        """Planshet bitta akkauntda (masalan mf_meto) kirgan bo'lsa ham,
        skanerlangan Meto va Tasnif masterlarining haqiqiy ismi yoziladi."""
        self.client.force_login(self.meto)

        # 1) Dilshod (meto2) skanerlaydi → qabul va tugatish Dilshod nomiga yoziladi
        self.assertEqual(self._scan(f"USER:{self.meto2.uid}").status_code, 200)
        res = self.client.post(
            reverse('meto_hub_flow_meto_take', args=[self.batch.id]),
            {'kiosk': '1', 'next': self.kiosk_url},
        )
        self.assertRedirects(res, self.kiosk_url)
        flow = meto_flow.get_flow(self.batch)
        self.assertEqual(flow.meto_taken_by, self.meto2)

        # Meto masteri Tasnif amalini bajarolmaydi
        res_bad = self.client.post(
            reverse('meto_hub_flow_tasnif_take', args=[self.batch.id]),
            {'kiosk': '1', 'next': self.kiosk_url},
            HTTP_X_REQUESTED_WITH='XMLHttpRequest',
        )
        self.assertEqual(res_bad.status_code, 403)

        first, second = self.items()
        res = self.client.post(
            reverse('meto_hub_flow_meto_finish', args=[self.batch.id]),
            {'kiosk': '1', 'next': self.kiosk_url, f'qty_{first.id}': '49', f'qty_{second.id}': '40', 'meto_note': 'OK'},
        )
        self.assertRedirects(res, self.kiosk_url)
        flow.refresh_from_db()
        self.assertEqual(flow.stage, PastalFlow.Stage.TASNIF_WAIT)
        self.assertEqual(flow.meto_done_by, self.meto2)

        # 2) Chiqish -> kutish ekraniga qaytadi, planshetning o'zi tizimdan chiqmaydi
        res = self.client.post(self.exit_url)
        self.assertRedirects(res, self.kiosk_url)
        standby = self.client.get(self.kiosk_url)
        self.assertContains(standby, 'Birkangizni skanerlang')
        self.assertTrue(standby.wsgi_request.user.is_authenticated)

        # Chiqishdan keyin kiosk POST rad etiladi (planshet akkaunti nomidan yozilmaydi!)
        res_unauth = self.client.post(
            reverse('meto_hub_flow_tasnif_take', args=[self.batch.id]),
            {'kiosk': '1', 'next': self.kiosk_url},
            HTTP_X_REQUESTED_WITH='XMLHttpRequest',
        )
        self.assertEqual(res_unauth.status_code, 401)

        # 3) Malika (tasnif2) o'sha planshetda (host=mf_meto) skanerlaydi → Tasnif amallari Malika nomiga yoziladi
        self.assertEqual(self._scan(f"USER:{self.tasnif2.uid}").status_code, 200)
        res = self.client.post(
            reverse('meto_hub_flow_tasnif_take', args=[self.batch.id]),
            {'kiosk': '1', 'next': self.kiosk_url},
        )
        self.assertRedirects(res, self.kiosk_url)
        flow.refresh_from_db()
        self.assertEqual(flow.tasnif_taken_by, self.tasnif2)

        # Tasnif masteri Meto amalini bajarolmaydi
        res_bad2 = self.client.post(
            reverse('meto_hub_flow_meto_take', args=[self.batch.id]),
            {'kiosk': '1', 'next': self.kiosk_url},
            HTTP_X_REQUESTED_WITH='XMLHttpRequest',
        )
        self.assertEqual(res_bad2.status_code, 403)

        # Tasnif tugatish -> Malika nomiga saqlanadi
        res = self.client.post(
            reverse('meto_hub_flow_tasnif_finish', args=[self.batch.id]),
            {'kiosk': '1', 'next': self.kiosk_url, f'qty_{first.id}': '48', f'qty_{second.id}': '40'},
        )
        self.assertRedirects(res, self.kiosk_url)
        flow.refresh_from_db()
        self.assertEqual(flow.stage, PastalFlow.Stage.SKLAD)
        self.assertEqual(flow.tasnif_done_by, self.tasnif2)

    def test_server_idle_expiry_and_ping_and_desktop_isolation(self):
        from production import meto_flow_views as mfv

        self.client.force_login(self.admin)
        self.assertEqual(self._scan(f"USER:{self.meto2.uid}").status_code, 200)

        # Ping faol sessiyani tirik saqlaydi
        self.assertEqual(self.client.post(self.ping_url).status_code, 200)

        # Kompyuterdagi oddiy /tayyorlov/meto/ da kiosk sessiyasi ta'sir qilmaydi (admin nomiga yoziladi)
        res = self.client.post(
            reverse('meto_hub_flow_meto_take', args=[self.batch.id]),
            {'next': reverse('meto_hub_flow_meto')},
        )
        self.assertRedirects(res, reverse('meto_hub_flow_meto'))
        self.assertEqual(meto_flow.get_flow(self.batch).meto_taken_by, self.admin)

        # Server zaxira muddati o'tsa kutish ekraniga qaytadi
        sess = self.client.session
        sess[mfv.MT_KIOSK_SESSION_AT_KEY] = 1
        sess.save()
        res = self.client.get(self.kiosk_url)
        self.assertIsNone(res.context['active_master'])
        self.assertContains(res, 'Birkangizni skanerlang')
        self.assertEqual(self.client.post(self.ping_url).status_code, 401)

    def test_meto_and_tasnif_badges_render_role_labels(self):
        self.client.force_login(self.admin)
        res_meto = self.client.get(reverse('superadmin_user_badge', args=[self.meto2.id]))
        self.assertEqual(res_meto.status_code, 200)
        self.assertContains(res_meto, 'METO MASTERI')

        res_tasnif = self.client.get(reverse('superadmin_user_badge', args=[self.tasnif2.id]))
        self.assertEqual(res_tasnif.status_code, 200)
        self.assertContains(res_tasnif, 'TASNIF MASTERI')

    def test_superadmin_users_has_meto_and_tasnif_roles(self):
        self.client.force_login(self.admin)
        url = reverse('superadmin_users')
        page = self.client.get(url)
        self.assertEqual(page.status_code, 200)
        self.assertContains(page, 'value="METO"')
        self.assertContains(page, 'value="TASNIF"')
        self.assertContains(page, 'Meto masteri')
        self.assertContains(page, 'Tasnif masteri')

        # Yangi Meto masteri yaratish va filtr orqali ko'rish
        res = self.client.post(url, {
            'action': 'create_user',
            'first_name': 'Sardor',
            'last_name': 'Metochi',
            'password': 'secret',
            'role': User.Role.METO,
            'branch': User.Branch.HQ,
        })
        self.assertEqual(res.status_code, 302)
        created = User.objects.get(first_name='Sardor', last_name='Metochi')
        self.assertEqual(created.role, User.Role.METO)
        self.assertTrue(bool(created.uid))

        filtered = self.client.get(url, {'role': User.Role.METO})
        self.assertContains(filtered, 'Sardor')
        self.assertContains(filtered, 'Meto masteri')
        self.assertNotContains(filtered, 'Malika')




class SharedMetoWaitTest(MetoFlowBase):
    """Egasi 2026-11-24: meto kutayotgan pastal eski /meto/ da ham, yangi /tayyorlov/meto/ da ham ko'rinadi — qaysi tomon
    birinchi olsa, pastal o'shaniki (ikkinchisidan yo'qoladi)."""

    def old_confirm(self, item, qty='48'):
        self.client.force_login(self.meto)
        return self.client.post(reverse('meto_confirm_item', args=[item.id]), {'real_quantity': qty})

    def old_row(self):
        page = self.client.get(reverse('meto_order_detail', args=[self.order.id]))
        return page, next(b for it in page.context['items_data'] for b in it['batches'] if b['id'] == self.batch.id)

    def test_waiting_pastal_is_visible_on_both_sides(self):
        self.client.force_login(self.meto)
        new_page = self.client.get(reverse('meto_hub_flow_meto'))
        self.assertEqual([c['batch'].id for c in new_page.context['waiting']], [self.batch.id])
        page, row = self.old_row()
        self.assertEqual((row['is_v2'], row['is_shared']), (False, True))
        self.assertContains(page, "Tayyorlov'da ham kutmoqda")
        dashboard = self.client.get(reverse('meto_dashboard'))
        order_row = next(r for r in dashboard.context['orders_data'] if r['order'].id == self.order.id)
        self.assertEqual((order_row['pending_items_count'], order_row['v2_batches_count']), (2, 0))

    def test_old_meto_first_takes_it_out_of_the_new_flow(self):
        meto_flow.ensure_flows()
        first, second = self.items()
        self.old_confirm(first)
        first.refresh_from_db()
        self.assertEqual(first.status, CuttingBatchItem.Status.METO_CONFIRMED)
        self.assertTrue(Box.objects.filter(cutting_batch_item=first).exists())
        self.assertFalse(PastalFlow.objects.filter(batch=self.batch).exists())     # yangi oqimdagi kutish yozuvi o'chdi
        self.assertFalse(meto_flow.is_v2_batch(self.batch))
        res = self.client.post(reverse('meto_hub_flow_meto_take', args=[self.batch.id]))   # eskirgan ro'yxatdan bosildi
        self.assertEqual(res.status_code, 302)                                       # 404 emas — tushunarli xabar
        self.assertFalse(PastalFlow.objects.filter(batch=self.batch).exists())
        with self.assertRaises(FlowError):
            meto_flow.take_meto(self.batch, self.meto)
        self.assertEqual(self.client.get(reverse('meto_hub_flow_meto')).context['kpi']['wait_count'], 0)
        self.old_confirm(second, '40')                                               # eski metoda davom etadi
        second.refresh_from_db()
        self.assertEqual(second.status, CuttingBatchItem.Status.METO_CONFIRMED)

    def test_leftover_wait_record_is_swept_when_old_side_took_it(self):
        meto_flow.ensure_flows()
        CuttingBatchItem.objects.filter(batch=self.batch).update(status=CuttingBatchItem.Status.METO_CONFIRMED)
        self.assertEqual(meto_flow.release_to_old_flow(), 1)
        self.assertFalse(PastalFlow.objects.filter(batch=self.batch).exists())

    def test_new_meto_first_blocks_the_old_meto(self):
        meto_flow.take_meto(self.batch, self.meto)
        first, _second = self.items()
        self.old_confirm(first)
        first.refresh_from_db()
        self.assertEqual(first.status, CuttingBatchItem.Status.CUT_ENTERED)
        self.assertFalse(Box.objects.filter(cutting_batch_item=first).exists())
        page, row = self.old_row()
        self.assertEqual((row['is_v2'], row['is_shared']), (True, False))
        # tasnif metoga qaytargani ham faqat yangi oqimniki
        meto_flow.finish_meto(self.batch, self.counts(49, 40), self.meto)
        meto_flow.return_tasnif(self.batch, self.tasnif, 'qayta sanang')
        self.assertEqual(meto_flow.get_flow(self.batch).stage, PastalFlow.Stage.METO_WAIT)
        self.assertTrue(meto_flow.new_flow_owns(self.batch))
        self.old_confirm(first)
        first.refresh_from_db()
        self.assertEqual(first.status, CuttingBatchItem.Status.CUT_ENTERED)
        meto_flow.ensure_flows()
        self.assertTrue(PastalFlow.objects.filter(batch=self.batch).exists())      # supurilmaydi


class CyrillicOrderTicketScanTest(MetoFlowBase):
    """Zakaz nomida kirill harflari (0410(Шорты)): US klaviaturadagi skaner ularni yoza olmaydi — bilet QR'i
    TICKET:TK-0410()-<quti №>-<quti kodi>-<xesh> bo'lib keladi. Planshet terminal kabi oxiri bo'yicha topadi (2026-11-24)."""

    def setUp(self):
        super().setUp()
        Order.objects.filter(id=self.order.id).update(order_number='0410(Шорты)')
        self.order.refresh_from_db()
        self.to_sklad()
        meto_flow.split_boxes(self.batch, {}, self.sticker)
        self.box = self.boxes()[0]
        self.ticket = self.box.tickets.exclude(status=Ticket.Status.CANCELLED).first()
        # yangi stikerlar endi lotincha (0410(SHORTY)) — oldin chop etilgan kirill kodli stikerni yasab olamiz
        legacy = self.ticket.ticket_code.replace('0410(SHORTY)', '0410(Шорты)')
        Ticket.objects.filter(id=self.ticket.id).update(ticket_code=legacy)
        self.ticket.refresh_from_db()
        self.assertIn('Шорты', self.ticket.ticket_code)
        self.scanned = 'TICKET:' + ''.join(ch for ch in self.ticket.ticket_code if ord(ch) < 128)   # skaner yozgani

    def test_ticket_without_cyrillic_part_resolves_to_its_box(self):
        self.assertEqual(meto_flow.resolve_box(f"TICKET:{self.ticket.ticket_code}"), self.box)   # to'liq QR
        self.assertEqual(meto_flow.resolve_box(self.scanned), self.box)                         # kirillsiz
        tail = self.scanned[self.scanned.index(')'):]                                            # bo'linib qolgan oxiri
        self.assertEqual(meto_flow.resolve_box(tail), self.box)
        self.assertIsNone(meto_flow.resolve_box('TICKET:TK-0410('))                              # boshi — topilmaydi

    def test_new_ascii_sticker_links_to_container_directly(self):
        # yangi stikerlar lotincha (0410(SHORTY)) — skaner to'xtamaydi, kod aniq topiladi, konteynerga biriktiriladi
        box = self.boxes()[1]
        ticket = box.tickets.exclude(status=Ticket.Status.CANCELLED).first()
        self.assertTrue(ticket.ticket_code.isascii())
        self.assertIn('0410(SHORTY)', ticket.ticket_code)
        self.client.force_login(self.sklad)
        container = self.new_containers(1)[0]
        for code in (container.code, f"TICKET:{ticket.ticket_code}"):   # planshetda tartib muhim emas
            data = self.client.get(reverse('meto_hub_flow_api_resolve'), {'code': code}).json()
            self.assertEqual((data['status'], data['problem']), ('OK', None), code)
        res = self.post_json(self.sklad, reverse('meto_hub_flow_api_link'),
                             {'box': f"TICKET:{ticket.ticket_code}", 'container': container.code})
        self.assertEqual(res.json()['status'], 'OK')
        self.assertEqual(Container.objects.get(box=box), container)
        listed = self.client.get(reverse('meto_hub_flow_sklad'), {'partial': '1'}).json()
        self.assertIn(container.code, listed['sections']['list'])   # bosh sklad ro'yxatida darhol

    def test_tablet_links_box_scanned_without_cyrillic(self):
        self.client.force_login(self.sklad)
        data = self.client.get(reverse('meto_hub_flow_api_resolve'), {'code': self.scanned}).json()
        self.assertEqual((data['kind'], data['box'], data['problem']), ('box', self.box.box_code, None))
        container = self.new_containers(1)[0]
        res = self.post_json(self.sklad, reverse('meto_hub_flow_api_link'), {'box': self.scanned, 'container': container.code})
        self.assertEqual(res.json()['status'], 'OK')
        self.assertEqual(Container.objects.get(box=self.box), container)


class OldPastalContainerAdoptAndOtkReleaseTest(MetoFlowBase):
    """Egasi talabi (2026-11-25, A-variant):
    1. Eski metodan chiqib stiker bosilgan, lekin hali patokka berilmagan pastal qutisi konteynerga bog'langanda
       pastal avtomatik Bosh skladga (SKLAD/HQ) tushadi; kg kiritish majburiy bo'ladi.
    2. Har bir skladda (Koson Bosh sklad va Uychi sklad — veb va planshetda) mavjud jami kg ko'rsatiladi.
    3. Katta konteyner OTK qutini birinchi marta tekshirishi bilan (/control/, /beta/, /tayyorlov/otk/) avtomatik bo'shaydi."""

    def _make_old_pastal(self, code='OLD-11-1', m=30, l=25):
        from production.services import auto_generate_boxes_for_batch_item
        old_order = Order.objects.create(order_number=f'ZAK-{code}', article=self.article, total_quantity=m + l,
                                         meto_beta=False)
        oi = OrderItem.objects.create(order=old_order, article=self.article, quantity=m + l)
        sm = OrderItemSize.objects.create(order_item=oi, size_name='M', planned_quantity=m)
        sl = OrderItemSize.objects.create(order_item=oi, size_name='L', planned_quantity=l)
        batch = CuttingBatch.objects.create(order_item=oi, pastal_code=code, batch_number=1)
        it_m = CuttingBatchItem.objects.create(batch=batch, order_item_size=sm, quantity=m, real_quantity=m,
                                               status=CuttingBatchItem.Status.STICKERS_PRINTED)
        it_l = CuttingBatchItem.objects.create(batch=batch, order_item_size=sl, quantity=l, real_quantity=l,
                                               status=CuttingBatchItem.Status.STICKERS_PRINTED)
        b1 = auto_generate_boxes_for_batch_item(batch_item=it_m, split_count=1, pastal_number=code)[0]
        b2 = auto_generate_boxes_for_batch_item(batch_item=it_l, split_count=1, pastal_number=code)[0]
        Box.objects.filter(id__in=[b1.id, b2.id]).update(is_printed=True)
        b1.refresh_from_db()
        b2.refresh_from_db()
        return batch, [b1, b2]

    def test_old_pastal_full_lifecycle_adopt_kg_uychi_and_control_otk_release(self):
        batch, boxes = self._make_old_pastal('OLD-100')
        c1, c2 = self.new_containers(2)
        self.assertFalse(PastalFlow.objects.filter(batch=batch).exists())

        # 1. api_resolve: eski pastal qutisini ruxsat beradi va will_adopt=True deydi
        self.client.force_login(self.sklad)
        resolved = self.client.get(reverse('meto_hub_flow_api_resolve'), {'code': f'CONTROL:{boxes[0].box_code}'}).json()
        self.assertEqual((resolved['status'], resolved['problem'], resolved['will_adopt']), ('OK', None, True))

        # 2. Uychi foydalanuvchisi eski pastalni o'zlashtira olmaydi (faqat Bosh sklad / HQ)
        forbid = self.post_json(self.uychi, reverse('meto_hub_flow_api_link'),
                                {'box': f'CONTROL:{boxes[0].box_code}', 'container': c1.code})
        self.assertEqual(forbid.status_code, 400)
        self.assertIn("ruxsatingiz yo'q", forbid.json()['message'])
        self.assertFalse(PastalFlow.objects.filter(batch=batch).exists())

        # 3. Noto'g'ri konteyner bo'lsa atomik bekor qilinadi — PastalFlow yasalmaydi
        small = self.new_containers(1, kind='SMALL')[0]
        fail = self.post_json(self.sklad, reverse('meto_hub_flow_api_link'),
                              {'box': f'CONTROL:{boxes[0].box_code}', 'container': small.code})
        self.assertEqual(fail.status_code, 400)
        self.assertFalse(PastalFlow.objects.filter(batch=batch).exists())

        # 4. Birinchi qutini katta konteynerga bog'lash → avtomatik SKLAD/HQ (kg hali kiritilmagan!)
        res1 = self.post_json(self.sklad, reverse('meto_hub_flow_api_link'),
                              {'box': f'CONTROL:{boxes[0].box_code}', 'container': c1.code})
        self.assertEqual(res1.status_code, 200, res1.content)
        self.assertEqual(res1.json()['adopted'], True)
        self.assertIn('kg', res1.json()['message'].lower())

        flow = PastalFlow.objects.get(batch=batch)
        self.assertEqual((flow.stage, flow.branch, flow.sklad_received_at), (PastalFlow.Stage.SKLAD, 'HQ', None))
        self.assertTrue(meto_flow.is_v2_batch(batch))
        self.assertEqual(list(batch.items.order_by('id').values_list('flow_size__tasnif_qty', flat=True)), [30, 25])

        # Ikkinchi quti oddiy v2 pastal kabi bog'lanadi
        res2 = self.post_json(self.sklad, reverse('meto_hub_flow_api_link'),
                              {'box': f'CONTROL:{boxes[1].box_code}', 'container': c2.code})
        self.assertEqual((res2.status_code, res2.json()['adopted']), (200, False))

        # 5. Kg kiritilmasdan patokka ham, Uychiga ham chiqarib bo'lmaydi
        with self.assertRaisesRegex(FlowError, 'kg'):
            meto_flow.give_to_patok(batch, 3, [c1.code, c2.code], self.sklad)
        with self.assertRaisesRegex(FlowError, 'kg'):
            meto_flow.request_verification([batch], self.sklad)

        # Kg kiritilmaguncha HQ jami kg = 0 va planshetning kg_pending_cards ro'yxatida chiqadi
        self.client.force_login(self.sklad)
        hq_partial = self.client.get(reverse('meto_hub_flow_sklad'), {'partial': '1'}).json()
        self.assertEqual(hq_partial['total_kg'], '0')
        hq_state = self.client.get(reverse('meto_hub_tablet_state'), {'branch': 'HQ'}).json()
        self.assertEqual(hq_state['total_sklad_kg'], '0')
        self.assertIn(batch.id, [c['batch_id'] for c in hq_state['kg_pending_cards']])

        # 6. Kg kiritilgandan keyin HQ veb va planshetda 24.5 kg ko'rinadi
        meto_flow.sklad_receive(batch, '24.50', self.sklad)
        hq_page = self.client.get(reverse('meto_hub_flow_sklad'))
        self.assertContains(hq_page, '24.5')
        hq_partial = self.client.get(reverse('meto_hub_flow_sklad'), {'partial': '1'}).json()
        self.assertEqual((hq_partial['total_kg'], hq_partial['shown_kg']), ('24.5', '24.5'))
        hq_tablet = self.client.get(reverse('meto_hub_tablet'), {'branch': 'HQ'})
        self.assertContains(hq_tablet, '24.5')
        self.assertEqual(self.client.get(reverse('meto_hub_tablet_state'), {'branch': 'HQ'}).json()['total_sklad_kg'], '24.5')

        # 7. Uychiga jo'natish va qabul qilish → HQ 0 kg, Uychi veb + planshet 24.5 kg
        shipment = meto_flow.request_verification([batch], self.sklad)
        meto_flow.dispatch_shipment(shipment, [c1.code, c2.code], self.sklad)
        meto_flow.receive_shipment(shipment, [c1.code, c2.code], self.uychi)

        self.assertEqual(self.client.get(reverse('meto_hub_flow_sklad'), {'partial': '1'}).json()['total_kg'], '0')
        self.client.force_login(self.uychi)
        uychi_page = self.client.get(reverse('meto_hub_flow_uychi'))
        self.assertContains(uychi_page, '24.5')
        self.assertEqual(self.client.get(reverse('meto_hub_flow_uychi'), {'partial': '1'}).json()['total_kg'], '24.5')
        uychi_tablet = self.client.get(reverse('meto_hub_tablet'), {'branch': 'UYCHI'})
        self.assertContains(uychi_tablet, '24.5')
        self.assertEqual(self.client.get(reverse('meto_hub_tablet_state'), {'branch': 'UYCHI'}).json()['total_sklad_kg'], '24.5')

        # 8. Uychi patogiga (U3, screen=18) berib, oddiy /control/api/submit/ orqali OTK tekshirganda konteynerlar darhol bo'shaydi
        meto_flow.give_to_patok(batch, 18, [c1.code, c2.code], self.uychi)
        c1.refresh_from_db()
        c2.refresh_from_db()
        self.assertEqual((c1.status, c1.branch, c2.status), (Container.Status.AT_PATOK, 'UYCHI', Container.Status.AT_PATOK))

        otk_u3 = User.objects.create_user(username='patoku3_test', password='x', role=User.Role.CONTROL,
                                          branch=User.Branch.UYCHI, assigned_screen=18)
        # 1-quti: to'liq 1-sort — konteyner OTK da avtomatik bo'shaydi
        otk_res1 = self.post_json(otk_u3, reverse('control:api_submit'), {
            'box_id': boxes[0].id, 'mode': 'INITIAL', 'total_qty': 30, 'second_sort_qty': 0, 'repair_qty': 0,
        })
        self.assertEqual(otk_res1.json()['status'], 'OK', otk_res1.content)
        c1.refresh_from_db()
        self.assertEqual((c1.status, c1.box, c1.branch), (Container.Status.EMPTY, None, 'UYCHI'))
        self.assertEqual(ContainerEvent.objects.filter(container=c1, action=ContainerEvent.Action.RELEASED).count(), 1)

        # 2-quti: 1-sort + ta'mir — katta konteyner baribir darhol bo'shaydi
        otk_res2 = self.post_json(otk_u3, reverse('control:api_submit'), {
            'box_id': boxes[1].id, 'mode': 'INITIAL', 'total_qty': 25, 'second_sort_qty': 2, 'repair_qty': 3,
        })
        self.assertEqual(otk_res2.json()['status'], 'OK', otk_res2.content)
        c2.refresh_from_db()
        self.assertEqual((c2.status, c2.box), (Container.Status.EMPTY, None))

        # Sanoqchi CONTROL qog'ozini urganda xatosiz ishlaydi
        from production.packing_services import take_paper
        Order.objects.filter(id=batch.order_item.order_id).update(packing_beta=True)
        counter = User.objects.create_user(username='mf_sanoqchi_old', password='x', role=User.Role.COUNTER)
        packer = Worker.objects.create(worker_id='W-951', first_name='Taxlovchi', last_name='Ikki')
        _, error = take_paper(f'CONTROL:{boxes[0].box_code}', packer, counter)
        self.assertIsNone(error)

    def test_old_pastal_guards_block_dispatched_scanned_or_controlled(self):
        c1, c2, c3 = self.new_containers(3)
        self.client.force_login(self.sklad)

        # 1. Patokka berilgan eski pastal
        b_disp, [box_disp, _] = self._make_old_pastal('OLD-DISP')
        CuttingBatch.objects.filter(id=b_disp.id).update(
            dispatch_status=CuttingBatch.DispatchStatus.DISPATCHED, assigned_screen=4
        )
        r = self.client.get(reverse('meto_hub_flow_api_resolve'), {'code': f'CONTROL:{box_disp.box_code}'}).json()
        self.assertIsNotNone(r['problem'])
        self.assertFalse(r['will_adopt'])
        with self.assertRaises(FlowError):
            meto_flow.link_container(f'CONTROL:{box_disp.box_code}', c1.code, self.sklad)

        # 2. Tikuvga kirib bo'lgan (bilet skanerlangan) eski pastal
        b_scan, [box_scan, _] = self._make_old_pastal('OLD-SCAN')
        Ticket.objects.filter(box=box_scan).update(status=Ticket.Status.SCANNED)
        r = self.client.get(reverse('meto_hub_flow_api_resolve'), {'code': f'CONTROL:{box_scan.box_code}'}).json()
        self.assertIn('skanerlangan', r['problem'])
        self.assertFalse(r['will_adopt'])
        with self.assertRaises(FlowError):
            meto_flow.link_container(f'CONTROL:{box_scan.box_code}', c2.code, self.sklad)

        # 3. OTK dan o'tib bo'lgan eski pastal
        b_otk, [box_otk, _] = self._make_old_pastal('OLD-OTK')
        Box.objects.filter(id=box_otk.id).update(is_controlled=True)
        r = self.client.get(reverse('meto_hub_flow_api_resolve'), {'code': f'CONTROL:{box_otk.box_code}'}).json()
        self.assertIn('OTK', r['problem'])
        self.assertFalse(r['will_adopt'])
        with self.assertRaises(FlowError):
            meto_flow.link_container(f'CONTROL:{box_otk.box_code}', c3.code, self.sklad)

        # Hech biri PastalFlow ga o'tmagan
        self.assertFalse(PastalFlow.objects.filter(batch__in=[b_disp, b_scan, b_otk]).exists())


class TabletPastalLockTest(MetoFlowBase):
    """/tayyorlov/tablet/ — avtomatik pastal kodi, qolgan qutilar soni va pastal to'liq biriktirilmaguncha qulf."""

    def _split_batch(self, code, m_boxes=2, l_boxes=1):
        batch = self.cut(code)
        self.to_sklad(batch)
        first, second = self.items(batch)
        meto_flow.split_boxes(batch, {first.id: {'boxes': m_boxes}, second.id: {'boxes': l_boxes}}, self.sticker)
        Box.objects.filter(cutting_batch_item__batch=batch).update(is_printed=True)
        return batch, self.boxes(batch)

    def _resolve(self, code, enforce_lock=True):
        params = {'code': code}
        if enforce_lock:
            params['enforce_lock'] = '1'
        return self.client.get(reverse('meto_hub_flow_api_resolve'), params)

    def test_tablet_locks_pastal_until_complete_and_survives_reload(self):
        batch_a, boxes_a = self._split_batch('LOCK-A', m_boxes=2, l_boxes=1)   # 3 ta quti
        batch_b, boxes_b = self._split_batch('LOCK-B', m_boxes=1, l_boxes=1)   # 2 ta quti
        c1, c2, c3, c4, c5 = self.new_containers(5)
        self.client.force_login(self.sklad)

        # 1. Birinchi skaner: pastal avtomatik aniqlanadi va 0/3 (yana 3 ta qoldi) ko'rsatiladi
        r0 = self._resolve(f'CONTROL:{boxes_a[0].box_code}').json()
        self.assertEqual((r0['status'], r0['problem'], r0['lock_blocked']), ('OK', None, False))
        self.assertEqual(r0['batch_id'], batch_a.id)
        self.assertEqual(
            (r0['pastal_progress']['pastal'], r0['pastal_progress']['total'],
             r0['pastal_progress']['linked'], r0['pastal_progress']['remaining'], r0['pastal_progress']['complete']),
            ('LOCK-A', 3, 0, 3, False),
        )
        self.assertIsNone(r0['locked_pastal'])

        # 2. 1-quti biriktirilgach pastal QULFLANADI (1/3, yana 2 ta qoldi)
        l1 = self.post_json(self.sklad, reverse('meto_hub_flow_api_link'), {
            'box': boxes_a[0].box_code, 'container': c1.code, 'enforce_lock': True,
        }).json()
        self.assertEqual(l1['status'], 'OK')
        self.assertEqual((l1['pastal_progress']['linked'], l1['pastal_progress']['remaining']), (1, 2))
        self.assertEqual(l1['locked_pastal']['batch_id'], batch_a.id)
        self.assertEqual(self.client.session.get('tablet_link_batch_id'), batch_a.id)

        # 3. Planshet sahifasi yangilanganda (reload) va state API da ham qulf saqlanadi
        page = self.client.get(reverse('meto_hub_tablet'))
        self.assertEqual(page.status_code, 200)
        self.assertEqual(page.context['locked_pastal']['batch_id'], batch_a.id)
        self.assertEqual(page.context['locked_pastal']['remaining'], 2)
        self.assertIn('active-pastal-panel', page.content.decode())
        state = self.client.get(reverse('meto_hub_tablet_state')).json()
        self.assertEqual(state['locked_pastal']['batch_id'], batch_a.id)
        self.assertEqual(state['locked_pastal']['remaining'], 2)

        # 4. Boshqa pastal (LOCK-B) stikerini urishga ruxsat YO'Q (resolve ham, link ham bloklaydi)
        blocked_resolve = self._resolve(f'CONTROL:{boxes_b[0].box_code}').json()
        self.assertTrue(blocked_resolve['lock_blocked'])
        self.assertIn('LOCK-A', blocked_resolve['problem'])
        self.assertIn('1/3', blocked_resolve['problem'])
        self.assertIn('yana 2 ta quti qoldi', blocked_resolve['problem'])

        blocked_link = self.post_json(self.sklad, reverse('meto_hub_flow_api_link'), {
            'box': boxes_b[0].box_code, 'container': c2.code, 'enforce_lock': True,
        })
        self.assertEqual(blocked_link.status_code, 400)
        self.assertIn('LOCK-A', blocked_link.json()['message'])
        self.assertFalse(Container.objects.filter(box=boxes_b[0]).exists())

        # 5. Bo'sh konteynerni skanerlash (qutidan oldin ham) qulf paytida ruxsat etiladi
        rc = self._resolve(c2.code).json()
        self.assertEqual((rc['kind'], rc['problem'], rc['locked_pastal']['batch_id']), ('container', None, batch_a.id))

        # 6. Qolgan 2 ta qutini biriktirish → 2/3 da hali qulflangan, 3/3 da qulf OCHILADI
        l2 = self.post_json(self.sklad, reverse('meto_hub_flow_api_link'), {
            'box': boxes_a[1].box_code, 'container': c2.code, 'enforce_lock': True,
        }).json()
        self.assertEqual((l2['pastal_progress']['linked'], l2['pastal_progress']['remaining']), (2, 1))
        self.assertEqual(l2['locked_pastal']['batch_id'], batch_a.id)

        l3 = self.post_json(self.sklad, reverse('meto_hub_flow_api_link'), {
            'box': boxes_a[2].box_code, 'container': c3.code, 'enforce_lock': True,
        }).json()
        self.assertTrue(l3['pastal_progress']['complete'])
        self.assertEqual((l3['pastal_progress']['linked'], l3['pastal_progress']['remaining']), (3, 0))
        self.assertIsNone(l3['locked_pastal'])
        self.assertNotIn('tablet_link_batch_id', self.client.session)

        # 7. Endi LOCK-B ga o'tish bemalol ishlaydi va LOCK-B qulflanadi (1/2)
        rb = self._resolve(f'CONTROL:{boxes_b[0].box_code}').json()
        self.assertEqual((rb['problem'], rb['lock_blocked']), (None, False))
        lb1 = self.post_json(self.sklad, reverse('meto_hub_flow_api_link'), {
            'box': boxes_b[0].box_code, 'container': c4.code, 'enforce_lock': True,
        }).json()
        self.assertEqual(lb1['locked_pastal']['batch_id'], batch_b.id)
        self.assertEqual(lb1['locked_pastal']['remaining'], 1)
        # Boshqa konteyner qoldi
        lb2 = self.post_json(self.sklad, reverse('meto_hub_flow_api_link'), {
            'box': boxes_b[1].box_code, 'container': c5.code, 'enforce_lock': True,
        }).json()
        self.assertTrue(lb2['pastal_progress']['complete'])
        self.assertIsNone(lb2['locked_pastal'])

    def test_tablet_unlink_releases_at_zero_and_relocks_from_complete(self):
        batch_a, boxes_a = self._split_batch('UNL-A', m_boxes=1, l_boxes=1)   # 2 ta quti
        batch_b, boxes_b = self._split_batch('UNL-B', m_boxes=1, l_boxes=1)
        c1, c2 = self.new_containers(2)
        self.client.force_login(self.sklad)

        # 1/2 biriktirildi → qulflandi
        self.post_json(self.sklad, reverse('meto_hub_flow_api_link'), {
            'box': boxes_a[0].box_code, 'container': c1.code, 'enforce_lock': True,
        })
        self.assertEqual(self.client.session.get('tablet_link_batch_id'), batch_a.id)

        # Yagona biriktirilgan quti bekor qilinsa (0/2) → qulf ochiladi (adashib boshlangan pastalni bekor qilish)
        u0 = self.post_json(self.sklad, reverse('meto_hub_flow_api_unlink'), {
            'code': c1.code, 'enforce_lock': True,
        }).json()
        self.assertEqual(u0['status'], 'OK')
        self.assertIsNone(u0['locked_pastal'])
        self.assertEqual(self._resolve(f'CONTROL:{boxes_b[0].box_code}').json()['problem'], None)

        # 2/2 yakunlab, so'ng bittasini bekor qilsa (1/2) → qayta qulflanadi (chala qolib ketmasin)
        self.post_json(self.sklad, reverse('meto_hub_flow_api_link'), {
            'box': boxes_a[0].box_code, 'container': c1.code, 'enforce_lock': True,
        })
        self.post_json(self.sklad, reverse('meto_hub_flow_api_link'), {
            'box': boxes_a[1].box_code, 'container': c2.code, 'enforce_lock': True,
        })
        self.assertNotIn('tablet_link_batch_id', self.client.session)

        u1 = self.post_json(self.sklad, reverse('meto_hub_flow_api_unlink'), {
            'code': c2.code, 'enforce_lock': True,
        }).json()
        self.assertEqual(u1['locked_pastal']['batch_id'], batch_a.id)
        self.assertEqual((u1['locked_pastal']['linked'], u1['locked_pastal']['remaining']), (1, 1))

    def test_tablet_unlink_all_releases_containers_and_lock(self):
        """«Hammasini bo'shatish» (egasi 2026-12-07): boshlangan pastalning barcha konteynerlari bo'shaydi,
        qutilar biriktirilmagan bo'lib qoladi va planshet qulfi ochiladi."""
        batch_a, boxes_a = self._split_batch('ALL-A', m_boxes=2, l_boxes=1)   # 3 ta quti
        batch_b, boxes_b = self._split_batch('ALL-B', m_boxes=1, l_boxes=1)
        c1, c2, c3 = self.new_containers(3)
        self.client.force_login(self.sklad)
        for box, cont in ((boxes_a[0], c1), (boxes_a[1], c2)):
            self.post_json(self.sklad, reverse('meto_hub_flow_api_link'), {
                'box': box.box_code, 'container': cont.code, 'enforce_lock': True,
            })
        self.assertEqual(self.client.session.get('tablet_link_batch_id'), batch_a.id)

        # Ruxsati yo'q rol (TASNIF) bo'shata olmaydi; METO / METO_SKLAD — sklad ishlari (STEP_ROLES['sklad'])
        denied = self.post_json(self.tasnif, reverse('meto_hub_flow_api_unlink_all'), {'batch_id': batch_a.id})
        self.assertIn(denied.status_code, (302, 403))
        self.assertEqual(Container.objects.filter(box__cutting_batch_item__batch=batch_a).count(), 2)

        self.client.force_login(self.sklad)
        r = self.post_json(self.sklad, reverse('meto_hub_flow_api_unlink_all'), {'batch_id': batch_a.id}).json()
        self.assertEqual(r['status'], 'OK')
        self.assertEqual(sorted(r['released']), sorted([c1.code, c2.code]))
        self.assertIsNone(r['locked_pastal'])
        self.assertEqual((r['pastal_progress']['linked'], r['pastal_progress']['remaining']), (0, 3))
        self.assertNotIn('tablet_link_batch_id', self.client.session)

        for cont in (c1, c2):
            cont.refresh_from_db()
            self.assertEqual((cont.status, cont.box_id), (Container.Status.EMPTY, None))
            ev = ContainerEvent.objects.filter(container=cont).order_by('-id').first()
            self.assertEqual(ev.action, ContainerEvent.Action.UNLINKED)
            self.assertIn("hammasini bo'shatish", ev.note)
        # Qutilar va stikerlar joyida (oltin qoida), pastal skladda qoladi
        self.assertEqual(Box.objects.filter(cutting_batch_item__batch=batch_a).exclude(status=Box.Status.CANCELLED).count(), 3)
        self.assertEqual(meto_flow.get_flow(batch_a).stage, PastalFlow.Stage.SKLAD)

        # Endi boshqa pastalga o'tish mumkin; bo'shagan konteyner qayta ishlatiladi
        self.assertIsNone(self._resolve(f'CONTROL:{boxes_b[0].box_code}').json()['problem'])
        ok = self.post_json(self.sklad, reverse('meto_hub_flow_api_link'), {
            'box': boxes_b[0].box_code, 'container': c1.code, 'enforce_lock': True,
        }).json()
        self.assertEqual(ok['status'], 'OK')

        # Biriktirilgan konteyneri yo'q pastal — tushunarli xato
        again = self.post_json(self.sklad, reverse('meto_hub_flow_api_unlink_all'), {'batch_id': batch_a.id})
        self.assertEqual(again.status_code, 400)
        self.assertIn("biriktirilgan konteyner yo'q", again.json()['message'])

    def test_unlink_all_refused_when_pastal_left_sklad(self):
        batch_a, boxes_a = self._split_batch('ALL-C', m_boxes=1, l_boxes=1)
        c1 = self.new_containers(1)[0]
        meto_flow.link_container(f'CONTROL:{boxes_a[0].box_code}', c1.code, self.sklad)
        PastalFlow.objects.filter(batch=batch_a).update(stage=PastalFlow.Stage.AT_PATOK)
        with self.assertRaisesMessage(FlowError, 'skladda emas'):
            meto_flow.unlink_batch(batch_a, self.sklad)
        c1.refresh_from_db()
        self.assertEqual(c1.box_id, boxes_a[0].id)

    def test_tablet_lock_auto_releases_when_remaining_box_cancelled_or_completed_elsewhere(self):
        batch_a, boxes_a = self._split_batch('AUTO-A', m_boxes=1, l_boxes=1)
        batch_b, boxes_b = self._split_batch('AUTO-B', m_boxes=1, l_boxes=1)
        c1, c2 = self.new_containers(2)
        self.client.force_login(self.sklad)

        # 1/2 biriktirilib qulflandi
        self.post_json(self.sklad, reverse('meto_hub_flow_api_link'), {
            'box': boxes_a[0].box_code, 'container': c1.code, 'enforce_lock': True,
        })
        self.assertEqual(self.client.session.get('tablet_link_batch_id'), batch_a.id)

        # Qolgan quti bekor qilinsa — qulf avtomatik ochiladi
        Box.objects.filter(id=boxes_a[1].id).update(status=Box.Status.CANCELLED)
        rb = self._resolve(f'CONTROL:{boxes_b[0].box_code}').json()
        self.assertEqual((rb['problem'], rb['lock_blocked'], rb['locked_pastal']), (None, False, None))
        self.assertNotIn('tablet_link_batch_id', self.client.session)

        # Yana bir qulflash: boshqa qurilma qolgan qutini biriktirib qo'ysa ham planshet ochiladi
        self.post_json(self.sklad, reverse('meto_hub_flow_api_link'), {
            'box': boxes_b[0].box_code, 'container': c2.code, 'enforce_lock': True,
        })
        c3 = self.new_containers(1)[0]
        meto_flow.link_container(f'CONTROL:{boxes_b[1].box_code}', c3.code, self.sklad)
        page = self.client.get(reverse('meto_hub_tablet'))
        self.assertIsNone(page.context['locked_pastal'])
        self.assertNotIn('tablet_link_batch_id', self.client.session)

    def test_tablet_locked_pastal_json_escapes_script_tags(self):
        Article.objects.filter(id=self.article.id).update(name='Model </script><img src=x>')
        batch_a, boxes_a = self._split_batch('XSS-A', m_boxes=1, l_boxes=1)
        c1 = self.new_containers(1)[0]
        self.client.force_login(self.sklad)
        self.post_json(self.sklad, reverse('meto_hub_flow_api_link'), {
            'box': boxes_a[0].box_code, 'container': c1.code, 'enforce_lock': True,
        })
        html = self.client.get(reverse('meto_hub_tablet')).content.decode()
        self.assertNotIn('Model </script>', html)
        self.assertIn('Model \\u003C/script\\u003E', html)


class OtkAcceptContainerReleaseTest(MetoFlowBase):
    """OTK qutini scan qilib 'Tasdiqlash va qabul qilish' bosganda konteyner darhol bo'shashi va barcha chet holatlar."""

    def setUp(self):
        super().setUp()
        codes = self.ready()
        meto_flow.give_to_patok(self.batch, 3, codes, self.sklad)
        self.box = self.boxes()[0]
        self.big = Container.objects.get(box=self.box)
        self.small = self.new_containers(1, 'SMALL')[0]
        self.client.force_login(self.otk)

    def test_accept_api_releases_container_before_submit_and_is_idempotent(self):
        # 1. OTK /api/accept/ bosilishi bilan (hali /api/submit/ chaqirilmasdan!) konteyner bo'shaydi
        res = self.post_json(self.otk, reverse('control:api_accept'), {'box_id': self.box.id})
        self.assertEqual(res.status_code, 200, res.content)
        self.assertEqual((res.json()['status'], res.json()['released_container']), ('OK', self.big.code))

        self.big.refresh_from_db()
        self.assertEqual((self.big.status, self.big.box, self.big.linked_at), (Container.Status.EMPTY, None, None))
        self.assertEqual(ContainerEvent.objects.filter(container=self.big, action=ContainerEvent.Action.RELEASED).count(), 1)

        # 2. Keyin /api/submit/ bosilganda ikkinchi RELEASED yozuvi qo'shilmaydi va saqlash xatosiz o'tadi
        sub = self.post_json(self.otk, reverse('control:api_submit'), {
            'box_id': self.box.id, 'mode': 'INITIAL', 'total_qty': self.box.quantity,
            'second_sort_qty': 0, 'repair_qty': 0,
        })
        self.assertEqual(sub.status_code, 200, sub.content)
        self.assertEqual(sub.json()['status'], 'OK')
        self.assertEqual(ContainerEvent.objects.filter(container=self.big, action=ContainerEvent.Action.RELEASED).count(), 1)

    def test_accept_api_blocks_when_all_operations_required_and_unscanned(self):
        ControlSetting.objects.create(require_all_operations_scanned=True)
        res = self.post_json(self.otk, reverse('control:api_accept'), {'box_id': self.box.id})
        self.assertEqual(res.status_code, 400)
        self.assertEqual(res.json()['status'], 'UNSCANNED_OPERATIONS')
        self.big.refresh_from_db()
        self.assertEqual((self.big.status, self.big.box_id), (Container.Status.AT_PATOK, self.box.id))

    def test_both_control_pages_call_api_accept_on_step2_transition(self):
        accept_url = reverse('control:api_accept')
        self.assertContains(self.client.get(reverse('control:home')), accept_url)
        self.assertContains(self.client.get(reverse('control:v2_home')), accept_url)

    def test_repair_return_on_classic_control_releases_remaining_big_and_small(self):
        # Ilgari ta'mirga yuborilgan va katta konteyneri ham qolib ketgan holat
        sub1 = self.post_json(self.otk, reverse('control:v2_api_submit'), {
            'box_id': self.box.id, 'mode': 'INITIAL', 'total_qty': self.box.quantity,
            'repair_qty': 2, 'repair_container': self.small.code,
        })
        self.assertEqual(sub1.status_code, 200, sub1.content)
        # Simulyatsiya: agar katta konteyner bog'lanib qolgan bo'lsa ham REPAIR_RETURN uni bo'shatadi
        Container.objects.filter(id=self.big.id).update(box=self.box, status=Container.Status.AT_PATOK)

        sub2 = self.post_json(self.otk, reverse('control:api_submit'), {
            'box_id': self.box.id, 'mode': 'REPAIR_RETURN', 'defect_qty': 2, 're_repair_qty': 0,
        })
        self.assertEqual(sub2.status_code, 200, sub2.content)
        self.big.refresh_from_db()
        self.small.refresh_from_db()
        self.assertEqual((self.big.status, self.big.box_id), (Container.Status.EMPTY, None))
        self.assertEqual((self.small.status, self.small.repair_receipt_id), (Container.Status.EMPTY, None))

    def test_completed_lookup_self_heals_and_relinking_inspected_box_is_blocked(self):
        self.post_json(self.otk, reverse('control:api_submit'), {
            'box_id': self.box.id, 'mode': 'INITIAL', 'total_qty': self.box.quantity,
            'second_sort_qty': 0, 'repair_qty': 0,
        })
        # Eski davrdan qolib ketgan holatni tiklab tekshiramiz: lookup bo'shatishi kerak
        Container.objects.filter(id=self.big.id).update(box=self.box, status=Container.Status.AT_PATOK)
        lk = self.client.get(reverse('control:api_lookup'), {'code': f'CONTROL:{self.box.box_code}'})
        self.assertEqual(lk.status_code, 200)
        self.big.refresh_from_db()
        self.assertEqual((self.big.status, self.big.box_id), (Container.Status.EMPTY, None))

        # OTK dan o'tgan qutini SKLAD bosqichida qayta konteynerga bog'lab bo'lmaydi
        PastalFlow.objects.filter(batch=self.batch).update(stage=PastalFlow.Stage.SKLAD)
        other = self.new_containers(1)[0]
        with self.assertRaisesRegex(FlowError, "OTK dan o'tgan"):
            meto_flow.link_container(f'CONTROL:{self.box.box_code}', other.code, self.sklad)

    def test_cancel_order_releases_linked_containers(self):
        # manager_order_update_status -> CANCELLED barcha konteynerlarni bo'shatishi kerak
        self.client.force_login(self.admin)
        self.client.post(reverse('manager_order_update_status', args=[self.order.id]), {
            'status': Order.Status.CANCELLED,
        })
        self.big.refresh_from_db()
        self.assertEqual((self.big.status, self.big.box_id), (Container.Status.EMPTY, None))
        self.box.refresh_from_db()
        self.assertEqual(self.box.status, Box.Status.CANCELLED)


class ShipmentRecallToBoshSkladTest(MetoFlowBase):
    """Jo'natilgan (yo'ldagi) yuk xati yoki undagi alohida pastalni Bosh skladga qaytarish."""

    def _ship_two(self):
        batch2 = self.cut('11-2', m=30, l=20)
        codes1 = self.ready(self.batch, kg='12.5')
        codes2 = self.ready(batch2, kg='8.0')
        shipment = meto_flow.create_shipment(
            [self.batch, batch2],
            codes1 + codes2,
            self.sklad,
            vehicle='50A123BC',
            driver='Ali',
        )
        return batch2, codes1, codes2, shipment

    def test_full_shipment_recall_returns_all_pastals_directly_to_bosh_sklad(self):
        batch2, codes1, codes2, shipment = self._ship_two()
        box_count_before = Box.objects.exclude(status=Box.Status.CANCELLED).count()
        total_shipments_before = Shipment.objects.count()

        res = self.post_json(
            self.sklad,
            reverse('meto_hub_flow_api_shipment_recall', args=[shipment.id]),
            {'note': "Xato yuklandi"},
        )
        self.assertEqual(res.status_code, 200, res.content)
        data = res.json()
        self.assertEqual((data['status'], data['recalled_count'], data['closed']), ('OK', 2, True))
        self.assertIn("avtomatik Bosh skladga tushdi", data['message'])

        shipment.refresh_from_db()
        self.assertEqual(shipment.status, Shipment.Status.CLOSED)
        self.assertIsNotNone(shipment.closed_at)
        for line in shipment.lines.all():
            self.assertEqual(line.status, ShipmentPastal.Status.RETURNED)
            self.assertEqual(line.resolved_by_id, self.sklad.id)
            self.assertIsNotNone(line.resolved_at)
            self.assertIn('Xato yuklandi', line.note)

        # Pastallar darhol Bosh skladga (SKLAD / HQ) tushgan, kg va qabul ma'lumoti saqlangan
        for batch, expected_kg in ((self.batch, Decimal('12.5')), (batch2, Decimal('8.0'))):
            batch.refresh_from_db()
            flow = meto_flow.get_flow(batch)
            self.assertEqual((flow.stage, flow.branch), (PastalFlow.Stage.SKLAD, 'HQ'))
            self.assertIsNotNone(flow.sklad_received_at)
            self.assertEqual(batch.actual_weight_kg, expected_kg)

        # Konteynerlar FILLED / HQ holatiga qaytgan, qutiga bog'langanligicha qolgan
        for code in codes1 + codes2:
            c = meto_flow.find_container(code)
            self.assertEqual((c.status, c.branch), (Container.Status.FILLED, 'HQ'))
            self.assertIsNotNone(c.box_id)
            ev = ContainerEvent.objects.filter(container=c).order_by('-id').first()
            self.assertEqual((ev.action, ev.branch), (ContainerEvent.Action.RETURNED, 'HQ'))

        # Oltin qoida: quti va stikerlar o'zgarmagan; Uychi→Koson qaytarish yuk xati yaratilmagan
        self.assertEqual(Box.objects.exclude(status=Box.Status.CANCELLED).count(), box_count_before)
        self.assertEqual(Shipment.objects.count(), total_shipments_before)

        # Uychida kelayotgan yuk bo'sh, Koson skladda esa pastallar va kg tiklangan
        self.client.force_login(self.sklad)
        partial = self.client.get(reverse('meto_hub_flow_sklad'), {'partial': '1'}).json()
        self.assertEqual(partial['ship_counts']['dispatched'], 0)
        self.assertEqual(partial['total_all_count'], 2)
        self.assertEqual(partial['total_kg'], '20.5')

        # Qaytgan pastalni darhol Koson patogiga berish yoki qayta jo'natish mumkin
        meto_flow.give_to_patok(self.batch, 3, codes1, self.sklad)
        self.assertEqual(meto_flow.get_flow(self.batch).stage, PastalFlow.Stage.AT_PATOK)

    def test_single_line_recall_returns_only_selected_pastal_and_keeps_others_in_transit(self):
        batch2, codes1, codes2, shipment = self._ship_two()
        line1 = shipment.lines.get(batch=self.batch)
        line2 = shipment.lines.get(batch=batch2)

        res1 = self.post_json(
            self.sklad,
            reverse('meto_hub_flow_api_shipment_line_recall', args=[line1.id]),
            {'note': "Noto'g'ri zakaz"},
        )
        self.assertEqual(res1.status_code, 200, res1.content)
        self.assertFalse(res1.json()['closed'])

        shipment.refresh_from_db()
        line1.refresh_from_db()
        line2.refresh_from_db()
        self.assertEqual(shipment.status, Shipment.Status.IN_TRANSIT)
        self.assertEqual(line1.status, ShipmentPastal.Status.RETURNED)
        self.assertEqual(line2.status, ShipmentPastal.Status.IN_TRANSIT)

        # 1-pastal Bosh skladda, 2-pastal esa hamon yo'lda
        self.assertEqual((meto_flow.get_flow(self.batch).stage, meto_flow.get_flow(self.batch).branch),
                         (PastalFlow.Stage.SKLAD, 'HQ'))
        self.assertEqual(meto_flow.get_flow(batch2).stage, PastalFlow.Stage.IN_TRANSIT)
        for code in codes1:
            self.assertEqual((meto_flow.find_container(code).status, meto_flow.find_container(code).branch),
                             (Container.Status.FILLED, 'HQ'))
        for code in codes2:
            self.assertEqual(meto_flow.find_container(code).status, Container.Status.IN_TRANSIT)

        # Qolgan 2-pastal ham qaytarilganda yuk xati yopiladi
        res2 = self.post_json(
            self.sklad,
            reverse('meto_hub_flow_api_shipment_line_recall', args=[line2.id]),
            {},
        )
        self.assertEqual(res2.status_code, 200, res2.content)
        self.assertTrue(res2.json()['closed'])
        shipment.refresh_from_db()
        self.assertEqual(shipment.status, Shipment.Status.CLOSED)
        self.assertEqual((meto_flow.get_flow(batch2).stage, meto_flow.get_flow(batch2).branch),
                         (PastalFlow.Stage.SKLAD, 'HQ'))

    def test_recall_on_partially_accepted_shipment_and_invalid_states(self):
        batch2, codes1, codes2, shipment = self._ship_two()
        line1 = shipment.lines.get(batch=self.batch)
        line2 = shipment.lines.get(batch=batch2)

        # Uychi 1-pastalni qabul qilib qo'ydi
        meto_flow.receive_line(line1, codes1, self.uychi)

        # Allaqachon qabul qilingan 1-qatorni qaytarib bo'lmaydi
        bad_line = self.post_json(
            self.sklad,
            reverse('meto_hub_flow_api_shipment_line_recall', args=[line1.id]),
            {},
        )
        self.assertEqual(bad_line.status_code, 400)

        # Butun yuk xati qaytarilganda faqat yo'ldagi 2-pastal Bosh skladga tushadi, 1-pastal Uychida qoladi
        ok_ship = self.post_json(
            self.sklad,
            reverse('meto_hub_flow_api_shipment_recall', args=[shipment.id]),
            {},
        )
        self.assertEqual(ok_ship.status_code, 200, ok_ship.content)
        self.assertEqual((ok_ship.json()['recalled_count'], ok_ship.json()['closed']), (1, True))
        line1.refresh_from_db()
        line2.refresh_from_db()
        self.assertEqual(line1.status, ShipmentPastal.Status.ACCEPTED)
        self.assertEqual(line2.status, ShipmentPastal.Status.RETURNED)
        self.assertEqual(meto_flow.get_flow(self.batch).branch, 'UYCHI')
        self.assertEqual((meto_flow.get_flow(batch2).stage, meto_flow.get_flow(batch2).branch),
                         (PastalFlow.Stage.SKLAD, 'HQ'))

        # Yopilgan yuk xatini qaytarib bo'lmaydi
        closed_err = self.post_json(
            self.sklad,
            reverse('meto_hub_flow_api_shipment_recall', args=[shipment.id]),
            {},
        )
        self.assertEqual(closed_err.status_code, 400)

        # Uychi → Koson qaytarish yuk xatini bu tugma bilan qaytarib bo'lmaydi
        codes_r = self.ready(self.cut('11-3'), kg='5.0')
        ship_r = meto_flow.create_shipment([CuttingBatch.objects.get(pastal_code='11-3')], codes_r, self.sklad)
        back = meto_flow.return_line(ship_r.lines.first(), self.uychi, note='Uychidan qaytish')
        wrong_dir = self.post_json(
            self.sklad,
            reverse('meto_hub_flow_api_shipment_recall', args=[back.id]),
            {},
        )
        self.assertEqual(wrong_dir.status_code, 400)

    def test_permissions_and_sklad_modal_ui_controls(self):
        batch2, _c1, _c2, shipment = self._ship_two()
        line1 = shipment.lines.get(batch=self.batch)

        # Uychi skladi va Tasnif qaytarish API siga kira olmaydi
        for role_user in (self.uychi, self.tasnif):
            r1 = self.post_json(role_user, reverse('meto_hub_flow_api_shipment_recall', args=[shipment.id]), {})
            self.assertIn(r1.status_code, (302, 403))
            r2 = self.post_json(role_user, reverse('meto_hub_flow_api_shipment_line_recall', args=[line1.id]), {})
            self.assertIn(r2.status_code, (302, 403))

        # Sklad sahifasida ham, partial da ham Qaytarish tugmalari ko'rinadi
        self.client.force_login(self.sklad)
        page = self.client.get(reverse('meto_hub_flow_sklad'))
        self.assertEqual(page.status_code, 200)
        html = page.content.decode()
        self.assertIn(f"recallShipment({shipment.id},", html)
        self.assertIn(f"recallShipmentLine({line1.id},", html)
        partial = self.client.get(reverse('meto_hub_flow_sklad'), {'partial': '1'}).json()
        self.assertIn(f"recallShipment({shipment.id},", partial['sections']['dispatched-body'])
        self.assertIn(f"recallShipmentLine({line1.id},", partial['sections']['dispatched-body'])

        # METO ham STEP_ROLES['sklad'] ichida — qaytarishi mumkin
        r_meto = self.post_json(self.meto, reverse('meto_hub_flow_api_shipment_line_recall', args=[line1.id]), {})
        self.assertEqual(r_meto.status_code, 200, r_meto.content)
        self.assertEqual(meto_flow.get_flow(batch2).stage, PastalFlow.Stage.IN_TRANSIT)





class TabletContainerAuditTest(MetoFlowBase):
    """Planshet «Tekshirish» (vaqtinchalik, egasi 2026-12-09): jismonan bo'sh konteynerlar skanerlanadi —
    bazada bo'sh = yashil, band = qizil; «Hammasini bo'shatish» bandlarini bo'sh holatga keltiradi."""

    def setUp(self):
        super().setUp()
        codes = self.ready()
        meto_flow.give_to_patok(self.batch, 3, codes, self.sklad)
        self.box = self.boxes()[0]
        self.busy = Container.objects.get(box=self.box)
        self.free = self.new_containers(1)[0]
        self.audit_url = reverse('meto_hub_flow_api_container_audit')
        self.release_url = reverse('meto_hub_flow_api_container_audit_release')

    def test_audit_marks_green_red_and_unknown_without_changing_anything(self):
        res = self.post_json(self.sklad, self.audit_url,
                             {'codes': [self.free.code, f"kont+{self.busy.number}", self.free.code, 'KONT-999999', 'xx']})
        self.assertEqual(res.status_code, 200, res.content)
        rows = res.json()['rows']
        self.assertEqual([(r['code'], r['found'], r['empty']) for r in rows],
                         [(self.free.code, True, True), (self.busy.code, True, False), ('KONT-999999', False, False)])
        self.assertIn(self.box.box_code, rows[1]['detail'])
        self.assertEqual(rows[1]['status_label'], 'Patokda')
        self.busy.refresh_from_db()
        self.assertEqual((self.busy.status, self.busy.box_id), (Container.Status.AT_PATOK, self.box.id))

    def test_release_empties_only_busy_ones_and_logs_it(self):
        before = ContainerEvent.objects.filter(action=ContainerEvent.Action.RELEASED).count()
        res = self.post_json(self.sklad, self.release_url, {'codes': [self.free.code, self.busy.code]})
        self.assertEqual(res.status_code, 200, res.content)
        self.assertEqual(res.json()['released'], [self.busy.code])
        self.assertTrue(all(r['empty'] for r in res.json()['rows']))
        self.busy.refresh_from_db()
        self.assertEqual((self.busy.status, self.busy.box, self.busy.linked_at, self.busy.branch),
                         (Container.Status.EMPTY, None, None, 'HQ'))
        event = ContainerEvent.objects.filter(container=self.busy, action=ContainerEvent.Action.RELEASED).get()
        self.assertEqual((event.box_id, event.user_id), (self.box.id, self.sklad.id))
        self.assertEqual(ContainerEvent.objects.filter(action=ContainerEvent.Action.RELEASED).count(), before + 1)
        # quti va stikerlarga tegilmaydi (oltin qoida)
        box = Box.objects.get(id=self.box.id)
        self.assertEqual((box.box_code, box.status), (self.box.box_code, self.box.status))
        # qayta bosilsa hech narsa o'zgarmaydi
        again = self.post_json(self.sklad, self.release_url, {'codes': [self.busy.code]})
        self.assertEqual(again.json()['released'], [])

    def test_repair_container_is_released_too(self):
        receipt = RepairReceipt.objects.create(box=self.box, cycle=1, quantity=2)
        small = self.new_containers(1, 'SMALL')[0]
        small.repair_receipt, small.status = receipt, Container.Status.IN_REPAIR
        small.save()
        rows = self.post_json(self.sklad, self.audit_url, {'codes': [small.code]}).json()['rows']
        self.assertFalse(rows[0]['empty'])
        self.post_json(self.sklad, self.release_url, {'codes': [small.code]})
        small.refresh_from_db()
        self.assertEqual((small.status, small.repair_receipt_id), (Container.Status.EMPTY, None))

    def test_permissions_and_empty_request(self):
        # planshetga kira olmaydigan rol (OTK) — taqiqlangan, hech narsa o'zgarmaydi
        self.assertEqual(self.post_json(self.otk, self.audit_url, {'codes': [self.busy.code]}).status_code, 403)
        self.assertEqual(self.post_json(self.otk, self.release_url, {'codes': [self.busy.code]}).status_code, 403)
        self.assertEqual(self.post_json(self.sklad, self.release_url, {'codes': []}).status_code, 400)
        self.busy.refresh_from_db()
        self.assertEqual(self.busy.status, Container.Status.AT_PATOK)

    def test_every_tablet_role_can_audit_and_release(self):
        # egasi 2026-12-09: vaqtinchalik chora — planshetni ishlata oladigan har bir rol bo'shata oladi
        others = self.new_containers(4)
        for user, container in zip((self.tasnif, self.sticker, self.meto, self.uychi), others):
            container.status = Container.Status.FILLED
            container.save()
            res = self.post_json(user, self.release_url, {'codes': [container.code]})
            self.assertEqual(res.status_code, 200, (user.role, res.content))
            self.assertEqual(res.json()['released'], [container.code])
            container.refresh_from_db()
            self.assertEqual(container.status, Container.Status.EMPTY)

    def test_tablet_page_shows_the_audit_button_only_for_koson(self):
        self.client.force_login(self.sklad)
        page = self.client.get(reverse('meto_hub_tablet'))
        self.assertContains(page, 'id="audit-modal"')
        self.assertContains(page, self.audit_url)
        self.client.force_login(self.uychi)
        self.assertNotContains(self.client.get(reverse('meto_hub_tablet')), 'id="audit-modal"')


class UychiReturnToKosonTest(MetoFlowBase):
    """Superadmin: Uychi skladidagi pastalni yuk xatisiz darhol Koson Bosh skladiga qaytarish (egasi 2026-12-10)."""

    def setUp(self):
        super().setUp()
        self.codes = self.ready()
        shipment = meto_flow.create_shipment([self.batch], self.codes, self.sklad)
        meto_flow.receive_line(shipment.lines.get(), self.codes, self.uychi)
        self.url = reverse('meto_hub_flow_api_return_uychi', args=[self.batch.id])

    def test_superadmin_returns_pastal_to_koson_sklad_without_touching_boxes(self):
        box_codes = [b.box_code for b in self.boxes()]
        shipments = Shipment.objects.count()
        self.client.force_login(self.admin)
        page = self.client.get(reverse('meto_hub_flow_uychi'))
        self.assertContains(page, 'Kosonga qaytarish')
        res = self.post_json(self.admin, self.url, {'note': 'Xato yuborilgan'})
        self.assertEqual(res.status_code, 200, res.content)
        flow = meto_flow.get_flow(self.batch)
        self.assertEqual((flow.stage, flow.branch), (PastalFlow.Stage.SKLAD, 'HQ'))
        self.assertEqual(set(Container.objects.values_list('status', 'branch')), {(Container.Status.FILLED, 'HQ')})
        self.assertEqual(ContainerEvent.objects.filter(action=ContainerEvent.Action.RETURNED,
                                                       note__contains='Xato yuborilgan').count(), len(self.codes))
        self.assertEqual([b.box_code for b in self.boxes()], box_codes)   # oltin qoida
        self.assertEqual(Shipment.objects.count(), shipments)             # yuk xatisiz
        self.assertEqual(Container.objects.filter(box__in=self.boxes()).count(), len(self.codes))   # biriktiruv qoladi
        # Bosh skladda tayyor: yana patokka berish yoki Uychiga jo'natish mumkin
        meto_flow.give_to_patok(self.batch, 3, self.codes, self.sklad)
        self.assertEqual(meto_flow.get_flow(self.batch).stage, PastalFlow.Stage.AT_PATOK)

    def test_only_superadmin_and_only_from_uychi_sklad(self):
        self.client.force_login(self.uychi)
        self.assertNotContains(self.client.get(reverse('meto_hub_flow_uychi')), 'Kosonga qaytarish')
        for user in (self.uychi, self.sklad, self.meto):
            self.assertEqual(self.post_json(user, self.url, {}).status_code, 403)
        self.assertEqual(meto_flow.get_flow(self.batch).branch, 'UYCHI')
        with self.assertRaises(FlowError):
            meto_flow.return_uychi_to_koson(self.batch, self.uychi)
        self.assertEqual(self.post_json(self.admin, self.url, {}).status_code, 200)
        res = self.post_json(self.admin, self.url, {})   # endi Koson skladida — qayta bo'lmaydi
        self.assertEqual(res.status_code, 400)
        meto_flow.give_to_patok(self.batch, 3, self.codes, self.sklad)
        self.assertEqual(self.post_json(self.admin, self.url, {}).status_code, 400)   # patokdagi pastal ham emas


class UychiIncomingReturnToKosonTest(MetoFlowBase):
    """Superadmin: Uychiga kelayotgan (tekshirib qabul kutayotgan) pastalni ham darhol Koson Bosh skladiga qaytarish."""

    def test_superadmin_sees_button_and_line_returns_to_koson(self):
        codes = self.ready()
        shipment = meto_flow.create_shipment([self.batch], codes, self.sklad)
        line = shipment.lines.get()
        self.client.force_login(self.uychi)
        self.assertNotContains(self.client.get(reverse('meto_hub_flow_uychi')), 'Kosonga qaytarish')
        self.assertEqual(self.post_json(self.uychi, reverse('meto_hub_flow_api_shipment_line_recall', args=[line.id]),
                                        {}).status_code, 403)
        self.client.force_login(self.admin)
        page = self.client.get(reverse('meto_hub_flow_uychi'))
        self.assertContains(page, f'recallShipmentLine({line.id},')
        res = self.post_json(self.admin, reverse('meto_hub_flow_api_shipment_line_recall', args=[line.id]),
                             {'note': 'Xato'})
        self.assertEqual(res.status_code, 200, res.content)
        flow = meto_flow.get_flow(self.batch)
        self.assertEqual((flow.stage, flow.branch), (PastalFlow.Stage.SKLAD, 'HQ'))
        self.assertEqual(set(Container.objects.values_list('status', 'branch')), {(Container.Status.FILLED, 'HQ')})
        self.assertNotContains(self.client.get(reverse('meto_hub_flow_uychi')), f'recallShipmentLine({line.id},')


class ReturnedPastalWithReleasedContainersTest(MetoFlowBase):
    """P12-36 holati (real baza 2026-12-10): Uychiga jo'natilgan, konteynerlari Tekshirishda bo'shatilgan, keyin Uychi
    qaytarish yuk xati bilan Kosonga qaytargan — Koson uni konteynersiz qabul qiladi, qayta biriktirib patokka beradi."""

    def test_koson_receives_return_without_containers_then_relinks_and_gives_to_patok(self):
        codes = self.ready()
        shipment = meto_flow.create_shipment([self.batch], codes, self.sklad)
        meto_flow.release_audited_containers(codes, self.sklad)        # planshet "Tekshirish": jismonan bo'sh
        back = meto_flow.return_line(shipment.lines.get(), self.uychi, '')
        back_line = back.lines.get()
        self.client.force_login(self.sklad)
        self.assertContains(self.client.get(reverse('meto_hub_flow_sklad')), 'Uychidan qaytgan pastallar')
        res = self.post_json(self.sklad, reverse('meto_hub_flow_api_receive', args=[back_line.id]), {'scanned': []})
        self.assertEqual(res.status_code, 200, res.content)
        self.assertIn('ta quti konteynersiz', res.json()['message'])
        flow = meto_flow.get_flow(self.batch)
        self.assertEqual((flow.stage, flow.branch), (PastalFlow.Stage.SKLAD, 'HQ'))
        new_codes = []
        for box, container in zip(self.boxes(), self.new_containers(len(self.boxes()))):
            meto_flow.link_container(f"CONTROL:{box.box_code}", container.code, self.sklad)
            new_codes.append(container.code)
        meto_flow.give_to_patok(self.batch, 3, new_codes, self.sklad)
        self.assertEqual(meto_flow.get_flow(self.batch).stage, PastalFlow.Stage.AT_PATOK)


class ReturnP1236MigrationAndTabletTest(MetoFlowBase):
    """P12-36 migratsiyasi (0067) va planshet qabul modalida allowPartial=true tekshiruvi."""

    def test_migration_returns_p12_36_to_bosh_sklad_then_relinks_and_dispatches(self):
        import importlib
        from django.apps import apps
        mod = importlib.import_module('production.migrations.0067_return_p12_36_to_bosh_sklad')

        batch = self.cut('P12-36')
        codes = self.ready(batch, kg='108.50')
        shipment = meto_flow.create_shipment([batch], codes, self.sklad)
        meto_flow.release_audited_containers(codes, self.sklad)
        back = meto_flow.return_line(shipment.lines.get(), self.uychi, '')
        back_line = back.lines.get()
        flow_before = meto_flow.get_flow(batch)
        sklad_at_before = flow_before.sklad_received_at
        boxes_before = list(Box.objects.filter(cutting_batch_item__batch=batch).values_list('box_code', flat=True))

        mod.return_p12_36_to_bosh_sklad(apps, None)

        batch.refresh_from_db()
        flow_after = meto_flow.get_flow(batch)
        back.refresh_from_db()
        back_line.refresh_from_db()
        self.assertEqual((flow_after.stage, flow_after.branch), (PastalFlow.Stage.SKLAD, 'HQ'))
        self.assertEqual(flow_after.sklad_received_at, sklad_at_before)
        self.assertEqual(batch.actual_weight_kg, Decimal('108.50'))
        self.assertEqual(back.status, Shipment.Status.CLOSED)
        self.assertEqual(back_line.status, ShipmentPastal.Status.ACCEPTED)
        self.assertEqual(
            list(Box.objects.filter(cutting_batch_item__batch=batch).values_list('box_code', flat=True)),
            boxes_before,
        )

        # Idempotent: qayta chaqirilsa ham SKLAD/HQ da qoladi va xato bermaydi
        mod.return_p12_36_to_bosh_sklad(apps, None)
        self.assertEqual((meto_flow.get_flow(batch).stage, meto_flow.get_flow(batch).branch), (PastalFlow.Stage.SKLAD, 'HQ'))

        # Endi Kosonda yangi konteyner biriktirib patokka berish mumkin
        new_codes = []
        for box, container in zip(self.boxes(batch), self.new_containers(len(self.boxes(batch)))):
            meto_flow.link_container(f"CONTROL:{box.box_code}", container.code, self.sklad)
            new_codes.append(container.code)
        meto_flow.give_to_patok(batch, 3, new_codes, self.sklad)
        self.assertEqual(meto_flow.get_flow(batch).stage, PastalFlow.Stage.AT_PATOK)

    def test_migration_skips_p12_36_if_ticket_already_scanned(self):
        import importlib
        from django.apps import apps
        mod = importlib.import_module('production.migrations.0067_return_p12_36_to_bosh_sklad')

        batch = self.cut('P12-36')
        codes = self.ready(batch, kg='55.00')
        meto_flow.give_to_patok(batch, 3, codes, self.sklad)
        first_box = self.boxes(batch)[0]
        Ticket.objects.filter(box=first_box).update(status=Ticket.Status.SCANNED)

        mod.return_p12_36_to_bosh_sklad(apps, None)

        flow = meto_flow.get_flow(batch)
        self.assertEqual(flow.stage, PastalFlow.Stage.AT_PATOK)

    def test_tablet_start_receive_check_allows_partial_for_hq_returns(self):
        self.client.force_login(self.sklad)
        res = self.client.get(reverse('meto_hub_tablet'))
        self.assertEqual(res.status_code, 200)
        html = res.content.decode()
        idx = html.index('function startReceiveCheck')
        snippet = html[idx:idx + 500]
        self.assertIn('allowPartial: true', snippet)


class ForceToBoshSkladTest(MetoFlowBase):
    """Superadmin: pastalni qayerda bo'lsa ham (yo'lda, Uychi skladi, tekshiruvda) Bosh skladga tushirish (2026-12-10)."""

    def setUp(self):
        super().setUp()
        self.codes = self.ready()
        self.url = reverse('meto_hub_flow_api_force_bosh_sklad')

    def assert_in_bosh_sklad(self):
        flow = meto_flow.get_flow(self.batch)
        self.assertEqual((flow.stage, flow.branch), (PastalFlow.Stage.SKLAD, 'HQ'))
        self.assertFalse(ShipmentPastal.objects.filter(batch=self.batch, status__in=['PENDING', 'IN_TRANSIT']).exists())

    def test_returned_without_containers_by_code_then_relink_and_give(self):
        shipment = meto_flow.create_shipment([self.batch], self.codes, self.sklad)
        meto_flow.release_audited_containers(self.codes, self.sklad)
        back = meto_flow.return_line(shipment.lines.get(), self.uychi, '')
        self.client.force_login(self.admin)
        self.assertContains(self.client.get(reverse('meto_hub_flow_sklad')), 'id="force-pastal-input"')
        res = self.post_json(self.admin, self.url, {'pastal': ' 11-1 ', 'note': 'qaytdi'})
        self.assertEqual(res.status_code, 200, res.content)
        self.assertIn('ta quti konteynersiz', res.json()['message'])
        self.assert_in_bosh_sklad()
        back.refresh_from_db()
        self.assertEqual(back.status, Shipment.Status.CLOSED)
        new = [c.code for c in self.new_containers(len(self.boxes()))]
        for box, code in zip(self.boxes(), new):
            meto_flow.link_container(f"CONTROL:{box.box_code}", code, self.sklad)
        meto_flow.give_to_patok(self.batch, 3, new, self.sklad)

    def test_in_transit_to_uychi_uychi_sklad_and_pending(self):
        shipment = meto_flow.create_shipment([self.batch], self.codes, self.sklad)
        self.assertEqual(self.post_json(self.admin, self.url, {'batch_id': self.batch.id}).status_code, 200)
        self.assert_in_bosh_sklad()
        self.assertEqual(set(Container.objects.filter(box__isnull=False).values_list('status', 'branch')),
                         {(Container.Status.FILLED, 'HQ')})
        shipment.refresh_from_db()
        self.assertEqual(shipment.status, Shipment.Status.CLOSED)
        # Uychi skladi
        shipment = meto_flow.create_shipment([self.batch], self.codes, self.sklad)
        meto_flow.receive_line(shipment.lines.get(), self.codes, self.uychi)
        self.assertEqual(self.post_json(self.admin, self.url, {'pastal': '11-1'}).status_code, 200)
        self.assert_in_bosh_sklad()
        # Planshet tekshiruvida (PENDING) — tekshiruvdan olib tashlanadi
        pending = meto_flow.request_verification([self.batch], self.sklad)
        self.assertEqual(self.post_json(self.admin, self.url, {'pastal': '11-1'}).status_code, 200)
        self.assertFalse(Shipment.objects.filter(id=pending.id).exists())
        self.assert_in_bosh_sklad()
        # Allaqachon Bosh skladda / patokda — rad
        self.assertEqual(self.post_json(self.admin, self.url, {'pastal': '11-1'}).status_code, 400)
        meto_flow.give_to_patok(self.batch, 3, self.codes, self.sklad)
        self.assertEqual(self.post_json(self.admin, self.url, {'pastal': '11-1'}).status_code, 400)

    def test_only_superadmin(self):
        meto_flow.create_shipment([self.batch], self.codes, self.sklad)
        for user in (self.sklad, self.uychi, self.meto):
            self.assertEqual(self.post_json(user, self.url, {'pastal': '11-1'}).status_code, 403)
        self.client.force_login(self.sklad)
        self.assertNotContains(self.client.get(reverse('meto_hub_flow_sklad')), 'id="force-pastal-input"')
        self.assertEqual(meto_flow.get_flow(self.batch).stage, PastalFlow.Stage.IN_TRANSIT)
        self.assertEqual(self.post_json(self.admin, self.url, {'pastal': 'YOQ-1'}).status_code, 400)


class BotDispatchedSyncTest(MetoFlowBase):
    """Bot (yoki eski Uychi ombori) patokka bergan pastal yangi oqimda skladda/yo'lda qolmasin (egasi 2026-12-10)."""

    def setUp(self):
        super().setUp()
        self.codes = self.ready()

    def bot_give(self, screen, status=CuttingBatch.DispatchStatus.ACCEPTED):
        CuttingBatch.objects.filter(id=self.batch.id).update(
            dispatch_status=status, assigned_screen=screen, assigned_branch='HQ' if screen < 14 else 'UYCHI',
            dispatched_at=timezone.now(), dispatched_by='Bot')
        self.batch.refresh_from_db()

    def test_koson_sklad_pastal_given_by_bot_moves_to_patok(self):
        box_codes = [b.box_code for b in self.boxes()]
        self.bot_give(5, CuttingBatch.DispatchStatus.DISPATCHED)
        self.client.force_login(self.sklad)
        page = self.client.get(reverse('meto_hub_flow_sklad'))
        self.assertEqual(page.status_code, 200)
        flow = meto_flow.get_flow(self.batch)
        self.assertEqual((flow.stage, flow.branch), (PastalFlow.Stage.AT_PATOK, 'HQ'))
        self.assertEqual(set(Container.objects.filter(box__isnull=False).values_list('status', 'branch')),
                         {(Container.Status.AT_PATOK, 'HQ')})
        self.assertTrue(ContainerEvent.objects.filter(note__contains='K5-patokka berilgan (sinxron)').exists())
        self.assertEqual([b.box_code for b in self.boxes()], box_codes)   # oltin qoida
        self.assertEqual(meto_flow.sync_bot_dispatched_flows(), 0)          # takrorlanmaydi
        # Master rad etsa — mavjud qoida skladga qaytaradi
        CuttingBatch.objects.filter(id=self.batch.id).update(
            dispatch_status=CuttingBatch.DispatchStatus.WAITING, assigned_screen=None)
        meto_flow.sync_rejected_flows()
        self.assertEqual(meto_flow.get_flow(self.batch).stage, PastalFlow.Stage.SKLAD)
        self.assertEqual(meto_flow.sync_bot_dispatched_flows(), 0)

    def test_in_transit_and_pending_lines_are_closed(self):
        shipment = meto_flow.create_shipment([self.batch], self.codes, self.sklad)
        self.bot_give(20)   # U7 — Uychi patokida tikilmoqda, yuk xati hali "yo'lda"
        self.assertEqual(meto_flow.sync_bot_dispatched_flows(), 1)
        flow = meto_flow.get_flow(self.batch)
        self.assertEqual((flow.stage, flow.branch), (PastalFlow.Stage.AT_PATOK, 'UYCHI'))
        shipment.refresh_from_db()
        self.assertEqual(shipment.status, Shipment.Status.CLOSED)
        self.assertEqual(shipment.lines.get().status, ShipmentPastal.Status.ACCEPTED)
        self.assertEqual(set(Container.objects.filter(box__isnull=False).values_list('status', 'branch')),
                         {(Container.Status.AT_PATOK, 'UYCHI')})
        # superadmin ham bot bergan pastalni Bosh skladga tushira olmaydi
        with self.assertRaises(FlowError):
            meto_flow.force_to_bosh_sklad(self.batch, self.admin)

        batch2 = self.cut('11-2', m=30, l=20)
        codes2 = self.ready(batch2)
        pending = meto_flow.request_verification([batch2], self.sklad)
        CuttingBatch.objects.filter(id=batch2.id).update(dispatch_status=CuttingBatch.DispatchStatus.ACCEPTED,
                                                         assigned_screen=3)
        self.client.force_login(self.uychi)
        self.client.get(reverse('meto_hub_flow_uychi'))   # Uychi sahifasi ham sinxronlaydi
        pending.refresh_from_db()
        self.assertEqual((pending.status, pending.lines.get().status), (Shipment.Status.CLOSED, ShipmentPastal.Status.RETURNED))
        self.assertEqual(meto_flow.get_flow(batch2).stage, PastalFlow.Stage.AT_PATOK)
        self.assertEqual(len(codes2), Container.objects.filter(status=Container.Status.AT_PATOK, branch='HQ').count())

    def test_empty_in_transit_shipment_is_closed(self):
        empty = Shipment.objects.create(number='YX-999999', source_branch='HQ', destination_branch='UYCHI',
                                        status=Shipment.Status.IN_TRANSIT)
        meto_flow.sync_bot_dispatched_flows()
        empty.refresh_from_db()
        self.assertEqual(empty.status, Shipment.Status.CLOSED)
        self.assertEqual(meto_flow.get_flow(self.batch).stage, PastalFlow.Stage.SKLAD)   # WAITING — tegilmaydi


class BotSyncUndoTest(MetoFlowBase):
    """undo_bot_sync: sinxronlangan pastallar, yuk xatlari va konteynerlar avvalgi holatiga aniq qaytadi."""

    def test_undo_restores_everything_and_is_not_resynced(self):
        from django.core.management import call_command
        b_transit = self.batch
        codes1 = self.ready(b_transit)
        transit = meto_flow.create_shipment([b_transit], codes1, self.sklad)
        b_uychi = self.cut('11-2', m=30, l=20)
        codes2 = self.ready(b_uychi)
        uychi_ship = meto_flow.create_shipment([b_uychi], codes2, self.sklad)
        meto_flow.receive_line(uychi_ship.lines.get(), codes2, self.uychi)
        b_pending = self.cut('11-3', m=10, l=10)
        self.ready(b_pending)
        pending = meto_flow.request_verification([b_pending], self.sklad)
        b_plain = self.cut('11-4', m=10, l=0)   # konteynersiz, yuk xatisiz (Bosh sklad)
        self.to_sklad(b_plain, meto=(10, 0), tasnif=(10, 0))
        empty = Shipment.objects.create(number='YX-999999', source_branch='HQ', destination_branch='UYCHI',
                                        status=Shipment.Status.IN_TRANSIT)
        before_containers = dict(Container.objects.values_list('id', 'status'))
        before_branches = dict(Container.objects.values_list('id', 'branch'))
        before_flows = {b.id: (meto_flow.get_flow(b).stage, meto_flow.get_flow(b).branch)
                        for b in (b_transit, b_uychi, b_pending, b_plain)}
        for batch, screen in ((b_transit, 20), (b_uychi, 21), (b_pending, 3), (b_plain, 4)):
            CuttingBatch.objects.filter(id=batch.id).update(dispatch_status=CuttingBatch.DispatchStatus.ACCEPTED,
                                                            assigned_screen=screen)

        self.assertEqual(meto_flow.sync_bot_dispatched_flows(), 4)
        self.assertTrue(all(meto_flow.get_flow(b).stage == PastalFlow.Stage.AT_PATOK
                            for b in (b_transit, b_uychi, b_pending, b_plain)))

        call_command('undo_bot_sync', '--yes', stdout=io.StringIO())
        for batch_id, place in before_flows.items():
            flow = PastalFlow.objects.get(batch_id=batch_id)
            self.assertEqual((flow.stage, flow.branch), place, batch_id)
            self.assertEqual(flow.bot_sync_prev, meto_flow.SYNC_UNDONE)
        self.assertEqual(dict(Container.objects.values_list('id', 'status')), before_containers)
        self.assertEqual(dict(Container.objects.values_list('id', 'branch')), before_branches)
        for shipment, status in ((transit, Shipment.Status.IN_TRANSIT), (pending, Shipment.Status.PENDING),
                                 (empty, Shipment.Status.IN_TRANSIT)):
            shipment.refresh_from_db()
            self.assertEqual(shipment.status, status)
        self.assertEqual(transit.lines.get().status, ShipmentPastal.Status.IN_TRANSIT)
        self.assertEqual(pending.lines.get().status, ShipmentPastal.Status.PENDING)
        self.assertEqual((empty.notes, transit.lines.get().note), ('', ''))
        # qayta sinxronlanmaydi
        self.assertEqual(meto_flow.sync_bot_dispatched_flows(), 0)
        self.assertEqual(meto_flow.get_flow(b_plain).stage, PastalFlow.Stage.SKLAD)
