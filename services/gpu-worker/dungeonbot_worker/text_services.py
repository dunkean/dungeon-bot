"""Coordinate two independent providers; persist their source-bound decisions."""
import asyncio

import httpx
from dungeonbot_contracts import Category, Interpretation
from dungeonbot_contracts.text import CorrectionResult, RoutingDecision, TextRequest

from .classification import local_destination, safe_cleanup


def category_for(decision):
    if decision.needs_review:
        return Category.UNKNOWN
    if decision.intent.label in {"RULES_QUESTION", "RULES_STATEMENT"}:
        return Category.RULES_MECHANICS
    if decision.intent.label == "GM_NARRATION":
        return Category.GM_NARRATION
    if decision.scope.label == "IN_GAME":
        return Category.IN_CHARACTER
    if decision.scope.label == "OUT_OF_GAME":
        return Category.OUT_OF_CHARACTER
    return Category.UNKNOWN


class TextServices:
    def __init__(self, config):
        self.config = config
        self.http = httpx.AsyncClient(timeout=config.text_service_timeout_seconds, trust_env=False, follow_redirects=False)
        self.services = {"correction": {"available": False}, "routing": {"available": False}}
        self.accepted = self.fallbacks = 0
        self.busy = 0

    def health(self):
        return {"provider": "split", "configured_model": self.config.text_routing_model,
                "available": self.services["routing"]["available"], "services": self.services,
                "failure": self.services["routing"].get("failure"),
                "accepted": self.accepted, "fallbacks": self.fallbacks}

    async def call(self, service, path, request=None):
        url = getattr(self.config, f"text_{service}_url")
        if not await local_destination(url):
            raise ValueError("private_text_service_required")
        headers = {"Authorization": "Bearer " + self.config.service_secret}
        async with asyncio.timeout(self.config.text_service_timeout_seconds):
            async with self.http.stream("POST" if request else "GET", url.rstrip("/") + path, headers=headers,
                                        **({"json": request.model_dump(mode="json")} if request else {})) as response:
                response.raise_for_status()
                body = bytearray()
                async for chunk in response.aiter_bytes():
                    body.extend(chunk)
                    if len(body) > 131072:
                        raise ValueError("oversized_text_service_response")
                import json
                return json.loads(body)

    async def probe(self):
        for service in self.services:
            try:
                data = await self.call(service, "/internal/health")
                self.services[service] = {"available": data.get("available") is True}
            except (httpx.HTTPError, ValueError, TypeError, TimeoutError) as error:
                self.services[service] = {"available": False, "failure": type(error).__name__}

    async def classify(self, raw, dictionary, remote_opt_in=False, context=None):
        fallback = Interpretation(clean_text=raw)
        if not raw or not context or self.busy >= 2:
            self.fallbacks += 1
            return fallback
        try:
            request = TextRequest(source=context, raw_text=raw, text=raw, dictionary=dictionary,
                                  themes=self.config.text_routing_themes,
                                  remote_opt_in=remote_opt_in and self.config.remote_llm_enabled)
        except ValueError:
            self.fallbacks += 1
            return fallback
        self.busy += 1
        try:
            try:
                data = await self.call("correction", "/internal/correct", request)
                correction = CorrectionResult.model_validate(data)
                if correction.source != request.source or not safe_cleanup(raw, correction.text):
                    raise ValueError("unsafe_or_stale_correction")
                fallback.clean_text, fallback.edits, fallback.correction = correction.text, correction.edits, correction
                request.text = correction.text
                self.services["correction"] = {"available": correction.status in {"accepted", "unchanged"}}
            except (httpx.HTTPError, ValueError, KeyError, TypeError, TimeoutError) as error:
                self.services["correction"] = {"available": False, "failure": type(error).__name__}
            # A failed correction still permits routing of the unchanged ASR.
            try:
                data = await self.call("routing", "/internal/route", request)
                decision = RoutingDecision.model_validate(data)
                if decision.source != request.source or any(theme.label not in request.themes for theme in decision.themes):
                    raise ValueError("stale_or_invalid_routing")
                if decision.rag_candidate and (decision.rag_candidate.source != request.source or decision.rag_candidate.query != request.text):
                    raise ValueError("invalid_rag_provenance")
                fallback.routing = decision
                fallback.category = category_for(decision)
                fallback.category_confidence = min(decision.scope.confidence, decision.intent.confidence)
                fallback.needs_review = decision.needs_review or fallback.category == Category.UNKNOWN
                if fallback.category == Category.UNKNOWN:
                    fallback.category_confidence = 0
                self.services["routing"] = {"available": decision.status == "accepted"}
                if decision.status == "accepted":
                    self.accepted += 1
                else:
                    self.fallbacks += 1
            except (httpx.HTTPError, ValueError, KeyError, TypeError, TimeoutError) as error:
                self.services["routing"] = {"available": False, "failure": type(error).__name__}
                self.fallbacks += 1
            return fallback
        finally:
            self.busy -= 1

    async def close(self):
        await self.http.aclose()
