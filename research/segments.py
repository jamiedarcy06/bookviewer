"""Lossless sealed journal storage. Logical paths/offsets survive compression.

Sealed segments are zstd (level 19, 64 MiB window: 2.7x smaller than gzip-6 on
the journal and ~2x faster to read back -- benchmarked on live segments,
2026-11-11). Legacy .gz segments stay readable. A logical segment exists as
exactly one of: raw .jsonl (active or not yet compressed), .jsonl.zst, or
.jsonl.gz -- or transiently raw plus one compressed copy, where raw wins.
"""
import gzip
import hashlib
import io
import os
from pathlib import Path
import time

COMPRESSED = ('.zst', '.gz')  # preference order among compressed copies
LEVEL = 19
# A backlog of uncompressed segments (e.g. after downtime) is cleared at a
# fast level first so raw files never pile up; ~20x the throughput of 19.
CATCHUP_LEVEL = 15
CATCHUP_BACKLOG = 6
WINDOW_LOG = 26  # 64 MiB: a whole 32 MiB segment, within every decoder's default limit
DAY = '[0-9][0-9][0-9][0-9]-[0-9][0-9]-[0-9][0-9]'


def _zstd():
    import zstandard
    return zstandard


def paths(directory):
    # Raw wins during the atomic publication/removal transition, then zstd.
    found = {}
    for suffix in reversed(COMPRESSED):
        found.update({str(p)[:-len(suffix)]: p for p in Path(directory).glob(f'{DAY}/*.jsonl{suffix}')})
    found.update({str(p): p for p in Path(directory).glob(f'{DAY}/*.jsonl')})
    return [found[k] for k in sorted(found)]


def logical(path):
    text = str(path)
    for suffix in COMPRESSED:
        if text.endswith('.jsonl' + suffix):
            return Path(text[:-len(suffix)])
    return Path(path)


def compressed(path):
    return str(path).endswith(tuple('.jsonl' + s for s in COMPRESSED))


def resolve(path):
    """The file currently holding a logical segment (raw first)."""
    base = logical(path)
    for candidate in [base, *(Path(str(base) + s) for s in COMPRESSED)]:
        if candidate.exists():
            return candidate
    raise FileNotFoundError(base)


class _Zstd:
    """Decoded zstd stream with read/readline/iteration/tell and forward seek
    (by decoding): the subset of a GzipFile every reader here uses. Seeking
    backwards raises, as the readers only ever move forward."""

    CHUNK = 1 << 20

    def __init__(self, path):
        self._file = open(path, 'rb')
        try:
            self._raw = _zstd().ZstdDecompressor(max_window_size=1 << 31).stream_reader(
                self._file, read_size=self.CHUNK, read_across_frames=True)
        except BaseException:
            self._file.close()
            raise
        self._buffer = b''
        self._pos = 0    # read position within _buffer
        self._start = 0  # decoded offset of _buffer[0]
        self._eof = False

    def _fill(self):
        if self._eof:
            return False
        block = self._raw.read(self.CHUNK)
        if not block:
            self._eof = True
            return False
        # Drop consumed bytes only when refilling: no copy per line.
        self._start += self._pos
        self._buffer = self._buffer[self._pos:] + block
        self._pos = 0
        return True

    def _take(self, n):
        out = self._buffer[self._pos:self._pos + n]
        self._pos += len(out)
        return out

    def _available(self):
        return len(self._buffer) - self._pos

    def read(self, size=-1):
        if size is None or size < 0:
            while self._fill():
                pass
            return self._take(self._available())
        while self._available() < size and self._fill():
            pass
        return self._take(size)

    def readline(self, limit=-1):
        searched = self._pos
        while True:
            end = self._buffer.find(b'\n', searched)
            if end >= 0:
                n = end + 1 - self._pos
                break
            searched = len(self._buffer)
            if 0 <= limit <= self._available():
                n = self._available()
                break
            before = self._pos
            if not self._fill():
                n = self._available()
                break
            searched -= before  # _fill rebased the buffer
        if 0 <= limit < n:
            n = limit
        return self._take(n)

    def __iter__(self):
        return self

    def __next__(self):
        line = self.readline()
        if not line:
            raise StopIteration
        return line

    def tell(self):
        return self._start + self._pos

    def seek(self, offset, whence=io.SEEK_SET):
        here = self.tell()
        target = here + offset if whence == io.SEEK_CUR else offset
        if whence not in (io.SEEK_SET, io.SEEK_CUR) or target < here:
            raise io.UnsupportedOperation('zstd segments seek forward only')
        while target > self.tell():
            if not self._available() and not self._fill():
                break
            self._take(min(self._available(), target - self.tell()))
        return self.tell()

    def close(self):
        try:
            self._raw.close()
        finally:
            self._file.close()

    def __enter__(self):
        return self

    def __exit__(self, *_):
        self.close()


def _open(path):
    text = str(path)
    if text.endswith('.zst'):
        return _Zstd(path)
    if text.endswith('.gz'):
        return gzip.open(path, 'rb')
    return Path(path).open('rb')


def open_segment(path):
    try:
        return _open(path)
    except FileNotFoundError:
        # Compressed (or the raw removed) after the caller listed it.
        return _open(resolve(path))


def _compressor(level):
    z = _zstd()
    params = z.ZstdCompressionParameters.from_level(level, window_log=WINDOW_LOG, enable_ldm=True,
                                                    write_checksum=True, write_content_size=True)
    return z.ZstdCompressor(compression_params=params)


def compact(directory, *, age=300, limit=None, now=None, time_budget=None):
    """Compress at most limit old sealed segments; always retain newest raw.

    No quote reduction/retention expiry. Publish only after byte-for-byte digest
    validation and fsync; a crash leaves either raw or verified zstd (or both).
    The writer never reopens a preceding segment, even after restart.
    """
    now = time.time() if now is None else now
    deadline = time.monotonic() + time_budget if time_budget is not None else None
    # A stopped compactor can leave a half-written temp (its raw source is
    # intact). One compactor runs at a time (operations/compactor.owner), so
    # an old temp is never in use; the age guard keeps that true even if not.
    for orphan in Path(directory).glob(f'{DAY}/*.jsonl.*.tmp'):
        try:
            if time.time() - orphan.stat().st_mtime > 600:
                orphan.unlink()
        except OSError:
            pass
    candidates = paths(directory)
    pending = [p for p in candidates[:-1] if p.suffix == '.jsonl']
    level = CATCHUP_LEVEL if len(pending) > CATCHUP_BACKLOG else LEVEL
    count = saved = 0
    for path in candidates[:-1]:
        if limit is not None and count >= limit or deadline is not None and time.monotonic() >= deadline:
            break
        if path.suffix != '.jsonl' or now - path.stat().st_mtime < age:
            continue
        target = Path(str(path) + '.zst')
        temp = Path(str(target) + '.tmp')
        before = path.stat()
        digest = hashlib.sha256()
        with path.open('rb') as source, temp.open('wb') as destination:
            with _compressor(level).stream_writer(destination, size=before.st_size, closefd=False) as zipped:
                while block := source.read(1024 * 1024):
                    digest.update(block)
                    zipped.write(block)
            destination.flush()
            os.fsync(destination.fileno())
        check = hashlib.sha256()
        with _Zstd(temp) as stream:
            while block := stream.read(1024 * 1024):
                check.update(block)
        after = path.stat()
        if check.digest() != digest.digest() or (before.st_size, before.st_mtime_ns) != (after.st_size, after.st_mtime_ns):
            temp.unlink()
            raise ValueError(f'Segment changed or compression verification failed: {path}')
        # Preserve source stamp so an existing research cursor need not rescan.
        os.utime(temp, ns=(before.st_atime_ns, before.st_mtime_ns))
        os.replace(temp, target)
        try:
            path.unlink()
        except PermissionError:
            # Windows readers may still hold the sealed raw file. Both copies
            # are valid; readers prefer raw, and a later pass retries removal.
            continue
        count += 1
        saved += before.st_size - target.stat().st_size
    return {'segments': count, 'bytes_saved': saved, 'level': level, 'backlog': len(pending)}


def main():
    import argparse
    import json
    import sys
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
    from research.bookviewer_go import archive_lock, write_json_atomic
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--data', required=True)
    parser.add_argument('--age', type=float, default=300)
    parser.add_argument('--watch', type=float, default=10)
    args = parser.parse_args()
    if args.age < 0 or args.watch < 0:
        parser.error('age and watch must be nonnegative')
    # Compression never changes logical frame bytes, offsets or timestamps.
    # It needs its own writer lock, not the research database's writer lock.
    with archive_lock(Path(args.data) / 'operations/compactor.owner'):
        while True:
            try:
                result = compact(args.data, age=args.age, time_budget=30)
                print(json.dumps(result), flush=True)
            except Exception as exc:
                result = {'error': str(exc)}
                print(json.dumps(result), flush=True)
            write_json_atomic(Path(args.data) / 'operations/compaction.json', {'at': time.time(), **result})
            if not args.watch:
                break
            time.sleep(args.watch)


if __name__ == '__main__':
    main()
