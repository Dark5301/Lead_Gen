"""
Evaluation-only record of an answer the output validator rejected.

The stdout report keeps class names only. With ``--dump-rejections`` the operator
also gets, per rejected case, the quotes the model submitted next to the text they
were checked against, so a matcher false negative can be told from a model fault.

A dump holds third-party page text. It goes only into the directory the operator
names: never into the report, a span or a log line.
"""

import json
import re
from collections.abc import Sequence
from pathlib import Path
from typing import Final

from pydantic_ai.messages import (
    ModelMessage,
    ModelRequest,
    ModelResponse,
    ToolCallPart,
    ToolReturnPart,
)

from leadgen.agents.deps import QualificationDeps
from leadgen.agents.qualification import QUALIFICATION_OUTPUT_TOOL
from leadgen.utils.text import quote_in_context

_FILE_STEM: Final = re.compile(r"^[a-z0-9][a-z0-9.-]{0,252}$")

type Json = bool | int | str | list[Json] | dict[str, Json] | None


def _is_output_retry(part: object) -> bool:
    # pydantic-ai 2.x records "redo your answer to this tool" as a tool return with
    # outcome "retried". Its older RetryPromptPart is deprecated and no longer
    # appears in the history; a retry that answers no tool call (a plain-text reply)
    # is a RetryFeedbackPart and never counts.
    return (
        isinstance(part, ToolReturnPart)
        and part.tool_name == QUALIFICATION_OUTPUT_TOOL
        and part.outcome == "retried"
    )


def has_output_retry(messages: Sequence[ModelMessage]) -> bool:
    """True when the run asked the model to redo its answer to the output tool."""
    return any(
        _is_output_retry(part)
        for message in messages
        if isinstance(message, ModelRequest)
        for part in message.parts
    )


def _retry_text(part: ToolReturnPart) -> str:
    content = part.content
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        # Schema failures: keep where and why, not the echoed input.
        return "; ".join(
            f"{'.'.join(str(step) for step in item.get('loc', ()))}: "
            f"{item.get('msg', '')}"
            for item in content
            if isinstance(item, dict)
        )
    return ""


def _quotes(
    call: ToolCallPart, evidence: QualificationDeps, cited: set[int]
) -> list[Json]:
    try:
        arguments = call.args_as_dict()
    except ValueError:
        return []
    raw = arguments.get("source_quotes")
    if not isinstance(raw, list):
        return []
    found: list[Json] = []
    for item in raw:
        if not isinstance(item, dict):
            continue
        index, text = item.get("document_index"), item.get("text")
        if not isinstance(index, int) or isinstance(index, bool):
            continue
        if not isinstance(text, str):
            continue
        in_range = 0 <= index < len(evidence.documents)
        if in_range:
            cited.add(index)
        found.append(
            {
                "document_index": index,
                "text": text,
                "in_context": quote_in_context(
                    text, evidence.documents[index].normalized_text
                )
                if in_range
                else None,
            }
        )
    return found


def build_rejection_dump(
    domain: str, messages: Sequence[ModelMessage], evidence: QualificationDeps
) -> dict[str, Json]:
    """One entry per answer the model submitted, then the documents it cited."""
    attempts: list[dict[str, Json]] = []
    cited: set[int] = set()
    for message in messages:
        if isinstance(message, ModelResponse):
            for response_part in message.parts:
                if (
                    isinstance(response_part, ToolCallPart)
                    and response_part.tool_name == QUALIFICATION_OUTPUT_TOOL
                ):
                    attempts.append(
                        {
                            "attempt": len(attempts) + 1,
                            "quotes": _quotes(response_part, evidence, cited),
                            "retry_prompt": None,
                        }
                    )
        elif isinstance(message, ModelRequest):
            for request_part in message.parts:
                if (
                    isinstance(request_part, ToolReturnPart)
                    and _is_output_retry(request_part)
                    and attempts
                    and attempts[-1]["retry_prompt"] is None
                ):
                    attempts[-1]["retry_prompt"] = _retry_text(request_part)
    documents: list[Json] = [
        {
            "index": index,
            "url": evidence.documents[index].url,
            "is_first_party": evidence.documents[index].is_first_party,
            "normalized_text": evidence.documents[index].normalized_text,
        }
        for index in sorted(cited)
    ]
    return {
        "domain": domain,
        "context_sha256": evidence.context_sha256,
        "attempts": list(attempts),
        "documents": documents,
    }


def write_rejection_dump(directory: Path, domain: str, dump: dict[str, Json]) -> Path:
    """Write ``<domain>.json`` and return its path. The domain is already normalized."""
    if _FILE_STEM.fullmatch(domain) is None:
        raise ValueError("not a file-safe domain")
    path = directory / f"{domain}.json"
    path.write_text(
        json.dumps(dump, indent=2, ensure_ascii=True) + "\n", encoding="utf-8"
    )
    return path


__all__ = [
    "Json",
    "build_rejection_dump",
    "has_output_retry",
    "write_rejection_dump",
]
