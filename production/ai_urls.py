from django.urls import path

from . import ai_views

# AI yordamchi (/ai/) — lokal Ollama, faqat o'qiydigan funksiyalar (production/ai_tools.py)
urlpatterns = [
    path('', ai_views.ai_chat_view, name='ai_chat'),
    path('api/ask/', ai_views.ai_ask_api, name='ai_ask_api'),
    path('api/job/<int:job_id>/', ai_views.ai_job_api, name='ai_job_api'),
    path('api/status/', ai_views.ai_status_api, name='ai_status_api'),
    path('api/clear/', ai_views.ai_clear_api, name='ai_clear_api'),
]
