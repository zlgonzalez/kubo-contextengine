"""LiteLLM-compatible AI gateway client with retry, version tracking, and strict validation.

Implements FR-055, FR-056, FR-057.
"""

from __future__ import annotations

import hashlib
import json
import random
import threading
import time
from dataclasses import dataclass
from typing import Any, TypeVar

import httpx
from pydantic import BaseModel, ValidationError

from contextengine.config import Settings

TModel = TypeVar("TModel", bound=BaseModel)


class GatewayError(RuntimeError):
    """Raised when the AI gateway is unreachable, rate-limited, or returns invalid output."""

    def __init__(self, message: str, retryable: bool = True) -> None:
        super().__init__(message)
        self.retryable = retryable


@dataclass(frozen=True)
class EmbeddingResult:
    vector: list[float]
    model_name: str
    model_version: str


@dataclass(frozen=True)
class StructuredResult:
    payload: Any
    model_name: str
    model_version: str


class AIGatewayClient:
    """Routes 100% of LLM and embedding requests through an OpenAI-compatible LiteLLM gateway."""

    def __init__(
        self,
        settings: Settings,
        http_client: httpx.Client | None = None,
        sleep_fn: Any = time.sleep,
    ) -> None:
        self.settings = settings
        self._owns_client = http_client is None
        self._client = http_client or httpx.Client(
            timeout=httpx.Timeout(settings.ai_gateway_timeout_s, connect=5.0),
            limits=httpx.Limits(max_connections=20, max_keepalive_connections=10),
        )
        self._sleep = sleep_fn
        self._call_lock = threading.Lock()
        self.call_count = 0

    def close(self) -> None:
        if self._owns_client:
            self._client.close()

    def __enter__(self) -> AIGatewayClient:
        return self

    def __exit__(self, *_: object) -> None:
        self.close()

    def _headers(self) -> dict[str, str]:
        headers = {"Content-Type": "application/json"}
        if self.settings.ai_gateway_api_key:
            api_key = self.settings.ai_gateway_api_key.get_secret_value()
            if api_key:
                headers["Authorization"] = f"Bearer {api_key}"
        return headers

    def _post_with_retry(
        self,
        path: str,
        body: dict[str, Any],
        *,
        max_retries_override: int | None = None,
    ) -> dict[str, Any]:
        url = f"{self.settings.ai_gateway_base_url.rstrip('/')}/{path.lstrip('/')}"
        last_err: Exception | None = None
        retries = self.settings.ai_gateway_max_retries if max_retries_override is None else max_retries_override
        max_attempts = max(1, retries + 1)

        for attempt in range(max_attempts):
            try:
                with self._call_lock:
                    self.call_count += 1
                resp = self._client.post(url, headers=self._headers(), json=body)
                if resp.status_code in {429, 500, 502, 503, 504}:
                    raise GatewayError(f"Gateway HTTP {resp.status_code}: {resp.text[:200]}", retryable=True)
                if resp.status_code >= 400:
                    raise GatewayError(f"Gateway HTTP {resp.status_code}: {resp.text[:200]}", retryable=False)
                return resp.json()
            except GatewayError as exc:
                last_err = exc
                if not exc.retryable or attempt + 1 >= max_attempts:
                    raise
            except (httpx.HTTPError, ValueError) as exc:
                last_err = GatewayError(f"Gateway transport/parse error: {exc}", retryable=True)
                if attempt + 1 >= max_attempts:
                    raise last_err from exc

            backoff = (0.5 * (2**attempt)) + random.uniform(0.0, 0.25)
            self._sleep(backoff)

        raise GatewayError(f"Gateway call failed: {last_err}", retryable=True)

    def embed(
        self, text: str, purpose: str = "search", *, max_retries_override: int | None = None
    ) -> EmbeddingResult:
        """Compute an embedding via the configured gateway model for the requested purpose."""
        model = (
            self.settings.linkage_embedding_model
            if purpose == "linkage"
            else self.settings.embedding_model
        )
        data = self._post_with_retry(
            "embeddings", {"model": model, "input": text}, max_retries_override=max_retries_override
        )
        try:
            vector = data["data"][0]["embedding"]
            if not isinstance(vector, list) or not vector:
                raise ValueError("Empty embedding vector")
            model_version = str(data.get("model") or model)
            return EmbeddingResult(vector=[float(v) for v in vector], model_name=model, model_version=model_version)
        except (KeyError, IndexError, TypeError, ValueError) as exc:
            raise GatewayError(f"Invalid embedding response from gateway: {exc}", retryable=False) from exc

    def extract_structured(
        self,
        prompt: str,
        system_prompt: str,
        response_model: type[TModel],
        model_override: str | None = None,
    ) -> StructuredResult:
        """Call chat completions with JSON output and strictly validate against response_model."""
        model = model_override or self.settings.extraction_model
        schema_json = json.dumps(response_model.model_json_schema(), separators=(",", ":"))
        full_system = (
            f"{system_prompt}\n\n"
            "You MUST return a single valid JSON object strictly conforming to this JSON Schema "
            f"(use these exact field names):\n{schema_json}"
        )
        body = {
            "model": model,
            "response_format": {"type": "json_object"},
            "messages": [
                {"role": "system", "content": full_system},
                {"role": "user", "content": prompt},
            ],
            "temperature": 0.0,
        }
        data = self._post_with_retry("chat/completions", body)
        try:
            content = data["choices"][0]["message"]["content"]
            raw = json.loads(content) if isinstance(content, str) else content
            validated = response_model.model_validate(raw)
            fingerprint = data.get("system_fingerprint") or data.get("model") or model
            return StructuredResult(payload=validated, model_name=model, model_version=str(fingerprint))
        except (KeyError, IndexError, TypeError, json.JSONDecodeError, ValidationError) as exc:
            raise GatewayError(f"Malformed structured extraction output: {exc}", retryable=False) from exc


def deterministic_test_embedding(text: str, dims: int = 16) -> list[float]:
    """Deterministic local vector helper for unit/offline tests (never used in prod)."""
    digest = hashlib.sha256(text.encode("utf-8")).digest()
    raw = [((digest[i % len(digest)] / 255.0) * 2.0 - 1.0) for i in range(dims)]
    norm = sum(x * x for x in raw) ** 0.5 or 1.0
    return [x / norm for x in raw]
