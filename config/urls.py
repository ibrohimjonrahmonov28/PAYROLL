"""
URL configuration for config project.

The `urlpatterns` list routes URLs to views. For more information please see:
    https://docs.djangoproject.com/en/5.1/topics/http/urls/
Examples:
Function views
    1. Add an import:  from my_app import views
    2. Add a URL to urlpatterns:  path('', views.home, name='home')
Class-based views
    1. Add an import:  from other_app.views import Home
    2. Add a URL to urlpatterns:  path('', Home.as_view(), name='home')
Including another URLconf
    1. Import the include() function: from django.urls import include, path
    2. Add a URL to urlpatterns:  path('blog/', include('blog.urls'))
"""
from django.conf import settings
from django.conf.urls.static import static
from django.contrib import admin
from django.urls import path, include
from accounts.views import login_view, logout_view
from production.control_views import control_download_apk_view
from production.passport_views import passport_telegram_webhook

from django.views.generic import RedirectView
from django.templatetags.static import static as static_url

urlpatterns = [
    # Brauzer tabi belgisi (Terry Jar Textile logotipi): <link rel="icon"> yo'q sahifalar (muzlatilgan /control/,
    # /screens/, bosma sahifalar) ham brauzerning /favicon.ico so'rovi orqali oladi
    path('favicon.ico', RedirectView.as_view(url=static_url('brand/favicon.ico'), permanent=False), name='root_favicon'),
    path('admin/', admin.site.urls),
    path('bot/passport-webhook/', passport_telegram_webhook, name='root_passport_webhook'),
    path('apk/', control_download_apk_view, name='root_download_apk'),
    path('login/', login_view, name='root_login'),
    path('logout/', logout_view, name='root_logout'),
    path('', include('production.urls')),
    path('control/', include('production.control_urls')),
    path('production/control/', RedirectView.as_view(url='/control/', permanent=False)),
    path('control/production/control/', RedirectView.as_view(url='/control/', permanent=False)),
    path('production/master-tablet/', RedirectView.as_view(url='/master-tablet/', permanent=False)),
    path('production/master-tablet/<path:extra>', RedirectView.as_view(url='/master-tablet/%(extra)s', permanent=False)),
    path('superadmin/', include('accounts.superadmin_urls')),
    path('managers/', include('production.manager_urls')),
    path('managers-new/', include('production.manager_new_urls')),
    path('tmo/', include('production.tmo_urls')),
    path('cutting/', include('production.cutting_urls')),
    path('meto/', include('production.meto_urls')),
    path('meto-hub/', include('production.meto_hub_urls')),
    path('tayyorlov/', include('production.tayyorlov_urls')),
    path('stickers/', include('production.sticker_urls')),
    path('norma/', include('production.norma_urls')),
    path('accounts/', include('accounts.urls')),
    path('screens/', include('screens.urls')),
    path('gifts/', include('production.gift_urls')),
    path('printers/', include('production.print_urls')),
    path('beta/', include('production.packing_urls')),
    path('ai/', include('production.ai_urls')),
]

if settings.DEBUG:
    urlpatterns += static(settings.MEDIA_URL, document_root=settings.MEDIA_ROOT)
