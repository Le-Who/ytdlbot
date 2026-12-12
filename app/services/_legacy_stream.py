import asyncio

from curl_cffi.requests import Response

from app.constants import CHUNK_SIZE
from app.core.asyncio_utils import BufferedDiskWriter, await_owned
from app.core.policy import max_media_file_bytes
from app.core.utils import safe_remove

MAX_MEDIA_BYTES = max_media_file_bytes()
WRITE_BUFFER_BYTES = CHUNK_SIZE


class InvalidBodyLength(ValueError):
    pass


async def stream_response(
    response: Response, output_path: str, *, chunk_size: int | None = WRITE_BUFFER_BYTES
) -> int:
    headers = {key.lower(): value for key, value in response.headers.items()}
    encoding = (headers.get("content-encoding") or "").strip().lower()
    declared = headers.get("content-length")
    expected = None
    if encoding in {"", "identity"} and declared is not None:
        length = str(declared).strip()
        if not length.isascii() or not length.isdecimal():
            raise InvalidBodyLength("invalid media response length")
        expected = int(length)
        if expected > MAX_MEDIA_BYTES:
            raise ValueError("media exceeds configured byte limit")

    chunks = (
        response.aiter_content(chunk_size=chunk_size)
        if chunk_size
        else response.aiter_content()
    )
    written = 0
    output = open(output_path, "wb")  # noqa: ASYNC230, SIM115
    try:
        try:
            writer = BufferedDiskWriter(output, WRITE_BUFFER_BYTES)
            async for chunk in chunks:
                if not chunk:
                    continue
                written += len(chunk)
                if written > MAX_MEDIA_BYTES:
                    raise ValueError("media exceeds configured byte limit")
                await writer.write(chunk)
            await writer.flush()
        finally:
            await await_owned(asyncio.to_thread(output.close))
        if not written or (expected is not None and written != expected):
            raise InvalidBodyLength("empty or truncated media response")
        return written
    except BaseException:
        safe_remove(output_path)
        raise
