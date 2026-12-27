"""
Universal LLM interface – supports local servers and any cloud API.
Handles JSON and XML tool calls, retries, multiple providers, and robust error handling.
"""
import os
import json
import math
import re
import asyncio
import logging
import httpx
from datetime import datetime, timezone
from email.utils import parsedate_to_datetime
from pathlib import Path
from typing import Optional, List, Dict, Any
from dotenv import load_dotenv
import env_config
from agent.penzermodule.context import estimate_tokens
from agent.provider_profiles import (
    classify_failure,
    load_provider_profiles,
    should_fallback,
)

logger = logging.getLogger(__name__)

PROJECT_ROOT = Path(__file__).parent.parent
RETRY_DELAYS = [0, 2, 4, 8, 16]
# HTTP status codes that we retry with backoff (rate limiting + transient server errors)
# 401/403 are NOT retried – they indicate authentication issues.
RETRYABLE_STATUS = {429, 500, 502, 503, 504}


def _retry_after_seconds(value: str | None) -> float | None:
    if value is None:
        return None
    try:
        delay = float(value)
    except ValueError:
        try:
            retry_at = parsedate_to_datetime(value)
            if retry_at.tzinfo is None:
                retry_at = retry_at.replace(tzinfo=timezone.utc)
            delay = (retry_at - datetime.now(timezone.utc)).total_seconds()
        except (TypeError, ValueError, OverflowError):
            return None
    if not math.isfinite(delay):
        return None
    return min(60.0, max(0.0, delay))


def _detect_provider(url: str) -> str:
    """Determine the API provider from the URL."""
    url = url.lower()
    if "googleapis" in url or "generativelanguage" in url:
        return "gemini"
    if "openai.com" in url:
        return "openai"
    if "anthropic.com" in url:
        return "anthropic"
    if "openrouter.ai" in url:
        return "openrouter"   # uses OpenAI-compatible API
    if "localhost" in url or "127.0.0.1" in url or "0.0.0.0" in url:
        return "local"
    return "openai_compatible"


def _provider_preferences(provider: str) -> dict[str, str]:
    """Return optional OpenRouter routing preferences without changing defaults."""
    if provider != "openrouter":
        return {}
    sort = os.getenv("OPENROUTER_PROVIDER_SORT", "").strip().lower()
    if sort not in {"price", "throughput", "latency"}:
        sort = "latency" if os.getenv("PENZER_PROFILE", "balanced").lower() == "fast" else ""
    return {"sort": sort} if sort else {}


class LLMModel:
    """Universal async LLM model – handles any provider."""

    def __init__(self, api_key: str, url: str, model_name: Optional[str] = None):
        self.api_key = api_key
        self.url = url.rstrip("/")
        self.provider = _detect_provider(url)
        self.model_name = model_name or os.getenv("LLM_MODEL", os.getenv("MODEL_NAME", self.provider))
        self._client: Optional[httpx.AsyncClient] = None
        self.last_usage: dict[str, int] | None = None

    @property
    def client(self) -> httpx.AsyncClient:
        if self._client is None or self._client.is_closed:
            self._client = httpx.AsyncClient(timeout=120.0)
        return self._client

    async def close(self):
        if self._client and not self._client.is_closed:
            await self._client.aclose()

    async def create_chat_completion(
        self,
        messages: List[Dict[str, str]],
        max_tokens: Optional[int] = None,
        temperature: float = 0.7,
        model_override: Optional[str] = None,
    ) -> str:
        self.last_usage = None
        if self.provider == "gemini":
            return await self._call_gemini(messages, max_tokens, temperature, model_override)
        elif self.provider == "anthropic":
            return await self._call_anthropic(messages, max_tokens, temperature, model_override)
        else:
            # OpenAI, OpenRouter, local, and any OpenAI-compatible
            return await self._call_openai_compatible(messages, max_tokens, temperature, model_override)

    async def _call_openai_compatible(
        self,
        messages: List[Dict[str, str]],
        max_tokens: Optional[int],
        temperature: float,
        model_override: Optional[str] = None,
    ) -> str:
        headers = {"Content-Type": "application/json"}
        if self.api_key:
            headers["Authorization"] = f"Bearer {self.api_key}"
        # If the URL already ends with /v1, don't add another one
        base = self.url if "/v1" in self.url else f"{self.url}/v1"
        payload = {
            "model": model_override or self.model_name,
            "messages": messages,
            "temperature": temperature,
        }
        if max_tokens is not None:
            payload["max_tokens"] = max_tokens
        provider_preferences = _provider_preferences(self.provider)
        if provider_preferences:
            payload["provider"] = provider_preferences
        # For OpenRouter, we may want to include extra headers, but it works with the standard format.
        r = await self.client.post(
            f"{base}/chat/completions",
            headers=headers,
            json=payload,
        )
        r.raise_for_status()
        payload = r.json()
        self.last_usage = payload.get("usage")
        choice = payload["choices"][0]
        content = (choice.get("message") or {}).get("content")
        if not content:
            logger.warning("Provider returned empty content (finish_reason=%s)", choice.get("finish_reason"))
        return content or ""

    async def _call_gemini(
        self,
        messages: List[Dict[str, str]],
        max_tokens: Optional[int],
        temperature: float,
        model_override: Optional[str] = None,
    ) -> str:
        # Gemini uses a different structure; we flatten all messages into a single text prompt
        # with role labels. This is not perfect but works for instruction-tuned models.
        prompt = "\n".join([f"{m['role'].upper()}: {m['content']}" for m in messages])
        url = self.url
        if model_override:
            url = re.sub(r"/models/[^/:?]+", f"/models/{model_override}", url)
        url = url if "?" in url else f"{url}?key={self.api_key}"
        generation_config = {"temperature": temperature}
        if max_tokens is not None:
            generation_config["maxOutputTokens"] = max_tokens
        r = await self.client.post(
            url,
            json={
                "contents": [{"parts": [{"text": prompt}]}],
                "generationConfig": generation_config,
            },
        )
        r.raise_for_status()
        payload = r.json()
        metadata = payload.get("usageMetadata") or {}
        self.last_usage = {
            "prompt_tokens": metadata.get("promptTokenCount", 0),
            "completion_tokens": metadata.get("candidatesTokenCount", 0),
            "total_tokens": metadata.get("totalTokenCount", 0),
        }
        return payload["candidates"][0]["content"]["parts"][0]["text"]

    async def _call_anthropic(
        self,
        messages: List[Dict[str, str]],
        max_tokens: Optional[int],
        temperature: float,
        model_override: Optional[str] = None,
    ) -> str:
        # Anthropic separates system prompt from conversation
        system = next((m["content"] for m in messages if m["role"] == "system"), "")
        msgs = [m for m in messages if m["role"] != "system"]
        payload = {
            "model": model_override or self.model_name,
            "system": system,
            "messages": msgs,
            "temperature": temperature,
        }
        if max_tokens is not None:
            payload["max_tokens"] = max_tokens
        r = await self.client.post(
            f"{self.url}/v1/messages",
            headers={
                "x-api-key": self.api_key,
                "anthropic-version": "2023-06-01",
                "Content-Type": "application/json",
            },
            json=payload,
        )
        r.raise_for_status()
        payload = r.json()
        self.last_usage = payload.get("usage")
        return payload["content"][0]["text"]


class LLM:
    """Main interface for the application – loads config, parses responses, handles retries."""

    def __init__(self):
        self.model = self._init_model()
        self.model_name = getattr(self.model, "model_name", "unknown")
        self.provider = getattr(self.model, "provider", "unknown")
        self.call_count = 0
        self.token_estimate = 0
        self.fallback_attempts: list[dict[str, Any]] = []
        # Tiered model routing: internal, mechanical calls (history
        # compaction, intent/classification-style helper calls — anything
        # that isn't the main reasoning step) can route through a cheaper
        # model id on the SAME provider/endpoint, instead of always paying
        # for the primary model. Opt-in and zero-cost if unset: an unset
        # tier falls back to self.model_name, so behavior is unchanged
        # unless these are configured.
        #   LLM_MODEL_MID  — e.g. a mid-size model for moderate helper tasks
        #   LLM_MODEL_LOW  — e.g. a small/cheap model for compaction, summaries
        self._tier_models = {
            "mid": os.getenv("LLM_MODEL_MID", "").strip().strip("\"'") or None,
            "low": os.getenv("LLM_MODEL_LOW", "").strip().strip("\"'") or None,
        }

    def _resolve_tier(self, tier: Optional[str]) -> Optional[str]:
        """Map a tier name to a model id override, or None to use the
        default/primary model. Unknown or unconfigured tiers fall back to
        the primary model rather than erroring — tiering is an
        optimization, never a requirement for a call to succeed."""
        if not tier or tier == "high":
            return None
        return self._tier_models.get(tier)

    def _init_model(self) -> LLMModel:
        load_dotenv(str(PROJECT_ROOT / ".env"), override=False)

        local_url = os.getenv("LOCAL_SERVER_URL", "").strip().strip("\"'")
        api_key = os.getenv("LLM_API_KEY", os.getenv("API_KEY", "")).strip().strip("\"'")
        api_url = os.getenv("LLM_API_URL", os.getenv("URL", "")).strip().strip("\"'")
        model_name = os.getenv("LLM_MODEL", os.getenv("MODEL_NAME", "")).strip().strip("\"'")

        if local_url:
            print("[LLM] Auto-detected: Local server")
            return LLMModel("", local_url, model_name=model_name or None)
        elif api_key and api_url:
            provider = _detect_provider(api_url)
            print(f"[LLM] Auto-detected: {provider} API")
            return LLMModel(api_key, api_url, model_name=model_name or None)
        else:
            raise FileNotFoundError(
                "No LOCAL_SERVER_URL or API credentials (LLM_API_KEY + LLM_API_URL or legacy API_KEY + URL) found in .env"
            )

    # ---------- JSON extraction ----------
    def _extract_json(self, text: str) -> Optional[Dict[str, Any]]:
        """Extract the first JSON object from text (supports markdown fences)."""
        if not isinstance(text, str) or not text.strip():
            return None
        # Remove markdown code fences
        for fence in ("```json", "```"):
            if fence in text:
                start = text.find(fence) + len(fence)
                start = text.find("\n", start) + 1
                end = text.find("```", start)
                if end > start:
                    text = text[start:end].strip()
                    break
        text = text.strip()
        # Try direct parse
        try:
            return json.loads(text)
        except json.JSONDecodeError:
            pass
        # Try to find a JSON object anywhere in the text
        start = text.find("{")
        if start == -1:
            return None
        try:
            decoder = json.JSONDecoder()
            obj, _ = decoder.raw_decode(text, start)
            return obj
        except json.JSONDecodeError:
            return None

    # ---------- XML tool‑call extraction ----------
    def _parse_xml_tool_calls(self, text: str) -> tuple[List[Dict[str, Any]], str]:
        """
        Extract tool calls from either supported XML-style dialect:
          <tool_call><function=NAME><parameter=KEY>VALUE</tool_call>
          <tool_call>NAME<arg_key>KEY</arg_key><arg_value>VALUE</arg_value></tool_call>
        Returns (tool_calls_list, cleaned_text_without_blocks)
        """
        tool_calls = []
        pattern = re.compile(r'<tool_call>(.*?)</tool_call>', re.DOTALL)
        matches = list(pattern.finditer(text))
        if not matches:
            return [], text
        # Remove all <tool_call> blocks from the original text
        cleaned = pattern.sub('', text).strip()
        for idx, match in enumerate(matches):
            inner = match.group(1).strip()
            # Extract function name: <function=NAME> or <function>NAME</function>
            func_match = re.search(r'<function[=>]\s*(\w+)', inner)
            if func_match:
                func_name = func_match.group(1)
            else:
                # Some local models emit the name as plain text directly
                # inside <tool_call>, followed by paired arg_key/arg_value tags.
                plain_name = re.match(r'\s*(\w+)\s*(?=<arg_key>|<arg_value>)', inner)
                if not plain_name:
                    continue
                func_name = plain_name.group(1)
            # Extract parameters: <parameter=KEY> VALUE
            args = {}
            param_matches = re.finditer(
                r'<parameter=(\w+)>\s*(.*?)\s*(?=<|$)', inner, re.DOTALL
            )
            for pm in param_matches:
                key = pm.group(1)
                value = pm.group(2).strip()
                args[key] = value
            if not args:
                arg_matches = re.finditer(
                    r'<arg_key>\s*([^<]*?)\s*</arg_key>\s*'
                    r'<arg_value>(.*?)</arg_value>',
                    inner,
                    re.DOTALL,
                )
                for arg_match in arg_matches:
                    key = arg_match.group(1).strip()
                    if key:
                        args[key] = arg_match.group(2).strip()
            # If no parameter tags, use the inner text after the function tag as "command"
            if not args and func_match:
                inner_without_func = re.sub(r'<function[=>]\s*\w+\s*>', '', inner).strip()
                if inner_without_func:
                    args = {"command": inner_without_func}
            if func_name:
                tool_calls.append({
                    "id": f"tool_call_{idx + 1}",
                    "name": func_name,
                    "arguments": args
                })
        return tool_calls, cleaned

    # ---------- Retry logic ----------
    async def _call_with_backoff(
        self,
        messages: List[Dict[str, str]],
        max_tokens: Optional[int] = None,
        model_override: Optional[str] = None,
    ) -> str:
        last_error = None
        attempt = 0
        rate_limit_retries = 0
        rate_limit_wait = None
        while attempt < len(RETRY_DELAYS):
            wait = rate_limit_wait if rate_limit_wait is not None else RETRY_DELAYS[attempt]
            rate_limit_wait = None
            if wait:
                await asyncio.sleep(wait)
            try:
                return await self.model.create_chat_completion(
                    messages, max_tokens=max_tokens, model_override=model_override
                )
            except httpx.HTTPStatusError as e:
                if e.response.status_code == 429:
                    if rate_limit_retries >= 4:
                        raise
                    wait = _retry_after_seconds(e.response.headers.get("Retry-After"))
                    if wait is None:
                        wait = min(5 * (2 ** rate_limit_retries), 60)
                    logger.warning("Rate limited, retrying in %gs", wait)
                    rate_limit_wait = wait
                    rate_limit_retries += 1
                    last_error = e
                    continue
                if e.response.status_code in RETRYABLE_STATUS and attempt < len(RETRY_DELAYS) - 1:
                    last_error = e
                    attempt += 1
                    continue
                raise
            except (httpx.ConnectError, httpx.TimeoutException, httpx.RemoteProtocolError):
                # Surface provider connectivity failures immediately. The
                # caller can report the problem without blocking for minutes.
                raise
            except Exception as e:
                last_error = e
                if attempt == len(RETRY_DELAYS) - 1:
                    raise
                attempt += 1
        raise RuntimeError(f"LLM failed after retries: {last_error}")

    # ---------- Main chat entry point ----------
    async def chat(
        self,
        system: str,
        messages: List[Dict[str, str]],
        max_tokens: Optional[int] = None,
        tier: Optional[str] = None,
    ) -> Dict[str, Any]:
        """
        Send a chat request and return a dict with:
          - content (str): the answer text
          - tool_calls (list): each with id, name, arguments
          - assumptions (list): optional belief-state fields
          - unknowns (list): optional belief-state fields

        tier: "high" (default/unset) uses the primary model. "mid"/"low"
        route to LLM_MODEL_MID/LLM_MODEL_LOW if configured, else silently
        fall back to the primary model. Use a lower tier for mechanical
        helper calls (history compaction, classification) that don't need
        the primary model's reasoning quality — see _resolve_tier.
        """
        prompt = [{"role": "system", "content": system}] + messages
        model_override = self._resolve_tier(tier)

        def failure(message: str, error_type: str) -> Dict[str, Any]:
            return {"content": message, "tool_calls": [], "error": True, "error_type": error_type}

        try:
            fallback_attempts: list[dict[str, Any]] = []
            candidates: list[tuple[str, str | None, Any]] = [
                ("primary", model_override, self.model),
            ]
            for profile in load_provider_profiles():
                if profile.api_url or profile.api_key:
                    fallback_model = LLMModel(
                        profile.api_key,
                        profile.api_url,
                        model_name=profile.model,
                    )
                    candidates.append((profile.name, profile.model, fallback_model))
                else:
                    candidates.append((profile.name, profile.model, self.model))
            raw = ""
            selected_transport = self.model
            for candidate_index, candidate in enumerate(candidates):
                candidate_name, candidate_model, candidate_transport = candidate
                try:
                    if candidate_name == "primary":
                        raw = await self._call_with_backoff(
                            prompt,
                            max_tokens=max_tokens,
                            model_override=candidate_model,
                        )
                    else:
                        raw = await candidate_transport.create_chat_completion(
                            prompt,
                            max_tokens=max_tokens,
                            model_override=candidate_model,
                        )
                    if raw and raw.strip():
                        selected_transport = candidate_transport
                        break
                except Exception as exc:
                    classification = classify_failure(exc)
                    fallback_attempts.append({
                        "candidate": candidate_name,
                        "classification": classification,
                    })
                    if candidate_index >= len(candidates) - 1 or not should_fallback(classification):
                        raise
                    logger.warning(
                        "LLM fallback after %s: trying %s",
                        classification,
                        candidates[candidate_index + 1][0],
                    )
                    continue
            if not fallback_attempts:
                fallback_attempts = []
            self.fallback_attempts = list(fallback_attempts)
            raw = raw or ""
            self.call_count += 1
            usage = getattr(selected_transport, "last_usage", None) or {}
            reported_total = (
                usage.get("total_tokens")
                or usage.get("prompt_tokens", 0) + usage.get("completion_tokens", 0)
                or usage.get("input_tokens", 0) + usage.get("output_tokens", 0)
                or usage.get("totalTokenCount")
            )
            estimated_total = sum(
                estimate_tokens(
                    str(message.get("content", "")),
                    getattr(self, "provider", ""),
                    getattr(self, "model_name", ""),
                ) + 4
                for message in prompt
            ) + estimate_tokens(
                str(raw),
                getattr(self, "provider", ""),
                getattr(self, "model_name", ""),
            )
            self.token_estimate += int(reported_total or estimated_total)
        except httpx.HTTPStatusError as e:
            # User‑friendly error messages for common HTTP errors
            if e.response.status_code == 429:
                return failure("⏳ Rate limit reached. Please wait and try again.", "rate_limit")
            if e.response.status_code == 401:
                return failure("🔐 Authentication failed. Check your API key.", "authentication")
            if e.response.status_code == 403:
                return failure("🔑 Access denied. Invalid credentials.", "authorization")
            if e.response.status_code == 500:
                return failure("⚠️ LLM server error. Try again in a moment.", "server")
            if e.response.status_code == 503:
                return failure("🔌 LLM service unavailable. Server is down.", "service_unavailable")
            if e.response.status_code == 504:
                return failure("⏱️ LLM took too long. Please try again.", "timeout")
            return failure(f"❌ HTTP {e.response.status_code}. Try again.", "http_error")
        except httpx.TimeoutException:
            return failure("⏱️ Request timed out. LLM is slow.", "timeout")
        except httpx.ConnectError:
            return failure("🌐 Connection failed. Check your internet.", "connection")
        except Exception as e:
            error_msg = str(e)[:50]
            return failure(f"❌ Error: {error_msg}", "llm_error")

        # --- Structured parsing (JSON first, then XML) ---
        data = self._extract_json(raw)
        if data:
            # JSON parsing succeeded
            answer = data.get("answer") or data.get("thought", "")
            tool_name = str(data.get("tool", "")).strip()
            tool_args = data.get("args", {})

            def _as_list(v) -> list:
                if not v:
                    return []
                return v if isinstance(v, list) else [str(v)]

            assumptions = _as_list(data.get("assumptions"))
            unknowns = _as_list(data.get("unknowns"))
            # Multiple independent tool calls (new format)
            tools_array = data.get("tools")
            if isinstance(tools_array, list) and tools_array:
                tool_calls = []
                for idx, t in enumerate(tools_array):
                    if not isinstance(t, dict):
                        continue
                    # Accept both the older {"tool": ..., "args": ...} shape
                    # and the {"name": ..., "arguments": ...} shape used by
                    # agent.py's own history entries (and echoed back by
                    # models that pattern-match their own prior turns) —
                    # without this, a "tools" array using name/arguments
                    # parsed as zero valid tool_calls (tname stayed empty),
                    # fell through every schema check, and the turn was
                    # wrongly reported as "no recognized schema" even
                    # though it was a perfectly valid tool call.
                    tname = str(t.get("tool") or t.get("name") or "").strip()
                    targs = t.get("args") if "args" in t else t.get("arguments", {})
                    tid = t.get("id") or f"tool_call_{idx + 1}"
                    if tname:
                        tool_calls.append({
                            "id": tid,
                            "name": tname,
                            "arguments": targs if isinstance(targs, dict) else {},
                        })
                if tool_calls:
                    return {
                        "content": answer,
                        "tool_calls": tool_calls,
                        "assumptions": assumptions,
                        "unknowns": unknowns,
                    }

            # Single tool call (old format)
            if tool_name:
                return {
                    "content": answer,
                    "tool_calls": [{
                        "id": "tool_call_1",
                        "name": tool_name,
                        "arguments": tool_args if isinstance(tool_args, dict) else {},
                    }],
                    "assumptions": assumptions,
                    "unknowns": unknowns,
                }

            # Final answer (no tool call) — but only if the model actually
            # gave us an answer/thought field. If none of the known keys
            # ("answer", "thought", "tool", "tools") were present, this
            # JSON blob doesn't match any schema we taught the model —
            # most commonly the model echoing back the history's
            # "tools" key (used internally by agent.py's assistant-turn
            # log entries) under a slightly different name, or some other
            # malformed structure. Returning the raw JSON as "content"
            # here would let it silently pass through _loop() in agent.py
            # as a bogus final answer (and later get flagged by cli.py's
            # clean_response() as "still executing", which is exactly
            # backwards — the run has actually stalled, not progressed).
            # Fall through to the "no recognized schema" handling below,
            # which the caller (agent.py's _llm_with_retry / _loop) treats
            # as an empty/non-actionable turn and prompts the model to
            # continue, rather than ending the run.
            if answer:
                return {
                    "content": answer,
                    "tool_calls": [],
                    "assumptions": assumptions,
                    "unknowns": unknowns,
                }

        # --- XML tool calls (fallback) ---
        tool_calls, cleaned = self._parse_xml_tool_calls(raw)
        if tool_calls:
            return {
                "content": cleaned or "",
                "tool_calls": tool_calls,
                "assumptions": [],
                "unknowns": [],
            }

        # --- No structured tool call found ---
        # chat() is used for two different kinds of prompts: agent.py's
        # tool-calling turns (which follow the answer/thought/tool/tools
        # schema handled above) AND other callers — e.g.
        # reflection_manager.py's completion evaluator and post-mortem
        # writer — that ask for their own unrelated JSON schemas
        # ("completed"/"reason", "what_worked"/"what_failed"/...) and
        # parse the returned content themselves via agent._extract_json().
        # Those callers need the raw content regardless of whether it
        # matches the tool-calling schema, so unrecognized JSON must NOT
        # be suppressed in general — only the specific leak pattern this
        # was originally guarding against: a payload that LOOKS like a
        # tool-calling turn (has a "tool", "tools", or "tool_calls" key —
        # most commonly the model echoing that shape back from its own
        # history) but produced no usable tool_calls and no answer. That
        # specific shape is never valid content for ANY caller, so it's
        # still safe to suppress instead of letting it leak through as a
        # bogus final answer (see agent.py's _loop() / cli.py's
        # clean_response()). Anything else — including schemas chat()
        # doesn't recognize at all, like the evaluator/post-mortem JSON —
        # is returned as-is so the caller can parse it in its own way.
        if isinstance(data, dict) and any(k in data for k in ("tool", "tools", "tool_calls")):
            logger.warning("LLM returned an unresolved tool-call-shaped payload with no usable content: %s", raw[:200])
            return {"content": "", "tool_calls": [], "assumptions": [], "unknowns": []}
        return {"content": raw.strip(), "tool_calls": [], "assumptions": [], "unknowns": []}


def get_model_choice() -> LLM:
    """Factory function to create an LLM instance (for compatibility)."""
    return LLM()