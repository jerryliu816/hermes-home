"""oMLX provider: what differs from Ollama -- request, envelope, model lookup.

The deadline, transport failures and cancellation are inherited and covered by
``test_ollama_provider.py``. No network.
"""

from __future__ import annotations

import asyncio
import base64
import json

import httpx
import pytest
from structlog.testing import capture_logs

from hermes_home.config import ConfigError, Settings
from hermes_home.core.time import now_utc
from hermes_home.vision.base import CameraEventContext, VisionErrorCode, VisionRequest
from hermes_home.vision.ollama import OBSERVATION_SCHEMA
from hermes_home.vision.omlx import OmlxVisionProvider
from hermes_home.vision.prompts import OMLX_PROMPT_VERSION
from hermes_home.vision.registry import build_provider
from tests.conftest import TINY_IMAGE

BASE_URL = "http://omlx.test:8000"
MODEL = "some-vlm"
SECRET = "SECRET-SENTINEL"
OBSERVATION = {"scene_summary": "An empty porch.", "person_count": 0, "vehicle_count": None}


def _request() -> VisionRequest:
    return VisionRequest(
        image=TINY_IMAGE,
        media_type="image/png",
        context=CameraEventContext(
            camera_key="front_door",
            camera_name="Front Door",
            event_type="camera.motion",
            occurred_at=now_utc(),
        ),
        timeout_seconds=5,
    )


def _reply(content=OBSERVATION, *, finish="stop", message=None, **overrides) -> httpx.Response:
    text = content if isinstance(content, str) else json.dumps(content)
    body = {
        "model": MODEL,
        "choices": [
            {
                "index": 0,
                "message": message or {"role": "assistant", "content": text},
                "finish_reason": finish,
            }
        ],
        "usage": {"prompt_tokens": 985, "completion_tokens": 138},
    }
    body.update(overrides)
    return httpx.Response(200, json=body)


def _provider(response, seen: list | None = None, **kwargs) -> OmlxVisionProvider:
    def handler(request: httpx.Request) -> httpx.Response:
        if seen is not None:
            seen.append(request)
        return response

    client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    return OmlxVisionProvider(base_url=BASE_URL, model=MODEL, client=client, **kwargs)


async def test_request_shape() -> None:
    seen: list[httpx.Request] = []
    await _provider(_reply(), seen).analyze(_request())

    assert str(seen[0].url) == f"{BASE_URL}/v1/chat/completions"
    assert "authorization" not in seen[0].headers
    body = json.loads(seen[0].content)
    assert body["model"] == MODEL
    assert body["stream"] is False
    assert body["temperature"] == 0
    assert body["max_tokens"] == 2048
    assert body["chat_template_kwargs"] == {"enable_thinking": False}
    assert body["response_format"]["json_schema"]["schema"] == OBSERVATION_SCHEMA
    image = body["messages"][1]["content"][1]["image_url"]["url"]
    assert image == "data:image/png;base64," + base64.b64encode(TINY_IMAGE).decode()


async def test_optional_key_is_sent_and_think_can_be_omitted() -> None:
    seen: list[httpx.Request] = []
    await _provider(_reply(), seen, api_key="k", think="omit").analyze(_request())
    assert seen[0].headers["authorization"] == "Bearer k"
    assert "chat_template_kwargs" not in json.loads(seen[0].content)


async def test_valid_reply_records_omlx_provenance() -> None:
    result = await _provider(_reply()).analyze(_request())
    assert result.ok
    assert (result.provider, result.model) == ("omlx", MODEL)
    assert result.prompt_version == OMLX_PROMPT_VERSION
    assert (result.input_tokens, result.output_tokens) == (985, 138)
    assert result.observation.person_count == 0
    assert result.observation.vehicle_count is None


_BAD = {
    "not json": httpx.Response(200, content=b"<html>"),
    "array": httpx.Response(200, json=[]),
    "error in 200": _reply(error={"message": SECRET}),
    "other model": _reply(model="other"),
    "no choices": _reply(choices=[]),
    "choices not objects": _reply(choices=["x"]),
    "truncated": _reply(finish="length"),
    "unfinished": _reply(finish=None),
    "empty": _reply(""),
    "reasoning only": _reply(
        message={"role": "assistant", "content": None, "reasoning_content": json.dumps(OBSERVATION)}
    ),
    "prose": _reply(f"An empty porch {SECRET}"),
    "extra field": _reply({**OBSERVATION, "person_name": SECRET}),
    "usage not an object": _reply("", usage=[1]),
}


@pytest.mark.parametrize("case", sorted(_BAD))
async def test_unusable_replies_are_terminal_and_leak_nothing(case: str) -> None:
    with capture_logs() as logs:
        result = await _provider(_BAD[case]).analyze(_request())
    assert result.error_code is VisionErrorCode.BAD_RESPONSE
    assert result.observation is None
    assert result.retryable is False
    assert result.provider == "omlx"
    assert SECRET not in result.model_dump_json() + json.dumps(logs, default=str)


async def test_http_errors_name_omlx() -> None:
    result = await _provider(httpx.Response(404, text=SECRET)).analyze(_request())
    assert result.error_message == (
        "omlx returned HTTP 404: model not installed or endpoint missing"
    )
    assert result.retryable is False
    assert (await _provider(httpx.Response(503)).analyze(_request())).retryable is True


@pytest.mark.parametrize(
    ("response", "usable", "error"),
    [
        (httpx.Response(200, json={"data": [{"id": MODEL, "model_type": "vlm"}]}), True, None),
        (httpx.Response(200, json={"data": [{"id": MODEL, "model_type": "llm"}]}), False, None),
        (httpx.Response(200, json={"data": []}), False, "model not installed"),
        (httpx.Response(200, json={"detail": "x"}), False, "unexpected response"),
        (httpx.Response(401), False, "HTTP 401 from /v1/models"),
    ],
)
async def test_model_lookup(response, usable, error) -> None:
    seen: list[httpx.Request] = []
    provider = _provider(response, seen)
    assert await provider.health_check() is usable
    assert (await provider.diagnose())["error"] == error
    assert {r.url.path for r in seen} == {"/v1/models"}, "never runs inference"


def _settings(**values) -> Settings:
    return Settings(_env_file=None, vision_provider="omlx", **values)


def test_registry_builds_omlx_from_settings() -> None:
    provider = build_provider(
        _settings(
            vision_model=MODEL,
            omlx_base_url=BASE_URL + "/",
            vision_timeout_seconds=90,
            ingest_lease_seconds=300,
        )
    )
    assert isinstance(provider, OmlxVisionProvider)
    assert provider._base_url == BASE_URL
    asyncio.run(provider.aclose())


def test_omlx_selection_is_checked_like_ollama() -> None:
    with pytest.raises(ConfigError, match="VISION_PROVIDER=omlx"):
        build_provider(_settings())
    with pytest.raises(ConfigError, match="INGEST_LEASE_SECONDS"):
        build_provider(_settings(vision_model=MODEL, vision_timeout_seconds=90))
    with pytest.raises(ValueError, match="OMLX_BASE_URL"):
        _settings(omlx_base_url=BASE_URL + "/v1")
