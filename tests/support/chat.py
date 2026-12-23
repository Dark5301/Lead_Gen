"""A Chat Completions endpoint over a mock transport, for the real chat model."""

import json
from collections.abc import Sequence
from typing import Any

import httpx2
import pytest
from openai import AsyncOpenAI

from leadgen.agents import models as agent_models

type Json = dict[str, Any]


def usage(prompt: int, completion: int, total: int, **details: int) -> Json:
    """A ``usage`` object; ``details`` become its completion_tokens_details."""
    block: Json = {
        "prompt_tokens": prompt,
        "completion_tokens": completion,
        "total_tokens": total,
    }
    if details:
        block["completion_tokens_details"] = details
    return block


def tool_answer(
    name: str,
    arguments: str,
    *,
    signature: str | None = None,
    finish_reason: str = "tool_calls",
    tokens: Json | None = None,
) -> Json:
    """One answer that calls ``name``, with Gemini's thought signature if given."""
    call: Json = {
        "id": "call_1",
        "type": "function",
        "function": {"name": name, "arguments": arguments},
    }
    if signature is not None:
        call["extra_content"] = {"google": {"thought_signature": signature}}
    return {
        "id": "chatcmpl-test",
        "object": "chat.completion",
        "created": 0,
        "model": "test",
        "choices": [
            {
                "index": 0,
                "finish_reason": finish_reason,
                "message": {"role": "assistant", "content": None, "tool_calls": [call]},
            }
        ],
        "usage": tokens or usage(1, 1, 2),
    }


def serve_chat(
    monkeypatch: pytest.MonkeyPatch, answers: Sequence[Json | int]
) -> list[Json]:
    """
    Answer each request with the next of ``answers``; an int is an error status.

    Returns the request bodies, filled in as they arrive. One request more than
    there are answers fails the test.
    """
    bodies: list[Json] = []

    def handler(request: httpx2.Request) -> httpx2.Response:
        assert len(bodies) < len(answers), "one request too many"
        answer = answers[len(bodies)]
        bodies.append(json.loads(request.content))
        if isinstance(answer, int):
            return httpx2.Response(
                answer, json={"error": {"message": "PRIVATE-PROVIDER-DETAIL"}}
            )
        return httpx2.Response(200, json=answer)

    def client_over_mock(**kwargs: Any) -> AsyncOpenAI:
        transport = httpx2.MockTransport(handler)
        return AsyncOpenAI(
            **kwargs, http_client=httpx2.AsyncClient(transport=transport)
        )

    monkeypatch.setattr(agent_models, "AsyncOpenAI", client_over_mock)
    return bodies
