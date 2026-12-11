"""AI yordamchi sahifasi /ai/ (egasi 2026-12-11) — hozircha faqat superadmin."""
import datetime
import functools
import json

from django.conf import settings
from django.http import JsonResponse
from django.shortcuts import get_object_or_404, redirect, render
from django.utils import timezone
from django.views.decorators.http import require_POST

from production import ai_assistant
from production.models import AiChatJob

MAX_QUESTION = 2000


def superadmin_required(view):
    @functools.wraps(view)
    def wrapper(request, *args, **kwargs):
        if not request.user.is_authenticated:
            return redirect('root_login')
        if not request.user.is_superadmin():
            if request.path.startswith('/ai/api/'):
                return JsonResponse({'status': 'FORBIDDEN', 'message': "Ruxsat yo'q."}, status=403)
            return redirect('/')
        return view(request, *args, **kwargs)
    return wrapper


def _job_json(job):
    # fonda yiqilgan / tugamay qolgan savol "kutilmoqda"da abadiy qolmasin
    stale_after = datetime.timedelta(seconds=settings.AI_TIMEOUT * (ai_assistant.MAX_TOOL_ROUNDS + 1) + 60)
    if job.status in (AiChatJob.Status.PENDING, AiChatJob.Status.RUNNING) and timezone.now() - job.created_at > stale_after:
        job.status, job.answer, job.error = AiChatJob.Status.ERROR, "Javob vaqtida tayyor bo'lmadi.", 'timeout'
        job.save(update_fields=['status', 'answer', 'error'])
    return {'id': job.id, 'question': job.question, 'answer': job.answer, 'status': job.status,
            'tools': [c.get('name') for c in job.tool_calls or []],
            'created_at': timezone.localtime(job.created_at).strftime('%d.%m %H:%M')}


@superadmin_required
def ai_chat_view(request):
    jobs = list(AiChatJob.objects.filter(user=request.user).order_by('-id')[:30])[::-1]
    return render(request, 'ai/chat.html', {'jobs': jobs, 'model': settings.AI_MODEL})


@superadmin_required
@require_POST
def ai_ask_api(request):
    try:
        data = json.loads(request.body or b'{}')
    except ValueError:
        data = {}
    question = (data.get('question') or '').strip()
    if not question:
        return JsonResponse({'status': 'ERROR', 'message': "Savol yozing."}, status=400)
    if len(question) > MAX_QUESTION:
        return JsonResponse({'status': 'ERROR', 'message': f"Savol {MAX_QUESTION} belgidan oshmasin."}, status=400)
    if AiChatJob.objects.filter(user=request.user, status__in=[AiChatJob.Status.PENDING,
                                                                AiChatJob.Status.RUNNING]).exists():
        return JsonResponse({'status': 'ERROR', 'message': "Oldingi savolga javob tayyorlanmoqda, kuting."}, status=400)
    job = AiChatJob.objects.create(user=request.user, question=question)
    ai_assistant.ask_in_background(job)
    job.refresh_from_db()
    return JsonResponse({'status': 'OK', 'job': _job_json(job)})


@superadmin_required
def ai_job_api(request, job_id):
    job = get_object_or_404(AiChatJob, id=job_id, user=request.user)
    return JsonResponse({'status': 'OK', 'job': _job_json(job)})


@superadmin_required
def ai_status_api(request):
    return JsonResponse(ai_assistant.status())


@superadmin_required
@require_POST
def ai_clear_api(request):
    AiChatJob.objects.filter(user=request.user).exclude(
        status__in=[AiChatJob.Status.PENDING, AiChatJob.Status.RUNNING]).delete()
    return JsonResponse({'status': 'OK'})
