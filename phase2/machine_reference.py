"""Qualify CAD references whose geometric and rule evidence can be reproduced."""

import gzip
import io
import json
import math
from hashlib import sha256

from psycopg.types.json import Jsonb

from phase1.catalog import rebuild_baselines
from phase1.storage import FEATURE_VERSION, MACHINE_APPROVAL_PREFIX, PIPELINE_VERSION
from phase2.acceptance import bounds, finite_number, report_alerts, rows

MAX_GEOMETRY_BYTES = 16 * 1024**2
GEOMETRY_TOLERANCE_MM = 0.01
EXPECTED_RULES = {"frame", "paper", "scale", "layers", "title", "text_overlap", "leader_crossing", "outside_frame"}


def positive(value):
    return finite_number(value) and value > 0


def rectangular_xy_outline(entity, dimensions):
    if not entity.get("closed") or entity.get("kind") not in ("LWPOLYLINE", "POLYLINE") or entity.get("viewport"):
        return False
    x0, y0, x1, y1 = bounds(entity["bounds"])
    expected = dimensions[:2]
    epsilon = GEOMETRY_TOLERANCE_MM
    if not all(abs(a - b) <= epsilon for a, b in zip([x1 - x0, y1 - y0], expected, strict=True)):
        return False
    corners = [(x0, y0), (x1, y0), (x1, y1), (x0, y1)]
    segments = entity.get("segments")
    if not isinstance(segments, list) or len(segments) != 4:
        return False

    def corner(point):
        if not isinstance(point, list) or len(point) != 2 or not all(finite_number(v) for v in point):
            return None
        for index, (x, y) in enumerate(corners):
            if abs(x - point[0]) <= epsilon and abs(y - point[1]) <= epsilon:
                return index
        return None

    edges = set()
    for segment in segments:
        if not isinstance(segment, list) or len(segment) != 2:
            return False
        a, b = map(corner, segment)
        if a is None or b is None:
            return False
        edges.add(tuple(sorted((a, b))))
    return edges == {(0, 1), (1, 2), (2, 3), (0, 3)}


def geometry_bytes(objects, customer, asset):
    digest, key, size = (asset[k] for k in ("sha256", "key", "bytes"))
    namespace = sha256(customer.encode()).hexdigest()[:32]
    prefix = f"{namespace}/{digest[:2]}/{digest}"
    if (not isinstance(digest, str) or len(digest) != 64 or not all(c in "0123456789abcdef" for c in digest)
            or key not in (prefix + ".json", prefix + ".json.gz")
            or type(size) is not int or not 0 < size <= MAX_GEOMETRY_BYTES):
        raise ValueError("Geometry asset falls outside the machine verifier's type or size scope")
    result = objects.client.get_object(Bucket=objects.bucket, Key=key)
    with result["Body"] as stream:
        raw = stream.read(size + 1)
    if len(raw) != size or sha256(raw).hexdigest() != digest:
        raise ValueError("Geometry object checksum mismatch")
    if key.endswith(".gz"):
        with gzip.GzipFile(fileobj=io.BytesIO(raw)) as stream:
            raw = stream.read(MAX_GEOMETRY_BYTES + 1)
        if len(raw) > MAX_GEOMETRY_BYTES:
            raise ValueError("Decoded geometry exceeds the machine verifier's scope")
    return raw


def geometry_document(objects, customer, asset):
    try:
        return json.loads(geometry_bytes(objects, customer, asset))
    except (UnicodeError, json.JSONDecodeError, RecursionError) as error:
        raise ValueError("Invalid CAD geometry JSON") from error


def verify_record(drawing, report, policy_hash, objects, customer, outline_layer):
    measurements = drawing["measurements"]
    dimensions, volume = measurements.get("dimensions_mm"), measurements.get("volume_mm3")
    if (drawing["unit_kind"] != "part" or measurements.get("solid_instances") != 1
            or not isinstance(dimensions, list) or len(dimensions) != 3 or not all(positive(v) for v in dimensions)
            or not positive(volume) or not math.isclose(volume, math.prod(dimensions), rel_tol=1e-6)):
        raise ValueError("STEP must contain one solid filling its axis-aligned bounds")
    assets = drawing["assets"]
    layouts = rows(assets.get("layouts"), "catalog layouts")
    if (len(layouts) != 1 or layouts[0].get("layout") != "Model" or layouts[0].get("units") != 4
            or layouts[0].get("flags") or assets.get("unrendered_layouts")):
        raise ValueError("The supported reference profile is a complete millimetre Model layout")
    geometry = layouts[0]["geometry"]
    if (report.get("policy_sha256") != policy_hash or report.get("score", {}).get("assessment") != "scored"
            or report_alerts(report, report["vision"]) or report.get("unrendered_layouts") != []):
        raise ValueError("A defect-free, evidence-complete review under the selected policy is required")
    summary = report["drawing"]
    if (summary["id"] != drawing["id"] or report.get("customer") != customer
            or summary.get("feature_version") != FEATURE_VERSION or summary.get("pipeline_version") != PIPELINE_VERSION
            or any(summary[f"{source}_sha256"] != drawing[f"{source}_sha256"] for source in ("step", "dwg"))):
        raise ValueError("The review did not use the current source files")
    if any(assets.get(source, {}).get("sha256") != drawing[f"{source}_sha256"] for source in ("step", "dwg")):
        raise ValueError("The catalog source identities are inconsistent")
    coverage = rows(report["coverage"], "rule coverage")
    checks = rows(report["checks"], "rule checks")
    if (len(coverage) != 1 or coverage[0]["geometry_sha256"] != geometry["sha256"]
            or len(checks) != len(EXPECTED_RULES) or {c["rule"] for c in checks} != EXPECTED_RULES
            or any(c["layout"] != "Model" or c["outcome"] not in ("pass", "not_applicable") for c in checks)):
        raise ValueError("The current layout is missing valid rule evidence")
    if not {c["rule"] for c in checks if c["outcome"] == "pass"} >= {"text_overlap", "leader_crossing"}:
        raise ValueError("Core geometry checks must pass")
    document = geometry_document(objects, customer, geometry)
    outlines = [entity for entity in rows(document.get("entities"), "drawing entities")
                if entity.get("layer", "").casefold() == outline_layer.casefold()]
    if (document.get("name") != "Model" or len(outlines) != 1
            or not rectangular_xy_outline(outlines[0], dimensions)):
        raise ValueError("The designated DWG outline does not match the STEP XY projection")
    return {"method": "xy-box-and-rules-v1", "policy_sha256": policy_hash,
            "step_sha256": drawing["step_sha256"], "dwg_sha256": drawing["dwg_sha256"],
            "geometry_sha256": geometry["sha256"], "outline_layer": outline_layer,
            "outline_bounds_mm": outlines[0]["bounds"], "step_dimensions_mm": dimensions,
            "step_volume_mm3": volume, "engine_version": report["engine_version"]}


def approval_ref(evidence):
    payload = json.dumps(evidence, sort_keys=True, separators=(",", ":"), allow_nan=False).encode()
    return MACHINE_APPROVAL_PREFIX + sha256(payload).hexdigest()


def qualify(conn, objects, customer: str, drawing_id: int, policy_hash: str, outline_layer: str):
    if not outline_layer.strip():
        raise ValueError("A designated CAD outline layer is required")
    with conn.transaction():
        unit = conn.execute("""SELECT u.id FROM dwg_drawings d JOIN cad_units u ON u.id=d.unit_id
            WHERE d.id=%s AND u.customer=%s FOR UPDATE OF u""", (drawing_id, customer)).fetchone()
        if not unit:
            raise ValueError("No drawing for the selected customer")
        drawing = conn.execute("""SELECT d.id,d.review_status,d.approval_ref,d.assets,d.dwg_sha256,
            d.pipeline_version,u.feature_version,u.measurements,u.step_sha256,u.unit_kind FROM dwg_drawings d JOIN cad_units u ON u.id=d.unit_id
            WHERE d.id=%s AND d.unit_id=%s FOR UPDATE OF d""", (drawing_id, unit["id"])).fetchone()
        if not drawing:
            raise ValueError("No drawing for the selected customer")
        if drawing["pipeline_version"] != PIPELINE_VERSION or drawing["feature_version"] != FEATURE_VERSION:
            raise ValueError("Import the drawing with the current pipeline and feature versions")
        previous = drawing["approval_ref"] or ""
        if drawing["review_status"] == "rejected" or (drawing["review_status"] == "approved" and not previous.startswith(MACHINE_APPROVAL_PREFIX)):
            raise ValueError("This drawing already has a separate approval decision")
        review = conn.execute("""SELECT id,report FROM phase2_reviews
            WHERE customer=%s AND drawing_id=%s AND status IN ('complete','partial') AND report IS NOT NULL
            ORDER BY id DESC LIMIT 1""", (customer, drawing_id)).fetchone()
        if not review:
            raise ValueError("Run a review before verifying a reference")
        evidence = verify_record(drawing, review["report"], policy_hash, objects, customer, outline_layer)
        evidence.update(review_id=review["id"], drawing_id=drawing_id)
        approval = approval_ref(evidence)
        conn.execute("""UPDATE dwg_drawings SET review_status='approved', approval_ref=%s,
            assets=jsonb_set(assets, '{machine_reference}', %s) WHERE id=%s""",
                     (approval, Jsonb(evidence), drawing_id))
        baselines = rebuild_baselines(conn, customer, "approved", policy_sha256=policy_hash)
    return {"drawing_id": drawing_id, "approval_ref": approval, "evidence": evidence, "baselines_refreshed": len(baselines)}


def audit_baselines(conn, customer: str, policy_sha256: str | None = None):
    with conn.transaction():
        conn.execute("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ, READ ONLY")
        params = (customer, FEATURE_VERSION, PIPELINE_VERSION)
        sources = conn.execute("""SELECT d.id,d.drawing_no,d.approval_ref,d.assets,d.dwg_sha256,d.metrics,
            u.unit_no,u.unit_kind,u.size_bucket,u.step_sha256 FROM dwg_drawings d JOIN cad_units u ON u.id=d.unit_id
            WHERE u.customer=%s AND d.review_status='approved' AND u.feature_version=%s AND d.pipeline_version=%s
                AND length(btrim(d.approval_ref)) > 0
            ORDER BY d.ingested_at DESC,d.id DESC""", params).fetchall()
        baselines = conn.execute("""SELECT unit_kind,size_bucket,metric,sample_count,group_count,minimum,p10,p90,maximum,policy_sha256
            FROM oem_baselines WHERE customer=%s AND scope='approved' AND feature_version=%s AND pipeline_version=%s""",
                                 params).fetchall()
    contexts = {row["policy_sha256"] for row in baselines}
    if policy_sha256 is None and len(contexts) == 1:
        policy_sha256, = contexts
    latest, sources_count, problems = {}, 0, []
    if baselines and contexts != {policy_sha256}:
        problems.append("baseline_policy_mismatch")
    for drawing in sources:
        machine = (drawing["approval_ref"] or "").startswith(MACHINE_APPROVAL_PREFIX)
        if machine:
            proof = drawing["assets"].get("machine_reference")
            if not isinstance(proof, dict):
                problems.append("reference_proof_missing")
                continue
            if policy_sha256 is None or proof.get("policy_sha256") != policy_sha256:
                continue
            if (proof.get("drawing_id") != drawing["id"]
                    or proof.get("step_sha256") != drawing["step_sha256"] or proof.get("dwg_sha256") != drawing["dwg_sha256"]
                    or drawing["approval_ref"] != approval_ref(proof)
                    or proof.get("geometry_sha256") != drawing["assets"]["layouts"][0]["geometry"]["sha256"]):
                problems.append("reference_proof_mismatch")
                continue
            sources_count += 1
        latest.setdefault((drawing["unit_no"], drawing["drawing_no"]), drawing)
    expected, groups = {}, {}
    for source in latest.values():
        group = (source["unit_kind"], source["size_bucket"])
        groups[group] = groups.get(group, 0) + 1
        if not isinstance(source["metrics"], dict):
            raise TypeError("Catalog baseline input must be a metric object")
        for field, value in source["metrics"].items():
            if finite_number(value):
                expected.setdefault((*group, field), []).append(value)
    actual = {(row["unit_kind"], row["size_bucket"], row["metric"]): row for row in baselines}
    agreed = 0
    for key, values in expected.items():
        ordered = sorted(values)
        def percentile(p, ordered=ordered):
            rank = (len(ordered) - 1) * p
            i = int(rank)
            return ordered[i] + (rank - i) * (ordered[math.ceil(rank)] - ordered[i])

        row = actual.get(key)
        statistics = {"minimum": ordered[0], "p10": percentile(.1), "p90": percentile(.9), "maximum": ordered[-1]}
        if (row and row["sample_count"] == len(ordered) and row["group_count"] == groups[key[:2]]
                and all(math.isclose(row[field], value, rel_tol=1e-10, abs_tol=1e-10)
                        for field, value in statistics.items())):
            agreed += 1
    checked = len(expected.keys() | actual.keys())
    if agreed != checked:
        problems.append("baseline_statistics_mismatch")
    if not checked or not sources_count:
        problems.append("machine_reference_evidence_missing")
    return {"status": "fail" if problems else "pass", "machine_sources": sources_count,
            "checked": checked, "agreed": agreed, "problems": problems}
