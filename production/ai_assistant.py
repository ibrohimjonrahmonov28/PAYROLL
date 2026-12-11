"""
AI yordamchi (egasi 2026-12-11): lokal kompyuterdagi Ollama bilan suhbat va funksiya chaqirish (tool calling).

Oqim: savol (AiChatJob) -> Ollama /api/chat (savol + funksiyalar ro'yxati) -> model funksiya so'rasa, Django uni
bazadan hozir hisoblaydi (production/ai_tools.py, faqat o'qiydi) -> natija modelga qaytadi -> o'zbekcha javob.
Javob fonda tayyorlanadi (sayt so'rovi band bo'lib qolmasin, server 4 GB); kompyuter o'chiq bo'lsa — tushunarli xato.
"""
import json
import logging
import re
import urllib.error
import urllib.request

from django.conf import settings
from django.db import transaction
from django.utils import timezone

from production import ai_tools
from production.models import AiChatJob

logger = logging.getLogger(__name__)

MAX_TOOL_ROUNDS = 5
MAX_TOOL_RESULT_CHARS = 12000
HISTORY_TURNS = 4

SYSTEM_PROMPT = """Sen TERRY JAR tikuv fabrikasining ishlab chiqarish yordamchisisan. Faqat o'zbek tilida (lotin yozuvida),
qisqa va aniq javob ber. Bugun: {today} (Toshkent vaqti).
Qoidalar:
- Raqamlarni hech qachon o'ylab topma: fabrika haqidagi har qanday raqam uchun berilgan funksiyalardan foydalan.
- Funksiya natijasida bo'lmagan narsani aytma; ma'lumot bo'lmasa "ma'lumot yo'q" de.
- Funksiya "xato" qaytarsa, parametrni tuzatib qayta chaqir (xatoni foydalanuvchiga aytishdan oldin).
- Butun filial so'ralsa, patok_kunlik'ni filial="Koson" yoki filial="Uychi" bilan chaqir, patoklarni sanab o'tirma.
- Patoklar: K1–K13 — Koson filiali, U1–U27 — Uychi filiali. Foiz = asosiy dazmol / norma.
- Javobda kerak bo'lsa kichik jadval yoki ro'yxat ishlat, sanalarni DD.MM.YYYY ko'rinishida yoz."""


class AiUnavailable(Exception):
    """AI kompyuter javob bermadi / sozlanmagan."""


def _post(path, payload, timeout):
    base = getattr(settings, 'AI_OLLAMA_URL', '')
    if not base:
        raise AiUnavailable("AI sozlanmagan (AI_OLLAMA_URL bo'sh).")
    request = urllib.request.Request(f"{base}{path}", data=json.dumps(payload).encode('utf-8'),
                                     headers={'Content-Type': 'application/json'}, method='POST')
    try:
        with urllib.request.urlopen(request, timeout=timeout) as response:
            return json.loads(response.read().decode('utf-8'))
    except (urllib.error.URLError, TimeoutError, ConnectionError, OSError) as exc:
        raise AiUnavailable(f"AI kompyuter javob bermadi: {exc}") from exc


def _clean(text):
    """Qwen3 "o'ylash" qismini (<think>...</think>) olib tashlaydi."""
    return re.sub(r'<think>.*?</think>', '', text or '', flags=re.DOTALL).strip()


def _history(job):
    turns = (AiChatJob.objects.filter(user=job.user, status=AiChatJob.Status.DONE, id__lt=job.id)
             .order_by('-id')[:HISTORY_TURNS])
    messages = []
    for old in reversed(list(turns)):
        messages += [{'role': 'user', 'content': old.question}, {'role': 'assistant', 'content': old.answer}]
    return messages


def ask(job):
    """Savolga javob tayyorlaydi (sinxron) va AiChatJob ga yozadi."""
    model = getattr(settings, 'AI_MODEL', 'qwen3:14b')
    timeout = getattr(settings, 'AI_TIMEOUT', 120)
    job.status, job.model_name = AiChatJob.Status.RUNNING, model
    job.save(update_fields=['status', 'model_name'])
    system = SYSTEM_PROMPT.format(today=timezone.localdate().strftime('%d.%m.%Y'))
    if ai_tools.sql_enabled() and job.user.is_superadmin():
        system += "\n\n" + ai_tools.SQL_RULES + "\nAsosiy jadvallar:\n" + ai_tools.sql_schema_text()
    messages = [{'role': 'system', 'content': system}]
    messages += _history(job)
    messages.append({'role': 'user', 'content': job.question})
    tools = ai_tools.tool_schemas(job.user)
    calls_log = []
    try:
        for _round in range(MAX_TOOL_ROUNDS + 1):
            reply = _post('/api/chat', {'model': model, 'messages': messages, 'tools': tools, 'stream': False,
                                        'think': False, 'options': {'temperature': 0.2}}, timeout)
            message = reply.get('message') or {}
            tool_calls = message.get('tool_calls') or []
            if not tool_calls or _round == MAX_TOOL_ROUNDS:
                job.answer = _clean(message.get('content')) or "Javob bo'sh qaytdi."
                job.status = AiChatJob.Status.DONE
                break
            messages.append(message)
            for call in tool_calls:
                fn = call.get('function') or {}
                name, args = fn.get('name', ''), fn.get('arguments') or {}
                if isinstance(args, str):
                    try:
                        args = json.loads(args)
                    except ValueError:
                        args = {}
                result = ai_tools.run_tool(name, args, job.user)
                text = json.dumps(result, ensure_ascii=False, default=str)[:MAX_TOOL_RESULT_CHARS]
                calls_log.append({'name': name, 'args': args})
                messages.append({'role': 'tool', 'content': text, 'tool_name': name})
    except AiUnavailable as exc:
        job.status, job.error = AiChatJob.Status.ERROR, str(exc)
        job.answer = "AI hozir mavjud emas (AI kompyuter o'chiq yoki ulanmagan). Keyinroq urinib ko'ring."
    except Exception as exc:   # kutilmagan xato — sahifa "kutilmoqda"da qolib ketmasin
        logger.exception("AI yordamchi xatosi")
        job.status, job.error = AiChatJob.Status.ERROR, repr(exc)[:2000]
        job.answer = "Javob tayyorlashda xatolik bo'ldi."
    job.tool_calls, job.finished_at = calls_log, timezone.now()
    job.save(update_fields=['answer', 'status', 'error', 'tool_calls', 'finished_at'])
    return job


def enqueue(job):
    """Savolni navbatga qo'yadi: javobni alohida doimiy jarayon (run_ai_worker, ai_worker konteyneri) tayyorlaydi —
    sayt jarayonlari qayta ishga tushsa ham uzilmaydi. Testlarda (FREEZE_IN_BACKGROUND=False) darhol."""
    if not getattr(settings, 'FREEZE_IN_BACKGROUND', True):
        return ask(job)
    return job


def claim_next_job():
    """Navbatdagi eng eski PENDING savolni oladi va RUNNING qiladi (bir nechta ishchi bo'lsa ham bittasi oladi)."""
    with transaction.atomic():
        job = (AiChatJob.objects.select_for_update(skip_locked=True)
               .filter(status=AiChatJob.Status.PENDING).order_by('id').first())
        if job is None:
            return None
        job.status = AiChatJob.Status.RUNNING
        job.save(update_fields=['status'])
    return job


def reset_interrupted_jobs():
    """Ishchi qayta ishga tushganda — oldin RUNNING bo'lib qolganlar (javobi uzilgan) xato bilan yopiladi."""
    return AiChatJob.objects.filter(status=AiChatJob.Status.RUNNING).update(
        status=AiChatJob.Status.ERROR, answer="Javob tayyorlash uzilib qoldi, savolni qayta yuboring.",
        error='interrupted', finished_at=timezone.now())


def status():
    """AI kompyuter ulanganmi va qaysi modellar bor (sahifa tepasidagi belgi uchun)."""
    base = getattr(settings, 'AI_OLLAMA_URL', '')
    if not base:
        return {'online': False, 'reason': "AI_OLLAMA_URL sozlanmagan"}
    try:
        with urllib.request.urlopen(f"{base}/api/tags", timeout=3) as response:
            models = [m.get('name') for m in json.loads(response.read().decode('utf-8')).get('models', [])]
        return {'online': True, 'models': models, 'model': getattr(settings, 'AI_MODEL', '')}
    except (urllib.error.URLError, TimeoutError, ConnectionError, OSError, ValueError) as exc:
        return {'online': False, 'reason': str(exc)[:200]}
