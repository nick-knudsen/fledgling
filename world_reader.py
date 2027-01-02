"""Reading the world EBD .gz faster than DuckDB does by itself.

DuckDB unpacks a .gz with its own, slower code and parses every column of the
text in it. Here isal unpacks it in one thread, a few others find the columns
the pipeline uses, and DuckDB takes those from memory as Arrow data, through the
Arrow C stream interface (https://arrow.apache.org/docs/format/CStreamInterface.html).
Nothing is written to disk.
"""

import contextlib
import ctypes as ct
import errno
import itertools
import logging
import os
import queue
import tarfile
import threading
import time
from collections.abc import Callable, Iterator
from pathlib import Path
from typing import Any, NamedTuple

import numpy as np
from isal import isal_zlib
from numba import njit

log = logging.getLogger("ebird_pipeline")

READ_BYTES = 1 << 20  # some 4 MB of text, or 10,000 rows
PROGRESS_SECONDS = 600

_TAB, _NEWLINE, _RETURN, _ZERO, _NINE = 9, 10, 13, 48, 57
_MAX_DIGITS = 18  # always fit in 64 bits; eBird's ids have about 10


@njit(nogil=True, cache=True)
def _is_utf8(text, start, end):
    i = start
    while i < end:
        b = text[i]
        if b < 0x80:
            i += 1
            continue
        if 0xC2 <= b <= 0xDF:
            more, low, high = 1, 0x80, 0xBF
        elif 0xE0 <= b <= 0xEF:
            more, low, high = 2, 0xA0 if b == 0xE0 else 0x80, 0x9F if b == 0xED else 0xBF
        elif 0xF0 <= b <= 0xF4:
            more, low, high = 3, 0x90 if b == 0xF0 else 0x80, 0x8F if b == 0xF4 else 0xBF
        else:
            return False
        if i + more >= end or not low <= text[i + 1] <= high:
            return False
        for j in range(i + 2, i + more + 1):
            if not 0x80 <= text[j] <= 0xBF:
                return False
        i += more + 1
    return True


@njit(nogil=True, cache=True)
def _split(text, texts, numbers, views, values, valid):
    """Find the wanted columns of whole lines of TSV; returns how many rows.

    texts and numbers give each column's place in views or values, or -1. A view
    is Arrow's: the length and the text itself up to 12 bytes, or else its first
    4 bytes and where it starts. values gets the number a column ends with
    (S123 -> 123). valid has a bit per row, for the texts and then the numbers;
    empty ones are null. As with read_csv's ignore_errors, lines with another
    number of columns than the header are left out, and so are those with text
    that isn't UTF-8."""
    columns = len(texts)
    row = field = start = 0
    high = 0
    good = True
    for i in range(len(text)):
        byte = text[i]
        if byte > _NEWLINE or byte < _TAB:
            high |= byte
            continue
        if field < columns:
            bit = np.uint8(1 << (row & 7))
            if texts[field] >= 0:
                end = i
                if byte == _NEWLINE and end > start and text[end - 1] == _RETURN:
                    end -= 1
                size = end - start
                first = np.uint64(size)
                for j in range(min(size, 4)):
                    first |= np.uint64(text[start + j]) << np.uint64(32 + 8 * j)
                second = np.uint64(0)
                if size > 12:
                    second = np.uint64(start) << np.uint64(32)
                else:
                    for j in range(4, size):
                        second |= np.uint64(text[start + j]) << np.uint64(8 * (j - 4))
                c = texts[field]
                views[c, row, 0] = first
                views[c, row, 1] = second
                if size:
                    valid[c, row >> 3] |= bit
                else:
                    valid[c, row >> 3] &= ~bit
                if high >= 0x80 and not _is_utf8(text, start, end):
                    good = False
            elif numbers[field] >= 0:
                digits = i
                while digits > start and _ZERO <= text[digits - 1] <= _NINE:
                    digits -= 1
                number = 0
                for j in range(digits, i):
                    number = number * 10 + (text[j] - _ZERO)
                c = numbers[field]
                values[c, row] = number
                if 0 < i - digits <= _MAX_DIGITS:
                    valid[len(views) + c, row >> 3] |= bit
                else:
                    valid[len(views) + c, row >> 3] &= ~bit
        field += 1
        start = i + 1
        high = 0
        if byte == _NEWLINE:
            if field == columns and good:
                row += 1
            field = 0
            good = True
    return row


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
                try:
                    text = unpacker.decompress(packed)
                except isal_zlib.error as e:  # type: ignore[misc]
                    raise OSError(f"{gz} is damaged: {e}") from e
                yield text
                packed = unpacker.unused_data if unpacker.eof else b""
            if time.monotonic() - last > PROGRESS_SECONDS:
                last = time.monotonic()
                done = 1 - unread / gz.size
                left = (last - start) * (1 - done) / done / 60
                log.info(f"    {done:.0%} read, about {left:.0f} minutes left")
    if unread or not unpacker.eof:
        raise OSError(f"{gz} ends too early: it is cut off or still being written")


def header(gz: GzFile) -> list[str]:
    """The column names on the first line."""
    line = bytes(next(_whole_lines(_unpacked(gz)), b"")).partition(b"\n")[0]
    return line.decode("utf-8-sig").rstrip("\r").split("\t")


def _whole_lines(pieces: Iterator[bytes]) -> Iterator[bytes | memoryview]:
    rest = b""
    for piece in pieces:
        text = rest + piece
        end = text.rfind(b"\n") + 1
        rest = text[end:]
        if end:
            yield memoryview(text)[:end]
    if rest:
        yield rest + b"\n"


class _Schema(ct.Structure):
    pass


class _Array(ct.Structure):
    pass


class _Stream(ct.Structure):
    pass


_RELEASE_SCHEMA = ct.CFUNCTYPE(None, ct.POINTER(_Schema))
_RELEASE_ARRAY = ct.CFUNCTYPE(None, ct.POINTER(_Array))
_RELEASE_STREAM = ct.CFUNCTYPE(None, ct.POINTER(_Stream))
_GET_SCHEMA = ct.CFUNCTYPE(ct.c_int, ct.POINTER(_Stream), ct.POINTER(_Schema))
_GET_NEXT = ct.CFUNCTYPE(ct.c_int, ct.POINTER(_Stream), ct.POINTER(_Array))
_GET_ERROR = ct.CFUNCTYPE(ct.c_void_p, ct.POINTER(_Stream))

_Schema._fields_ = [
    ("format", ct.c_char_p), ("name", ct.c_char_p), ("metadata", ct.c_char_p),
    ("flags", ct.c_int64), ("n_children", ct.c_int64),
    ("children", ct.POINTER(ct.POINTER(_Schema))), ("dictionary", ct.POINTER(_Schema)),
    ("release", _RELEASE_SCHEMA), ("private_data", ct.c_void_p)]
_Array._fields_ = [
    ("length", ct.c_int64), ("null_count", ct.c_int64), ("offset", ct.c_int64),
    ("n_buffers", ct.c_int64), ("n_children", ct.c_int64),
    ("buffers", ct.POINTER(ct.c_void_p)), ("children", ct.POINTER(ct.POINTER(_Array))),
    ("dictionary", ct.POINTER(_Array)), ("release", _RELEASE_ARRAY),
    ("private_data", ct.c_void_p)]
_Stream._fields_ = [
    ("get_schema", _GET_SCHEMA), ("get_next", _GET_NEXT), ("get_last_error", _GET_ERROR),
    ("release", _RELEASE_STREAM), ("private_data", ct.c_void_p)]

_NULLABLE = 2
_new_capsule = ct.pythonapi.PyCapsule_New
_new_capsule.restype = ct.py_object
_new_capsule.argtypes = [ct.c_void_p, ct.c_char_p, ct.c_void_p]

# What DuckDB still uses, by the private_data of its struct, until it calls release.
_in_use: dict[int, Any] = {}
_ids = itertools.count(1)


@_RELEASE_SCHEMA
def _release_schema(schema):
    _in_use.pop(schema.contents.private_data, None)
    schema.contents.release = _RELEASE_SCHEMA()


@_RELEASE_ARRAY
def _release_array(array):
    _in_use.pop(array.contents.private_data, None)
    array.contents.release = _RELEASE_ARRAY()


def _pointers(kind, structs):
    return (ct.POINTER(kind) * len(structs))(*(ct.pointer(s) for s in structs))


def _fill_schema(out: _Schema, texts: list[str], numbers: list[str]) -> None:
    fields = [_Schema(b"vu" if n < len(texts) else b"l", name.encode(), None, _NULLABLE, 0, None,
                      None, _release_schema, None)
              for n, name in enumerate([*texts, *numbers])]
    children = _pointers(_Schema, fields)
    key = next(_ids)
    _in_use[key] = (fields, children)
    out.format, out.name, out.metadata, out.flags = b"+s", b"", None, 0
    out.n_children, out.children = len(fields), children
    out.dictionary, out.release, out.private_data = None, _release_schema, key


class _Rows(NamedTuple):
    """Rows found by _split, and the text their views point into."""
    length: int
    text: np.ndarray
    views: np.ndarray
    values: np.ndarray
    valid: np.ndarray


def _fill_array(out: _Array, rows: _Rows) -> None:
    text_size = np.array([len(rows.text)], np.int64)
    arrays, buffers = [], []
    for n, valid in enumerate(rows.valid):
        if n < len(rows.views):
            parts = [valid, rows.views[n], rows.text, text_size]
        else:
            parts = [valid, rows.values[n - len(rows.views)]]
        buffers.append((ct.c_void_p * len(parts))(*(p.ctypes.data for p in parts)))
        arrays.append(_Array(rows.length, -1, 0, len(parts), 0, buffers[-1], None, None,
                             _release_array, None))
    children = _pointers(_Array, arrays)
    none = (ct.c_void_p * 1)(None)
    key = next(_ids)
    _in_use[key] = (rows, text_size, arrays, buffers, children, none)
    out.length, out.null_count, out.offset = rows.length, 0, 0
    out.n_buffers, out.buffers = 1, none
    out.n_children, out.children = len(arrays), children
    out.dictionary, out.release, out.private_data = None, _release_array, key


class EbdStream:
    """The columns of an EBD .gz for DuckDB to read, once. Use open_columns."""

    def __init__(self, gz: GzFile, kept: dict[str, bool], workers: int) -> None:
        names = header(gz)
        if missing := [c for c in kept if c not in names]:
            raise ValueError(f"{gz} has no {', '.join(missing)} column")
        self.gz = gz
        self.texts = [c for c in names if c in kept and not kept[c]]
        self.numbers = [c for c in names if c in kept and kept[c]]
        self._text_places, self._number_places = (
            np.array([wanted.index(c) if c in wanted else -1 for c in names], np.int64)
            for wanted in (self.texts, self.numbers))
        self.error: BaseException | None = None
        self.finished = False
        self._message = ct.create_string_buffer(b"")
        self._workers = workers
        self._blocks: queue.Queue[bytes | memoryview | None] = queue.Queue(workers)
        self._ready: queue.Queue[_Rows | None] = queue.Queue(workers)
        self._stop = threading.Event()
        self._threads: list[threading.Thread] = []
        # DuckDB keeps a pointer to this, so it has to live as long as self.
        self._stream = _Stream(
            _GET_SCHEMA(self._get_schema), _GET_NEXT(self._get_next),
            _GET_ERROR(lambda _: ct.addressof(self._message)), _RELEASE_STREAM(self._release), None)

    def __arrow_c_stream__(self, requested_schema: object = None) -> object:
        # Called for the column names too, so nothing is read before _get_next.
        self._stream.release = self._release_callback = _RELEASE_STREAM(self._release)
        return _new_capsule(ct.addressof(self._stream), b"arrow_array_stream", None)

    def close(self) -> None:
        self._stop.set()
        for t in self._threads:
            t.join()

    def _release(self, stream) -> None:
        stream.contents.release = _RELEASE_STREAM()

    def _get_schema(self, _, out) -> int:
        _fill_schema(out.contents, self.texts, self.numbers)
        return 0

    def _get_next(self, _, out) -> int:
        """Called by DuckDB for its next rows, from one thread at a time."""
        try:
            if not self._threads:
                self._start()
            rows = None if self.finished else self._get(self._ready)
            if self.error:
                raise self.error
            if rows is None:
                self.finished = True
                out.contents.release = _RELEASE_ARRAY()  # the end of the stream
            else:
                _fill_array(out.contents, rows)
            return 0
        except BaseException as e:  # can't pass through DuckDB
            self._fail(e)
            return errno.EIO

    def _start(self) -> None:
        left = itertools.count(self._workers - 1, -1)
        jobs: list[Callable[[], None]] = [self._unpack]
        jobs += [lambda: self._find_columns(left)] * self._workers
        self._threads = [threading.Thread(target=self._run, args=(job,), daemon=True)
                         for job in jobs]
        for t in self._threads:
            t.start()

    def _run(self, job: Callable[[], None]) -> None:
        try:
            job()
        except BaseException as e:  # raised by _get_next, in DuckDB's thread
            self._fail(e)

    def _fail(self, error: BaseException) -> None:
        if self.error is None:
            self.error = error
            self._message = ct.create_string_buffer(f"Reading {self.gz} failed: {error}".encode())
        self._stop.set()

    def _put(self, to: queue.Queue, item: object) -> None:
        while not self._stop.is_set():
            with contextlib.suppress(queue.Full):
                return to.put(item, timeout=0.5)

    def _get(self, source: queue.Queue) -> Any:
        while not self._stop.is_set():
            with contextlib.suppress(queue.Empty):
                return source.get(timeout=0.5)
        return None

    def _unpack(self) -> None:
        lines = _whole_lines(_unpacked(self.gz))
        self._put(self._blocks, bytes(next(lines)).partition(b"\n")[2])  # without the header
        for block in lines:
            self._put(self._blocks, block)
            if self._stop.is_set():
                return
        for _ in range(self._workers):
            self._put(self._blocks, None)

    def _find_columns(self, left: Iterator[int]) -> None:
        while (block := self._get(self._blocks)) is not None:
            text = np.frombuffer(block, np.uint8)
            most = len(text) // len(self._text_places) + 1
            n_texts, n_numbers = len(self.texts), len(self.numbers)
            views = np.empty((n_texts, most, 2), np.uint64)
            values = np.empty((n_numbers, most), np.int64)
            valid = np.empty((n_texts + n_numbers, most // 8 + 1), np.uint8)
            length = _split(text, self._text_places, self._number_places, views, values, valid)
            if length:
                self._put(self._ready, _Rows(length, text, views, values, valid))
        if next(left) == 0:  # the last one to finish
            self._put(self._ready, None)


@contextlib.contextmanager
def open_columns(gz: GzFile, kept: dict[str, bool], workers: int | None = None
                 ) -> Iterator[EbdStream]:
    """The columns of an EBD .gz in `kept`, to register with a DuckDB connection.

    kept: column names, each with whether to keep only the number it ends with, as
    a BIGINT; the others are text. It can be read once, inside the `with` block,
    and has to be read whole: leaving the block raises if it wasn't."""
    stream = EbdStream(gz, kept, workers or max(1, min(4, (os.cpu_count() or 1) // 2)))
    try:
        yield stream
    except Exception:
        if stream.error:
            raise RuntimeError(f"Reading {gz} failed: {stream.error}") from stream.error
        raise
    finally:
        stream.close()
    if stream.error or not stream.finished:
        raise RuntimeError(f"Reading {gz} failed: {stream.error or 'it was not read whole'}")
