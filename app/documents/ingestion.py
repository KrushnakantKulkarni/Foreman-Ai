"""Bounded upload parsing and deterministic document preparation."""

import asyncio
import logging
import re
import sys
import threading
import unicodedata
from dataclasses import dataclass
from pathlib import PurePath

from fastapi import HTTPException, Request
from starlette.datastructures import FormData, UploadFile
from starlette.formparsers import MultiPartException, MultiPartParser
from starlette.requests import ClientDisconnect
from python_multipart.exceptions import MultipartParseError
from python_multipart.multipart import MultipartParser, parse_options_header

REQUEST_LIMIT = 6 * 1024 * 1024
FILE_LIMIT = 5 * 1024 * 1024
CHAR_LIMIT = 500_000
CHUNK_LIMIT = 1_000
FEED_SIZE = 64 * 1024
HEADER_BYTES_LIMIT = 16 * 1024
HEADER_COUNT_LIMIT = 32
# RFC 2046 allows spaces inside a boundary, but not at its end.
BOUNDARY = re.compile(rb"[0-9A-Za-z'()+_,./:=? -]{0,69}[0-9A-Za-z'()+_,./:=?-]")
CONTENT_TYPES = {
    ".pdf": "application/pdf",
    ".txt": "text/plain",
    ".md": "text/markdown",
    ".markdown": "text/markdown",
}


def _error(status: int, code: str) -> HTTPException:
    return HTTPException(status, detail={"code": code})


class SpoolCleanupUnconfirmed(HTTPException):
    def __init__(self, code="upload_cleanup_failed"):
        super().__init__(503, detail={"code": code})


class ResourceCleanupUnconfirmed(HTTPException):
    def __init__(self):
        super().__init__(503, detail={"code": "resource_cleanup_unconfirmed"})


# This latch is process-local. Clear it only by a verified shutdown and restart.
resource_admission_blocked = threading.Event()
_pending_cleanup = set()


def retain_resource_admission(resource, primary=None):
    resource_admission_blocked.set()
    logging.getLogger(__name__).error(
        "Resource cleanup unconfirmed for %s (primary: %s)", resource,
        type(primary).__name__ if primary is not None else "none",
    )


def require_resource_capacity():
    if resource_admission_blocked.is_set():
        raise ResourceCleanupUnconfirmed()


async def cleanup_resource(action, resource, *, timeout=5, error=None, report_only=False, on_failure=None):
    """Bound the caller's wait without interrupting or abandoning resource cleanup."""
    primary = sys.exception()

    def finished(task):
        _pending_cleanup.discard(task)
        if not task.cancelled():
            task.exception()

    async def supervise():
        async def run():
            await action()

        cleanup = asyncio.create_task(run())
        try:
            done, _ = await asyncio.wait({cleanup}, timeout=timeout)
            if done:
                cleanup.result()
                return True
            _pending_cleanup.add(cleanup)
            cleanup.add_done_callback(finished)
        except (Exception, asyncio.CancelledError):
            pass
        retain_resource_admission(resource, primary)
        if on_failure is not None:
            on_failure()
        return False

    supervisor = asyncio.create_task(supervise())
    try:
        confirmed = await wait_for_cleanup(supervisor)
    except asyncio.CancelledError:
        if primary is None or supervisor.cancelled():
            raise
        confirmed = supervisor.result()
    if not confirmed and primary is None and not report_only:
        raise (error if error is not None else ResourceCleanupUnconfirmed()) from None
    return confirmed


async def drain_cleanup(timeout=5):
    if _pending_cleanup:
        await asyncio.wait(tuple(_pending_cleanup), timeout=timeout)
    return not _pending_cleanup and not resource_admission_blocked.is_set()


class BoundedMultipartParser(MultiPartParser):
    def __init__(self, headers, stream):
        super().__init__(headers, stream, max_files=1, max_fields=0)
        self.complete = False
        self.file_bytes = 0

    def on_part_begin(self) -> None:
        super().on_part_begin()
        self.header_bytes = 0
        self.header_count = 0

    def _count_header_bytes(self, size: int) -> None:
        self.header_bytes += size
        if self.header_bytes > HEADER_BYTES_LIMIT:
            raise _error(413, "multipart_headers_too_large")

    def on_header_field(self, data: bytes, start: int, end: int) -> None:
        if self.header_count >= HEADER_COUNT_LIMIT:
            raise _error(413, "multipart_headers_too_large")
        self._count_header_bytes(end - start)
        super().on_header_field(data, start, end)

    def on_header_value(self, data: bytes, start: int, end: int) -> None:
        self._count_header_bytes(end - start)
        super().on_header_value(data, start, end)

    def on_part_data(self, data: bytes, start: int, end: int) -> None:
        if self._current_part.file is not None:
            self.file_bytes += end - start
            if self.file_bytes > FILE_LIMIT:
                raise _error(413, "file_too_large")
        super().on_part_data(data, start, end)

    def on_end(self) -> None:
        self.complete = True

    def on_header_end(self) -> None:
        self.header_count += 1
        if self._current_partial_header_name.lower() == b"content-disposition":
            if any(byte < 32 or byte == 127 for byte in self._current_partial_header_value):
                raise _error(422, "invalid_filename")
        super().on_header_end()

    def close_files(self) -> None:
        confirmed = True
        for file in self._files_to_close_on_error:
            try:
                file.close()
            except Exception:
                # Some file implementations report an error after closing.
                pass
            try:
                if not file.closed:
                    confirmed = False
            except Exception:
                confirmed = False
        if not confirmed:
            logging.getLogger(__name__).error("Multipart spool closure unconfirmed")
            raise SpoolCleanupUnconfirmed

    def feed(self, parser: MultipartParser, data: bytes) -> None:
        parser.write(data)
        for part, content in self._file_parts_to_write:
            part.file.file.write(content)
        for part in self._file_parts_to_finish:
            part.file.file.seek(0)
        self._file_parts_to_write.clear()
        self._file_parts_to_finish.clear()

    async def parse(self) -> FormData:
        # Use Starlette's callbacks without its loop-thread writes and exception cleanup.
        _, params = parse_options_header(self.headers["content-type"])
        boundary = params.get(b"boundary", b"")
        if not BOUNDARY.fullmatch(boundary):
            raise _error(422, "invalid_multipart")
        self._charset = params.get(b"charset", b"utf-8").decode("latin-1")
        callbacks = {
            name: getattr(self, name) for name in (
                "on_part_begin", "on_part_data", "on_part_end", "on_header_field",
                "on_header_value", "on_header_end", "on_headers_finished", "on_end",
            )
        }
        parser = MultipartParser(
            boundary, callbacks, max_header_count=HEADER_COUNT_LIMIT,
            max_header_size=HEADER_BYTES_LIMIT + 2,  # Include colon and separator space.
        )
        try:
            async for data in self.stream:
                await _run_sync(self.feed, parser, data)
        except MultipartParseError as exc:
            if str(exc) in {"Maximum header count exceeded", "Maximum header size exceeded"}:
                raise _error(413, "multipart_headers_too_large") from None
            raise
        parser.finalize()
        return FormData(self.items)


async def wait_for_cleanup(task, on_cancel=None):
    cancelled = None
    while not task.done():
        try:
            await asyncio.shield(task)
        except asyncio.CancelledError as exc:
            if cancelled is None and on_cancel is not None:
                on_cancel()
            cancelled = exc
        except Exception:
            break
    if cancelled is not None:
        if not task.cancelled():
            failure = task.exception()
            if isinstance(failure, SpoolCleanupUnconfirmed):
                raise failure from None
        raise cancelled
    return task.result()


async def _run_sync(function, *args, on_cancel=None):
    return await wait_for_cleanup(
        asyncio.create_task(asyncio.to_thread(function, *args)), on_cancel
    )


async def _bounded_stream(request: Request):
    total = 0
    async for data in request.stream():
        total += len(data)
        if total > REQUEST_LIMIT:
            raise _error(413, "request_too_large")
        for start in range(0, len(data), FEED_SIZE):
            yield data[start:start + FEED_SIZE]


def _validate_name(filename: str | None) -> str:
    if not filename or len(filename) > 255 or filename in {".", ".."}:
        raise _error(422, "invalid_filename")
    if (filename != filename.strip() or filename.endswith(".")
            or any(c in filename for c in '/\\:<>"|?*')
            or any(unicodedata.category(c).startswith("C") for c in filename)):
        raise _error(422, "invalid_filename")
    if filename.split(".")[0].upper() in {
        "CON", "PRN", "AUX", "NUL", *(f"COM{i}" for i in range(1, 10)),
        *(f"LPT{i}" for i in range(1, 10)),
    }:
        raise _error(422, "invalid_filename")
    if PurePath(filename).suffix.lower() not in CONTENT_TYPES:
        raise _error(415, "unsupported_file_format")
    return filename


@dataclass(frozen=True)
class Chunk:
    chunk_index: int
    content: str
    page_number: int | None


def chunk_segments(segments: list[tuple[int | None, str]]) -> list[Chunk]:
    chunks: list[Chunk] = []
    for page_number, content in segments:
        if not content.strip():
            continue
        for start in range(0, len(content), 800):
            part = content[start:start + 1000]
            if part.strip():
                if len(chunks) >= CHUNK_LIMIT:
                    raise _error(422, "too_many_chunks")
                chunks.append(Chunk(len(chunks), part, page_number))
            if start + 1000 >= len(content):
                break
    if not chunks:
        raise _error(422, "empty_document")
    return chunks


def _validate_text(content: str) -> None:
    for character in content:
        category = unicodedata.category(character)
        if category == "Cs" or (category == "Cc" and character not in "\t\n\r"):
            raise _error(422, "invalid_document")


def _prepare(filename: str, data: bytes, cancelled: threading.Event | None = None) -> list[Chunk]:
    extension = PurePath(filename).suffix.lower()
    if not data:
        raise _error(422, "empty_document")
    if extension == ".pdf":
        if not data.startswith(b"%PDF-") or b"%%EOF" not in data[-1024:]:
            raise _error(422, "invalid_document")
        from app.documents.pdf_parser import PdfParserError, extract_pdf

        try:
            pages = extract_pdf(data, cancelled)
        except PdfParserError as exc:
            if exc.code == "parser_cleanup_failed":
                retain_resource_admission("PDF parser", exc.__cause__)
                raise SpoolCleanupUnconfirmed(exc.code) from None
            status = 504 if exc.code == "parser_timeout" else 503 if exc.code.startswith("parser_") else 422
            raise _error(status, exc.code) from None
        for _, content in pages:
            _validate_text(content)
        return chunk_segments(pages)
    if data.removeprefix(b"\xef\xbb\xbf").lstrip().startswith(b"%PDF-"):
        raise _error(422, "invalid_document")
    try:
        content = data.decode("utf-8", errors="strict")
    except UnicodeDecodeError:
        raise _error(422, "invalid_document") from None
    if len(content) > CHAR_LIMIT:
        raise _error(422, "extraction_limit_exceeded")
    _validate_text(content)
    return chunk_segments([(None, content)])


@dataclass(frozen=True)
class PreparedUpload:
    filename: str
    content_type: str
    size_bytes: int
    chunks: list[Chunk]


async def prepare_upload(request: Request) -> PreparedUpload:
    if request.headers.get("content-type", "").split(";", 1)[0].strip().lower() != "multipart/form-data":
        raise _error(415, "unsupported_media_type")
    parser = BoundedMultipartParser(request.headers, _bounded_stream(request))
    try:
        # Request-body reception deadline only; kept distinct from text processing.
        async with asyncio.timeout(30):
            form = await parser.parse()
            if not parser.complete or len(form.multi_items()) != 1:
                raise _error(422, "invalid_multipart")
            field, upload = form.multi_items()[0]
            if field != "file" or not isinstance(upload, UploadFile):
                raise _error(422, "invalid_multipart")
            filename = _validate_name(upload.filename)
            data = await _run_sync(upload.file.read, FILE_LIMIT + 1)
            if len(data) > FILE_LIMIT:
                raise _error(413, "file_too_large")
    except TimeoutError:
        raise _error(504, "upload_timeout") from None
    except (MultiPartException, MultipartParseError, ClientDisconnect, KeyError, ValueError):
        raise _error(422, "invalid_multipart") from None
    finally:
        primary = sys.exception()

        async def close_spools():
            closed = await cleanup_resource(lambda: asyncio.to_thread(parser.close_files), "multipart spool", report_only=True)
            if not closed and primary is None:
                raise SpoolCleanupUnconfirmed()

        await wait_for_cleanup(asyncio.create_task(close_spools()))

    # Cancelling a task cannot terminate a worker thread; wait until processing
    # finishes even across repeated cancellations before propagating CancelledError.
    cancelled_worker = threading.Event()
    extension = PurePath(filename).suffix.lower()
    if extension == ".pdf":
        chunks = await _run_sync(_prepare, filename, data, cancelled_worker, on_cancel=cancelled_worker.set)
    else:
        chunks = await _run_sync(_prepare, filename, data)
    return PreparedUpload(filename, CONTENT_TYPES[extension], len(data), chunks)
