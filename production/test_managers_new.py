"""
Managerlar NEW (/managers-new/): zakaz, artikul, mato qismlari, ruxsatlar, eski sahifalardan yashirish va Excel.
"""
import io
import shutil
import tempfile
from decimal import Decimal

import openpyxl
from django.core.files.uploadedfile import SimpleUploadedFile
from django.test import TestCase, override_settings
from django.urls import reverse
from PIL import Image

from accounts.models import User
from production.manager_new_fabrics import build_order_fabric_batches
from production.models import (
    Article, CuttingBatch, CuttingBatchItem, Order, OrderChangeLog, OrderFabricReceipt, OrderItem, OrderItemFabric,
    SizeTemplate,
)

MEDIA_TMP = tempfile.mkdtemp()


def image_upload(name='model.png'):
    buffer = io.BytesIO()
    Image.new('RGB', (300, 400), (90, 120, 200)).save(buffer, 'PNG')
    return SimpleUploadedFile(name, buffer.getvalue(), content_type='image/png')


@override_settings(MEDIA_ROOT=MEDIA_TMP)
class ManagersNewTest(TestCase):
    @classmethod
    def tearDownClass(cls):
        super().tearDownClass()
        shutil.rmtree(MEDIA_TMP, ignore_errors=True)

    def setUp(self):
        self.admin = User.objects.create_superuser(username='mn_admin', password='x', role=User.Role.SUPER_ADMIN)
        self.manager = User.objects.create_user(username='abdulaziz', password='x', role=User.Role.MANAGER, first_name='Abdulaziz')
        self.manager2 = User.objects.create_user(username='manager2', password='x', role=User.Role.MANAGER)
        self.client.force_login(self.manager)

    def create_order(self, number='DM-46'):
        self.client.post(reverse('managers_new:order_create'), {
            'order_number': number, 'client_name': 'ДМ', 'order_date': '2026-11-07',
            'export_dates': '15.01.2027 / 19.02.2027',
        }, follow=True)   # follow: "saqlandi" xabari shu yerda ko'rsatilib tugaydi
        return Order.objects.get(order_number=number)

    def article_data(self, code='TJ-MS-SS27-01', **extra):
        data = {
            'article_code': code, 'model_name': 'Шорты мужские', 'prosjyot': '480',   # jo'natish sanasi so'ralmaydi
            'size_labels': 'S (46), M (48), L (50)', 'size-0': '84', 'size-1': '168', 'size-2': '168',
            'fabric_row': ['n1', 'n2'],
            'fabric-n1-name': '2 ип', 'fabric-n1-color': 'Бежевый 15-1308', 'fabric-n1-composition': '80% хлопок',
            'fabric-n1-width_cm': '185', 'fabric-n1-density_gsm': '220', 'fabric-n1-kg_per_piece': '0,255',
            'fabric-n1-prosjyot_percent': '87,65', 'fabric-n1-raw_percent': '10', 'fabric-n1-export_date': '2027-02-19',
            'fabric-n2-name': 'Рибана, ТУБ', 'fabric-n2-color': 'Чёрный 19-4305', 'fabric-n2-kg_per_piece': '0.01',
            'fabric-n2-prosjyot_percent': '89.72', 'fabric-n2-raw_percent': '10',
            'model_image': image_upload(),
        }
        data.update(extra)
        return data

    def add_article(self, order, **extra):
        return self.client.post(reverse('managers_new:article_create', args=[order.id]), self.article_data(**extra))

    def test_manager_creates_order_with_article_sizes_and_fabrics(self):
        order = self.create_order()
        self.assertTrue(order.is_new_flow)
        self.assertEqual((order.manager, order.status), (self.manager, Order.Status.DRAFT))

        res = self.add_article(order)
        self.assertEqual(res.status_code, 302)
        item = OrderItem.objects.get(order=order)
        self.assertEqual(item.article.code, 'TJ-MS-SS27-01 · DM-46')   # har zakazda yangi artikul, kod takrorlanmas
        self.assertEqual((item.article_code, item.quantity, item.prosjyot), ('TJ-MS-SS27-01', 420, 480))
        self.assertEqual({s.size_name: s.planned_quantity for s in item.sizes.all()}, {'S (46)': 84, 'M (48)': 168, 'L (50)': 168})
        self.assertEqual(item.size_list, ['S (46)', 'M (48)', 'L (50)'])
        self.assertTrue(item.article.image.name.split('/')[-1].startswith('model_'))

        main, rib = item.fabrics.order_by('id')
        self.assertEqual((main.color, rib.color), ('Бежевый 15-1308', 'Чёрный 19-4305'))   # rang har detalda alohida
        self.assertEqual(main.finished_kg, Decimal('122.4'))                                # 0,255 kg × 480 Просчет
        self.assertEqual(main.raw_kg, Decimal('134.64'))                                    # + 10 %
        self.assertEqual(main.prosjyot_percent, Decimal('87.65'))
        order.refresh_from_db()
        self.assertEqual(order.total_quantity, 420)
        self.assertEqual(OrderChangeLog.objects.filter(order=order).count(), 2)

        page = self.client.get(reverse('managers_new:order_detail', args=[order.id]))
        self.assertContains(page, 'TJ-MS-SS27-01')
        self.assertContains(page, '122.4')
        # "Yangi zakaz" tugmasi faqat zakazlar ro'yxatida, zakaz ichida yo'q
        create_url = reverse('managers_new:order_create')
        self.assertNotContains(page, f'href="{create_url}"')
        self.assertNotContains(self.client.get(reverse('managers_new:article_create', args=[order.id])), f'href="{create_url}"')
        self.assertContains(self.client.get(reverse('managers_new:order_list')), f'href="{create_url}"')

    def test_article_validation(self):
        order = self.create_order()
        self.add_article(order)
        self.add_article(order)                                     # shu zakazda takroriy kod
        self.add_article(order, article_code='TJ-02', prosjyot='100')  # Просчет zakaz sonidan kam
        self.add_article(order, article_code='TJ-03', model_image='')  # model rasmi majburiy
        self.add_article(order, article_code='TJ-04', fabric_row=[])   # mato qismi majburiy
        self.add_article(order, article_code='TJ-05', size_labels='')  # razmer majburiy
        self.assertEqual(order.items.count(), 1)

    def test_manager_sees_only_own_orders(self):
        order = self.create_order()
        self.client.force_login(self.manager2)
        self.assertEqual(self.client.get(reverse('managers_new:order_detail', args=[order.id])).status_code, 404)
        self.assertNotContains(self.client.get(reverse('managers_new:order_list')), 'DM-46')
        self.client.force_login(self.admin)
        self.assertContains(self.client.get(reverse('managers_new:order_list')), 'DM-46')

    def set_status(self, order, status):
        self.client.post(reverse('managers_new:order_status', args=[order.id]), {'status': status})
        order.refresh_from_db()
        return order.status

    def test_cutting_status_locks_editing_for_manager(self):
        order = self.create_order()
        self.add_article(order)

        # Menejer Kroyda / Tikuvda / Tasdiqlandi / Tugatildi / Arxiv statuslarini qoralamadan to'g'ridan-to'g'ri qo'ya olmaydi
        for forbidden in ('IN_CUTTING', 'IN_SEWING', 'CONFIRMED', 'COMPLETED', 'ARCHIVED'):
            self.assertEqual(self.set_status(order, forbidden), Order.Status.DRAFT)

        # Qoralama -> Tasdiqlash (Jarayonda): ruxsat etiladi, keyin tahrir va orqaga qaytarish qulflanadi
        self.assertEqual(self.set_status(order, Order.Status.IN_PROGRESS), Order.Status.IN_PROGRESS)
        self.add_article(order, article_code='TJ-02')
        self.assertEqual(order.items.count(), 1)
        self.assertEqual(self.set_status(order, Order.Status.DRAFT), Order.Status.IN_PROGRESS)
        self.assertEqual(self.set_status(order, Order.Status.CANCELLED), Order.Status.IN_PROGRESS)
        self.assertEqual(self.set_status(order, Order.Status.ARCHIVED), Order.Status.IN_PROGRESS)
        self.client.post(reverse('managers_new:order_delete', args=[order.id]))
        self.assertTrue(Order.objects.filter(id=order.id).exists())
        detail = self.client.get(reverse('managers_new:order_detail', args=[order.id]))
        self.assertEqual(detail.context['status_choices'], [(Order.Status.COMPLETED, "Tugatildi")])
        self.assertEqual([a['status'] for a in detail.context['manager_actions']], [Order.Status.COMPLETED])

        # Jarayonda -> Tugatildi (faqat Tugatildi ga o'tadi, qulflanganicha qoladi)
        self.assertEqual(self.set_status(order, Order.Status.COMPLETED), Order.Status.COMPLETED)
        self.add_article(order, article_code='TJ-02')
        self.assertEqual(order.items.count(), 1)
        self.assertEqual(self.set_status(order, Order.Status.IN_PROGRESS), Order.Status.COMPLETED)
        self.assertEqual(self.set_status(order, Order.Status.DRAFT), Order.Status.COMPLETED)

        # Tugatildi -> Arxivga joylash
        self.assertEqual(self.set_status(order, Order.Status.ARCHIVED), Order.Status.ARCHIVED)
        detail = self.client.get(reverse('managers_new:order_detail', args=[order.id]))
        self.assertEqual(detail.context['status_choices'], [])
        self.assertEqual(detail.context['manager_actions'], [])
        self.assertEqual(self.set_status(order, Order.Status.COMPLETED), Order.Status.ARCHIVED)

        # Superadmin arxivdan ham tahrirlay oladi va Qoralamaga qaytara oladi
        self.client.force_login(self.admin)
        self.add_article(order, article_code='TJ-02')
        self.assertEqual(order.items.count(), 2)
        self.assertEqual(self.set_status(order, Order.Status.DRAFT), Order.Status.DRAFT)

    def test_cancelled_order_is_locked_until_returned_to_draft(self):
        order = self.create_order()
        self.add_article(order)
        self.assertEqual(self.set_status(order, Order.Status.CANCELLED), Order.Status.CANCELLED)
        self.add_article(order, article_code='TJ-02')
        self.assertEqual(order.items.count(), 1)                       # bekor qilingan zakaz tahrirlanmaydi
        self.assertEqual(self.set_status(order, Order.Status.DRAFT), Order.Status.DRAFT)
        self.add_article(order, article_code='TJ-02')
        self.assertEqual(order.items.count(), 2)

        # Kesim (pastal) bor bekor qilingan zakazni menejer Qoralamaga qaytara olmaydi
        item = order.items.first()
        size = item.sizes.first()
        batch = CuttingBatch.objects.create(order_item=item, batch_number=1)
        CuttingBatchItem.objects.create(batch=batch, order_item_size=size, quantity=5)
        self.assertEqual(self.set_status(order, Order.Status.CANCELLED), Order.Status.CANCELLED)
        self.assertEqual(self.set_status(order, Order.Status.DRAFT), Order.Status.CANCELLED)

    def test_auto_prosjyot_follows_quantity(self):
        order = self.create_order()
        self.add_article(order, prosjyot='')
        item = order.items.get()
        self.assertEqual((item.quantity, item.prosjyot), (420, 420))
        # Tahrirda bo'sh ko'rinadi — son o'zgarsa Просчет ham ergashadi (oshirsa xato, kamaytirsa ortiqcha kg yo'q)
        edit_get = self.client.get(reverse('managers_new:article_edit', args=[order.id, item.id]))
        self.assertEqual(edit_get.context['values']['prosjyot'], '')
        self.client.post(reverse('managers_new:article_edit', args=[order.id, item.id]), self.article_data(
            prosjyot=edit_get.context['values']['prosjyot'], **{'size-0': '100', 'size-1': '200', 'size-2': '200'}))
        item.refresh_from_db()
        self.assertEqual((item.quantity, item.prosjyot), (500, 500))
        self.client.post(reverse('managers_new:article_edit', args=[order.id, item.id]), self.article_data(
            prosjyot='', **{'size-0': '10', 'size-1': '20', 'size-2': '20'}))
        item.refresh_from_db()
        self.assertEqual((item.quantity, item.prosjyot), (50, 50))
        # Qo'lda yozilgan (zakazdan katta) Просчет tahrirda ko'rinadi
        self.client.post(reverse('managers_new:article_edit', args=[order.id, item.id]), self.article_data(
            prosjyot='60', **{'size-0': '10', 'size-1': '20', 'size-2': '20'}))
        edit_get = self.client.get(reverse('managers_new:article_edit', args=[order.id, item.id]))
        self.assertEqual(edit_get.context['values']['prosjyot'], '60')

    def test_bad_numbers_give_errors_not_500(self):
        order = self.create_order()
        cases = [
            {'size-0': '4650736021600'},                              # ШК adashib son maydoniga
            {'size-0': '²'},
            {'prosjyot': '99999999999'},
            {'fabric-n1-kg_per_piece': 'NaN'},
            {'fabric-n1-kg_per_piece': 'Infinity'},
            {'fabric-n1-kg_per_piece': '10000'},                      # numeric(8,4) dan katta
            {'fabric-n1-kg_per_piece': '0.123456'},                   # 4 xonadan ko'p kasr
            {'fabric-n1-raw_percent': '1000'},                        # numeric(5,2) dan katta
            {'fabric-n1-width_cm': '99999999999'},
            {'fabric-n1-name': 'x' * 121},
            {'model_name': 'x' * 201},
        ]
        for number, extra in enumerate(cases):
            res = self.add_article(order, code=f'TJ-BAD-{number}', **extra)
            self.assertEqual(res.status_code, 200, extra)          # forma xato bilan qaytadi, 500 emas
        self.assertEqual(order.items.count(), 0)

    def test_images_survive_validation_error(self):
        order = self.create_order()
        res = self.add_article(order, prosjyot='1', print_image=image_upload('print.png'),
                               **{'fabric-n1-lab_card': image_upload('lab.png')})
        self.assertEqual(res.status_code, 200)
        model_tmp, print_tmp = res.context['model_tmp'], res.context['print_tmp']
        lab_token = res.context['fabric_rows'][0]['lab_token']
        self.assertTrue(model_tmp['token'] and print_tmp['token'] and lab_token)
        self.assertContains(res, model_tmp['token'])

        # Xato tuzatilib qayta yuborilganda rasmlarni qayta tanlash shart emas
        data = self.article_data(model_image='', **{
            'model_image_token': model_tmp['token'], 'print_image_token': print_tmp['token'],
            'fabric-n1-lab_card_token': lab_token,
        })
        self.assertEqual(self.client.post(reverse('managers_new:article_create', args=[order.id]), data).status_code, 302)
        item = order.items.get()
        self.assertTrue(item.article.image and item.print_image)
        self.assertTrue(item.fabrics.order_by('id').first().lab_card_image)
        self.assertEqual(self.client.session.get('managers_new_tmp_images'), {})

        # Boshqa sessiyaning tokeni ishlamaydi
        self.client.force_login(self.manager2)
        order2 = self.create_order('DM-OTHER')
        data = self.article_data(code='TJ-X', model_image='', model_image_token=model_tmp['token'])
        self.assertEqual(self.client.post(reverse('managers_new:article_create', args=[order2.id]), data).status_code, 200)

    def test_duplicate_and_mixed_script_sizes_rejected(self):
        order = self.create_order()
        self.add_article(order, size_mode='manual', size_labels='M, М',      # lotin M va kirill М
                         **{'size-0': '10', 'size-1': '20', 'size-2': ''})
        self.add_article(order, code='TJ-02', size_mode='manual', size_labels='XL, xl',
                         **{'size-0': '10', 'size-1': '20', 'size-2': ''})
        self.add_article(order, code='TJ-03', size_mode='manual', size_labels='ХL',   # kirill Х + lotin L
                         **{'size-0': '10', 'size-1': '', 'size-2': ''})
        self.add_article(order, code='TJ-04', size_mode='manual', size_labels='M, M',
                         **{'size-0': '10', 'size-1': '', 'size-2': ''})
        self.assertEqual(order.items.count(), 0)
        res = self.client.post(reverse('managers_new:size_template_create'), {'name': 'Takror', 'size_labels': 'S, s'})
        self.assertFalse(SizeTemplate.objects.filter(name='Takror').exists())
        self.assertEqual(res.status_code, 302)

    def test_barcodes_validated(self):
        order = self.create_order()
        self.add_article(order, **{'size-barcode-0': '4650736021601'})              # nazorat raqami xato
        self.add_article(order, code='TJ-02', **{'size-barcode-0': 'ABC'})
        self.add_article(order, code='TJ-03', **{'size-barcode-0': '4650736021600',
                                                 'size-barcode-1': '4650736021600'})   # artikul ichida takror
        self.assertEqual(order.items.count(), 0)
        self.add_article(order, code='TJ-04', **{'size-barcode-0': '4650 736021600'})   # bo'sh joy olib tashlanadi
        self.assertEqual(order.items.get().sizes.get(size_name='S (46)').barcode, '4650736021600')
        self.add_article(order, code='TJ-05', **{'size-barcode-0': '4650736021600'})    # zakazda boshqa artikulda bor
        self.assertEqual(order.items.count(), 1)

    def test_size_template_permissions(self):
        self.client.post(reverse('managers_new:size_template_create'), {'name': 'Meniki', 'size_labels': 'S, M'})
        mine = SizeTemplate.objects.get(name='Meniki')
        seeded = SizeTemplate.objects.filter(created_by__isnull=True).first()

        self.client.force_login(self.manager2)                      # boshqa menejer
        self.client.post(reverse('managers_new:size_template_edit', args=[mine.id]), {'name': 'Buzildi', 'size_labels': 'X'})
        self.client.post(reverse('managers_new:size_template_delete', args=[mine.id]))
        mine.refresh_from_db()
        self.assertEqual(mine.name, 'Meniki')
        self.client.post(reverse('managers_new:size_template_delete', args=[seeded.id]))
        self.assertTrue(SizeTemplate.objects.filter(id=seeded.id).exists())   # tizim shabloni — faqat superadmin
        page = self.client.get(reverse('managers_new:size_template_list'))
        self.assertNotContains(page, reverse('managers_new:size_template_delete', args=[mine.id]))

        self.client.force_login(self.admin)
        self.client.post(reverse('managers_new:size_template_delete', args=[seeded.id]))
        self.assertFalse(SizeTemplate.objects.filter(id=seeded.id).exists())

    def test_reassign_needs_active_manager_and_change_log_is_detailed(self):
        order = self.create_order()
        self.add_article(order)
        self.manager2.is_active = False
        self.manager2.save()
        self.client.force_login(self.admin)
        self.client.post(reverse('managers_new:order_reassign', args=[order.id]), {'manager_id': self.manager2.id})
        order.refresh_from_db()
        self.assertEqual(order.manager, self.manager)

        item = order.items.get()
        self.client.post(reverse('managers_new:article_edit', args=[order.id, item.id]), self.article_data(
            model_image='', **{'size-1': '200', 'fabric-n1-color': 'Белый 11-0601'}))
        text = ' | '.join(order.change_logs.filter(message__startswith="Artikul o'zgartirildi")
                          .values_list('message', flat=True))
        self.assertIn('420 → 452', text)
        self.assertIn('M (48) 168 → 200', text)
        self.assertIn('+mato «2 ип»', text)            # yangi kalit bilan yuborilgan qator — yangi mato
        self.assertIn('−mato «2 ип»', text)
        self.assertTrue(all(len(m) <= 300 for m in order.change_logs.values_list('message', flat=True)))

    def test_confirm_needs_article_and_superadmin_reassigns(self):
        order = self.create_order()
        self.client.post(reverse('managers_new:order_status', args=[order.id]), {'status': Order.Status.IN_PROGRESS})
        order.refresh_from_db()
        self.assertEqual(order.status, Order.Status.DRAFT)

        self.client.post(reverse('managers_new:order_reassign', args=[order.id]), {'manager_id': self.manager2.id})
        order.refresh_from_db()
        self.assertEqual(order.manager, self.manager)               # menejer o'zi o'tkaza olmaydi
        self.client.force_login(self.admin)
        self.client.post(reverse('managers_new:order_reassign', args=[order.id]), {'manager_id': self.manager2.id})
        order.refresh_from_db()
        self.assertEqual(order.manager, self.manager2)
        self.assertTrue(order.change_logs.filter(message__startswith='Menejer:').exists())

    def test_order_number_change_updates_article_codes(self):
        order = self.create_order()
        self.add_article(order)
        self.client.post(reverse('managers_new:order_edit', args=[order.id]),
                         {'client_name': 'ДМ', 'order_date': '2026-11-07', 'export_dates': '', 'order_number': 'DM-47'})
        self.assertTrue(Article.objects.filter(code='TJ-MS-SS27-01 · DM-47').exists())

    def test_articles_have_own_sizes(self):
        order = self.create_order()
        self.add_article(order)
        self.add_article(order, article_code='TJ-KIDS-01', prosjyot='', size_labels='110, 116',
                         **{'size-0': '50', 'size-1': '60', 'size-2': ''})
        kids = order.items.get(article_code='TJ-KIDS-01')
        self.assertEqual((kids.size_list, kids.quantity), (['110', '116'], 110))
        self.assertEqual({s.size_name: s.planned_quantity for s in kids.sizes.all()}, {'110': 50, '116': 60})

        # tahrirda razmer olib tashlansa, uning qatori ham o'chadi
        self.client.post(reverse('managers_new:article_edit', args=[order.id, kids.id]),
                         self.article_data(code='TJ-KIDS-01', prosjyot='', size_labels='116, 122',
                                           **{'size-0': '60', 'size-1': '40', 'size-2': ''}))
        kids.refresh_from_db()
        self.assertEqual((kids.size_list, kids.quantity), (['116', '122'], 100))
        self.assertEqual(set(kids.sizes.values_list('size_name', flat=True)), {'116', '122'})

        page = self.client.get(reverse('managers_new:order_detail', args=[order.id]))
        self.assertContains(page, '>122<')
        res = self.client.get(reverse('managers_new:export_order_list', args=[order.id]))
        ws = openpyxl.load_workbook(io.BytesIO(res.content)).active
        kids_row = next(r for r in range(4, ws.max_row + 1) if ws.cell(r, 2).value == 'TJ-KIDS-01')
        self.assertEqual([ws.cell(kids_row, c).value for c in (12, 13, 16)], ['116', '122', 'Всего'])
        self.assertEqual((ws.cell(kids_row + 1, 12).value, ws.cell(kids_row + 1, 13).value), (60, 40))
        self.assertEqual(ws.cell(kids_row + 1, 16).value, f'=SUM(L{kids_row + 1}:M{kids_row + 1})')

    def test_new_flow_orders_hidden_from_old_pages_and_manager_restricted(self):
        Order.objects.create(order_number='OLD-1', client_name='X5')
        order = self.create_order()
        self.add_article(order)
        self.assertRedirects(self.client.get(reverse('production:order_list')), reverse('managers_new:order_list'),
                             fetch_redirect_response=False)

        # Qoralama (DRAFT) zakaz boshqa bo'limlarda ko'rinmaydi
        self.client.force_login(self.admin)
        for url in (reverse('production:order_list'), reverse('superadmin_orders_list')):
            page = self.client.get(url)
            self.assertNotIn(order.id, [o.id for o in page.context['orders']], msg=f"DRAFT ko'rinmasin: {url}")
        for url in (
            reverse('manager_dashboard'),
            reverse('cutting_dashboard'),
            reverse('norma_canvas'),
            reverse('production:sewing_statistics_orders'),
            reverse('meto_hub_flow_zakazlar'),
            f"{reverse('packing:hub')}?tab=zakazlar",
        ):
            page = self.client.get(url)
            self.assertNotContains(page, 'DM-46', msg_prefix=f"DRAFT ko'rinmasin: {url}")
        self.assertContains(self.client.get(reverse('production:order_list')), 'OLD-1')
        self.assertContains(self.client.get(reverse('manager_dashboard')), 'OLD-1')
        self.assertContains(self.client.get(reverse('superadmin_orders_list')), 'OLD-1')

        # Menejer tasdiqlab Jarayonga (IN_PROGRESS) o'tkazgach, Kroy va boshqa bo'limlarda avtomatik ochiladi
        self.client.force_login(self.manager)
        self.assertEqual(self.set_status(order, Order.Status.IN_PROGRESS), Order.Status.IN_PROGRESS)

        self.client.force_login(self.admin)
        for url in (reverse('production:order_list'), reverse('superadmin_orders_list')):
            page = self.client.get(url)
            self.assertIn(order.id, [o.id for o in page.context['orders']], msg=f"IN_PROGRESS ko'rinsin: {url}")
        for url in (
            reverse('cutting_dashboard'),
            reverse('norma_canvas'),
            reverse('superadmin_orders_list'),
            reverse('production:order_list'),
            reverse('production:sewing_statistics_orders'),
            reverse('meto_hub_flow_zakazlar'),
            f"{reverse('packing:hub')}?tab=zakazlar",
        ):
            page = self.client.get(url)
            self.assertContains(page, 'DM-46', msg_prefix=f"IN_PROGRESS ko'rinsin: {url}")
        # Eski /managers/ bo'limida esa baribir ko'rinmaydi
        self.assertNotContains(self.client.get(reverse('manager_dashboard')), 'DM-46')

    def test_excel_exports(self):
        order = self.create_order()
        self.add_article(order)
        res = self.client.get(reverse('managers_new:export_fabric_order', args=[order.id]))
        self.assertEqual(res.status_code, 200)
        ws = openpyxl.load_workbook(io.BytesIO(res.content)).active
        self.assertEqual(ws['H3'].value, 'DM-46')
        self.assertEqual((ws['B6'].value, ws['H6'].value, ws['L6'].value, ws['O6'].value), ('TJ-MS-SS27-01', '2 ип', 122.4, 420))
        self.assertEqual((ws['P5'].value, ws['P6'].value), ("Просчет", 480))   # artikul sanasi ustuni yo'q
        self.assertAlmostEqual(ws['Q6'].value, 0.8765)
        self.assertEqual(ws['Q6'].number_format, '0.00%')
        self.assertNotIn("Инспекция датаси", [c.value for c in ws[5]])

        res = self.client.get(reverse('managers_new:export_order_list', args=[order.id]))
        ws = openpyxl.load_workbook(io.BytesIO(res.content)).active
        self.assertEqual((ws['D2'].value, ws['B4'].value, ws['L4'].value), ('DM-46', 'TJ-MS-SS27-01', 'S (46)'))
        self.assertEqual((ws['L5'].value, ws['P5'].value), (84, '=SUM(L5:N5)'))

    def test_delete_draft_order_removes_its_articles(self):
        order = self.create_order()
        self.add_article(order)
        self.client.post(reverse('managers_new:order_delete', args=[order.id]))
        self.assertFalse(Order.objects.filter(id=order.id).exists())
        self.assertFalse(Article.objects.filter(code__endswith='· DM-46').exists())

    def test_size_templates_seeded_and_crud(self):
        # Migratsiya 2 ta standart shablon yaratgan
        self.assertGreaterEqual(SizeTemplate.objects.count(), 2)
        self.assertTrue(SizeTemplate.objects.filter(name='Kattalar: S (46) – 3XL (56)').exists())
        self.assertTrue(SizeTemplate.objects.filter(name='Bolalar: 110 – 146').exists())

        list_res = self.client.get(reverse('managers_new:size_template_list'))
        self.assertEqual(list_res.status_code, 200)
        self.assertContains(list_res, 'Kattalar: S (46) – 3XL (56)')

        # Oddiy form POST orqali yaratish
        res_create = self.client.post(reverse('managers_new:size_template_create'), {
            'name': '5 talik standart',
            'size_labels': 'S, M, L, XL, 2XL',
        })
        self.assertEqual(res_create.status_code, 302)
        tpl = SizeTemplate.objects.get(name='5 talik standart')
        self.assertEqual(tpl.size_list, ['S', 'M', 'L', 'XL', '2XL'])

        # Takroriy nom bilan yaratib bo'lmaydi (AJAX JSON xato)
        res_dup = self.client.post(
            reverse('managers_new:size_template_create'),
            {'name': '5 TALIK STANDART', 'size_labels': 'S, M'},
            HTTP_X_REQUESTED_WITH='XMLHttpRequest',
        )
        self.assertEqual(res_dup.status_code, 400)
        self.assertEqual(res_dup.json()['status'], 'ERROR')

        # AJAX JSON orqali modaldan yaratish
        res_ajax = self.client.post(
            reverse('managers_new:size_template_create'),
            {'name': 'Modal shablon', 'size_labels': '92, 98, 104'},
            HTTP_X_REQUESTED_WITH='XMLHttpRequest',
        )
        self.assertEqual(res_ajax.status_code, 200)
        payload = res_ajax.json()
        self.assertEqual(payload['status'], 'OK')
        self.assertEqual(payload['template']['sizes'], ['92', '98', '104'])

        # Tahrirlash
        self.client.post(reverse('managers_new:size_template_edit', args=[tpl.id]), {
            'name': '5 talik yangilangan',
            'size_labels': 'XS, S, M, L, XL',
        })
        tpl.refresh_from_db()
        self.assertEqual(tpl.name, '5 talik yangilangan')
        self.assertEqual(tpl.size_list, ['XS', 'S', 'M', 'L', 'XL'])

        # Artikullarda ishlatilgan shablon o'chirilsa ham artikuldagi razmerlar saqlanib qoladi
        order = self.create_order('DM-TPL-DEL')
        self.client.post(reverse('managers_new:article_create', args=[order.id]), self.article_data(
            code='TJ-TPL-DEL',
            size_mode='template',
            size_template_id=str(tpl.id),
            size_labels=tpl.size_labels,
            prosjyot='',
            **{'size-0': '10', 'size-1': '20', 'size-2': '', 'size-3': '', 'size-4': ''},
        ))
        item = order.items.get(article_code='TJ-TPL-DEL')
        self.assertEqual(item.size_template_id, tpl.id)

        self.client.post(reverse('managers_new:size_template_delete', args=[tpl.id]))
        self.assertFalse(SizeTemplate.objects.filter(id=tpl.id).exists())
        item.refresh_from_db()
        self.assertIsNone(item.size_template)
        self.assertEqual(item.size_list, ['XS', 'S'])

    def test_template_mode_saves_only_nonzero_sizes_and_remembers_template_on_edit(self):
        tpl = SizeTemplate.objects.create(name='5 razmer', size_labels='S, M, L, XL, 2XL', sort_order=10)
        order = self.create_order('DM-5-TO-4')

        # 5 ta razmerlik shablondan faqat 4 tasiga son kiritamiz (2XL bo'sh qoladi)
        res = self.client.post(reverse('managers_new:article_create', args=[order.id]), self.article_data(
            code='TJ-5TO4',
            size_mode='template',
            size_template_id=str(tpl.id),
            size_labels='S, M, L, XL, 2XL',
            prosjyot='',
            **{'size-0': '50', 'size-1': '100', 'size-2': '100', 'size-3': '50', 'size-4': ''},
        ))
        self.assertEqual(res.status_code, 302)

        item = order.items.get(article_code='TJ-5TO4')
        self.assertEqual(item.size_template, tpl)
        self.assertEqual(item.quantity, 300)
        # Bazada ham, order_detail da ham faqat 4 ta razmer saqlanadi (0 razmer yo'q!)
        self.assertEqual(item.size_list, ['S', 'M', 'L', 'XL'])
        self.assertEqual(
            {s.size_name: s.planned_quantity for s in item.sizes.all()},
            {'S': 50, 'M': 100, 'L': 100, 'XL': 50},
        )

        detail = self.client.get(reverse('managers_new:order_detail', args=[order.id]))
        self.assertNotContains(detail, '>2XL<')

        # Zakaz list Excel'da ham faqat 4 ta razmer ustuni chiqadi
        xls_res = self.client.get(reverse('managers_new:export_order_list', args=[order.id]))
        ws = openpyxl.load_workbook(io.BytesIO(xls_res.content)).active
        item_row = next(r for r in range(4, ws.max_row + 1) if ws.cell(r, 2).value == 'TJ-5TO4')
        self.assertEqual([ws.cell(item_row, c).value for c in range(12, 17)], ['S', 'M', 'L', 'XL', 'Всего'])

        # Tahrirlashga kirganda shablon rejimi va barcha 5 ta katak (4 tasi to'la, 5-si bo'sh) chiqadi
        edit_get = self.client.get(reverse('managers_new:article_edit', args=[order.id, item.id]))
        self.assertEqual(edit_get.status_code, 200)
        self.assertEqual(edit_get.context['size_mode'], 'template')
        self.assertEqual(edit_get.context['selected_template_id'], tpl.id)
        self.assertEqual(
            edit_get.context['size_rows'],
            [(0, 'S', '50'), (1, 'M', '100'), (2, 'L', '100'), (3, 'XL', '50'), (4, '2XL', '')],
        )

        # Endi 5-razmerga ham son qo'shib saqlasak, hammasi 5 ta bo'lib saqlanadi
        self.client.post(reverse('managers_new:article_edit', args=[order.id, item.id]), self.article_data(
            code='TJ-5TO4',
            size_mode='template',
            size_template_id=str(tpl.id),
            size_labels='S, M, L, XL, 2XL',
            prosjyot='',
            **{'size-0': '50', 'size-1': '100', 'size-2': '100', 'size-3': '50', 'size-4': '25'},
        ))
        item.refresh_from_db()
        self.assertEqual(item.size_list, ['S', 'M', 'L', 'XL', '2XL'])
        self.assertEqual(item.quantity, 325)

    def test_manual_mode_and_new_article_default_template(self):
        tpl = SizeTemplate.objects.create(name='Bolalar max', size_labels='110, 116, 122, 128', sort_order=20)
        order = self.create_order('DM-MODE-SW')

        # 1-artikul shablonda saqlanadi
        self.client.post(reverse('managers_new:article_create', args=[order.id]), self.article_data(
            code='TJ-MODE-1',
            size_mode='template',
            size_template_id=str(tpl.id),
            size_labels=tpl.size_labels,
            prosjyot='',
            **{'size-0': '30', 'size-1': '0', 'size-2': '40', 'size-3': ''},
        ))
        item = order.items.get(article_code='TJ-MODE-1')
        self.assertEqual(item.size_template, tpl)
        self.assertEqual(item.size_list, ['110', '122'])

        # Yangi artikul ochilganda oxirgi artikulning shabloni avtomatik tanlanadi
        new_get = self.client.get(reverse('managers_new:article_create', args=[order.id]))
        self.assertEqual(new_get.context['size_mode'], 'template')
        self.assertEqual(new_get.context['selected_template_id'], tpl.id)

        # Qo'lda rejimda tahrir qilinganda size_template tozalanadi va faqat >0 saqlanadi
        self.client.post(reverse('managers_new:article_edit', args=[order.id, item.id]), self.article_data(
            code='TJ-MODE-1',
            size_mode='manual',
            size_template_id='',
            size_labels='92, 98, 104',
            prosjyot='',
            **{'size-0': '15', 'size-1': '0', 'size-2': '25'},
        ))
        item.refresh_from_db()
        self.assertIsNone(item.size_template)
        self.assertEqual(item.size_list, ['92', '104'])
        self.assertEqual(item.quantity, 40)

    def test_zeroing_cut_size_is_rejected(self):
        tpl = SizeTemplate.objects.create(name='Kroy himoya', size_labels='S, M, L', sort_order=30)
        order = self.create_order('DM-CUT-LOCK')
        self.client.post(reverse('managers_new:article_create', args=[order.id]), self.article_data(
            code='TJ-CUT-1',
            size_mode='template',
            size_template_id=str(tpl.id),
            size_labels='S, M, L',
            prosjyot='',
            **{'size-0': '50', 'size-1': '50', 'size-2': '50'},
        ))
        item = order.items.get(article_code='TJ-CUT-1')
        size_m = item.sizes.get(size_name='M')
        batch = CuttingBatch.objects.create(order_item=item, batch_number=1)
        CuttingBatchItem.objects.create(batch=batch, order_item_size=size_m, quantity=10)

        # M razmerini 0 qilib olib tashlashga urinish rad etilishi kerak (superadmin kirsa ham)
        self.client.force_login(self.admin)
        self.client.post(reverse('managers_new:article_edit', args=[order.id, item.id]), self.article_data(
            code='TJ-CUT-1',
            size_mode='template',
            size_template_id=str(tpl.id),
            size_labels='S, M, L',
            prosjyot='',
            **{'size-0': '50', 'size-1': '0', 'size-2': '50'},
        ))
        item.refresh_from_db()
        self.assertEqual(item.size_list, ['S', 'M', 'L'])
        self.assertTrue(item.sizes.filter(size_name='M').exists())

    def test_comment_size_codes_and_styled_excel_exports(self):
        # Bo'sh zakaz (0 artikul) eksporti xatosiz ishlashi kerak
        empty_order = self.create_order('DM-EMPTY')
        for url_name in ('managers_new:export_order_list', 'managers_new:export_fabric_order'):
            empty_res = self.client.get(reverse(url_name, args=[empty_order.id]))
            self.assertEqual(empty_res.status_code, 200)
            openpyxl.load_workbook(io.BytesIO(empty_res.content))

        order = self.create_order('DM-STYLE')
        comment_text = "Rezinka 3 sm tikiladi!\nOPP paketga alohida solinadi."
        res = self.add_article(
            order,
            code='TJ-STY-01',
            comment=comment_text,
            print_image=image_upload('print.png'),
            **{
                'size-sub-0': 'TJ-STY-01', 'size-barcode-0': '4650736021600',
                'size-sub-1': 'TJ-STY-01', 'size-barcode-1': '4650736021594',
                'size-sub-2': 'TJ-STY-01', 'size-barcode-2': '4650736021587',
            },
        )
        self.assertEqual(res.status_code, 302)
        item = order.items.get(article_code='TJ-STY-01')
        self.assertEqual(item.comment, comment_text.strip())
        self.assertEqual(item.sizes.get(size_name='S (46)').sub_article, 'TJ-STY-01')
        self.assertEqual(item.sizes.get(size_name='S (46)').barcode, '4650736021600')

        # Tahrirlash sahifasi va order_detail da ko'rinishi
        edit_get = self.client.get(reverse('managers_new:article_edit', args=[order.id, item.id]))
        self.assertTrue(edit_get.context['has_size_codes'])
        self.assertContains(edit_get, '4650736021600')
        detail = self.client.get(reverse('managers_new:order_detail', args=[order.id]))
        self.assertContains(detail, '4650736021600')
        self.assertContains(detail, 'Rezinka 3 sm tikiladi!')

        # Tahrirda saqlanib qolishi va yangilanishi
        self.client.post(
            reverse('managers_new:article_edit', args=[order.id, item.id]),
            self.article_data(
                code='TJ-STY-01',
                comment='Yangilangan izoh',
                **{
                    'size-sub-0': 'TJ-STY-01-S', 'size-barcode-0': '4650736021617',
                    'size-sub-1': 'TJ-STY-01-M', 'size-barcode-1': '4650736021594',
                    'size-sub-2': 'TJ-STY-01-L', 'size-barcode-2': '4650736021587',
                },
            ),
        )
        item.refresh_from_db()
        self.assertEqual(item.comment, 'Yangilangan izoh')
        self.assertEqual(item.sizes.get(size_name='S (46)').sub_article, 'TJ-STY-01-S')
        self.assertEqual(item.sizes.get(size_name='S (46)').barcode, '4650736021617')

        # 1) Zakaz list Excel tekshiruvlari
        order_xls = self.client.get(reverse('managers_new:export_order_list', args=[order.id]))
        self.assertEqual(order_xls.status_code, 200)
        ws_o = openpyxl.load_workbook(io.BytesIO(order_xls.content)).active
        self.assertIn('A1:C1', [str(r) for r in ws_o.merged_cells.ranges])
        self.assertEqual(ws_o['B4'].value, 'TJ-STY-01')
        self.assertEqual(ws_o['B4'].alignment.textRotation, 90)
        self.assertEqual(ws_o['B4'].fill.fgColor.rgb[-6:], '92D050')
        # Merged katakning pastki kataklarida ham chegara bo'lishi kerak
        self.assertEqual(ws_o['B5'].border.left.style, 'thin')
        self.assertEqual(ws_o['B5'].border.right.style, 'thin')
        # Mato jadvalida Просчет % ustuni va I5 da SUM formula
        self.assertEqual(ws_o['E6'].value, 'Просчет %')
        self.assertEqual(ws_o['I5'].value, '=SUM(I7:I8)')
        # Rasmlar (model + pechat)
        self.assertGreaterEqual(len(ws_o._images), 2)
        # Kommentariy va Subartikul / ШК qatorlari
        all_texts = [ws_o.cell(r, c).value for r in range(1, ws_o.max_row + 1) for c in range(1, ws_o.max_column + 1)]
        self.assertIn('КОММЕНТАРИЙ', all_texts)
        self.assertIn('Yangilangan izoh', all_texts)
        sub_row = next(r for r in range(4, ws_o.max_row + 1) if ws_o.cell(r, 11).value == 'Артикул:')
        bc_row = next(r for r in range(4, ws_o.max_row + 1) if ws_o.cell(r, 11).value == 'ШК:')
        self.assertEqual(ws_o.cell(sub_row, 12).value, 'TJ-STY-01-S')
        self.assertEqual(ws_o.cell(bc_row, 12).value, '4650736021617')
        self.assertEqual(ws_o.cell(bc_row, 12).number_format, '@')
        # Chop etish (A4 Landscape fitToWidth=1)
        self.assertEqual(ws_o.page_setup.orientation, ws_o.ORIENTATION_LANDSCAPE)
        self.assertTrue(ws_o.sheet_properties.pageSetUpPr.fitToPage)
        self.assertEqual(ws_o.page_setup.fitToWidth, 1)

        # 2) Mato zakazi Excel tekshiruvlari
        fab_xls = self.client.get(reverse('managers_new:export_fabric_order', args=[order.id]))
        self.assertEqual(fab_xls.status_code, 200)
        ws_f = openpyxl.load_workbook(io.BytesIO(fab_xls.content)).active
        self.assertIn('A1:R1', [str(r) for r in ws_f.merged_cells.ranges])
        self.assertIn('DM-STYLE', ws_f['A1'].value)
        self.assertEqual(ws_f.freeze_panes, 'A6')
        self.assertNotIn("Инспекция датаси", [c.value for c in ws_f[5]])
        # Merged B6:B7 pastki katagida hamda qator ostidagi kataklarda chegara bor
        self.assertEqual(ws_f['B7'].border.left.style, 'thin')
        self.assertEqual(ws_f['B7'].border.right.style, 'thin')
        self.assertEqual(ws_f['H7'].border.bottom.style, 'medium')
        # ИТОГО SUM qatori
        itogo_row = next(r for r in range(6, ws_f.max_row + 1) if ws_f.cell(r, 1).value == 'ИТОГО:')
        self.assertEqual(ws_f.cell(itogo_row, 12).value, '=SUM(L6:L7)')
        self.assertEqual(ws_f.cell(itogo_row, 13).value, '=SUM(M6:M7)')
        self.assertEqual(ws_f.page_setup.orientation, ws_f.ORIENTATION_LANDSCAPE)
        self.assertEqual(ws_f.page_setup.fitToWidth, 1)


@override_settings(MEDIA_ROOT=MEDIA_TMP)
class FabricCategoryAndBatchReceiptTests(TestCase):
    """Asosiy mato / Aksesuar ajratish, bir xil parametrli partiyalarni birlashtirish va sklad qabuli (%)."""

    def setUp(self):
        self.manager = User.objects.create_user(username='mn_fab_mgr', password='x', role=User.Role.MANAGER)
        self.other_mgr = User.objects.create_user(username='mn_fab_other', password='x', role=User.Role.MANAGER)
        self.superadmin = User.objects.create_superuser(username='mn_fab_sa', password='x', role=User.Role.SUPER_ADMIN)
        self.order = Order.objects.create(
            order_number='ORD-FAB-01',
            client_name='Toshkent Test',
            total_quantity=1000,
            is_new_flow=True,
            manager=self.manager,
            status=Order.Status.IN_PROGRESS,
        )
        self.art1 = Article.objects.create(code='M1 · ORD-FAB-01', name='Futbolka')
        self.item1 = OrderItem.objects.create(
            order=self.order, article=self.art1, article_code='M1', quantity=1000, prosjyot=1000,
        )
        # 1) Asosiy mato Suprem: 0.400 kg × 1000 = 400 kg (185 sm, 180 gr, C-01, 100% paxta)
        self.f_main = OrderItemFabric.objects.create(
            order_item=self.item1, fabric_type=OrderItemFabric.FabricType.MAIN,
            name='Suprem', composition='100% paxta', width_cm=185, density_gsm=180,
            color='Qora', factory_color_code='C-01', kg_per_piece=Decimal('0.4000'),
            prosjyot_percent=Decimal('85.00'), raw_percent=Decimal('10'),
        )
        # 2) Aksesuar Beka (10 kg) va Arabeyka (5 kg) — eni, gr/m2, rang kodi, tarkibi bir xil → 415 kg bitta partiya
        self.f_beka = OrderItemFabric.objects.create(
            order_item=self.item1, fabric_type=OrderItemFabric.FabricType.ACCESSORY,
            name='Beka', composition='100% paxta', width_cm=185, density_gsm=180,
            color='Qora', factory_color_code='C-01', kg_per_piece=Decimal('0.0100'),
            prosjyot_percent=Decimal('85.00'), raw_percent=Decimal('10'),
        )
        self.f_arab = OrderItemFabric.objects.create(
            order_item=self.item1, fabric_type=OrderItemFabric.FabricType.ACCESSORY,
            name='Arabeyka', composition=' 100%   paxta ', width_cm=185, density_gsm=180,
            color='Qora', factory_color_code='c-01', kg_per_piece=Decimal('0.0050'),
            prosjyot_percent=Decimal('85.00'), raw_percent=Decimal('10'),
        )
        # 3) Aksesuar Ribana: 240 gr, 120 sm, 95% paxta 5% laykra → alohida partiya (30 kg)
        self.f_ribana = OrderItemFabric.objects.create(
            order_item=self.item1, fabric_type=OrderItemFabric.FabricType.ACCESSORY,
            name='Ribana', composition='95% paxta 5% laykra', width_cm=120, density_gsm=240,
            color='Qora', factory_color_code='C-01', kg_per_piece=Decimal('0.0300'),
            prosjyot_percent=Decimal('85.00'), raw_percent=Decimal('10'),
        )

    def test_article_form_saves_fabric_types_and_creates_two_categories(self):
        draft = Order.objects.create(
            order_number='ORD-FAB-DRAFT', client_name='C', is_new_flow=True,
            manager=self.manager, status=Order.Status.DRAFT,
        )
        self.client.force_login(self.manager)
        res = self.client.post(reverse('managers_new:article_create', args=[draft.id]), {
            'article_code': 'F-01', 'model_name': 'Mayka', 'size_mode': 'manual',
            'size_labels': 'M', 'size-0': '100', 'prosjyot': '100',
            'model_image': image_upload('m.png'),
            'fabric_row': ['0', '1'],
            'fabric-0-fabric_type': 'MAIN', 'fabric-0-name': 'Suprem', 'fabric-0-composition': '100% paxta',
            'fabric-0-width_cm': '185', 'fabric-0-density_gsm': '180', 'fabric-0-factory_color_code': 'BLK',
            'fabric-0-kg_per_piece': '0.200', 'fabric-0-prosjyot_percent': '85', 'fabric-0-raw_percent': '10',
            'fabric-1-fabric_type': 'ACCESSORY', 'fabric-1-name': 'Ribana', 'fabric-1-composition': '95/5',
            'fabric-1-width_cm': '120', 'fabric-1-density_gsm': '240', 'fabric-1-factory_color_code': 'BLK',
            'fabric-1-kg_per_piece': '0.025', 'fabric-1-prosjyot_percent': '85', 'fabric-1-raw_percent': '10',
        })
        self.assertEqual(res.status_code, 302)
        saved = OrderItem.objects.get(order=draft, article_code='F-01')
        self.assertEqual(saved.fabrics.get(name='Suprem').fabric_type, OrderItemFabric.FabricType.MAIN)
        self.assertEqual(saved.fabrics.get(name='Ribana').fabric_type, OrderItemFabric.FabricType.ACCESSORY)

    def test_order_wide_batch_merging_and_incomplete_rows_stay_separate(self):
        # Boshqa artikulda ham xuddi shu parametrli aksesuar bo'lsa o'sha partiyaga qo'shiladi
        art2 = Article.objects.create(code='M2 · ORD-FAB-01', name='Shortik')
        item2 = OrderItem.objects.create(order=self.order, article=art2, article_code='M2', quantity=500, prosjyot=500)
        OrderItemFabric.objects.create(
            order_item=item2, fabric_type=OrderItemFabric.FabricType.ACCESSORY,
            name='Kamarcha', composition='100% paxta', width_cm=185, density_gsm=180,
            color='Qora', factory_color_code='C-01', kg_per_piece=Decimal('0.0100'),  # +5 kg → jami 420 kg
            prosjyot_percent=Decimal('85.00'), raw_percent=Decimal('10'),
        )
        # Eni kiritilmagan qatorlar hech qachon tasodifan birlashmaydi
        OrderItemFabric.objects.create(
            order_item=item2, fabric_type=OrderItemFabric.FabricType.ACCESSORY,
            name='Planka', composition='', width_cm=None, density_gsm=180,
            color='Qora', factory_color_code='C-01', kg_per_piece=Decimal('0.0100'),
            prosjyot_percent=Decimal('85.00'), raw_percent=Decimal('10'),
        )
        OrderItemFabric.objects.create(
            order_item=item2, fabric_type=OrderItemFabric.FabricType.ACCESSORY,
            name='Yoqa', composition='', width_cm=None, density_gsm=180,
            color='Qora', factory_color_code='C-01', kg_per_piece=Decimal('0.0100'),
            prosjyot_percent=Decimal('85.00'), raw_percent=Decimal('10'),
        )

        plan = build_order_fabric_batches(self.order)
        self.assertEqual(plan['summary']['batch_count'], 4)
        self.assertEqual(plan['summary']['merged_batch_count'], 1)
        merged = plan['batches'][0]
        self.assertTrue(merged['is_merged'])
        self.assertEqual(len(merged['parts']), 4)
        self.assertEqual(merged['planned_finished_kg'], Decimal('420.0000'))
        self.assertEqual(merged['article_codes'], ['M1', 'M2'])

    def test_receipt_add_delete_closure_pct_permissions_and_excel_sheet(self):
        plan = build_order_fabric_batches(self.order)
        self.assertEqual(len(plan['batches']), 2)
        suprem_batch = plan['batches'][0]
        self.assertEqual(suprem_batch['planned_finished_kg'], Decimal('415.0000'))

        # Boshqa menejer kira olmaydi (404)
        self.client.force_login(self.other_mgr)
        r_forbid = self.client.post(reverse('managers_new:fabric_receipt_add', args=[self.order.id]), {
            'batch_key': suprem_batch['key'], 'received_kg': '420',
        })
        self.assertEqual(r_forbid.status_code, 404)

        # Zakaz egasi (Jarayonda holatida ham!) 420 kg qabul kiritadi → 101.2%, +5 kg (+1.2%)
        self.client.force_login(self.manager)
        r_add = self.client.post(reverse('managers_new:fabric_receipt_add', args=[self.order.id]), {
            'batch_key': suprem_batch['key'],
            'received_kg': '420',
            'lot_code': 'LOT-42',
            'received_date': '2026-12-08',
            'note': "Bo'yoqxona partiyasi",
        })
        self.assertEqual(r_add.status_code, 302)

        updated = build_order_fabric_batches(self.order)
        b0 = updated['batches'][0]
        self.assertEqual(b0['received_kg'], Decimal('420.00'))
        self.assertEqual(b0['diff_kg'], Decimal('5.0000'))
        self.assertEqual(b0['closure_pct'], Decimal('101.2'))
        self.assertEqual(b0['diff_pct'], Decimal('1.2'))
        self.assertEqual(b0['status'], 'over')
        # Umumiy zakaz bo'yicha: 420 / (415 + 30 = 445) = 94.4%
        self.assertEqual(updated['summary']['planned_finished_kg'], Decimal('445.0000'))
        self.assertEqual(updated['summary']['received_kg'], Decimal('420.00'))
        self.assertEqual(updated['summary']['closure_pct'], Decimal('94.4'))

        # Detail va List sahifalarida foiz ko'rinadi
        detail = self.client.get(reverse('managers_new:order_detail', args=[self.order.id]))
        self.assertContains(detail, '101.2%')
        self.assertContains(detail, '+1.2%')
        self.assertContains(detail, 'Birlashgan (3 qism)')
        # TMO amallari (qabul/o'chirish) menejer sahifasida yo'q — faqat ko'rish
        self.assertNotContains(detail, 'TMO qabul')
        self.assertNotContains(detail, 'openFabricReceiptModal')
        self.assertNotContains(detail, 'fabric-receipts/')
        lst = self.client.get(reverse('managers_new:order_list'))
        self.assertContains(lst, '94.4%')

        # Excel: 1-varaq o'zgarmagan + 2-varaq "Партии (Тайёр мато омбори)"
        xls = self.client.get(reverse('managers_new:export_fabric_order', args=[self.order.id]))
        self.assertEqual(xls.status_code, 200)
        wb = openpyxl.load_workbook(io.BytesIO(xls.content))
        self.assertIn('Партии (Тайёр мато омбори)', wb.sheetnames)
        ws2 = wb['Партии (Тайёр мато омбори)']
        self.assertEqual(ws2['H4'].value, 415.0)
        self.assertEqual(ws2['J4'].value, 420.0)
        self.assertEqual(ws2['L4'].value, '=IF(H4>0,J4/H4,0)')
        self.assertEqual(ws2['L6'].value, '=IF(H6>0,J6/H6,0)')

        # Arxivlangan zakazga menejer qabul kirita olmaydi, superadmin esa kirita oladi
        rec = OrderFabricReceipt.objects.get(order=self.order)
        self.order.status = Order.Status.ARCHIVED
        self.order.save(update_fields=['status'])
        self.client.post(reverse('managers_new:fabric_receipt_delete', args=[self.order.id, rec.id]))
        self.assertTrue(OrderFabricReceipt.objects.filter(id=rec.id).exists())

        # O'chirish (superadmin) va qayta hisoblash
        self.client.force_login(self.superadmin)
        self.client.post(reverse('managers_new:fabric_receipt_delete', args=[self.order.id, rec.id]))
        self.assertFalse(OrderFabricReceipt.objects.filter(id=rec.id).exists())
        self.assertEqual(build_order_fabric_batches(self.order)['summary']['received_kg'], Decimal('0'))

