"""Reading the world EBD .gz faster than DuckDB does by itself.

DuckDB unpacks a .gz with its own, slower code and parses every column. Here
isal unpacks it in one thread, a few others drop the columns the pipeline
doesn't use, and DuckDB reads what is left from named pipes. Nothing is written
to disk.

DuckDB can't tell a reader that gave up from the end of the file, so an error
here is raised when the `with` block ends. What was made from the rows must not
be treated as finished before then.
"""

import contextlib
import fcntl
import logging
import os
import queue
import tempfile
import threading
import time
from collections.abc import Callable, Iterator
from pathlib import Path

import numpy as np
from isal import isal_zlib
from numba import njit

log = logging.getLogger("ebird_pipeline")

READ_BYTES = 1 << 18
PIPE_BYTES = 1 << 20  # Linux's default limit; its default size is 64 KB
PROGRESS_SECONDS = 600

DROP, KEEP, KEEP_NUMBER = 0, 1, 2
_TAB, _NEWLINE, _ZERO, _NINE = 9, 10, 48, 57


@njit(nogil=True, cache=True)
def _trim(text, columns, out):
    """Copy the wanted columns of whole lines of TSV into out; returns its length.

    Columns marked KEEP_NUMBER keep only the digits they end with (S123 -> 123).
    Lines with another number of columns than the header are left out, as
    read_csv's ignore_errors does."""
    size = line_start = field = field_start = 0
    for i in range(len(text)):
        if text[i] != _TAB and text[i] != _NEWLINE:
            continue
        if field < len(columns) and columns[field] != DROP:
            if columns[field] == KEEP_NUMBER:
                digits = i
                while digits > field_start and _ZERO <= text[digits - 1] <= _NINE:
                    digits -= 1
                field_start = digits
            for j in range(field_start, i):
                out[size] = text[j]
                size += 1
            out[size] = _TAB
            size += 1
        field += 1
        field_start = i + 1
        if text[i] == _NEWLINE:
            if field == len(columns):
                out[size - 1] = _NEWLINE
                line_start = size
            else:
                size = line_start
            field = 0
    return size


def _unpacked(path: Path) -> Iterator[bytes]:
    """The contents of a .gz in pieces. Raises if it is damaged or cut off."""
    total = path.stat().st_size
    start = last = time.monotonic()
    unpacker = isal_zlib.decompressobj(31)  # 31: gzip, with its checksum
    with open(path, "rb") as f:
        while packed := f.read(READ_BYTES):
            while packed:
                if unpacker.eof:  # a .gz may be several, one after the other
                    packed = packed.lstrip(b"\0")  # or padded with zeros
                    if not packed:
                        break
                    unpacker = isal_zlib.decompressobj(31)
                yield unpacker.decompress(packed)
                packed = unpacker.unused_data if unpacker.eof else b""
            if time.monotonic() - last > PROGRESS_SECONDS:
                last = time.monotonic()
                done = f.tell() / total
                left = (last - start) * (1 - done) / done / 60
                log.info(f"    {done:.0%} read, about {left:.0f} minutes left")
    if not unpacker.eof:
        raise EOFError(f"{path} ends too early: it is cut off or still being written")


def _whole_lines(pieces: Iterator[bytes]) -> Iterator[bytes]:
    rest = b""
    for piece in pieces:
        text = rest + piece
        end = text.rfind(b"\n") + 1
        rest = text[end:]
        if end:
            yield text[:end]
    if rest:
        yield rest + b"\n"


@contextlib.contextmanager
def trimmed_columns(path: str | Path, kept: dict[str, bool], readers: int | None = None
                    ) -> Iterator[str]:
    """Open an EBD .gz as a read_csv(...) call over the columns in `kept`, all text.

    kept: column names, each with whether to keep only the number it ends with.
    The call can be read once, inside the `with` block."""
    path = Path(path)
    readers = readers or max(1, min(4, os.cpu_count() or 1))
    lines = _whole_lines(_unpacked(path))
    first = next(lines, b"")
    header, _, first = first.partition(b"\n")
    names = header.decode("utf-8-sig").rstrip("\r").split("\t")
    if missing := [c for c in kept if c not in names]:
        raise ValueError(f"{path} has no {', '.join(missing)} column")
    columns = np.array([DROP if c not in kept else KEEP_NUMBER if kept[c] else KEEP
                        for c in names], np.uint8)
    blocks: queue.Queue[bytes | None] = queue.Queue(readers)
    stop = threading.Event()
    errors: list[BaseException] = []

    def put(block: bytes | None) -> None:
        while not stop.is_set():
            with contextlib.suppress(queue.Full):
                return blocks.put(block, timeout=0.5)

    def get() -> bytes | None:
        while not stop.is_set():
            with contextlib.suppress(queue.Empty):
                return blocks.get(timeout=0.5)
        return None

    def unpack() -> None:
        try:
            if first:
                put(first)
            for block in lines:
                put(block)
                if stop.is_set():
                    return
        finally:
            for _ in range(readers):
                put(None)

    def write(pipe: str) -> None:
        # Waits until DuckDB opens the other end.
        with open(pipe, "wb", buffering=0) as f:
            with contextlib.suppress(OSError):  # only a speedup
                fcntl.fcntl(f, fcntl.F_SETPIPE_SZ, PIPE_BYTES)
            out = np.empty(0, np.uint8)
            while (block := get()) is not None:
                if len(out) < len(block):
                    out = np.empty(2 * len(block), np.uint8)
                size = _trim(np.frombuffer(block, np.uint8), columns, out)
                left = memoryview(out)[:size]
                while left:
                    left = left[f.write(left):]

    def run(work: Callable[..., None], *args: str) -> None:
        try:
            work(*args)
        except BaseException as e:  # raised below, in the caller's thread
            if not stop.is_set():
                errors.append(e)
                stop.set()

    with tempfile.TemporaryDirectory(prefix="ebd-") as folder:
        pipes = [os.path.join(folder, str(i)) for i in range(readers)]
        for pipe in pipes:
            os.mkfifo(pipe)
        threads = [threading.Thread(target=run, args=args, daemon=True)
                   for args in [(unpack,), *((write, p) for p in pipes)]]
        for t in threads:
            t.start()
        types = ", ".join(f"'{c}': 'VARCHAR'" for c in names if c in kept)
        finished = False
        try:
            yield (f"read_csv({pipes}, delim='\\t', quote='', escape='', header=false, "
                   f"auto_detect=false, columns={{{types}}}, ignore_errors=true)")
            finished = True
        finally:
            if not finished:
                stop.set()
            # DuckDB is done with the pipes. A writer still waiting for it to
            # open one, or to read on, is let go by opening and closing that end.
            while any(t.is_alive() for t in threads):
                for pipe in pipes:
                    os.close(os.open(pipe, os.O_RDONLY | os.O_NONBLOCK))
                threads[0].join(0.05)
                for t in threads[1:]:
                    t.join(0.05)
        if errors:
            raise RuntimeError(f"Reading {path} failed: {errors[0]}") from errors[0]
