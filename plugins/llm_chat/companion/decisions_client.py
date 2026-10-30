"""Bounded official Decisions requests, independent of chat models and gateways."""

from __future__ import annotations

import asyncio
from collections.abc import Mapping

import httpx

from utils.companion_core.speech import (
    DEFAULT_SPEAKING_THRESHOLD,
    MAX_DECISIONS_RESPONSE_BYTES,
    SpeechScore,
    SpeechPersona,
    SpeechErrorCode,
    SpeechDecisionError,
    build_speech_request,
    parse_speech_response,
    validate_speech_settings,
)

DECISIONS_ENDPOINT = "https://api.openai.com/v1/decisions"


class DecisionsClient:
    """Reuse one pool without retaining per-call credentials or persona data.

    An injected client is a trusted transport seam and remains caller-owned.
    Its transport must not introduce proxies or retries. Production-owned
    clients explicitly disable both, including environment proxy discovery.
    """

    def __init__(self, *, client: httpx.AsyncClient | None = None) -> None:
        self._owns_client = client is None
        self._client = (
            httpx.AsyncClient(
                trust_env=False,
                follow_redirects=False,
                timeout=None,
                transport=httpx.AsyncHTTPTransport(trust_env=False, retries=0),
            )
            if client is None
            else client
        )
        self._closed = False

    async def evaluate(
        self,
        *,
        api_key: str,
        evidence: Mapping[str, object],
        persona: SpeechPersona,
        timeout: float,
    ) -> SpeechScore:
        outcome: SpeechScore | SpeechErrorCode = "unavailable"
        payload: dict[str, object] | None = None
        try:
            _, deadline = validate_speech_settings(DEFAULT_SPEAKING_THRESHOLD, timeout)
            if (
                self._closed
                or not isinstance(api_key, str)
                or not api_key
                or not api_key.isascii()
                or any(not 33 <= ord(character) <= 126 for character in api_key)
            ):
                raise SpeechDecisionError("unavailable")
            async with asyncio.timeout(deadline):
                # Host-configured character text must not copy this credential
                # into the JSON body; reject it rather than rewriting the persona.
                if (
                    not isinstance(persona, SpeechPersona)
                    or api_key in persona.name
                    or api_key in persona.prompt
                    or api_key in persona.appearance
                    or any(api_key in alias for alias in persona.aliases)
                ):
                    raise SpeechDecisionError("unavailable")
                payload = build_speech_request(evidence, persona=persona)
                outcome = await self._request_score(api_key=api_key, payload=payload, timeout=deadline)
        except SpeechDecisionError as error:
            outcome = error.code
        except Exception:
            # Do not chain HTTPX exceptions: they may own credentialed requests,
            # response bodies, or transport-specific error text. Cancellation is
            # a BaseException and deliberately propagates unchanged.
            outcome = "unavailable"
        finally:
            # A raised public error must not retain these arguments in its frame.
            del api_key, evidence, persona
            payload = None
        if isinstance(outcome, SpeechScore):
            return outcome
        raise SpeechDecisionError(outcome)

    async def _request_score(self, *, api_key: str, payload: dict[str, object], timeout: float) -> SpeechScore:
        async with self._client.stream(
            "POST",
            DECISIONS_ENDPOINT,
            json=payload,
            headers={
                "Authorization": f"Bearer {api_key}",
                "Accept": "application/json",
                "Content-Type": "application/json",
                "Accept-Encoding": "identity",
            },
            auth=None,
            follow_redirects=False,
            timeout=httpx.Timeout(timeout),
        ) as response:
            if response.status_code != 200:
                # In particular, redirects and gateway-style 404s are not retried
                # or converted into a synthetic chat-completions decision.
                raise SpeechDecisionError("unavailable")
            encoding = response.headers.get("content-encoding", "").strip().lower()
            if encoding not in {"", "identity"}:
                # Reject compressed bodies before HTTPX can inflate an unbounded
                # response. The official request explicitly asks for identity.
                raise SpeechDecisionError("invalid_response")
            content_length = response.headers.get("content-length")
            if content_length is not None and (
                not content_length.isascii()
                or not content_length.isdecimal()
                or len(content_length) > 10
                or int(content_length) > MAX_DECISIONS_RESPONSE_BYTES
            ):
                raise SpeechDecisionError("invalid_response")
            body = bytearray()
            async for chunk in response.aiter_bytes(chunk_size=MAX_DECISIONS_RESPONSE_BYTES + 1):
                if len(body) + len(chunk) > MAX_DECISIONS_RESPONSE_BYTES:
                    raise SpeechDecisionError("invalid_response")
                body.extend(chunk)
            return parse_speech_response(bytes(body))

    async def aclose(self) -> None:
        if self._closed:
            return
        if self._owns_client:
            await self._client.aclose()
        self._closed = True
