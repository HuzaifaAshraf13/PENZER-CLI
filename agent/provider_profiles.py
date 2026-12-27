"""Model profile and provider fallback configuration."""

from __future__ import annotations

import json
import os
from dataclasses import dataclass
from typing import Any
import httpx


@dataclass(frozen=True)
class ProviderProfile:
    name: str
    model: str
    api_url: str = ""
    api_key: str = ""
    provider: str = ""


def classify_failure(exc: BaseException) -> str:
    if isinstance(exc, httpx.TimeoutException):
        return "timeout"
    if isinstance(exc, httpx.ConnectError):
        return "connection"
    if isinstance(exc, httpx.RemoteProtocolError):
        return "provider_outage"
    if isinstance(exc, httpx.HTTPStatusError):
        status = exc.response.status_code
        if status == 429:
            return "rate_limit"
        if status in {401, 403}:
            return "credentials"
        if status == 400:
            return "malformed_request"
        if status == 413:
            return "context_overflow"
        if status in {500, 502, 503}:
            return "provider_outage"
        if status == 504:
            return "timeout"
        return "http_error"
    return "llm_error"


def should_fallback(classification: str) -> bool:
    return classification in {
        "timeout", "connection", "provider_outage", "rate_limit",
        "context_overflow", "http_error",
    }


def load_provider_profiles() -> list[ProviderProfile]:
    raw = os.getenv("PENZER_MODEL_PROFILES", "").strip()
    profiles: list[ProviderProfile] = []
    if raw:
        try:
            value = json.loads(raw)
        except json.JSONDecodeError:
            value = []
        if isinstance(value, list):
            for index, item in enumerate(value):
                if not isinstance(item, dict):
                    continue
                model = str(item.get("model") or "").strip()
                if not model:
                    continue
                profiles.append(ProviderProfile(
                    name=str(item.get("name") or f"profile-{index + 1}"),
                    model=model,
                    api_url=str(item.get("api_url") or "").strip(),
                    api_key=str(item.get("api_key") or "").strip(),
                    provider=str(item.get("provider") or "").strip(),
                ))
    fallback_models = [
        item.strip()
        for item in os.getenv("PENZER_FALLBACK_MODELS", "").split(",")
        if item.strip()
    ]
    for index, model in enumerate(fallback_models):
        profiles.append(ProviderProfile(
            name=f"fallback-model-{index + 1}",
            model=model,
        ))
    return profiles
