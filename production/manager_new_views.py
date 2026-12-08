"""
Managerlar NEW (/managers-new/, egasi talabi 2026-11-11): menejer zakaz list va mato zakazini kiritadi.
- Menejer faqat o'zi ochgan zakazni ko'radi va tahrirlaydi. Superadmin hammasini qiladi: zakazni boshqa menejerga
  o'tkazadi, arxivlaydi.
- Status: menejer oddiy zanjirda yuradi: Qoralama → Tasdiqlash (Jarayonda, shunda avtomatik Kroy va boshqa bo'limlarda
  ochiladi va tahrirlash qulflanadi) → Tugatildi → Arxiv (1-2 oydan keyin), hamda Qoralamadan Bekor qilindi.
  "Kroyda" / "Tikuvda" qo'lda qo'yilmaydi. Superadmin barcha 5 ta status orasida o'zgartira oladi.
- Har artikul yangi yaratiladi: Article.code = "<menejer yozgan kod> · <zakaz raqami>" (kod butun tizimda takrorlanmas,
  eski artikullar menejerga ko'rsatilmaydi).
- Razmerlar har artikulda alohida (OrderItem.size_labels): bir zakazda kattalar va bolalar artikuli bo'lishi mumkin.
- Kroy ochilgach (Jarayonda, Tugatildi, Arxiv) va bekor qilingan zakazni tahrirni faqat superadmin qiladi;
  o'zgarishlar OrderChangeLog'da batafsil (razmer, mato, rasm).
- Formada xato chiqsa yuklangan rasmlar vaqtinchalik saqlanadi (sessiya tokeni), qayta tanlash shart emas.
- Test davrida bu zakazlar (Order.is_new_flow) eski sahifalarda ko'rinmaydi. Sklad va kroy keyingi bosqichlarda.
"""
import datetime
import functools
import json
import re
import time
import uuid
from collections import OrderedDict
from decimal import Decimal, InvalidOperation

from django.contrib import messages
from django.core.files.base import ContentFile
from django.core.files.storage import default_storage
from django.core.paginator import Paginator
from django.db import IntegrityError, transaction
from django.db.models import Count, Max, Q, Sum
from django.http import Http404, HttpResponse, JsonResponse
from django.shortcuts import get_object_or_404, redirect, render
from django.urls import reverse
from django.utils import timezone

from accounts.models import User
from production.gift_views import _prepare_award_image as prepare_image  # rasmni tekshiradi, 1600 px JPEG qiladi
from production.manager_new_excel import build_fabric_order_xlsx, build_order_list_xlsx
from production.manager_new_fabrics import build_order_fabric_batches, order_fabric_closure_map
from production.models import (
    Article, Box, CuttingBatch, Order, OrderChangeLog, OrderFabricReceipt, OrderItem, OrderItemFabric,
    OrderItemSize, SizeTemplate,
)

SIZE_PRESETS = (
    ("Kattalar: S (46) – 3XL (56)", "S (46), M (48), L (50), XL (52), 2XL (54), 3XL (56)"),
    ("Bolalar: 110 – 146", "110, 116, 122, 128, 134, 140, 146"),
)
STATUS_LABELS = OrderedDict([
    (Order.Status.DRAFT, "Qoralama"),
    (Order.Status.IN_PROGRESS, "Jarayonda"),
    (Order.Status.COMPLETED, "Tugatildi"),
    (Order.Status.CANCELLED, "Bekor qilindi"),
    (Order.Status.ARCHIVED, "Arxiv"),
])
# Tasdiqlangan (Jarayonda) va undan keyingi bosqichlar: tahrir va orqaga qaytarish faqat superadmin
LOCKED_STATUSES = {
    Order.Status.IN_PROGRESS,
    Order.Status.IN_CUTTING,
    Order.Status.IN_SEWING,
    Order.Status.COMPLETED,
    Order.Status.ARCHIVED,
}
# Bekor qilingan zakaz ham tahrirlanmaydi (menejer avval "Qoralama"ga qaytaradi)
EDIT_LOCKED_STATUSES = LOCKED_STATUSES | {Order.Status.CANCELLED}
FABRIC_FIELDS = ('id', 'fabric_type', 'name', 'composition', 'width_cm', 'density_gsm', 'color',
                 'factory_color_code', 'kg_per_piece', 'prosjyot_percent', 'raw_percent', 'export_date')
FABRIC_LABELS = {
    'fabric_type': "turi", 'name': "nomi", 'composition': "tarkibi", 'width_cm': "eni", 'density_gsm': "gr/m2",
    'color': "rangi", 'factory_color_code': "fabrika rang kodi", 'kg_per_piece': "1 dona kg",
    'prosjyot_percent': "prosjyot %", 'raw_percent': "xom %", 'export_date': "eksport sanasi",
}
ORDERS_PAGE_SIZE = 50
MAX_PIECES = 1_000_000          # bitta razmer / artikul soni uchun aqlli chegara (ШК adashib yozilsa ushlaydi)
MAX_WIDTH_CM = 1000
MAX_DENSITY_GSM = 2000
CODE_SEPARATOR = ' · '
ARTICLE_CODE_MAX = Article._meta.get_field('code').max_length

# Formada xato chiqqanda yuklangan rasmlar shu yerda kutadi (sessiya tokeni bilan), 24 soatdan keyin o'chadi
STASH_DIR = 'managers_new/tmp'
STASH_KEY = 'managers_new_tmp_images'
STASH_MAX_AGE = 24 * 3600

_DIGITS_RE = re.compile(r'[0-9]+')
_CYRILLIC_RE = re.compile(r'[А-Яа-яЁёЎўҚқҒғҲҳ]')
_LATIN_RE = re.compile(r'[A-Za-z]')
# Faqat taqqoslash uchun (razmer takrorini topish): ko'rinishi bir xil kirill harflari lotinchaga. Kiritilgan matn
# o'zgartirilmaydi.
_HOMOGLYPHS = str.maketrans('авекмнорстухі', 'abekmhopctyxi')


def _max_len(model, field_name):
    return model._meta.get_field(field_name).max_length


def manager_new_required(view):
    @functools.wraps(view)
    def wrapper(request, *args, **kwargs):
        if not request.user.is_authenticated:
            return redirect(f"{reverse('root_login')}?next={request.path}")
        if not request.user.is_manager():
            messages.error(request, "Bu bo'lim faqat menejer va superadmin uchun.")
            return redirect('root_login')
        return view(request, *args, **kwargs)
    return wrapper


def _get_order(request, order_id):
    """Menejer faqat o'z zakazini ochadi (boshqasiniki 404), superadmin hammasini."""
    order = get_object_or_404(Order.objects.select_related('manager'), id=order_id, is_new_flow=True)
    if not (request.user.is_superadmin() or order.manager_id == request.user.id):
        raise Http404("Zakaz topilmadi")
    return order


def _can_edit(user, order):
    return user.is_superadmin() or order.status not in EDIT_LOCKED_STATUSES


def _can_receive_fabric(user, order):
    """Sklad qabulini kiritish: arxivlanmagan/bekor qilinmagan zakazda menejer ham, superadmin esa har doim."""
    return user.is_superadmin() or order.status not in (Order.Status.ARCHIVED, Order.Status.CANCELLED)


def _lock_message(order):
    if order.status == Order.Status.CANCELLED:
        return "Bekor qilingan zakazni tahrirlash uchun avval statusni «Qoralama»ga qaytaring."
    if order.status in (Order.Status.IN_PROGRESS, Order.Status.IN_CUTTING, Order.Status.IN_SEWING):
        return "Tasdiqlangan (jarayondagi) zakaz kroy va boshqa bo'limlarda ochiq — uni faqat superadmin o'zgartira oladi."
    return "Tugatilgan yoki arxivlangan zakazni faqat superadmin o'zgartira oladi."


def _manager_allowed_targets(order):
    """Menejer joriy statusdan qaysi keyingi statuslarga o'tkaza olishini qaytaradi."""
    if order.status in (Order.Status.DRAFT, Order.Status.CONFIRMED):
        return [Order.Status.IN_PROGRESS, Order.Status.CANCELLED]
    if order.status in (Order.Status.IN_PROGRESS, Order.Status.IN_CUTTING, Order.Status.IN_SEWING):
        return [Order.Status.COMPLETED]
    if order.status == Order.Status.COMPLETED:
        return [Order.Status.ARCHIVED]
    if order.status == Order.Status.CANCELLED:
        return [Order.Status.DRAFT] if not _has_production(order) else []
    return []


_MANAGER_ACTION_SPECS = {
    Order.Status.IN_PROGRESS: {
        'label': "Tasdiqlash (Jarayonga)",
        'icon': 'fa-check',
        'btn_class': 'bg-emerald-600 hover:bg-emerald-500 text-white',
        'confirm': "Zakaz tasdiqlansinmi? Tasdiqlangach avtomatik Kroy va boshqa bo'limlarda ochiladi va tahrirlash qulflanadi.",
    },
    Order.Status.COMPLETED: {
        'label': "Tugatildi",
        'icon': 'fa-flag-checkered',
        'btn_class': 'bg-emerald-600 hover:bg-emerald-500 text-white',
        'confirm': "Zakaz to'liq bitdimi? Tugatildi holatiga o'tkazilsinmi?",
    },
    Order.Status.ARCHIVED: {
        'label': "Arxivga joylash",
        'icon': 'fa-box-archive',
        'btn_class': 'bg-slate-700 hover:bg-slate-600 text-white',
        'confirm': "Zakaz arxivga joylansinmi?",
    },
    Order.Status.CANCELLED: {
        'label': "Bekor qilish",
        'icon': 'fa-ban',
        'btn_class': 'bg-rose-500/10 hover:bg-rose-600 hover:text-white border border-rose-500/40 text-rose-400',
        'confirm': "Zakaz bekor qilinsinmi?",
    },
    Order.Status.DRAFT: {
        'label': "Qoralamaga qaytarish",
        'icon': 'fa-rotate-left',
        'btn_class': 'bg-sky-600/20 hover:bg-sky-600 hover:text-white border border-sky-500/40 text-sky-300',
        'confirm': "",
    },
}


def _manager_status_actions(order):
    return [
        {'status': st, **_MANAGER_ACTION_SPECS[st]}
        for st in _manager_allowed_targets(order)
    ]


def _status_choices(user, order):
    """Shu foydalanuvchi shu zakazga qo'ya oladigan statuslar (bo'sh ro'yxat — statusni o'zgartira olmaydi)."""
    if user.is_superadmin():
        return list(STATUS_LABELS.items())
    return [(key, STATUS_LABELS[key]) for key in _manager_allowed_targets(order)]


def _active_managers():
    return User.objects.filter(role=User.Role.MANAGER, is_active=True).order_by('first_name', 'username')


def _log(order, user, message):
    OrderChangeLog.objects.create(order=order, user=user, message=message[:300])


def _log_parts(order, user, prefix, parts):
    """Uzun o'zgarishlar ro'yxatini 300 belgilik yozuvlarga bo'lib yozadi (hech narsa kesilib qolmasin)."""
    if not parts:
        _log(order, user, prefix)
        return
    line = f"{prefix}: {parts[0]}"
    for part in parts[1:]:
        if len(line) + 2 + len(part) > 300:
            _log(order, user, line)
            line = f"{prefix} (davomi): {part}"
        else:
            line = f"{line}; {part}"
    _log(order, user, line)


def _fmt_num(number):
    return f"{number:,}".replace(',', ' ')


def _split_sizes(text):
    return [part.strip() for part in (text or '').split(',') if part.strip()]


def _parse_sizes(text):
    sizes = []
    for size in _split_sizes(text):
        if size not in sizes:
            sizes.append(size)
    return sizes


def _size_key(size):
    return re.sub(r'\s+', '', size.casefold().translate(_HOMOGLYPHS))


def _size_problems(sizes):
    """Takror (katta-kichik harf, bo'sh joy, kirill/lotin farqi bilan) va aralash yozuvli razmer nomlari."""
    errors = []
    seen = {}
    for size in sizes:
        if _CYRILLIC_RE.search(size) and _LATIN_RE.search(size):
            errors.append(f"«{size}» razmerida kirill va lotin harflari aralash — klaviatura tilini tekshiring")
        key = _size_key(size)
        if key in seen:
            if seen[key] == size:
                errors.append(f"«{size}» razmeri ikki marta yozilgan")
            else:
                errors.append(f"«{seen[key]}» va «{size}» bir xil razmer (katta-kichik harf, bo'sh joy yoki "
                              f"kirill/lotin harfi farqi)")
        else:
            seen[key] = size
    return errors


def _gtin_valid(code):
    """ШК (EAN-8, UPC-A, EAN-13, GTIN-14): faqat raqam va oxirgi nazorat raqami to'g'ri."""
    if len(code) not in (8, 12, 13, 14) or not _DIGITS_RE.fullmatch(code):
        return False
    digits = [int(ch) for ch in code]
    total = sum(d * (3 if i % 2 == 0 else 1) for i, d in enumerate(reversed(digits[:-1])))
    return (10 - total % 10) % 10 == digits[-1]


def _parse_int(value, label, errors, required=False, max_value=MAX_PIECES):
    text = str(value or '').strip().replace(' ', '').replace(' ', '')
    if not text:
        if required:
            errors.append(f"{label}ni kiriting")
        return None
    if not _DIGITS_RE.fullmatch(text):
        errors.append(f"{label} butun son bo'lishi kerak")
        return None
    number = int(text)
    if number > max_value:
        errors.append(f"{label} juda katta ({_fmt_num(number)}) — ko'pi bilan {_fmt_num(max_value)}")
        return None
    return number


def _parse_decimal(value, label, errors, required=False, field=None):
    """field (DecimalField) berilsa, bazadagi chegaralar ham tekshiriladi (aks holda PostgreSQL 500 beradi)."""
    text = str(value or '').strip().replace(' ', '').replace(' ', '').replace(',', '.')
    if not text:
        if required:
            errors.append(f"{label}ni kiriting")
        return None
    try:
        number = Decimal(text)
    except InvalidOperation:
        errors.append(f"{label} son bo'lishi kerak")
        return None
    if not number.is_finite():
        errors.append(f"{label} son bo'lishi kerak")
        return None
    if number < 0:
        errors.append(f"{label} manfiy bo'lmaydi")
        return None
    if field is not None:
        places = field.decimal_places
        if number.normalize().as_tuple().exponent < -places:
            errors.append(f"{label}: verguldan keyin ko'pi bilan {places} ta raqam")
            return None
        limit = Decimal(10) ** (field.max_digits - places)
        if number >= limit:
            errors.append(f"{label} juda katta — {_fmt_num(int(limit))} dan kichik bo'lsin")
            return None
    return number


def _parse_date(value, label, errors, required=False):
    text = (value or '').strip()
    if not text:
        if required:
            errors.append(f"{label}ni tanlang")
        return None
    try:
        return datetime.date.fromisoformat(text)
    except ValueError:
        errors.append(f"{label} noto'g'ri")
        return None


def _check_len(value, label, max_length, errors):
    if value and len(value) > max_length:
        errors.append(f"{label} {max_length} belgidan oshmasin")


# ---------- Fayllar: eski fayl faqat tranzaksiya muvaffaqiyatli tugagach o'chadi ----------

def _delete_files(names):
    for name in names:
        try:
            default_storage.delete(name)
        except OSError:
            pass


def _delete_files_on_commit(names):
    names = [name for name in names if name]
    if names:
        transaction.on_commit(lambda: _delete_files(names))


def _replace_image(field_file, content, prefix, new_names):
    """Yangi rasmni noyob nom bilan saqlaydi (nginx /media/ ni 7 kun keshlaydi), eskisini commit'dan keyin o'chiradi."""
    old_name = field_file.name
    field_file.save(f"{prefix}_{uuid.uuid4().hex[:12]}.jpg", content, save=False)
    new_names.append(field_file.name)
    _delete_files_on_commit([old_name])


def _clear_image(field_file):
    old_name = field_file.name
    setattr(field_file.instance, field_file.field.name, None)
    _delete_files_on_commit([old_name])


def _delete_item_files(item):
    images = [item.article.image, item.print_image] + [f.lab_card_image for f in item.fabrics.all()]
    _delete_files_on_commit([image.name for image in images if image])


# ---------- Formada xato chiqqanda rasmlarni vaqtincha saqlash ----------

def _stash_image(request, content):
    name = default_storage.save(f"{STASH_DIR}/{uuid.uuid4().hex}.jpg", content)
    token = uuid.uuid4().hex
    stash = request.session.get(STASH_KEY, {})
    stash[token] = {'name': name, 'ts': time.time()}
    request.session[STASH_KEY] = stash
    return token


def _stash_entry(request, token):
    return request.session.get(STASH_KEY, {}).get(token or '')


def _stash_url(request, token):
    entry = _stash_entry(request, token)
    return default_storage.url(entry['name']) if entry else ''


def _load_stash(request, token):
    entry = _stash_entry(request, token)
    if not entry:
        return None
    try:
        with default_storage.open(entry['name'], 'rb') as fh:
            return ContentFile(fh.read())
    except OSError:
        return None


def _drop_stash(request, tokens):
    stash = request.session.get(STASH_KEY, {})
    names = [stash.pop(token)['name'] for token in tokens if token in stash]
    if names:
        request.session[STASH_KEY] = stash
        _delete_files(names)


def _purge_stash(request):
    """24 soatdan eski vaqtinchalik rasmlarni (shu sessiyadagi va tashlab ketilgan sessiyalardagi) o'chiradi."""
    now = time.time()
    stash = request.session.get(STASH_KEY, {})
    _drop_stash(request, [token for token, entry in stash.items() if now - entry.get('ts', 0) > STASH_MAX_AGE])
    try:
        _dirs, files = default_storage.listdir(STASH_DIR)
    except (OSError, NotImplementedError):
        return
    for file_name in files:
        path = f"{STASH_DIR}/{file_name}"
        try:
            if now - default_storage.get_modified_time(path).timestamp() > STASH_MAX_AGE:
                default_storage.delete(path)
        except (OSError, NotImplementedError):
            pass


def _full_article_code(code, order_number):
    return f"{code}{CODE_SEPARATOR}{order_number}"


def _article_code_max(order_number):
    """Menejer yozadigan kodning eng ko'p uzunligi: "<kod> · <zakaz raqami>" Article.code ga sig'ishi kerak."""
    return max(1, ARTICLE_CODE_MAX - len(CODE_SEPARATOR) - len(order_number))


def _has_production(order, item=None):
    """Kesilgan yoki qutisi bor artikul/zakaz o'chirilmaydi: Article o'chsa qutilar va stikerlar ham o'chadi (oltin qoida)."""
    if item is not None:
        return Box.objects.filter(article_id=item.article_id).exists() or item.cutting_batches.exists()
    return Box.objects.filter(order=order).exists() or CuttingBatch.objects.filter(order_item__order=order).exists()


def _recount_total(order):
    order.total_quantity = order.items.aggregate(s=Sum('quantity'))['s'] or 0
    order.save(update_fields=['total_quantity'])


@manager_new_required
def order_list(request):
    orders = Order.objects.filter(is_new_flow=True).select_related('manager').annotate(
        items_count=Count('items', distinct=True))
    if not request.user.is_superadmin():
        orders = orders.filter(manager=request.user)
    elif request.GET.get('manager', '').isdigit():
        orders = orders.filter(manager_id=int(request.GET['manager']))

    status = request.GET.get('status', '')
    if status in STATUS_LABELS:
        orders = orders.filter(status=status)
    else:
        orders = orders.exclude(status=Order.Status.ARCHIVED)
    search = request.GET.get('q', '').strip()
    if search:
        orders = orders.filter(
            Q(order_number__icontains=search) | Q(client_name__icontains=search) | Q(items__article_code__icontains=search)
        ).distinct()

    page_obj = Paginator(orders.order_by('-created_at', '-id'), ORDERS_PAGE_SIZE).get_page(request.GET.get('page'))
    page_orders = list(page_obj.object_list)
    closure_map = order_fabric_closure_map([o.id for o in page_orders])
    for o in page_orders:
        o.fabric_closure = closure_map.get(o.id)
    query = request.GET.copy()
    query.pop('page', None)
    return render(request, 'managers_new/order_list.html', {
        'orders': page_orders,
        'page_obj': page_obj,
        'page_query': query.urlencode(),
        'status': status,
        'search': search,
        'status_labels': STATUS_LABELS,
        'managers': _active_managers() if request.user.is_superadmin() else [],
        'manager_filter': request.GET.get('manager', ''),
    })


@manager_new_required
def order_form(request, order_id=None):
    order = _get_order(request, order_id) if order_id else None
    if order and not _can_edit(request.user, order):
        messages.error(request, _lock_message(order))
        return redirect('managers_new:order_detail', order_id=order.id)

    values = {
        'order_number': order.order_number if order else '',
        'client_name': order.client_name if order else '',
        'order_date': order.order_date.isoformat() if order and order.order_date else datetime.date.today().isoformat(),
        'export_dates': order.export_dates if order else '',
    }
    if request.method == 'POST':
        values = {key: (request.POST.get(key) or '').strip() for key in values}
        errors = []
        number = values['order_number']
        order_date = _parse_date(values['order_date'], "Buyurtma sanasi", errors, required=True)
        if not number:
            errors.append("Zakaz raqamini yozing")
        elif len(number) > _max_len(Order, 'order_number'):
            errors.append(f"Zakaz raqami {_max_len(Order, 'order_number')} belgidan oshmasin")
        elif Order.objects.filter(order_number__iexact=number).exclude(pk=getattr(order, 'pk', None)).exists():
            errors.append(f"«{number}» raqamli zakaz tizimda allaqachon bor")
        if not values['client_name']:
            errors.append("Mijozni yozing")
        _check_len(values['client_name'], "Mijoz", _max_len(Order, 'client_name'), errors)
        _check_len(values['export_dates'], "Eksport sanalari", _max_len(Order, 'export_dates'), errors)
        if order:
            long_codes = [i.article_code for i in order.items.all() if len(_full_article_code(i.article_code, number)) > ARTICLE_CODE_MAX]
            if long_codes:
                errors.append(f"Zakaz raqami juda uzun: {', '.join(long_codes)} artikul kodi bilan birga "
                              f"{ARTICLE_CODE_MAX} belgidan oshadi")

        if errors:
            messages.error(request, '. '.join(errors) + '.')
        else:
            created = order is None
            target = order or Order(is_new_flow=True, manager=request.user, status=Order.Status.DRAFT)
            old_number = target.order_number
            try:
                with transaction.atomic():
                    target.order_number = number
                    target.client_name = values['client_name']
                    target.order_date = order_date
                    target.export_dates = values['export_dates']
                    target.save()
                    if not created and old_number != number:
                        for item in target.items.select_related('article'):
                            item.article.code = _full_article_code(item.article_code, number)
                            item.article.save(update_fields=['code'])
                    _log(target, request.user, "Zakaz yaratildi" if created else "Zakaz ma'lumotlari o'zgartirildi")
            except IntegrityError:
                if created:
                    target.pk = None
                messages.error(request, f"«{number}» zakazini saqlab bo'lmadi: zakaz raqami yoki artikul kodi tizimda "
                                        f"band (ehtimol, «Saqlash» ikki marta bosilgan). Zakazlar ro'yxatini tekshiring.")
            else:
                messages.success(request, f"«{target.order_number}» zakazi saqlandi.")
                return redirect('managers_new:order_detail', order_id=target.id)

    return render(request, 'managers_new/order_form.html', {
        'order': order,
        'values': values,
    })


@manager_new_required
def order_detail(request, order_id):
    order = _get_order(request, order_id)
    rows = []
    by_model = OrderedDict()
    totals = {'qty': 0, 'prosjyot': 0, 'finished_kg': Decimal('0'), 'raw_kg': Decimal('0')}
    for item in order.items.select_related('article').prefetch_related('sizes', 'fabrics').order_by('id'):
        size_obj_map = {s.size_name: s for s in item.sizes.all()}
        size_map = {s: obj.planned_quantity for s, obj in size_obj_map.items()}
        size_details = [
            {
                'size': s,
                'qty': size_obj_map[s].planned_quantity if s in size_obj_map else 0,
                'sub_article': size_obj_map[s].sub_article if s in size_obj_map else '',
                'barcode': size_obj_map[s].barcode if s in size_obj_map else '',
            }
            for s in item.size_list
        ]
        fabrics = list(item.fabrics.all())
        finished = sum((f.finished_kg for f in fabrics), Decimal('0'))
        raw = sum((f.raw_kg for f in fabrics), Decimal('0'))
        main_fin = sum((f.finished_kg for f in fabrics if f.fabric_type != OrderItemFabric.FabricType.ACCESSORY), Decimal('0'))
        acc_fin = sum((f.finished_kg for f in fabrics if f.fabric_type == OrderItemFabric.FabricType.ACCESSORY), Decimal('0'))
        rows.append({
            'item': item,
            'sizes': [(s, size_map.get(s, 0)) for s in item.size_list],
            'size_details': size_details,
            'has_sub_articles': any(d['sub_article'] for d in size_details),
            'has_barcodes': any(d['barcode'] for d in size_details),
            'fabrics': fabrics,
            'finished_kg': finished,
            'raw_kg': raw,
            'main_finished_kg': main_fin,
            'accessory_finished_kg': acc_fin,
        })
        name = item.article.name
        by_model[name] = by_model.get(name, 0) + item.quantity
        totals['qty'] += item.quantity
        totals['prosjyot'] += item.prosjyot or item.quantity
        totals['finished_kg'] += finished
        totals['raw_kg'] += raw

    fabric_plan = build_order_fabric_batches(order, items=[r['item'] for r in rows])
    is_super = request.user.is_superadmin()
    managers = list(_active_managers()) if is_super else []
    return render(request, 'managers_new/order_detail.html', {
        'order': order,
        'rows': rows,
        'by_model': by_model,
        'totals': totals,
        'fabric_batches': fabric_plan['batches'],
        'unmatched_receipts': fabric_plan['unmatched_receipts'],
        'fabric_summary': fabric_plan['summary'],
        'can_receive_fabric': _can_receive_fabric(request.user, order),
        'today_iso': timezone.localdate().isoformat(),
        'can_edit': _can_edit(request.user, order),
        'lock_message': _lock_message(order),
        'status_label': STATUS_LABELS.get(order.status, order.get_status_display()),
        'status_choices': _status_choices(request.user, order),
        'is_superadmin': is_super,
        'manager_actions': [] if is_super else _manager_status_actions(order),
        'managers': managers,
        'manager_in_list': any(m.id == order.manager_id for m in managers),
        'logs': order.change_logs.select_related('user')[:50],
    })


@manager_new_required
def order_status(request, order_id):
    order = _get_order(request, order_id)
    if request.method != 'POST':
        return redirect('managers_new:order_detail', order_id=order.id)
    new_status = request.POST.get('status', '')
    allowed = dict(_status_choices(request.user, order))
    if new_status not in allowed:
        if not allowed:
            messages.error(request, f"«{STATUS_LABELS.get(order.status, order.get_status_display())}» holatidagi zakaz statusini "
                                    f"faqat superadmin o'zgartiradi.")
        else:
            messages.error(request, "Bu holatga o'tkazib bo'lmaydi (faqat ruxsat etilgan bosqichga yoki superadmin orqali o'tiladi).")
    elif new_status not in (Order.Status.DRAFT, Order.Status.CANCELLED) and not order.items.exists():
        messages.error(request, "Avval kamida bitta artikul qo'shing.")
    elif new_status != order.status:
        old_status = order.status
        old_label = STATUS_LABELS.get(old_status, order.get_status_display())
        order.status = new_status
        order.save(update_fields=['status'])
        if old_status == Order.Status.DRAFT and new_status == Order.Status.IN_PROGRESS:
            _log(order, request.user, "Status: Qoralama → Jarayonda (tasdiqlandi, bo'limlarda ochildi)")
            messages.success(request, "Zakaz tasdiqlandi va Jarayonga o'tkazildi — Kroy va boshqa bo'limlarda avtomatik ochildi.")
        else:
            _log(order, request.user, f"Status: {old_label} → {STATUS_LABELS[new_status]}")
            messages.success(request, f"Status: {STATUS_LABELS[new_status]}.")
    return redirect('managers_new:order_detail', order_id=order.id)


@manager_new_required
def order_reassign(request, order_id):
    order = _get_order(request, order_id)
    if request.method != 'POST' or not request.user.is_superadmin():
        return redirect('managers_new:order_detail', order_id=order.id)
    manager_id = request.POST.get('manager_id', '')
    manager = User.objects.filter(id=manager_id, role=User.Role.MANAGER, is_active=True).first() if manager_id.isdigit() else None
    if manager is None:
        messages.error(request, "Faol menejerni tanlang.")
    elif manager.id != order.manager_id:
        old_name = (order.manager.get_full_name() or order.manager.username) if order.manager else "—"
        order.manager = manager
        order.save(update_fields=['manager'])
        new_name = manager.get_full_name() or manager.username
        _log(order, request.user, f"Menejer: {old_name} → {new_name}")
        messages.success(request, f"Zakaz {new_name} ga o'tkazildi.")
    return redirect('managers_new:order_detail', order_id=order.id)


@manager_new_required
def order_delete(request, order_id):
    order = _get_order(request, order_id)
    if request.method != 'POST':
        return redirect('managers_new:order_detail', order_id=order.id)
    if order.status != Order.Status.DRAFT or _has_production(order):
        messages.error(request, "Faqat qoralama (kesilmagan) zakazni o'chirish mumkin.")
        return redirect('managers_new:order_detail', order_id=order.id)
    number = order.order_number
    with transaction.atomic():
        items = list(order.items.select_related('article').prefetch_related('fabrics'))
        for item in items:
            _delete_item_files(item)
        Article.objects.filter(id__in=[i.article_id for i in items]).delete()
        order.delete()
    messages.success(request, f"«{number}» zakazi o'chirildi.")
    return redirect('managers_new:order_list')


def _fabric_rows_from_post(request):
    rows = []
    for idx in request.POST.getlist('fabric_row'):
        row = {key: (request.POST.get(f'fabric-{idx}-{key}') or '').strip() for key in FABRIC_FIELDS}
        if not row['fabric_type']:
            row['fabric_type'] = OrderItemFabric.FabricType.MAIN
        row['idx'] = idx
        row['lab_card'] = request.FILES.get(f'fabric-{idx}-lab_card')
        row['lab_token'] = (request.POST.get(f'fabric-{idx}-lab_card_token') or '').strip()
        if any(row[key] for key in FABRIC_FIELDS if key not in ('id', 'fabric_type', 'raw_percent')) or row['lab_card'] or row['lab_token']:
            rows.append(row)
    return rows


def _plain(value):
    """Formada ko'rsatish: Decimal oxiridagi nollarsiz (0.2550 -> 0.255, 10.00 -> 10)."""
    if value is None:
        return ''
    if isinstance(value, Decimal):
        return format(value.normalize(), 'f')
    return str(value)


def _fabric_rows_from_item(item):
    rows = []
    for fabric in item.fabrics.all():
        row = {key: _plain(getattr(fabric, key)) for key in FABRIC_FIELDS}
        row['export_date'] = fabric.export_date.isoformat() if fabric.export_date else ''
        row['idx'] = str(fabric.id)
        row['lab_card_url'] = fabric.lab_card_image.url if fabric.lab_card_image else ''
        row['lab_token'] = ''
        rows.append(row)
    return rows


def _fabric_snapshot(fabric):
    snap = {key: _plain(getattr(fabric, key)) for key in FABRIC_LABELS}
    snap['fabric_type'] = fabric.get_fabric_type_display()
    return snap


def _item_snapshot(item):
    """Artikulning tahrirdan oldingi holati (o'zgarishlar tarixi uchun)."""
    if item is None:
        return None
    return {
        'code': item.article_code,
        'name': item.article.name,
        'prosjyot': item.prosjyot,
        'comment': item.comment,
        'sizes': {s.size_name: (s.planned_quantity, s.sub_article, s.barcode) for s in item.sizes.all()},
        'fabrics': {f.id: _fabric_snapshot(f) for f in item.fabrics.all()},
    }


def _describe_changes(old, item, changed_images):
    """Eski va yangi holatni solishtirib, tarix uchun qisqa o'zgarishlar ro'yxatini qaytaradi."""
    new = _item_snapshot(item)
    parts = []
    if old['code'] != new['code']:
        parts.append(f"kod {old['code']} → {new['code']}")
    if old['name'] != new['name']:
        parts.append(f"model nomi «{old['name']}» → «{new['name']}»")
    if old['prosjyot'] != new['prosjyot']:
        parts.append(f"Просчет {old['prosjyot'] or '—'} → {new['prosjyot']}")
    if old['comment'] != new['comment']:
        parts.append("kommentariy o'zgardi")

    for size in list(old['sizes']) + [s for s in new['sizes'] if s not in old['sizes']]:
        before, after = old['sizes'].get(size), new['sizes'].get(size)
        if before is None:
            parts.append(f"+{size} {after[0]}")
        elif after is None:
            parts.append(f"−{size} ({before[0]})")
        else:
            if before[0] != after[0]:
                parts.append(f"{size} {before[0]} → {after[0]}")
            if before[1] != after[1]:
                parts.append(f"{size} subartikul «{before[1] or '—'}» → «{after[1] or '—'}»")
            if before[2] != after[2]:
                parts.append(f"{size} ШК {before[2] or '—'} → {after[2] or '—'}")

    for fabric_id, after in new['fabrics'].items():
        before = old['fabrics'].get(fabric_id)
        if before is None:
            parts.append(f"+mato «{after['name']}»")
            continue
        diffs = [f"{label} {before[key] or '—'} → {after[key] or '—'}"
                 for key, label in FABRIC_LABELS.items() if before[key] != after[key]]
        if diffs:
            parts.append(f"mato «{after['name']}»: " + ', '.join(diffs))
    for fabric_id, before in old['fabrics'].items():
        if fabric_id not in new['fabrics']:
            parts.append(f"−mato «{before['name']}»")

    parts.extend(changed_images)
    return parts


def _validate_size_template(name, raw_labels, exclude_id=None):
    """Razmer shabloni nomi va razmerlar ro'yxatini tekshiradi."""
    errors = []
    clean_name = (name or '').strip()
    raw_sizes = _split_sizes(raw_labels)
    sizes = _parse_sizes(raw_labels)
    clean_labels = ', '.join(sizes)

    if not clean_name:
        errors.append("Shablon nomini yozing")
    elif len(clean_name) > 100:
        errors.append("Shablon nomi 100 belgidan oshmasin")
    elif SizeTemplate.objects.filter(name__iexact=clean_name).exclude(pk=exclude_id).exists():
        errors.append(f"«{clean_name}» nomli shablon allaqachon bor")

    if not sizes:
        errors.append("Kamida bitta razmer kiriting")
    elif len(clean_labels) > 300 or any(len(s) > 50 for s in sizes):
        errors.append("Razmerlar juda uzun")
    else:
        errors.extend(_size_problems(raw_sizes))

    return clean_name, clean_labels, sizes, errors


def _can_manage_template(user, tpl):
    """Shablonlar umumiy: tahrirlash/o'chirishni faqat superadmin yoki uni yaratgan menejer qiladi."""
    return user.is_superadmin() or (tpl.created_by_id is not None and tpl.created_by_id == user.id)


@manager_new_required
def size_template_list(request):
    templates = list(SizeTemplate.objects.select_related('created_by').annotate(
        usage_count=Count('order_items')).order_by('sort_order', 'id'))
    for tpl in templates:
        tpl.can_manage = _can_manage_template(request.user, tpl)
    return render(request, 'managers_new/size_templates.html', {
        'templates': templates,
    })


@manager_new_required
def size_template_create(request):
    if request.method != 'POST':
        return redirect('managers_new:size_template_list')

    is_ajax = (
        request.headers.get('x-requested-with') == 'XMLHttpRequest' or
        'application/json' in request.headers.get('accept', '')
    )
    clean_name, clean_labels, sizes, errors = _validate_size_template(
        request.POST.get('name'),
        request.POST.get('size_labels'),
    )
    if errors:
        msg = '. '.join(errors) + '.'
        if is_ajax:
            return JsonResponse({'status': 'ERROR', 'message': msg}, status=400)
        messages.error(request, msg)
        return redirect('managers_new:size_template_list')

    max_order = SizeTemplate.objects.aggregate(m=Max('sort_order'))['m'] or 0
    try:
        tpl = SizeTemplate.objects.create(
            name=clean_name,
            size_labels=clean_labels,
            sort_order=max_order + 1,
            created_by=request.user,
        )
    except IntegrityError:
        msg = f"«{clean_name}» nomli shablon allaqachon bor."
        if is_ajax:
            return JsonResponse({'status': 'ERROR', 'message': msg}, status=400)
        messages.error(request, msg)
        return redirect('managers_new:size_template_list')
    if is_ajax:
        return JsonResponse({
            'status': 'OK',
            'template': {
                'id': tpl.id,
                'name': tpl.name,
                'size_labels': tpl.size_labels,
                'sizes': tpl.size_list,
            },
        })
    messages.success(request, f"«{tpl.name}» shabloni qo'shildi.")
    return redirect('managers_new:size_template_list')


@manager_new_required
def size_template_edit(request, template_id):
    tpl = get_object_or_404(SizeTemplate, id=template_id)
    if request.method != 'POST':
        return redirect('managers_new:size_template_list')
    if not _can_manage_template(request.user, tpl):
        messages.error(request, "Bu shablonni faqat superadmin yoki uni yaratgan menejer o'zgartiradi.")
        return redirect('managers_new:size_template_list')

    clean_name, clean_labels, _sizes, errors = _validate_size_template(
        request.POST.get('name'),
        request.POST.get('size_labels'),
        exclude_id=tpl.id,
    )
    if errors:
        messages.error(request, '. '.join(errors) + '.')
    else:
        tpl.name = clean_name
        tpl.size_labels = clean_labels
        tpl.save(update_fields=['name', 'size_labels', 'updated_at'])
        messages.success(request, f"«{tpl.name}» shabloni yangilandi.")
    return redirect('managers_new:size_template_list')


@manager_new_required
def size_template_delete(request, template_id):
    tpl = get_object_or_404(SizeTemplate, id=template_id)
    if request.method == 'POST':
        if not _can_manage_template(request.user, tpl):
            messages.error(request, "Bu shablonni faqat superadmin yoki uni yaratgan menejer o'chiradi.")
            return redirect('managers_new:size_template_list')
        name = tpl.name
        tpl.delete()
        messages.success(request, f"«{name}» shabloni o'chirildi.")
    return redirect('managers_new:size_template_list')


@manager_new_required
def article_form(request, order_id, item_id=None):
    order = _get_order(request, order_id)
    item = get_object_or_404(OrderItem.objects.select_related('article', 'size_template'), id=item_id, order=order) if item_id else None
    if not _can_edit(request.user, order):
        messages.error(request, _lock_message(order))
        return redirect('managers_new:order_detail', order_id=order.id)

    size_templates = list(SizeTemplate.objects.order_by('sort_order', 'id'))
    size_templates_by_id = {t.id: t for t in size_templates}
    code_max = _article_code_max(order.order_number)

    size_obj_map = {s.size_name: s for s in item.sizes.all()} if item else {}
    size_map = {s: obj.planned_quantity for s, obj in size_obj_map.items()}
    if item:
        if item.size_template_id and item.size_template_id in size_templates_by_id:
            size_mode = 'template'
            selected_template_id = item.size_template_id
            tpl_sizes = list(size_templates_by_id[item.size_template_id].size_list)
            sizes = tpl_sizes + [s for s in item.size_list if s not in tpl_sizes]
        else:
            size_mode = 'manual'
            selected_template_id = None
            sizes = list(item.size_list)
        size_values = [str(size_map[s]) if size_map.get(s, 0) > 0 else '' for s in sizes]
        size_sub_articles = [size_obj_map[s].sub_article if s in size_obj_map else '' for s in sizes]
        size_barcodes = [size_obj_map[s].barcode if s in size_obj_map else '' for s in sizes]
    else:
        last_item = order.items.select_related('size_template').exclude(size_labels='').order_by('-id').first()
        if last_item and last_item.size_template_id and last_item.size_template_id in size_templates_by_id:
            size_mode = 'template'
            selected_template_id = last_item.size_template_id
            sizes = list(size_templates_by_id[last_item.size_template_id].size_list)
        elif last_item:
            size_mode = 'manual'
            selected_template_id = None
            sizes = list(last_item.size_list)
        elif size_templates:
            size_mode = 'template'
            selected_template_id = size_templates[0].id
            sizes = list(size_templates[0].size_list)
        else:
            size_mode = 'manual'
            selected_template_id = None
            sizes = []
        size_values = [''] * len(sizes)
        size_sub_articles = [''] * len(sizes)
        size_barcodes = [''] * len(sizes)

    values = {
        'article_code': item.article_code if item else '',
        'model_name': item.article.name if item else '',
        # Просчет zakaz soniga teng bo'lsa (bo'sh qoldirilgan) — maydon bo'sh ko'rsatiladi, aks holda son o'zgarganda
        # eski son "yopishib" qolardi: oshirsa xato, kamaytirsa mato kg ortiqcha hisoblanardi.
        'prosjyot': str(item.prosjyot) if item and item.prosjyot not in (None, item.quantity) else '',
        'size_labels': ', '.join(sizes),
        'comment': item.comment if item else '',
    }
    fabric_rows = _fabric_rows_from_item(item) if item else []
    image_ctx = {}

    if request.method == 'POST':
        _purge_stash(request)
        old_snapshot = _item_snapshot(item)
        values = {key: (request.POST.get(key) or '').strip() for key in values}
        raw_mode = (request.POST.get('size_mode') or '').strip()
        raw_tpl_id = (request.POST.get('size_template_id') or '').strip()
        size_mode = raw_mode if raw_mode in ('template', 'manual') else ('template' if raw_tpl_id.isdigit() else 'manual')
        selected_template = size_templates_by_id.get(int(raw_tpl_id)) if (size_mode == 'template' and raw_tpl_id.isdigit()) else None
        selected_template_id = selected_template.id if selected_template else None

        errors = []
        if size_mode == 'template' and selected_template and not values['size_labels']:
            sizes = list(selected_template.size_list)
        else:
            sizes = _parse_sizes(values['size_labels'])
            if len(_split_sizes(values['size_labels'])) != len(sizes):
                errors.append("Bir xil razmer ikki marta yozilgan")
        size_values = [(request.POST.get(f'size-{i}') or '').strip() for i in range(len(sizes))]
        size_sub_articles = [(request.POST.get(f'size-sub-{i}') or '').strip() for i in range(len(sizes))]
        size_barcodes = [re.sub(r'\s+', '', request.POST.get(f'size-barcode-{i}') or '') for i in range(len(sizes))]
        fabric_rows = _fabric_rows_from_post(request)
        existing_fabrics = {str(f.id): f for f in item.fabrics.all()} if item else {}
        for row in fabric_rows:
            fabric = existing_fabrics.get(row['id'])
            row['lab_card_url'] = fabric.lab_card_image.url if fabric and fabric.lab_card_image else ''

        code = values['article_code']
        if not code:
            errors.append("Artikul kodini yozing")
        elif order.items.filter(article_code__iexact=code).exclude(pk=getattr(item, 'pk', None)).exists():
            errors.append(f"«{code}» artikuli bu zakazda allaqachon bor")
        elif len(code) > code_max:
            errors.append(f"Artikul kodi juda uzun ({len(code)} belgi): zakaz raqami bilan birga {ARTICLE_CODE_MAX} "
                          f"belgidan oshmasin — bu zakazda ko'pi bilan {code_max} belgi")
        elif Article.objects.filter(code=_full_article_code(code, order.order_number)).exclude(
                pk=getattr(item, 'article_id', None)).exists():
            errors.append(f"«{code}» artikuli tizimda allaqachon bor")
        if not values['model_name']:
            errors.append("Model nomini yozing")
        _check_len(values['model_name'], "Model nomi", _max_len(Article, 'name'), errors)

        quantities = [_parse_int(v, f"{s} soni", errors) or 0 for s, v in zip(sizes, size_values)]
        for s, sub in zip(sizes, size_sub_articles):
            _check_len(sub, f"{s} subartikuli", _max_len(OrderItemSize, 'sub_article'), errors)
        active_entries = [
            (s, q, sub, bc)
            for s, q, sub, bc in zip(sizes, quantities, size_sub_articles, size_barcodes)
            if q > 0
        ]
        active_sizes = [s for s, _, _, _ in active_entries]
        total = sum(q for _, q, _, _ in active_entries)

        if size_mode == 'template' and selected_template is None and not sizes:
            errors.append("Razmer shablonini tanlang")
        elif not sizes:
            errors.append("Kamida bitta razmer kiriting")
        elif len(', '.join(active_sizes or sizes)) > 300 or any(len(s) > 50 for s in (active_sizes or sizes)):
            errors.append("Razmerlar juda uzun")
        else:
            errors.extend(_size_problems(active_sizes))
        if sizes and not total:
            errors.append("Kamida bitta razmerga son yozing")
        elif total > MAX_PIECES:
            errors.append(f"Artikul jami soni juda katta ({_fmt_num(total)}) — ko'pi bilan {_fmt_num(MAX_PIECES)}")
        elif item and active_sizes:
            cut = item.sizes.exclude(size_name__in=active_sizes).filter(cutting_items__isnull=False)
            removed = sorted(set(cut.values_list('size_name', flat=True)))
            if removed:
                errors.append(f"{', '.join(removed)} razmeri kesilgan — uni olib tashlab bo'lmaydi")

        # ШК: haqiqiy GTIN (nazorat raqami bilan), artikul va zakaz ichida takrorlanmasin
        other_barcodes = {
            s.barcode: f"{s.order_item.article_code} / {s.size_name}"
            for s in OrderItemSize.objects.filter(order_item__order=order).exclude(barcode='')
            .exclude(order_item_id=getattr(item, 'pk', None)).select_related('order_item')
        }
        seen_barcodes = {}
        for s, _q, _sub, bc in active_entries:
            if not bc:
                continue
            if not _gtin_valid(bc):
                errors.append(f"{s} ШК noto'g'ri («{bc}»): 8, 12, 13 yoki 14 xonali raqam bo'lsin va oxirgi nazorat "
                              f"raqami to'g'ri kelsin — xato terilgan bo'lishi mumkin")
            elif bc in seen_barcodes:
                errors.append(f"ШК «{bc}» {seen_barcodes[bc]} va {s} razmerlarida takrorlangan")
            elif bc in other_barcodes:
                errors.append(f"ШК «{bc}» bu zakazda allaqachon bor: {other_barcodes[bc]}")
            seen_barcodes.setdefault(bc, s)

        prosjyot = _parse_int(values['prosjyot'], "Просчет", errors)
        if prosjyot is None:
            prosjyot = total
        elif prosjyot < total:
            errors.append(f"Просчет ({prosjyot}) zakaz sonidan ({total}) kam bo'lmasligi kerak")

        # Rasmlar: yangi yuklangani yoki oldingi urinishda vaqtincha saqlangani (token)
        uploads = {'model': request.FILES.get('model_image'), 'print': request.FILES.get('print_image')}
        tokens = {'model': request.POST.get('model_image_token', ''), 'print': request.POST.get('print_image_token', '')}
        image_labels = {'model': "Model rasmi", 'print': "Pechat rasmi"}
        remove_print = request.POST.get('remove_print') == '1' and not uploads['print']
        if remove_print:
            tokens['print'] = ''
        for number, row in enumerate(fabric_rows, start=1):
            slot = f"lab-{row['idx']}"
            uploads[slot] = row['lab_card']
            tokens[slot] = row['lab_token']
            image_labels[slot] = f"{number}-mato lab. kartasi"
        images, stashed = {}, {}
        for slot, upload in uploads.items():
            if upload:
                try:
                    images[slot] = prepare_image(upload)
                except ValueError as exc:
                    errors.append(f"{image_labels[slot]}: {exc} (JPG yoki PNG yuklang)")
            elif tokens.get(slot):
                content = _load_stash(request, tokens[slot])
                if content is not None:
                    images[slot] = content
                    stashed[slot] = tokens[slot]
        if 'model' not in images and not uploads['model'] and not (item and item.article.image):
            errors.append("Model rasmini yuklang")

        if not fabric_rows:
            errors.append("Kamida bitta mato qismini kiriting")
        parsed_fabrics = []
        for number, row in enumerate(fabric_rows, start=1):
            row_errors = []
            fabric_type = row['fabric_type'] or OrderItemFabric.FabricType.MAIN
            if fabric_type not in OrderItemFabric.FabricType.values:
                row_errors.append("noto'g'ri mato turi")
                fabric_type = OrderItemFabric.FabricType.MAIN
            if not row['name']:
                row_errors.append("mato nomini yozing")
            for key in ('name', 'composition', 'color', 'factory_color_code'):
                _check_len(row[key], FABRIC_LABELS[key], _max_len(OrderItemFabric, key), row_errors)
            kg = _parse_decimal(row['kg_per_piece'], "1 dona uchun kg", row_errors, required=True,
                                field=OrderItemFabric._meta.get_field('kg_per_piece'))
            if kg is not None and kg <= 0:
                row_errors.append("1 dona uchun kg 0 dan katta bo'lsin")
            percent = _parse_decimal(row['prosjyot_percent'], "Prosjyot %", row_errors, required=True,
                                     field=OrderItemFabric._meta.get_field('prosjyot_percent'))
            raw_percent = _parse_decimal(row['raw_percent'] or '10', "Xom %", row_errors,
                                         field=OrderItemFabric._meta.get_field('raw_percent'))
            width = _parse_int(row['width_cm'], "Eni", row_errors, max_value=MAX_WIDTH_CM)
            density = _parse_int(row['density_gsm'], "Gr/m2", row_errors, max_value=MAX_DENSITY_GSM)
            export_date = _parse_date(row['export_date'], "Eksport sanasi", row_errors)
            if row['id'] and row['id'] not in existing_fabrics:
                row_errors.append("mato qatori topilmadi")
            if row_errors:
                errors.append(f"{number}-mato: {', '.join(row_errors)}")
            parsed_fabrics.append((row, {
                'fabric_type': fabric_type, 'name': row['name'], 'composition': row['composition'],
                'width_cm': width, 'density_gsm': density, 'color': row['color'],
                'factory_color_code': row['factory_color_code'], 'kg_per_piece': kg,
                'prosjyot_percent': percent, 'raw_percent': raw_percent if raw_percent is not None else Decimal('10'),
                'export_date': export_date,
            }))

        if errors:
            # Rasmlar yo'qolmasin: vaqtincha saqlanadi, sahifada ko'rinadi va qayta yuboriladi
            for slot, content in images.items():
                token = stashed.get(slot) or _stash_image(request, content)
                image_ctx[slot] = {'token': token, 'url': _stash_url(request, token)}
            for row in fabric_rows:
                info = image_ctx.get(f"lab-{row['idx']}")
                row['lab_token'] = info['token'] if info else ''
                if info:
                    row['lab_card_url'] = info['url']
            messages.error(request, '. '.join(errors) + '.')
        else:
            created = item is None
            old_total = 0 if created else item.quantity
            new_names = []
            changed_images = []
            try:
                with transaction.atomic():
                    article = Article() if created else item.article
                    article.code = _full_article_code(code, order.order_number)
                    article.name = values['model_name']
                    if 'model' in images:
                        _replace_image(article.image, images['model'], 'model', new_names)
                        changed_images.append("model rasmi yangilandi")
                    article.save()

                    if created:
                        item = OrderItem(order=order, article=article)
                    item.article_code = code
                    item.quantity = total
                    item.prosjyot = prosjyot
                    item.size_labels = ', '.join(active_sizes)
                    item.size_template = selected_template if size_mode == 'template' else None
                    item.comment = values['comment']
                    if 'print' in images:
                        _replace_image(item.print_image, images['print'], 'print', new_names)
                        changed_images.append("pechat rasmi yangilandi")
                    elif remove_print and item.print_image:
                        _clear_image(item.print_image)
                        changed_images.append("pechat rasmi olib tashlandi")
                    item.save()

                    for size, qty, sub, bc in active_entries:
                        OrderItemSize.objects.update_or_create(
                            order_item=item,
                            size_name=size,
                            defaults={'planned_quantity': qty, 'sub_article': sub, 'barcode': bc},
                        )
                    item.sizes.exclude(size_name__in=active_sizes).filter(cutting_items__isnull=True).delete()

                    keep_ids = []
                    for row, data in parsed_fabrics:
                        fabric = existing_fabrics.get(row['id']) or OrderItemFabric(order_item=item)
                        for key, value in data.items():
                            setattr(fabric, key, value)
                        if f"lab-{row['idx']}" in images:
                            _replace_image(fabric.lab_card_image, images[f"lab-{row['idx']}"], 'lab', new_names)
                            if not created:
                                changed_images.append(f"mato «{fabric.name}» lab. kartasi yangilandi")
                        fabric.save()
                        keep_ids.append(fabric.id)
                    removed_fabrics = list(item.fabrics.exclude(id__in=keep_ids))
                    _delete_files_on_commit([f.lab_card_image.name for f in removed_fabrics if f.lab_card_image])
                    for fabric in removed_fabrics:
                        fabric.delete()

                    _recount_total(order)
                    if created:
                        _log(order, request.user, f"Artikul qo'shildi: {code} ({total} dona)")
                    else:
                        prefix = f"Artikul o'zgartirildi: {code}"
                        if old_total != total:
                            prefix += f" ({old_total} → {total} dona)"
                        _log_parts(order, request.user, prefix, _describe_changes(old_snapshot, item, changed_images))
            except IntegrityError:
                _delete_files(new_names)
                messages.error(request, f"«{code}» artikulini saqlab bo'lmadi: kod tizimda band (ehtimol, «Saqlash» "
                                        f"ikki marta bosilgan). Zakazdagi artikullarni tekshiring.")
                return redirect('managers_new:order_detail', order_id=order.id)
            _drop_stash(request, stashed.values())
            messages.success(request, f"«{code}» artikuli saqlandi.")
            return redirect(f"{reverse('managers_new:order_detail', args=[order.id])}#item-{item.id}")

    size_templates_json = json.dumps([
        {
            'id': t.id,
            'name': t.name,
            'size_labels': t.size_labels,
            'sizes': t.size_list,
        }
        for t in size_templates
    ])

    return render(request, 'managers_new/article_form.html', {
        'order': order,
        'item': item,
        'values': values,
        'code_max': code_max,
        'model_tmp': image_ctx.get('model'),
        'print_tmp': image_ctx.get('print'),
        'size_mode': size_mode,
        'selected_template_id': selected_template_id,
        'size_templates': size_templates,
        'size_templates_json': size_templates_json,
        'size_rows': list(zip(range(len(sizes)), sizes, size_values)),
        'size_detail_rows': [
            {'idx': i, 'size': s, 'qty': q, 'sub_article': sub, 'barcode': bc}
            for i, (s, q, sub, bc) in enumerate(zip(sizes, size_values, size_sub_articles, size_barcodes))
        ],
        'has_size_codes': any(sub or bc for sub, bc in zip(size_sub_articles, size_barcodes)),
        'size_presets': SIZE_PRESETS,
        'fabric_rows': fabric_rows,
        'fabric_types': OrderItemFabric.FabricType.choices,
    })


@manager_new_required
def article_delete(request, order_id, item_id):
    order = _get_order(request, order_id)
    item = get_object_or_404(OrderItem.objects.select_related('article'), id=item_id, order=order)
    if request.method != 'POST':
        return redirect('managers_new:order_detail', order_id=order.id)
    if not _can_edit(request.user, order):
        messages.error(request, _lock_message(order))
        return redirect('managers_new:order_detail', order_id=order.id)
    if _has_production(order, item):
        messages.error(request, "Bu artikul kesilgan — uni o'chirib bo'lmaydi.")
        return redirect('managers_new:order_detail', order_id=order.id)
    code = item.article_code
    with transaction.atomic():
        _delete_item_files(item)
        item.article.delete()   # OrderItem, razmerlar va mato qismlari ham o'chadi
        _recount_total(order)
        _log(order, request.user, f"Artikul o'chirildi: {code} ({item.quantity} dona)")
    messages.success(request, f"«{code}» artikuli o'chirildi.")
    return redirect('managers_new:order_detail', order_id=order.id)


def _xlsx_response(content, filename):
    response = HttpResponse(content, content_type='application/vnd.openxmlformats-officedocument.spreadsheetml.sheet')
    response['Content-Disposition'] = f'attachment; filename="{filename}"'
    return response


def _safe_name(order):
    return ''.join(ch if ch.isalnum() or ch in '-_' else '_' for ch in order.order_number)


@manager_new_required
def export_order_list(request, order_id):
    order = _get_order(request, order_id)
    return _xlsx_response(build_order_list_xlsx(order), f"zakaz_list_{_safe_name(order)}.xlsx")


@manager_new_required
def export_fabric_order(request, order_id):
    order = _get_order(request, order_id)
    return _xlsx_response(build_fabric_order_xlsx(order), f"mato_zakazi_{_safe_name(order)}.xlsx")


@manager_new_required
def fabric_receipt_add(request, order_id):
    order = _get_order(request, order_id)
    target_url = f"{reverse('managers_new:order_detail', args=[order.id])}#fabric-batches"
    if request.method != 'POST':
        return redirect(target_url)
    if not _can_receive_fabric(request.user, order):
        messages.error(request, "Arxivlangan yoki bekor qilingan zakazga tayyor mato ombori qabulini kiritib bo'lmaydi.")
        return redirect(target_url)

    batch_key = (request.POST.get('batch_key') or '').strip()
    lot_code = (request.POST.get('lot_code') or '').strip()
    note = (request.POST.get('note') or '').strip()
    errors = []
    received_kg = _parse_decimal(
        request.POST.get('received_kg'), "Qabul qilingan (kg)", errors, required=True,
        field=OrderFabricReceipt._meta.get_field('received_kg'),
    )
    if received_kg is not None and received_kg <= 0:
        errors.append("Qabul qilingan kg 0 dan katta bo'lsin")
    raw_date = (request.POST.get('received_date') or '').strip()
    received_date = _parse_date(raw_date, "Qabul sanasi", errors) if raw_date else timezone.localdate()
    _check_len(lot_code, "Partiya / rulon raqami", _max_len(OrderFabricReceipt, 'lot_code'), errors)
    _check_len(note, "Izoh", _max_len(OrderFabricReceipt, 'note'), errors)

    batches = {b['key']: b for b in build_order_fabric_batches(order)['batches']}
    batch = batches.get(batch_key)
    if batch is None:
        errors.append("Mato partiyasi topilmadi")

    if errors:
        messages.error(request, '. '.join(errors) + '.')
        return redirect(target_url)

    receipt = OrderFabricReceipt.objects.create(
        order=order,
        batch_key=batch_key,
        batch_label=batch['label'][:250],
        received_kg=received_kg,
        lot_code=lot_code,
        received_date=received_date,
        note=note,
        received_by=request.user,
    )
    lot_part = f" (Partiya: {lot_code})" if lot_code else ""
    _log(order, request.user, f"Mato qabuli: {receipt.batch_label} — {_plain(received_kg)} kg{lot_part}")
    messages.success(request, f"«{receipt.batch_label}» uchun {_plain(received_kg)} kg qabul qilindi.")
    return redirect(target_url)


@manager_new_required
def fabric_receipt_delete(request, order_id, receipt_id):
    order = _get_order(request, order_id)
    target_url = f"{reverse('managers_new:order_detail', args=[order.id])}#fabric-batches"
    if request.method != 'POST':
        return redirect(target_url)
    if not _can_receive_fabric(request.user, order):
        messages.error(request, "Arxivlangan yoki bekor qilingan zakazdan tayyor mato ombori qabulini o'chirib bo'lmaydi.")
        return redirect(target_url)

    receipt = get_object_or_404(OrderFabricReceipt, id=receipt_id, order=order)
    label = receipt.batch_label or receipt.batch_key
    kg_str = _plain(receipt.received_kg)
    receipt.delete()
    _log(order, request.user, f"Mato qabuli o'chirildi: {label} — {kg_str} kg")
    messages.success(request, f"«{label}» ({kg_str} kg) qabuli o'chirildi.")
    return redirect(target_url)
