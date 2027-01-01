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
import tarfile
import tempfile
import threading
import time
from collections.abc import Callable, Iterator
from pathlib import Path
from typing import NamedTuple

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


class GzFile(NamedTuple):
    """A .gz file, or one inside a tar (tars store their files as they are)."""
    path: Path
    start: int
    size: int
    name: str

    def __str__(self) -> str:
        return self.name


def gz_file(path: str | Path) -> GzFile:
    path = Path(path)
    return GzFile(path, 0, path.stat().st_size, str(path))


def gz_in_tar(archive: str | Path, name: str) -> GzFile | None:
    """The file called `name` in any folder of a tar. Raises tarfile.ReadError if
    the tar is cut off."""
    with tarfile.open(archive, "r:") as tar:
        for member in tar.getmembers():
            if member.isfile() and os.path.basename(member.name) == name:
                return GzFile(Path(archive), member.offset_data, member.size,
                              f"{name} in {archive}")
    return None


def _unpacked(gz: GzFile) -> Iterator[bytes]:
    """The contents of a .gz in pieces. Raises if it is damaged or cut off."""
    unread = gz.size
    start = last = time.monotonic()
    unpacker = isal_zlib.decompressobj(31)  # 31: gzip, with its checksum
    with open(gz.path, "rb") as f:
        f.seek(gz.start)
        while packed := f.read(min(READ_BYTES, unread)):
            unread -= len(packed)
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
                done = 1 - unread / gz.size
                left = (last - start) * (1 - done) / done / 60
                log.info(f"    {done:.0%} read, about {left:.0f} minutes left")
    if unread or not unpacker.eof:
        raise EOFError(f"{gz} ends too early: it is cut off or still being written")


def header(gz: GzFile) -> list[str]:
    """The column names on the first line."""
    line = next(_whole_lines(_unpacked(gz)), b"").partition(b"\n")[0]
    return line.decode("utf-8-sig").rstrip("\r").split("\t")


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
def trimmed_columns(gz: GzFile, kept: dict[str, bool], readers: int | None = None
                    ) -> Iterator[str]:
    """Open an EBD .gz as a read_csv(...) call over the columns in `kept`, all text.

    kept: column names, each with whether to keep only the number it ends with.
    The call can be read once, inside the `with` block."""
    readers = readers or max(1, min(4, os.cpu_count() or 1))
    names = header(gz)
    if missing := [c for c in kept if c not in names]:
        raise ValueError(f"{gz} has no {', '.join(missing)} column")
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
            lines = _whole_lines(_unpacked(gz))
            put(next(lines).partition(b"\n")[2])  # without the header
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
            raise RuntimeError(f"Reading {gz} failed: {errors[0]}") from errors[0]
