# Batches parsed CSI records and inserts them into Postgres (see schema.sql)
import logging
import re
import subprocess
import threading
import time
import uuid
from collections import deque
from dataclasses import dataclass
from itertools import islice
from pathlib import Path

import psycopg

from record import CsiRecord

log = logging.getLogger(__name__)

BATCH_SIZE = 200             # rows per INSERT; ~2 s of data at 100 packets/s
FLUSH_INTERVAL_S = 2.0       # flush a partial batch after this long, so quiet periods still upload
MAX_PENDING = 60_000         # rows held while the database is unreachable: ~10 min at 100/s
RETRY_BACKOFF_S = (1, 2, 5, 10, 30)
CLOSE_TIMEOUT_S = 30.0       # how long close() keeps retrying before giving up on unsent rows
CONNECT_TIMEOUT_S = 10

# Fields only the 25-column (legacy) layout has. The 15-column layout has fft_gain/agc_gain instead.
LEGACY_ONLY = (
    "sig_mode", "mcs", "bandwidth", "smoothing", "not_sounding", "aggregation",
    "stbc", "fec_coding", "sgi", "ampdu_cnt", "secondary_channel", "ant",
)
COLUMNS = (
    "ingest_id", "stream_id", "received_at", "csv_layout", "packet_counter", "mac",
    "rssi", "rate", *LEGACY_ONLY, "noise_floor", "fft_gain", "agc_gain", "channel",
    "local_timestamp", "sig_len", "rx_format", "len", "first_word", "data",
)
INSERT_SQL = (
    f"INSERT INTO public.csi_samples ({', '.join(COLUMNS)}) "
    f"VALUES ({', '.join(['%s'] * (len(COLUMNS) - 1))}, %s::smallint[]) "
    "ON CONFLICT (ingest_id) DO NOTHING"
)

MAC_RE = re.compile(r"^[0-9a-fA-F]{2}(:[0-9a-fA-F]{2}){5}$")
INT16 = (-(2**15), 2**15 - 1)
INT32 = (-(2**31), 2**31 - 1)

Row = tuple


class RowRejected(ValueError):
    """A record that the database would refuse. Caught before insert so it can't fail a batch."""


class SetupError(Exception):
    """The uploader couldn't connect or register its device/session/stream rows."""


@dataclass(frozen=True)
class StreamConfig:
    """What this run of the ingestor is recording. Comes from the command line."""
    receiver: str                       # devices.device_name
    receiver_chip: str | None = None    # only needed the first time a device is seen
    transmitter: str | None = None
    transmitter_chip: str | None = None
    session_name: str | None = None     # start a new session...
    session_id: int | None = None       # ...or add this stream to an existing one
    location: str | None = None
    notes: str | None = None
    serial_port: str | None = None
    baud_rate: int | None = None
    firmware_version: str | None = None
    channel: int | None = None
    bandwidth_mhz: int | None = None
    packet_rate_hz: float | None = None
    network: str | None = None


def _check_range(name: str, value: int | None, lo: int, hi: int) -> None:
    if value is not None and not lo <= value <= hi:
        raise RowRejected(f"{name}={value} out of range")


def to_row(record: CsiRecord, stream_id: int) -> Row:
    """Map a record onto csi_samples' columns, rejecting anything the schema's constraints would.

    The parser already guarantees the shape of the line; this checks the values it doesn't.
    """
    extra = record.extra
    layout = 15 if record.fft_gain is not None else 25
    if layout == 25 and any(extra.get(k) is None for k in LEGACY_ONLY):
        raise RowRejected("legacy layout missing fields")
    if not MAC_RE.match(record.mac):
        raise RowRejected(f"bad mac {record.mac!r}")
    if not record.csi:
        raise RowRejected("empty csi")
    if min(record.csi) < INT16[0] or max(record.csi) > INT16[1]:
        raise RowRejected("csi value out of int16 range")
    if record.channel <= 0:
        raise RowRejected(f"channel={record.channel}")
    if extra.get("sig_len", 0) < 0:
        raise RowRejected(f"sig_len={extra['sig_len']}")
    for name in ("rssi", "noise_floor", "channel"):
        _check_range(name, getattr(record, name), *INT16)
    for name in ("rate", "rx_format", "sig_len", *LEGACY_ONLY):
        _check_range(name, extra.get(name), *INT32)
    for name in ("fft_gain", "agc_gain"):
        _check_range(name, getattr(record, name), *INT32)

    legacy = tuple(extra.get(k) if layout == 25 else None for k in LEGACY_ONLY)
    return (
        uuid.uuid4(), stream_id, record.received_at, layout, record.seq, record.mac,
        record.rssi, extra.get("rate"), *legacy, record.noise_floor,
        record.fft_gain, record.agc_gain, record.channel, record.local_timestamp,
        extra.get("sig_len"), extra.get("rx_format"), len(record.csi),
        int(record.first_word_invalid), record.csi,
    )


def ingestor_version() -> str | None:
    """Short git commit of the ingestor code, if it's running from a checkout."""
    try:
        out = subprocess.run(
            ["git", "describe", "--always", "--dirty"], cwd=Path(__file__).parent,
            capture_output=True, text=True, timeout=5, check=True,
        )
        return out.stdout.strip() or None
    except (OSError, subprocess.SubprocessError):
        return None


def _device_id(cur: psycopg.Cursor, name: str, chip: str | None) -> int:
    cur.execute("SELECT device_id, chip_model FROM public.devices WHERE device_name = %s", (name,))
    if row := cur.fetchone():
        if chip and chip != row[1]:
            log.warning("device %r is registered as %s, not %s; keeping %s", name, row[1], chip, row[1])
        return row[0]
    if not chip:
        raise SetupError(f"device {name!r} isn't in the database yet; pass its chip model to register it")
    cur.execute(
        "INSERT INTO public.devices (device_name, chip_model) VALUES (%s, %s) "
        "ON CONFLICT (device_name) DO NOTHING RETURNING device_id",
        (name, chip),
    )
    if row := cur.fetchone():
        log.info("registered device %r (%s)", name, chip)
        return row[0]
    return _device_id(cur, name, None)  # another ingestor registered it at the same moment


def open_stream(conn: psycopg.Connection, cfg: StreamConfig) -> tuple[int, int, bool]:
    """Create (or look up) the device and session rows, and start a new capture stream.

    Returns (stream_id, session_id, whether this call created the session).
    """
    with conn.transaction(), conn.cursor() as cur:
        receiver_id = _device_id(cur, cfg.receiver, cfg.receiver_chip)
        transmitter_id = _device_id(cur, cfg.transmitter, cfg.transmitter_chip) if cfg.transmitter else None

        if cfg.session_id is not None:
            cur.execute("SELECT ended_at FROM public.recording_sessions WHERE session_id = %s", (cfg.session_id,))
            row = cur.fetchone()
            if row is None:
                raise SetupError(f"session {cfg.session_id} doesn't exist")
            if row[0] is not None:
                log.warning("session %d already ended at %s; adding a stream to it anyway", cfg.session_id, row[0])
            session_id, created = cfg.session_id, False
        else:
            cur.execute(
                "INSERT INTO public.recording_sessions (session_name, location_label, notes) "
                "VALUES (%s, %s, %s) RETURNING session_id",
                (cfg.session_name, cfg.location, cfg.notes),
            )
            session_id, created = cur.fetchone()[0], True

        cur.execute(
            "INSERT INTO public.capture_streams (session_id, receiver_id, transmitter_id, "
            "firmware_version, ingestor_version, serial_port, baud_rate, configured_packet_rate_hz, "
            "configured_channel, configured_bandwidth_mhz, network_label) "
            "VALUES (%s, %s, %s, %s, %s, %s, COALESCE(%s, 921600), %s, %s, %s, %s) RETURNING stream_id",
            (session_id, receiver_id, transmitter_id, cfg.firmware_version, ingestor_version(),
             cfg.serial_port, cfg.baud_rate, cfg.packet_rate_hz, cfg.channel, cfg.bandwidth_mhz, cfg.network),
        )
        return cur.fetchone()[0], session_id, created


class Uploader:
    """Sink for main.run(). Call it with each record; a background thread inserts them in batches.

    Records are converted to rows (and given their ingest_id) as they arrive, so a retried batch
    reuses the same IDs and ON CONFLICT drops anything that already made it in.
    """

    def __init__(self, url: str, stream_id: int, session_id: int, owns_session: bool,
                 conn: psycopg.Connection | None = None, *, batch_size: int = BATCH_SIZE,
                 flush_interval: float = FLUSH_INTERVAL_S, max_pending: int = MAX_PENDING,
                 backoff: tuple[float, ...] = RETRY_BACKOFF_S):
        self.url = url
        self.stream_id = stream_id
        self.session_id = session_id
        self.owns_session = owns_session
        self.batch_size = batch_size
        self.flush_interval = flush_interval
        self.backoff = backoff
        self._conn = conn
        self._pending: deque[Row] = deque(maxlen=max_pending)
        self._lock = threading.Condition()
        self._closing = False
        self._close_requested = threading.Event()
        self._deadline = float("inf")  # set by close(); the worker gives up retrying after it

        self.uploaded = 0
        self.rejected = 0          # caught by to_row before reaching the database
        self.rejected_by_db = 0    # refused by the database even so; isolated by splitting the batch
        self.upload_failures = 0   # batches that failed for connection/server reasons and were kept
        self.overflow = 0          # rows dropped because the database was down too long

        self._worker = threading.Thread(target=self._run, name="uploader", daemon=True)
        self._worker.start()

    @classmethod
    def start(cls, url: str, cfg: StreamConfig, **kwargs) -> "Uploader":
        try:
            conn = psycopg.connect(url, autocommit=True, connect_timeout=CONNECT_TIMEOUT_S)
        except psycopg.Error as e:
            raise SetupError(f"can't connect to the database: {e}") from e
        try:
            stream_id, session_id, created = open_stream(conn, cfg)
        except psycopg.Error as e:
            conn.close()
            raise SetupError(f"can't set up the capture stream: {e}") from e
        except SetupError:
            conn.close()
            raise
        log.info("uploading to stream %d (session %d%s)", stream_id, session_id, ", new" if created else "")
        return cls(url, stream_id, session_id, created, conn, **kwargs)

    # Called from main's sink thread

    def __call__(self, record: CsiRecord) -> None:
        try:
            row = to_row(record, self.stream_id)
        except RowRejected as e:
            with self._lock:
                self.rejected += 1
            log.debug("rejected seq=%d: %s", record.seq, e)
            return
        with self._lock:
            if len(self._pending) == self._pending.maxlen:
                self.overflow += 1  # the deque drops the oldest row to make room
            self._pending.append(row)
            if len(self._pending) >= self.batch_size:
                self._lock.notify()

    def summary(self) -> str:
        with self._lock:
            return (
                f"uploaded={self.uploaded} pending={len(self._pending)} rejected={self.rejected} "
                f"rejected_by_db={self.rejected_by_db} upload_failures={self.upload_failures} "
                f"upload_overflow={self.overflow}"
            )

    def close(self, timeout: float = CLOSE_TIMEOUT_S) -> None:
        """Upload everything still pending, retrying for up to `timeout` seconds, then mark the
        stream (and the session, if this run created it) as ended."""
        with self._lock:
            self._closing = True
            self._deadline = time.monotonic() + timeout
            self._lock.notify()
        self._close_requested.set()
        self._worker.join()
        with self._lock:
            lost = len(self._pending)
        if lost:
            log.error("gave up on %d rows that couldn't be uploaded", lost)
        try:
            conn = self._connect()
            with conn.transaction(), conn.cursor() as cur:
                cur.execute("UPDATE public.capture_streams SET ended_at = clock_timestamp() "
                            "WHERE stream_id = %s", (self.stream_id,))
                if self.owns_session:
                    cur.execute("UPDATE public.recording_sessions SET ended_at = clock_timestamp() "
                                "WHERE session_id = %s", (self.session_id,))
        except psycopg.Error as e:
            log.warning("couldn't record end of stream %d: %s", self.stream_id, e)
        finally:
            if self._conn is not None:
                self._conn.close()
        log.info("uploader closed: %s", self.summary())

    # Worker thread

    def _run(self) -> None:
        failures = 0
        while True:
            with self._lock:
                if not self._closing and len(self._pending) < self.batch_size:
                    self._lock.wait(self.flush_interval)
                if not self._pending:
                    if self._closing:
                        return
                    continue
                batch = list(islice(self._pending, self.batch_size))

            try:
                inserted, refused = self._insert(batch)
            except psycopg.Error as e:
                # Connection lost, server down, schema mismatch... Keep the rows and try again.
                failures += 1
                with self._lock:
                    self.upload_failures += 1
                delay = self.backoff[min(failures, len(self.backoff)) - 1]
                log.warning("upload failed (%s: %s), retrying in %ss", type(e).__name__, e, delay)
                self._drop_connection()
                if self._close_requested.is_set():
                    remaining = self._deadline - time.monotonic()
                    if remaining <= 0:
                        return
                    time.sleep(min(delay, remaining))
                else:
                    # Not the condition variable: new records notify it, which would cut the backoff short
                    self._close_requested.wait(delay)
                continue

            failures = 0
            with self._lock:
                # Only this thread removes rows, and __call__ only appends, so the batch is still
                # at the front unless the deque overflowed and dropped some of it already.
                for row in batch:
                    if self._pending and self._pending[0] is row:
                        self._pending.popleft()
                self.uploaded += inserted
                self.rejected_by_db += refused

    def _insert(self, rows: list[Row]) -> tuple[int, int]:
        """Insert rows, returning (sent, refused). If the database refuses the batch because of
        the data, split it in half and retry each half, so one bad row costs only itself."""
        conn = self._connect()
        try:
            with conn.transaction(), conn.cursor() as cur:
                cur.executemany(INSERT_SQL, rows)
            return len(rows), 0
        except (psycopg.DataError, psycopg.IntegrityError) as e:
            if len(rows) == 1:
                log.warning("database refused row (seq=%d): %s", rows[0][COLUMNS.index("packet_counter")], e)
                return 0, 1
        mid = len(rows) // 2
        a, b = self._insert(rows[:mid]), self._insert(rows[mid:])
        return a[0] + b[0], a[1] + b[1]

    def _connect(self) -> psycopg.Connection:
        if self._conn is None or self._conn.closed:
            self._conn = psycopg.connect(self.url, autocommit=True, connect_timeout=CONNECT_TIMEOUT_S)
        return self._conn

    def _drop_connection(self) -> None:
        if self._conn is not None:
            try:
                self._conn.close()
            except psycopg.Error:
                pass
            self._conn = None
