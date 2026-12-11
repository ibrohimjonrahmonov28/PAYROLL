"""
AI yordamchi uchun funksiyalar (tool calling, egasi 2026-12-11).

AI bazaga to'g'ridan-to'g'ri ulanmaydi: savolga qarab shu funksiyalardan birini so'raydi, Django uni bazadan HOZIR
hisoblaydi va natijani (JSON) qaytaradi. Hammasi faqat o'qiydi — hech narsa yozmaydi, stiker / maosh / holatlarga
tegmaydi. Raqamlar mavjud qoidalar bilan hisoblanadi (18:00 hisobot, TV ekran ta'mirlari, pastal kartasi), shuning
uchun AI aytgan raqam sahifalardagi bilan bir xil.
"""
import calendar
import datetime
import re
from collections import Counter

from django.db.models import Count, Q, Sum
from django.utils import timezone

from accounts.models import Worker
from production.daily_dazmol import compute_daily_dazmol, get_article_norm, get_day_window, main_dazmol_operation_ids
from production.daily_image_reports import patok_foiz
from production.models import (Box, Container, CuttingBatch, DailyPatokProgress, Order, OrderItemSize, Ticket,
                               CuttingBatchItem)
from production.services import get_patok_code, parse_patok_number

MAX_SCREEN = 40


class ToolError(Exception):
    """AI'ga qaytariladigan tushunarli xato (masalan, patok topilmadi)."""


def _parse_day(value):
    if not value:
        return timezone.localdate()
    text = str(value).strip().lower()
    today = timezone.localdate()
    if text in ('bugun', 'today'):
        return today
    if text in ('kecha', 'yesterday'):
        return today - datetime.timedelta(days=1)
    for fmt in ('%Y-%m-%d', '%d.%m.%Y', '%d.%m'):
        try:
            day = datetime.datetime.strptime(text, fmt).date()
            return day.replace(year=today.year) if fmt == '%d.%m' else day
        except ValueError:
            continue
    raise ToolError(f"Sana tushunilmadi: {value}. Format: YYYY-MM-DD.")


BRANCH_WORDS = {'koson': 'Koson', 'kosonsoy': 'Koson', 'hq': 'Koson', 'k': 'Koson', 'uychi': 'Uychi', 'u': 'Uychi'}


def _parse_branch(value):
    """'Koson' / 'Uychi' / 'K1-K13' / 'U' -> 'Koson' | 'Uychi' | None (hammasi)."""
    text = str(value or '').strip().lower()
    if not text or text in ('hammasi', 'barchasi', 'all', 'fabrika'):
        return None
    if text in BRANCH_WORDS:
        return BRANCH_WORDS[text]
    if text.startswith('k1-') or text.startswith('k1–'):
        return 'Koson'
    if text.startswith('u1-') or text.startswith('u1–'):
        return 'Uychi'
    raise ToolError(f"Filial tushunilmadi: {value}. Koson yoki Uychi.")


def _parse_patok(value):
    if value in (None, ''):
        return None
    sn = parse_patok_number(str(value).strip())
    if not sn or not 1 <= sn <= MAX_SCREEN:
        raise ToolError(f"Patok topilmadi: {value}. Masalan K5 yoki U12.")
    return sn


def _month(year, month):
    today = timezone.localdate()
    year, month = int(year or today.year), int(month or today.month)
    if not 1 <= month <= 12:
        raise ToolError("Oy 1–12 oralig'ida bo'lishi kerak.")
    return year, month


def _find_workers(name):
    words = [w for w in str(name or '').split() if w]
    if not words:
        raise ToolError("Ishchi ismini yozing.")
    qs = Worker.objects.all()
    for word in words:
        qs = qs.filter(Q(first_name__icontains=word) | Q(last_name__icontains=word) | Q(worker_id__iexact=word))
    workers = list(qs.order_by('-is_active', 'last_name')[:6])
    if not workers:
        raise ToolError(f"«{name}» ismli ishchi topilmadi.")
    return workers


# ------------------------------------------------------------------ funksiyalar

def patok_kunlik(sana=None, patok=None, filial=None):
    """Bir kun: har patokning normasi, asosiy dazmoli va foizi (18:00 hisobot qoidasi)."""
    day = _parse_day(sana)
    try:
        only = _parse_patok(patok)
    except ToolError:
        only, filial = None, filial or patok   # "K1-K13", "Koson" kabi — butun filial
    branch = _parse_branch(filial)
    start, end = get_day_window(day)
    dazmol = compute_daily_dazmol(start, end)
    active = set(Ticket.objects.filter(status=Ticket.Status.SCANNED, scanned_at__range=(start, end),
                                       screen_number__isnull=False).values_list('screen_number', flat=True).distinct())
    rows = []
    screens = [only] if only else [sn for sn in range(1, MAX_SCREEN + 1)
                                   if branch is None or (branch == 'Koson') == (sn <= 13)]
    for sn in screens:
        lines = [ln for ln in dazmol.template_lines(sn) if ln['qty'] > 0]
        if lines:
            norms = [ln['norm'] for ln in lines if ln['norm']]
            rows.append({
                'patok': get_patok_code(sn),
                'filial': 'Koson' if sn <= 13 else 'Uychi',
                'norma': round(sum(norms) / len(norms)) if norms else 0,
                'asosiy_dazmol': sum(ln['qty'] for ln in lines),
                'foiz': patok_foiz([{'norm': ln['norm'], 'dazmol_qty': ln['qty']} for ln in lines]),
                'shablonlar': [f"{ln['name']}: {ln['qty']} dona (norma {ln['norm']})" for ln in lines],
            })
        elif sn in active or only:
            batch = (CuttingBatch.objects.filter(assigned_screen=sn, accepted_at__lte=end,
                                                 dispatch_status=CuttingBatch.DispatchStatus.ACCEPTED)
                     .select_related('order_item__article__model').order_by('-accepted_at', '-id').first())
            article = batch.order_item.article if batch and batch.order_item else None
            rows.append({
                'patok': get_patok_code(sn), 'filial': 'Koson' if sn <= 13 else 'Uychi',
                'norma': get_article_norm(article) if article else 0, 'asosiy_dazmol': 0, 'foiz': 0.0,
                'izoh': "Shu kuni asosiy dazmol yo'q" + ("" if sn in active else ", patokda skan ham yo'q"),
            })
    branch_foiz = {}
    for branch in ('Koson', 'Uychi'):
        values = [r['foiz'] for r in rows if r['filial'] == branch and r['asosiy_dazmol'] > 0]
        if values:
            branch_foiz[branch] = round(sum(values) / len(values), 1)
    return {'sana': day.isoformat(), 'patoklar': rows, 'filial_ortacha_foiz': branch_foiz,
            'izoh': "Foiz = asosiy dazmol / o'rtacha norma. Bugungi kun bo'lsa — hozirgacha."}


def patok_oylik(yil=None, oy=None, patok=None):
    """Oy bo'yicha patoklarning asosiy dazmoli (har kungi muhrlangan qiymatlar), ish kunlari va o'rtacha davomati."""
    year, month = _month(yil, oy)
    only = _parse_patok(patok)
    last = calendar.monthrange(year, month)[1]
    qs = DailyPatokProgress.objects.filter(date__range=(datetime.date(year, month, 1), datetime.date(year, month, last)))
    if only:
        qs = qs.filter(screen_number=only)
    rows = []
    for r in qs.values('screen_number').annotate(dazmol=Sum('dazmol_qty'),
                                                 kunlar=Count('id', filter=Q(dazmol_qty__gt=0)),
                                                 davomat=Sum('davomat')).order_by('screen_number'):
        rows.append({'patok': get_patok_code(r['screen_number']), 'jami_dazmol': r['dazmol'] or 0,
                     'dazmolli_kunlar': r['kunlar'],
                     'kunlik_ortacha_dazmol': round((r['dazmol'] or 0) / r['kunlar']) if r['kunlar'] else 0})
    rows.sort(key=lambda x: -x['jami_dazmol'])
    return {'yil': year, 'oy': month, 'patoklar': rows,
            'izoh': "Kunlik foiz kerak bo'lsa patok_kunlik funksiyasini kerakli kunlar uchun chaqiring."}


def tikuvchi_tamirlari(ism):
    """Tikuvchining hozir ochiq ta'mirlari (OTK bergan, hali qaytmagan, shu oy) — TV ekrandagi qoida."""
    from production.repair_stats import open_repairs_by_worker
    counts = open_repairs_by_worker(timezone.localdate())
    result = []
    for worker in _find_workers(ism):
        last = (Ticket.objects.filter(worker=worker, status=Ticket.Status.SCANNED).order_by('-scanned_at')
                .values('screen_number', 'scanned_at').first())
        result.append({'ishchi': f"{worker.first_name} {worker.last_name}".strip(), 'id': worker.worker_id,
                       'ochiq_tamir_dona': counts.get(worker.id, 0),
                       'oxirgi_patok': get_patok_code(last['screen_number']) if last and last['screen_number'] else None})
    return {'tikuvchilar': result, 'izoh': "Shu oy OTK ta'mirga bergan va hali ta'mirdan qaytmagan donalar."}


def pastal_malumoti(kod):
    """Pastal kartasi: kesim, meto/tasnif, qutilar, tikuv, dazmol, OTK, patokka berilishi."""
    from production.pastal_info import build_pastal_info, find_pastal_batches
    batches, candidates = find_pastal_batches(kod)
    if not batches:
        if candidates:
            return {'topilmadi': True, 'oxshash_pastallar': [b.pastal_code or b.name for b in candidates]}
        raise ToolError(f"«{kod}» pastali topilmadi.")
    out = []
    for batch in batches[:2]:
        info = build_pastal_info(batch)
        info.pop('timeline', None)
        info.get('article', {}).pop('image_url', None)
        out.append(info)
    return {'pastallar': out}


def zakaz_holati(zakaz):
    """Zakaz bo'yicha: reja, kesilgan, qutilarda, yakuniy dazmoldan o'tgan va OTK natijalari."""
    orders = list(Order.objects.filter(order_number__icontains=str(zakaz).strip())[:3])
    if not orders:
        raise ToolError(f"«{zakaz}» zakazi topilmadi.")
    dazmol_ops = main_dazmol_operation_ids()
    result = []
    for order in orders:
        boxes = Box.objects.filter(order=order).exclude(status=Box.Status.CANCELLED)
        otk = boxes.aggregate(s1=Sum('controlled_first_sort_qty'), s2=Sum('controlled_second_sort_qty'),
                              tamir=Sum('controlled_repair_qty'), qutilar=Sum('quantity'), n=Count('id'))
        result.append({
            'zakaz': order.order_number,
            'mijoz': (order.customer.name if getattr(order, 'customer', None) else '') or getattr(order, 'client_name', ''),
            'holat': order.get_status_display(),
            'reja_dona': OrderItemSize.objects.filter(order_item__order=order).aggregate(s=Sum('planned_quantity'))['s'] or 0,
            'kesilgan_dona': CuttingBatchItem.objects.filter(batch__order_item__order=order).aggregate(s=Sum('quantity'))['s'] or 0,
            'qutilar_soni': otk['n'] or 0,
            'qutilardagi_dona': otk['qutilar'] or 0,
            'yakuniy_dazmol_dona': Ticket.objects.filter(box__in=boxes, status=Ticket.Status.SCANNED,
                                                         article_operation__operation_id__in=dazmol_ops)
                                         .aggregate(s=Sum('quantity'))['s'] or 0,
            'otk_1_sort': otk['s1'] or 0, 'otk_2_sort': otk['s2'] or 0, 'tamirda': otk['tamir'] or 0,
        })
    return {'zakazlar': result}


def konteynerlar_holati():
    """Konteynerlar soni: holat va filial bo'yicha (katta / kichik ta'mir konteyneri)."""
    rows = Counter()
    for status, branch, kind in Container.objects.values_list('status', 'branch', 'kind'):
        rows[(status, branch, kind)] += 1
    labels = dict(Container.Status.choices)
    return {'konteynerlar': [{'holat': labels.get(s, s), 'filial': 'Koson' if b == 'HQ' else 'Uychi',
                              'turi': 'katta' if k == 'BIG' else "kichik (ta'mir)", 'soni': n}
                             for (s, b, k), n in sorted(rows.items())],
            'jami': sum(rows.values())}


def ishchi_maoshi(ism, yil=None, oy=None):
    """Ishchining oy bo'yicha ishlagan puli (tikuv stikerlari + taxlov), faqat superadmin."""
    from production.taxlov_pay import taxlov_by_worker
    year, month = _month(yil, oy)
    tz = timezone.get_current_timezone()
    start = timezone.make_aware(datetime.datetime(year, month, 1), tz)
    end = timezone.make_aware(datetime.datetime(year + (month == 12), month % 12 + 1, 1), tz)
    workers = _find_workers(ism)
    taxlov = taxlov_by_worker(start, end, [w.id for w in workers])
    result = []
    for worker in workers:
        t = Ticket.objects.filter(worker=worker, status=Ticket.Status.SCANNED, scanned_at__gte=start,
                                  scanned_at__lt=end).aggregate(s=Sum('total_amount'), q=Sum('quantity'))
        tikuv = int(t['s'] or 0)
        tx = int(taxlov.get(worker.id, {}).get('amount') or 0)
        result.append({'ishchi': f"{worker.first_name} {worker.last_name}".strip(), 'id': worker.worker_id,
                       'tikuv_pul': tikuv, 'tikuv_dona': t['q'] or 0, 'taxlov_pul': tx, 'jami_som': tikuv + tx})
    return {'yil': year, 'oy': month, 'ishchilar': result,
            'izoh': "Hisoblangan ish haqi (so'm), to'lovlar va ushlanmalarsiz."}


# ------------------------------------------------------------------ replikadan SQL (AI kompyuterdagi nusxa)

SQL_MAX_ROWS = 200
SQL_TIMEOUT_MS = 30000
# AI'ga ko'rsatiladigan asosiy jadvallar (tuzilishi modellardan avtomatik olinadi)
SQL_MODELS = [
    ('production.Ticket', "stiker = bitta operatsiya ishi; status SCANNED — tikuvchi urgan, total_amount — ish haqi, "
                          "screen_number — patok, scanned_at — vaqt"),
    ('production.Box', "quti; status CANCELLED — hisobga olinmaydi; controlled_* — OTK natijalari"),
    ('production.CuttingBatch', "pastal (pastal_code, masalan P12-36); dispatch_status, assigned_screen — patok"),
    ('production.CuttingBatchItem', "pastal razmeri: quantity — kesilgan, real_quantity — meto soni"),
    ('production.Order', "zakaz (order_number)"),
    ('production.OrderItem', "zakazdagi artikul"),
    ('production.OrderItemSize', "zakaz razmeri, planned_quantity — reja"),
    ('production.Article', "artikul; daily_norm — kunlik norma"),
    ('production.ArticleOperation', "artikul operatsiyasi va narxi (price_per_unit)"),
    ('production.Operation', "operatsiyalar katalogi (name); yakuniy dazmol — faqat name = 'DAZMOL'"),
    ('production.OperationGroup', "narx shabloni"),
    ('production.ProductModel', "model (daily_norm)"),
    ('production.Customer', "mijoz"),
    ('accounts.Worker', "ishchi (tikuvchi/taxlovchi): worker_id — W-123, first_name, last_name"),
    ('production.BoxQualityInspectionLog', "OTK tekshiruvlari: INITIAL / REPAIR_RETURN, sortlar va ta'mir soni"),
    ('production.RepairReceipt', "ta'mir cheki: returned_at bo'sh — hali ta'mirda; details — dona/operatsiya/tikuvchi"),
    ('production.PastalFlow', "yangi Tayyorlov oqimidagi pastal bosqichi (stage) va filiali"),
    ('production.Container', "konteyner (number -> KONT-000123), status, branch HQ=Koson / UYCHI"),
    ('production.DailyPatokProgress', "kunlik muhrlangan patok natijasi: dazmol_qty (asosiy dazmol), davomat"),
    ('production.PackingScan', "taxlovchi ishi (qadoqlash): quantity, total_amount, credited_at"),
]


def sql_schema_text():
    """AI uchun asosiy jadvallar tuzilishi: jadval(ustun, ...) — izoh."""
    from django.apps import apps
    lines = []
    for label, note in SQL_MODELS:
        try:
            model = apps.get_model(label)
        except LookupError:
            continue
        cols = ', '.join(f.column for f in model._meta.concrete_fields)
        lines.append(f"- {model._meta.db_table}({cols}) — {note}")
    return "\n".join(lines)


SQL_RULES = """SQL qoidalari (PostgreSQL 16, faqat o'qish):
- Vaqtlar UTC saqlangan: kun bo'yicha (scanned_at AT TIME ZONE 'Asia/Tashkent')::date bilan ajrat.
- Patok kodi: screen_number 1..13 -> 'K'||screen_number (Koson), 14..40 -> 'U'||(screen_number-13) (Uychi).
- Ish soni/pul: production_ticket WHERE status = 'SCANNED'; bekor qilingan qutilar (production_box.status = 'CANCELLED') kirmaydi.
- Ishchi ismi: accounts_worker.first_name || ' ' || last_name.
- Aniq kunlik patok foizi, asosiy dazmol, maosh va ochiq ta'mir uchun avval tayyor funksiyalarni ishlat — SQL faqat qolgan savollar uchun.
- Natija ko'pi bilan 200 qator: GROUP BY / ORDER BY / LIMIT bilan qisqa qilib so'ra."""


def _replica_connect():
    from django.conf import settings
    import psycopg2
    host = getattr(settings, 'AI_DB_HOST', '')
    if not host:
        raise ToolError("Replika baza sozlanmagan (AI_DB_HOST bo'sh).")
    try:
        return psycopg2.connect(host=host, port=getattr(settings, 'AI_DB_PORT', 5432),
                                dbname=getattr(settings, 'AI_DB_NAME', 'payroll_db'),
                                user=getattr(settings, 'AI_DB_USER', 'ai_reader'),
                                password=getattr(settings, 'AI_DB_PASSWORD', ''), connect_timeout=5,
                                options=f"-c statement_timeout={SQL_TIMEOUT_MS} -c default_transaction_read_only=on")
    except psycopg2.Error as exc:
        raise ToolError(f"Replika bazaga ulanib bo'lmadi: {str(exc).strip()[:200]}")


_SQL_START = re.compile(r'^\s*(select|with)\b', re.IGNORECASE)


def sql_sorov(sql):
    """AI yozgan SELECT so'rovini AI kompyuterdagi replikada (ai_reader, faqat o'qish) bajaradi."""
    import psycopg2
    text = str(sql or '').strip().rstrip(';').strip()
    if not _SQL_START.match(text) or ';' in text:
        raise ToolError("Faqat bitta SELECT (yoki WITH ... SELECT) so'rovi mumkin.")
    conn = _replica_connect()
    try:
        conn.set_session(readonly=True, autocommit=True)
        with conn.cursor() as cur:
            cur.execute(text)
            columns = [d[0] for d in cur.description or []]
            rows = cur.fetchmany(SQL_MAX_ROWS + 1)
    except psycopg2.Error as exc:
        raise ToolError(f"SQL xatosi: {str(exc).strip()[:400]}")
    finally:
        conn.close()
    return {'ustunlar': columns, 'qatorlar': [list(r) for r in rows[:SQL_MAX_ROWS]],
            'qatorlar_soni': min(len(rows), SQL_MAX_ROWS), 'kesildi': len(rows) > SQL_MAX_ROWS}


def jadval_ustunlari(jadval):
    """Jadval ustunlari va turlari (replikadan)."""
    name = str(jadval or '').strip().lower()
    if not re.fullmatch(r'[a-z0-9_]+', name):
        raise ToolError("Jadval nomi noto'g'ri.")
    result = sql_sorov(f"SELECT column_name, data_type FROM information_schema.columns "
                       f"WHERE table_schema = 'public' AND table_name = '{name}' ORDER BY ordinal_position")
    if not result['qatorlar']:
        tables = sql_sorov("SELECT table_name FROM information_schema.tables WHERE table_schema = 'public' "
                           "AND (table_name LIKE 'production_%' OR table_name LIKE 'accounts_%') ORDER BY 1")
        return {'xato': f"{name} jadvali yo'q", 'jadvallar': [r[0] for r in tables['qatorlar']]}
    return {'jadval': name, 'ustunlar': [f"{c} ({t})" for c, t in result['qatorlar']]}


# ------------------------------------------------------------------ ro'yxat (Ollama tools formati)

def _schema(name, description, properties=None, required=None):
    return {'type': 'function', 'function': {
        'name': name, 'description': description,
        'parameters': {'type': 'object', 'properties': properties or {}, 'required': required or []}}}


_S = {'type': 'string'}
_I = {'type': 'integer'}
TOOLS = {
    'patok_kunlik': (patok_kunlik, False, _schema(
        'patok_kunlik', "Bir kunlik patoklar normasi, asosiy dazmoli va foizi (18:00 hisobot). Bitta patok — patok='K5'; "
                        "butun filial — filial='Koson' yoki 'Uychi'; ikkalasi ham bo'lmasa — barcha patoklar.",
        {'sana': dict(_S, description="YYYY-MM-DD; bo'sh — bugun"),
         'patok': dict(_S, description="Bitta patok: K1..K13 yoki U1..U27"),
         'filial': dict(_S, description="Koson yoki Uychi")})),
    'patok_oylik': (patok_oylik, False, _schema(
        'patok_oylik', "Oy bo'yicha patoklarning jami asosiy dazmoli va dazmolli kunlari, eng yaxshisidan boshlab.",
        {'yil': _I, 'oy': _I, 'patok': _S})),
    'tikuvchi_tamirlari': (tikuvchi_tamirlari, False, _schema(
        'tikuvchi_tamirlari', "Tikuvchining hozir ochiq OTK ta'mirlari soni (shu oy).", {'ism': _S}, ['ism'])),
    'pastal_malumoti': (pastal_malumoti, False, _schema(
        'pastal_malumoti', "Pastal (masalan P12-36) qayerda va qanday holatda: kesim, qutilar, tikuv, dazmol, OTK, patok.",
        {'kod': _S}, ['kod'])),
    'zakaz_holati': (zakaz_holati, False, _schema(
        'zakaz_holati', "Zakaz bo'yicha reja, kesilgan, dazmoldan o'tgan va OTK natijalari.", {'zakaz': _S}, ['zakaz'])),
    'konteynerlar_holati': (konteynerlar_holati, False, _schema(
        'konteynerlar_holati', "Konteynerlar soni holat (bo'sh, skladda, yo'lda, patokda, ta'mirda) va filial bo'yicha.")),
    'sql_sorov': (sql_sorov, True, _schema(
        'sql_sorov', "Tayyor funksiyalar javob bermaydigan savol uchun: bitta PostgreSQL SELECT so'rovini bazaning "
                     "nusxasida bajaradi (faqat o'qish, ko'pi bilan 200 qator). Jadvallar tizim xabarida.",
        {'sql': dict(_S, description="Bitta SELECT yoki WITH ... SELECT so'rovi")}, ['sql'])),
    'jadval_ustunlari': (jadval_ustunlari, True, _schema(
        'jadval_ustunlari', "Jadval ustunlari va turlari (SQL yozishdan oldin aniqlash uchun).",
        {'jadval': dict(_S, description="masalan production_ticket")}, ['jadval'])),
    'ishchi_maoshi': (ishchi_maoshi, True, _schema(
        'ishchi_maoshi', "Ishchining oy bo'yicha hisoblangan ish haqi (tikuv + taxlov).",
        {'ism': _S, 'yil': _I, 'oy': _I}, ['ism'])),
}


SQL_TOOLS = ('sql_sorov', 'jadval_ustunlari')


def sql_enabled():
    from django.conf import settings
    return bool(getattr(settings, 'AI_DB_HOST', ''))


def tool_schemas(user):
    """Foydalanuvchi ishlata oladigan funksiyalar (maosh va SQL — faqat superadmin; SQL — replika sozlangan bo'lsa)."""
    return [schema for name, (_fn, superadmin_only, schema) in TOOLS.items()
            if (not superadmin_only or (user and user.is_superadmin())) and (name not in SQL_TOOLS or sql_enabled())]


def run_tool(name, arguments, user):
    """Funksiyani bajaradi -> JSON'ga aylanadigan natija (xato bo'lsa {'xato': ...})."""
    entry = TOOLS.get(name)
    if entry is None:
        return {'xato': f"Bunday funksiya yo'q: {name}"}
    fn, superadmin_only, _schema_ = entry
    if superadmin_only and not (user and user.is_superadmin()):
        return {'xato': "Bu ma'lumotga ruxsat yo'q."}
    if not isinstance(arguments, dict):
        arguments = {}
    try:
        return fn(**{k: v for k, v in arguments.items() if v not in (None, '')})
    except ToolError as exc:
        return {'xato': str(exc)}
    except TypeError as exc:
        return {'xato': f"Noto'g'ri parametr: {exc}"}
