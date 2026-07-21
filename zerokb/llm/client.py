"""Ollama client: role-based models, JSON-schema structured outputs, retries.

All non-trivial calls are two-step (see two_step): free-text analysis first, then a
small schema-constrained extraction — constrained decoding on big schemas degrades
local-model reasoning, so we never mix thinking and formatting in one call.
"""

from __future__ import annotations

import json
import time
from typing import Any

import httpx
import numpy as np
from pydantic import BaseModel

from ..config import ModelsConfig, ModelRole


class LLMError(RuntimeError):
    pass


PING_TIMEOUT = 5.0


class OllamaClient:
    def __init__(self, cfg: ModelsConfig, transport: httpx.BaseTransport | None = None):
        self.cfg = cfg
        self._http = httpx.Client(
            base_url=cfg.ollama_url, timeout=cfg.request_timeout, transport=transport
        )

    # -- health ---------------------------------------------------------------

    def ping(self) -> bool:
        try:
            return self._http.get("/api/version", timeout=PING_TIMEOUT).status_code == 200
        except httpx.HTTPError:
            return False

    def wait_healthy(self, attempts: int = 30, delay: float = 2.0) -> None:
        for _ in range(attempts):
            if self.ping():
                return
            time.sleep(delay)
        raise LLMError(f"Ollama not reachable at {self.cfg.ollama_url}")

    def role(self, name: str) -> ModelRole:
        return getattr(self.cfg, name)

    # -- core calls -----------------------------------------------------------

    def chat(
        self,
        role: str,
        system: str,
        user: str,
        schema: dict | None = None,
        retries: int = 3,
    ) -> str:
        r = self.role(role)
        body: dict[str, Any] = {
            "model": r.model,
            "messages": [
                {"role": "system", "content": system},
                {"role": "user", "content": user},
            ],
            "stream": False,
            "options": {
                "num_ctx": r.num_ctx,
                "temperature": r.temperature,
                "num_predict": r.max_predict,
            },
        }
        if schema is not None:
            body["format"] = schema
        last: Exception | None = None
        truncations = 0
        for attempt in range(retries):
            try:
                resp = self._http.post("/api/chat", json=body)
                resp.raise_for_status()
                data = resp.json()
                content = data.get("message", {}).get("content", "")
                truncated = data.get("done_reason") == "length"
            except (httpx.HTTPError, ValueError, KeyError) as e:
                last = e
                time.sleep(min(2**attempt, 15))
                continue
            if not truncated:
                return content
            # truncated output is silently wrong (partial reasoning gets extracted
            # into confident claims) — retry with more room, never return it
            truncations += 1
            if schema is None and truncations > 1:
                raise LLMError("analysis truncated at num_predict even after doubling")
            body["options"]["num_predict"] = body["options"]["num_predict"] * 2
            last = LLMError("output truncated (num_predict)")
        raise LLMError(f"chat failed after {retries} attempts: {last}")

    def extract(
        self,
        role: str,
        system: str,
        user: str,
        model_cls: type[BaseModel],
        retries: int = 3,
    ) -> BaseModel:
        """Schema-constrained call, validated by Pydantic; retries on invalid JSON."""
        schema = model_cls.model_json_schema()
        last: Exception | None = None
        for attempt in range(retries):
            raw = self.chat(role, system, user, schema=schema, retries=2)
            try:
                return model_cls.model_validate(json.loads(raw))
            except Exception as e:  # invalid JSON or schema mismatch
                last = e
                user = (
                    user
                    + f"\n\nYour previous answer was invalid ({e}). "
                    "Answer again with valid JSON only."
                )
        raise LLMError(f"extract failed: {last}")

    def two_step(
        self,
        analyze_role: str,
        extract_role: str,
        system: str,
        user: str,
        extract_instruction: str,
        model_cls: type[BaseModel],
    ) -> tuple[str, BaseModel]:
        """Free-text analysis first, then extract ONE small object from it."""
        analysis = self.chat(analyze_role, system, user)
        extracted = self.extract(
            extract_role,
            "You convert an analysis into structured JSON. "
            "Use ONLY facts present in the analysis. Do not add anything.",
            f"ANALYSIS:\n{analysis}\n\nTASK:\n{extract_instruction}",
            model_cls,
        )
        return analysis, extracted

    # -- embeddings -----------------------------------------------------------

    def embed(self, texts: list[str], retries: int = 3) -> np.ndarray:
        r = self.role("embedder")
        last: Exception | None = None
        for attempt in range(retries):
            try:
                resp = self._http.post(
                    "/api/embed", json={"model": r.model, "input": texts}
                )
                resp.raise_for_status()
                vecs = np.array(resp.json()["embeddings"], dtype=np.float32)
                norms = np.linalg.norm(vecs, axis=1, keepdims=True)
                norms[norms == 0] = 1.0
                return vecs / norms
            except (httpx.HTTPError, KeyError) as e:
                last = e
                time.sleep(min(2**attempt, 15))
        raise LLMError(f"embed failed: {last}")
