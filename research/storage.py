"""Independent incremental research index. Never opened by the live collector.

The journal stays authoritative. Complete checksummed frames and byte cursors
commit together, as do replay intervals and the native working-set checkpoint.
Sealed history is indexed once; publication reads only requested kickoff days.
"""
from __future__ import annotations

import hashlib
import gzip
import json
import sqlite3
import subprocess
import time
from datetime import datetime, timezone, timedelta
from pathlib import Path
from functools import wraps


def dumps(value):
    return json.dumps(value, separators=(",", ":"), allow_nan=False)


def epoch(value):
    return datetime.fromisoformat(value.replace("Z", "+00:00")).timestamp()


def go_string(value):
    """A string as Go's encoding/json writes it (HTML-safe escaping, UTF-8 kept),
    so a journal line can be searched for it byte-for-byte."""
    out = ['"']
    for ch in value:
        code = ord(ch)
        if ch in '"\\':
            out.append('\\' + ch)
        elif ch == '\n':
            out.append('\\n')
        elif ch == '\r':
            out.append('\\r')
        elif ch == '\t':
            out.append('\\t')
        elif ch == '\b':
            out.append('\\b')
        elif ch == '\f':
            out.append('\\f')
        elif code < 0x20 or ch in '<>&' or code in (0x2028, 0x2029):
            out.append('\\u%04x' % code)
        else:
            out.append(ch)
    out.append('"')
    return ''.join(out)


def needles(field, value):
    """Byte patterns for `"field":"value"` as Go writes it, and as Python's
    json.dumps does (research fixtures/tests), so neither writer is missed."""
    return {(f'"{field}":' + text).encode("utf-8") for text in (go_string(value), json.dumps(value))}


def frame_epoch(value):
    # Go records nanoseconds; Python/JS interval times have microsecond/double
    # precision. Round availability UP, so an entry never precedes its frame.
    import re
    parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    fraction = re.search(r"T\d\d:\d\d:\d\d\.(\d+)", value)
    if fraction and any(d != "0" for d in fraction[1][6:]):
        parsed += timedelta(microseconds=1)
    return parsed.timestamp()


def single_writer(method):
    @wraps(method)
    def call(self, *args, **kwargs):
        from research.bookviewer_go import archive_lock
        # Different outputs/profiles may share an index, but never reduce the
        # same durable state concurrently. Readers need no file lock.
        with archive_lock(str(self.path) + ".writer"):
            return method(self, *args, **kwargs)
    return call


class NativeReplay:
    def __init__(self, executable, state=None, config=None):
        # stderr is a file, not an undrained pipe that can deadlock the worker.
        import tempfile
        self.errors = tempfile.TemporaryFile(mode="w+t", encoding="utf-8")
        self.process = subprocess.Popen([str(executable)], stdin=subprocess.PIPE,
                                        stdout=subprocess.PIPE, stderr=self.errors,
                                        text=True, encoding="utf-8", bufsize=1)
        try:
            self.call(op="init", state=state or {}, config=config)
        except BaseException:
            self.close()
            raise

    def call(self, **request):
        try:
            self.process.stdin.write(dumps(request) + "\n")
            self.process.stdin.flush()
            line = self.process.stdout.readline()
        except (BrokenPipeError, OSError):
            line = ""
        if not line:
            self.process.wait(timeout=10)
            self.errors.seek(0)
            raise RuntimeError("Native replay failed: " + self.errors.read()[-4000:])
        return json.loads(line)

    def close(self):
        if self.process.poll() is None:
            self.process.stdin.close()
            try:
                self.process.wait(timeout=10)
            except subprocess.TimeoutExpired:
                self.process.kill()
                self.process.wait()
        self.process.stdout.close()
        self.errors.close()

    def __enter__(self):
        return self

    def __exit__(self, *_):
        self.close()


class ResearchStore:
    def __init__(self, directory, database=None):
        self.directory = Path(directory)
        path = Path(database) if database else self.directory / "research" / "index.sqlite3"
        self.path = path
        self._replays = {}
        path.parent.mkdir(parents=True, exist_ok=True)
        self.db = sqlite3.connect(path, timeout=60)
        # This is an independent, single-writer SSD research cache, not one of
        # the legacy HDD databases and never on the live request/write path.
        self.db.execute("PRAGMA journal_mode=DELETE")
        self.db.execute("PRAGMA synchronous=FULL")
        self.db.execute("PRAGMA cache_size=-32768")
        version = self.db.execute("PRAGMA user_version").fetchone()[0]
        if version == 1:
            # v1 copied every journal record into an `observations` table (8x
            # the compressed journal: 149GB after four days, 2026-11-11). It
            # is derived data; delete it and the journal rebuilds a v2 index.
            raise ValueError(f"Research index {path} is v1 (a full copy of the journal); delete it to rebuild")
        if version not in (0, 2):
            raise ValueError("Unsupported research index version")
        # The journal is the only copy of the records. The index keeps where
        # each frame sits in it (logical path + byte offset of the frame's line
        # in the uncompressed stream, which compression preserves), each
        # market's fixture and the process boundaries -- never the records.
        self.db.executescript("""
        CREATE TABLE IF NOT EXISTS sources(path TEXT PRIMARY KEY, offset INTEGER NOT NULL,
          last_offset INTEGER NOT NULL, last_length INTEGER NOT NULL, digest TEXT NOT NULL, stamp INTEGER NOT NULL);
        CREATE TABLE IF NOT EXISTS frames(seq INTEGER PRIMARY KEY, at TEXT NOT NULL, ts REAL NOT NULL,
          path TEXT NOT NULL, offset INTEGER NOT NULL);
        CREATE TABLE IF NOT EXISTS markets(id TEXT PRIMARY KEY, fixture TEXT NOT NULL) WITHOUT ROWID;
        CREATE TABLE IF NOT EXISTS runs(seq INTEGER PRIMARY KEY, kind TEXT NOT NULL, config TEXT);
        CREATE INDEX IF NOT EXISTS frame_time ON frames(ts,seq);
        CREATE TABLE IF NOT EXISTS fixtures(id TEXT PRIMARY KEY,sport TEXT,team_a TEXT,team_b TEXT,
          start REAL,data TEXT NOT NULL);
        CREATE INDEX IF NOT EXISTS fixture_pair ON fixtures(sport,team_a,team_b,start);
        CREATE TABLE IF NOT EXISTS aliases(raw TEXT PRIMARY KEY,canonical TEXT NOT NULL);
        CREATE TABLE IF NOT EXISTS profiles(name TEXT PRIMARY KEY, sequence INTEGER NOT NULL,
          at REAL, state TEXT NOT NULL, native TEXT, fingerprint TEXT NOT NULL);
        CREATE TABLE IF NOT EXISTS positions(profile TEXT, id TEXT, day TEXT NOT NULL,
          fixture TEXT NOT NULL, row TEXT NOT NULL, PRIMARY KEY(profile,id));
        CREATE INDEX IF NOT EXISTS position_day ON positions(profile,day);
        CREATE INDEX IF NOT EXISTS position_raw_market ON positions(profile,json_extract(row,'$.recorded_market_id'));
        CREATE INDEX IF NOT EXISTS position_market ON positions(profile,json_extract(row,'$.market_id'));
        CREATE TABLE IF NOT EXISTS intervals(profile TEXT,id TEXT,opened REAL,ended REAL NOT NULL,
          segment INTEGER NOT NULL,row TEXT NOT NULL,PRIMARY KEY(profile,id,opened,segment));
        CREATE TABLE IF NOT EXISTS closing(profile TEXT,market TEXT,venue TEXT,at REAL,data TEXT NOT NULL,
          PRIMARY KEY(profile,market,venue));
        CREATE TABLE IF NOT EXISTS closing_prices(profile TEXT,market TEXT,venue TEXT,at REAL,legs TEXT NOT NULL,
          PRIMARY KEY(profile,market,venue));
        CREATE TABLE IF NOT EXISTS dirty(profile TEXT,day TEXT,revision INTEGER NOT NULL,PRIMARY KEY(profile,day));
        CREATE TABLE IF NOT EXISTS publications(profile TEXT,output TEXT,day TEXT,revision INTEGER,
          results_hash TEXT,parts TEXT,positions INTEGER,PRIMARY KEY(profile,output,day));
        CREATE TABLE IF NOT EXISTS results(id TEXT PRIMARY KEY,data TEXT NOT NULL,hash TEXT NOT NULL);
        CREATE TABLE IF NOT EXISTS result_checks(id TEXT PRIMARY KEY,checked REAL NOT NULL);
        CREATE TABLE IF NOT EXISTS imports(path TEXT PRIMARY KEY,stamp INTEGER,size INTEGER);
        CREATE TABLE IF NOT EXISTS maintenance(name TEXT PRIMARY KEY,at REAL NOT NULL);
        PRAGMA user_version=2;
        """)

    def close(self):
        for _, replay in self._replays.values():
            replay.close()
        self._replays.clear()
        self.db.close()

    @single_writer
    def import_results(self, path):
        """Optional compatibility import; unchanged legacy JSON is never reread."""
        if not path or not Path(path).exists():
            return
        path = Path(path)
        stat = path.stat()
        key = str(path.resolve())
        prior = self.db.execute("SELECT stamp,size FROM imports WHERE path=?", (key,)).fetchone()
        if prior == (stat.st_mtime_ns, stat.st_size):
            return
        values = json.loads(path.read_text(encoding="utf-8"))
        with self.db:
            self._save_results(values)
            self.db.execute("INSERT OR REPLACE INTO imports VALUES(?,?,?)", (key, stat.st_mtime_ns, stat.st_size))

    def result(self, fid, default=None):
        row = self.db.execute("SELECT data FROM results WHERE id=?", (fid,)).fetchone()
        return json.loads(row[0]) if row else default

    def _save_results(self, values):
        rows = [{"id": fid, "data": value, "hash": hashlib.sha256(dumps(value).encode()).hexdigest()} for fid, value in values.items()]
        self.db.execute("""INSERT OR REPLACE INTO results SELECT json_extract(value,'$.id'),
          json_extract(value,'$.data'),json_extract(value,'$.hash') FROM json_each(?)""", (dumps(rows),))

    @single_writer
    def refresh_results(self, keep=None):
        """Fetch finished games' results. With `keep` (the supervisor's
        DATA/research/results.json), new results are also merged into that file,
        so they outlive this index: the index is derived and may be deleted,
        and a rebuild re-imports the file instead of re-fetching every game
        (ESPN can change or drop a game's summary later)."""
        found = self._refresh_results()
        if keep and found:
            from research.bookviewer_go import write_json_atomic
            target = Path(keep)
            saved = json.loads(target.read_text(encoding="utf-8")) if target.exists() else {}
            saved.update(found)
            write_json_atomic(target, saved)
            stat = target.stat()
            # Our own write: no need to re-import it next pass.
            with self.db:
                self.db.execute("INSERT OR REPLACE INTO imports VALUES(?,?,?)", (str(target.resolve()), stat.st_mtime_ns, stat.st_size))
        return len(found)

    def _refresh_results(self):
        from research.bookviewer_go import fetch_results
        # Bounded batches, oldest attempt first, prevent permanently unsupported
        # or unfinished games from starving newer fixtures.
        rows = self.db.execute("""SELECT f.id,f.data FROM fixtures f
          LEFT JOIN result_checks c ON c.id=f.id LEFT JOIN results r ON r.id=f.id
          WHERE r.id IS NULL AND f.start<=? ORDER BY coalesce(c.checked,0),f.start DESC LIMIT 100""",
                               (time.time()-900,)).fetchall()
        if not rows:
            return {}
        fixtures = {fid: json.loads(data) for fid, data in rows}
        with self.db:
            self.db.executemany("INSERT OR REPLACE INTO result_checks VALUES(?,?)", [(fid, time.time()) for fid in fixtures])
        results = fetch_results(self.directory, None, fixtures)
        with self.db:
            self._save_results(results)
        return results

    def __enter__(self):
        return self

    def __exit__(self, *_):
        self.close()

    @single_writer
    def ingest(self, *, time_budget=None):
        """Read only bytes after durable cursors. A partial active tail is retried.
        At most 200 frames are committed at once, bounding crash-retry work.
        Watch workers also bound wall time so a growing live tail cannot
        starve replay/publication. Stop only between complete frames.
        """
        from research.segments import paths as segment_paths, open_segment, logical, resolve, compressed
        paths = segment_paths(self.directory)
        previous = self.db.execute("SELECT coalesce(max(seq),0) FROM frames").fetchone()[0]
        prior_time = self.db.execute("SELECT ts FROM frames ORDER BY seq DESC LIMIT 1").fetchone()
        previous_at = prior_time[0] if prior_time else None
        decoder = json.JSONDecoder()
        added = 0
        deadline = time.monotonic() + time_budget if time_budget is not None else None
        try:
            for index, path in enumerate(paths):
                relative = logical(path).relative_to(self.directory).as_posix()
                cursor = self.db.execute("SELECT offset,last_offset,last_length,digest,stamp FROM sources WHERE path=?", (relative,)).fetchone()
                try:
                    stat = path.stat()
                except FileNotFoundError:
                    # A sealed file can be atomically compressed by the
                    # independent compactor after the directory was listed.
                    path = resolve(path)
                    stat = path.stat()
                if cursor and stat.st_mtime_ns == cursor[4] and (compressed(path) or stat.st_size == cursor[0]):
                    continue
                with open_segment(path) as stream:
                    if cursor:
                        offset, last_offset, length, digest, _ = cursor
                        stream.seek(last_offset)
                        if hashlib.sha256(stream.read(length)).hexdigest() != digest:
                            raise ValueError(f"Indexed journal was rewritten/truncated: {relative}; rebuild research index")
                        stream.seek(offset)
                    while True:
                        start = stream.tell()
                        raw = stream.readline(64 * 1024 * 1024 + 1)
                        if not raw:
                            break
                        if len(raw) > 64 * 1024 * 1024:
                            raise ValueError(f"Oversized journal frame: {relative}")
                        if not raw.endswith(b"\n"):
                            if index != len(paths) - 1:
                                raise ValueError(f"Incomplete sealed segment: {relative}")
                            break
                        text = raw.decode("utf-8")
                        frame = json.loads(text)
                        if frame["version"] != 1 or frame["seq"] <= previous:
                            raise ValueError(f"Unsupported schema or sequence: {relative}")
                        begin = text.index('"records":') + len('"records":')
                        while text[begin].isspace():
                            begin += 1
                        _, end = decoder.raw_decode(text, begin)
                        if hashlib.sha256(text[begin:end].encode()).hexdigest() != frame["sha256"]:
                            raise ValueError(f"Checksum failed: {relative}, frame {frame['seq']}")
                        ts = frame_epoch(frame["at"])
                        if previous_at is not None and ts < previous_at:
                            raise ValueError("Journal availability time moved backwards")
                        self.db.execute("INSERT INTO frames VALUES(?,?,?,?,?)", (frame["seq"], frame["at"], ts, relative, start))
                        # A market id hashes its fixture (domain.Quote.Identity),
                        # so the mapping never changes; latest wins regardless.
                        # One statement per frame, not one per record.
                        markets = {r["id"]: r["data"]["fixture"] for r in frame["records"] if r["kind"] == "quote"}
                        if markets:
                            self.db.execute("""INSERT INTO markets SELECT key,value FROM json_each(?) WHERE true
                              ON CONFLICT(id) DO UPDATE SET fixture=excluded.fixture""", (dumps(markets),))
                        self.db.execute("INSERT OR REPLACE INTO sources VALUES(?,?,?,?,?,?)",
                                        (relative, stream.tell(), start, len(raw), hashlib.sha256(raw).hexdigest(), stat.st_mtime_ns))
                        for record in frame["records"]:
                            if record["kind"] == "fixture":
                                self.fixture(record["id"], record["data"])
                            elif record["kind"] in ("run", "run_stop"):
                                config = (record.get("data") or {}).get("config") if record["kind"] == "run" else None
                                # A frame holding both keeps the run's config.
                                self.db.execute("""INSERT INTO runs VALUES(?,?,?) ON CONFLICT(seq) DO UPDATE SET
                                  kind=CASE WHEN runs.kind='run' THEN 'run' ELSE excluded.kind END,
                                  config=coalesce(runs.config,excluded.config)""",
                                                (frame["seq"], record["kind"], None if config is None else dumps(config)))
                        previous = frame["seq"]
                        previous_at = ts
                        added += 1
                        if deadline is not None and time.monotonic() >= deadline:
                            self.db.commit()
                            return added
                        if added % 200 == 0:
                            self.db.commit()
            self.db.commit()
        except BaseException:
            self.db.rollback()
            raise
        return added

    def _lines(self, first, last=None, *, through=None):
        """Yield (seq, at, raw line) for indexed frames first..last in order,
        read from the journal itself at each frame's recorded offset. A segment
        stays open across its consecutive frames. Each line must be the frame
        the index says sits there; anything else means the journal changed.
        """
        from research.segments import open_segment
        stream = current = None
        position = 0
        try:
            sequence = first - 1
            while True:
                # Keyset pagination bounds memory even during a multi-week replay.
                batch = self.db.execute("""SELECT seq,at,path,offset FROM frames WHERE seq>? AND (? IS NULL OR seq<=?)
                  AND (? IS NULL OR ts<=?) ORDER BY seq LIMIT 1000""", (sequence, last, last, through, through)).fetchall()
                if not batch:
                    return
                for seq, at, relative, offset in batch:
                    if relative != current or offset < position:
                        if stream:
                            stream.close()
                        stream = open_segment(self.directory / relative)
                        current, position = relative, 0
                    if offset > position:
                        # Compressed streams seek forward by decompressing.
                        stream.seek(offset)
                        position = offset
                    raw = stream.readline(64 * 1024 * 1024 + 1)
                    position += len(raw)
                    if not raw.endswith(b"\n") or not raw.startswith(b'{"version":1,"seq":%d,' % seq):
                        raise ValueError(f"Journal frame {seq} is not at {relative}:{offset}; rebuild research index")
                    yield seq, at, raw
                    sequence = seq
        finally:
            if stream:
                stream.close()

    @staticmethod
    def _records(seq, raw):
        """Parse one frame line and verify its checksum over the original bytes."""
        text = raw.decode("utf-8")
        frame = json.loads(text)
        begin = text.index('"records":') + len('"records":')
        while text[begin].isspace():
            begin += 1
        _, end = json.JSONDecoder().raw_decode(text, begin)
        if frame["seq"] != seq or hashlib.sha256(text[begin:end].encode()).hexdigest() != frame["sha256"]:
            raise ValueError(f"Checksum failed: frame {seq}")
        return frame["records"]

    def frames_after(self, sequence=0, through=None):
        for seq, at, raw in self._lines(sequence + 1, through=through):
            yield {"seq": seq, "at": at, "records": self._records(seq, raw)}

    def fixture(self, raw, value):
        alias = self.db.execute("SELECT canonical FROM aliases WHERE raw=?", (raw,)).fetchone()
        if alias:
            fid = alias[0]
        else:
            tolerance = 30 * 3600 if value["sport"] == "ncaaf" else 3 * 3600
            start = epoch(value["start"])
            matches = self.db.execute("SELECT id FROM fixtures WHERE sport=? AND team_a=? AND team_b=? AND start BETWEEN ? AND ?",
                                      (value["sport"], value["team_a"], value["team_b"], start-tolerance, start+tolerance)).fetchall()
            fid = matches[0][0] if len(matches) == 1 else raw
            self.db.execute("INSERT INTO aliases VALUES(?,?)", (raw, fid))
        value = {**value, "id": fid}
        self.db.execute("INSERT OR REPLACE INTO fixtures VALUES(?,?,?,?,?,?)",
                        (fid, value["sport"], value["team_a"], value["team_b"], epoch(value["start"]), dumps(value)))
        return fid

    def canonical_row(self, row, seq):
        # Replay only reaches a market after its first quote was ingested, and
        # its fixture is fixed by its id, so this equals "latest quote <= seq".
        quote = self.db.execute("SELECT fixture FROM markets WHERE id=?", (row["market_id"],)).fetchone()
        if not quote:
            return None
        fid = quote[0]
        alias = self.db.execute("SELECT canonical FROM aliases WHERE raw=?", (fid,)).fetchone()
        fid = alias[0] if alias else fid
        mid = hashlib.sha256(dumps([fid, row["market"], row.get("subject", ""), row.get("line")]).encode()).hexdigest()[:24]
        oid = hashlib.sha256(f'{mid}|{row["side"]}|{row["venue"]}'.encode()).hexdigest()[:24]
        return {**row, "fixture_id": fid, "recorded_market_id": row["market_id"], "market_id": mid, "id": oid}

    @single_writer
    def materialize(self, profile="recorded", executable=None, config=None, *, time_budget=None):
        """Incrementally reduce recorded intervals or native raw-quote replay.
        Profile fingerprints refuse to mix different binaries/model settings.
        Use a new profile name to compare settings without touching live data.
        """
        fingerprint = hashlib.sha256(json.dumps(config, sort_keys=True, separators=(",", ":"), allow_nan=False).encode())
        if executable:
            with Path(executable).open("rb") as stream:
                for block in iter(lambda: stream.read(1024 * 1024), b""):
                    fingerprint.update(block)
        fingerprint = fingerprint.hexdigest() + (":native" if executable else ":recorded")
        old = self.db.execute("SELECT sequence,at,state,native,fingerprint FROM profiles WHERE name=?", (profile,)).fetchone()
        if old and old[4] != fingerprint:
            raise ValueError(f"Replay profile {profile!r} uses different code/settings; choose a new --profile or rebuild that profile")
        if old and self.db.execute("SELECT coalesce(max(seq),0) FROM frames").fetchone()[0] <= old[0]:
            return 0
        seq, last, state, native = (old[0], old[1], json.loads(old[2]), json.loads(old[3]) if old[3] else None) if old else (0, None, {"active": {}, "segments": {}, "aliases": {}}, None)
        replay = None
        if executable:
            saved = self._replays.pop(profile, None)
            if saved and saved[0] == seq:
                replay = saved[1]
            else:
                if saved:
                    saved[1].close()
                replay = NativeReplay(executable, native, config)
        count = 0
        deadline = time.monotonic() + time_budget if time_budget is not None else None
        try:
            for frame in self.frames_after(seq):
                at = frame_epoch(frame["at"])
                if replay:
                    update = replay.call(op="frame", frame=frame)
                    end_at = frame_epoch(update["end_at"])
                    boundary = update["boundary"]
                    rows, ended = update["rows"], update["ended"]
                    for detail in update.get("closing", []):
                        market = detail["market"]
                        economic = self.canonical_row({"market_id": market["id"], "market": market["key"], "subject": market.get("subject", ""), "line": market.get("line"), "side": 0, "venue": ""}, frame["seq"])
                        if economic is None:
                            continue
                        mid = economic["market_id"]
                        for venue, quote in market["quotes"].items():
                            self.db.execute("INSERT OR REPLACE INTO closing_prices VALUES(?,?,?,?,?)",
                                            (profile, mid, venue, at, dumps(quote["legs"])))
                        # A bet's source can pull before the reference books.
                        # Its exclusion fair then equals the general fair;
                        # continue tracking that fair independently of its price.
                        targets = [v[0] for v in self.db.execute("SELECT DISTINCT json_extract(row,'$.venue') FROM positions WHERE profile=? AND json_extract(row,'$.market_id')=?", (profile, mid)).fetchall()]
                        for venue in targets:
                            detail["by_venue"].setdefault(venue, detail["fair"])
                        # Without INDEXED BY SQLite picks position_day to avoid
                        # the GROUP BY sort, then parses EVERY position's JSON
                        # for each closing market. Overnight replay spent minutes
                        # inside a single frame. Restrict by market first.
                        self.db.execute("""INSERT INTO dirty SELECT profile,day,1 FROM positions INDEXED BY position_market
                          WHERE profile=? AND json_extract(row,'$.market_id')=? GROUP BY profile,day
                          ON CONFLICT(profile,day) DO UPDATE SET revision=revision+1""", (profile, mid))
                        # Save each target's own exclusion fair independently.
                        for venue, fair in {"": detail["fair"], **detail["by_venue"]}.items():
                            if fair["confident"] and not fair.get("reason"):
                                self.db.execute("INSERT OR REPLACE INTO closing VALUES(?,?,?,?,?)",
                                                (profile, mid, venue, at, dumps({"fair": fair, "recorded_market_id": market["id"], "start": market["fixture"]["start"]})))
                else:
                    boundary = last is not None and at-last > 30 or any(r["kind"] in ("run", "run_stop") for r in frame["records"])
                    end_at = last if last is not None and at-last > 30 else at
                    rows = [r["data"] for r in frame["records"] if r["kind"] == "opportunity"]
                    ended = [r["id"] for r in frame["records"] if r["kind"] == "opportunity_end"]
                if boundary:
                    for oid in list(state["active"]):
                        self._end(profile, state, oid, end_at)
                    state["aliases"] = {}
                for raw in ended:
                    oid = state["aliases"].get(raw)
                    if oid:
                        self._end(profile, state, oid, at)
                for row in rows:
                    value = self.canonical_row(row, frame["seq"])
                    if value is None:
                        continue
                    oid = value["id"]
                    state["aliases"][row["id"]] = oid
                    # Complete an earlier value only when a new state arrives.
                    self._end(profile, state, oid, at, break_segment=False)
                    segment = state["segments"].get(oid)
                    if segment is None:
                        prior = self.db.execute("SELECT max(segment) FROM intervals WHERE profile=? AND id=?", (profile, oid)).fetchone()[0]
                        segment = prior + 1 if prior is not None else 0
                    state["active"][oid] = [at, value, segment]
                    day = datetime.fromtimestamp(epoch(value["start"]), timezone.utc).date().isoformat()
                    self.db.execute("INSERT OR IGNORE INTO positions VALUES(?,?,?,?,?)",
                                    (profile, oid, day, value["fixture_id"], dumps(value)))
                seq, last = frame["seq"], at
                count += 1
                if deadline is not None and time.monotonic() >= deadline:
                    break
                if count % 1000 == 0:
                    self._checkpoint(profile, seq, last, state, replay, fingerprint)
                    self.db.commit()
            if count or not old:
                self._checkpoint(profile, seq, last, state, replay, fingerprint)
                self.db.commit()
            if replay:
                self._replays[profile] = (seq, replay)
                replay = None
        except BaseException:
            self.db.rollback()
            raise
        finally:
            if replay:
                replay.close()
        return count

    @single_writer
    def drop_profiles(self, keep, pattern):
        """Delete every derived row of profiles whose whole name matches
        `pattern`, except `keep`. Returns the names dropped. Freed pages are
        reused by later writes (no VACUUM: it would rewrite the whole file)."""
        import re
        names = [n for (n,) in self.db.execute("""SELECT name FROM profiles UNION SELECT DISTINCT profile FROM positions
          UNION SELECT DISTINCT profile FROM closing_prices""") if n != keep and re.fullmatch(pattern, n or "")]
        if names:
            with self.db:
                for name in names:
                    for table in ("positions", "intervals", "closing", "closing_prices", "dirty", "publications"):
                        self.db.execute(f"DELETE FROM {table} WHERE profile=?", (name,))
                    self.db.execute("DELETE FROM profiles WHERE name=?", (name,))
                    self._replays.pop(name, None)
        return names

    def _end(self, profile, state, oid, at, break_segment=True):
        previous = state["active"].pop(oid, None)
        if previous:
            opened, row, segment = previous
            if at > opened:
                self.db.execute("INSERT OR REPLACE INTO intervals VALUES(?,?,?,?,?,?)",
                                (profile, oid, opened, at, segment, dumps(row)))
            state["segments"][oid] = segment + (1 if break_segment else 0)
            self.db.execute("""INSERT INTO dirty SELECT profile,day,1 FROM positions WHERE profile=? AND id=?
              ON CONFLICT(profile,day) DO UPDATE SET revision=revision+1""", (profile, oid))

    def _checkpoint(self, profile, seq, at, state, replay, fingerprint):
        # Forget finished positions' in-memory bookkeeping once they have left
        # the live working set; their intervals remain indexed on disk.
        active = state["active"]
        for oid in active:
            self.db.execute("""INSERT INTO dirty SELECT profile,day,1 FROM positions WHERE profile=? AND id=?
              ON CONFLICT(profile,day) DO UPDATE SET revision=revision+1""", (profile, oid))
        state["aliases"] = {k: v for k, v in state["aliases"].items() if v in active}
        # Segment IDs must survive withdrawals/restarts of a position. Store
        # them in the durable interval table rather than growing checkpoints.
        for oid in list(state["segments"]):
            if oid not in active:
                del state["segments"][oid]
        self.db.execute("INSERT OR REPLACE INTO profiles VALUES(?,?,?,?,?,?)",
                        (profile, seq, at, dumps(state), dumps(replay.call(op="checkpoint")) if replay else None, fingerprint))

    def archive(self, results, profile="recorded", start_day=None, end_day=None, sink=None):
        from research.bookviewer_go import timestamp
        import sys
        sys.path.insert(0, str(Path(__file__).resolve().parents[2]))
        from research.epl import settle
        profile_row = self.db.execute("SELECT sequence,at,state FROM profiles WHERE name=?", (profile,)).fetchone()
        if not profile_row:
            raise ValueError("Research profile has not been materialized")
        seq, cutoff, state = profile_row[0], profile_row[1], json.loads(profile_row[2])
        result_get = self.result if results is None else results.get
        bets, fixtures, positions = [], {}, 0
        for oid, fid, raw in self.db.execute("SELECT id,fixture,row FROM positions WHERE profile=? AND (? IS NULL OR day>=?) AND (? IS NULL OR day<=?) ORDER BY day,fixture,id",
                                            (profile, start_day, start_day, end_day, end_day)):
            row = json.loads(raw)
            path = [{"from": opened, "to": ended, "segment": segment, **self._values(json.loads(value))}
                    for opened, ended, segment, value in self.db.execute("SELECT opened,ended,segment,row FROM intervals WHERE profile=? AND id=? ORDER BY opened,segment", (profile, oid)).fetchall()]
            if oid in state["active"]:
                opened, value, segment = state["active"][oid]
                if cutoff > opened:
                    path.append({"from": opened, "to": cutoff, "segment": segment, **self._values(value)})
            if not path:
                continue
            fixture = self.db.execute("SELECT data FROM fixtures WHERE id=?", (fid,)).fetchone()
            if fixture:
                fixtures[fid] = json.loads(fixture[0])
            closing = self.db.execute("SELECT at,data FROM closing WHERE profile=? AND market=? AND venue=?", (profile, row["market_id"], row["venue"])).fetchone()
            close = None
            if closing:
                detail = json.loads(closing[1])
                fair = detail["fair"]["prob"][row["side"]]
                close = {"at": closing[0], "fair": fair, "provisional": cutoff < timestamp(detail["start"]),
                         "recorded_market_id": detail["recorded_market_id"], "sources": detail["fair"]["sources"]}
                price = self.db.execute("SELECT at,legs FROM closing_prices WHERE profile=? AND market=? AND venue=?", (profile, row["market_id"], row["venue"])).fetchone()
                close["odds"] = json.loads(price[1])[row["side"]]["odds"] if price else None
                close["price_at"] = price[0] if price else None
            bet = {**{k: row[k] for k in ("id", "fixture_id", "sport", "match", "market", "market_id", "side", "outcome", "venue")},
                         "recorded_market_id": row["recorded_market_id"], "subject": row.get("subject", ""), "line": row.get("line"),
                         "settlement": settle(row["sport"], row["market"], row["outcome"], result_get(fid)), "path": path, "closing": close}
            positions += 1
            if sink:
                sink(bet)
            else:
                bets.append(bet)
        return {"version": 1, "profile": profile, "generated_at": datetime.now(timezone.utc).isoformat(),
                "recorded_through": cutoff, "sequence": seq, "fixtures": fixtures, "bets": bets, "positions": positions,
                "limitations": ["Entry times are journal availability times; restarts and gaps over 30 seconds break continuity.",
                                "Native profiles replay all eligible raw quotes, including negative EV. Recorded profiles contain live positive-EV intervals only.",
                                "Closing values are the last valid pre-start observation, with its timestamp; no future values select an entry.",
                                "Missing depth remains unknown. Resolution is recorded frames; unrecorded intraframe changes cannot be recovered."]}

    @staticmethod
    def _values(row):
        return {k: row[k] for k in ("start", "odds", "net", "fair", "ev", "depth", "kelly", "observed", "computed", "recorded_market_id") if k in row}

    @single_writer
    def publish(self, output, results, profile="recorded", results_error=""):
        """Immutable <=8 MiB chunks plus a small atomic day manifest. Old
        chunks remain readable by browsers holding the previous manifest.
        Identical days reuse content hashes; no complete-history JSON is built.
        """
        from research.bookviewer_go import write_json_atomic
        target = Path(output)
        parts = target.with_suffix(".parts")
        parts.mkdir(parents=True, exist_ok=True)
        days = [r[0] for r in self.db.execute("SELECT DISTINCT day FROM positions WHERE profile=? ORDER BY day DESC", (profile,)).fetchall()]
        manifest = {"version": 2, "profile": profile, "generated_at": datetime.now(timezone.utc).isoformat(),
                    "results_error": results_error, "partitions": []}
        summary = self.db.execute("SELECT sequence,at FROM profiles WHERE name=?", (profile,)).fetchone()
        total = 0
        for day in days:
            revision = self.db.execute("SELECT revision FROM dirty WHERE profile=? AND day=?", (profile, day)).fetchone()
            revision = revision[0] if revision else 0
            fids = [r[0] for r in self.db.execute("SELECT DISTINCT fixture FROM positions WHERE profile=? AND day=?", (profile, day)).fetchall()]
            if results is None:
                result_digests = dict(self.db.execute("SELECT id,hash FROM results WHERE id IN (SELECT value FROM json_each(?))", (dumps(fids),)).fetchall())
            else:
                result_digests = {fid: hashlib.sha256(dumps(results.get(fid)).encode()).hexdigest() for fid in sorted(fids)}
            maturity = {fid: summary[1] is not None and summary[1] >= self.db.execute("SELECT start FROM fixtures WHERE id=?", (fid,)).fetchone()[0] for fid in fids}
            result_hash = hashlib.sha256(json.dumps([result_digests, maturity],sort_keys=True).encode()).hexdigest()
            previous = self.db.execute("SELECT revision,results_hash,parts,positions FROM publications WHERE profile=? AND output=? AND day=?",
                                       (profile, str(target.resolve()), day)).fetchone()
            if previous and previous[0] == revision and previous[1] == result_hash:
                names = json.loads(previous[2])
                if all(p["file"].endswith('.json.gz') and (parts / p["file"]).exists() for p in names):
                    manifest["partitions"].append({"day": day, "positions": previous[3], "parts": names})
                    total += previous[3]
                    continue
            chunk, size, names = [], 0, []
            fixture_bucket = None

            def flush():
                nonlocal chunk, size
                if not chunk:
                    return
                payload = {"version": 1, "bets": chunk}
                raw = dumps(payload).encode("utf-8")
                name = hashlib.sha256(raw).hexdigest() + ".json.gz"
                path = parts / name
                if not path.exists():
                    temporary = parts / (name.split('.')[0] + '.tmp')
                    with temporary.open("wb") as stream:
                        stream.write(gzip.compress(raw, compresslevel=6, mtime=0))
                        stream.flush()
                        import os
                        os.fsync(stream.fileno())
                    temporary.replace(path)
                names.append({"file": name, "bytes": len(raw)})
                chunk, size = [], 0

            def consume(bet):
                nonlocal size, fixture_bucket
                # A changing game must not shift chunk boundaries across every
                # completed game on the same day.
                if fixture_bucket != bet["fixture_id"]:
                    flush()
                    fixture_bucket = bet["fixture_id"]
                # An unusually long single position is split on interval
                # boundaries; the client rejoins by id before selecting bets.
                base = {k: v for k, v in bet.items() if k != "path"}
                current = {**base, "path": []}
                for interval in bet["path"]:
                    current["path"].append(interval)
                    if len(current["path"]) >= 1000:
                        encoded = len(dumps(current).encode("utf-8"))
                        if size + encoded > 8 * 1024 * 1024:
                            flush()
                        chunk.append(current)
                        size += encoded
                        current = {**base, "path": []}
                if current["path"]:
                    encoded = len(dumps(current).encode("utf-8"))
                    if size + encoded > 8 * 1024 * 1024:
                        flush()
                    chunk.append(current)
                    size += encoded
            day_results = {fid: self.result(fid) if results is None else results.get(fid) for fid in sorted(fids)}
            archive = self.archive(day_results, profile, day, day, sink=consume)
            manifest.update({k: archive[k] for k in ("recorded_through", "sequence", "limitations")})
            flush()
            total += archive["positions"]
            manifest["partitions"].append({"day": day, "positions": archive["positions"], "parts": names})
            self.db.execute("INSERT OR REPLACE INTO publications VALUES(?,?,?,?,?,?,?)",
                            (profile, str(target.resolve()), day, revision, result_hash, dumps(names), archive["positions"]))
        manifest.update(sequence=summary[0], recorded_through=summary[1])
        manifest.setdefault("limitations", ["Entry times are recorded availability times. Restarts and gaps break continuity.",
                                              "Closing values are the last valid pre-start observations, not entry signals."])
        manifest["positions"] = total
        # Grace starts when a chunk leaves the manifest, not when its content
        # was first created. An unchanged chunk may have been served for days.
        try:
            previous_manifest = json.loads(target.read_text(encoding='utf-8'))
        except (FileNotFoundError, ValueError):
            previous_manifest = {}
        old_parts = {p['file'] for day in previous_manifest.get('partitions', []) for p in day['parts']}
        new_parts = {p['file'] for day in manifest['partitions'] for p in day['parts']}
        import os
        import re
        retired_at = time.time()
        for name in old_parts - new_parts:
            if re.fullmatch(r'[a-f0-9]{64}\.json(\.gz)?', name):
                try:
                    os.utime(parts/name, (retired_at, retired_at))
                except FileNotFoundError:
                    pass
        write_json_atomic(target, manifest)
        self.db.commit()
        self._collect_parts(target, parts, manifest)
        return manifest

    def _collect_parts(self, target, parts, manifest):
        """Reclaim superseded generated chunks after a one-hour reader grace.
        Authoritative journal segments and indexed observations are never deleted.
        """
        import re
        key = str(target.resolve())
        prior = self.db.execute("SELECT at FROM maintenance WHERE name=?", (key,)).fetchone()
        now = time.time()
        if prior and now-prior[0] < 60:
            return
        referenced = {p["file"] for day in manifest["partitions"] for p in day["parts"]}
        for path in parts.iterdir():
            if path.name not in referenced and re.fullmatch(r"[a-f0-9]{64}\.(json(\.gz)?|tmp)", path.name) and path.stat().st_mtime < now-3600:
                try:
                    path.unlink()
                except PermissionError:
                    pass  # a Windows HTTP reader can finish; retry next pass
        with self.db:
            self.db.execute("INSERT OR REPLACE INTO maintenance VALUES(?,?)", (key, now))

    def inspect(self, executable, market, at, config=None):
        return self.inspect_many(executable, [(market, at)], config)[0]

    def _scan(self, first, last, needles, visit, stops):
        """Forward pass over frames first..last of the journal. A frame whose
        line holds none of `needles` (b'"id":"..."' / b'"ref":"..."' exactly as
        Go writes them) is skipped unparsed; the rest are checksummed and
        handed to visit(seq, records). visit(seq, None) runs before every
        process boundary frame (run/run_stop), and each stops[seq]() after
        frame seq. Skipping can only save a parse, never hide a match.
        """
        import re
        pattern = re.compile(rb'"(?:id|ref)":"(?:[^"\\]|\\.)*"')
        runs = {s for (s,) in self.db.execute("SELECT seq FROM runs WHERE seq BETWEEN ? AND ?", (first, last))}
        for seq, _, raw in self._lines(first, last):
            if seq in runs:
                visit(seq, None)
            if needles:
                if len(needles) <= 16:
                    hit = any(n in raw for n in needles)
                else:
                    hit = not needles.isdisjoint(pattern.findall(raw))
                if hit:
                    visit(seq, self._records(seq, raw))
            for stop in stops.get(seq, ()):
                stop()

    def inspect_many(self, executable, requests, config=None):
        """Point-in-time all-book/complement/weight/depth inspection of each
        (market, at): the latest observations since the last process boundary
        at or before `at`, never a future record. Read from the journal in two
        forward passes shared by every request (quotes, then the depth and
        fixtures they name), so a backtest's many inspections cost one scan.

        Selection matches the v1 SQL over every record exactly: per venue the
        last quote/withdraw (a withdraw drops the venue); a later heartbeat
        (`seen`) advances that quote's observed time only; per leg ref the
        last depth of (venue, ref); per fixture its last fixture record.
        """
        plans = []
        for market, at in requests:
            last = self.db.execute("SELECT seq FROM frames WHERE ts<=? ORDER BY ts DESC,seq DESC LIMIT 1", (at,)).fetchone()
            if last is None:
                plans.append(None)
                continue
            last = last[0]
            boundary = self.db.execute("SELECT coalesce(max(seq),0) FROM runs WHERE seq<=?", (last,)).fetchone()[0]
            plans.append({"market": market, "at": at, "last": last, "boundary": boundary})
        live = [p for p in plans if p]
        if live:
            first, final = min(p["boundary"] for p in live), max(p["last"] for p in live)
            # Pass 1: each market's latest quote/withdraw per venue + heartbeat.
            markets = {p["market"] for p in live}
            latest = {}  # market -> venue -> [kind, at, data, seen_at]

            def quotes(seq, records):
                if records is None:
                    latest.clear()
                    return
                for r in records:
                    if r.get("id") not in markets:
                        continue
                    kind = r["kind"]
                    if kind in ("quote", "withdraw"):
                        latest.setdefault(r["id"], {})[r.get("venue")] = [kind, r["at"], r.get("data"), None]
                    elif kind == "seen":
                        held = latest.get(r["id"], {}).get(r.get("venue"))
                        if held:
                            held[3] = r["at"]
            stops = {}
            for p in live:
                def snap(p=p):
                    p["venues"] = {v: list(x) for v, x in latest.get(p["market"], {}).items()}
                stops.setdefault(p["last"], []).append(snap)
            self._scan(first, final, {n for m in markets for n in needles("id", m)}, quotes, stops)
            # Pass 2: the depth each quote's legs name, and the quotes' fixtures.
            refs, fids = set(), set()
            for p in live:
                for venue, (kind, _, value, _) in p["venues"].items():
                    if kind == "quote":
                        fids.add(value["fixture"])
                        refs.update((venue, leg["ref"]) for leg in value.get("legs", []) if leg.get("ref"))
            depths, fixtures = {}, {}

            def books(seq, records):
                if records is None:
                    depths.clear()
                    fixtures.clear()
                    return
                for r in records:
                    if r["kind"] == "depth":
                        key = (r.get("venue"), (r.get("data") or {}).get("ref"))
                        if key in refs:
                            depths[key] = (r.get("id"), r["at"], r["data"])
                    elif r["kind"] == "fixture" and r.get("id") in fids:
                        fixtures[r["id"]] = (r["at"], r["data"])
            stops = {}
            for p in live:
                def snap2(p=p):
                    p["depths"], p["fixtures"] = dict(depths), dict(fixtures)
                stops.setdefault(p["last"], []).append(snap2)
            self._scan(first, final, {n for _, ref in refs for n in needles("ref", ref)} | {n for f in fids for n in needles("id", f)}, books, stops)
        responses = []
        for p in plans:
            if p is None:
                responses.append({"found": False})
                continue
            responses.append(self._inspect_plan(executable, p, config))
        return responses

    def _inspect_plan(self, executable, p, config):
        market, at, last = p["market"], p["at"], p["last"]
        # Quote and seen are distinct: a heartbeat advances observation time,
        # never resurrects a withdrawn quote or replaces its prices.
        records, fids = [], []
        for venue in sorted(p["venues"], key=lambda v: (v is not None, v)):
            kind, observed, value, seen_at = p["venues"][venue]
            if kind == "withdraw":
                continue
            value = json.loads(json.dumps(value))
            if value["fixture"] not in fids:
                fids.append(value["fixture"])
            if seen_at and epoch(seen_at) > epoch(value["observed"]):
                value["observed"] = seen_at
            records.append({"kind": kind, "id": market, "venue": venue, "at": observed, "data": value})
            for leg in value.get("legs", []):
                if not leg.get("ref"):
                    continue
                depth = p["depths"].get((venue, leg["ref"]))
                if depth:
                    records.append({"kind": "depth", "id": depth[0], "venue": venue, "at": depth[1], "data": json.loads(json.dumps(depth[2]))})
        fixtures = [{"kind": "fixture", "id": fid, "at": p["fixtures"][fid][0], "data": p["fixtures"][fid][1]}
                    for fid in fids if fid in p["fixtures"]]
        records = fixtures + records
        # Adopt the contemporaneous recorded model unless explicitly overridden.
        run = self.db.execute("SELECT config FROM runs WHERE kind='run' AND seq<=? ORDER BY seq DESC LIMIT 1", (last,)).fetchone()
        recorded = json.loads(run[0]) if run and run[0] else None
        available = self.db.execute("SELECT at FROM frames WHERE seq=?", (last,)).fetchone()[0]
        state = {"records": records, "seq": last, "at": available}
        if recorded:
            state.update(version=1, config=recorded)
        with NativeReplay(executable, state, config) as replay:
            response = replay.call(op="inspect", market=market, at=datetime.fromtimestamp(at, timezone.utc).isoformat())
        if response["found"]:
            detail = response["detail"]
            for fair in [detail["fair"], *detail["by_venue"].values()]:
                fair["sources"] = fair.get("sources") or []
                totals = [sum(s["weight"][side] for s in fair["sources"]) for side in range(2)]
                for source in fair["sources"]:
                    source["share"] = [source["weight"][side]/totals[side] if totals[side] else 0 for side in range(2)]
        response.update(sequence=last, requested_at=at)
        return response
