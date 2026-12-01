import os
import time
import uuid
from datetime import datetime, timezone
from pathlib import Path

import pytest

psycopg = pytest.importorskip("psycopg")

import uploader
from fake_firmware import c5c6_line, legacy_line
from parser import parse_line
from uploader import COLUMNS, RowRejected, SetupError, StreamConfig, Uploader, to_row

NOW = datetime(2026, 10, 29, 12, 0, tzinfo=timezone.utc)
SCHEMA = Path(__file__).parent.parent / "schema.sql"


def record(line):
    return parse_line(line, NOW)


def as_dict(row):
    return dict(zip(COLUMNS, row))


# to_row (no database needed)

def test_c5c6_row():
    row = as_dict(to_row(record(c5c6_line(seq=9, csi=[1, -2, 3, 4], first_word_invalid=True)), 5))
    assert isinstance(row["ingest_id"], uuid.UUID)
    assert row["stream_id"] == 5
    assert row["csv_layout"] == 15
    assert row["packet_counter"] == 9
    assert (row["fft_gain"], row["agc_gain"]) == (32, 4)
    assert (row["rate"], row["sig_len"], row["rx_format"]) == (11, 47, 0)
    assert row["sig_mode"] is None and row["ant"] is None
    assert (row["len"], row["first_word"], row["data"]) == (4, 1, [1, -2, 3, 4])


def test_legacy_row():
    row = as_dict(to_row(record(legacy_line(seq=3)), 1))
    assert row["csv_layout"] == 25
    assert (row["sig_mode"], row["mcs"], row["secondary_channel"], row["ant"]) == (1, 6, 2, 0)
    assert row["fft_gain"] is None and row["agc_gain"] is None
    assert row["len"] == 128


def test_each_row_gets_its_own_ingest_id():
    r = record(c5c6_line())
    assert to_row(r, 1)[0] != to_row(r, 1)[0]


@pytest.mark.parametrize("line, reason", [
    (c5c6_line(mac="1a:00:00:0"), "bad mac"),
    (c5c6_line(csi=[0, 40000]), "int16"),
    (c5c6_line(csi=[0, -32769]), "int16"),
    (c5c6_line(channel=0), "channel"),
    (c5c6_line(rssi=99999), "rssi"),
    (c5c6_line(csi=[]), "empty"),
])
def test_rejects_values_the_database_would_refuse(line, reason):
    with pytest.raises(RowRejected, match=reason):
        to_row(record(line), 1)


def test_int16_limits_are_accepted():
    assert as_dict(to_row(record(c5c6_line(csi=[-32768, 32767])), 1))["data"] == [-32768, 32767]


# Against a real database. Set TEST_DATABASE_URL to a server you can create databases on;
# each test run creates and drops its own database, so nothing existing is touched.

@pytest.fixture(scope="module")
def db_url():
    admin_url = os.environ.get("TEST_DATABASE_URL")
    if not admin_url:
        pytest.skip("TEST_DATABASE_URL not set")
    if not SCHEMA.exists():
        pytest.skip("schema.sql not present")
    name = f"ingestor_test_{uuid.uuid4().hex[:8]}"
    with psycopg.connect(admin_url, autocommit=True) as conn:
        conn.execute(f"CREATE DATABASE {name}")
    url = psycopg.conninfo.make_conninfo(admin_url, dbname=name)
    with psycopg.connect(url, autocommit=True) as conn:
        conn.execute(SCHEMA.read_text())
    yield url
    with psycopg.connect(admin_url, autocommit=True) as conn:
        conn.execute(f"DROP DATABASE {name} WITH (FORCE)")


def config(**kwargs):
    defaults = dict(receiver="rx-1", receiver_chip="ESP32-S3", session_name="test")
    return StreamConfig(**(defaults | kwargs))


def fast(url, cfg, **kwargs):
    return Uploader.start(url, cfg, batch_size=50, flush_interval=0.05, backoff=(0.05,), **kwargs)


def query(url, sql, *params):
    with psycopg.connect(url) as conn:
        return conn.execute(sql, params).fetchall()


def test_uploads_both_layouts_and_closes_the_stream(db_url):
    up = fast(db_url, config(transmitter="tx-1", transmitter_chip="ESP32-S3", channel=11, bandwidth_mhz=20))
    for s in range(120):
        up(record(c5c6_line(seq=s, csi=[s, -s, 300, -300])))
    up(record(legacy_line(seq=500)))
    up.close()

    assert up.uploaded == 121 and up.rejected == 0
    rows = query(db_url, "SELECT packet_counter, csv_layout, data FROM csi_samples "
                         "WHERE stream_id = %s ORDER BY packet_counter", up.stream_id)
    assert len(rows) == 121
    assert rows[7] == (7, 15, [7, -7, 300, -300])
    assert rows[-1][:2] == (500, 25)
    stream = query(db_url, "SELECT ended_at, transmitter_id, configured_channel FROM capture_streams "
                           "WHERE stream_id = %s", up.stream_id)[0]
    assert stream[0] is not None and stream[1] is not None and stream[2] == 11
    assert query(db_url, "SELECT ended_at FROM recording_sessions WHERE session_id = %s",
                 up.session_id)[0][0] is not None


def test_joining_a_session_reuses_devices_and_leaves_the_session_open(db_url):
    first = fast(db_url, config(receiver="rx-join"))
    first.close()
    query(db_url, "UPDATE recording_sessions SET ended_at = NULL WHERE session_id = %s RETURNING 1",
          first.session_id)
    second = fast(db_url, config(receiver="rx-join", receiver_chip=None, session_name=None,
                                 session_id=first.session_id))
    second.close()
    assert second.session_id == first.session_id and second.stream_id != first.stream_id
    assert query(db_url, "SELECT count(*) FROM devices WHERE device_name = 'rx-join'")[0][0] == 1
    assert query(db_url, "SELECT ended_at FROM recording_sessions WHERE session_id = %s",
                 first.session_id)[0][0] is None


def test_new_device_needs_a_chip_model(db_url):
    with pytest.raises(SetupError, match="chip model"):
        Uploader.start(db_url, config(receiver="never-seen", receiver_chip=None))


def test_missing_session_is_a_setup_error(db_url):
    with pytest.raises(SetupError, match="doesn't exist"):
        Uploader.start(db_url, config(session_name=None, session_id=999_999))


def test_bad_connection_is_a_setup_error():
    with pytest.raises(SetupError, match="connect"):
        Uploader.start("postgresql://nobody@127.0.0.1:1/none", config())


def test_one_bad_row_costs_only_itself(db_url, monkeypatch):
    # Let a bad MAC past to_row, so the database is what refuses it
    monkeypatch.setattr(uploader, "MAC_RE", type("AnyMac", (), {"match": staticmethod(lambda s: True)}))
    up = fast(db_url, config())
    for s in range(100):
        up(record(c5c6_line(seq=s, mac="zz:zz:zz:zz:zz:zz" if s == 37 else "1a:00:00:00:00:00")))
    up.close()
    assert (up.uploaded, up.rejected_by_db) == (99, 1)
    seqs = [r[0] for r in query(db_url, "SELECT packet_counter FROM csi_samples WHERE stream_id = %s",
                                up.stream_id)]
    assert sorted(seqs) == [s for s in range(100) if s != 37]


def test_rejected_records_are_counted_not_uploaded(db_url):
    up = fast(db_url, config())
    up(record(c5c6_line(seq=1, csi=[0, 99999])))
    up(record(c5c6_line(seq=2)))
    up.close()
    assert (up.uploaded, up.rejected) == (1, 1)


def test_rows_are_kept_through_an_outage_and_not_duplicated(db_url):
    up = fast(db_url, config())
    up.url = "postgresql://nobody@127.0.0.1:1/none"  # every reconnect fails until this is restored
    up._drop_connection()
    for s in range(80):
        up(record(c5c6_line(seq=s)))
    deadline = time.monotonic() + 5
    while up.upload_failures < 2 and time.monotonic() < deadline:
        time.sleep(0.02)
    assert up.upload_failures >= 2 and up.uploaded == 0

    up.url = db_url
    up.close()
    assert up.uploaded == 80
    assert query(db_url, "SELECT count(*) FROM csi_samples WHERE stream_id = %s", up.stream_id)[0][0] == 80


def test_resending_a_batch_inserts_nothing_new(db_url):
    up = fast(db_url, config())
    rows = [to_row(record(c5c6_line(seq=s)), up.stream_id) for s in range(10)]
    up._insert(rows)
    up._insert(rows)  # e.g. the connection dropped after the commit but before we heard back
    up.close()
    assert query(db_url, "SELECT count(*) FROM csi_samples WHERE stream_id = %s", up.stream_id)[0][0] == 10


def test_gives_up_after_close_timeout(db_url):
    up = fast(db_url, config())
    up.url = "postgresql://nobody@127.0.0.1:1/none"
    up._drop_connection()
    up(record(c5c6_line(seq=1)))
    up.close(timeout=0.2)
    assert up.uploaded == 0 and "pending=1" in up.summary()
