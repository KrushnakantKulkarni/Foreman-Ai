"""Short-lived, resource-limited PDF text extraction."""

import ctypes
import json
import logging
import os
import platform
import shutil
import subprocess
import sys
import sysconfig
import tempfile
import threading
import time
from pathlib import Path

MEMORY_LIMIT = 256 * 1024 * 1024
CPU_SECONDS = 20
WALL_SECONDS = 30
OUTPUT_LIMIT = 4 * 1024 * 1024
CHAR_LIMIT = 500_000
PAGE_LIMIT = 100
FILE_LIMIT = 5 * 1024 * 1024
ERRORS = {"invalid_document", "empty_document", "encrypted_document",
          "page_limit_exceeded", "extraction_limit_exceeded", "output_limit_exceeded"}


class PdfParserError(Exception):
    def __init__(self, code: str):
        self.code = code
        super().__init__(code)


def _linux_limits() -> None:
    import errno
    import resource

    resource.setrlimit(resource.RLIMIT_AS, (MEMORY_LIMIT, MEMORY_LIMIT))
    resource.setrlimit(resource.RLIMIT_CPU, (CPU_SECONDS, CPU_SECONDS))
    # Deny process creation, including clone3, before loading parser code.
    machine = platform.machine().lower()
    architectures = {
        "x86_64": (0xC000003E, (56, 57, 58, 59, 322, 435)),
        "aarch64": (0xC00000B7, (220, 221, 281, 435)),
    }
    if machine not in architectures:
        raise OSError("unsupported architecture")
    arch, blocked = architectures[machine]

    class Filter(ctypes.Structure):
        _fields_ = [("code", ctypes.c_ushort), ("jt", ctypes.c_ubyte),
                    ("jf", ctypes.c_ubyte), ("k", ctypes.c_uint32)]

    class Program(ctypes.Structure):
        _fields_ = [("len", ctypes.c_ushort), ("filter", ctypes.POINTER(Filter))]

    instructions = [(0x20, 0, 0, 4), (0x15, 1, 0, arch), (0x06, 0, 0, 0x80000000),
                    (0x20, 0, 0, 0), (0x54, 0, 0, 0x3FFFFFFF)]
    for syscall in blocked:
        instructions.extend(((0x15, 0, 1, syscall), (0x06, 0, 0, 0x00050000 | errno.EPERM)))
    instructions.append((0x06, 0, 0, 0x7FFF0000))
    filters = (Filter * len(instructions))(*(Filter(*row) for row in instructions))
    program = Program(len(filters), filters)
    libc = ctypes.CDLL(None, use_errno=True)
    libc.prctl.argtypes = [ctypes.c_int, ctypes.c_ulong, ctypes.c_ulong,
                           ctypes.c_ulong, ctypes.c_ulong]
    libc.prctl.restype = ctypes.c_int
    if libc.prctl(38, 1, 0, 0, 0) != 0 or libc.prctl(
            22, 2, ctypes.cast(ctypes.pointer(program), ctypes.c_void_p).value, 0, 0) != 0:
        raise OSError("seccomp setup failed")


def _windows_job(process: subprocess.Popen) -> int:
    from ctypes import wintypes

    class BasicLimits(ctypes.Structure):
        _fields_ = [("PerProcessUserTimeLimit", ctypes.c_int64),
                    ("PerJobUserTimeLimit", ctypes.c_int64),
                    ("LimitFlags", wintypes.DWORD),
                    ("MinimumWorkingSetSize", ctypes.c_size_t),
                    ("MaximumWorkingSetSize", ctypes.c_size_t),
                    ("ActiveProcessLimit", wintypes.DWORD),
                    ("Affinity", ctypes.c_size_t),
                    ("PriorityClass", wintypes.DWORD),
                    ("SchedulingClass", wintypes.DWORD)]

    class IoCounters(ctypes.Structure):
        _fields_ = [(name, ctypes.c_uint64) for name in (
            "ReadOperationCount", "WriteOperationCount", "OtherOperationCount",
            "ReadTransferCount", "WriteTransferCount", "OtherTransferCount")]

    class ExtendedLimits(ctypes.Structure):
        _fields_ = [("BasicLimitInformation", BasicLimits), ("IoInfo", IoCounters),
                    ("ProcessMemoryLimit", ctypes.c_size_t),
                    ("JobMemoryLimit", ctypes.c_size_t),
                    ("PeakProcessMemoryUsed", ctypes.c_size_t),
                    ("PeakJobMemoryUsed", ctypes.c_size_t)]

    kernel = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel.CreateJobObjectW.argtypes = [ctypes.c_void_p, wintypes.LPCWSTR]
    kernel.CreateJobObjectW.restype = wintypes.HANDLE
    kernel.SetInformationJobObject.argtypes = [wintypes.HANDLE, ctypes.c_int,
                                                ctypes.c_void_p, wintypes.DWORD]
    kernel.SetInformationJobObject.restype = wintypes.BOOL
    kernel.AssignProcessToJobObject.argtypes = [wintypes.HANDLE, wintypes.HANDLE]
    kernel.AssignProcessToJobObject.restype = wintypes.BOOL
    kernel.CloseHandle.argtypes = [wintypes.HANDLE]
    kernel.CloseHandle.restype = wintypes.BOOL

    job = kernel.CreateJobObjectW(None, None)
    if not job:
        raise OSError("job creation failed")
    try:
        limits = ExtendedLimits()
        limits.BasicLimitInformation.PerProcessUserTimeLimit = CPU_SECONDS * 10_000_000
        limits.BasicLimitInformation.ActiveProcessLimit = 1
        limits.BasicLimitInformation.LimitFlags = 0x2 | 0x8 | 0x100 | 0x2000
        limits.ProcessMemoryLimit = MEMORY_LIMIT
        if not kernel.SetInformationJobObject(job, 9, ctypes.byref(limits), ctypes.sizeof(limits)):
            raise OSError("job limits failed")
        if not kernel.AssignProcessToJobObject(job, process._handle):
            raise OSError("job assignment failed")
        return job
    except BaseException:
        kernel.CloseHandle(job)
        raise


def _close_job(job: int) -> None:
    kernel = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel.CloseHandle.argtypes = [ctypes.c_void_p]
    kernel.CloseHandle.restype = ctypes.c_int
    if not kernel.CloseHandle(job):
        raise OSError("job close failed")


def _terminate_job(job: int) -> None:
    kernel = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel.TerminateJobObject.argtypes = [ctypes.c_void_p, ctypes.c_uint]
    kernel.TerminateJobObject.restype = ctypes.c_int
    if not kernel.TerminateJobObject(job, 1):
        raise OSError("job termination failed")


def extract_pdf(data: bytes, cancelled: threading.Event | None = None) -> list[tuple[int, str]]:
    """Supervise one worker until it exits and all IPC is closed."""
    started = time.monotonic()
    cancelled = cancelled or threading.Event()
    if len(data) > FILE_LIMIT:
        raise PdfParserError("invalid_document")
    # uv virtual environments can use a launcher that spawns an unmanaged interpreter.
    try:
        python = Path(getattr(sys, "_base_executable", sys.executable)).resolve(strict=True)
        script = Path(__file__).resolve(strict=True)
        site = Path(sysconfig.get_path("purelib")).resolve(strict=True)
    except OSError:
        raise PdfParserError("parser_unavailable") from None
    if not site.is_relative_to(Path(sys.prefix).resolve()):
        raise PdfParserError("parser_unavailable")
    try:
        directory = tempfile.mkdtemp(prefix="foreman-pdf-")
    except OSError:
        raise PdfParserError("parser_unavailable") from None
    storage_safe = True
    try:
        source = Path(directory) / "input.pdf"
        try:
            source.write_bytes(data)
        except OSError:
            raise PdfParserError("parser_unavailable") from None
        environment = {"SystemRoot": os.environ.get("SystemRoot", "C:\\Windows")} if os.name == "nt" else {"LANG": "C.UTF-8"}
        process = None
        job = None
        reader = None
        ready = threading.Event()
        finished = threading.Event()
        overflow = threading.Event()
        reader_failed = threading.Event()
        output = bytearray()

        try:
            process = subprocess.Popen(
                [str(python), "-I", "-S", str(script), str(source), str(site)],
                stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
                shell=False, close_fds=True, cwd=directory, env=environment,
                creationflags=subprocess.CREATE_NO_WINDOW if os.name == "nt" else 0,
            )

            def read_output():
                try:
                    # A buffered pipe cannot be closed safely by a competing reader thread.
                    with process.stdout as pipe:
                        if pipe.read(1) != b"R":
                            return
                        ready.set()
                        while True:
                            block = pipe.read(min(65536, OUTPUT_LIMIT - len(output) + 1))
                            if not block:
                                break
                            if len(output) + len(block) > OUTPUT_LIMIT:
                                overflow.set()
                                break
                            output.extend(block)
                except OSError:
                    reader_failed.set()
                finally:
                    finished.set()

            reader = threading.Thread(target=read_output, daemon=True)
            reader.start()
            while not ready.is_set():
                if cancelled.is_set():
                    raise PdfParserError("parser_cancelled")
                if time.monotonic() - started >= WALL_SECONDS:
                    raise PdfParserError("parser_timeout")
                if finished.is_set():
                    raise PdfParserError("parser_unavailable")
                ready.wait(0.02)
            if os.name == "nt":
                job = _windows_job(process)
            if cancelled.is_set():
                raise PdfParserError("parser_cancelled")
            if time.monotonic() - started >= WALL_SECONDS:
                raise PdfParserError("parser_timeout")
            process.stdin.write(b"G")
            process.stdin.close()
            while process.poll() is None:
                if cancelled.is_set():
                    raise PdfParserError("parser_cancelled")
                if time.monotonic() - started >= WALL_SECONDS:
                    raise PdfParserError("parser_timeout")
                if overflow.is_set():
                    raise PdfParserError("output_limit_exceeded")
                time.sleep(0.02)
            if cancelled.is_set():
                raise PdfParserError("parser_cancelled")
            if time.monotonic() - started >= WALL_SECONDS:
                raise PdfParserError("parser_timeout")
            while not finished.is_set():
                if cancelled.is_set():
                    raise PdfParserError("parser_cancelled")
                if time.monotonic() - started >= WALL_SECONDS:
                    raise PdfParserError("parser_timeout")
                finished.wait(0.02)
            if cancelled.is_set():
                raise PdfParserError("parser_cancelled")
            if time.monotonic() - started >= WALL_SECONDS:
                raise PdfParserError("parser_timeout")
            if overflow.is_set():
                raise PdfParserError("output_limit_exceeded")
            if reader_failed.is_set() or process.returncode != 0:
                raise PdfParserError("parser_unavailable")
            try:
                result = json.loads(output)
            except (ValueError, UnicodeError):
                raise PdfParserError("parser_unavailable") from None
            if type(result) is not dict:
                raise ValueError
            if set(result) == {"error"} and result["error"] in ERRORS:
                raise PdfParserError(result["error"])
            if set(result) != {"pages"} or type(result["pages"]) is not list:
                raise ValueError
            pages = result["pages"]
            if not 0 < len(pages) <= PAGE_LIMIT or any(
                type(page) is not dict or set(page) != {"page", "text"}
                or type(page["page"]) is not int or page["page"] != index
                or type(page["text"]) is not str
                for index, page in enumerate(pages, 1)
            ):
                raise ValueError
            if sum(len(page["text"]) for page in pages) > CHAR_LIMIT:
                raise PdfParserError("extraction_limit_exceeded")
            if not any(page["text"].strip() for page in pages):
                raise PdfParserError("empty_document")
            return [(page["page"], page["text"]) for page in pages]
        except PdfParserError:
            raise
        except (OSError, ValueError, TypeError, UnicodeError):
            raise PdfParserError("parser_unavailable") from None
        finally:
            primary = sys.exception()
            cleanup_failed = False
            if process is not None:
                # On errors, end the Job before waiting on a possibly blocked pipe reader.
                if process.poll() is None and job is not None:
                    try:
                        _terminate_job(job)
                    except OSError:
                        cleanup_failed = True
                    try:
                        _close_job(job)
                    except OSError:
                        cleanup_failed = True
                    finally:
                        job = None
                if process.poll() is None:
                    try:
                        process.kill()
                    except OSError:
                        cleanup_failed = True
                try:
                    process.wait(timeout=2)
                except (subprocess.TimeoutExpired, OSError):
                    try:
                        process.kill()
                    except OSError:
                        cleanup_failed = True
                    try:
                        process.wait(timeout=2)
                    except (subprocess.TimeoutExpired, OSError):
                        logging.getLogger(__name__).critical("PDF worker termination unconfirmed")
                        cleanup_failed = True
                        storage_safe = False
                if process.stdin and not process.stdin.closed:
                    try:
                        process.stdin.close()
                    except OSError:
                        cleanup_failed = True
                if reader is not None and reader.ident is not None:
                    reader.join(timeout=2)
                    if reader.is_alive() or not process.stdout.closed:
                        logging.getLogger(__name__).critical("PDF worker IPC cleanup unconfirmed")
                        cleanup_failed = True
                        storage_safe = False
                elif process.stdout:
                    try:
                        process.stdout.close()
                    except OSError:
                        cleanup_failed = True
            if job is not None:
                try:
                    _close_job(job)
                except OSError:
                    cleanup_failed = True
            if cleanup_failed:
                from app.documents.ingestion import retain_resource_admission
                retain_resource_admission("PDF worker cleanup", primary)
                if primary is None:
                    raise PdfParserError("parser_cleanup_failed")
    finally:
        if storage_safe:
            primary = sys.exception()
            try:
                shutil.rmtree(directory)
            except OSError:
                logging.getLogger(__name__).critical("PDF temporary storage removal unconfirmed")
                from app.documents.ingestion import retain_resource_admission
                retain_resource_admission("PDF temporary storage", primary)
                if primary is None:
                    raise PdfParserError("parser_cleanup_failed") from None


def _write_result(result: dict) -> None:
    encoder = json.JSONEncoder(ensure_ascii=True, separators=(",", ":"))
    size = 0
    for part in encoder.iterencode(result):
        encoded = part.encode("ascii")
        size += len(encoded)
        if size > OUTPUT_LIMIT:
            raise PdfParserError("output_limit_exceeded")
        sys.stdout.buffer.write(encoded)
    sys.stdout.buffer.flush()


def _worker() -> None:
    try:
        if sys.platform == "linux":
            _linux_limits()
        elif sys.platform != "win32":
            return
    except BaseException:
        return
    sys.stdout.buffer.write(b"R")
    sys.stdout.buffer.flush()
    if sys.stdin.buffer.read(1) != b"G":
        return
    try:
        sys.dont_write_bytecode = True
        sys.path.insert(0, sys.argv[2])
        from pypdf import PdfReader

        source = Path(sys.argv[1]).read_bytes()
        if len(source) > FILE_LIMIT or not source.startswith(b"%PDF-"):
            raise PdfParserError("invalid_document")
        import io
        reader = PdfReader(io.BytesIO(source), strict=True)
        if reader.is_encrypted:
            raise PdfParserError("encrypted_document")
        count = len(reader.pages)
        if count == 0:
            raise PdfParserError("empty_document")
        if count > PAGE_LIMIT:
            raise PdfParserError("page_limit_exceeded")
        total = 0
        pages = []
        for number, page in enumerate(reader.pages, 1):
            content = page.extract_text() or ""
            total += len(content)
            if total > CHAR_LIMIT:
                raise PdfParserError("extraction_limit_exceeded")
            pages.append({"page": number, "text": content})
        if not any(page["text"].strip() for page in pages):
            raise PdfParserError("empty_document")
        _write_result({"pages": pages})
    except PdfParserError as exc:
        if exc.code != "output_limit_exceeded":
            _write_result({"error": exc.code})
    except BaseException:
        _write_result({"error": "invalid_document"})


if __name__ == "__main__":
    _worker()
