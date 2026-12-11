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
    TmoBalance,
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
            reverse('tmo:receive'),
            reverse('tmo:order_detail', args=[self.order.id]),
            reverse('tmo:lots_list'),
            reverse('tmo:dispatches'),
            reverse('tmo:other_balances'),
            reverse('tmo:leftovers'),
            reverse('tmo:samples'),
        ):
            self.assertEqual(self.client.get(url).status_code, 200, url)

    def test_other_balances_create_receive_and_zero_only_delete(self):
        self.client.force_login(self.tmo)

        # Standart Ostatka va Namuna balanslari bor va 0 kg da ham o'chirilmaydi
        res_list = self.client.get(reverse('tmo:other_balances'))
        self.assertEqual(res_list.status_code, 200)
        leftover_bal = TmoBalance.objects.get(code='LEFTOVER')
        sample_bal = TmoBalance.objects.get(code='SAMPLE')
        self.client.post(reverse('tmo:delete_balance', args=[leftover_bal.id]))
        self.client.post(reverse('tmo:delete_balance', args=[sample_bal.id]))
        self.assertTrue(TmoBalance.objects.filter(id=leftover_bal.id, is_active=True).exists())
        self.assertTrue(TmoBalance.objects.filter(id=sample_bal.id, is_active=True).exists())

        # Bo'sh erkin balans yaratish va darhol o'chirish -> butunlay o'chadi (hard delete)
        self.client.post(reverse('tmo:create_balance'), {'name': 'Vaqtinchalik', 'color_theme': 'teal'})
        tmp_bal = TmoBalance.objects.get(name='Vaqtinchalik')
        self.client.post(reverse('tmo:delete_balance', args=[tmp_bal.id]))
        self.assertFalse(TmoBalance.objects.filter(id=tmp_bal.id).exists())

        # Erkin balans yaratish va dublikat nom rad etilishi
        self.client.post(reverse('tmo:create_balance'), {
            'name': 'Brak matolar', 'description': 'Nuqsonli partiyalar', 'color_theme': 'rose',
        })
        brak_bal = TmoBalance.objects.get(name='Brak matolar', is_active=True)
        self.client.post(reverse('tmo:create_balance'), {'name': 'brak matolar', 'color_theme': 'indigo'})
        self.assertEqual(TmoBalance.objects.filter(is_active=True, name__iexact='Brak matolar').count(), 1)

        # Unga 50 kg (2 rulon) kirim qilish
        self.client.post(reverse('tmo:receive_balance_lot', args=[brak_bal.id]), {
            'balance_id': brak_bal.id,
            'lot_code': 'BRK-01',
            'supplier_name': 'Ombor',
            'source': TmoLot.Source.INITIAL_STOCK,
            'line_idx': ['0'],
            'line-0-fabric_type': 'MAIN',
            'line-0-fabric_name': 'Suprem 180gr',
            'line-0-received_kg': '50',
            'line-0-received_rolls': '2',
        })
        brak_line = TmoLotLine.objects.get(lot__lot_code='BRK-01')
        self.assertEqual(brak_line.lot.custom_balance_id, brak_bal.id)

        # Qoldiq > 0 bo'lganda o'chirib bo'lmaydi
        self.client.post(reverse('tmo:delete_balance', args=[brak_bal.id]))
        brak_bal.refresh_from_db()
        self.assertTrue(brak_bal.is_active)

        # O'lchab kesimga yuborilganda (current_kg=0, lekin PENDING) ham o'chirib bo'lmaydi
        self.client.post(reverse('tmo:measure_line', args=[brak_line.id]), {
            'gsm_sample_1': '180', 'gsm_sample_2': '180',
            'width_sample_1': '185', 'width_sample_2': '185', 'width_sample_3': '185',
        })
        self.client.post(reverse('tmo:dispatch_cutting', args=[brak_line.id]), {'kg': '50', 'rolls': '2'})
        brak_line.refresh_from_db()
        self.assertEqual(brak_line.current_kg, Decimal('0.00'))
        self.client.post(reverse('tmo:delete_balance', args=[brak_bal.id]))
        brak_bal.refresh_from_db()
        self.assertTrue(brak_bal.is_active)

        # Kesimchi rad etadi -> 50 kg qaytadi -> Sotishga to'liq chiqim qilinadi (0 kg) -> Endi o'chirish mumkin!
        mv_pending = TmoMovement.objects.get(line=brak_line, status=TmoMovement.Status.PENDING)
        self.client.force_login(self.cutter)
        self.client.post(reverse('cutting_tmo_reject', args=[mv_pending.id]), {'reason': 'Bekor'})
        self.client.force_login(self.tmo)
        self.client.post(reverse('tmo:issue_line', args=[brak_line.id]), {
            'kind': TmoMovement.Kind.TO_SALE, 'kg': '50', 'rolls': '2', 'counterparty': 'Xaridor B',
        })
        self.client.post(reverse('tmo:delete_balance', args=[brak_bal.id]))
        brak_bal.refresh_from_db()
        self.assertFalse(brak_bal.is_active)
        self.assertIsNotNone(brak_bal.deleted_at)
        self.assertTrue(TmoLot.objects.filter(lot_code='BRK-01').exists())

        # O'chirilgandan keyin o'sha nom bilan qayta balans yaratish mumkin
        self.client.post(reverse('tmo:create_balance'), {'name': 'Brak matolar', 'color_theme': 'indigo'})
        self.assertEqual(TmoBalance.objects.filter(is_active=True, name='Brak matolar').count(), 1)

    def test_receive_hub_manual_and_dyehouse_placeholder_and_custom_transfer(self):
        self.client.force_login(self.tmo)

        # /tmo/receive/ oddiy va Bo'yoqxona "Hali ishlanmoqda" tabi
        self.assertEqual(self.client.get(reverse('tmo:receive')).status_code, 200)
        res_dye = self.client.get(f"{reverse('tmo:receive')}?tab=dyehouse")
        self.assertEqual(res_dye.status_code, 200)
        self.assertContains(res_dye, 'Hali ishlanmoqda')
        self.assertEqual(
            self.client.get(f"{reverse('tmo:receive')}?tab=manual&mode=order&order={self.order.id}").status_code,
            200,
        )

        # Yangi erkin balans yaratish
        self.client.post(reverse('tmo:create_balance'), {'name': 'Zaxira ombor', 'color_theme': 'emerald'})
        zaxira = TmoBalance.objects.get(name='Zaxira ombor', is_active=True)

        # 1) Qo'lda qabul (mode=order) -> Asosiy zakaz
        res_main = self.client.post(reverse('tmo:receive_manual'), {
            'mode': 'order',
            'order_id': self.order.id,
            'lot_code': 'HUB-M1',
            'balance_type': TmoLot.BalanceType.MAIN_ORDER,
            'source': TmoLot.Source.DYE_HOUSE,
            'line_idx': ['1'],
            'line-1-batch_key': self.main_batch['key'],
            'line-1-fabric_type': OrderItemFabric.FabricType.MAIN,
            'line-1-fabric_name': self.main_batch['names'],
            'line-1-received_kg': '100',
            'line-1-received_rolls': '5',
        })
        self.assertEqual(res_main.status_code, 302)
        self.assertEqual(OrderFabricReceipt.objects.filter(order=self.order).count(), 1)

        # 2) Qo'lda qabul (mode=order) -> erkin balans (Zaxira ombor) — manager foizini buzmaydi
        self.client.post(reverse('tmo:receive_manual'), {
            'mode': 'order',
            'order_id': self.order.id,
            'lot_code': 'HUB-Z1',
            'balance_type': f'BAL:{zaxira.id}',
            'source': TmoLot.Source.PURCHASE,
            'line_idx': ['1'],
            'line-1-batch_key': self.main_batch['key'],
            'line-1-fabric_type': OrderItemFabric.FabricType.MAIN,
            'line-1-fabric_name': 'Ribana Zaxira',
            'line-1-received_kg': '25',
            'line-1-received_rolls': '1',
        })
        self.assertEqual(OrderFabricReceipt.objects.filter(order=self.order).count(), 1)
        self.assertEqual(TmoLot.objects.get(lot_code='HUB-Z1').balance_label, 'Zaxira ombor')

        # 3) Qo'lda qabul (mode=other) -> Zaxira ombor
        self.client.post(reverse('tmo:receive_manual'), {
            'mode': 'other',
            'balance_id': zaxira.id,
            'lot_code': 'HUB-O1',
            'source': TmoLot.Source.INITIAL_STOCK,
            'line_idx': ['0'],
            'line-0-fabric_type': OrderItemFabric.FabricType.ACCESSORY,
            'line-0-fabric_name': 'Beka qoldiq',
            'line-0-received_kg': '15',
            'line-0-received_rolls': '1',
        })
        self.assertTrue(TmoLotLine.objects.filter(lot__lot_code='HUB-O1', lot__custom_balance=zaxira).exists())

        # 4) Asosiy zakazdan erkin balansga maxsus o'tkazish
        main_line = TmoLotLine.objects.get(lot__lot_code='HUB-M1')
        self.client.post(reverse('tmo:to_leftover', args=[main_line.id]), {
            'target_balance_id': zaxira.id,
            'kg': '20',
            'rolls': '1',
            'note': 'Zaxiraga ajratildi',
        })
        main_line.refresh_from_db()
        self.assertEqual((main_line.current_kg, main_line.current_rolls), (Decimal('80.00'), 4))
        transferred = TmoLotLine.objects.get(lot__custom_balance=zaxira, lot__source=TmoLot.Source.ORDER_TRANSFER)
        self.assertEqual(transferred.current_kg, Decimal('20.00'))

        # Filterlangan sahifalar 200 OK
        self.assertEqual(self.client.get(f"{reverse('tmo:other_balances')}?balans={zaxira.id}").status_code, 200)
        self.assertEqual(self.client.get(f"{reverse('tmo:lots_list')}?balans=BAL:{zaxira.id}").status_code, 200)


class TmoBalanceSimpleReceiveTest(TestCase):
    """Egasi 2026-12-09: balans ichida qabul — ostatkada tarkib va partiya raqami muhim emas,
    faqat qayerdan kelgani va kg shart."""

    def setUp(self):
        self.tmo = User.objects.create_user(username='tmo_simple', password='x', role=User.Role.TMO)
        self.client.force_login(self.tmo)
        self.client.post(reverse('tmo:create_balance'), {'name': 'Kesim ostatkasi', 'color_theme': 'teal'})
        self.balance = TmoBalance.objects.get(name='Kesim ostatkasi')
        self.url = reverse('tmo:receive_balance_lot', args=[self.balance.id])

    def post(self, **extra):
        data = {'balance_id': self.balance.id, 'source': TmoLot.Source.DEPARTMENT_RETURN, 'line_idx': ['0'],
                'line-0-fabric_type': 'MAIN', 'line-0-received_kg': '12.5', 'received_date': '2026-12-09'}
        data.update(extra)
        return self.client.post(self.url, data)

    def test_only_origin_and_kg_are_needed(self):
        res = self.post(supplier_name='Kesim bo\'limi')
        self.assertRedirects(res, f"{reverse('tmo:other_balances')}?balans={self.balance.id}",
                             fetch_redirect_response=False)
        line = TmoLotLine.objects.get(lot__custom_balance=self.balance)
        self.assertEqual((line.received_kg, line.current_kg), (Decimal('12.50'), Decimal('12.50')))
        self.assertEqual(line.fabric_name, 'Kesim ostatkasi')   # nom bo'sh — balans nomi
        self.assertEqual(line.composition, '')
        self.assertEqual(line.lot.supplier_name, "Kesim bo'limi")
        self.assertEqual(line.lot.lot_code, 'KESIM-261209-1')   # partiya avtomatik
        self.post(supplier_name='K3 patok')
        self.assertEqual(sorted(TmoLot.objects.filter(custom_balance=self.balance).values_list('lot_code', flat=True)),
                         ['KESIM-261209-1', 'KESIM-261209-2'])

    def test_origin_is_required_and_typed_values_are_kept(self):
        self.post(supplier_name='  ')
        self.assertFalse(TmoLot.objects.filter(custom_balance=self.balance).exists())
        self.post(supplier_name='Ombor', lot_code='P-77', **{'line-0-fabric_name': 'Ribana', 'line-0-color': 'Qora'})
        line = TmoLotLine.objects.get(lot__custom_balance=self.balance)
        self.assertEqual((line.lot.lot_code, line.fabric_name, line.color), ('P-77', 'Ribana', 'Qora'))

    def test_balance_page_shows_the_simple_form(self):
        page = self.client.get(reverse('tmo:other_balances'), {'balans': self.balance.id})
        self.assertContains(page, "«Kesim ostatkasi» balansiga qabul")
        self.assertContains(page, 'Qayerdan keldi *')
        self.assertNotContains(page, 'line-0-composition')


class TmoSourceReportTest(TestCase):
    """Oylik "Qayerdan qancha" hisoboti (egasi C20, 2026-12-11)."""
    setUp = TmoModuleTests.setUp
    _receive_order = TmoModuleTests._receive_order

    def _internal_lot(self, code, source, kg, date):
        lot = TmoLot.objects.create(lot_code=code, stream=TmoLot.Stream.LEFTOVER,
                                    balance_type=TmoLot.BalanceType.LEFTOVER, source=source, received_date=date)
        TmoLotLine.objects.create(lot=lot, fabric_name='Suprem', received_kg=Decimal(kg), current_kg=Decimal(kg))

    def test_month_report_by_source_supplier_and_order(self):
        import datetime
        from production.tmo_report import build_source_report

        self.client.force_login(self.tmo)
        self._receive_order()                                            # Bo'yoqxona: 420 kg (09.12)
        self._receive_order(**{                                          # Sotib olingan: 100 + 20 kg (10.12)
            'lot_code': 'B-102', 'source': TmoLot.Source.PURCHASE, 'supplier_name': 'Ali Tekstil',
            'received_date': '2026-12-10', 'line-1-received_kg': '100', 'line-1-received_rolls': '4',
            'line-2-received_kg': '20', 'line-2-received_rolls': '2',
        })
        self._receive_order(**{                                          # o'sha yetkazib beruvchi, boshqacha yozilgan
            'lot_code': 'B-103', 'source': TmoLot.Source.PURCHASE, 'supplier_name': '  ali   tekstil ',
            'received_date': '2026-12-11', 'line-1-received_kg': '30', 'line-1-received_rolls': '1',
        })
        self._receive_order(**{'lot_code': 'B-NOV', 'received_date': '2026-11-20', 'line-1-received_kg': '999'})
        self._internal_lot('OST-1', TmoLot.Source.INITIAL_STOCK, '50', datetime.date(2026, 12, 5))

        r = build_source_report(datetime.date(2026, 12, 1))
        t = r['totals']
        self.assertEqual((t['external_kg'], t['dye_kg'], t['purchase_kg'], t['internal_kg']),
                         (Decimal('570'), Decimal('420'), Decimal('150'), Decimal('50')))
        self.assertEqual((t['dye_pct'], t['purchase_pct']), (Decimal('73.7'), Decimal('26.3')))
        self.assertEqual((t['external_lots'], t['external_rolls']), (3, 25))
        self.assertEqual(t['external_acc_kg'], Decimal('20'))

        rows = [(g['label'], g['total_kg'], g['lots_count']) for g in r['external_rows']]
        self.assertEqual(rows, [('Fargona Boyoq', Decimal('420'), 1), ('Ali Tekstil', Decimal('150'), 2)])
        self.assertEqual([g['source'] for g in r['internal_rows']], [TmoLot.Source.INITIAL_STOCK])

        [o] = r['order_rows']
        self.assertEqual((o['order'].id, o['dye_kg'], o['purchase_kg'], o['month_kg']),
                         (self.order.id, Decimal('420'), Decimal('150'), Decimal('570')))
        self.assertEqual(o['closure']['received_kg'], Decimal('1569'))   # butun zakaz bo'yicha (noyabr ham)

        page = self.client.get(reverse('tmo:source_report'), {'oy': '2026-12'})
        self.assertEqual(page.status_code, 200)
        self.assertContains(page, 'Ali Tekstil')
        self.assertContains(page, '73.7%')
        self.assertContains(page, 'Dekabr 2026')

        xlsx = self.client.get(reverse('tmo:source_report'), {'oy': '2026-12', 'format': 'xlsx'})
        self.assertEqual(xlsx['Content-Type'],
                         'application/vnd.openxmlformats-officedocument.spreadsheetml.sheet')
        from io import BytesIO
        from openpyxl import load_workbook
        wb = load_workbook(BytesIO(xlsx.content))
        self.assertEqual(wb.sheetnames, ['Qayerdan qancha', 'Zakazlar'])
        self.assertEqual(wb['Qayerdan qancha']['A5'].value, 'Fargona Boyoq')

    def test_empty_month_and_bad_param_and_access(self):
        self.client.force_login(self.tmo)
        page = self.client.get(reverse('tmo:source_report'), {'oy': 'xato'})
        self.assertEqual(page.status_code, 200)
        self.assertContains(page, "tashqaridan mato qabul qilinmagan")
        self.client.force_login(self.manager)
        self.assertEqual(self.client.get(reverse('tmo:source_report')).status_code, 302)


class TmoArticleReceiveModalTest(TestCase):
    """Artikul bo'yicha TMO qabuli va headerdagi sariq bloklovchi modal testlari."""
    setUp = TmoModuleTests.setUp
    _receive_order = TmoModuleTests._receive_order

    def test_header_yellow_button_locked_modal_and_article_grouped_api(self):
        # 1-zakaz ichiga xuddi shunday matoli 2-artikul (M2) qo'shamiz
        art2 = Article.objects.create(code='M2 · TMO-ORD-01', name='Shortik')
        item2 = OrderItem.objects.create(
            order=self.order, article=art2, article_code='M2', quantity=500, prosjyot=500,
        )
        OrderItemFabric.objects.create(
            order_item=item2, fabric_type=OrderItemFabric.FabricType.MAIN,
            name='Suprem', composition='100% paxta', width_cm=185, density_gsm=180,
            color='Qora', factory_color_code='C-01', kg_per_piece=Decimal('0.3000'),
            prosjyot_percent=Decimal('85.00'), raw_percent=Decimal('10'),
        )

        self.client.force_login(self.tmo)

        # Barcha TMO sahifalarida o'ng headerda sariq tugma va bloklovchi modal mavjud
        for url in (
            reverse('tmo:dashboard'),
            reverse('tmo:lots_list'),
            reverse('tmo:other_balances'),
            reverse('tmo:order_detail', args=[self.order.id]),
        ):
            res = self.client.get(url)
            self.assertEqual(res.status_code, 200, url)
            self.assertContains(res, 'id="tmo-header-receive-btn"')
            self.assertContains(res, 'bg-yellow-400')
            self.assertContains(res, 'id="tmo-receive-modal"')
            self.assertContains(res, 'Bekor qilish')
            self.assertContains(res, 'Saqlash')

        # API M1 va M2 artikullarini alohida-alohida guruhlab qaytaradi (zakaz ichida qo'shib yubormaydi)
        api_res = self.client.get(reverse('tmo:receive_context_api'), {'order_id': self.order.id})
        self.assertEqual(api_res.status_code, 200)
        data = api_res.json()
        self.assertEqual(len(data['articles']), 2)
        a1, a2 = data['articles']
        self.assertEqual((a1['order_item_id'], a1['article_code']), (self.item.id, 'M1'))
        self.assertEqual((a2['order_item_id'], a2['article_code']), (item2.id, 'M2'))
        # M1 ichida Suprem + Beka birlashgan (415 kg) va Ribana alohida (30 kg)
        self.assertEqual(len(a1['rows']), 2)
        # M2 ichida o'zining Suprem qatori (150 kg)
        self.assertEqual(len(a2['rows']), 1)
        self.assertEqual(a2['rows'][0]['planned_finished_kg'], 150.0)

        # Faqat M2 artikuli bo'yicha 120 kg qabul qilish (modaldan `next=/tmo/` bilan)
        m2_row = a2['rows'][0]
        res_post = self.client.post(reverse('tmo:receive_manual'), {
            'mode': 'order',
            'next': reverse('tmo:dashboard'),
            'order_id': self.order.id,
            'lot_code': 'ART-M2-01',
            'balance_type': TmoLot.BalanceType.MAIN_ORDER,
            'source': TmoLot.Source.DYE_HOUSE,
            'line_idx': ['1'],
            'line-1-order_item_id': item2.id,
            'line-1-batch_key': m2_row['batch_key'],
            'line-1-fabric_type': OrderItemFabric.FabricType.MAIN,
            'line-1-fabric_name': m2_row['fabric_name'],
            'line-1-received_kg': '120',
            'line-1-received_rolls': '5',
        })
        self.assertRedirects(res_post, reverse('tmo:dashboard'), fetch_redirect_response=False)

        line = TmoLotLine.objects.get(lot__lot_code='ART-M2-01')
        self.assertEqual(line.order_item_id, item2.id)
        self.assertEqual(OrderFabricReceipt.objects.filter(order=self.order).count(), 1)

        # API endi faqat M2 uchun 120 kg qabul bo'lganini, M1 esa 0 ekanini ko'rsatadi
        api_after = self.client.get(reverse('tmo:receive_context_api'), {'order_id': self.order.id}).json()
        self.assertEqual(api_after['articles'][0]['received_kg'], 0.0)
        self.assertEqual(api_after['articles'][1]['received_kg'], 120.0)
        self.assertEqual(api_after['articles'][1]['rows'][0]['remaining_kg'], 30.0)

        # Lots ro'yxatida artikul kodi ko'rinadi
        self.assertContains(self.client.get(reverse('tmo:lots_list')), 'M2')

    def test_header_icons_superadmin_link_and_dashboard_balance_and_manual_color(self):
        # SuperAdmin headerida Managerlar NEW yo'q, Super Admin linki bor, Tun/Chiqish faqat icon
        self.client.force_login(self.admin)
        sa_dash = self.client.get(reverse('tmo:dashboard'))
        self.assertEqual(sa_dash.status_code, 200)
        self.assertNotContains(sa_dash, 'Managerlar NEW')
        self.assertContains(sa_dash, reverse('superadmin_dashboard'))
        self.assertContains(sa_dash, 'id="tmo-header-receive-btn"')
        self.assertNotContains(sa_dash, 'class="theme-text')

        # Oddiy TMO xodimida Super Admin linki ko'rinmaydi
        self.client.force_login(self.tmo)
        tmo_dash = self.client.get(reverse('tmo:dashboard'))
        self.assertNotContains(tmo_dash, reverse('superadmin_dashboard'))
        self.assertNotContains(tmo_dash, 'Reja (Tayyor kg)')
        self.assertNotContains(tmo_dash, 'Yopilish %')
        self.assertNotContains(tmo_dash, 'Ombordagi qoldiq')
        self.assertContains(tmo_dash, 'Balans')
        self.assertContains(tmo_dash, 'Rangi')

        # Partiya qabul qilishda qo'lda kiritilgan `lot_color` va qator `color` saqlanib dashboardda chiqadi
        self.client.post(reverse('tmo:receive_manual'), {
            'mode': 'order',
            'order_id': self.order.id,
            'lot_code': 'CLR-01',
            'lot_color': "To'q ko'k",
            'balance_type': TmoLot.BalanceType.MAIN_ORDER,
            'source': TmoLot.Source.DYE_HOUSE,
            'line_idx': ['1'],
            'line-1-order_item_id': self.item.id,
            'line-1-batch_key': self.main_batch['key'],
            'line-1-fabric_type': OrderItemFabric.FabricType.MAIN,
            'line-1-fabric_name': 'Suprem',
            'line-1-color': '',
            'line-1-received_kg': '120',
            'line-1-received_rolls': '5',
        })
        self.client.post(reverse('tmo:receive_manual'), {
            'mode': 'order',
            'order_id': self.order.id,
            'lot_code': 'CLR-02',
            'lot_color': 'Oq',
            'balance_type': TmoLot.BalanceType.MAIN_ORDER,
            'source': TmoLot.Source.DYE_HOUSE,
            'line_idx': ['1'],
            'line-1-order_item_id': self.item.id,
            'line-1-batch_key': self.ribana_batch['key'],
            'line-1-fabric_type': OrderItemFabric.FabricType.ACCESSORY,
            'line-1-fabric_name': 'Ribana',
            'line-1-color': 'Zumrad',
            'line-1-received_kg': '80',
            'line-1-received_rolls': '3',
        })

        dash = self.client.get(reverse('tmo:dashboard'))
        self.assertContains(dash, '200.0 kg')
        self.assertContains(dash, "To&#x27;q ko&#x27;k")
        self.assertContains(dash, 'Zumrad')

        # Kesimga 50 kg chiqarilganda zakazning "Balans" ustuni 150.0 kg ga tushadi
        ln1 = TmoLotLine.objects.get(lot__lot_code='CLR-01')
        self.client.post(reverse('tmo:measure_line', args=[ln1.id]), {
            'gsm_sample_1': '180', 'gsm_sample_2': '180',
            'width_sample_1': '185', 'width_sample_2': '185', 'width_sample_3': '185',
        })
        self.client.post(reverse('tmo:dispatch_cutting', args=[ln1.id]), {'kg': '50', 'rolls': '2'})
        dash_after = self.client.get(reverse('tmo:dashboard'))
        self.assertContains(dash_after, '150.0 kg')

    def test_receive_only_in_progress_orders_and_existing_stock_persists_when_completed(self):
        draft_ord = Order.objects.create(
            order_number='TMO-DRAFT-1', client_name='Draft Co', total_quantity=100,
            is_new_flow=True, manager=self.manager, status=Order.Status.DRAFT,
        )
        done_empty_ord = Order.objects.create(
            order_number='TMO-DONE-0', client_name='Done Empty', total_quantity=100,
            is_new_flow=True, manager=self.manager, status=Order.Status.COMPLETED,
        )
        archived_ord = Order.objects.create(
            order_number='TMO-ARCH-0', client_name='Arch Co', total_quantity=100,
            is_new_flow=True, manager=self.manager, status=Order.Status.ARCHIVED,
        )

        self.client.force_login(self.tmo)

        # 1. Qabul qilish API va sahifasida FAQAT menejer "Jarayonda" (IN_PROGRESS) qilgan zakaz chiqadi
        ctx = self.client.get(reverse('tmo:receive_context_api')).json()
        listed_numbers = [o['order_number'] for o in ctx['orders']]
        self.assertEqual(listed_numbers, ['TMO-ORD-01'])

        # Qoralama yoki Tugatilgan zakazga yangi partiya qabul qilish serverda ham rad etiladi
        for bad_ord in (draft_ord, done_empty_ord, archived_ord):
            self.client.post(reverse('tmo:receive_manual'), {
                'mode': 'order',
                'order_id': bad_ord.id,
                'lot_code': f'BAD-{bad_ord.id}',
                'balance_type': TmoLot.BalanceType.MAIN_ORDER,
                'source': TmoLot.Source.DYE_HOUSE,
                'line_idx': ['1'],
                'line-1-fabric_type': OrderItemFabric.FabricType.MAIN,
                'line-1-fabric_name': 'Suprem',
                'line-1-received_kg': '50',
                'line-1-received_rolls': '2',
            })
            self.assertFalse(TmoLot.objects.filter(order=bad_ord).exists())

        # 2. Jarayondagi zakazga mato qabul qilinadi (140 kg)
        self._receive_order(lot_code='STAY-01', **{'line-1-received_kg': '140', 'line-1-received_rolls': '6'})
        self.assertTrue(TmoLotLine.objects.filter(lot__lot_code='STAY-01', current_kg=Decimal('140.00')).exists())

        # Keyinchalik menejer zakazni "Tugatildi" (yoki "Arxiv") qilsa:
        # - Yangi partiya qabul qilish ro'yxatidan chiqib ketadi;
        # - Lekin skladda mavjud partiyalar dashboard, partiyalar ro'yxati va zakaz sahifasida TURAVERADI!
        self.order.status = Order.Status.COMPLETED
        self.order.save(update_fields=['status'])

        ctx_after = self.client.get(reverse('tmo:receive_context_api')).json()
        self.assertEqual(ctx_after['orders'], [])

        dash = self.client.get(reverse('tmo:dashboard'))
        self.assertContains(dash, 'TMO-ORD-01')
        self.assertContains(dash, '140.0 kg')
        self.assertNotContains(dash, 'TMO-DRAFT-1')
        self.assertNotContains(dash, 'TMO-DONE-0')

        detail = self.client.get(reverse('tmo:order_detail', args=[self.order.id]))
        self.assertEqual(detail.status_code, 200)
        self.assertContains(detail, 'STAY-01')
        self.assertNotContains(detail, 'action="' + reverse('tmo:receive_order_lot', args=[self.order.id]) + '"')

        lots_page = self.client.get(reverse('tmo:lots_list'))
        self.assertContains(lots_page, 'STAY-01')
