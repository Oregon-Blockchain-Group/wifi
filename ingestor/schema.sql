-- Oregon Blockchain Group | Wi-Fi CSI ingestion | PostgreSQL 14+
-- Sources: https://github.com/Oregon-Blockchain-Group/wifi/blob/main/docs/wifi-data-ingestion.md
-- https://github.com/Oregon-Blockchain-Group/wifi/blob/main/docs/ingestor/ingestor.md
-- Fresh database migration. No extensions, destructive operations or AI fields.
-- Run once as a role authorized to create tables in public.
BEGIN;

CREATE TABLE public.devices (
    device_id bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    device_name text NOT NULL UNIQUE,
    chip_model text NOT NULL,
    hardware_mac macaddr,
    notes text
);

CREATE TABLE public.recording_sessions (
    session_id bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    session_name text NOT NULL,
    started_at timestamptz NOT NULL DEFAULT clock_timestamp(),
    ended_at timestamptz,
    location_label text,
    notes text,
    CHECK (ended_at IS NULL OR ended_at >= started_at)
);

-- One stream per receiver connection/boot or configuration change.
-- Open a new stream after a known receiver reboot; timestamps can also wrap.
CREATE TABLE public.capture_streams (
    stream_id bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    session_id bigint NOT NULL REFERENCES public.recording_sessions,
    receiver_id bigint NOT NULL REFERENCES public.devices,
    transmitter_id bigint REFERENCES public.devices,
    started_at timestamptz NOT NULL DEFAULT clock_timestamp(),
    ended_at timestamptz,
    firmware_version text,
    ingestor_version text,
    serial_port text,
    baud_rate integer NOT NULL DEFAULT 921600 CHECK (baud_rate > 0),
    configured_packet_rate_hz numeric CHECK (configured_packet_rate_hz > 0),
    configured_channel smallint,
    configured_bandwidth_mhz smallint CHECK (configured_bandwidth_mhz IN (20,40)),
    network_label text,
    csi_config jsonb NOT NULL DEFAULT '{}'::jsonb CHECK (jsonb_typeof(csi_config) = 'object'),
    CHECK (ended_at IS NULL OR ended_at >= started_at)
);

-- One row per valid CSI record. All documented fields in both CSV layouts.
-- id (legacy) and seq (modern) are normalized to packet_counter.
-- mac is the SENDER address, not a unique receiver ID.
-- data: signed int8 bytes packed two's-complement, imaginary then real.
-- Python: bytes(v & 0xff for v in values), after validating -128 <= v <= 127.
-- Preserve zero values and invalid first word; do not trim or normalize.
CREATE TABLE public.csi_samples (
    sample_id bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    -- Generate once in reader/parser and reuse across upload retries.
    ingest_id uuid NOT NULL UNIQUE,
    stream_id bigint NOT NULL REFERENCES public.capture_streams,
    received_at timestamptz NOT NULL, -- host wall clock at serial read, UTC-aware
    inserted_at timestamptz NOT NULL DEFAULT clock_timestamp(),
    csv_layout smallint NOT NULL CHECK (csv_layout IN (15,25)),
    type text NOT NULL DEFAULT 'CSI_DATA' CHECK (type = 'CSI_DATA'),
    packet_counter bigint NOT NULL CHECK (packet_counter >= 0),
    mac macaddr NOT NULL,
    rssi smallint NOT NULL,
    rate integer NOT NULL,
    sig_mode integer,
    mcs integer,
    bandwidth integer, -- raw firmware code, not MHz
    smoothing integer,
    not_sounding integer,
    aggregation integer,
    stbc integer,
    fec_coding integer,
    sgi integer,
    noise_floor smallint NOT NULL,
    ampdu_cnt integer,
    fft_gain integer,
    agc_gain integer,
    channel smallint NOT NULL CHECK (channel > 0),
    secondary_channel integer,
    local_timestamp bigint NOT NULL CHECK (local_timestamp BETWEEN 0 AND 4294967295),
    ant integer,
    sig_len integer NOT NULL CHECK (sig_len >= 0),
    rx_format integer NOT NULL,
    len integer NOT NULL CHECK (len > 0 AND len % 2 = 0),
    first_word smallint NOT NULL CHECK (first_word IN (0,1)),
    data bytea NOT NULL,
    CHECK (octet_length(data) = len),
    CHECK ((csv_layout = 25 AND sig_mode IS NOT NULL AND mcs IS NOT NULL
        AND bandwidth IS NOT NULL AND smoothing IS NOT NULL AND not_sounding IS NOT NULL
        AND aggregation IS NOT NULL AND stbc IS NOT NULL AND fec_coding IS NOT NULL
        AND sgi IS NOT NULL AND ampdu_cnt IS NOT NULL AND secondary_channel IS NOT NULL
        AND ant IS NOT NULL AND fft_gain IS NULL AND agc_gain IS NULL)
      OR (csv_layout = 15 AND fft_gain IS NOT NULL AND agc_gain IS NOT NULL
        AND sig_mode IS NULL AND mcs IS NULL AND bandwidth IS NULL AND smoothing IS NULL
        AND not_sounding IS NULL AND aggregation IS NULL AND stbc IS NULL
        AND fec_coding IS NULL AND sgi IS NULL AND ampdu_cnt IS NULL
        AND secondary_channel IS NULL AND ant IS NULL))
);
CREATE INDEX capture_streams_session_idx ON public.capture_streams(session_id);
CREATE INDEX csi_samples_stream_time_idx ON public.csi_samples(stream_id, received_at, sample_id);
-- Packet counters are intentionally NOT unique: wrap, reboot, duplicates, multiple receivers.

-- Optional periodic DELTA counters, not cumulative totals. No per-error raw payloads.
CREATE TABLE public.ingestion_stats (
    stats_id bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    report_id uuid NOT NULL UNIQUE,
    stream_id bigint NOT NULL REFERENCES public.capture_streams,
    interval_start timestamptz NOT NULL,
    interval_end timestamptz NOT NULL,
    records_parsed bigint NOT NULL DEFAULT 0 CHECK (records_parsed >= 0),
    malformed_lines bigint NOT NULL DEFAULT 0 CHECK (malformed_lines >= 0),
    sequence_gaps bigint NOT NULL DEFAULT 0 CHECK (sequence_gaps >= 0),
    sequence_resets bigint NOT NULL DEFAULT 0 CHECK (sequence_resets >= 0),
    queue_drops bigint NOT NULL DEFAULT 0 CHECK (queue_drops >= 0),
    upload_failures bigint NOT NULL DEFAULT 0 CHECK (upload_failures >= 0),
    upload_retries bigint NOT NULL DEFAULT 0 CHECK (upload_retries >= 0),
    records_uploaded bigint NOT NULL DEFAULT 0 CHECK (records_uploaded >= 0),
    failure_reasons jsonb NOT NULL DEFAULT '{}'::jsonb CHECK (jsonb_typeof(failure_reasons) = 'object'),
    CHECK (interval_end > interval_start)
);
CREATE INDEX ingestion_stats_stream_time_idx ON public.ingestion_stats(stream_id, interval_start);

COMMENT ON COLUMN public.csi_samples.data IS 'Original signed int8 CSI values packed as bytes, imaginary then real; no filtering.';
COMMENT ON COLUMN public.csi_samples.local_timestamp IS 'Receiver uint32 microsecond counter; wraps and resets.';
COMMENT ON COLUMN public.csi_samples.received_at IS 'Host serial-read time, not database upload time or synchronized RF arrival time.';
COMMENT ON COLUMN public.csi_samples.packet_counter IS 'Firmware id (25-column) or seq (15-column); not globally unique.';
COMMENT ON COLUMN public.csi_samples.first_word IS '1 indicates first four CSI bytes invalid; bytes retained.';

-- Decode a stored row on demand without storing a second copy of CSI.
CREATE FUNCTION public.csi_signed_values(payload bytea)
RETURNS smallint[] LANGUAGE sql IMMUTABLE STRICT PARALLEL SAFE AS $$
    SELECT ARRAY(SELECT (CASE WHEN b >= 128 THEN b - 256 ELSE b END)::smallint
      FROM (SELECT i, get_byte(payload,i) AS b
            FROM generate_series(0,octet_length(payload)-1) AS g(i)) AS bytes
      ORDER BY i);
$$;

-- Cloud deployments with public API access must explicitly authorize access.
-- Table owner / authorized direct SQL backend can ingest; no public API policies.
ALTER TABLE public.devices ENABLE ROW LEVEL SECURITY;
ALTER TABLE public.recording_sessions ENABLE ROW LEVEL SECURITY;
ALTER TABLE public.capture_streams ENABLE ROW LEVEL SECURITY;
ALTER TABLE public.csi_samples ENABLE ROW LEVEL SECURITY;
ALTER TABLE public.ingestion_stats ENABLE ROW LEVEL SECURITY;
REVOKE ALL ON public.devices, public.recording_sessions, public.capture_streams,
    public.csi_samples, public.ingestion_stats FROM PUBLIC;
-- For a separate non-owner uploader role, configure grants AND RLS policies
-- with the database administrator before using it. Do not expose DB credentials.
COMMIT;

-- Uploader contract:
-- 1. Create device, session, stream rows and obtain their IDs with RETURNING.
-- 2. Parse CSV by documented header; map id/seq to packet_counter; count to csv_layout.
-- 3. Validate signed int8 values and length, pack data, assign UUID and received_at.
-- 4. Batch parameterized INSERTs with ON CONFLICT (ingest_id) DO NOTHING.
-- 5. Retain same UUID on retries; commit before acknowledging success.
-- 6. Record monitoring deltas separately; do not infer sequence gaps across resets.
-- Example inspection (run separately):
-- SELECT sample_id, received_at, rssi, len, octet_length(data) FROM public.csi_samples ORDER BY sample_id DESC LIMIT 10;
-- SELECT public.csi_signed_values(data) FROM public.csi_samples LIMIT 1;
-- SELECT pg_total_relation_size('public.csi_samples');
