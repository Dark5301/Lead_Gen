from collections.abc import Sequence

from leadgen.agents.deps import MAX_CONTEXT_CHARS, render_context
from leadgen.clients.tavily import SourceDocument


def select_documents(
    documents: Sequence[SourceDocument],
    *,
    max_documents: int,
) -> list[SourceDocument]:
    if max_documents <= 0:
        return []

    selected: list[SourceDocument] = []
    for doc in documents:
        if len(render_context([*selected, doc])) <= MAX_CONTEXT_CHARS:
            selected.append(doc)
            if len(selected) >= max_documents:
                break

    return selected
