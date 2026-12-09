from urllib.parse import urlencode

from django.shortcuts import render, redirect, get_object_or_404
from django.contrib import messages
from django.contrib.auth import authenticate, login as auth_login, logout as auth_logout
from django.http import JsonResponse
from django.utils.http import url_has_allowed_host_and_scheme
from django.views.csrf import csrf_failure as django_csrf_failure
from django.views.decorators.cache import never_cache
from .models import Worker, User

LOGIN_PATHS = ('/login/', '/accounts/login/')


def csrf_failure(request, reason=''):
    """CSRF xatosi (settings.CSRF_FAILURE_VIEW). Ko'pincha sahifa eskirgan: brauzer/planshet login sahifasini
    keshdan tiklagan yoki boshqa oynada kirilib token yangilangan (server logida «CSRF token from POST incorrect»).
    Login sahifasida quruq 403 o'rniga qaytadan ochiladi (yoki allaqachon kirgan bo'lsa — o'z sahifasiga),
    API so'rovlariga tushunarli JSON xabar beriladi, qolganida — Django'ning standart 403 sahifasi."""
    path = request.path_info
    if path in LOGIN_PATHS:
        if request.user.is_authenticated:
            return redirect('root_login')          # login_view rolga qarab o'z sahifasiga yo'naltiradi
        messages.warning(request, "Sahifa eskirgan edi — login va parolni qayta kiriting.")
        next_url = request.POST.get('next', '')
        query = ''
        if next_url and url_has_allowed_host_and_scheme(next_url, allowed_hosts={request.get_host()},
                                                        require_https=request.is_secure()):
            query = '?' + urlencode({'next': next_url})
        return redirect(path + query)
    if '/api/' in path or request.content_type == 'application/json' \
            or request.headers.get('x-requested-with') == 'XMLHttpRequest':
        return JsonResponse({
            'status': 'ERROR',
            'message': "Sahifa eskirgan (xavfsizlik tokeni mos emas) — sahifani yangilab, qayta urinib ko'ring.",
        }, status=403)
    return django_csrf_failure(request, reason=reason)


@never_cache
def login_view(request):
    """
    Foydalanuvchi tizimga kirish sahifasi.
    Master roli egalari kirgach avtomatik ravishda /terminal/ ga yo'naltiriladi.
    """
    if request.user.is_authenticated:
        if getattr(request.user, 'role', None) == User.Role.SCREEN:
            screen_num = request.user.assigned_screen_number or 1
            return redirect('screens:screen_view', screen_number=screen_num)
        if getattr(request.user, 'role', None) == User.Role.CONTROL:
            return redirect('production:control_home')
        if getattr(request.user, 'role', None) == User.Role.MASTER:
            return redirect('production:terminal_home')
        if getattr(request.user, 'role', None) == User.Role.MANAGER:
            return redirect('managers_new:order_list')
        if getattr(request.user, 'role', None) in (User.Role.PACKING, User.Role.COUNTER, User.Role.PACKING_MASTER):
            return redirect('packing:hub')
        if getattr(request.user, 'role', None) in (User.Role.TASNIF, User.Role.METO_SKLAD, User.Role.UYCHI_SKLAD):
            return redirect('meto_hub_flow')
        if getattr(request.user, 'role', None) == User.Role.TMO:
            return redirect('tmo:dashboard')
        if getattr(request.user, 'role', None) == User.Role.BRANCH_ADMIN:
            return redirect('superadmin_payroll')
        if getattr(request.user, 'role', None) == User.Role.PLAN:
            return redirect('production:sewing_statistics_daily')
        if getattr(request.user, 'role', None) == User.Role.CUTTER:
            return redirect('cutting_dashboard')
        if getattr(request.user, 'role', None) == User.Role.METO:
            return redirect('meto_dashboard')
        if getattr(request.user, 'role', None) == User.Role.STICKER:
            return redirect('sticker_dashboard')
        if request.user.is_superadmin():
            return redirect('superadmin_dashboard')
        return redirect('production:order_list')

    next_url = request.GET.get('next', '')

    if request.method == 'POST':
        username = request.POST.get('username', '').strip()
        password = request.POST.get('password', '').strip()

        if not username or not password:
            messages.error(request, "Iltimos, login va parolni kiriting.")
        else:
            user = authenticate(request, username=username, password=password)
            if user is None:
                # Agar username katta-kichik harf (masalan: Patok12), 6 xonali UID yoki telefon orqali kiritilgan bo'lsa
                from django.db.models import Q
                candidate = User.objects.filter(
                    Q(username__iexact=username) | Q(uid=username) | Q(phone_number=username)
                ).first()
                if not candidate:
                    from production.services import parse_patok_number, get_patok_login, get_screen_login
                    parsed_sn = parse_patok_number(username)
                    if parsed_sn:
                        u_upper = username.upper()
                        if u_upper.startswith('EKRAN'):
                            # SCREEN roli: ekrank2 yoki ekran2 -> SCREEN
                            scr_login = get_screen_login(parsed_sn)
                            old_scr = f"ekran{parsed_sn}"
                            candidate = User.objects.filter(role=User.Role.SCREEN).filter(
                                Q(username__iexact=scr_login) | Q(username__iexact=old_scr)
                            ).first()
                        elif u_upper.startswith('PATOK'):
                            # CONTROL roli: patokk2 yoki patok2 -> CONTROL
                            ctl_login = get_patok_login(parsed_sn)
                            old_ctl = f"patok{parsed_sn}"
                            candidate = User.objects.filter(role=User.Role.CONTROL).filter(
                                Q(username__iexact=ctl_login) | Q(username__iexact=old_ctl)
                            ).first()

                if candidate and candidate.check_password(password):
                    user = candidate
                    user.backend = 'django.contrib.auth.backends.ModelBackend'
                elif candidate and candidate.username:
                    user = authenticate(request, username=candidate.username, password=password)

            if user is not None:
                auth_login(request, user)
                
                # Ekran, Kontrolchi va Master rollari faqat o'z sahifasiga yo'naltiriladi
                if user.role == User.Role.SCREEN:
                    screen_num = user.assigned_screen_number or 1
                    return redirect('screens:screen_view', screen_number=screen_num)
                if user.role == User.Role.CONTROL:
                    return redirect('production:control_home')
                if user.role == User.Role.MASTER:
                    return redirect('production:terminal_home')
                if user.role == User.Role.BRANCH_ADMIN:
                    if next_url and next_url.startswith('/'):
                        return redirect(next_url)
                    return redirect('superadmin_payroll')
                if user.role == User.Role.PLAN:
                    if next_url and next_url.startswith('/sewing-statistics'):
                        return redirect(next_url)
                    return redirect('production:sewing_statistics_daily')
                if user.role == User.Role.CUTTER:
                    if next_url and next_url.startswith('/cutting'):
                        return redirect(next_url)
                    return redirect('cutting_dashboard')
                
                if user.role == User.Role.MANAGER:
                    if next_url and next_url.startswith('/managers-new/'):
                        return redirect(next_url)
                    return redirect('managers_new:order_list')
                if user.role in (User.Role.PACKING, User.Role.COUNTER, User.Role.PACKING_MASTER):
                    return redirect('packing:hub')
                if user.role in (User.Role.TASNIF, User.Role.METO_SKLAD, User.Role.UYCHI_SKLAD):
                    if next_url and (next_url.startswith('/tayyorlov/') or next_url.startswith('/meto-hub/')):
                        return redirect(next_url)
                    return redirect('meto_hub_flow')
                if user.role == User.Role.TMO:
                    if next_url and next_url.startswith('/tmo/'):
                        return redirect(next_url)
                    return redirect('tmo:dashboard')

                if next_url and next_url.startswith('/'):
                    return redirect(next_url)

                if user.role == User.Role.METO:
                    return redirect('meto_dashboard')
                if user.role == User.Role.STICKER:
                    return redirect('sticker_dashboard')
                if user.is_superadmin():
                    return redirect('superadmin_dashboard')
                return redirect('production:order_list')
            else:
                messages.error(request, "Login yoki parol noto'g'ri!")

    return render(request, 'accounts/login.html', {'next_url': next_url})


def logout_view(request):
    """
    Tizimdan chiqish.
    """
    auth_logout(request)
    messages.info(request, "Tizimdan muvaffaqiyatli chiqdingiz.")
    return redirect('accounts:login')


def worker_list_view(request):
    if request.method == 'POST':
        worker_id = request.POST.get('worker_id', '').strip()
        first_name = request.POST.get('first_name', '').strip()
        last_name = request.POST.get('last_name', '').strip()
        phone_number = request.POST.get('phone_number', '').strip()

        branch = request.POST.get('branch', User.Branch.HQ)
        if branch not in User.Branch.values:
            branch = User.Branch.HQ

        if not worker_id or not first_name or not last_name:
            messages.error(request, "Iltimos, xodim ID, ism va familiyasini to'ldiring.")
        elif Worker.objects.filter(worker_id=worker_id).exists():
            messages.error(request, f"{worker_id} raqamli xodim allaqachon mavjud!")
        else:
            worker = Worker.objects.create(
                worker_id=worker_id,
                first_name=first_name,
                last_name=last_name,
                phone_number=phone_number,
                branch=branch,
                is_active=True
            )
            messages.success(request, f"Tikuvchi {worker.full_name} ({worker.worker_id}, {worker.get_branch_display()}) muvaffaqiyatli qo'shildi va QR kodi yaratildi!")
            return redirect('accounts:worker_list')

    workers = Worker.objects.all().order_by('worker_id')
    return render(request, 'accounts/worker_list.html', {'workers': workers})


def worker_badges_print_view(request):
    workers = Worker.objects.filter(is_active=True).order_by('worker_id')
    return render(request, 'accounts/worker_badges_print.html', {'workers': workers})
