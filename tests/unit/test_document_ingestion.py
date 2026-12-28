import asyncio
import threading
from io import BytesIO

import httpx
import pytest
from fastapi import FastAPI, HTTPException, Request
from pypdf import PdfWriter
from pypdf.generic import DictionaryObject, NameObject, StreamObject

from app.documents.ingestion import chunk_segments, prepare_upload


app = FastAPI()


def make_pdf(*texts: str, padding: int = 0) -> bytes:
    writer = PdfWriter()
    font = writer._add_object(DictionaryObject({
        NameObject("/Type"): NameObject("/Font"),
        NameObject("/Subtype"): NameObject("/Type1"),
        NameObject("/BaseFont"): NameObject("/Helvetica"),
    }))
    for content in texts:
        page = writer.add_blank_page(width=612, height=792)
        page[NameObject("/Resources")] = DictionaryObject({
            NameObject("/Font"): DictionaryObject({NameObject("/F1"): font})
        })
        if content:
            stream = StreamObject()
            stream._data = f"BT /F1 12 Tf 72 720 Td ({content}) Tj ET".encode("ascii")
            page[NameObject("/Contents")] = writer._add_object(stream)
    if padding:
        stream = StreamObject()
        stream._data = b"x" * padding
        writer._add_object(stream)
    output = BytesIO()
    writer.write(output)
    return output.getvalue()


@app.post("/upload")
async def upload(request: Request):
    result = await prepare_upload(request)
    return {"size": result.size_bytes, "chunks": None if result.chunks is None else
            [(c.chunk_index, c.content, c.page_number) for c in result.chunks]}


@pytest.mark.parametrize("name", ["note.txt", "note.md", "note.markdown"])
async def test_valid_text(name):
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as client:
        response = await client.post("/upload", files={"file": (name, b"hello", "application/octet-stream")})
    assert response.status_code == 200
    assert response.json() == {"size": 5, "chunks": [[0, "hello", None]]}


async def test_pdf_extraction_single_and_multi_page():
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as client:
        response = await client.post("/upload", files={"file": ("a.pdf", make_pdf("Hello PDF"), "text/plain")})
        multi = await client.post("/upload", files={"file": ("a.pdf", make_pdf("", "Page two", "Page three"))})
    assert response.status_code == 200
    assert response.json()["chunks"] == [[0, "Hello PDF", 1]]
    assert multi.status_code == 200
    assert multi.json()["chunks"] == [[0, "Page two", 2], [1, "Page three", 3]]


async def test_pdf_rejects_malformed_encrypted_and_textless():
    writer = PdfWriter()
    writer.add_blank_page(width=612, height=792)
    writer.encrypt("password")
    output = BytesIO()
    writer.write(output)
    cases = [(b"%PDF-1.4\n%%EOF", "invalid_document"),
             (output.getvalue(), "encrypted_document"),
             (make_pdf(""), "empty_document")]
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as client:
        for data, code in cases:
            response = await client.post("/upload", files={"file": ("a.pdf", data)})
            assert response.status_code == 422
            assert response.json() == {"detail": {"code": code}}


async def test_pdf_chunks_keep_original_pages_and_overlap():
    data = make_pdf("a" * 1800, "b" * 10)
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as client:
        response = await client.post("/upload", files={"file": ("a.pdf", data)})
    assert response.status_code == 200
    chunks = response.json()["chunks"]
    assert [(index, len(content), page) for index, content, page in chunks] == [
        (0, 1000, 1), (1, 1000, 1), (2, 10, 2)]
    assert chunks[0][1][-200:] == chunks[1][1][:200]


@pytest.mark.parametrize("name,data,status,code", [
    ("../a.txt", b"hi", 422, "invalid_filename"),
    ("a\\b.txt", b"hi", 422, "invalid_filename"),
    ("a.exe", b"hi", 415, "unsupported_file_format"),
    ("a.txt", b"\x00hi", 422, "invalid_document"),
    ("a.txt", b"\xff", 422, "invalid_document"),
    ("a.txt", b"  \n", 422, "empty_document"),
    ("a.pdf", b"not a pdf", 422, "invalid_document"),
    ("a.txt", b"", 422, "empty_document"),
    ("note.txt", b"%PDF-1.4\n1 0 obj\n%%EOF", 422, "invalid_document"),
    ("note.md", b"%PDF-1.7\n%%EOF", 422, "invalid_document"),
    ("note.markdown", b"\xef\xbb\xbf  %PDF-1.4\n%%EOF", 422, "invalid_document"),
])
async def test_invalid_file(name, data, status, code):
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as client:
        response = await client.post("/upload", files={"file": (name, data)})
    assert response.status_code == status
    assert response.json() == {"detail": {"code": code}}


@pytest.mark.parametrize("name,data,expected", [
    ("note.txt", b"Docs mention %PDF-1.4 inline", "Docs mention %PDF-1.4 inline"),
    ("note.md", "# Heading\nUTF-8 café notes mentioning %PDF-1.7".encode("utf-8"), "# Heading\nUTF-8 café notes mentioning %PDF-1.7"),
])
async def test_legitimate_utf8_mentioning_pdf_header_allowed(name, data, expected):
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as client:
        response = await client.post("/upload", files={"file": (name, data)})
    assert response.status_code == 200
    assert response.json() == {"size": len(data), "chunks": [[0, expected, None]]}


async def test_file_and_request_byte_limits():
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as client:
        file_limit = await client.post("/upload", files={"file": ("a.txt", b"x" * (5 * 1024 * 1024 + 1))})
        body = b"--b\r\nContent-Disposition: form-data; name=\"file\"; filename=\"a.txt\"\r\n\r\nx\r\n--b--\r\n" + b" " * (6 * 1024 * 1024)
        request_limit = await client.post("/upload", content=body, headers={"content-type": "multipart/form-data; boundary=b", "content-length": "1"})
    assert file_limit.status_code == 413
    assert request_limit.status_code == 413


async def test_extra_parts_and_incomplete_body():
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as client:
        extra_field = await client.post("/upload", files={"file": ("a.txt", b"ok")}, data={"x": "y"})
        extra_file = await client.post("/upload", files=[("file", ("a.txt", b"ok")), ("file", ("b.txt", b"ok"))])
        incomplete = await client.post("/upload", content=b"--b\r\nContent-Disposition: form-data; name=\"file\"; filename=\"a.txt\"\r\n\r\nabc", headers={"content-type": "multipart/form-data; boundary=b"})
    assert [x.status_code for x in (extra_field, extra_file, incomplete)] == [422, 422, 422]


async def test_missing_content_length():
    body = b'--b\r\nContent-Disposition: form-data; name="file"; filename="a.txt"\r\n\r\nhello\r\n--b--\r\n'
    async def receive():
        return {"type": "http.request", "body": body, "more_body": False}
    request = Request({"type": "http", "method": "POST", "path": "/upload", "headers": [(b"content-type", b"multipart/form-data; boundary=b")]}, receive)
    assert (await prepare_upload(request)).chunks[0].content == "hello"


async def test_raw_control_character_filename():
    body = b'--b\r\nContent-Disposition: form-data; name="file"; filename="a\x00.txt"\r\n\r\nhello\r\n--b--\r\n'
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as client:
        response = await client.post("/upload", content=body, headers={"content-type": "multipart/form-data; boundary=b"})
    assert response.status_code == 422


@pytest.mark.parametrize("boundary,status", [
    (b"a" * 70, 200), (b"a" * 71, 422), (None, 422), (b"", 422),
    (b"invalid@", 422), (b"trailing ", 422), (b"internal space", 200),
])
async def test_multipart_boundary(boundary, status):
    content_type = "multipart/form-data"
    if boundary is not None:
        content_type += '; boundary="' + boundary.decode("ascii") + '"'
    delimiter = b"--" + (boundary or b"unused")
    body = (delimiter + b'\r\nContent-Disposition: form-data; name="file"; filename="a.txt"'
            + b"\r\n\r\nhello\r\n" + delimiter + b"--\r\n")
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as client:
        response = await client.post("/upload", content=body, headers={"Content-Type": content_type})
    assert response.status_code == status
    if status == 422:
        assert response.json() == {"detail": {"code": "invalid_multipart"}}


DISPOSITION = (b"Content-Disposition", b'form-data; name="file"; filename="a.txt"')
EXACT_HEADER_VALUE = 16 * 1024 - sum(map(len, DISPOSITION)) - 1


@pytest.mark.parametrize("extra,exceeds", [
    ([(b"x", b"a" * EXACT_HEADER_VALUE)], False),
    ([(b"x", b"a" * (EXACT_HEADER_VALUE + 1))], True),
    ([(b"x" * (EXACT_HEADER_VALUE + 2), b"v")], True),
    ([(b"x", b"a" * 8192), (b"y", b"a" * 8192)], True),
    ([(b"x", b"v")] * 31, False),
    ([(b"x", b"v")] * 32, True),
])
async def test_multipart_header_limits_across_fragments(extra, exceeds):
    headers = b"".join(name + b": " + value + b"\r\n" for name, value in [DISPOSITION, *extra])
    body = b"--b\r\n" + headers + b"\r\nhello\r\n--b--\r\n"

    async def fragments():
        for start in range(0, len(body), 127):
            yield body[start:start + 127]

    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as client:
        response = await client.post("/upload", content=fragments(),
                                     headers={"Content-Type": "multipart/form-data; boundary=b"})
    assert response.status_code == (413 if exceeds else 200)
    if exceeds:
        assert response.json() == {"detail": {"code": "multipart_headers_too_large"}}


@pytest.mark.parametrize("overflow", [True, False])
async def test_header_rejection_closes_spool_from_previous_part(monkeypatch, overflow):
    from starlette import formparsers

    files = []
    spool = formparsers.SpooledTemporaryFile

    def track(*args, **kwargs):
        file = spool(*args, **kwargs)
        files.append(file)
        return file

    monkeypatch.setattr(formparsers, "SpooledTemporaryFile", track)
    first = (b"--b\r\n" + b": ".join(DISPOSITION) + b"\r\nX: " + b"a" * EXACT_HEADER_VALUE
             + b"\r\n\r\n" + b"x" * (2 * 1024 * 1024))
    second = b"\r\n--b\r\nX: " + b"a" * (16 * 1024 if overflow else 1) + b"\r\n\r\n--b--\r\n"

    async def fragments():
        yield first
        yield second

    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as client:
        response = await client.post("/upload", content=fragments(),
                                     headers={"Content-Type": "multipart/form-data; boundary=b"})
    expected = (413, "multipart_headers_too_large") if overflow else (422, "invalid_multipart")
    assert (response.status_code, response.json()["detail"]["code"]) == expected
    assert len(files) == 1 and files[0]._rolled and files[0].closed


@pytest.mark.parametrize("confirmed", [True, False])
def test_exceptional_spool_cleanup_attempts_every_resource(confirmed, caplog):
    from app.documents.ingestion import BoundedMultipartParser, SpoolCleanupUnconfirmed

    attempted = []

    class Resource:
        closed = False

        def close(self):
            attempted.append(self)
            if self is first:
                self.closed = confirmed
                raise OSError("private path")
            self.closed = True

    first, later = Resource(), Resource()
    parser = BoundedMultipartParser({}, None)
    parser._files_to_close_on_error.extend([first, later])
    if confirmed:
        parser.close_files()
    else:
        with pytest.raises(SpoolCleanupUnconfirmed) as error:
            parser.close_files()
        assert error.value.detail == {"code": "upload_cleanup_failed"}
        assert "Multipart spool closure unconfirmed" in caplog.text
    assert attempted == [first, later] and later.closed
    assert "private path" not in caplog.text


def test_chunk_boundaries_pages_and_limit():
    chunks = chunk_segments([(1, "a" * 1000 + "b" * 800), (2, "z" * 10)])
    assert [(c.chunk_index, len(c.content), c.page_number) for c in chunks] == [(0, 1000, 1), (1, 1000, 1), (2, 10, 2)]
    assert chunks[0].content[-200:] == chunks[1].content[:200]
    assert chunks == chunk_segments([(1, "a" * 1000 + "b" * 800), (2, "z" * 10)])


def test_extraction_and_chunk_limits():
    from fastapi import HTTPException
    from app.documents.ingestion import _prepare

    assert len(_prepare("a.txt", b"x" * 500_000)) == 625
    with pytest.raises(HTTPException) as extracted:
        _prepare("a.txt", b"x" * 500_001)
    assert extracted.value.status_code == 422
    with pytest.raises(HTTPException) as chunked:
        chunk_segments([(None, "x") for _ in range(1001)])
    assert chunked.value.status_code == 422


@pytest.mark.parametrize("case", ["success", "malformed", "oversized", "disconnect", "cancel", "timeout"])
async def test_actual_parser_cleanup(monkeypatch, case):
    from starlette import formparsers
    from app.documents import ingestion

    files = []
    original_file = formparsers.SpooledTemporaryFile
    real_timeout = asyncio.timeout
    started = asyncio.Event()
    loop_thread = threading.get_ident()
    rollover_threads = []
    disk_write_threads = []
    close_threads = []

    def tracked_file(*args, **kwargs):
        file = original_file(*args, **kwargs)
        files.append(file)
        write, rollover, close = file.write, file.rollover, file.close

        def tracked_write(data):
            assert len(data) <= ingestion.FEED_SIZE
            if file._rolled:
                disk_write_threads.append(threading.get_ident())
            return write(data)

        def tracked_rollover():
            rollover_threads.append(threading.get_ident())
            return rollover()

        def tracked_close():
            if not file.closed:
                close_threads.append(threading.get_ident())
            return close()

        file.write = tracked_write
        file.rollover = tracked_rollover
        file.close = tracked_close
        return file

    monkeypatch.setattr(formparsers, "SpooledTemporaryFile", tracked_file)
    if case == "timeout":
        monkeypatch.setattr(ingestion.asyncio, "timeout", lambda _: real_timeout(0.05))

    # Exceed Starlette's 1 MiB spool threshold so SpooledTemporaryFile rolls to disk.
    if case == "success":
        filename = "a.pdf"
        pdf = make_pdf("Padded PDF", padding=1024 * 1024 + 2 * ingestion.FEED_SIZE)
        first_chunk = pdf
        tail_chunk = b"\r\n--b--\r\n"
        payload_size = len(pdf)
    elif case == "oversized":
        filename = "a.txt"
        first_chunk = b"a" * (1024 * 1024 + 2 * ingestion.FEED_SIZE)
        tail_chunk = b"a" * (4 * 1024 * 1024) + b"\r\n--b--\r\n"
        payload_size = len(first_chunk) + 4 * 1024 * 1024
    else:
        filename = "a.txt"
        first_chunk = b"a" * (1024 * 1024 + 2 * ingestion.FEED_SIZE)
        tail_chunk = b""
        payload_size = len(first_chunk)
    head = (
        f'--b\r\nContent-Disposition: form-data; name="file"; filename="{filename}"\r\n\r\n'.encode("ascii")
        + first_chunk
    )
    sent = False

    async def receive():
        nonlocal sent
        if not sent:
            sent = True
            return {"type": "http.request", "body": head, "more_body": True}
        started.set()
        if case in {"success", "oversized"}:
            return {"type": "http.request", "body": tail_chunk, "more_body": False}
        if case == "malformed":
            return {"type": "http.request",
                    "body": b'\r\n--b\r\nContent-Disposition: form-data; name="extra"\r\n\r\n',
                    "more_body": False}
        if case == "disconnect":
            return {"type": "http.disconnect"}
        await asyncio.sleep(5)

    request = Request(
        {"type": "http", "method": "POST", "path": "/upload",
         "headers": [(b"content-type", b"multipart/form-data; boundary=b")]},
        receive,
    )
    if case == "success":
        result = await ingestion.prepare_upload(request)
        assert result.size_bytes == payload_size
    elif case == "cancel":
        task = asyncio.create_task(ingestion.prepare_upload(request))
        await asyncio.wait_for(started.wait(), timeout=5)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
    else:
        expected = {
            "malformed": (422, "invalid_multipart"),
            "oversized": (413, "file_too_large"),
            "disconnect": (422, "invalid_multipart"),
            "timeout": (504, "upload_timeout"),
        }[case]
        with pytest.raises(HTTPException) as exc:
            await ingestion.prepare_upload(request)
        assert exc.value.status_code == expected[0]
        assert exc.value.detail == {"code": expected[1]}

    assert files
    assert any(file._rolled for file in files)
    assert all(file.closed for file in files)
    assert rollover_threads and disk_write_threads and close_threads
    assert loop_thread not in rollover_threads + disk_write_threads + close_threads


async def test_repeated_cancellation_waits_for_active_spool_write_and_close(monkeypatch):
    from starlette import formparsers

    original = formparsers.SpooledTemporaryFile
    writing, release_write, closing, release_close = (threading.Event() for _ in range(4))
    files = []

    def tracked_file(*args, **kwargs):
        spool = original(*args, **kwargs)
        files.append(spool)
        write, close = spool.write, spool.close

        def blocked_write(data):
            if spool._rolled:
                writing.set()
                assert release_write.wait(5)
            return write(data)

        def blocked_close():
            if not spool.closed:
                closing.set()
                assert release_close.wait(5)
            return close()

        spool.write, spool.close = blocked_write, blocked_close
        return spool

    monkeypatch.setattr(formparsers, "SpooledTemporaryFile", tracked_file)
    body = (b'--b\r\nContent-Disposition: form-data; name="file"; filename="a.txt"\r\n\r\n'
            + b'x' * (2 * 1024 * 1024) + b'\r\n--b--\r\n')

    async def receive():
        return {"type": "http.request", "body": body, "more_body": False}

    request = Request({"type": "http", "method": "POST", "path": "/upload",
                       "headers": [(b"content-type", b"multipart/form-data; boundary=b")]}, receive)
    task = asyncio.create_task(prepare_upload(request))
    try:
        assert await asyncio.to_thread(writing.wait, 5)
        task.cancel()
        await asyncio.sleep(0)
        assert not task.done() and not closing.is_set()
        release_write.set()
        assert await asyncio.to_thread(closing.wait, 5)
        task.cancel()
        await asyncio.sleep(0)
        assert not task.done()
    finally:
        release_write.set()
        release_close.set()
    with pytest.raises(asyncio.CancelledError):
        await asyncio.wait_for(task, 5)
    assert len(files) == 1 and files[0]._rolled and files[0].closed


async def test_text_processing_waits_for_completion_across_repeated_cancellations(monkeypatch):
    from app.documents import ingestion

    entered = threading.Event()
    release = threading.Event()
    finished = threading.Event()

    def blocked_prepare(filename, data):
        entered.set()
        assert release.wait(timeout=5)
        finished.set()
        return []

    monkeypatch.setattr(ingestion, "_prepare", blocked_prepare)
    body = b'--b\r\nContent-Disposition: form-data; name="file"; filename="a.txt"\r\n\r\nhello\r\n--b--\r\n'

    async def receive():
        return {"type": "http.request", "body": body, "more_body": False}

    request = Request(
        {"type": "http", "method": "POST", "path": "/upload",
         "headers": [(b"content-type", b"multipart/form-data; boundary=b")]},
        receive,
    )
    task = asyncio.create_task(ingestion.prepare_upload(request))
    while not entered.is_set():
        await asyncio.sleep(0.005)

    # First and repeated cancellations must not abandon active background processing.
    task.cancel()
    await asyncio.sleep(0.02)
    assert not task.done()
    assert not finished.is_set()

    task.cancel()
    await asyncio.sleep(0.02)
    assert not task.done()
    assert not finished.is_set()

    release.set()
    with pytest.raises(asyncio.CancelledError):
        await asyncio.wait_for(task, timeout=5)
    assert finished.is_set()


async def test_cleanup_drain_is_bounded_and_observes_completion():
    import asyncio
    from app.documents.ingestion import cleanup_resource, drain_cleanup, resource_admission_blocked
    release = asyncio.Event()
    assert not await cleanup_resource(release.wait, "test pending", timeout=0.01, report_only=True)
    assert not await asyncio.wait_for(drain_cleanup(timeout=0.01), 1)
    release.set()
    await asyncio.sleep(0)
    await asyncio.sleep(0)
    assert resource_admission_blocked.is_set()


@pytest.mark.parametrize("reject", [False, True])
async def test_spool_failure_preserves_primary_and_retains_admission(monkeypatch, reject, caplog):
    from app.documents import ingestion
    def fail_close(self):
        raise OSError("PRIVATE_SPOOL")
    monkeypatch.setattr(ingestion.BoundedMultipartParser, "close_files", fail_close)
    name = "bad.exe" if reject else "good.txt"
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as client:
        response = await client.post("/upload", files={"file": (name, b"test")})
    assert response.status_code == (415 if reject else 503)
    assert response.json()["detail"]["code"] == ("unsupported_file_format" if reject else "upload_cleanup_failed")
    assert ingestion.resource_admission_blocked.is_set()
    assert "PRIVATE_SPOOL" not in caplog.text
