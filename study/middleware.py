"""Custom middleware for the flashcards project."""

from __future__ import annotations

import re
from time import perf_counter

from django.db import connection
from django.http import HttpResponseForbidden, JsonResponse
from django.contrib.auth import BACKEND_SESSION_KEY
from django.contrib.auth.views import redirect_to_login
from django.conf import settings
from django.urls import Resolver404, resolve, reverse
from django.utils.cache import patch_cache_control

from study.accounts.access import access_for, route_allowed
from study.accounts.permissions import is_account_admin
from study.accounts.usage import record_page_view

HEALTH_CHECK_PATH = "/healthz"


class DirectoryTimingMiddleware:
    """Expose aggregate request timings for oral subject and listening test indexes."""

    paths = {
        "/expression/orale/tache-2/sujets/",
        "/expression/orale/tache-3/sujets/",
    }
    listening_test = re.compile(r"/comprehension/orale/tests/[-a-zA-Z0-9_]+/")

    def __init__(self, get_response):
        self.get_response = get_response

    def __call__(self, request):
        if request.path_info not in self.paths and not self.listening_test.fullmatch(request.path_info):
            return self.get_response(request)
        query_count = 0
        query_seconds = 0.0

        def timed_execute(execute, sql, params, many, context):
            nonlocal query_count, query_seconds
            query_count += 1
            started = perf_counter()
            try:
                return execute(sql, params, many, context)
            finally:
                query_seconds += perf_counter() - started

        started = perf_counter()
        with connection.execute_wrapper(timed_execute):
            response = self.get_response(request)
        timing = (
            f"app;dur={(perf_counter() - started) * 1000:.1f}, "
            f'db;dur={query_seconds * 1000:.1f};desc="{query_count} queries"'
        )
        previous = response.get("Server-Timing")
        response["Server-Timing"] = f"{previous}, {timing}" if previous else timing
        return response


class HealthCheckMiddleware:
    """Answer the platform liveness probe before any host/SSL processing.

    Render performs its health check over the private network with plain HTTP
    and a Host header we cannot predict (often an internal IP). Django's normal
    request path validates that Host — in ``SecurityMiddleware`` (HTTPS redirect)
    and unconditionally in ``CommonMiddleware`` (the ``PREPEND_WWW`` check) — and
    rejects an unknown Host with HTTP 400, so the probe never turns healthy.

    By sitting first in ``MIDDLEWARE`` and matching on ``request.path`` (which is
    derived from ``PATH_INFO`` and never touches the Host header), we short-
    circuit ``/healthz`` to a 200 without weakening ``ALLOWED_HOSTS`` for any real
    traffic.

    This probe is deliberately **process liveness only**: it must never open or
    touch a database connection. Render polls it continuously, and a serverless
    Postgres (Neon) counts every connection as activity, so a DB-touching probe
    keeps the compute endpoint awake forever and burns the whole compute quota.
    Answering without the database lets Neon autosuspend after its idle window;
    real authenticated requests still surface database failures normally.
    """

    def __init__(self, get_response):
        self.get_response = get_response

    def __call__(self, request):
        if request.path == HEALTH_CHECK_PATH:
            return JsonResponse({"status": "ok"})
        return self.get_response(request)


class SecurityHeadersMiddleware:
    """Apply the app's CSP and browser capability policy to every real page."""

    def __init__(self, get_response):
        self.get_response = get_response

    def __call__(self, request):
        response = self.get_response(request)
        page = (
            request.resolver_match.view_name
            if request.resolver_match and response.status_code == 200 else None
        )
        live = (
            page in ("study:eo_tache_two_live", "study:eo_tache_three_live")
            and (getattr(response, "context_data", None) or {}).get("gemini_live_available") is True
        )
        policy = settings.GEMINI_LIVE_CONTENT_SECURITY_POLICY if live else settings.CONTENT_SECURITY_POLICY
        if page in ("offline", "study:offline_library"):
            policy = policy.replace("media-src 'self'", "media-src 'self' blob:")
            policy = policy.replace("img-src 'self'", "img-src 'self' blob:")
        response.setdefault("Content-Security-Policy", policy)
        response.setdefault(
            "Permissions-Policy",
            f"camera=(), geolocation=(), microphone={'(self)' if live else '()'}, payment=(), "
            "usb=(), clipboard-read=(self), clipboard-write=(self)",
        )
        return response


class AuthenticationRequiredMiddleware:
    """Require an authenticated account for every private study surface."""

    public_paths = {
        "/compte/connexion/",
        "/compte/recuperation/",
        "/healthz",
        "/manifest.webmanifest",
        "/sw.js",
        "/offline/",
    }
    public_prefixes = ("/static/",)

    def __init__(self, get_response):
        self.get_response = get_response

    def process_view(self, request, view_func, view_args, view_kwargs):
        if request.resolver_match.namespace == "study" and request.user.is_authenticated:
            request.access = access_for(request.user)
            if not route_allowed(request.resolver_match, request.path_info, request.access):
                return HttpResponseForbidden("Ce parcours n’est pas activé pour votre compte.")

    def __call__(self, request):
        # Existing sessions used the same authentication checks without the grants join.
        if request.session.get(BACKEND_SESSION_KEY) == "django.contrib.auth.backends.ModelBackend":
            request.session[BACKEND_SESSION_KEY] = settings.AUTHENTICATION_BACKENDS[0]
        is_public = request.path in self.public_paths or request.path.startswith(
            self.public_prefixes
        )
        if request.user.is_authenticated:
            if request.path_info.startswith("/admin/") and not is_account_admin(request.user):
                response = HttpResponseForbidden("Accès réservé à l’administrateur.")
            else:
                response = self.get_response(request)
                record_page_view(request, response)
            patch_cache_control(response, private=True, no_store=True)
            return response
        if is_public:
            return self.get_response(request)
        try:
            match = resolve(request.path_info)
        except Resolver404:
            response = self.get_response(request)
            patch_cache_control(response, private=True, no_store=True)
            return response
        if match.view_name in ("study:eo_tache_two_live_token", "study:eo_tache_two_live_evaluation",
                               "study:eo_tache_three_live_token", "study:eo_tache_three_live_evaluation"):
            response = JsonResponse({"error": "Reconnectez-vous au compte pilote."}, status=401)
            patch_cache_control(response, private=True, no_store=True)
            return response
        if match.view_name == "study:github_copilot_callback":
            login_target = reverse("study:settings")
        else:
            login_target = "/revision/" if request.path.startswith("/revision/") else request.get_full_path()
        login_redirect = redirect_to_login(login_target)
        patch_cache_control(login_redirect, private=True, no_store=True)
        if request.path.startswith("/revision/") and request.headers.get(
            "X-Requested-With"
        ):
            response = JsonResponse(
                {
                    "error": "Votre session a expiré. Reconnectez-vous.",
                    "login_url": login_redirect.url,
                },
                status=401,
            )
            patch_cache_control(response, private=True, no_store=True)
            return response
        return login_redirect
