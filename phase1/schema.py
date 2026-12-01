"""Schema for the local Phase 1 catalog."""


def init_schema(conn):
    with conn.transaction():
        conn.execute("SELECT pg_advisory_xact_lock(7634701501)")
        conn.execute("""
            CREATE EXTENSION IF NOT EXISTS vector;

            CREATE TABLE IF NOT EXISTS cad_units (
                id bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
                customer text NOT NULL,
                unit_no text NOT NULL,
                unit_kind text NOT NULL,
                revision text NOT NULL,
                step_sha256 text NOT NULL CHECK (length(step_sha256) = 64),
                step_object_key text NOT NULL,
                source_ref text NOT NULL,
                measurements jsonb NOT NULL,
                feature_version smallint NOT NULL,
                features vector(8) NOT NULL,
                missing_features jsonb NOT NULL,
                size_bucket text NOT NULL,
                UNIQUE (customer, unit_no, revision, step_sha256, feature_version)
            );

            CREATE TABLE IF NOT EXISTS dwg_drawings (
                id bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
                unit_id bigint NOT NULL REFERENCES cad_units(id),
                drawing_no text NOT NULL,
                revision text NOT NULL,
                dwg_sha256 text NOT NULL CHECK (length(dwg_sha256) = 64),
                source_ref text NOT NULL,
                pipeline_version smallint NOT NULL,
                review_status text NOT NULL CHECK (review_status IN ('pilot', 'pending', 'approved', 'rejected')),
                approval_ref text,
                metrics jsonb NOT NULL,
                assets jsonb NOT NULL,
                ingested_at timestamptz NOT NULL DEFAULT now(),
                CHECK (review_status <> 'approved' OR coalesce(length(btrim(approval_ref)), 0) > 0),
                UNIQUE (unit_id, drawing_no, revision, dwg_sha256, pipeline_version)
            );

            CREATE TABLE IF NOT EXISTS dwg_slices (
                drawing_id bigint NOT NULL REFERENCES dwg_drawings(id) ON DELETE CASCADE,
                layout text NOT NULL,
                filename text NOT NULL,
                level text NOT NULL CHECK (level IN ('whole', 'view', 'detail')),
                object_key text NOT NULL,
                width integer NOT NULL CHECK (width > 0),
                height integer NOT NULL CHECK (height > 0),
                mapping jsonb NOT NULL,
                PRIMARY KEY (drawing_id, layout, filename)
            );

            CREATE TABLE IF NOT EXISTS oem_baselines (
                customer text NOT NULL,
                unit_kind text NOT NULL,
                size_bucket text NOT NULL,
                scope text NOT NULL CHECK (scope IN ('pilot', 'approved')),
                feature_version smallint NOT NULL,
                pipeline_version smallint NOT NULL,
                metric text NOT NULL,
                sample_count integer NOT NULL CHECK (sample_count > 0),
                group_count integer NOT NULL CHECK (group_count >= sample_count),
                minimum double precision NOT NULL,
                p10 double precision NOT NULL,
                p90 double precision NOT NULL,
                maximum double precision NOT NULL,
                computed_at timestamptz NOT NULL DEFAULT now(),
                CHECK (minimum <= p10 AND p10 <= p90 AND p90 <= maximum),
                PRIMARY KEY (customer, unit_kind, size_bucket, scope, feature_version, pipeline_version, metric)
            );

            ALTER TABLE oem_baselines ADD COLUMN IF NOT EXISTS policy_sha256 text;

            CREATE INDEX IF NOT EXISTS cad_units_customer_version ON cad_units (customer, feature_version, unit_kind);
            CREATE INDEX IF NOT EXISTS dwg_drawings_unit_status ON dwg_drawings (unit_id, review_status, pipeline_version);
            """)
