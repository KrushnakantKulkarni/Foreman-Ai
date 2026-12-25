import asyncio
import json
import os
import platform
import signal
import subprocess
import sys
import threading
import time
from pathlib import Path

import pytest
import httpx
from pypdf import PdfWriter
from io import BytesIO
from fastapi import Request

from app.documents import pdf_parser
from tests.unit.test_document_ingestion import app, make_pdf
from app.documents.ingestion import prepare_upload


def _worker_script(tmp_path, body):
    script = tmp_path / "synthetic_worker.py"
    script.write_text(
        "import json, os, sys, time\n"
        "sys.stdout.buffer.write(b'R'); sys.stdout.buffer.flush()\n"
        "if sys.stdin.buffer.read(1) == b'G':\n"
        + "\n".join("    " + line for line in body.splitlines()) + "\n",
        encoding="utf-8",
    )
    return script


def test_parent_validates_child_schema_and_output_bound(monkeypatch, tmp_path):
    spawn = subprocess.Popen
    temporary_directory = pdf_parser.tempfile.TemporaryDirectory
    processes = []

    def track(*args, **kwargs):
        process = spawn(*args, **kwargs)
        processes.append((process, Path(kwargs["cwd"])))
        return process

    monkeypatch.setattr(pdf_parser.subprocess, "Popen", track)
    monkeypatch.setattr(pdf_parser.tempfile, "TemporaryDirectory",
                        lambda **kwargs: temporary_directory(dir=tmp_path, **kwargs))
    for body, expected in (
        ("sys.stdout.write('{broken')", "parser_unavailable"),
        ("sys.stdout.write(json.dumps({'pages': [{'page': 2, 'text': 'bad'}]}))", "parser_unavailable"),
        ("sys.stdout.write(json.dumps({'pages': [{'page': 1, 'text': 'x' * 500001}]}))", "extraction_limit_exceeded"),
        ("sys.stdout.write('x' * 4194305)", "output_limit_exceeded"),
    ):
        monkeypatch.setattr(pdf_parser, "__file__", str(_worker_script(tmp_path, body)))
        with pytest.raises(pdf_parser.PdfParserError) as exc:
            pdf_parser.extract_pdf(b"%PDF-1.4\n%%EOF")
        assert exc.value.code == expected
        process, directory = processes[-1]
        assert process.poll() is not None
        assert process.stdin.closed and process.stdout.closed
        assert directory.parent == tmp_path and not directory.exists()
    assert not list(tmp_path.glob("foreman-pdf-*"))


def test_real_page_and_aggregate_character_limits():
    writer = PdfWriter()
    for _ in range(101):
        writer.add_blank_page(width=612, height=792)
    output = BytesIO()
    writer.write(output)
    with pytest.raises(pdf_parser.PdfParserError) as pages:
        pdf_parser.extract_pdf(output.getvalue())
    assert pages.value.code == "page_limit_exceeded"

    with pytest.raises(pdf_parser.PdfParserError) as characters:
        pdf_parser.extract_pdf(make_pdf("x" * 250000, " " * 250001))
    assert characters.value.code == "extraction_limit_exceeded"


async def test_repeated_upload_cancellation_reaps_worker(monkeypatch, tmp_path):
    marker = tmp_path / "started"
    script = _worker_script(tmp_path, f"open({str(marker)!r}, 'w').close()\ntime.sleep(10)")
    monkeypatch.setattr(pdf_parser, "__file__", str(script))
    processes = []
    original = pdf_parser.subprocess.Popen
    cleanup_entered = threading.Event()
    release_cleanup = threading.Event()
    temporary_directory = pdf_parser.tempfile.TemporaryDirectory
    monkeypatch.setattr(pdf_parser.tempfile, "TemporaryDirectory",
                        lambda **kwargs: temporary_directory(dir=tmp_path, **kwargs))

    def tracked(*args, **kwargs):
        process = original(*args, **kwargs)
        processes.append(process)
        real_wait = process.wait

        def wait_during_cleanup(*wait_args, **wait_kwargs):
            cleanup_entered.set()
            assert release_cleanup.wait(timeout=5)
            return real_wait(*wait_args, **wait_kwargs)

        process.wait = wait_during_cleanup
        return process

    monkeypatch.setattr(pdf_parser.subprocess, "Popen", tracked)
    body = (b'--b\r\nContent-Disposition: form-data; name="file"; filename="a.pdf"\r\n\r\n'
            b'%PDF-1.4\n%%EOF\r\n--b--\r\n')

    async def receive():
        return {"type": "http.request", "body": body, "more_body": False}

    request = Request({"type": "http", "method": "POST", "path": "/upload",
                       "headers": [(b"content-type", b"multipart/form-data; boundary=b")]}, receive)
    task = asyncio.create_task(prepare_upload(request))
    try:
        async with asyncio.timeout(5):
            while not marker.exists():
                await asyncio.sleep(0.01)
        task.cancel()
        assert await asyncio.wait_for(asyncio.to_thread(cleanup_entered.wait, 5), timeout=6)
        assert not task.done()
        task.cancel()
        await asyncio.sleep(0)
        assert not task.done()
    finally:
        task.cancel()
        release_cleanup.set()
    with pytest.raises(asyncio.CancelledError):
        await asyncio.wait_for(task, timeout=5)
    assert len(processes) == 1
    assert processes[0].poll() is not None
    assert processes[0].stdout.closed
    assert processes[0].stdin.closed
    assert not list(tmp_path.glob("foreman-pdf-*"))


def test_child_receives_no_application_credentials(monkeypatch, tmp_path):
    monkeypatch.setenv("DATABASE_URL", "secret-test-value")
    monkeypatch.setenv("OPENAI_API_KEY", "secret-test-value")
    script = _worker_script(tmp_path,
        "sys.stdout.write(json.dumps({'pages': [{'page': 1, 'text': str('DATABASE_URL' in os.environ or 'OPENAI_API_KEY' in os.environ)}]}))")
    monkeypatch.setattr(pdf_parser, "__file__", str(script))
    assert pdf_parser.extract_pdf(b"%PDF-1.4\n%%EOF") == [(1, "False")]


def test_timeout_terminates_reaps_and_cleans(monkeypatch, tmp_path):
    script = _worker_script(tmp_path, "time.sleep(10)")
    monkeypatch.setattr(pdf_parser, "__file__", str(script))
    monkeypatch.setattr(pdf_parser, "WALL_SECONDS", 0.25)
    temporary_directory = pdf_parser.tempfile.TemporaryDirectory
    monkeypatch.setattr(pdf_parser.tempfile, "TemporaryDirectory",
                        lambda **kwargs: temporary_directory(dir=tmp_path, **kwargs))
    start = time.monotonic()
    with pytest.raises(pdf_parser.PdfParserError) as exc:
        pdf_parser.extract_pdf(b"%PDF-1.4\n%%EOF")
    assert exc.value.code == "parser_timeout"
    assert time.monotonic() - start < 3
    assert not list(tmp_path.glob("foreman-pdf-*"))


def test_cancellation_terminates_and_reaps(monkeypatch, tmp_path):
    script = _worker_script(tmp_path, "time.sleep(10)")
    monkeypatch.setattr(pdf_parser, "__file__", str(script))
    cancelled = threading.Event()
    outcome = []

    def run():
        try:
            pdf_parser.extract_pdf(b"%PDF-1.4\n%%EOF", cancelled)
        except pdf_parser.PdfParserError as exc:
            outcome.append(exc.code)

    thread = threading.Thread(target=run)
    thread.start()
    time.sleep(0.2)
    cancelled.set()
    thread.join(timeout=3)
    assert not thread.is_alive()
    assert outcome == ["parser_cancelled"]


async def test_parser_timeout_and_failure_have_sanitized_http_errors(monkeypatch, tmp_path):
    monkeypatch.setattr(pdf_parser, "WALL_SECONDS", 0.25)
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as client:
        monkeypatch.setattr(pdf_parser, "__file__", str(_worker_script(tmp_path, "time.sleep(10)")))
        timed_out = await client.post("/upload", files={"file": ("a.pdf", b"%PDF-1.4\n%%EOF")})
        monkeypatch.setattr(pdf_parser, "WALL_SECONDS", 2)
        monkeypatch.setattr(pdf_parser, "__file__", str(_worker_script(tmp_path, "pass")))
        failed = await client.post("/upload", files={"file": ("a.pdf", b"%PDF-1.4\n%%EOF")})
        invalid = await client.post("/upload", files={"file": ("a.pdf", b"not a pdf")})
    assert timed_out.status_code == 504
    assert timed_out.json() == {"detail": {"code": "parser_timeout"}}
    assert failed.status_code == 503
    assert failed.json() == {"detail": {"code": "parser_unavailable"}}
    assert invalid.status_code == 422
    assert invalid.json() == {"detail": {"code": "invalid_document"}}


@pytest.mark.parametrize("content,valid", [
    ("nul\x00bad", False), ("bell\x07bad", False), ("bad\ud800", False),
    ("हैलो café\tline\n次", True),
])
async def test_extracted_text_validation(monkeypatch, tmp_path, content, valid):
    body = f"sys.stdout.write(json.dumps({{'pages': [{{'page': 1, 'text': {content!r}}}]}}))"
    monkeypatch.setattr(pdf_parser, "__file__", str(_worker_script(tmp_path, body)))
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as client:
        response = await client.post("/upload", files={"file": ("a.pdf", b"%PDF-1.4\n%%EOF")})
    if valid:
        assert response.status_code == 200
        assert response.json()["chunks"] == [[0, content, 1]]
    else:
        assert response.status_code == 422
        assert response.json() == {"detail": {"code": "invalid_document"}}


@pytest.mark.skipif(sys.platform != "win32", reason="Windows Job Object runtime test")
@pytest.mark.parametrize("mode", ["assignment", "memory", "cpu", "descendant"])
def test_actual_windows_job_enforcement(monkeypatch, mode):
    import ctypes
    from ctypes import wintypes

    code = {
        "assignment": "input()",
        "memory": "input(); x = bytearray(128 * 1024 * 1024); print(len(x))",
        "cpu": "input();\nwhile True: pass",
        "descendant": "input(); import subprocess,sys; subprocess.Popen([sys.executable,'-c','pass']); print('escaped')",
    }[mode]
    process = subprocess.Popen(
        [getattr(sys, "_base_executable", sys.executable), "-I", "-S", "-c", code], stdin=subprocess.PIPE,
        stdout=subprocess.PIPE, stderr=subprocess.PIPE, shell=False,
        close_fds=True, env={"SystemRoot": os.environ["SystemRoot"]},
        creationflags=subprocess.CREATE_NO_WINDOW,
    )
    if mode == "memory":
        monkeypatch.setattr(pdf_parser, "MEMORY_LIMIT", 64 * 1024 * 1024)
    if mode == "cpu":
        monkeypatch.setattr(pdf_parser, "CPU_SECONDS", 1)
    job = None
    try:
        job = pdf_parser._windows_job(process)
        kernel = ctypes.WinDLL("kernel32", use_last_error=True)
        kernel.IsProcessInJob.argtypes = [wintypes.HANDLE, wintypes.HANDLE,
                                          ctypes.POINTER(wintypes.BOOL)]
        kernel.IsProcessInJob.restype = wintypes.BOOL
        assigned = wintypes.BOOL()
        assert kernel.IsProcessInJob(process._handle, job, ctypes.byref(assigned))
        assert assigned.value
        try:
            output, error = process.communicate(b"G\n", timeout=15 if mode == "cpu" else 6)
        except subprocess.TimeoutExpired:
            pdf_parser._terminate_job(job)
            process.kill()
            process.communicate(timeout=2)
            pytest.fail("Windows Job Object did not stop the workload")
        if mode == "assignment":
            assert process.returncode == 0
            assert not error
        else:
            assert process.returncode != 0
            assert b"escaped" not in output
            if mode == "memory":
                assert b"MemoryError" in error
            if mode == "cpu":
                assert process.returncode == 0xC0000044
    finally:
        if process.poll() is None:
            process.kill()
        process.wait(timeout=2)
        process.stdout.close()
        process.stderr.close()
        if job is not None:
            pdf_parser._close_job(job)


@pytest.mark.skipif(sys.platform != "win32", reason="Windows Job Object runtime test")
def test_assignment_failure_never_releases_worker(monkeypatch, tmp_path):
    marker = tmp_path / "parsed"
    script = _worker_script(tmp_path, f"open({str(marker)!r}, 'w').close()")
    monkeypatch.setattr(pdf_parser, "__file__", str(script))
    monkeypatch.setattr(pdf_parser, "_windows_job", lambda process: (_ for _ in ()).throw(OSError("denied")))
    with pytest.raises(pdf_parser.PdfParserError) as exc:
        pdf_parser.extract_pdf(b"%PDF-1.4\n%%EOF")
    assert exc.value.code == "parser_unavailable"
    assert not marker.exists()


@pytest.mark.skipif(sys.platform != "win32", reason="Windows Job Object runtime test")
def test_job_close_failure_reports_cleanup_after_reaping(monkeypatch, tmp_path):
    temporary_directory = pdf_parser.tempfile.TemporaryDirectory
    monkeypatch.setattr(pdf_parser.tempfile, "TemporaryDirectory",
                        lambda **kwargs: temporary_directory(dir=tmp_path, **kwargs))
    processes = []
    original_spawn = pdf_parser.subprocess.Popen

    def tracked(*args, **kwargs):
        process = original_spawn(*args, **kwargs)
        processes.append(process)
        return process

    monkeypatch.setattr(pdf_parser.subprocess, "Popen", tracked)
    original_close = pdf_parser._close_job

    def failed_close(job):
        original_close(job)
        raise OSError("synthetic close failure")

    monkeypatch.setattr(pdf_parser, "_close_job", failed_close)
    with pytest.raises(pdf_parser.PdfParserError) as exc:
        pdf_parser.extract_pdf(make_pdf("Clean me"))
    assert exc.value.code == "parser_cleanup_failed"
    assert len(processes) == 1 and processes[0].poll() is not None
    assert processes[0].stdin.closed and processes[0].stdout.closed
    assert not list(tmp_path.glob("foreman-pdf-*"))


@pytest.mark.skipif(sys.platform != "win32", reason="Windows Job Object handshake test")
@pytest.mark.parametrize("reason", ["cancel", "deadline"])
def test_handshake_stays_closed_after_cancel_or_deadline(monkeypatch, tmp_path, reason):
    marker = tmp_path / "parsed"
    script = _worker_script(tmp_path, f"open({str(marker)!r}, 'w').close()")
    monkeypatch.setattr(pdf_parser, "__file__", str(script))
    cancelled = threading.Event()
    assigned = threading.Event()
    original_job = pdf_parser._windows_job

    def assigned_then_stopped(process):
        job = original_job(process)
        assigned.set()
        if reason == "cancel":
            cancelled.set()
        else:
            time.sleep(1.1)
        return job

    monkeypatch.setattr(pdf_parser, "_windows_job", assigned_then_stopped)
    if reason == "deadline":
        monkeypatch.setattr(pdf_parser, "WALL_SECONDS", 1)
    with pytest.raises(pdf_parser.PdfParserError) as exc:
        pdf_parser.extract_pdf(b"%PDF-1.4\n%%EOF", cancelled)
    assert exc.value.code == ("parser_cancelled" if reason == "cancel" else "parser_timeout")
    assert assigned.is_set()
    assert not marker.exists()


linux_supported = sys.platform == "linux" and platform.machine().lower() in {"x86_64", "aarch64"}


def _linux_probe(tmp_path, action):
    source = Path(pdf_parser.__file__).resolve()
    script = tmp_path / "linux_probe.py"
    script.write_text(
        "import importlib.util, sys\n"
        f"spec = importlib.util.spec_from_file_location('parser_under_test', {str(source)!r})\n"
        "m = importlib.util.module_from_spec(spec); spec.loader.exec_module(m)\n"
        + action + "\n", encoding="utf-8",
    )
    process = subprocess.Popen(
        [getattr(sys, "_base_executable", sys.executable), "-I", "-S", str(script)],
        stdout=subprocess.PIPE, stderr=subprocess.PIPE, env={"LANG": "C.UTF-8"},
        shell=False, close_fds=True, start_new_session=True,
    )
    try:
        output, error = process.communicate(timeout=6)
    except subprocess.TimeoutExpired:
        os.killpg(process.pid, signal.SIGKILL)
        process.communicate(timeout=2)
        pytest.fail("Linux containment probe exceeded its deadline")
    return process.returncode, output, error


@pytest.mark.skipif(not linux_supported, reason="Linux x86_64/aarch64 runtime test")
def test_linux_memory_limit_is_enforced(tmp_path):
    code, output, _ = _linux_probe(tmp_path,
        "m.MEMORY_LIMIT = 64 * 1024 * 1024; m._linux_limits()\n"
        "try: bytearray(128 * 1024 * 1024); print('ESCAPED')\n"
        "except MemoryError: print('LIMITED')")
    assert code == 0 and output.strip() == b"LIMITED"


@pytest.mark.skipif(not linux_supported, reason="Linux x86_64/aarch64 runtime test")
def test_linux_cpu_limit_is_enforced(tmp_path):
    code, output, _ = _linux_probe(tmp_path,
        "m.CPU_SECONDS = 1; m._linux_limits()\nwhile True: pass")
    assert code in {-signal.SIGKILL, -signal.SIGXCPU}
    assert not output


@pytest.mark.skipif(not linux_supported, reason="Linux x86_64/aarch64 runtime test")
def test_linux_process_creation_is_blocked(tmp_path):
    code, output, _ = _linux_probe(tmp_path,
        "import errno, subprocess\n"
        "m._linux_limits()\n"
        "try: subprocess.Popen([sys.executable, '-c', 'pass']); print('ESCAPED')\n"
        "except OSError as exc: print('BLOCKED' if exc.errno == errno.EPERM else 'OTHER')")
    assert code == 0 and output.strip() == b"BLOCKED"


@pytest.mark.skipif(not linux_supported, reason="Linux x86_64/aarch64 runtime test")
def test_linux_limit_setup_fails_before_worker_handshake(tmp_path):
    code, output, _ = _linux_probe(tmp_path,
        "m.platform.machine = lambda: 'unsupported'; m._worker(); print('NO_READY')")
    assert code == 0 and output.strip() == b"NO_READY"


@pytest.mark.skipif(not linux_supported, reason="Linux x86_64/aarch64 runtime test")
def test_linux_real_pdf_and_timeout_cleanup(monkeypatch, tmp_path):
    assert pdf_parser.extract_pdf(make_pdf("Linux PDF")) == [(1, "Linux PDF")]
    source = Path(pdf_parser.__file__).resolve()
    script = tmp_path / "limited_worker.py"
    script.write_text(
        "import importlib.util, sys, time\n"
        f"spec = importlib.util.spec_from_file_location('parser_under_test', {str(source)!r})\n"
        "m = importlib.util.module_from_spec(spec); spec.loader.exec_module(m)\n"
        "m._linux_limits()\n"
        "sys.stdout.buffer.write(b'R'); sys.stdout.buffer.flush()\n"
        "if sys.stdin.buffer.read(1) == b'G': time.sleep(10)\n",
        encoding="utf-8",
    )
    monkeypatch.setattr(pdf_parser, "__file__", str(script))
    monkeypatch.setattr(pdf_parser, "WALL_SECONDS", 0.25)
    temporary_directory = pdf_parser.tempfile.TemporaryDirectory
    monkeypatch.setattr(pdf_parser.tempfile, "TemporaryDirectory",
                        lambda **kwargs: temporary_directory(dir=tmp_path, **kwargs))
    processes = []
    original = pdf_parser.subprocess.Popen

    def tracked(*args, **kwargs):
        process = original(*args, **kwargs)
        processes.append(process)
        return process

    monkeypatch.setattr(pdf_parser.subprocess, "Popen", tracked)
    with pytest.raises(pdf_parser.PdfParserError) as exc:
        pdf_parser.extract_pdf(b"%PDF-1.4\n%%EOF")
    assert exc.value.code == "parser_timeout"
    assert len(processes) == 1 and processes[0].poll() is not None
    assert processes[0].stdout.closed and processes[0].stdin.closed
    assert not list(tmp_path.glob("foreman-pdf-*"))
