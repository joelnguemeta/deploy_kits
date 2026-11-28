"""Minimal URL routes for the DeployKit sample app."""

from __future__ import annotations

import os

from django.http import HttpRequest, JsonResponse
from django.urls import path


def healthz(_request: HttpRequest) -> JsonResponse:
    return JsonResponse(
        {
            "status": "ok",
            "release_id": os.environ.get("DEPLOYKIT_RELEASE_ID", "unknown"),
        }
    )


def api_version(_request: HttpRequest) -> JsonResponse:
    return JsonResponse(
        {
            "app": os.environ.get("DEPLOYKIT_APP_NAME", "app_alpha"),
            "release_id": os.environ.get("DEPLOYKIT_RELEASE_ID", "unknown"),
        }
    )


urlpatterns = [
    path("healthz/", healthz, name="healthz"),
    path("api/version/", api_version, name="api-version"),
]
