"""
Mock responses that behave like a real transport's.

``httpx.Response(content=...)`` reads its own body while it is built, so a
client that later asks for the raw stream (``aiter_raw``) gets StreamConsumed.
A real transport hands over an unread stream; this makes a mock do the same.
"""

import httpx


def on_the_wire(response: httpx.Response) -> httpx.Response:
    """``response`` as a real transport would deliver it: an unread byte stream.

    A response already built from a stream is returned as it is, so a test can
    state its own wire bytes and headers (for example a gzip body).
    """
    if not response.is_stream_consumed:
        return response
    return httpx.Response(
        response.status_code,
        headers=response.headers,
        stream=httpx.ByteStream(response.content),
    )
