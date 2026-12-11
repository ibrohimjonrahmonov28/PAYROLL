import io
import re
import base64
import unicodedata
import uuid
import secrets
import string
import functools
from decimal import Decimal
import qrcode
from django.db import models
from django.db.models import Q, F
from django.core.files.base import ContentFile
from django.utils import timezone
from accounts.models import Worker, User


@functools.lru_cache(maxsize=1000)
def _generate_qr_data_uri(data_str: str, box_size: int = 8, border: int = 1) -> str:
    """
    Xotirada (RAM) LRU-keshlangan Base64 QR-kod.
    Bir xil kod takror hisoblanmaydi (0 CPU overhead).
    """
    qr = qrcode.QRCode(
        version=1,
        error_correction=qrcode.constants.ERROR_CORRECT_M,
        box_size=box_size,
        border=border,
    )
    qr.add_data(data_str)
    qr.make(fit=True)
    img = qr.make_image(fill_color="black", back_color="white")
    buf = io.BytesIO()
    img.save(buf, format='PNG')
    b64 = base64.b64encode(buf.getvalue()).decode('ascii')
    return f"data:image/png;base64,{b64}"


class Customer(models.Model):
    name = models.CharField(max_length=200, unique=True, verbose_name="Zakazchi (Mijoz) nomi")
    code = models.CharField(max_length=50, blank=True, verbose_name="Kodi / Qisqartmasi")
    phone_number = models.CharField(max_length=50, blank=True, verbose_name="Telefon raqami")
    address = models.CharField(max_length=255, blank=True, verbose_name="Manzili")
    description = models.TextField(blank=True, verbose_name="Tavsif / Izoh")
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        verbose_name = "Zakazchi (Mijoz)"
        verbose_name_plural = "Zakazchilar (Mijozlar)"
        ordering = ['name']

    def __str__(self):
        return self.name


class ProductModel(models.Model):
    name = models.CharField(max_length=200, verbose_name="Model nomi")
    code = models.CharField(max_length=50, unique=True, verbose_name="Model kodi")
    description = models.TextField(blank=True, verbose_name="Tavsif")
    daily_norm = models.PositiveIntegerField(default=1000, verbose_name="Kunlik norma (ball / dona)")
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        verbose_name = "Model"
        verbose_name_plural = "Modellar"
        ordering = ['code']

    @property
    def total_unit_rate(self):
        return sum(mo.price_per_unit for mo in self.model_operations.all())

    def sync_operations_to_articles(self):
        """Modeldagi barcha operatsiyalarni unga tegishli barcha artikullarga sinxronlash"""
        for art in self.articles.all():
            art.sync_operations_from_model()

    def __str__(self):
        return f"{self.code} - {self.name}"


class Article(models.Model):
    model = models.ForeignKey(
        ProductModel,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name='articles',
        verbose_name="Tegishli Model"
    )
    operation_group = models.ForeignKey(
        'OperationGroup',
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name='articles',
        verbose_name="Operatsiyalar Guruhi (Shablon)"
    )
    code = models.CharField(max_length=50, unique=True, verbose_name="Artikul kodi")
    name = models.CharField(max_length=200, verbose_name="Artikul nomi / Rangi")
    image = models.ImageField(upload_to='articles/%Y/%m/', null=True, blank=True, verbose_name="Model rasmi")
    description = models.TextField(blank=True, verbose_name="Tavsif")
    daily_norm = models.PositiveIntegerField(default=1000, verbose_name="Kunlik norma (ball / shartli dona)")
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        verbose_name = "Artikul"
        verbose_name_plural = "Artikullar"
        ordering = ['code']

    @property
    def total_unit_rate(self):
        return sum(ao.price_per_unit for ao in self.article_operations.all())

    def sync_operations_from_group(self, sync_unscanned_boxes=False):
        """Guruhga tegishli barcha operatsiyalarni ushbu artikulga biriktirish / yangilash va ortiqchalarini tozalash"""
        if not self.operation_group:
            return

        group_items = list(self.operation_group.items.select_related('operation').all().order_by('sequence', 'id'))
        keep_op_ids = set()

        for item in group_items:
            keep_op_ids.add(item.operation_id)
            ao = self.article_operations.filter(operation=item.operation).first()
            if ao:
                ao.price_per_unit = item.price_per_unit
                ao.sequence = item.sequence
                ao.difficulty = item.difficulty
                ao.is_active = item.is_active
                ao.save()
            else:
                ao = ArticleOperation.objects.create(
                    article=self,
                    operation=item.operation,
                    price_per_unit=item.price_per_unit,
                    sequence=item.sequence,
                    difficulty=item.difficulty,
                    is_active=item.is_active
                )

            # Agar operatsiya to'xtatilgan bo'lsa (is_active=False), uning skanerlanmagan biletlarini bekor qilish:
            if not item.is_active:
                ao.tickets.filter(status=Ticket.Status.PENDING).update(status=Ticket.Status.CANCELLED)
            else:
                # Agar narx o'zgargan bo'lsa, mavjud PENDING biletlarning narxini yangilaymiz (KODLARI DAXLSIZ!)
                # Narxi allaqachon to'g'ri biletlar qayta yozilmaydi (chop etishda har quti uchun chaqiriladi).
                ao.tickets.filter(status=Ticket.Status.PENDING).exclude(
                    price_per_unit=item.price_per_unit,
                    total_amount=F('quantity') * item.price_per_unit
                ).update(
                    price_per_unit=item.price_per_unit,
                    total_amount=F('quantity') * item.price_per_unit
                )

        # Guruhdan olib tashlangan eski operatsiyalarni tozalash:
        # Biletlari bor operatsiyalarni o'chirmasdan nofaol qilamiz
        obsolete_aos = self.article_operations.exclude(operation_id__in=keep_op_ids)
        for old_ao in obsolete_aos:
            if not old_ao.tickets.exists():
                old_ao.delete()
            else:
                old_ao.is_active = False
                old_ao.save(update_fields=['is_active'])
                # Faqat hali chop etilmagan qutilarda bekor qilish
                old_ao.tickets.filter(status=Ticket.Status.PENDING, box__is_printed=False).update(status=Ticket.Status.CANCELLED)

        # Agar maxsus chaqirilsa, biletlari yo'q qutilar uchun yaratish
        if sync_unscanned_boxes:
            self.sync_box_tickets_if_unscanned()

    def sync_box_tickets_if_unscanned(self, order=None):
        """
        Faqat biletlari hali umuman yaratilmagan qutilar uchun biletlarni bir marta yaratish.
        Mavjud biletlari bor qutilar (ayniqsa chop etilganlar) mutlaq daxlsiz qoladi.
        """
        from .services import generate_box_tickets
        boxes_qs = Box.objects.filter(
            Q(article=self) |
            Q(cutting_batch_item__batch__order_item__article=self)
        ).distinct().exclude(status=Box.Status.CANCELLED)
        if order:
            boxes_qs = boxes_qs.filter(order=order)

        for box in boxes_qs:
            # Agar qutida biletlar allaqachon mavjud bo'lsa, unga TEGILMAYDI!
            if not box.tickets.exists():
                generate_box_tickets(box)

    def sync_operations_from_model(self):
        """Modelga tegishli barcha operatsiyalarni ushbu artikulga nusxalash"""
        if not self.model:
            return
        for m_op in self.model.model_operations.all():
            ArticleOperation.objects.update_or_create(
                article=self,
                operation=m_op.operation,
                defaults={
                    'price_per_unit': m_op.price_per_unit,
                    'sequence': m_op.sequence,
                    'difficulty': m_op.difficulty,
                }
            )

    def save(self, *args, **kwargs):
        is_new = self.pk is None
        if self.model and (not self.daily_norm or self.daily_norm == 1000):
            if self.model.daily_norm:
                self.daily_norm = self.model.daily_norm
        super().save(*args, **kwargs)
        if is_new and self.model:
            self.sync_operations_from_model()
        if self.operation_group:
            self.sync_operations_from_group()

    def __str__(self):
        if self.model:
            return f"[{self.model.name}] {self.code} - {self.name}"
        return f"{self.code} - {self.name}"


class Operation(models.Model):
    code = models.CharField(max_length=50, unique=True, verbose_name="Operatsiya kodi")
    name = models.CharField(max_length=200, verbose_name="Operatsiya nomi")
    description = models.TextField(blank=True, verbose_name="Tavsif")
    default_difficulty = models.FloatField(default=1.0, verbose_name="Standart qiyinlik koeffitsienti")
    order_number = models.PositiveIntegerField(default=1, verbose_name="Standart tartib raqami")

    class Meta:
        verbose_name = "Operatsiya"
        verbose_name_plural = "Operatsiyalar katalogi"
        ordering = ['order_number', 'code']

    @property
    def default_difficulty_display(self):
        if self.default_difficulty is None:
            return "1"
        try:
            val = float(self.default_difficulty)
            if val.is_integer():
                return str(int(val))
            return f"{val:g}"
        except Exception:
            return str(self.default_difficulty)

    def save(self, *args, **kwargs):
        base_code = (self.code.strip() if self.code and self.code.strip() else self.name.strip()).upper()[:50]
        if not base_code:
            base_code = "OP"
        final_code = base_code
        counter = 1
        qs = Operation.objects.filter(code=final_code)
        if self.pk:
            qs = qs.exclude(pk=self.pk)
        while qs.exists():
            suffix = f" {counter}"
            final_code = f"{base_code[:50-len(suffix)]}{suffix}"
            counter += 1
            qs = Operation.objects.filter(code=final_code)
            if self.pk:
                qs = qs.exclude(pk=self.pk)
        self.code = final_code
        super().save(*args, **kwargs)

    def __str__(self):
        return f"{self.code} - {self.name}"


class ProductModelOperation(models.Model):
    model = models.ForeignKey(ProductModel, on_delete=models.CASCADE, related_name='model_operations', verbose_name="Model")
    operation = models.ForeignKey(Operation, on_delete=models.CASCADE, related_name='operation_models', verbose_name="Operatsiya")
    price_per_unit = models.DecimalField(
        max_digits=12, 
        decimal_places=2, 
        default=Decimal('0.00'),
        verbose_name="Dona narxi (UZS)"
    )
    sequence = models.PositiveIntegerField(default=1, verbose_name="Ketma-ketlik tartibi")
    difficulty = models.FloatField(default=1.0, verbose_name="Qiyinlik darajasi / koeffitsienti")
    is_active = models.BooleanField(default=True, db_index=True, verbose_name="Faol / To'xtatilgan")

    class Meta:
        verbose_name = "Model operatsiyasi va narxi"
        verbose_name_plural = "Model operatsiyalari va narxlari"
        unique_together = ('model', 'operation')
        ordering = ['sequence', 'id']

    @property
    def difficulty_display(self):
        if self.difficulty is None:
            return "1"
        try:
            val = float(self.difficulty)
            if val.is_integer():
                return str(int(val))
            return f"{val:g}"
        except Exception:
            return str(self.difficulty)

    def save(self, *args, **kwargs):
        super().save(*args, **kwargs)
        # Modeldagi operatsiya narxi yoki qiyinligi o'zgarganda, ushbu modelga ulangan barcha artikullardagi
        # ArticleOperation larni yangilash (bu o'z navbatida barcha biletlarni qayta hisoblaydi)
        for art in self.model.articles.all():
            ao = ArticleOperation.objects.filter(article=art, operation=self.operation).first()
            if ao:
                ao.price_per_unit = self.price_per_unit
                ao.sequence = self.sequence
                ao.difficulty = self.difficulty
                ao.save()
            else:
                ArticleOperation.objects.create(
                    article=art,
                    operation=self.operation,
                    price_per_unit=self.price_per_unit,
                    sequence=self.sequence,
                    difficulty=self.difficulty
                )

    def __str__(self):
        return f"{self.model.code} -> {self.operation.name} ({self.price_per_unit:,.0f} UZS, Qiyinlik: {self.difficulty_display})"


# Qisqa alias
ModelOperation = ProductModelOperation


class OperationGroup(models.Model):
    name = models.CharField(max_length=200, unique=True, verbose_name="Guruh nomi / Shablon nomi")
    description = models.TextField(blank=True, verbose_name="Tavsif")
    created_at = models.DateTimeField(auto_now_add=True)

    # Beta qadoqlash tartibi (egasi talabi 2026-11-14): shablonga belgi qo'yiladi. Qutidagi mavjud CONTROL stikeri
    # "OTK Control/Taxlov" ishi bo'ladi — narxi va qiyinligi shu yerda (sariq qator, doim oxirida). Bu operatsiya
    # artikul operatsiyalariga QO'SHILMAYDI: aks holda har qutiga yangi stiker yaratilardi (oltin qoida).
    # Faqat belgi birinchi yoqilgandan (beta_since) keyin yaratilgan qutilar yangi tartibda ishlaydi.
    is_beta = models.BooleanField(default=False, db_index=True, verbose_name="Beta qadoqlash tartibi")
    beta_since = models.DateTimeField(null=True, blank=True, verbose_name="Beta yoqilgan vaqt")
    taxlov_price = models.DecimalField(max_digits=12, decimal_places=2, default=Decimal('1.00'),
                                       verbose_name="OTK Control/Taxlov narxi (dona)")
    taxlov_difficulty = models.FloatField(default=1.0, verbose_name="OTK Control/Taxlov qiyinligi")

    class Meta:
        verbose_name = "Operatsiyalar guruhi"
        verbose_name_plural = "Operatsiyalar guruhlari"
        ordering = ['name']

    @property
    def total_unit_rate(self):
        return sum((item.price_per_unit or Decimal('0.00')) for item in self.items.all())

    def reorder_items(self, target_item=None, desired_seq=None):
        """
        Guruhdagi operatsiyalar ketma-ketlik tartibini (sequence) to'liq to'g'rilash (1, 2, 3...).
        Agar target_item va desired_seq berilgan bo'lsa:
        - target_item ushbu desired_seq o'rniga qo'yiladi.
        - desired_seq va undan keyingi barcha elementlar 1 tadan pastga suriladi (7 bo'lsa 8, 8 bo'lsa 9...).
        - Hech qanday takroriy (dublikat) tartib raqam yoki oraliqdagi bo'shliq qolmaydi.
        - Guruhga ulangan barcha artikullar bilan sinxronlanadi.
        """
        from django.db import transaction
        with transaction.atomic():
            if target_item and desired_seq is not None:
                try:
                    desired_seq = max(1, int(desired_seq))
                except (ValueError, TypeError):
                    desired_seq = 1

                other_items = list(self.items.exclude(id=target_item.id).order_by('sequence', 'id'))
                target_idx = desired_seq - 1
                if target_idx >= len(other_items):
                    ordered_list = other_items + [target_item]
                else:
                    ordered_list = other_items[:target_idx] + [target_item] + other_items[target_idx:]
            else:
                ordered_list = list(self.items.all().order_by('sequence', 'id'))

            for new_seq, it in enumerate(ordered_list, start=1):
                if it.sequence != new_seq:
                    OperationGroupItem.objects.filter(id=it.id).update(sequence=new_seq)
                    it.sequence = new_seq

        # Ulangan artikullarga yangilangan tartibni sinxronlash
        self.sync_to_articles()

    def sync_to_articles(self):
        """Ushbu guruhga ulangan barcha artikullarga operatsiyalarni sinxronlash"""
        for art in self.articles.all():
            art.sync_operations_from_group()

    def __str__(self):
        return self.name


class OperationGroupItem(models.Model):
    group = models.ForeignKey(OperationGroup, on_delete=models.CASCADE, related_name='items', verbose_name="Guruh")
    operation = models.ForeignKey(Operation, on_delete=models.CASCADE, related_name='group_items', verbose_name="Operatsiya")
    price_per_unit = models.DecimalField(
        max_digits=12,
        decimal_places=2,
        default=Decimal('0.00'),
        verbose_name="Dona narxi (UZS)"
    )
    sequence = models.PositiveIntegerField(default=1, verbose_name="Ketma-ketlik tartibi")
    difficulty = models.FloatField(default=1.0, verbose_name="Qiyinlik darajasi / koeffitsienti")
    is_active = models.BooleanField(default=True, db_index=True, verbose_name="Faol / To'xtatilgan")

    class Meta:
        verbose_name = "Guruh operatsiyasi va narxi"
        verbose_name_plural = "Guruh operatsiyalari va narxlari"
        unique_together = ('group', 'operation')
        ordering = ['sequence', 'id']

    @property
    def difficulty_display(self):
        if self.difficulty is None:
            return "1"
        try:
            val = float(self.difficulty)
            return str(int(val)) if val.is_integer() else f"{val:g}"
        except Exception:
            return str(self.difficulty)

    def save(self, *args, **kwargs):
        super().save(*args, **kwargs)
        # Guruhdagi operatsiya narxi yoki tartibi o'zgarsa, ushbu guruhga ulangan barcha artikullarda
        # to'liq sinxronlash amalga oshiriladi
        for art in self.group.articles.all():
            art.sync_operations_from_group()

    def __str__(self):
        return f"{self.group.name} -> {self.operation.name} ({self.price_per_unit:,.0f} UZS)"


class ArticleOperation(models.Model):
    article = models.ForeignKey(Article, on_delete=models.CASCADE, related_name='article_operations')
    operation = models.ForeignKey(Operation, on_delete=models.CASCADE, related_name='operation_articles')
    price_per_unit = models.DecimalField(
        max_digits=12, 
        decimal_places=2, 
        default=Decimal('0.00'),
        verbose_name="Dona narxi (UZS)"
    )
    sequence = models.PositiveIntegerField(default=1, verbose_name="Ketma-ketlik tartibi")
    difficulty = models.FloatField(default=1.0, verbose_name="Qiyinlik darajasi / koeffitsienti")
    is_active = models.BooleanField(default=True, db_index=True, verbose_name="Faol / To'xtatilgan")

    class Meta:
        verbose_name = "Artikul operatsiyasi va narxi"
        verbose_name_plural = "Artikul operatsiyalari va narxlari"
        unique_together = ('article', 'operation')
        ordering = ['sequence', 'id']

    @property
    def difficulty_display(self):
        if self.difficulty is None:
            return "1"
        try:
            val = float(self.difficulty)
            if val.is_integer():
                return str(int(val))
            return f"{val:g}"
        except Exception:
            return str(self.difficulty)

    def set_active(self, is_active: bool):
        """Operatsiyani to'xtatish yoki qayta yoqish va uning biletlarini sinxronlash"""
        self.is_active = is_active
        self.save(update_fields=['is_active'])
        if not is_active:
            self.tickets.filter(status=Ticket.Status.PENDING).update(status=Ticket.Status.CANCELLED)
        else:
            self.tickets.filter(status=Ticket.Status.CANCELLED, box__status=Box.Status.CREATED).update(status=Ticket.Status.PENDING)

    def sync_price_to_tickets(self):
        """
        Operatsiya narxi o'zgarganda faqat MUZLATILMAGAN (is_frozen=False)
        biletlarning (joriy oy va hali yopilmagan o'tgan oydagi faol biletlar)
        dona narxi va umumiy summasini avtomatik yangilash.
        Muzlatilgan (is_frozen=True) biletlar daxlsiz qoladi.
        Narxi va summasi allaqachon to'g'ri biletlar qayta yozilmaydi (yakuniy natija bir xil,
        bazaga behuda yozish yo'q). Qaytaradi: haqiqatan yangilangan biletlar soni.
        """
        from django.db.models import F
        return self.tickets.filter(is_frozen=False).exclude(
            price_per_unit=self.price_per_unit,
            total_amount=F('quantity') * self.price_per_unit
        ).update(
            price_per_unit=self.price_per_unit,
            total_amount=F('quantity') * self.price_per_unit
        )

    # Eskiroq kodlar bilan moslik uchun alias:
    sync_price_to_unfrozen_tickets = sync_price_to_tickets

    def save(self, *args, **kwargs):
        super().save(*args, **kwargs)
        self.sync_price_to_tickets()

    def __str__(self):
        return f"{self.article.code} -> {self.operation.name} ({self.price_per_unit:,.0f} UZS, Qiyinlik: {self.difficulty_display})"


class Order(models.Model):
    class Status(models.TextChoices):
        DRAFT = 'DRAFT', 'Tayyorlanmoqda'
        IN_PROGRESS = 'IN_PROGRESS', 'Jarayonda'
        COMPLETED = 'COMPLETED', 'Tugatildi'
        ARCHIVED = 'ARCHIVED', 'Arxivlandi'
        CANCELLED = 'CANCELLED', 'Bekor qilindi'
        # Managerlar NEW zakazlari uchun (egasi talabi 2026-11-11)
        CONFIRMED = 'CONFIRMED', 'Tasdiqlandi'
        IN_CUTTING = 'IN_CUTTING', 'Kroyda'
        IN_SEWING = 'IN_SEWING', 'Tikuvda'

    order_number = models.CharField(max_length=50, unique=True, db_index=True, verbose_name="Buyurtma raqami")
    customer = models.ForeignKey(
        Customer,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name='orders',
        verbose_name="Zakazchi (Mijoz)"
    )
    article = models.ForeignKey(Article, on_delete=models.PROTECT, null=True, blank=True, related_name='orders', verbose_name="Asosiy Model (Artikul)")
    total_quantity = models.PositiveIntegerField(default=0, verbose_name="Jami reja miqdori (dona)")
    client_name = models.CharField(max_length=200, blank=True, verbose_name="Buyurtmachi")
    status = models.CharField(max_length=20, choices=Status.choices, default=Status.IN_PROGRESS, verbose_name="Holati")
    deadline = models.DateField(null=True, blank=True, verbose_name="Muddat")
    created_at = models.DateTimeField(auto_now_add=True)

    # Managerlar NEW (/managers-new/): test davrida bu zakazlar eski sahifalarda ko'rinmaydi
    is_new_flow = models.BooleanField(default=False, db_index=True, verbose_name="Managerlar NEW zakazi")
    manager = models.ForeignKey(
        User,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name='managed_orders',
        verbose_name="Menejer"
    )
    order_date = models.DateField(null=True, blank=True, verbose_name="Buyurtma sanasi")
    export_dates = models.CharField(max_length=200, blank=True, verbose_name="Eksport sanalari")
    # Eski maydon: 2026-11-11 dan razmerlar har artikulda alohida (OrderItem.size_labels), bu yerga yozilmaydi
    size_labels = models.CharField(max_length=300, blank=True, verbose_name="Razmerlar (vergul bilan)")
    # Yangi OTK → taxlovchi → qadoqlash tartibi (beta, egasi talabi 2026-11-12): faqat belgilangan zakazlarda ishlaydi
    packing_beta = models.BooleanField(default=False, db_index=True, verbose_name="Yangi qadoqlash tartibi (beta)")
    # Beta faqat yoqilgan vaqtdan (egasi talabi 2026-11-16): bundan oldin OTK dan o'tgan qutilar eski tartibda qoladi
    packing_beta_since = models.DateTimeField(null=True, blank=True, verbose_name="Beta yoqilgan vaqt")
    # Yangi tayyorlov oqimi (egasi talabi 2026-11-25): barcha zakazlar sukut bo'yicha yangi oqimda yuradi
    # (production/meto_flow.py); eski /meto/ oldingi ishlar va zarur bo'lganda alohida pastallar/zakazlar uchun qoladi.
    meto_beta = models.BooleanField(default=True, db_index=True, verbose_name="Yangi tayyorlov oqimi")
    meto_beta_since = models.DateTimeField(null=True, blank=True, verbose_name="Yangi tayyorlov oqimi yoqilgan vaqt")

    class Meta:
        verbose_name = "Buyurtma"
        verbose_name_plural = "Buyurtmalar"
        ordering = ['-created_at']

    @property
    def size_list(self):
        return [s.strip() for s in self.size_labels.split(',') if s.strip()]

    def save(self, *args, **kwargs):
        if self.customer and not self.client_name:
            self.client_name = self.customer.name
        elif self.client_name and not self.customer:
            cust = Customer.objects.filter(name__iexact=self.client_name.strip()).first()
            if cust:
                self.customer = cust
        update_fields = kwargs.get('update_fields')
        if self.meto_beta and not self.meto_beta_since and (update_fields is None or 'meto_beta_since' in update_fields):
            self.meto_beta_since = timezone.now()
        super().save(*args, **kwargs)

    @property
    def total_boxes_quantity(self):
        if hasattr(self, 'annotated_total_boxes_qty') and self.annotated_total_boxes_qty is not None:
            return self.annotated_total_boxes_qty
        return sum(b.quantity for b in self.boxes.all())

    @property
    def completed_tickets_count(self):
        if hasattr(self, 'annotated_completed_tickets'):
            return self.annotated_completed_tickets
        return Ticket.objects.filter(box__order=self, status=Ticket.Status.SCANNED).count()

    @property
    def total_tickets_count(self):
        if hasattr(self, 'annotated_total_tickets'):
            return self.annotated_total_tickets
        return Ticket.objects.filter(box__order=self).count()

    @property
    def progress_percentage(self):
        total = self.total_tickets_count
        if total == 0:
            return 0
        return int((self.completed_tickets_count / total) * 100)

    @property
    def models_count(self):
        count = self.items.count()
        return count if count > 0 else (1 if self.article else 0)

    @property
    def all_models_quantity(self):
        items_sum = self.items.aggregate(s=models.Sum('quantity'))['s']
        if items_sum:
            return items_sum
        return self.total_quantity

    @property
    def total_order_cost(self):
        """Zakaz ichidagi barcha modellar sdelshina fondi summasi"""
        return sum(item.total_cost for item in self.items.all())

    @property
    def average_unit_cost(self):
        total_qty = self.all_models_quantity
        if total_qty and total_qty > 0:
            return Decimal(str(self.total_order_cost)) / Decimal(str(total_qty))
        return Decimal('0.00')

    @property
    def total_operations_count(self):
        return sum(item.article.article_operations.count() for item in self.items.all())

    def __str__(self):
        return f"{self.order_number} ({self.client_name or 'Buyurtma'}) - {self.all_models_quantity} dona"


class SizeTemplate(models.Model):
    """Managerlar NEW: qayta ishlatiladigan razmer shablonlari (masalan, 5 ta razmerdan 4 tasiga son kiritish uchun)."""
    name = models.CharField(max_length=100, unique=True, verbose_name="Shablon nomi")
    size_labels = models.CharField(max_length=300, verbose_name="Razmerlar (vergul bilan)")
    sort_order = models.PositiveSmallIntegerField(default=0, verbose_name="Tartib")
    created_by = models.ForeignKey(
        User,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name='+',
        verbose_name="Yaratgan",
    )
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        verbose_name = "Razmer shabloni"
        verbose_name_plural = "Razmer shablonlari"
        ordering = ['sort_order', 'id']

    @property
    def size_list(self):
        return [s.strip() for s in self.size_labels.split(',') if s.strip()]

    def __str__(self):
        return f"{self.name} ({self.size_labels})"


class OrderItem(models.Model):
    order = models.ForeignKey(Order, on_delete=models.CASCADE, related_name='items', verbose_name="Zakaz")
    article = models.ForeignKey(Article, on_delete=models.CASCADE, related_name='order_items', verbose_name="Model (Artikul)")
    quantity = models.PositiveIntegerField(verbose_name="Soni (dona)")
    norm = models.PositiveIntegerField(default=1000, verbose_name="Model normasi (ball)")
    created_at = models.DateTimeField(auto_now_add=True)

    # Managerlar NEW: menejer yozgan artikul kodi (Article.code = "<kod> · <zakaz raqami>"), Просчет va sanalar
    article_code = models.CharField(max_length=50, blank=True, verbose_name="Artikul kodi (menejer)")
    prosjyot = models.PositiveIntegerField(null=True, blank=True, verbose_name="Просчет (dona)")
    ship_date = models.DateField(null=True, blank=True, verbose_name="Jo'natish sanasi")   # 2026-11-11 dan so'ralmaydi (egasi qarori)
    print_image = models.ImageField(upload_to='orders/prints/%Y/%m/', null=True, blank=True, verbose_name="Pechat rasmi")
    # Razmerlar artikulda (har artikulda har xil bo'lishi mumkin, egasi talabi 2026-11-11), tartibi shu yerda saqlanadi
    size_labels = models.CharField(max_length=300, blank=True, verbose_name="Razmerlar (vergul bilan)")
    size_template = models.ForeignKey(
        SizeTemplate,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name='order_items',
        verbose_name="Razmer shabloni",
    )
    comment = models.TextField(blank=True, default='', verbose_name="Kommentariy (izoh)")

    class Meta:
        verbose_name = "Zakaz Modeli"
        verbose_name_plural = "Zakaz Modellari"
        unique_together = ('order', 'article')

    @property
    def size_list(self):
        return [s.strip() for s in self.size_labels.split(',') if s.strip()]

    def save(self, *args, **kwargs):
        if not self.norm and self.article and getattr(self.article, 'daily_norm', None):
            self.norm = self.article.daily_norm
        super().save(*args, **kwargs)

    @property
    def unit_total_rate(self):
        """Bitta dona kiyim uchun barcha operatsiyalar summasi (UZS)"""
        return sum(ao.price_per_unit for ao in self.article.article_operations.all())

    @property
    def total_cost(self):
        """Ushbu model butun partiyasi uchun jami sdelshina fondi (UZS)"""
        return self.quantity * self.unit_total_rate

    @property
    def share_of_order_quantity(self):
        total_qty = self.order.all_models_quantity
        if total_qty and total_qty > 0:
            return round((self.quantity / total_qty) * 100, 1)
        return 0

    @property
    def share_of_order_cost(self):
        total_cost = self.order.total_order_cost
        if total_cost and total_cost > 0:
            return round((self.total_cost / total_cost) * 100, 1)
        return 0

    def get_operations_with_totals(self):
        """Har bir operatsiyani partiya summasi va ulushi bilan qaytarish"""
        ops = self.article.article_operations.select_related('operation').order_by('sequence', 'id')
        unit_rate = self.unit_total_rate
        result = []
        for op in ops:
            total_line_cost = op.price_per_unit * self.quantity
            share_pct = round((op.price_per_unit / unit_rate * 100), 1) if unit_rate > 0 else 0
            t_scanned = Ticket.objects.filter(box__order=self.order, article_operation=op, status=Ticket.Status.SCANNED).count()
            t_total = Ticket.objects.filter(box__order=self.order, article_operation=op).count()
            t_progress = int((t_scanned / t_total * 100)) if t_total > 0 else 0
            
            result.append({
                'ao': op,
                'total_line_cost': total_line_cost,
                'share_pct': share_pct,
                'scanned_count': t_scanned,
                'total_count': t_total,
                'progress': t_progress
            })
        return result

    @property
    def total_planned_quantity(self):
        if self.sizes.exists():
            return sum(s.planned_quantity for s in self.sizes.all())
        return self.quantity

    @property
    def total_cut_quantity(self):
        if self.sizes.exists():
            return sum(s.total_cut_quantity for s in self.sizes.all())
        return sum(b.total_quantity for b in self.cutting_batches.all())

    @property
    def overall_cut_percentage(self):
        planned = self.total_planned_quantity
        if planned > 0:
            return round((self.total_cut_quantity / planned) * 100, 1)
        return 0.0

    @property
    def remaining_to_cut_quantity(self):
        return max(0, self.total_planned_quantity - self.total_cut_quantity)

    def __str__(self):
        return f"{self.order.order_number} -> {self.article.code} ({self.quantity} dona)"


class OrderItemSize(models.Model):
    order_item = models.ForeignKey(
        OrderItem,
        on_delete=models.CASCADE,
        related_name='sizes',
        verbose_name="Zakaz Modeli"
    )
    size_name = models.CharField(max_length=50, verbose_name="Razmer (O'lcham)", help_text="Masalan: S, M, L, XL, 38, 40...")
    planned_quantity = models.PositiveIntegerField(default=0, verbose_name="Zakaz Reja Soni")
    sub_article = models.CharField(max_length=64, blank=True, default='', verbose_name="Subartikul")
    barcode = models.CharField(max_length=64, blank=True, default='', verbose_name="Shtrix-kod (ШК)")
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        verbose_name = "Model Razmeri"
        verbose_name_plural = "Model Razmerlari"
        unique_together = ('order_item', 'size_name')
        ordering = ['id']

    @property
    def total_cut_quantity(self):
        """Barcha kesim partiyalarida ushbu razmerdan kesilgan jami dona"""
        return sum(item.quantity for item in self.cutting_items.all())

    @property
    def cut_percentage(self):
        """Kesilish foizi (Rejaga nisbatan)"""
        if self.planned_quantity and self.planned_quantity > 0:
            return round((self.total_cut_quantity / self.planned_quantity) * 100, 1)
        return 0.0

    @property
    def total_real_quantity(self):
        """Meto tasdiqlagan haqiqiy donalar soni"""
        return sum(
            it.real_quantity for it in self.cutting_items.filter(
                real_quantity__isnull=False
            )
        )

    @property
    def remaining_to_cut_quantity(self):
        """Hali kesilishi kerak bo'lgan qoldiq reja"""
        return max(0, self.planned_quantity - self.total_cut_quantity)

    @property
    def excess_cut_quantity(self):
        """Rejadan ortiqcha kesilgan dona"""
        return max(0, self.total_cut_quantity - self.planned_quantity)

    @property
    def boxes_created_qty(self):
        """Ushbu razmer bo'yicha yaratilgan qutilardagi jami dona"""
        return sum(b.quantity for b in self.order_item.order.boxes.filter(
            article=self.order_item.article,
            razmer__iexact=self.size_name
        ))

    @property
    def remaining_to_box_qty(self):
        """Hali quti qilinmagan kesim qoldig'i"""
        base_qty = self.total_real_quantity if self.total_real_quantity > 0 else self.total_cut_quantity
        return max(0, base_qty - self.boxes_created_qty)

    def __str__(self):
        return f"{self.order_item.article.code} [{self.size_name}]: {self.planned_quantity} ta (Kesildi: {self.total_cut_quantity})"


class OrderItemFabric(models.Model):
    """
    Managerlar NEW: artikulning mato qismi (mato zakazi qatori). Rang har bir mato qismida alohida.
    Tayyor mato kg = 1 dona uchun kg × Просчет; xom mato kg = tayyor + xom %.
    """
    class FabricType(models.TextChoices):
        MAIN = 'MAIN', 'Asosiy mato'
        ACCESSORY = 'ACCESSORY', 'Aksesuar'

    order_item = models.ForeignKey(OrderItem, on_delete=models.CASCADE, related_name='fabrics', verbose_name="Zakaz modeli")
    fabric_type = models.CharField(
        max_length=12,
        choices=FabricType.choices,
        default=FabricType.MAIN,
        db_index=True,
        verbose_name="Mato turi",
    )
    name = models.CharField(max_length=120, verbose_name="Mato nomi")
    composition = models.CharField(max_length=150, blank=True, verbose_name="Tarkibi")
    width_cm = models.PositiveIntegerField(null=True, blank=True, verbose_name="Eni (sm)")
    density_gsm = models.PositiveIntegerField(null=True, blank=True, verbose_name="Gr/m2")
    color = models.CharField(max_length=120, blank=True, verbose_name="Rang (nomi va Pantone)")
    factory_color_code = models.CharField(max_length=60, blank=True, verbose_name="Fabrika rang kodi")
    kg_per_piece = models.DecimalField(max_digits=8, decimal_places=4, verbose_name="1 dona uchun kg")
    prosjyot_percent = models.DecimalField(max_digits=6, decimal_places=2, verbose_name="Prosjyot %")
    raw_percent = models.DecimalField(max_digits=5, decimal_places=2, default=Decimal('10'), verbose_name="Xom mato %")
    export_date = models.DateField(null=True, blank=True, verbose_name="Eksport sanasi")
    lab_card_image = models.ImageField(upload_to='orders/lab_cards/%Y/%m/', null=True, blank=True, verbose_name="Laboratoriya rang kartasi")
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        verbose_name = "Mato qismi"
        verbose_name_plural = "Mato qismlari"
        ordering = ['id']

    @property
    def finished_kg(self):
        return (self.kg_per_piece or Decimal('0')) * (self.order_item.prosjyot or 0)

    @property
    def raw_kg(self):
        return self.finished_kg * (1 + (self.raw_percent or Decimal('0')) / 100)

    def __str__(self):
        return f"{self.order_item.article.code}: {self.name} ({self.color})"


class OrderFabricReceipt(models.Model):
    """
    Managerlar NEW / Mato skladi (TMO): zakaz ichidagi bir xil (eni + gr/m2 + rang kodi + tarkibi)
    bo'yoqxona partiyasi bo'yicha skladda qabul qilingan haqiqiy mato (kg).
    """
    order = models.ForeignKey(Order, on_delete=models.CASCADE, related_name='fabric_receipts', verbose_name="Zakaz")
    batch_key = models.CharField(max_length=320, db_index=True, verbose_name="Partiya kaliti")
    batch_label = models.CharField(max_length=250, blank=True, verbose_name="Partiya nomi")
    received_kg = models.DecimalField(max_digits=10, decimal_places=2, verbose_name="Qabul qilingan (kg)")
    lot_code = models.CharField(max_length=100, blank=True, verbose_name="Partiya / Rulon raqami")
    received_date = models.DateField(default=timezone.localdate, verbose_name="Qabul sanasi")
    note = models.CharField(max_length=250, blank=True, verbose_name="Izoh")
    received_by = models.ForeignKey(
        User,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name='+',
        verbose_name="Qabul qilgan",
    )
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        verbose_name = "Tayyor mato ombori qabuli"
        verbose_name_plural = "Tayyor mato ombori qabullari"
        ordering = ['-received_date', '-id']

    def __str__(self):
        return f"{self.order.order_number}: {self.batch_label or self.batch_key} — {self.received_kg} kg"


class TmoBalance(models.Model):
    """
    TMO ichidagi "Boshqa balans" guruhlari (Ostatka, Namuna va sklad masteri yaratadigan erkin balanslar).
    Asosiy zakaz alohida turadi; boshqa balanslar faqat qoldig'i 0 bo'lsagina o'chirilishi mumkin.
    """
    class ColorTheme(models.TextChoices):
        AMBER = 'amber', 'Sariq (Ostatka)'
        PURPLE = 'purple', 'Binafsha (Namuna)'
        INDIGO = 'indigo', "Ko'k-binafsha"
        EMERALD = 'emerald', 'Yashil'
        TEAL = 'teal', 'Moviy'
        ROSE = 'rose', 'Qizil'
        SLATE = 'slate', 'Kulrang'

    _BADGE_CLASSES = {
        'amber': 'bg-amber-500/15 text-amber-300 border-amber-500/30',
        'purple': 'bg-purple-500/15 text-purple-300 border-purple-500/30',
        'emerald': 'bg-emerald-500/15 text-emerald-300 border-emerald-500/30',
        'teal': 'bg-teal-500/15 text-teal-300 border-teal-500/30',
        'rose': 'bg-rose-500/15 text-rose-300 border-rose-500/30',
        'slate': 'bg-slate-700/60 text-slate-200 border-slate-600',
        'indigo': 'bg-indigo-500/15 text-indigo-300 border-indigo-500/30',
    }

    name = models.CharField(max_length=120, verbose_name="Balans nomi")
    code = models.CharField(max_length=50, unique=True, db_index=True, verbose_name="Kodi")
    description = models.CharField(max_length=250, blank=True, verbose_name="Izoh")
    color_theme = models.CharField(
        max_length=20,
        choices=ColorTheme.choices,
        default=ColorTheme.INDIGO,
        verbose_name="Rangi",
    )
    is_system = models.BooleanField(default=False, verbose_name="Tizim balansi")
    is_active = models.BooleanField(default=True, db_index=True, verbose_name="Faol")
    created_by = models.ForeignKey(
        User,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name='+',
        verbose_name="Yaratgan",
    )
    created_at = models.DateTimeField(auto_now_add=True)
    deleted_at = models.DateTimeField(null=True, blank=True, verbose_name="O'chirilgan vaqt")

    class Meta:
        verbose_name = "TMO balansi"
        verbose_name_plural = "TMO balanslari"
        ordering = ['-is_system', 'id']

    @property
    def badge_classes(self):
        return self._BADGE_CLASSES.get(self.color_theme, self._BADGE_CLASSES['indigo'])

    def __str__(self):
        return self.name


class TmoLot(models.Model):
    """
    Tayyor mato ombori (TMO) partiyasi (barkas).
    2 oqimda keladi: zakazlar bo'yicha (Asosiy zakaz / Boshqa balans) yoki Boshqa balans (Ostatka / Namuna / Erkin balans) uchun.
    Bitta partiya ichida Asosiy mato va alohida Aksesuar qatorlari (TmoLotLine) birlashadi.
    """
    class Stream(models.TextChoices):
        ORDER = 'ORDER', "Zakazlar bo'yicha"
        LEFTOVER = 'LEFTOVER', 'Boshqa balans'

    class BalanceType(models.TextChoices):
        MAIN_ORDER = 'MAIN_ORDER', 'Asosiy zakaz'
        SAMPLE = 'SAMPLE', 'Namuna'
        LEFTOVER = 'LEFTOVER', 'Ostatka'
        CUSTOM = 'CUSTOM', 'Boshqa balans'

    class Source(models.TextChoices):
        DYE_HOUSE = 'DYE_HOUSE', "Bo'yoqxona (Barkas)"
        PURCHASE = 'PURCHASE', "Ko'chadan sotib olingan"
        INITIAL_STOCK = 'INITIAL_STOCK', "Boshlang'ich qoldiq"
        DEPARTMENT_RETURN = 'DEPARTMENT_RETURN', "Bo'limdan qaytgan"
        ORDER_TRANSFER = 'ORDER_TRANSFER', "Zakazdan ostatkaga o'tkazilgan"

    order = models.ForeignKey(
        Order,
        on_delete=models.CASCADE,
        null=True,
        blank=True,
        related_name='tmo_lots',
        verbose_name="Zakaz",
    )
    lot_code = models.CharField(max_length=100, db_index=True, verbose_name="Partiya / Barkas raqami")
    stream = models.CharField(max_length=12, choices=Stream.choices, default=Stream.ORDER, db_index=True, verbose_name="Oqim")
    balance_type = models.CharField(
        max_length=16,
        choices=BalanceType.choices,
        default=BalanceType.MAIN_ORDER,
        db_index=True,
        verbose_name="Tushish balansi",
    )
    custom_balance = models.ForeignKey(
        TmoBalance,
        on_delete=models.PROTECT,
        null=True,
        blank=True,
        related_name='lots',
        verbose_name="Boshqa balans",
    )
    source = models.CharField(
        max_length=24,
        choices=Source.choices,
        default=Source.DYE_HOUSE,
        db_index=True,
        verbose_name="Manba",
    )
    supplier_name = models.CharField(max_length=150, blank=True, verbose_name="Bo'yoqxona / Yetkazib beruvchi")
    received_date = models.DateField(default=timezone.localdate, db_index=True, verbose_name="Qabul sanasi")
    note = models.CharField(max_length=300, blank=True, verbose_name="Izoh")
    created_by = models.ForeignKey(
        User,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name='+',
        verbose_name="Qabul qilgan",
    )
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        verbose_name = "TMO partiyasi"
        verbose_name_plural = "TMO partiyalari"
        ordering = ['-received_date', '-id']

    @property
    def balance_label(self):
        if self.custom_balance_id:
            return self.custom_balance.name
        return self.get_balance_type_display()

    @property
    def balance_badge_classes(self):
        if self.custom_balance_id:
            return self.custom_balance.badge_classes
        if self.balance_type == self.BalanceType.MAIN_ORDER:
            return 'bg-sky-500/15 text-sky-300 border-sky-500/30'
        if self.balance_type == self.BalanceType.SAMPLE:
            return 'bg-purple-500/15 text-purple-300 border-purple-500/30'
        return 'bg-amber-500/15 text-amber-300 border-amber-500/30'

    def __str__(self):
        prefix = self.order.order_number if self.order_id else self.balance_label
        return f"{prefix} · {self.lot_code}"


class TmoLotLine(models.Model):
    """
    TMO partiyasi ichidagi alohida mato qatori (masalan: Asosiy Suprem, Aksesuar Ribana, Beka va h.k.).
    2 ta gramaj va 3 ta en o'lchovi kiritilmaguncha Kesimga berib bo'lmaydi.
    """
    lot = models.ForeignKey(TmoLot, on_delete=models.CASCADE, related_name='lines', verbose_name="TMO partiyasi")
    order_item = models.ForeignKey(
        OrderItem,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name='tmo_lines',
        verbose_name="Zakaz artikuli",
    )
    batch_key = models.CharField(max_length=320, blank=True, db_index=True, verbose_name="Zakaz partiya kaliti")
    fabric_type = models.CharField(
        max_length=12,
        choices=OrderItemFabric.FabricType.choices,
        default=OrderItemFabric.FabricType.MAIN,
        db_index=True,
        verbose_name="Mato turi",
    )
    fabric_name = models.CharField(max_length=160, verbose_name="Mato / Aksesuar nomi")
    color = models.CharField(max_length=120, blank=True, verbose_name="Rang")
    factory_color_code = models.CharField(max_length=60, blank=True, verbose_name="Fabrika rang kodi")
    composition = models.CharField(max_length=150, blank=True, verbose_name="Tarkibi")
    planned_width_cm = models.PositiveIntegerField(null=True, blank=True, verbose_name="Reja eni (sm)")
    planned_gsm = models.PositiveIntegerField(null=True, blank=True, verbose_name="Reja gr/m2")

    received_kg = models.DecimalField(max_digits=10, decimal_places=2, verbose_name="Qabul qilingan (kg)")
    received_rolls = models.PositiveIntegerField(default=0, verbose_name="Qabul qilingan rulon")
    current_kg = models.DecimalField(max_digits=10, decimal_places=2, verbose_name="Ombordagi qoldiq (kg)")
    current_rolls = models.PositiveIntegerField(default=0, verbose_name="Ombordagi rulon")

    gsm_sample_1 = models.DecimalField(max_digits=7, decimal_places=2, null=True, blank=True, verbose_name="Gramaj namuna #1")
    gsm_sample_2 = models.DecimalField(max_digits=7, decimal_places=2, null=True, blank=True, verbose_name="Gramaj namuna #2")
    width_sample_1 = models.DecimalField(max_digits=6, decimal_places=2, null=True, blank=True, verbose_name="En #1 (sm)")
    width_sample_2 = models.DecimalField(max_digits=6, decimal_places=2, null=True, blank=True, verbose_name="En #2 (sm)")
    width_sample_3 = models.DecimalField(max_digits=6, decimal_places=2, null=True, blank=True, verbose_name="En #3 (sm)")
    measured_at = models.DateTimeField(null=True, blank=True, verbose_name="O'lchangan vaqt")
    measured_by = models.ForeignKey(
        User,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name='+',
        verbose_name="O'lchagan",
    )

    order_receipt = models.OneToOneField(
        OrderFabricReceipt,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name='tmo_line',
        verbose_name="Zakaz qabuli",
    )
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        verbose_name = "TMO mato qatori"
        verbose_name_plural = "TMO mato qatorlari"
        ordering = ['lot_id', 'id']

    @property
    def is_measured(self):
        return all(
            v is not None
            for v in (self.gsm_sample_1, self.gsm_sample_2, self.width_sample_1, self.width_sample_2, self.width_sample_3)
        )

    @property
    def avg_gsm(self):
        if self.gsm_sample_1 is None or self.gsm_sample_2 is None:
            return None
        return ((self.gsm_sample_1 + self.gsm_sample_2) / Decimal('2')).quantize(Decimal('0.1'))

    @property
    def avg_width_cm(self):
        if self.width_sample_1 is None or self.width_sample_2 is None or self.width_sample_3 is None:
            return None
        return ((self.width_sample_1 + self.width_sample_2 + self.width_sample_3) / Decimal('3')).quantize(Decimal('0.1'))

    @property
    def min_width_cm(self):
        if self.width_sample_1 is None or self.width_sample_2 is None or self.width_sample_3 is None:
            return None
        return min(self.width_sample_1, self.width_sample_2, self.width_sample_3)

    @property
    def status_code(self):
        if (self.current_kg or Decimal('0')) <= Decimal('0'):
            return 'empty'
        return 'ready' if self.is_measured else 'resting'

    def __str__(self):
        return f"{self.lot.lot_code} · {self.fabric_name} ({self.current_kg} kg)"


class TmoMovement(models.Model):
    """TMO mato qatori bo'yicha harakatlar: kesimga chiqim (2 bosqichli), qaytish, sotuv, namuna, ostatkaga o'tkazish."""
    class Kind(models.TextChoices):
        TO_CUTTING = 'TO_CUTTING', 'Kesimga berildi'
        RETURN_FROM_CUTTING = 'RETURN_FROM_CUTTING', 'Kesimdan qaytdi'
        TO_SALE = 'TO_SALE', 'Sotishga berildi'
        TO_SAMPLE = 'TO_SAMPLE', 'Modelxona / Namunaga'
        TO_LEFTOVER = 'TO_LEFTOVER', "Boshqa balansga o'tkazildi"
        WRITE_OFF = 'WRITE_OFF', 'Hisobdan chiqarildi'

    class Status(models.TextChoices):
        PENDING = 'PENDING', 'Qabul kutilmoqda (Orada)'
        ACCEPTED = 'ACCEPTED', 'Qabul qilingan'
        REJECTED = 'REJECTED', 'Rad etilgan'

    line = models.ForeignKey(TmoLotLine, on_delete=models.CASCADE, related_name='movements', verbose_name="TMO mato qatori")
    kind = models.CharField(max_length=24, choices=Kind.choices, db_index=True, verbose_name="Harakat turi")
    status = models.CharField(max_length=12, choices=Status.choices, default=Status.ACCEPTED, db_index=True, verbose_name="Holati")
    kg = models.DecimalField(max_digits=10, decimal_places=2, verbose_name="Og'irligi (kg)")
    rolls = models.PositiveIntegerField(default=0, verbose_name="Rulon soni")
    target_order = models.ForeignKey(
        Order,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name='+',
        verbose_name="Maqsadli zakaz",
    )
    counterparty = models.CharField(max_length=150, blank=True, verbose_name="Xaridor / Bo'lim")
    note = models.CharField(max_length=300, blank=True, verbose_name="Izoh")
    reject_reason = models.CharField(max_length=300, blank=True, verbose_name="Rad etish sababi")
    target_leftover_line = models.ForeignKey(
        TmoLotLine,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name='+',
        verbose_name="Ostatka qatori",
    )
    created_by = models.ForeignKey(
        User,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name='+',
        verbose_name="Yaratgan",
    )
    created_at = models.DateTimeField(auto_now_add=True, db_index=True)
    resolved_by = models.ForeignKey(
        User,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name='+',
        verbose_name="Tasdiqlagan / Rad etgan",
    )
    resolved_at = models.DateTimeField(null=True, blank=True)

    class Meta:
        verbose_name = "TMO harakati"
        verbose_name_plural = "TMO harakatlari"
        ordering = ['-created_at', '-id']

    def __str__(self):
        return f"{self.get_kind_display()}: {self.line.fabric_name} ({self.kg} kg)"


class OrderChangeLog(models.Model):
    """Managerlar NEW: zakazdagi o'zgarishlar tarixi (kim, qachon, nima)."""
    order = models.ForeignKey(Order, on_delete=models.CASCADE, related_name='change_logs', verbose_name="Zakaz")
    user = models.ForeignKey(User, on_delete=models.SET_NULL, null=True, blank=True, related_name='+', verbose_name="Kim")
    message = models.CharField(max_length=300, verbose_name="O'zgarish")
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        verbose_name = "Zakaz o'zgarishi"
        verbose_name_plural = "Zakaz o'zgarishlari"
        ordering = ['-created_at', '-id']

    def __str__(self):
        return f"{self.order.order_number}: {self.message}"


def generate_unique_waybill_number():
    today_str = timezone.now().strftime('%Y%m')
    prefix = f"YX-{today_str}-"
    last = Waybill.objects.filter(waybill_number__startswith=prefix).order_by('-waybill_number').first()
    if last:
        try:
            num = int(last.waybill_number.split('-')[-1]) + 1
        except Exception:
            num = 1
    else:
        num = 1
    return f"{prefix}{num:04d}"


class Waybill(models.Model):
    class Status(models.TextChoices):
        DRAFT = 'DRAFT', 'Qoralama'
        IN_TRANSIT = 'IN_TRANSIT', 'Yo\'lda (Jo\'natildi)'
        RECEIVED = 'RECEIVED', 'Qabul qilindi'
        REJECTED = 'REJECTED', 'Qaytarildi'

    waybill_number = models.CharField(
        max_length=50,
        unique=True,
        default=generate_unique_waybill_number,
        db_index=True,
        verbose_name="Yuk Xati Raqami"
    )
    source_branch = models.CharField(
        max_length=50,
        default='HQ',
        choices=[('HQ', 'Kosonsoy (Bosh bino)'), ('UYCHI', 'Uychi')],
        verbose_name="Jo'natuvchi Filial"
    )
    destination_branch = models.CharField(
        max_length=50,
        default='UYCHI',
        choices=[('HQ', 'Kosonsoy (Bosh bino)'), ('UYCHI', 'Uychi')],
        verbose_name="Qabul qiluvchi Filial"
    )
    vehicle_number = models.CharField(max_length=50, blank=True, verbose_name="Moshina Raqami")
    driver_name = models.CharField(max_length=150, blank=True, verbose_name="Haydovchi")
    driver_phone = models.CharField(max_length=50, blank=True, verbose_name="Haydovchi Telefoni")
    notes = models.TextField(blank=True, verbose_name="Izoh")

    status = models.CharField(
        max_length=30,
        choices=Status.choices,
        default=Status.IN_TRANSIT,
        db_index=True,
        verbose_name="Holati"
    )

    created_by = models.ForeignKey(
        User,
        null=True,
        blank=True,
        on_delete=models.SET_NULL,
        related_name='created_waybills',
        verbose_name="Tuzuvchi"
    )
    created_at = models.DateTimeField(auto_now_add=True, verbose_name="Yaratilgan vaqt")
    dispatched_at = models.DateTimeField(null=True, blank=True, verbose_name="Jo'natilgan vaqt")

    received_by = models.ForeignKey(
        User,
        null=True,
        blank=True,
        on_delete=models.SET_NULL,
        related_name='received_waybills',
        verbose_name="Qabul qiluvchi"
    )
    received_at = models.DateTimeField(null=True, blank=True, verbose_name="Qabul qilingan vaqt")

    rejected_by = models.ForeignKey(
        User,
        null=True,
        blank=True,
        on_delete=models.SET_NULL,
        related_name='rejected_waybills',
        verbose_name="Rad etuvchi"
    )
    rejected_at = models.DateTimeField(null=True, blank=True, verbose_name="Rad etilgan vaqt")
    rejection_reason = models.TextField(blank=True, verbose_name="Rad etish sababi")

    class Meta:
        verbose_name = "Yuk Xati"
        verbose_name_plural = "Yuk Xatlari"
        ordering = ['-id']

    def __str__(self):
        return f"{self.waybill_number} ({self.get_source_branch_display()} -> {self.get_destination_branch_display()})"

    @property
    def total_batches_count(self):
        return self.batches.count()

    @property
    def total_quantity(self):
        return sum(b.total_cut_qty for b in self.batches.all())

    @property
    def total_boxes_count(self):
        return Box.objects.filter(
            cutting_batch_item__batch__in=self.batches.all()
        ).exclude(status='CANCELLED').count()

    @property
    def total_weight_kg(self):
        total = Decimal('0.00')
        for b in self.batches.all():
            w = b.actual_weight_kg or b.fabric_weight_kg or Decimal('0.00')
            total += w
        return total


class CuttingBatch(models.Model):
    order_item = models.ForeignKey(
        OrderItem,
        on_delete=models.CASCADE,
        related_name='cutting_batches',
        verbose_name="Zakaz Modeli"
    )
    waybill = models.ForeignKey(
        Waybill,
        null=True,
        blank=True,
        on_delete=models.SET_NULL,
        related_name='batches',
        verbose_name="Biriktirilgan Yuk Xati"
    )
    batch_number = models.PositiveIntegerField(verbose_name="Kesim Raqami")
    name = models.CharField(max_length=100, blank=True, verbose_name="Kesim Nomi")
    cutter_name = models.CharField(max_length=100, blank=True, verbose_name="Bichuvchi")
    pastal_code = models.CharField(max_length=100, blank=True, verbose_name="Pastal Kodi")
    partiya_number = models.CharField(max_length=100, blank=True, verbose_name="Partiya Raqami")
    fabric_weight_kg = models.DecimalField(max_digits=10, decimal_places=2, null=True, blank=True, verbose_name="Mato Og'irligi (kg)")
    fabric_batch_code = models.CharField(max_length=100, blank=True, verbose_name="Mato Partiyasi / Rulon")
    notes = models.TextField(blank=True, verbose_name="Izoh")
    
    # Patokka jo'natish va qabul qilish (Dispatch & Reception)
    class DispatchStatus(models.TextChoices):
        WAITING = 'WAITING', 'Oddiy (Jo\'natilmagan)'
        DISPATCHED = 'DISPATCHED', 'Patokka jo\'natildi (Kutilmoqda)'
        ACCEPTED = 'ACCEPTED', 'Patok qabul qildi'
        REJECTED = 'REJECTED', 'Qaytarildi (Rad etildi)'

    actual_weight_kg = models.DecimalField(max_digits=10, decimal_places=2, null=True, blank=True, verbose_name="Haqiqiy Chiqish Og'irligi (kg)")
    assigned_branch = models.CharField(max_length=20, choices=[('HQ', 'Kosonsoy (Bosh bino)'), ('UYCHI', 'Uychi')], null=True, blank=True, db_index=True, verbose_name="Biriktirilgan Filial")
    assigned_screen = models.PositiveSmallIntegerField(null=True, blank=True, db_index=True, verbose_name="Biriktirilgan Patok (Screen)")
    dispatch_status = models.CharField(max_length=30, choices=DispatchStatus.choices, default=DispatchStatus.WAITING, db_index=True, verbose_name="Patokka topshirish holati")
    dispatched_at = models.DateTimeField(null=True, blank=True, verbose_name="Jo'natilgan vaqt")
    dispatched_by = models.CharField(max_length=150, blank=True, verbose_name="Jo'natuvchi")
    accepted_at = models.DateTimeField(null=True, blank=True, verbose_name="Qabul qilingan vaqt")
    accepted_by = models.ForeignKey(
        User,
        null=True,
        blank=True,
        on_delete=models.SET_NULL,
        related_name='accepted_batches',
        verbose_name="Qabul qilgan Master"
    )
    rejected_at = models.DateTimeField(null=True, blank=True, verbose_name="Qaytarilgan vaqt")
    rejection_reason = models.TextField(blank=True, verbose_name="Qaytarish sababi")

    created_at = models.DateTimeField(auto_now_add=True, verbose_name="Kesilgan vaqti")
    created_by = models.ForeignKey(
        User,
        null=True,
        blank=True,
        on_delete=models.SET_NULL,
        related_name='created_cutting_batches',
        verbose_name="Kirituvchi"
    )

    class Meta:
        verbose_name = "Kesim Partiyasi"
        verbose_name_plural = "Kesim Partiyalari"
        unique_together = ('order_item', 'batch_number')
        ordering = ['batch_number']

    def save(self, *args, **kwargs):
        if not self.batch_number:
            max_b = CuttingBatch.objects.filter(order_item=self.order_item).aggregate(m=models.Max('batch_number'))['m'] or 0
            self.batch_number = max_b + 1
        if not self.name:
            self.name = f"Kesim {self.batch_number}"
        super().save(*args, **kwargs)

    @property
    def total_quantity(self):
        return sum(it.quantity for it in self.items.all())

    @property
    def total_real_quantity(self):
        return sum(it.effective_quantity for it in self.items.all())

    @property
    def total_cut_qty(self):
        real = self.total_real_quantity
        return real if real > 0 else self.total_quantity

    @property
    def is_all_meto_confirmed(self):
        return self.items.exists() and all(it.status == CuttingBatchItem.Status.METO_CONFIRMED for it in self.items.all())

    @property
    def boxes(self):
        return Box.objects.filter(cutting_batch_item__batch=self)

    def __str__(self):
        return f"{self.order_item.order.order_number} -> {self.order_item.article.code} | {self.name} ({self.total_quantity} dona)"


class CuttingBatchItem(models.Model):
    class Status(models.TextChoices):
        CUT_ENTERED = 'CUT_ENTERED', 'Kesim kiritildi (Meto kutilmoqda)'
        METO_CONFIRMED = 'METO_CONFIRMED', 'Meto tasdiqladi (Stikerlar yaratildi)'
        STICKERS_PRINTED = 'STICKERS_PRINTED', 'Stikerlar chop etildi (Tikuvga berildi)'

    batch = models.ForeignKey(
        CuttingBatch,
        on_delete=models.CASCADE,
        related_name='items',
        verbose_name="Kesim Partiyasi"
    )
    order_item_size = models.ForeignKey(
        OrderItemSize,
        on_delete=models.CASCADE,
        related_name='cutting_items',
        verbose_name="Razmer"
    )
    quantity = models.PositiveIntegerField(default=0, verbose_name="Kesilgan Soni (Kesimchi)")
    
    # Meto (Nomerovka) ma'lumotlari
    status = models.CharField(
        max_length=30,
        choices=Status.choices,
        default=Status.CUT_ENTERED,
        db_index=True,
        verbose_name="Holati"
    )
    real_quantity = models.PositiveIntegerField(null=True, blank=True, verbose_name="Aniq Son (Meto)")
    meto_number_start = models.CharField(max_length=50, blank=True, verbose_name="Meto Boshlanishi")
    meto_number_end = models.CharField(max_length=50, blank=True, verbose_name="Meto Tugashi")
    meto_worker_name = models.CharField(max_length=100, blank=True, verbose_name="Metochi")
    meto_notes = models.TextField(blank=True, verbose_name="Meto Izohi (Braklar)")
    meto_completed_at = models.DateTimeField(null=True, blank=True, verbose_name="Meto Tugatilgan Vaqt")
    meto_completed_by = models.ForeignKey(
        User,
        null=True,
        blank=True,
        on_delete=models.SET_NULL,
        related_name='completed_meto_items',
        verbose_name="Metochi"
    )

    boxes_created_qty = models.PositiveIntegerField(default=0, verbose_name="Quti Qilingan Soni")

    class Meta:
        verbose_name = "Kesim Razmer Bandi"
        verbose_name_plural = "Kesim Razmer Bandlari"
        unique_together = ('batch', 'order_item_size')

    @property
    def effective_quantity(self):
        return self.real_quantity if self.real_quantity is not None else self.quantity

    @property
    def can_edit_cut(self):
        """Meto tasdiqlamaguncha kesimchi sonni tahrirlashi mumkin"""
        return self.status == self.Status.CUT_ENTERED and self.real_quantity is None

    @property
    def remaining_to_box(self):
        actual_boxes_qty = sum(b.quantity for b in self.boxes.exclude(status='CANCELLED'))
        return max(0, self.effective_quantity - actual_boxes_qty)

    def __str__(self):
        return f"{self.batch.name} - {self.order_item_size.size_name}: Kesim {self.quantity} ta (Meto: {self.effective_quantity})"


def index_to_letters(n: int) -> str:
    result = ''
    while True:
        result = chr(ord('A') + (n % 26)) + result
        n = n // 26 - 1
        if n < 0:
            break
    return result


def letters_to_index(s: str) -> int:
    n = 0
    for char in s.upper():
        if 'A' <= char <= 'Z':
            n = n * 26 + (ord(char) - ord('A') + 1)
    return n - 1


def generate_unique_box_code():
    """
    Yangi Quti ID generatsiyasi (User talabi):
    - Harflar alifbo tartibida (A, B, C ... Z, AA ...).
    - Hozirgi oy raqami (masalan sentabrda 9, oktyabrda 10).
    - Chiziqcha (-) va 1 dan 999 gacha son (A9-1, A9-2 ... A9-999).
    - 999 ga yetganda keyingi harfdan 1 dan boshlaydi: B9-1 ... B9-999, keyin C9-1 ...
    - Yangi oy boshlanganda hammasi boshidan A10-1 dan boshlanadi.
    - Istalgan zakaz uchun global ketma-ketlikda davom etadi.
    - Mavjud eski qutilarga tegmaydi.
    """
    now = timezone.localtime()
    month = now.month

    pattern = re.compile(rf'^([A-Z]+){month}-(\d+)$')

    codes = list(
        Box.objects.filter(box_code__regex=rf'^[A-Z]+{month}-\d+$').values_list('box_code', flat=True)
    )

    parsed = []
    for c in codes:
        m = pattern.match(c)
        if m:
            l_str, n_str = m.group(1), m.group(2)
            parsed.append((letters_to_index(l_str), int(n_str)))

    if not parsed:
        cur_l_idx = 0  # 'A'
        cur_num = 1
    else:
        max_l_idx, max_num = max(parsed)
        if max_num < 999:
            cur_l_idx = max_l_idx
            cur_num = max_num + 1
        else:
            cur_l_idx = max_l_idx + 1
            cur_num = 1

    while True:
        code = f"{index_to_letters(cur_l_idx)}{month}-{cur_num}"
        if not Box.objects.filter(box_code=code).exists():
            return code
        if cur_num < 999:
            cur_num += 1
        else:
            cur_l_idx += 1
            cur_num = 1


_TICKET_CYRILLIC = {
    'А': 'A', 'Б': 'B', 'В': 'V', 'Г': 'G', 'Д': 'D', 'Е': 'E', 'Ё': 'YO', 'Ж': 'J', 'З': 'Z', 'И': 'I', 'Й': 'Y',
    'К': 'K', 'Л': 'L', 'М': 'M', 'Н': 'N', 'О': 'O', 'П': 'P', 'Р': 'R', 'С': 'S', 'Т': 'T', 'У': 'U', 'Ф': 'F',
    'Х': 'X', 'Ц': 'TS', 'Ч': 'CH', 'Ш': 'SH', 'Щ': 'SHCH', 'Ъ': '', 'Ы': 'Y', 'Ь': '', 'Э': 'E', 'Ю': 'YU', 'Я': 'YA',
    'Ў': 'O', 'Қ': 'Q', 'Ғ': 'G', 'Ҳ': 'H', 'Є': 'YE', 'І': 'I', 'Ї': 'YI',
}
_TICKET_PUNCT = {'ʻ': "'", 'ʼ': "'", '‘': "'", '’': "'", '–': '-', '—': '-', '−': '-', '«': '', '»': ''}
TICKET_CODE_MAX = 64


def ticket_order_part(order_number):
    """Bilet kodidagi zakaz qismi (egasi 2026-11-24: yangi stikerlar QR'ida kirill bo'lmasin). Lotincha (ASCII) nom
    o'zgarishsiz; kirill (rus/o'zbek) va boshqa harfli nom lotinga o'giriladi — 0410(Шорты) -> 0410(SHORTY),
    Х5-ДМ 4 -> X5-DM 4. Sabab: US klaviaturadagi skaner kirill harfini Alt+raqamlar bilan sekin yozadi (pauza),
    Android planshetda esa harf umuman tushib qoladi; QR ham zichlashadi. Faqat YANGI biletlar uchun — mavjud
    kodlar hech qachon o'zgarmaydi (oltin qoida)."""
    text = str(order_number or '')
    if text.isascii():
        return text
    out = []
    for ch in text.upper():
        if ch in _TICKET_CYRILLIC:
            out.append(_TICKET_CYRILLIC[ch])
        elif ch in _TICKET_PUNCT:
            out.append(_TICKET_PUNCT[ch])
        elif ch.isascii():
            out.append(ch)
        else:   # lotin harfi diakritika bilan (É -> E, № -> No), qolgani tashlanadi
            out.append(unicodedata.normalize('NFKD', ch).encode('ascii', 'ignore').decode())
    return re.sub(r'\s+', ' ', ''.join(out)).strip() or 'ORD'


def generate_unique_stiker_code():
    """Yangi stikerlar uchun 8 xonali unikal harf va raqamlardan iborat kod"""
    alphabet = string.ascii_uppercase + string.digits
    while True:
        code = ''.join(secrets.choice(alphabet) for _ in range(8))
        if not Ticket.objects.filter(stiker_code=code).exists() and not Box.objects.filter(box_code=code).exists():
            return code


class Box(models.Model):
    class Status(models.TextChoices):
        CREATED = 'CREATED', 'Yaratildi'
        IN_PROGRESS = 'IN_PROGRESS', 'Jarayonda'
        COMPLETED = 'COMPLETED', 'Bajarildi'
        CANCELLED = 'CANCELLED', 'Bekor qilingan (Eskirgan)'

    order = models.ForeignKey(Order, on_delete=models.CASCADE, related_name='boxes', verbose_name="Buyurtma")
    article = models.ForeignKey(
        Article, 
        on_delete=models.CASCADE, 
        null=True, 
        blank=True, 
        related_name='boxes', 
        verbose_name="Model (Artikul)"
    )
    cutting_batch_item = models.ForeignKey(
        CuttingBatchItem,
        null=True,
        blank=True,
        on_delete=models.SET_NULL,
        related_name='boxes',
        verbose_name="Kesim Partiyasi Bandi"
    )
    box_code = models.CharField(
        max_length=20, 
        unique=True, 
        default=generate_unique_box_code,
        db_index=True, 
        verbose_name="Quti Unikal ID"
    )
    box_number = models.PositiveIntegerField(db_index=True, verbose_name="Quti raqami")
    quantity = models.PositiveIntegerField(verbose_name="Qutidagi donalar soni")
    razmer = models.CharField(
        max_length=50, 
        blank=True, 
        null=True, 
        verbose_name="Razmer (O'lcham)"
    )
    pastal_number = models.CharField(
        max_length=50,
        blank=True,
        default='',
        verbose_name="Pastal raqami (Pastal Code)"
    )
    meto_range = models.CharField(
        max_length=100,
        blank=True,
        verbose_name="Meto Raqamlari"
    )
    is_printed = models.BooleanField(default=False, verbose_name="Chop etilgan")
    printed_at = models.DateTimeField(null=True, blank=True, verbose_name="Chop etilgan vaqt")
    status = models.CharField(max_length=20, choices=Status.choices, default=Status.CREATED, db_index=True, verbose_name="Holati")

    # Sifat Nazorati (Quality Control / OTK) maydonlari
    is_controlled = models.BooleanField(
        default=False,
        db_index=True,
        verbose_name="Kontroldan o'tgan"
    )
    controlled_at = models.DateTimeField(
        null=True,
        blank=True,
        verbose_name="Kontrol qilingan vaqt"
    )
    controlled_by = models.ForeignKey(
        User,
        null=True,
        blank=True,
        on_delete=models.SET_NULL,
        related_name='controlled_boxes',
        verbose_name="Tekshirgan kontrolchi"
    )
    controlled_first_sort_qty = models.PositiveIntegerField(
        default=0,
        verbose_name="1-sort soni"
    )
    controlled_second_sort_qty = models.PositiveIntegerField(
        default=0,
        verbose_name="2-sort soni"
    )
    controlled_repair_qty = models.PositiveIntegerField(
        default=0,
        verbose_name="Hozir ta'mirda turgan soni"
    )
    controlled_defect_qty = models.PositiveIntegerField(
        default=0,
        verbose_name="Brak (chiqindi) soni"
    )
    assigned_screen = models.PositiveSmallIntegerField(
        null=True,
        blank=True,
        db_index=True,
        verbose_name="Biriktirilgan Patok (Screen)"
    )
    is_received_by_patok = models.BooleanField(
        default=False,
        db_index=True,
        verbose_name="Patok qabul qildi"
    )

    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        verbose_name = "Quti (Bundle)"
        verbose_name_plural = "Qutilar (Bundles)"
        unique_together = ('order', 'box_number')
        ordering = ['order', 'box_number']

    @property
    def pastal_code(self):
        if self.pastal_number:
            return self.pastal_number
        if self.cutting_batch_item and self.cutting_batch_item.batch:
            return self.cutting_batch_item.batch.pastal_code or str(self.cutting_batch_item.batch.batch_number)
        return ""

    def control_qr_code_data_uri(self) -> str:
        """
        Xotirada (RAM) tezkor generatsiya qilinadigan CONTROL Base64 QR-kodi.
        Sifat nazorati (OTK) planshetida skaner qilinganda qutini topish uchun.
        """
        return _generate_qr_data_uri(f"CONTROL:{self.box_code}", box_size=10, border=1)

    def save(self, *args, **kwargs):
        if not self.box_code:
            self.box_code = generate_unique_box_code()
        if not self.pastal_number and self.cutting_batch_item and self.cutting_batch_item.batch:
            self.pastal_number = self.cutting_batch_item.batch.pastal_code or str(self.cutting_batch_item.batch.batch_number)
        super().save(*args, **kwargs)

    @property
    def target_article(self):
        if self.article:
            return self.article
        if self.cutting_batch_item and self.cutting_batch_item.batch and self.cutting_batch_item.batch.order_item:
            return self.cutting_batch_item.batch.order_item.article
        if self.order and self.order.article:
            return self.order.article
        if self.order and self.order.items.exists():
            return self.order.items.first().article
        return None

    @property
    def tickets_count(self):
        return self.tickets.count()

    @property
    def scanned_tickets_count(self):
        return self.tickets.filter(status=Ticket.Status.SCANNED).count()

    @property
    def progress_percentage(self):
        total = self.tickets_count
        if total == 0:
            return 0
        return int((self.scanned_tickets_count / total) * 100)

    @property
    def is_fully_scanned(self):
        tickets = self.tickets.all()
        if not tickets.exists():
            return False
        return not tickets.filter(status=Ticket.Status.PENDING).exists()

    def update_status_from_tickets(self):
        total = self.tickets.count()
        if total == 0:
            return self.status
        scanned = self.tickets.filter(status=Ticket.Status.SCANNED).count()
        if scanned == total:
            new_status = self.Status.COMPLETED
        elif scanned > 0:
            new_status = self.Status.IN_PROGRESS
        else:
            new_status = self.Status.CREATED
        if self.status != new_status:
            self.status = new_status
            self.save(update_fields=['status'])
        return self.status

    @property
    def display_code(self):
        """Foydalanuvchi va stikerlar uchun quti kodi (masalan: A9-234 yoki #469)"""
        if self.box_code and '-' in self.box_code:
            return self.box_code
        return f"#{self.box_number}"

    @property
    def display_title(self):
        """Quti sarlavhasi (masalan: Quti A9-234 yoki Quti #469)"""
        if self.box_code and '-' in self.box_code:
            return f"Quti {self.box_code}"
        return f"Quti #{self.box_number}"

    def __str__(self):
        return f"{self.order.order_number} - {self.display_title} ({self.quantity} dona)"


class BoxQualityInspectionLog(models.Model):
    class ActionType(models.TextChoices):
        INITIAL = 'INITIAL', 'Birlamchi Tekshiruv'
        REPAIR_RETURN = 'REPAIR_RETURN', "Ta'mirdan Qaytish"

    box = models.ForeignKey(
        Box,
        on_delete=models.CASCADE,
        related_name='quality_inspection_logs',
        verbose_name="Quti"
    )
    inspector = models.ForeignKey(
        User,
        null=True,
        blank=True,
        on_delete=models.SET_NULL,
        related_name='box_inspections',
        verbose_name="Kontrolchi"
    )
    action_type = models.CharField(
        max_length=20,
        choices=ActionType.choices,
        default=ActionType.INITIAL,
        verbose_name="Tekshiruv turi"
    )
    inspected_qty = models.PositiveIntegerField(default=0, verbose_name="Ko'rib chiqilgan son")
    first_sort_qty = models.PositiveIntegerField(default=0, verbose_name="1-sort qilingan")
    second_sort_qty = models.PositiveIntegerField(default=0, verbose_name="2-sort qilingan")
    repair_qty = models.PositiveIntegerField(default=0, verbose_name="Ta'mirga yuborilgan")
    defect_qty = models.PositiveIntegerField(default=0, verbose_name="Brak deb topilgan")
    notes = models.TextField(blank=True, verbose_name="Izoh")
    created_at = models.DateTimeField(auto_now_add=True, verbose_name="Yaratilgan vaqt")
    # Beta qadoqlash: sanoqchi shu yozuvdagi 2-sortni (brak ham) sanab qabul qilgan savat
    second_sort_batch = models.ForeignKey(
        'SecondSortBatch',
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name='inspection_logs',
        verbose_name="2-sort savati"
    )

    class Meta:
        verbose_name = "Sifat Nazorati Jurnali"
        verbose_name_plural = "Sifat Nazorati Jurnallari"
        ordering = ['-created_at']

    def __str__(self):
        return f"{self.box.box_code} ({self.get_action_type_display()}): 1-sort: {self.first_sort_qty}, 2-sort: {self.second_sort_qty}, Ta'mir: {self.repair_qty}, Brak: {self.defect_qty}"


class DefectReason(models.Model):
    """
    Sifat Nazorati (OTK) uchun Brak / Nuqson sabablari shablonlari.
    Super Admin tomonidan boshqariladi va kontrolchi tekshiruvda foydalanishi mumkin.
    """
    class Category(models.TextChoices):
        SEWING = 'SEWING', 'Tikuvchilik (Chok / Tikuv)'
        CUTTING = 'CUTTING', 'Bichuv (Kesim)'
        FABRIC = 'FABRIC', 'Mato / Xomashyo'
        IRONING = 'IRONING', 'Dazmol / Tozalash'
        ACCESSORY = 'ACCESSORY', 'Furnitura / Aksessuarlar'
        OTHER = 'OTHER', 'Boshqa nuqsonlar'

    class DefectType(models.TextChoices):
        REPAIRABLE = 'REPAIRABLE', "Tuzatsa bo'ladi (Ta'mirga yuborish)"
        NON_REPAIRABLE = 'NON_REPAIRABLE', "Tuzatib bo'lmaydi (Brak / 2-sort)"
        BOTH = 'BOTH', "Ikkala holat uchun ham"

    code = models.CharField(
        max_length=50,
        unique=True,
        blank=True,
        verbose_name="Shablon Kodi"
    )
    name = models.CharField(
        max_length=255,
        verbose_name="Brak / Nuqson Sababi"
    )
    category = models.CharField(
        max_length=50,
        choices=Category.choices,
        default=Category.SEWING,
        verbose_name="Bo'lim / Kategoriya"
    )
    defect_type = models.CharField(
        max_length=20,
        choices=DefectType.choices,
        default=DefectType.REPAIRABLE,
        verbose_name="Turi / Oqibati"
    )
    description = models.TextField(
        blank=True,
        verbose_name="Batafsil tavsif / Izoh"
    )
    order = models.PositiveIntegerField(
        default=1,
        verbose_name="Tartib raqami"
    )
    is_active = models.BooleanField(
        default=True,
        verbose_name="Faol"
    )
    created_by = models.ForeignKey(
        User,
        null=True,
        blank=True,
        on_delete=models.SET_NULL,
        related_name='created_defect_reasons',
        verbose_name="Yaratuvchi"
    )
    created_at = models.DateTimeField(auto_now_add=True, verbose_name="Yaratilgan vaqt")
    updated_at = models.DateTimeField(auto_now=True, verbose_name="Yangilangan vaqt")

    class Meta:
        verbose_name = "Brak Sababi Shablon"
        verbose_name_plural = "Brak Sabablari Shablonlari"
        ordering = ['order', 'id']

    def __str__(self):
        return f"[{self.code}] {self.name}" if self.code else self.name

    def save(self, *args, **kwargs):
        if not self.code or not self.code.strip():
            count = DefectReason.objects.count() + 1
            candidate = f"BRK-{count:03d}"
            idx = count
            while DefectReason.objects.filter(code=candidate).exists():
                idx += 1
                candidate = f"BRK-{idx:03d}"
            self.code = candidate
        else:
            self.code = self.code.strip().upper()
        super().save(*args, **kwargs)


class ControlSetting(models.Model):
    require_all_operations_scanned = models.BooleanField(
        default=False,
        verbose_name="Qutini qabul qilishda barcha operatsiyalar to'liq skanerlangan bo'lishi shart"
    )
    otk_daily_norm = models.PositiveIntegerField(
        default=600,
        verbose_name="OTK nazoratchisi kunlik normasi (dona)"
    )
    updated_at = models.DateTimeField(auto_now=True, verbose_name="Yangilangan vaqt")
    updated_by = models.ForeignKey(
        User,
        null=True,
        blank=True,
        on_delete=models.SET_NULL,
        related_name='updated_control_settings',
        verbose_name="Oxirgi tahrirlovchi"
    )

    class Meta:
        verbose_name = "OTK Nazorat Sozlamasi"
        verbose_name_plural = "OTK Nazorat Sozlamalari"

    @classmethod
    def get_settings(cls):
        obj = cls.objects.first()
        if not obj:
            obj = cls.objects.create(require_all_operations_scanned=False)
        return obj

    @classmethod
    def is_all_operations_required(cls) -> bool:
        return cls.get_settings().require_all_operations_scanned

    @classmethod
    def get_otk_daily_norm(cls) -> int:
        return int(cls.get_settings().otk_daily_norm or 0)

    def __str__(self):
        status = "Qat'iy (Faol)" if self.require_all_operations_scanned else "Erkin (Nofaol)"
        return f"OTK Sozlamasi: Barcha operatsiyalar talabi - {status} | Norma: {self.otk_daily_norm}"


class Ticket(models.Model):
    class Status(models.TextChoices):
        PENDING = 'PENDING', 'Kutilmoqda'
        SCANNED = 'SCANNED', 'Bajarildi (Skanerlangan)'
        CANCELLED = 'CANCELLED', 'Bekor qilingan (Eskirgan)'

    ticket_code = models.CharField(
        max_length=64, 
        unique=True, 
        db_index=True, 
        verbose_name="Bilet kodi"
    )
    box = models.ForeignKey(Box, on_delete=models.CASCADE, related_name='tickets', verbose_name="Quti")
    article_operation = models.ForeignKey(
        ArticleOperation, 
        on_delete=models.PROTECT, 
        related_name='tickets',
        verbose_name="Operatsiya"
    )
    quantity = models.PositiveIntegerField(verbose_name="Ajratilgan dona soni")
    split_index = models.PositiveIntegerField(default=1, verbose_name="Bo'lak indeksi")
    total_splits = models.PositiveIntegerField(default=1, verbose_name="Jami bo'laklar")
    price_per_unit = models.DecimalField(max_digits=12, decimal_places=2, verbose_name="Dona narxi")
    total_amount = models.DecimalField(max_digits=14, decimal_places=2, verbose_name="Jami summa (UZS)")
    status = models.CharField(max_length=20, choices=Status.choices, default=Status.PENDING, db_index=True, verbose_name="Holati")
    
    # Skanerlash natijalari
    worker = models.ForeignKey(
        Worker, 
        null=True, 
        blank=True, 
        on_delete=models.SET_NULL, 
        related_name='tickets',
        verbose_name="Tikuvchi"
    )
    scanned_by = models.ForeignKey(
        User, 
        null=True, 
        blank=True, 
        on_delete=models.SET_NULL, 
        related_name='scanned_tickets',
        verbose_name="Master"
    )
    screen_number = models.PositiveSmallIntegerField(
        null=True, 
        blank=True, 
        db_index=True,
        verbose_name="Monitor ekrani (1-10)"
    )
    scanned_at = models.DateTimeField(null=True, blank=True, db_index=True, verbose_name="Skanerlangan vaqt")
    stiker_code = models.CharField(
        max_length=8, 
        unique=True, 
        null=True, 
        blank=True, 
        db_index=True, 
        verbose_name="Stiker Unikal ID (8 talik)"
    )
    qr_code_image = models.ImageField(upload_to='qr_codes/tickets/%Y/%m/', blank=True, null=True)

    # Oylikni muzlatish (Salary Freeze)
    is_frozen = models.BooleanField(
        default=False, 
        db_index=True, 
        verbose_name="Muzlatilgan (Qulflangan)"
    )
    frozen_at = models.DateTimeField(
        null=True, 
        blank=True, 
        verbose_name="Muzlatilgan vaqt"
    )
    frozen_payout = models.ForeignKey(
        'accounts.WorkerPayout', 
        null=True, 
        blank=True, 
        on_delete=models.SET_NULL, 
        related_name='frozen_tickets',
        verbose_name="Bog'langan oylik to'lovi"
    )

    class Meta:
        verbose_name = "Operatsiya QR Bilti"
        verbose_name_plural = "Operatsiya QR Biletlari"
        ordering = ['box', 'article_operation__sequence', 'split_index']
        indexes = [
            models.Index(fields=['status', 'scanned_at'], name='tkt_status_scanned_idx'),
            models.Index(fields=['screen_number', 'status', 'scanned_at'], name='tkt_screen_stat_idx'),
            models.Index(fields=['worker', 'status', 'scanned_at'], name='tkt_worker_stat_idx'),
            models.Index(fields=['box', 'status'], name='tkt_box_stat_idx'),
            models.Index(fields=['is_frozen', 'status'], name='tkt_frozen_stat_idx'),
            models.Index(fields=['worker', 'is_frozen'], name='tkt_worker_frozen_idx'),
        ]

    def generate_qr_code(self):
        """
        Ixtiyoriy: agar biron-bir joyda diskka rasm fayli talab qilinsa.
        """
        qr = qrcode.QRCode(
            version=1,
            error_correction=qrcode.constants.ERROR_CORRECT_M,
            box_size=10,
            border=2,
        )
        # Bilet QR kodi formati: TICKET:<ticket_code>
        qr.add_data(f"TICKET:{self.ticket_code}")
        qr.make(fit=True)
        img = qr.make_image(fill_color="black", back_color="white")
        
        buffer = io.BytesIO()
        img.save(buffer, format='PNG')
        filename = f"ticket_{self.ticket_code}.png"
        self.qr_code_image.save(filename, ContentFile(buffer.getvalue()), save=False)

    @property
    def qr_code_data_uri(self) -> str:
        """
        Xotirada (RAM) tezkor generatsiya qilinadigan Base64 QR-kod.
        Diskka 0 bayt yozadi, Inode band qilmaydi, brauzerda bir zumda ochiladi.
        Agar mavjud eski diskdagi fayl bo'lsa, o'shandan ham foydalana oladi (100% backward compatible).
        """
        if self.qr_code_image and hasattr(self.qr_code_image, 'url'):
            try:
                if self.qr_code_image.storage.exists(self.qr_code_image.name):
                    return self.qr_code_image.url
            except Exception:
                pass

        return _generate_qr_data_uri(f"TICKET:{self.ticket_code}", box_size=8, border=1)

    def save(self, *args, **kwargs):
        if not self.ticket_code:   # faqat YANGI bilet — mavjud kod hech qachon o'zgarmaydi (oltin qoida)
            random_part = uuid.uuid4().hex[:6].upper()
            rest = f"-{self.box.box_number}-{self.box.box_code}-{random_part}"
            order_number = self.box.order.order_number
            order_part = ticket_order_part(order_number)
            if order_part != order_number:   # lotinga o'girilgan nom kod uzunligiga (64) sig'sin
                order_part = order_part[:max(1, TICKET_CODE_MAX - len('TK-') - len(rest))].rstrip(' -') or 'ORD'
            self.ticket_code = f"TK-{order_part}{rest}"
        if not self.stiker_code and not self.pk:
            self.stiker_code = generate_unique_stiker_code()

        # Daxlsizlik: Mavjud biletning ticket_code va stiker_code si yo'qotilmasligi uchun:
        if self.pk and not getattr(self, '_allow_code_override', False):
            orig_vals = Ticket.objects.filter(pk=self.pk).values('ticket_code', 'stiker_code', 'box_id').first()
            if orig_vals:
                if not self.ticket_code:
                    self.ticket_code = orig_vals['ticket_code']
                if not self.stiker_code:
                    self.stiker_code = orig_vals['stiker_code']
                if not self.box_id:
                    self.box_id = orig_vals['box_id']

        if not self.price_per_unit and self.article_operation:
            self.price_per_unit = self.article_operation.price_per_unit
        if self.quantity and self.price_per_unit is not None:
            self.total_amount = Decimal(self.quantity) * self.price_per_unit
        
        super().save(*args, **kwargs)

    @property
    def short_hash(self):
        if self.ticket_code:
            parts = self.ticket_code.split('-')
            return parts[-1] if parts else ""
        return ""

    @property
    def stiker_id(self):
        if self.stiker_code:
            return f"#{self.stiker_code}"
        return f"#{self.id}" if self.id else "#"

    @property
    def patok_code(self):
        if not self.screen_number or self.screen_number < 1:
            return ""
        if self.screen_number <= 13:
            return f"K{self.screen_number}"
        return f"U{self.screen_number - 13}"

    @property
    def patok_name(self):
        code = self.patok_code
        return f"{code}-Patok" if code else ""

    def __str__(self):
        return f"{self.ticket_code} ({self.article_operation.operation.name}: {self.quantity} dona)"


class DailyModelProgress(models.Model):
    """
    Model Kunlik Norma Natijasi:
    - Har bir model (ProductModel) uchun har kuni rejalashtirilgan kunlik norma (masalan 1500 dona).
    - O'sha kuni tikilgan jami dona va foizi (masalan 80%).
    - Oldingi kundan qolgan qoldiq foiz / dona (masalan 20%).
    - Jami hisoblangan foiz.
    """
    product_model = models.ForeignKey(
        ProductModel,
        on_delete=models.CASCADE,
        related_name='daily_progress',
        verbose_name="Model"
    )
    date = models.DateField(db_index=True, verbose_name="Sana")
    daily_norm = models.PositiveIntegerField(verbose_name="Kunlik norma (dona)")
    completed_units = models.PositiveIntegerField(default=0, verbose_name="Bugun tikilgan dona")
    completion_percentage = models.DecimalField(
        max_digits=6,
        decimal_places=2,
        default=Decimal('0.00'),
        verbose_name="Bajarilish foizi (%)"
    )
    carried_over_units = models.PositiveIntegerField(
        default=0,
        verbose_name="Oldingi kundan o'tgan qoldiq dona"
    )
    carried_over_percentage = models.DecimalField(
        max_digits=6,
        decimal_places=2,
        default=Decimal('0.00'),
        verbose_name="Qoldiq foizi (%)"
    )
    total_percentage = models.DecimalField(
        max_digits=6,
        decimal_places=2,
        default=Decimal('0.00'),
        verbose_name="Jami hisoblangan foiz (%)"
    )
    is_completed = models.BooleanField(default=False, verbose_name="Norma bajarildimi?")
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        verbose_name = "Model Kunlik Norma Natijasi"
        verbose_name_plural = "Modellar Kunlik Norma Natijalari"
        unique_together = ('product_model', 'date')
        ordering = ['-date', 'product_model']

    def __str__(self):
        return f"{self.date} | {self.product_model.code} - {self.completed_units}/{self.daily_norm} ({self.total_percentage}%)"


class DailyPatokProgress(models.Model):
    """
    Patok (Liniya) Kunlik Norma va Natijasi:
    - Har bir patok (screen_number) uchun har kuni rejalashtirilgan kunlik norma (dona).
    - O'sha kuni dazmoldan o'tgan / tikilgan dona (completed_units).
    - Bajarilish foizi (completion_percentage, masalan 95.5%).
    - Norma bajarildimi (is_completed).
    - Tungi 12:00 (23:59:59) da muhrlangan yakuniy holat yoki bugungi real vaqt ko'rsatkichi.
    """
    screen_number = models.PositiveIntegerField(db_index=True, verbose_name="Patok Raqami")
    patok_code = models.CharField(max_length=20, verbose_name="Patok Kodi")
    date = models.DateField(db_index=True, verbose_name="Sana")
    daily_norm = models.PositiveIntegerField(default=1200, verbose_name="Kunlik Norma (dona)")
    completed_units = models.PositiveIntegerField(default=0, verbose_name="Bajarilgan dona (Dazmol)")
    completion_percentage = models.DecimalField(
        max_digits=6,
        decimal_places=2,
        default=Decimal('0.00'),
        verbose_name="Bajarilish foizi (%)"
    )
    dazmol_qty = models.PositiveIntegerField(default=0, verbose_name="Dazmoldan o'tgan dona")
    scanned_ops_qty = models.PositiveIntegerField(default=0, verbose_name="Jami tikilgan operatsiyalar")
    tickets_count = models.PositiveIntegerField(default=0, verbose_name="Skanerlangan stikerlar soni")
    controlled_qty = models.PositiveIntegerField(default=0, verbose_name="OTK o'tgan dona")
    waiting_qty = models.PositiveIntegerField(default=0, verbose_name="Kutayotgan dona")
    repair_qty = models.PositiveIntegerField(default=0, verbose_name="Ta'mir dona")
    is_completed = models.BooleanField(default=False, verbose_name="Norma bajarildimi?")

    # Yangi ko'rsatkichlar va foizlar
    aniqlik = models.FloatField(default=0.0, verbose_name="Aniqlik (shablon qiyinligi)")
    davomat = models.PositiveIntegerField(default=0, verbose_name="Davomat (faol tikuvchilar)")
    davomat_foiz = models.DecimalField(
        max_digits=6,
        decimal_places=2,
        default=Decimal('0.00'),
        verbose_name="Davomat foizi (%)"
    )
    avg_kpi = models.DecimalField(
        max_digits=6,
        decimal_places=2,
        default=Decimal('0.00'),
        verbose_name="Tikuvchilar o'rtacha KPI si (%)"
    )
    patok_kpi = models.DecimalField(
        max_digits=6,
        decimal_places=2,
        default=Decimal('0.00'),
        verbose_name="Patok KPI (%)"
    )

    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        verbose_name = "Patok Kunlik Norma Natijasi"
        verbose_name_plural = "Patoklar Kunlik Norma Natijalari"
        unique_together = ('screen_number', 'date')
        ordering = ['-date', 'screen_number']

    def __str__(self):
        return f"{self.date} | {self.patok_code} - {self.completed_units}/{self.daily_norm} ({self.completion_percentage}%)"


class CancelledBatchLog(models.Model):
    """
    Bekor qilingan (atmen bo'lgan) Kesim Partiyalari jurnali.
    Telegram bot yoki skaner eskirgan/bekor qilingan pastal va stikerlarni
    aniqlab, tikuvga chiqib ketishining oldini olish uchun xizmat qiladi.
    """
    batch_id = models.PositiveIntegerField(db_index=True, verbose_name="Kesim Partiya ID")
    batch_number = models.PositiveIntegerField(null=True, blank=True, verbose_name="Kesim Raqami")
    pastal_code = models.CharField(max_length=100, blank=True, verbose_name="Pastal Kodi")
    order_number = models.CharField(max_length=100, blank=True, verbose_name="Zakaz Raqami")
    article_code = models.CharField(max_length=100, blank=True, verbose_name="Artikul")
    cancelled_boxes_count = models.PositiveIntegerField(default=0, verbose_name="Bekor qilingan qutilar soni")
    cancelled_tickets_count = models.PositiveIntegerField(default=0, verbose_name="Bekor qilingan stikerlar soni")
    reason = models.TextField(blank=True, verbose_name="Bekor qilish sababi")
    cancelled_by = models.ForeignKey(
        User,
        null=True,
        blank=True,
        on_delete=models.SET_NULL,
        related_name='cancelled_batches',
        verbose_name="Bekor qiluvchi"
    )
    cancelled_at = models.DateTimeField(auto_now_add=True, verbose_name="Bekor qilingan vaqt")

    class Meta:
        verbose_name = "Bekor Qilingan Pastal Jurnali"
        verbose_name_plural = "Bekor Qilingan Pastallar Jurnali"
        ordering = ['-cancelled_at']

    def __str__(self):
        return f"Bekor qilingan Pastal #{self.batch_id} (Pastal: {self.pastal_code or '—'}, Zakaz: {self.order_number})"


class PatokAward(models.Model):
    """
    Patok taqdirlashi (TV: /gifts/<patok>/, kiritish: /gifts/boshqaruv/ — faqat superadmin).
    Oy bo'yicha saqlanadi; TV shu patokda taqdirlash kiritilgan eng oxirgi oyni ko'rsatadi, bir nechtasi navbat bilan.
    """
    screen_number = models.PositiveSmallIntegerField(db_index=True, verbose_name="Patok (1-40)")
    month = models.DateField(db_index=True, verbose_name="Oy (oyning 1-kuni)")
    worker = models.ForeignKey(
        Worker,
        null=True,
        blank=True,
        on_delete=models.SET_NULL,
        related_name='patok_awards',
        verbose_name="Tikuvchi (ro'yxatdan tanlangan bo'lsa)"
    )
    full_name = models.CharField(max_length=150, verbose_name="Ism-familiya")
    photo = models.ImageField(upload_to='awards/%Y/%m/', null=True, blank=True, verbose_name="Xodim rasmi")
    gift_photo = models.ImageField(upload_to='awards/%Y/%m/', null=True, blank=True, verbose_name="Sovg'a rasmi")
    nomination = models.CharField(max_length=200, verbose_name="Nominatsiya nomi")
    reason = models.TextField(blank=True, verbose_name="Nominatsiya sababi")
    created_by = models.ForeignKey(
        User,
        null=True,
        blank=True,
        on_delete=models.SET_NULL,
        related_name='created_patok_awards',
        verbose_name="Kiritgan"
    )
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        verbose_name = "Patok taqdirlashi"
        verbose_name_plural = "Patok taqdirlashlari"
        ordering = ['screen_number', '-month', 'id']
        indexes = [models.Index(fields=['screen_number', 'month'])]

    def __str__(self):
        return f"{self.full_name} — {self.nomination} ({self.month:%m.%Y}, patok {self.screen_number})"

    def _image_src(self, image):
        """Rasm URL'i + o'zgarish vaqti: nginx /media/ ni 7 kun keshlaydi, rasm almashsa brauzer yangisini olsin."""
        if not image:
            return ''
        stamp = int(self.updated_at.timestamp()) if self.updated_at else 0
        return f"{image.url}?v={stamp}"

    @property
    def photo_src(self):
        return self._image_src(self.photo)

    @property
    def gift_photo_src(self):
        return self._image_src(self.gift_photo)



# ---------------------------------------------------------------------------------------------------------------------
# Beta qadoqlash tartibi (egasi talabi 2026-11-12, faqat Order.packing_beta zakazlarda):
# OTK ta'mir cheki (QR "TAMIR1:<box_code>", "TAMIR2:..." — har aylanmaga) → taxlovchi CONTROL / TAMIRn QR ni uradi;
# sanoqchi patoklardan 2-sortni (brak ham) sanab savatga oladi va upakovkaning 2-sort omboriga jo'natadi.
# Eski stikerlar, CONTROL stikeri va quti kodi o'zgarmaydi (oltin qoida): ta'mir cheki — yangi qog'oz, QR'i qutining
# o'sha kodi, faqat oldida "TAMIR:".
# ---------------------------------------------------------------------------------------------------------------------

class RepairReceipt(models.Model):
    """OTK ta'mir cheki — har ta'mir aylanmasiga alohida (egasi talabi 2026-11-14): QR "TAMIR1:<box_code>",
    qayta ta'mirda qolganlari uchun "TAMIR2:<box_code>" va h.k. — quti necha marta ta'mirga ketgani ko'rinadi.
    Ta'mirdan qaytganda chek yopiladi: tuzalganlar shu chekning 1-sorti (first_sort_qty). Quti kodi va stikerlar
    o'zgarmaydi (oltin qoida) — chek yangi qog'oz, QR'i qutining o'sha kodi. Eski "TAMIR:<box_code>" = 1-chek."""
    box = models.ForeignKey(Box, on_delete=models.CASCADE, related_name='repair_receipts', verbose_name="Quti")
    cycle = models.PositiveSmallIntegerField(default=1, verbose_name="Ta'mir aylanmasi (1, 2, ...)")
    quantity = models.PositiveIntegerField(verbose_name="Ta'mirga yuborilgan soni")
    details = models.JSONField(default=list, blank=True, verbose_name="Har dona: operatsiya va tikuvchi")
    inspector = models.ForeignKey(User, on_delete=models.SET_NULL, null=True, blank=True, related_name='+', verbose_name="OTK")
    operator_name = models.CharField(max_length=150, blank=True, verbose_name="OTK nazoratchisi")
    created_log = models.ForeignKey('BoxQualityInspectionLog', on_delete=models.SET_NULL, null=True, blank=True,
                                    related_name='+', verbose_name="Ta'mirga yuborgan tekshiruv")
    returned_log = models.ForeignKey('BoxQualityInspectionLog', on_delete=models.SET_NULL, null=True, blank=True,
                                     related_name='+', verbose_name="Ta'mirdan qaytgan tekshiruv")
    returned_at = models.DateTimeField(null=True, blank=True, verbose_name="Ta'mirdan qaytgan vaqt")
    first_sort_qty = models.PositiveIntegerField(default=0, verbose_name="Shu chekdan chiqqan 1-sort")
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        verbose_name = "Ta'mir cheki"
        verbose_name_plural = "Ta'mir cheklari"
        ordering = ['-created_at']
        constraints = [models.UniqueConstraint(fields=['box', 'cycle'], name='repair_receipt_box_cycle')]

    @property
    def qr_text(self):
        return f"TAMIR{self.cycle}:{self.box.box_code}"

    @property
    def is_open(self):
        return self.returned_at is None

    def __str__(self):
        return f"{self.qr_text} ({self.quantity} dona)"


class PackingBatch(models.Model):
    """Sanoqchining bitta taxlovchi bo'yicha ro'yxati (egasi talabi 2026-11-14): avval taxlovchi badge'i, keyin uning
    qog'ozlari (CONTROL stikeri, TAMIRn cheki) — har biri haqiqiy son bilan. "Saqlash va yuborish" (SENT) bilan
    hammasi shu taxlovchi hisobiga yoziladi va upakovkaning 1-sort balansiga tushadi. Ochiq ro'yxatdagi qog'oz band
    hisoblanadi (boshqa planshetda qayta urib bo'lmaydi)."""

    class Status(models.TextChoices):
        OPEN = 'OPEN', "Sanoqchi ro'yxatida"
        SENT = 'SENT', "Upakovkaga yuborildi"

    counter = models.ForeignKey(User, on_delete=models.PROTECT, related_name='packing_batches', verbose_name="Sanoqchi")
    worker = models.ForeignKey(Worker, on_delete=models.PROTECT, related_name='packing_batches', verbose_name="Taxlovchi")
    status = models.CharField(max_length=10, choices=Status.choices, default=Status.OPEN, db_index=True)
    screen_number = models.PositiveSmallIntegerField(null=True, blank=True, db_index=True, verbose_name="Patok raqami")
    created_at = models.DateTimeField(auto_now_add=True)
    sent_at = models.DateTimeField(null=True, blank=True, verbose_name="Yuborilgan vaqt")

    class Meta:
        verbose_name = "Taxlovchi ro'yxati (sanoqchi)"
        verbose_name_plural = "Taxlovchi ro'yxatlari (sanoqchi)"
        ordering = ['-created_at']

    def __str__(self):
        return f"{self.worker} · {self.get_status_display()}"


class PackerScreen(models.Model):
    """Taxlovchilar TV ekrani (egasi talabi 2026-11-14): 3 ta, sex ekranlarida alohida. Har biriga patoklar bir marta
    biriktiriladi — shu patoklar qutilarini taxlagan taxlovchilar (sanoqchi yuborgan ro'yxatlar) shu ekranda.
    Ko'rinishi chevarlar TV'si bilan bir xil (norma 1000, foiz = ball / norma), faqat headeri boshqacha."""
    number = models.PositiveSmallIntegerField(unique=True, verbose_name="Ekran raqami")
    name = models.CharField(max_length=60, blank=True, verbose_name="Nomi")
    patoks = models.CharField(max_length=200, blank=True, verbose_name="Patoklar (raqamlar, vergul bilan)")
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        verbose_name = "Taxlovchilar ekrani"
        verbose_name_plural = "Taxlovchilar ekranlari"
        ordering = ['number']

    @property
    def patok_list(self):
        return sorted({int(x) for x in self.patoks.split(',') if x.strip().isdigit()})

    @property
    def title(self):
        return self.name or f"TAXLOV-{self.number}"

    def __str__(self):
        return self.title


class PackingScan(models.Model):
    """Qog'oz (CONTROL stikeri yoki TAMIRn cheki) urildi: shu qism (OTK 1-sorti yoki shu chekdan tuzalgan 1-sort)
    taxlovchi hisobiga. Sanoqchi urganda ro'yxatga (batch) tushadi; batch'siz eski skanlar — taxlovchi tabidan."""

    class Source(models.TextChoices):
        CONTROL = 'CONTROL', "OTK 1-sorti (CONTROL stikeri)"
        TAMIR = 'TAMIR', "Ta'mirdan chiqqan 1-sort (ta'mir cheki)"

    box = models.ForeignKey(Box, on_delete=models.CASCADE, related_name='packing_scans', verbose_name="Quti")
    source = models.CharField(max_length=10, choices=Source.choices, verbose_name="Qism")
    worker = models.ForeignKey(Worker, on_delete=models.PROTECT, related_name='packing_scans', verbose_name="Taxlovchi")
    repair_receipt = models.ForeignKey(RepairReceipt, on_delete=models.PROTECT, null=True, blank=True,
                                       related_name='packing_scans', verbose_name="Ta'mir cheki (TAMIR qismi)")
    batch = models.ForeignKey(PackingBatch, on_delete=models.PROTECT, null=True, blank=True, related_name='scans',
                              verbose_name="Sanoqchi ro'yxati")
    screen_number = models.PositiveSmallIntegerField(null=True, blank=True, db_index=True, verbose_name="Patok raqami")
    quantity = models.PositiveIntegerField(verbose_name="Soni")
    terminal_user = models.ForeignKey(User, on_delete=models.SET_NULL, null=True, blank=True, related_name='+', verbose_name="Terminal")
    scanned_at = models.DateTimeField(auto_now_add=True, db_index=True, verbose_name="Urilgan vaqt")
    is_cancelled = models.BooleanField(default=False, db_index=True, verbose_name="Bekor qilingan")
    cancelled_at = models.DateTimeField(null=True, blank=True)
    cancelled_by = models.ForeignKey(User, on_delete=models.SET_NULL, null=True, blank=True, related_name='+', verbose_name="Bekor qilgan")
    # Taxlovchi puli (egasi talabi 2026-11-14): sanoqchi "Saqlash va yuborish" bosganda yoziladi — dona × shablondagi
    # "OTK Control/Taxlov" narxi, yuborilgan vaqt (credited_at) kuniga. Chevar stikerlari kabi: narx o'zgarsa muzlatilmagan
    # yozuvlar yangi narxga o'tadi, oy muzlatilsa qulflanadi. credited_at bo'sh (ochiq ro'yxat, eski taxlovchi tabi) — pul yo'q.
    price_per_unit = models.DecimalField(max_digits=12, decimal_places=2, default=Decimal('0.00'), verbose_name="Narx (dona)")
    total_amount = models.DecimalField(max_digits=14, decimal_places=2, default=Decimal('0.00'), verbose_name="Summa")
    credited_at = models.DateTimeField(null=True, blank=True, db_index=True, verbose_name="Pul yozilgan vaqt")
    is_frozen = models.BooleanField(default=False, db_index=True, verbose_name="Muzlatilgan")
    frozen_at = models.DateTimeField(null=True, blank=True)

    class Meta:
        verbose_name = "Taxlovchi skani"
        verbose_name_plural = "Taxlovchi skanlari"
        ordering = ['-scanned_at']
        indexes = [models.Index(fields=['box', 'source', 'is_cancelled'], name='pack_scan_box_src_idx')]

    def __str__(self):
        return f"{self.box.box_code} {self.source}: {self.quantity} ({self.worker})"


def generate_basket_code():
    """2-sort savati kodi "SV-123456" (6 xonali, takrorlanmas) — keyin tizimdan qidirib topish uchun."""
    import random
    while True:
        code = f"SV-{random.randint(100000, 999999)}"
        if not SecondSortBatch.objects.filter(code=code).exists():
            return code


class SecondSortBatch(models.Model):
    """Sanoqchining 2-sort savati (egasi talabi 2026-11-14): patokdagi 2-sortni zakaz × model × razmer qatorlari
    bo'yicha tasdiqlab savatga oladi → "Upakovkaga jo'natish" (SENT, kutilmoqda) → upakovka masteri tekshirib qabul
    qiladi (ACCEPTED — upakovkaning 2-sort balansiga) yoki sabab bilan qaytaradi (RETURNED — sanoqchi tuzatib qayta
    yuboradi). Har savatning "SV-123456" kodi bor."""

    class Status(models.TextChoices):
        BASKET = 'BASKET', "Sanoqchi savatida"
        SENT = 'SENT', "Upakovkada kutilmoqda"
        ACCEPTED = 'ACCEPTED', "Upakovka qabul qildi"
        RETURNED = 'RETURNED', "Upakovka qaytardi"

    code = models.CharField(max_length=12, unique=True, null=True, blank=True, verbose_name="Savat kodi (SV-123456)")
    counter = models.ForeignKey(User, on_delete=models.PROTECT, related_name='second_sort_batches', verbose_name="Sanoqchi")
    status = models.CharField(max_length=10, choices=Status.choices, default=Status.BASKET, db_index=True)
    created_at = models.DateTimeField(auto_now_add=True)
    sent_at = models.DateTimeField(null=True, blank=True, verbose_name="Jo'natilgan vaqt")
    accepted_at = models.DateTimeField(null=True, blank=True, verbose_name="Qabul qilingan vaqt")
    accepted_by = models.ForeignKey(User, on_delete=models.SET_NULL, null=True, blank=True, related_name='+',
                                    verbose_name="Qabul qilgan master")
    returned_at = models.DateTimeField(null=True, blank=True, verbose_name="Qaytarilgan vaqt")
    returned_by = models.ForeignKey(User, on_delete=models.SET_NULL, null=True, blank=True, related_name='+',
                                    verbose_name="Qaytargan master")
    return_reason = models.CharField(max_length=300, blank=True, verbose_name="Qaytarish sababi")

    class Meta:
        verbose_name = "2-sort savati"
        verbose_name_plural = "2-sort savatlari"
        ordering = ['-created_at']

    def save(self, *args, **kwargs):
        if not self.code:
            self.code = generate_basket_code()
        super().save(*args, **kwargs)

    def __str__(self):
        return f"{self.code or self.id} ({self.get_status_display()})"


class ReceiptPrinter(models.Model):
    """OTK chek printeri (egasi talabi 2026-11-11): patok OTK stolidagi termo printer (ESC/POS).
    host — LAN printer IP manzili (9100-port), "usb:<navbat nomi>" (agent kompyuteridagi USB printer) yoki "tablet"
    (planshetga USB bilan ulangan printer — cheklarni planshetdagi android_print ilovasi o'z patoki bo'yicha oladi).
    Server chekni navbatga qo'yadi, fabrikadagi pechat agenti (print_agent/) uni printerga yuboradi."""
    screen_number = models.PositiveSmallIntegerField(unique=True, verbose_name="Patok raqami (1..40)")
    host = models.CharField(max_length=100, verbose_name="Printer (IP yoki usb:nomi)")
    port = models.PositiveIntegerField(default=9100, verbose_name="Port")
    is_active = models.BooleanField(default=True, verbose_name="Faol")
    # host = "tablet": printer patok OTK planshetiga USB bilan ulangan, cheklarni planshetdagi Terry Jar Print ilovasi oladi
    last_seen_at = models.DateTimeField(null=True, blank=True, verbose_name="Planshet oxirgi marta ulangan")
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        verbose_name = "Chek printeri"
        verbose_name_plural = "Chek printerlari"
        ordering = ['screen_number']

    def __str__(self):
        return f"Printer #{self.screen_number} ({self.host})"


class PrintJob(models.Model):
    """Chop etish navbati: agent PENDING (yoki 60 s dan beri javobsiz SENDING) cheklarni oladi va natijani qaytaradi."""
    class Status(models.TextChoices):
        PENDING = 'PENDING', 'Navbatda'
        SENDING = 'SENDING', 'Agentda'
        PRINTED = 'PRINTED', 'Chiqdi'
        FAILED = 'FAILED', 'Xato'

    printer = models.ForeignKey(ReceiptPrinter, on_delete=models.CASCADE, related_name='jobs', verbose_name="Printer")
    box = models.ForeignKey('Box', on_delete=models.SET_NULL, null=True, blank=True, related_name='print_jobs')
    inspection_log = models.ForeignKey('BoxQualityInspectionLog', on_delete=models.SET_NULL, null=True, blank=True,
                                       related_name='print_jobs')
    title = models.CharField(max_length=200, blank=True, verbose_name="Qisqa tavsif")
    payload = models.TextField(verbose_name="ESC/POS (base64)")
    status = models.CharField(max_length=10, choices=Status.choices, default=Status.PENDING, db_index=True)
    attempts = models.PositiveIntegerField(default=0)
    error = models.CharField(max_length=300, blank=True)
    created_at = models.DateTimeField(auto_now_add=True, db_index=True)
    sent_at = models.DateTimeField(null=True, blank=True)
    printed_at = models.DateTimeField(null=True, blank=True)

    class Meta:
        verbose_name = "Chek (navbat)"
        verbose_name_plural = "Cheklar navbati"
        ordering = ['-created_at']


def generate_dispatch_code():
    """2-sort jo'natma kodi "JS-123456" (6 xonali, takrorlanmas) — hisobot va tarixda qidirish uchun."""
    import random
    while True:
        code = f"JS-{random.randint(100000, 999999)}"
        if not SecondSortDispatch.objects.filter(code=code).exists():
            return code


class SecondSortDispatchType(models.Model):
    """2-sort balansidan jo'natish turlari / sabablari (egasi talabi 2026-11-18):
    Sotuvga, Zakaz uchun, Qayta omborga va keyinchalik qo'shiladigan boshqa turlar."""

    class Color(models.TextChoices):
        EMERALD = 'emerald', 'Yashil'
        CYAN = 'cyan', 'Moviy'
        AMBER = 'amber', 'Sariq'
        ORANGE = 'orange', "Zarg'aldoq"
        VIOLET = 'violet', 'Binafsha'
        ROSE = 'rose', 'Qizil'
        SLATE = 'slate', 'Kulrang'

    name = models.CharField(max_length=100, unique=True, verbose_name="Tur nomi")
    description = models.CharField(max_length=250, blank=True, verbose_name="Izoh")
    color = models.CharField(max_length=20, choices=Color.choices, default=Color.AMBER, verbose_name="Rang")
    sort_order = models.PositiveSmallIntegerField(default=10, verbose_name="Tartib")
    is_active = models.BooleanField(default=True, db_index=True, verbose_name="Faol")
    created_by = models.ForeignKey(User, on_delete=models.SET_NULL, null=True, blank=True, related_name='+',
                                   verbose_name="Yaratgan")
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        verbose_name = "2-sort jo'natish turi"
        verbose_name_plural = "2-sort jo'natish turlari"
        ordering = ['sort_order', 'id']

    def __str__(self):
        return self.name


class SecondSortDispatch(models.Model):
    """Upakovka 2-sort balansidan chiqim (jo'natma) hujjati: bitta razmer yoki har xil zakaz/modellarni yig'ib jo'natish."""

    code = models.CharField(max_length=12, unique=True, null=True, blank=True,
                            verbose_name="Jo'natma kodi (JS-123456)")
    dispatch_type = models.ForeignKey(SecondSortDispatchType, on_delete=models.PROTECT,
                                      related_name='dispatches', verbose_name="Jo'natish turi")
    note = models.CharField(max_length=300, blank=True, verbose_name="Izoh")
    dispatched_by = models.ForeignKey(User, on_delete=models.PROTECT, related_name='second_sort_dispatches',
                                      verbose_name="Jo'natgan")
    dispatched_at = models.DateTimeField(default=timezone.now, db_index=True, verbose_name="Jo'natilgan vaqt")
    is_cancelled = models.BooleanField(default=False, db_index=True, verbose_name="Bekor qilingan")
    cancelled_at = models.DateTimeField(null=True, blank=True, verbose_name="Bekor qilingan vaqt")
    cancelled_by = models.ForeignKey(User, on_delete=models.SET_NULL, null=True, blank=True, related_name='+',
                                     verbose_name="Bekor qilgan")
    cancel_reason = models.CharField(max_length=300, blank=True, verbose_name="Bekor qilish sababi")

    class Meta:
        verbose_name = "2-sort jo'natmasi"
        verbose_name_plural = "2-sort jo'natmalari"
        ordering = ['-dispatched_at', '-id']

    def save(self, *args, **kwargs):
        if not self.code:
            self.code = generate_dispatch_code()
        super().save(*args, **kwargs)

    @property
    def total_qty(self):
        return sum(item.quantity for item in self.items.all())

    def __str__(self):
        return f"{self.code or self.id} — {self.dispatch_type}"


class SecondSortDispatchItem(models.Model):
    """2-sort jo'natmasidagi zakaz × model × razmer qatori."""

    dispatch = models.ForeignKey(SecondSortDispatch, on_delete=models.CASCADE, related_name='items',
                                 verbose_name="Jo'natma")
    order = models.ForeignKey(Order, on_delete=models.CASCADE, related_name='second_sort_dispatch_items',
                              verbose_name="Zakaz")
    article = models.ForeignKey(Article, on_delete=models.SET_NULL, null=True, blank=True,
                                related_name='second_sort_dispatch_items', verbose_name="Model (Artikul)")
    razmer = models.CharField(max_length=50, blank=True, default='', verbose_name="Razmer")
    quantity = models.PositiveIntegerField(verbose_name="Soni")

    class Meta:
        verbose_name = "2-sort jo'natma qatori"
        verbose_name_plural = "2-sort jo'natma qatorlari"
        ordering = ['id']
        indexes = [models.Index(fields=['order', 'article', 'razmer'], name='ss_disp_ord_art_sz_idx')]

    def __str__(self):
        art_code = self.article.code if self.article else '—'
        return f"{self.order.order_number} · {art_code} ({self.razmer or '—'}): {self.quantity}"



# ---------------------------------------------------------------------------------------------------------------------
# Yangi meto oqimi (egasi talabi 2026-11-19, production/meto_flow.py): konteynerlar — ko'p marta ishlatiladigan idishlar,
# har biriga doimiy QR yorliq (KONT-000123, hech qachon o'zgarmaydi; yorliq yo'qolsa o'sha ID qayta chop etiladi).
# Katta konteyner stikerli qutiga (Box), kichik (ta'mir) konteyner ta'mir chekiga 1:1 bog'lanadi. Pastal: meto → tasnif →
# meto sklad (kg, biriktirish) → Koson patogi yoki Uychi yuk xati; har jo'natish/qabulda hamma konteyner skaner qilinadi.
# ---------------------------------------------------------------------------------------------------------------------

BRANCH_CHOICES = [('HQ', 'Kosonsoy (Bosh bino)'), ('UYCHI', 'Uychi')]


class Container(models.Model):
    class Kind(models.TextChoices):
        BIG = 'BIG', 'Katta'
        SMALL = 'SMALL', "Kichik (ta'mir)"

    class Status(models.TextChoices):
        EMPTY = 'EMPTY', "Bo'sh"
        FILLED = 'FILLED', 'Skladda'
        IN_TRANSIT = 'IN_TRANSIT', "Yo'lda"
        AT_PATOK = 'AT_PATOK', 'Patokda'
        IN_REPAIR = 'IN_REPAIR', "Ta'mirda"

    number = models.PositiveIntegerField(unique=True, verbose_name="Raqami")
    kind = models.CharField(max_length=10, choices=Kind.choices, default=Kind.BIG, db_index=True, verbose_name="Turi")
    branch = models.CharField(max_length=20, choices=BRANCH_CHOICES, default='HQ', db_index=True, verbose_name="Filial")
    status = models.CharField(max_length=12, choices=Status.choices, default=Status.EMPTY, db_index=True,
                              verbose_name="Holati")
    box = models.OneToOneField('Box', on_delete=models.SET_NULL, null=True, blank=True, related_name='container',
                               verbose_name="Quti (katta konteyner)")
    repair_receipt = models.OneToOneField('RepairReceipt', on_delete=models.SET_NULL, null=True, blank=True,
                                          related_name='container', verbose_name="Ta'mir cheki (kichik konteyner)")
    linked_at = models.DateTimeField(null=True, blank=True, verbose_name="Biriktirilgan")
    print_count = models.PositiveIntegerField(default=0, verbose_name="Yorliq chiqarilgan")
    last_printed_at = models.DateTimeField(null=True, blank=True, verbose_name="Oxirgi yorliq")
    created_at = models.DateTimeField(auto_now_add=True, verbose_name="Yaratilgan")
    created_by = models.ForeignKey(User, on_delete=models.SET_NULL, null=True, blank=True, related_name='+',
                                   verbose_name="Yaratgan")

    class Meta:
        verbose_name = "Konteyner"
        verbose_name_plural = "Konteynerlar"
        ordering = ['number']

    @property
    def code(self):
        return f"KONT-{self.number:06d}"

    def __str__(self):
        return f"{self.code} ({self.get_kind_display()})"


class ContainerEvent(models.Model):
    """Konteyner tarixi — kim, qachon, qayerda (qaysi quti bilan)."""
    class Action(models.TextChoices):
        CREATED = 'CREATED', 'Yaratildi'
        PRINTED = 'PRINTED', 'Yorliq chiqarildi'
        LINKED = 'LINKED', 'Qutiga biriktirildi'
        UNLINKED = 'UNLINKED', 'Biriktirish bekor qilindi'
        DISPATCHED = 'DISPATCHED', 'Patokka berildi'
        LOADED = 'LOADED', 'Yuk xatiga yuklandi'
        RECEIVED = 'RECEIVED', 'Qabul qilindi'
        RETURNED = 'RETURNED', 'Qaytarildi'
        REPAIR = 'REPAIR', "Ta'mirga olindi"
        RELEASED = 'RELEASED', "Bo'shadi"

    container = models.ForeignKey(Container, on_delete=models.CASCADE, related_name='events', verbose_name="Konteyner")
    action = models.CharField(max_length=20, choices=Action.choices, verbose_name="Harakat")
    branch = models.CharField(max_length=20, blank=True, verbose_name="Filial")
    box = models.ForeignKey('Box', on_delete=models.SET_NULL, null=True, blank=True, related_name='+',
                            verbose_name="Quti")
    user = models.ForeignKey(User, on_delete=models.SET_NULL, null=True, blank=True, related_name='+',
                             verbose_name="Kim")
    note = models.CharField(max_length=200, blank=True, verbose_name="Izoh")
    created_at = models.DateTimeField(auto_now_add=True, db_index=True, verbose_name="Vaqt")

    class Meta:
        verbose_name = "Konteyner harakati"
        verbose_name_plural = "Konteyner harakatlari"
        ordering = ['-created_at', '-id']

    def __str__(self):
        return f"{self.container.code} · {self.get_action_display()}"


class PastalFlow(models.Model):
    """Yangi meto oqimidagi pastal (beta zakaz, belgi yoqilgandan keyin kesilgan): bosqich, kim/qachon, qaysi filialda."""
    class Stage(models.TextChoices):
        METO_WAIT = 'METO_WAIT', "Meto kutmoqda"
        METO_WORK = 'METO_WORK', "Meto bo'lmoqda"
        TASNIF_WAIT = 'TASNIF_WAIT', "Tasnif kutmoqda"
        TASNIF_WORK = 'TASNIF_WORK', "Tasnif bo'lmoqda"
        SKLAD = 'SKLAD', 'Skladda'
        IN_TRANSIT = 'IN_TRANSIT', "Yo'lda (yuk xati)"
        AT_PATOK = 'AT_PATOK', 'Patokka berildi'

    batch = models.OneToOneField(CuttingBatch, on_delete=models.CASCADE, related_name='flow', verbose_name="Pastal")
    stage = models.CharField(max_length=20, choices=Stage.choices, default=Stage.METO_WAIT, db_index=True,
                             verbose_name="Bosqich")
    branch = models.CharField(max_length=20, choices=BRANCH_CHOICES, default='HQ', db_index=True, verbose_name="Qayerda")
    meto_taken_by = models.ForeignKey(User, on_delete=models.SET_NULL, null=True, blank=True, related_name='+')
    meto_taken_at = models.DateTimeField(null=True, blank=True)
    meto_done_by = models.ForeignKey(User, on_delete=models.SET_NULL, null=True, blank=True, related_name='+')
    meto_done_at = models.DateTimeField(null=True, blank=True, db_index=True)
    meto_note = models.CharField(max_length=300, blank=True, verbose_name="Meto izohi")
    tasnif_taken_by = models.ForeignKey(User, on_delete=models.SET_NULL, null=True, blank=True, related_name='+')
    tasnif_taken_at = models.DateTimeField(null=True, blank=True)
    tasnif_done_by = models.ForeignKey(User, on_delete=models.SET_NULL, null=True, blank=True, related_name='+')
    tasnif_done_at = models.DateTimeField(null=True, blank=True, db_index=True)
    tasnif_return_reason = models.CharField(max_length=300, blank=True, verbose_name="Tasnifdan qaytarish sababi")
    tasnif_returned_by = models.ForeignKey(User, on_delete=models.SET_NULL, null=True, blank=True, related_name='+')
    tasnif_returned_at = models.DateTimeField(null=True, blank=True)
    boxes_split_by = models.ForeignKey(User, on_delete=models.SET_NULL, null=True, blank=True, related_name='+')
    boxes_split_at = models.DateTimeField(null=True, blank=True)
    sklad_received_by = models.ForeignKey(User, on_delete=models.SET_NULL, null=True, blank=True, related_name='+')
    sklad_received_at = models.DateTimeField(null=True, blank=True)
    patok_given_by = models.ForeignKey(User, on_delete=models.SET_NULL, null=True, blank=True, related_name='+')
    patok_given_at = models.DateTimeField(null=True, blank=True)
    # Bot patokka bergani uchun sinxron AT_PATOK ga o'tkazilgan bo'lsa — avvalgi joy "STAGE/BRANCH" (undo_bot_sync uchun)
    bot_sync_prev = models.CharField(max_length=40, blank=True, default='', verbose_name="Sinxrongacha joyi")
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        verbose_name = "Pastal (yangi meto oqimi)"
        verbose_name_plural = "Pastallar (yangi meto oqimi)"
        indexes = [
            models.Index(fields=['stage', 'branch'], name='pflow_stage_branch_idx'),
            models.Index(fields=['stage', '-meto_done_at'], name='pflow_stage_meto_done_idx'),
        ]

    def __str__(self):
        return f"{self.batch.pastal_code or self.batch.name} · {self.get_stage_display()}"


class PastalFlowSize(models.Model):
    """Razmer bo'yicha sonlar: meto soni (tugatilgach qulflanadi) va tasnif soni (stiker chop etilguncha o'zgaradi)."""
    item = models.OneToOneField(CuttingBatchItem, on_delete=models.CASCADE, related_name='flow_size',
                                verbose_name="Razmer")
    meto_qty = models.PositiveIntegerField(null=True, blank=True, verbose_name="Meto soni")
    tasnif_qty = models.PositiveIntegerField(null=True, blank=True, verbose_name="Tasnif soni")

    class Meta:
        verbose_name = "Pastal razmeri (yangi meto oqimi)"
        verbose_name_plural = "Pastal razmerlari (yangi meto oqimi)"


class Shipment(models.Model):
    """Yangi oqim yuk xati: Koson → Uychi yoki qaytarish (Uychi → Koson); har pastal alohida qabul / qaytariladi."""
    class Status(models.TextChoices):
        PENDING = 'PENDING', "Tekshiruv kutmoqda"
        IN_TRANSIT = 'IN_TRANSIT', "Yo'lda"
        CLOSED = 'CLOSED', 'Yopildi'

    number = models.CharField(max_length=20, unique=True, verbose_name="Yuk xati raqami")
    source_branch = models.CharField(max_length=20, choices=BRANCH_CHOICES, verbose_name="Jo'natuvchi")
    destination_branch = models.CharField(max_length=20, choices=BRANCH_CHOICES, verbose_name="Qabul qiluvchi")
    vehicle_number = models.CharField(max_length=50, blank=True, verbose_name="Mashina raqami")
    driver_name = models.CharField(max_length=150, blank=True, verbose_name="Haydovchi")
    driver_phone = models.CharField(max_length=50, blank=True, verbose_name="Haydovchi telefoni")
    notes = models.TextField(blank=True, verbose_name="Izoh")
    status = models.CharField(max_length=12, choices=Status.choices, default=Status.IN_TRANSIT, db_index=True)
    created_by = models.ForeignKey(User, on_delete=models.SET_NULL, null=True, blank=True, related_name='+')
    created_at = models.DateTimeField(auto_now_add=True)
    closed_at = models.DateTimeField(null=True, blank=True)

    class Meta:
        verbose_name = "Yuk xati (yangi oqim)"
        verbose_name_plural = "Yuk xatlari (yangi oqim)"
        ordering = ['-id']

    def __str__(self):
        return f"{self.number} ({self.source_branch} → {self.destination_branch})"


class ShipmentPastal(models.Model):
    class Status(models.TextChoices):
        PENDING = 'PENDING', "Tekshiruv kutmoqda"
        IN_TRANSIT = 'IN_TRANSIT', "Yo'lda"
        ACCEPTED = 'ACCEPTED', 'Qabul qilindi'
        RETURNED = 'RETURNED', 'Qaytarildi'

    shipment = models.ForeignKey(Shipment, on_delete=models.CASCADE, related_name='lines', verbose_name="Yuk xati")
    batch = models.ForeignKey(CuttingBatch, on_delete=models.CASCADE, related_name='shipment_lines',
                              verbose_name="Pastal")
    status = models.CharField(max_length=12, choices=Status.choices, default=Status.IN_TRANSIT, db_index=True)
    resolved_by = models.ForeignKey(User, on_delete=models.SET_NULL, null=True, blank=True, related_name='+')
    resolved_at = models.DateTimeField(null=True, blank=True)
    note = models.CharField(max_length=300, blank=True, verbose_name="Izoh")

    class Meta:
        verbose_name = "Yuk xatidagi pastal"
        verbose_name_plural = "Yuk xatidagi pastallar"
        unique_together = ('shipment', 'batch')
        ordering = ['id']


class AiChatJob(models.Model):
    """AI yordamchiga bitta savol va uning javobi (egasi 2026-12-11). Javob fonda tayyorlanadi; sahifa holatni
    so'rab turadi — gunicorn'ning qaysi jarayoniga tushsa ham bazadan topiladi. Oldingi savollar suhbat konteksti."""
    class Status(models.TextChoices):
        PENDING = 'PENDING', 'Kutilmoqda'
        RUNNING = 'RUNNING', 'Javob tayyorlanmoqda'
        DONE = 'DONE', 'Tayyor'
        ERROR = 'ERROR', 'Xato'

    user = models.ForeignKey(User, on_delete=models.CASCADE, related_name='ai_chat_jobs', verbose_name="Foydalanuvchi")
    question = models.TextField(verbose_name="Savol")
    answer = models.TextField(blank=True, verbose_name="Javob")
    status = models.CharField(max_length=10, choices=Status.choices, default=Status.PENDING, db_index=True)
    tool_calls = models.JSONField(default=list, blank=True, verbose_name="Chaqirilgan funksiyalar")
    error = models.TextField(blank=True)
    model_name = models.CharField(max_length=80, blank=True)
    created_at = models.DateTimeField(auto_now_add=True, db_index=True)
    finished_at = models.DateTimeField(null=True, blank=True)

    class Meta:
        verbose_name = "AI savoli"
        verbose_name_plural = "AI savollari"
        ordering = ['-created_at']

    def __str__(self):
        return f"{self.user} · {self.question[:40]}"
