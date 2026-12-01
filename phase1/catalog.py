"""Build per-customer reference ranges and retrieve comparable drawing versions."""

from time import perf_counter

from phase1.storage import FEATURE_VERSION, PIPELINE_VERSION


def rebuild_baselines(conn, customer: str, scope: str, *, policy_sha256: str | None = None):
    if scope not in ("approved", "pilot"):
        raise ValueError("Baseline scope must be approved or pilot")
    with conn.transaction():
        conn.execute("SELECT pg_advisory_xact_lock(hashtextextended(%s, 0))", (f"baseline:{customer}:{scope}",))
        if scope == "approved" and policy_sha256 is None:
            previous = conn.execute("""SELECT max(policy_sha256) AS policy_sha256 FROM oem_baselines
                WHERE customer=%s AND scope='approved' AND feature_version=%s AND pipeline_version=%s""",
                                    (customer, FEATURE_VERSION, PIPELINE_VERSION)).fetchone()
            policy_sha256 = previous["policy_sha256"] if previous else None
        conn.execute("""
            DELETE FROM oem_baselines WHERE customer = %s AND scope = %s
                AND feature_version = %s AND pipeline_version = %s
            """, (customer, scope, FEATURE_VERSION, PIPELINE_VERSION))
        return conn.execute("""
            WITH latest AS (
                SELECT DISTINCT ON (u.unit_no, d.drawing_no)
                    u.customer, u.unit_kind, u.size_bucket, d.metrics
                FROM dwg_drawings d JOIN cad_units u ON u.id = d.unit_id
                WHERE u.customer = %s AND d.review_status = %s
                    AND u.feature_version = %s AND d.pipeline_version = %s
                    AND (d.review_status <> 'approved' OR (length(btrim(d.approval_ref)) > 0
                        AND (NOT starts_with(d.approval_ref, 'machine-v1:')
                            OR (%s::text IS NOT NULL AND d.assets->'machine_reference' @> jsonb_build_object(
                                'policy_sha256',%s::text,'drawing_id',d.id,'step_sha256',u.step_sha256,
                                'dwg_sha256',d.dwg_sha256,'geometry_sha256',d.assets->'layouts'->0->'geometry'->>'sha256')))))
                ORDER BY u.unit_no, d.drawing_no, d.ingested_at DESC, d.id DESC
            ), coverage AS (
                SELECT unit_kind, size_bucket, count(*) AS group_count
                FROM latest GROUP BY unit_kind, size_bucket
            ), measurements AS (
                SELECT customer, unit_kind, size_bucket, entry.key AS metric,
                    (entry.value #>> '{}')::double precision AS value
                FROM latest CROSS JOIN LATERAL jsonb_each(metrics) entry
                WHERE jsonb_typeof(entry.value) = 'number'
            )
            INSERT INTO oem_baselines (
                customer, unit_kind, size_bucket, scope, feature_version, pipeline_version, metric,
                sample_count, group_count, minimum, p10, p90, maximum, policy_sha256
            )
            SELECT m.customer, m.unit_kind, m.size_bucket, %s, %s, %s, m.metric,
                count(*), c.group_count, min(m.value),
                percentile_cont(0.1) WITHIN GROUP (ORDER BY m.value),
                percentile_cont(0.9) WITHIN GROUP (ORDER BY m.value), max(m.value), %s::text
            FROM measurements m JOIN coverage c USING (unit_kind, size_bucket)
            GROUP BY m.customer, m.unit_kind, m.size_bucket, m.metric, c.group_count
            RETURNING unit_kind, size_bucket, metric, sample_count, group_count, minimum, p10, p90, maximum,
                sample_count < 3 AS needs_review
            """, (customer, scope, FEATURE_VERSION, PIPELINE_VERSION, policy_sha256, policy_sha256,
                  scope, FEATURE_VERSION, PIPELINE_VERSION, policy_sha256)).fetchall()


def retrieve(conn, customer: str, unit_id: int, scope: str):
    if scope not in ("approved", "pilot"):
        raise ValueError("Retrieval scope must be approved or pilot")
    started = perf_counter()
    result = conn.execute("""
        WITH query_unit AS (
            SELECT unit_no, unit_kind, feature_version, features FROM cad_units
            WHERE id = %s AND customer = %s
        ), candidates AS (
            SELECT DISTINCT ON (u.unit_no) u.id AS unit_id, u.unit_no, d.id AS drawing_id,
                d.drawing_no, d.revision, d.review_status, d.assets -> 'dwg' AS dwg,
                u.features <-> q.features AS distance
            FROM query_unit q JOIN cad_units u
                ON u.unit_kind = q.unit_kind AND u.feature_version = q.feature_version AND u.unit_no <> q.unit_no
            JOIN dwg_drawings d ON d.unit_id = u.id
            WHERE u.customer = %s AND d.review_status = %s AND d.pipeline_version = %s
            ORDER BY u.unit_no, d.ingested_at DESC, d.id DESC
        ), nearest AS (
            SELECT * FROM candidates ORDER BY distance, drawing_id LIMIT 3
        )
        SELECT EXISTS(SELECT 1 FROM query_unit) AS query_exists,
            coalesce((
                SELECT jsonb_agg(to_jsonb(n) || jsonb_build_object('slices', (
                    SELECT jsonb_agg(jsonb_build_object('layout', s.layout, 'level', s.level, 'key', s.object_key)
                        ORDER BY s.layout, s.level, s.filename)
                    FROM dwg_slices s WHERE s.drawing_id = n.drawing_id
                )) ORDER BY n.distance, n.drawing_id) FROM nearest n
            ), '[]'::jsonb) AS matches
        """, (unit_id, customer, customer, scope, PIPELINE_VERSION)).fetchone()
    if result is None or not result["query_exists"]:
        raise ValueError("No query unit with that id in the requested customer")
    matches = result["matches"]
    coverage = "complete" if len(matches) == 3 else "partial" if matches else "no_matches"
    return {"matches": matches, "coverage": coverage, "elapsed_ms": (perf_counter() - started) * 1000}
