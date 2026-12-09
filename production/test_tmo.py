"""
Tayyor Mato Ombori (TMO) testlari:
- TMO roli cheklovlari va login yo'naltirishlari;
- Zakazlar bo'yicha 2 yo'nalishda kirim (Asosiy zakaz -> manager closure %, Namuna -> alohida balans);
- Bitta partiyada Asosiy mato + alohida Aksesuarlar (qisman to'ldirish bilan);
- Majburiy 2 gramaj + 3 en o'lchovi (o'lchovsiz kesimga berilmaydi, sotuv/namunaga mumkin);
- Kesimga chiqim ("Orada" -> Kesimchi qabul/rad) va ortib qaytish (o'sha partiyaga);
- Maxsus amal: Ostatkaga o'tkazish + Ostatka qo'lda kirimi;
- Barcha TMO va Kesim TMO sahifalari 200 OK.
"""
from decimal import Decimal

from django.test import TestCase
from django.urls import reverse

from accounts.models import User
from production.manager_new_fabrics import build_order_fabric_batches
from production.models import (
    Article,
    Order,
    OrderFabricReceipt,
    OrderItem,
    OrderItemFabric,
    TmoLot,
    TmoLotLine,
    TmoMovement,
)


class TmoModuleTests(TestCase):
    def setUp(self):
        self.tmo = User.objects.create_user(username='tmo_worker', password='x', role=User.Role.TMO)
        self.cutter = User.objects.create_user(username='tmo_cutter', password='x', role=User.Role.CUTTER)
        self.manager = User.objects.create_user(username='tmo_mgr', password='x', role=User.Role.MANAGER)
        self.admin = User.objects.create_superuser(username='tmo_sa', password='x', role=User.Role.SUPER_ADMIN)

        self.order = Order.objects.create(
            order_number='TMO-ORD-01',
            client_name='Toshkent Tekstil',
            total_quantity=1000,
            is_new_flow=True,
            manager=self.manager,
            status=Order.Status.IN_PROGRESS,
        )
        self.article = Article.objects.create(code='M1 · TMO-ORD-01', name='Futbolka')
        self.item = OrderItem.objects.create(
            order=self.order, article=self.article, article_code='M1', quantity=1000, prosjyot=1000,
        )
        # Suprem 180gr (400 kg) + Beka 180gr bir xil (15 kg) -> bitta partiya 415 kg; Ribana 240gr alohida (30 kg)
        OrderItemFabric.objects.create(
            order_item=self.item, fabric_type=OrderItemFabric.FabricType.MAIN,
            name='Suprem', composition='100% paxta', width_cm=185, density_gsm=180,
            color='Qora', factory_color_code='C-01', kg_per_piece=Decimal('0.4000'),
            prosjyot_percent=Decimal('85.00'), raw_percent=Decimal('10'),
        )
        OrderItemFabric.objects.create(
            order_item=self.item, fabric_type=OrderItemFabric.FabricType.ACCESSORY,
            name='Beka', composition='100% paxta', width_cm=185, density_gsm=180,
            color='Qora', factory_color_code='C-01', kg_per_piece=Decimal('0.0150'),
            prosjyot_percent=Decimal('85.00'), raw_percent=Decimal('10'),
        )
        OrderItemFabric.objects.create(
            order_item=self.item, fabric_type=OrderItemFabric.FabricType.ACCESSORY,
            name='Ribana', composition='95% paxta 5% laykra', width_cm=120, density_gsm=240,
            color='Qora', factory_color_code='C-01', kg_per_piece=Decimal('0.0300'),
            prosjyot_percent=Decimal('85.00'), raw_percent=Decimal('10'),
        )
        plan = build_order_fabric_batches(self.order)
        self.main_batch = plan['batches'][0]     # 415 kg
        self.ribana_batch = plan['batches'][1]   # 30 kg

    def _receive_order(self, **overrides):
        payload = {
            'lot_code': 'B-101',
            'balance_type': TmoLot.BalanceType.MAIN_ORDER,
            'source': TmoLot.Source.DYE_HOUSE,
            'supplier_name': 'Fargona Boyoq',
            'received_date': '2026-12-09',
            'note': '1-partiya',
            'line_idx': ['1', '2'],
            'line-1-batch_key': self.main_batch['key'],
            'line-1-fabric_type': OrderItemFabric.FabricType.MAIN,
            'line-1-fabric_name': self.main_batch['names'],
            'line-1-color': 'Qora',
            'line-1-factory_color_code': 'C-01',
            'line-1-composition': '100% paxta',
            'line-1-planned_width_cm': '185',
            'line-1-planned_gsm': '180',
            'line-1-received_kg': '420',
            'line-1-received_rolls': '18',
            'line-2-batch_key': self.ribana_batch['key'],
            'line-2-fabric_type': OrderItemFabric.FabricType.ACCESSORY,
            'line-2-fabric_name': 'Ribana',
            'line-2-color': 'Qora',
            'line-2-factory_color_code': 'C-01',
            'line-2-composition': '95% paxta 5% laykra',
            'line-2-planned_width_cm': '120',
            'line-2-planned_gsm': '240',
            'line-2-received_kg': '',          # Aksesuar bu barkasda kelmadi -> bo'sh qoldirish mumkin
            'line-2-received_rolls': '',
        }
        payload.update(overrides)
        return self.client.post(reverse('tmo:receive_order_lot', args=[self.order.id]), payload)

    def test_role_confinement_and_login_redirects(self):
        # TMO roli faqat /tmo/ ga kiradi; /managers-new/ va /cutting/ ga yo'l yopiq
        self.client.force_login(self.tmo)
        self.assertEqual(self.client.get(reverse('tmo:dashboard')).status_code, 200)
        res_mgr = self.client.get(reverse('managers_new:order_list'))
        self.assertRedirects(res_mgr, reverse('tmo:dashboard'), fetch_redirect_response=False)
        res_api = self.client.get('/api/something/')
        self.assertEqual(res_api.status_code, 403)

        # Menejer va Kesimchi /tmo/ ga kira olmaydi
        self.client.force_login(self.manager)
        self.assertEqual(self.client.get(reverse('tmo:dashboard')).status_code, 302)
        self.client.force_login(self.cutter)
        self.assertEqual(self.client.get(reverse('tmo:dashboard')).status_code, 302)

    def test_order_lot_partial_lines_syncs_manager_and_separates_sample(self):
        self.client.force_login(self.tmo)
        res = self._receive_order()
        self.assertEqual(res.status_code, 302)

        # Faqat Asosiy mato qatori yaratildi (Ribana bo'sh edi -> tashlab ketildi)
        lot = TmoLot.objects.get(lot_code='B-101')
        self.assertEqual(lot.lines.count(), 1)
        line = lot.lines.first()
        self.assertEqual((line.current_kg, line.current_rolls, line.is_measured), (Decimal('420.00'), 18, False))

        # OrderFabricReceipt avtomatik yaratilgan va menejerda foiz ko'rinadi
        self.assertEqual(OrderFabricReceipt.objects.filter(order=self.order).count(), 1)
        plan = build_order_fabric_batches(self.order)
        self.assertEqual(plan['batches'][0]['closure_pct'], Decimal('101.2'))

        # Namuna balansiga tushgan barkas asosiy zakaz foiziga ta'sir qilmaydi
        self._receive_order(
            lot_code='B-NAM-1',
            balance_type=TmoLot.BalanceType.SAMPLE,
            **{'line-1-received_kg': '12', 'line-1-received_rolls': '1', 'line-2-received_kg': '2', 'line-2-received_rolls': '1'},
        )
        self.assertEqual(OrderFabricReceipt.objects.filter(order=self.order).count(), 1)
        self.assertEqual(TmoLot.objects.get(lot_code='B-NAM-1').lines.count(), 2)

    def test_measurement_gate_cutting_handshake_and_same_lot_return(self):
        self.client.force_login(self.tmo)
        self._receive_order()
        line = TmoLotLine.objects.get(lot__lot_code='B-101')

        # 1. En va gramaj kiritilmaguncha Kesimga berib bo'lmaydi
        self.client.post(reverse('tmo:dispatch_cutting', args=[line.id]), {'kg': '100', 'rolls': '4'})
        self.assertFalse(TmoMovement.objects.filter(line=line, kind=TmoMovement.Kind.TO_CUTTING).exists())

        # Lekin Sotishga / Namunaga o'lchovsiz ham berish mumkin (1-savol javobi)
        self.client.post(reverse('tmo:issue_line', args=[line.id]), {
            'kind': TmoMovement.Kind.TO_SALE, 'kg': '20', 'rolls': '1', 'counterparty': 'Xaridor A',
        })
        line.refresh_from_db()
        self.assertEqual((line.current_kg, line.current_rolls), (Decimal('400.00'), 17))

        # 2. 2 ta gramaj va 3 ta en kiritish -> Tayyor
        self.client.post(reverse('tmo:measure_line', args=[line.id]), {
            'gsm_sample_1': '180', 'gsm_sample_2': '182',
            'width_sample_1': '185', 'width_sample_2': '184', 'width_sample_3': '185',
        })
        line.refresh_from_db()
        self.assertTrue(line.is_measured)
        self.assertEqual(line.avg_gsm, Decimal('181.0'))
        self.assertEqual(line.avg_width_cm, Decimal('184.7'))

        # 3. Kesimga berish -> Orada (PENDING); Kesimchi rad etsa qoldiq yana TMO ga qaytadi
        self.client.post(reverse('tmo:dispatch_cutting', args=[line.id]), {'kg': '100', 'rolls': '4', 'note': '1-kroy'})
        line.refresh_from_db()
        self.assertEqual((line.current_kg, line.current_rolls), (Decimal('300.00'), 13))
        mv_rej = TmoMovement.objects.filter(line=line, kind=TmoMovement.Kind.TO_CUTTING).first()
        self.assertEqual(mv_rej.status, TmoMovement.Status.PENDING)

        self.client.force_login(self.cutter)
        self.assertEqual(self.client.get(reverse('cutting_tmo_incoming')).status_code, 200)
        self.client.post(reverse('cutting_tmo_reject', args=[mv_rej.id]), {'reason': 'Rang farqli'})
        mv_rej.refresh_from_db()
        line.refresh_from_db()
        self.assertEqual(mv_rej.status, TmoMovement.Status.REJECTED)
        self.assertEqual((line.current_kg, line.current_rolls), (Decimal('400.00'), 17))

        # 4. Qayta kesimga berish -> Kesimchi qabul qiladi -> Ortib qolgan 15 kg ni qaytaradi -> TMO tasdiqlaydi
        self.client.force_login(self.tmo)
        self.client.post(reverse('tmo:dispatch_cutting', args=[line.id]), {'kg': '150', 'rolls': '6'})
        mv_acc = TmoMovement.objects.filter(line=line, kind=TmoMovement.Kind.TO_CUTTING, status=TmoMovement.Status.PENDING).first()

        self.client.force_login(self.cutter)
        self.client.post(reverse('cutting_tmo_accept', args=[mv_acc.id]))
        # Kesimda 150 kg dan ortiq qaytarib bo'lmaydi
        self.client.post(reverse('cutting_tmo_return'), {'line_id': line.id, 'kg': '200', 'rolls': '0'})
        self.assertFalse(TmoMovement.objects.filter(line=line, kind=TmoMovement.Kind.RETURN_FROM_CUTTING).exists())

        # Haqiqiy ortib qolgan 15 kg qaytadi (OSTATKAGA EMAS, o'sha B-101 partiyasiga!)
        self.client.post(reverse('cutting_tmo_return'), {'line_id': line.id, 'kg': '15', 'rolls': '1', 'note': 'Ortib qoldi'})
        mv_ret = TmoMovement.objects.get(line=line, kind=TmoMovement.Kind.RETURN_FROM_CUTTING)
        self.assertEqual(mv_ret.status, TmoMovement.Status.PENDING)

        self.client.force_login(self.tmo)
        self.client.post(reverse('tmo:accept_return', args=[mv_ret.id]))
        line.refresh_from_db()
        self.assertEqual((line.current_kg, line.current_rolls), (Decimal('265.00'), 12))
        self.assertFalse(TmoLot.objects.filter(balance_type=TmoLot.BalanceType.LEFTOVER).exists())

    def test_explicit_transfer_to_leftover_and_manual_leftover_and_pages_render(self):
        self.client.force_login(self.tmo)
        self._receive_order()
        line = TmoLotLine.objects.get(lot__lot_code='B-101')
        self.client.post(reverse('tmo:measure_line', args=[line.id]), {
            'gsm_sample_1': '180', 'gsm_sample_2': '180',
            'width_sample_1': '185', 'width_sample_2': '185', 'width_sample_3': '185',
        })

        # Maxsus amal: 50 kg (2 rulon) ni Ostatka balansiga o'tkazish
        self.client.post(reverse('tmo:to_leftover', args=[line.id]), {'kg': '50', 'rolls': '2', 'note': 'Zakaz tugadi'})
        line.refresh_from_db()
        self.assertEqual((line.current_kg, line.current_rolls), (Decimal('370.00'), 16))
        ost_line = TmoLotLine.objects.get(lot__balance_type=TmoLot.BalanceType.LEFTOVER)
        self.assertEqual((ost_line.current_kg, ost_line.current_rolls, ost_line.is_measured), (Decimal('50.00'), 2, True))

        # Ostatkaga qo'lda boshlang'ich qoldiq kiritish
        self.client.post(reverse('tmo:receive_leftover'), {
            'lot_code': 'OST-INIT-1', 'source': TmoLot.Source.INITIAL_STOCK,
            'line_idx': ['0'], 'line-0-fabric_type': 'MAIN', 'line-0-fabric_name': 'Futer 2-ip',
            'line-0-received_kg': '95.5', 'line-0-received_rolls': '5',
        })
        self.assertTrue(TmoLotLine.objects.filter(lot__lot_code='OST-INIT-1', current_kg=Decimal('95.50')).exists())

        # Barcha TMO sahifalari xatosiz ochiladi
        for url in (
            reverse('tmo:dashboard'),
            reverse('tmo:order_detail', args=[self.order.id]),
            reverse('tmo:lots_list'),
            reverse('tmo:dispatches'),
            reverse('tmo:leftovers'),
            reverse('tmo:samples'),
        ):
            self.assertEqual(self.client.get(url).status_code, 200, url)
