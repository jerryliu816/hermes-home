"""Local vision provider: a model served by oMLX on this machine.

oMLX speaks the OpenAI-compatible ``/v1/chat/completions`` API and has no
Ollama endpoints, so only the request, the response envelope and the metadata
lookup live here. The deadline, size cap, error mapping, no-leak rule and strict
observation validation are the Ollama provider's own code: a local model is held
to one contract whichever runner serves it.
"""

from __future__ import annotations

import asyncio
import base64
import json
from typing import Any

import httpx

from hermes_home.domain.observations import SceneObservation
from hermes_home.vision.base import VisionRequest
from hermes_home.vision.ollama import (
    DIAGNOSTIC_TIMEOUT_SECONDS,
    MAX_METADATA_BYTES,
    MAX_RESPONSE_BYTES,
    OBSERVATION_SCHEMA,
    OllamaVisionProvider,
    ThinkSetting,
    _BadResponse,
    _read_capped,
    _token_count,
)
from hermes_home.vision.prompts import (
    OLLAMA_JSON_GUIDANCE,
    OMLX_PROMPT_VERSION,
    build_system_prompt,
    build_user_prompt,
)


class OmlxVisionProvider(OllamaVisionProvider):
    """Scene analysis via a local oMLX vision model."""

    name = "omlx"
    prompt_version = OMLX_PROMPT_VERSION
    chat_path = "/v1/chat/completions"

    def __init__(
        self,
        *,
        base_url: str,
        model: str,
        max_tokens: int = 2048,
        think: ThinkSetting = "false",
        api_key: str = "",
        client: httpx.AsyncClient | None = None,
        max_response_bytes: int = MAX_RESPONSE_BYTES,
    ) -> None:
        super().__init__(
            base_url=base_url,
            model=model,
            num_predict=max_tokens,
            think=think,
            client=client,
            max_response_bytes=max_response_bytes,
        )
        if api_key:
            self._headers = {"Authorization": f"Bearer {api_key}"}

    def build_payload(self, request: VisionRequest) -> dict[str, Any]:
        image = base64.b64encode(request.image).decode("ascii")
        payload: dict[str, Any] = {
            "model": self._model,
            "stream": False,
            "temperature": 0,
            "max_tokens": self._num_predict,
            "messages": [
                {"role": "system", "content": build_system_prompt(request.context)},
                {
                    "role": "user",
                    "content": [
                        {
                            "type": "text",
                            "text": build_user_prompt(request.context) + OLLAMA_JSON_GUIDANCE,
                        },
                        {
                            "type": "image_url",
                            "image_url": {"url": f"data:{request.media_type};base64,{image}"},
                        },
                    ],
                },
            ],
            "response_format": {
                "type": "json_schema",
                "json_schema": {
                    "name": "scene_observation",
                    "strict": True,
                    "schema": OBSERVATION_SCHEMA,
                },
            },
        }
        if self._think != "omit":
            payload["chat_template_kwargs"] = {"enable_thinking": self._think == "true"}
        return payload

    def _parse(self, body: bytes) -> tuple[SceneObservation, dict[str, int | None]]:
        try:
            envelope = json.loads(body)
        except ValueError:
            raise _BadResponse("omlx response was not valid JSON") from None
        if not isinstance(envelope, dict):
            raise _BadResponse("omlx response envelope was not a JSON object")

        reported = envelope.get("usage")
        reported = reported if isinstance(reported, dict) else {}
        usage = {
            "input_tokens": _token_count(reported.get("prompt_tokens")),
            "output_tokens": _token_count(reported.get("completion_tokens")),
        }
        if "error" in envelope:
            raise _BadResponse("omlx reported an error in a successful response", usage)
        # Recording our model name on another model's answer would misattribute it.
        if envelope.get("model") != self._model:
            raise _BadResponse("omlx response named a different model than requested", usage)
        choices = envelope.get("choices")
        if not isinstance(choices, list) or len(choices) != 1 or not isinstance(choices[0], dict):
            raise _BadResponse("omlx response did not have exactly one choice", usage)
        finish_reason = choices[0].get("finish_reason")
        if finish_reason != "stop":
            named = "length" if finish_reason == "length" else "other"
            raise _BadResponse(
                f"omlx generation did not finish normally (finish_reason={named})", usage
            )
        message = choices[0].get("message")
        # Only ``content`` is read: a reasoning trace is not an observation.
        content = message.get("content") if isinstance(message, dict) else None
        if not isinstance(content, str) or not content.strip():
            raise _BadResponse("omlx response had no message content", usage)
        return self._observation(content, usage), usage

    async def diagnose(self) -> dict[str, Any]:
        """What ``/v1/models`` says about the model. Loads nothing."""
        report: dict[str, Any] = {
            "base_url": self._base_url,
            "model": self._model,
            "reachable": False,
            "model_present": False,
            "model_type": None,
            "vision": False,
            "think_setting": self._think,
            # A chat template ignores a switch it does not know; nothing to reject.
            "think_setting_ok": True,
            "error": None,
        }
        try:
            async with (
                asyncio.timeout(DIAGNOSTIC_TIMEOUT_SECONDS),
                self._client.stream(
                    "GET",
                    f"{self._base_url}/v1/models",
                    headers=self._headers,
                    timeout=httpx.Timeout(DIAGNOSTIC_TIMEOUT_SECONDS),
                ) as response,
            ):
                report["reachable"] = True
                if response.status_code != 200:
                    report["error"] = f"HTTP {response.status_code} from /v1/models"
                    return report
                listing = json.loads(await _read_capped(response, MAX_METADATA_BYTES))
                models = {m["id"]: m for m in listing["data"]}
        except (TimeoutError, httpx.TimeoutException):
            report["error"] = "timed out"
            return report
        except httpx.TransportError:
            report["error"] = "unreachable"
            return report
        except Exception:
            report["error"] = "unexpected response"
            return report

        model = models.get(self._model)
        if model is None:
            report["error"] = "model not installed"
            return report
        report["model_present"] = True
        report["model_type"] = model.get("model_type")
        report["vision"] = report["model_type"] == "vlm"
        return report
