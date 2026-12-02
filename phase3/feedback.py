"""Replay rule evidence on paired revisions and export a local feedback dataset."""

import json
import subprocess
import sys
from hashlib import sha256
from math import ulp
from pathlib import Path
from tempfile import NamedTemporaryFile, TemporaryDirectory

from botocore.exceptions import BotoCoreError, ClientError
from ezdxf.enums import InsertUnits
from psycopg import Error as DatabaseError

from phase1.storage import (
    FEATURE_VERSION,
    PIPELINE_VERSION,
    Objects,
    connect,
    environment,
)
from phase2.acceptance import (
    AcceptanceParser,
    bounds,
    finite_number,
    load_document,
    nonblank,
    rows,
)
from phase2.machine_reference import (
    GEOMETRY_TOLERANCE_MM,
    geometry_bytes,
    rectangular_xy_outline,
    verify_record,
)
from phase3.assets import copy_geometry

SUPPORTED_REPAIRS = {"text_overlap", "leader_crossing", "outside_frame", "title"}
KNOWN_UNITS = {unit.value for unit in InsertUnits if unit != InsertUnits.Unitless}


def canonical(value):
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"), allow_nan=False).encode()


def fingerprint(value):
    return sha256(canonical(value)).hexdigest()


def group_split(customer, drawing_no):
    group = fingerprint([customer, drawing_no])
    split = "holdout" if int(group[:8], 16) % 5 == 0 else "train"
    return group, split


def pair_ids(manifest):
    if manifest.get("schema_version") != 1:
        raise ValueError("Expected a Phase 3 revision-pair manifest")
    pairs = []
    for item in rows(manifest.get("pairs"), "revision pairs"):
        before, after = item.get("before_review"), item.get("after_review")
        if type(before) is not int or type(after) is not int or not 0 < before < 2**63 or not 0 < after < 2**63 or before == after:
            raise ValueError("Each pair requires two distinct positive review IDs")
        pairs.append((before, after))
    if not pairs or len(set(pairs)) != len(pairs):
        raise ValueError("Supply at least one pair, with each review pair listed once")
    return sorted(pairs)


def load_revision(conn, customer, review_id, policy_hash):
    row = conn.execute("""SELECT r.id AS review_id,r.report,d.id,d.unit_id,d.drawing_no,d.revision,d.assets,
        d.dwg_sha256,d.pipeline_version,u.unit_no,u.unit_kind,u.step_sha256,u.feature_version,u.measurements,
        coalesce((SELECT jsonb_agg(s.mapping ORDER BY s.layout,s.filename) FROM dwg_slices s
                  WHERE s.drawing_id=d.id AND s.level='whole'),'[]'::jsonb) AS whole_slices
        FROM phase2_reviews r JOIN dwg_drawings d ON d.id=r.drawing_id JOIN cad_units u ON u.id=d.unit_id
        WHERE r.id=%s AND r.customer=%s AND u.customer=%s AND r.status IN ('complete','partial')""",
                       (review_id, customer, customer)).fetchone()
    if not row:
        raise ValueError("A finished review is missing for this customer")
    report = row["report"]
    drawing = report["drawing"]
    identity_fields = ("id", "unit_id", "dwg_sha256", "step_sha256", "drawing_no", "revision", "unit_no",
                       "unit_kind", "feature_version", "pipeline_version")
    if (report["customer"] != customer or report["policy_sha256"] != policy_hash
            or row["pipeline_version"] != PIPELINE_VERSION or row["feature_version"] != FEATURE_VERSION
            or any(drawing.get(field) != row[field] for field in identity_fields)
            or any(row["assets"][source]["sha256"] != row[f"{source}_sha256"] for source in ("step", "dwg"))):
        raise ValueError("The review does not match the current drawing, source assets and policy")
    row["layouts"] = checked_layouts(row, report)
    if list(row["layouts"]) == ["Model"]:
        row.update(row["layouts"]["Model"])
    return row


def same_affine(a, b):
    # Phase 2 reserializes the catalog's f64 values into the persisted report.
    return (isinstance(a, list) and isinstance(b, list) and len(a) == len(b) == 6
            and all(finite_number(x) and finite_number(y) and abs(x - y) <= max(ulp(x), ulp(y))
                    for x, y in zip(a, b, strict=True)))


def checked_layouts(row, report):
    if row["assets"].get("unrendered_layouts") != [] or report.get("unrendered_layouts") != []:
        raise ValueError("Both revisions need complete rendered layouts")
    layouts = rows(row["assets"]["layouts"], "catalog layouts")
    coverage = rows(report.get("coverage"), "report coverage")
    expected = {item["layout"]: (item.get("flags"), item["geometry"]["sha256"]) for item in layouts}
    if (not expected or len(expected) != len(layouts) or len(coverage) != len(layouts)
            or expected != {item["layout"]: (item.get("flags"), item.get("geometry_sha256")) for item in coverage}):
        raise ValueError("The report geometry is stale")
    slices = {item["layout"]: item for item in rows(row["whole_slices"], "whole slices")}
    if slices.keys() != expected.keys() or len(slices) != len(row["whole_slices"]):
        raise ValueError("Each rendered layout requires a unique whole-sheet image")
    image_fields = ("file", "level", "layout", "width", "height", "asset", "viewport", "viewport_bounds", "layout_to_model")
    reported = [item for item in rows(report["slices"], "report slices") if item["level"] == "whole"]
    matching = {item["layout"]: item for item in reported}
    if len(matching) != len(reported) or matching.keys() != slices.keys() or any(
        not same_affine(image.get("px_to_layout"), matching[name].get("px_to_layout"))
        or any(image.get(field) != matching[name].get(field) for field in image_fields)
        for name, image in slices.items()
    ):
        raise ValueError("The report does not use the current whole-layout images")
    return {item["layout"]: {"layout": item, "whole_slice": slices[item["layout"]]} for item in layouts}


def check_lineage(conn, customer, before, after):
    if (any(before[field] != after[field] for field in ("unit_no", "unit_kind", "drawing_no", "step_sha256"))
            or before["dwg_sha256"] == after["dwg_sha256"] or before["revision"] == after["revision"]):
        raise ValueError("Pair distinct revisions of the same drawing and unchanged STEP model")
    revisions = conn.execute("""SELECT d.revision FROM dwg_drawings d JOIN cad_units u ON u.id=d.unit_id
        WHERE u.customer=%s AND u.unit_no=%s AND d.drawing_no=%s AND d.revision IN (%s,%s)
          AND u.feature_version=%s AND d.pipeline_version=%s""",
        (customer, before["unit_no"], before["drawing_no"], before["revision"], after["revision"],
         FEATURE_VERSION, PIPELINE_VERSION)).fetchall()
    if len(revisions) != 2:
        raise ValueError("A revision label has multiple source versions in the current catalog")


def reference_overlap(conn, customer, before, after):
    return conn.execute("""WITH family AS (
        SELECT d.id,d.review_status FROM dwg_drawings d JOIN cad_units u ON u.id=d.unit_id
        WHERE u.customer=%s AND (d.drawing_no=%s OR u.step_sha256=%s OR d.dwg_sha256 IN (%s,%s))
    ) SELECT EXISTS (SELECT 1 FROM family WHERE review_status IN ('pilot','approved')) OR EXISTS (
        SELECT 1 FROM phase2_reviews r JOIN family f ON r.report->'benchmarks' @>
            jsonb_build_array(jsonb_build_object('drawing_id',f.id)) WHERE r.customer=%s
    ) AS present""", (customer, before["drawing_no"], before["step_sha256"], before["dwg_sha256"],
                      after["dwg_sha256"], customer)).fetchone()["present"]


def read_object(raw: bytes, purpose: str):
    try:
        value = json.loads(raw)
    except (UnicodeError, ValueError, RecursionError) as error:
        raise ValueError(f"Invalid JSON in {purpose}") from error
    if not isinstance(value, dict):
        raise TypeError(f"Expected a JSON object in {purpose}")
    return value


def run_replay(executable, path, policy, snapshots, timeout):
    path.write_bytes(canonical({"policy": policy, **snapshots}))
    try:
        result = subprocess.run([str(executable), str(path)], timeout=timeout, check=False, capture_output=True)
    except subprocess.TimeoutExpired as error:
        raise OSError(f"CAD evidence replay exceeded {timeout} seconds") from error
    if result.returncode:
        detail = result.stderr.decode("utf8", errors="replace").strip()[-512:]
        raise ValueError(f"CAD evidence replay exited with status {result.returncode}. {detail}")
    return read_object(result.stdout, "the CAD replay")


def replay(executable, policy, before, after, before_bytes, after_bytes):
    with TemporaryDirectory(prefix="phase3-feedback-") as scratch:
        folder = Path(scratch)
        snapshots = {}
        for label, row, data in (("before", before, before_bytes), ("after", after, after_bytes)):
            geometry = folder / f"{label}.json"
            geometry.write_bytes(data)
            snapshots[label] = {"layout": row["layout"], "geometry_file": str(geometry), "whole_slice": row["whole_slice"]}
        return run_replay(executable, folder / "request.json", policy, snapshots, 45)


def replay_layout(objects, customer, executable, policy, before, after):
    with TemporaryDirectory(prefix="phase3-layout-") as scratch:
        folder = Path(scratch)
        snapshots = {}
        for label, row in (("before", before), ("after", after)):
            layout = row["layout"]
            geometry = copy_geometry(objects, customer, layout["geometry"], folder / f"{label}.json")
            snapshots[label] = {"layout": layout, "geometry_file": str(geometry), "whole_slice": row["whole_slice"]}
        return run_replay(executable, folder / "request.json", policy, snapshots, 120)


def rule_findings(findings):
    return sorted([{"category": item["category"], "layout": item["layout"], "handles": item["handles"],
                    "layout_bounds": (item.get("location") or {}).get("layout_bounds"), "actual": item["actual"]}
                   for item in rows(findings, "findings") if item.get("source") == "rule"], key=canonical)


def check_replay(label, proof, row, layout=None):
    report = row["report"]
    observed = proof[label]
    checks = [c for c in report["checks"] if layout is None or c["layout"] == layout]
    findings = [f for f in report["findings"] if layout is None or f["layout"] == layout]
    if (proof["engine_version"] != report["engine_version"] or observed["checks"] != checks
            or rule_findings(observed["findings"]) != rule_findings(findings)):
        raise ValueError("Current geometry does not reproduce the original rule evidence")
    if layout is None and any(c["outcome"] not in ("pass", "fail", "not_applicable") for c in checks):
        raise ValueError("This pair has checks with missing rule evidence")


def no_residual(rule, actual):
    # A passing threshold can still allow defects. Only export when none of that rule remain.
    return actual == ({"missing": []} if rule == "title" else 0)


def verified_fixes(proof, before, after):
    check_replay("before", proof, before)
    check_replay("after", proof, after)
    before_failures = {check["rule"] for check in proof["before"]["checks"] if check["outcome"] == "fail"}
    after_passes = {check["rule"]: check["actual"] for check in proof["after"]["checks"] if check["outcome"] == "pass"}
    if (not before_failures or not before_failures.issubset(SUPPORTED_REPAIRS.intersection(after_passes))
            or not proof["changes"]):
        raise ValueError("A pair must show a supported failure resolved by a verified CAD change")
    if any(not no_residual(rule, after_passes[rule]) for rule in before_failures):
        raise ValueError("A passing rule still has residual defects")
    return located_fixes(proof, {rule: after_passes[rule] for rule in before_failures})


def located_fixes(proof, repairs):
    fixes = []
    for item in rows(proof["before"]["findings"], "replayed findings"):
        if item.get("source") != "rule" or item["category"] not in repairs:
            continue
        location = item.get("location") or {}
        if location.get("slice_id") != 0:
            raise ValueError("Every failed rule requires location evidence on the original image")
        fixes.append({"category": item["category"], "layout": item["layout"], "handles": item["handles"],
                      "layout_bounds": bounds(location.get("layout_bounds")), "pixel_bounds": bounds(location.get("pixel_bounds")),
                      "viewport": location.get("viewport"), "actual": item["actual"], "after_actual": repairs[item["category"]]})
    if {item["category"] for item in fixes} != repairs.keys():
        raise ValueError("Every failed rule requires original location evidence")
    return sorted(fixes, key=canonical)


def layout_refs(row):
    refs = []
    for name, snapshot in sorted(row["layouts"].items()):
        image = snapshot["whole_slice"]
        refs.append({"layout": name, "geometry_sha256": snapshot["layout"]["geometry"]["sha256"],
                     "whole_slice": {"sha256": image["asset"]["sha256"], "bytes": image["asset"]["bytes"],
                                     "width": image["width"], "height": image["height"], "px_to_layout": image["px_to_layout"]}})
    return refs


def provenance(row):
    refs = layout_refs(row)
    record = {"review_id": row["review_id"], "drawing_id": row["id"], "revision": row["revision"],
              "step_sha256": row["step_sha256"], "dwg_sha256": row["dwg_sha256"],
              "report_sha256": fingerprint(row["report"])}
    if len(refs) == 1 and refs[0]["layout"] == "Model":
        record.update(geometry_sha256=refs[0]["geometry_sha256"], whole_slice=refs[0]["whole_slice"])
    else:
        record["layouts"] = refs
    return record


def compare_box_revision(objects, customer, executable, policy, policy_hash, outline_layer, before, after):
    if before["layout"]["units"] != 4 or before["layout"]["flags"]:
        raise ValueError("The single-part reference profile requires a complete millimetre Model layout")
    after_proof = verify_record(after, after["report"], policy_hash, objects, customer, outline_layer)
    before_bytes = geometry_bytes(objects, customer, before["layout"]["geometry"])
    after_bytes = geometry_bytes(objects, customer, after["layout"]["geometry"])
    document = read_object(before_bytes, "the source geometry")
    outlines = [entity for entity in rows(document.get("entities"), "drawing entities")
                if entity.get("layer", "").casefold() == outline_layer.casefold()]
    if (len(outlines) != 1 or not rectangular_xy_outline(outlines[0], after_proof["step_dimensions_mm"])
            or any(abs(a - b) > GEOMETRY_TOLERANCE_MM
                   for a, b in zip(outlines[0]["bounds"], after_proof["outline_bounds_mm"], strict=True))):
        raise ValueError("The two drawings do not share the verified STEP outline and coordinate frame")
    proof = replay(executable, policy, before, after, before_bytes, after_bytes)
    fixes = verified_fixes(proof, before, after)
    return {"after_verification": after_proof, "changes": proof["changes"], "resolved_findings": fixes}


def layout_fixes(proof, layout):
    before = {c["rule"] for c in proof["before"]["checks"] if c["outcome"] == "fail"}
    cleared = {c["rule"]: c["actual"] for c in proof["after"]["checks"]
               if c["outcome"] == "pass" and c["rule"] in SUPPORTED_REPAIRS & before and no_residual(c["rule"], c["actual"])}
    if "outside_frame" in cleared:
        # A moved or resized frame cannot prove that the original outlying mark was repaired.
        frames = [next(c["actual"] for c in proof[side]["checks"] if c["rule"] == "frame") for side in ("before", "after")]
        if frames[0] != frames[1]:
            del cleared["outside_frame"]
    sample = located_fixes(proof, cleared)
    if any(item["layout"] != layout for item in sample):
        raise ValueError("Replayed finding belongs to another layout")
    return sample


def compare_sheet_revisions(objects, customer, executable, policy, policy_hash, before, after):
    if any(check["outcome"] == "fail" for check in after["report"]["checks"]):
        raise ValueError("The revised drawing still has failing rules")
    old = before["layouts"]
    new = after["layouts"]
    compared, fixes = [], []
    for name in sorted(old.keys() | new.keys()):
        if name not in old or name not in new:
            compared.append({"layout": name, "status": "added" if name in new else "removed"})
            continue
        if any(side[name]["layout"]["flags"] for side in (old, new)):
            compared.append({"layout": name, "status": "incomplete"})
            continue
        old_units, new_units = (side[name]["layout"]["units"] for side in (old, new))
        if old_units != new_units:
            compared.append({"layout": name, "status": "units_changed"})
            continue
        if type(old_units) is not int or old_units not in KNOWN_UNITS:
            compared.append({"layout": name, "status": "unknown_units"})
            continue
        proof = replay_layout(objects, customer, executable, policy, old[name], new[name])
        check_replay("before", proof, before, name)
        check_replay("after", proof, after, name)
        comparison = proof["comparison"]
        status = "comparable" if comparison["stable"] else "projection_or_anchor_changed"
        compared.append({"layout": name, "status": status, **comparison})
        if comparison["stable"] and proof["changes"]:
            fixes.extend(layout_fixes(proof, name))
    if not fixes:
        raise ValueError("No supported repair has both comparable layout evidence and zero residual defects")
    return {"after_verification": {"method": "paired-layout-evidence-v2", "policy_sha256": policy_hash,
                                   "step_sha256": before["step_sha256"]},
            "layout_comparisons": compared, "resolved_findings": fixes}


def collect_pair(conn, objects, customer, executable, policy, policy_hash, outline_layer, pair):
    before, after = (load_revision(conn, customer, review_id, policy_hash) for review_id in pair)
    check_lineage(conn, customer, before, after)
    group, split = group_split(customer, before["drawing_no"])
    if split == "holdout" and reference_overlap(conn, customer, before, after):
        raise ValueError("A holdout drawing family overlaps a current or historical reference")
    if before["unit_kind"] == "part" and all(list(row["layouts"]) == ["Model"] for row in (before, after)):
        evidence = compare_box_revision(objects, customer, executable, policy, policy_hash, outline_layer, before, after)
    else:
        evidence = compare_sheet_revisions(objects, customer, executable, policy, policy_hash, before, after)
    record = {"group": group, "split": split, "drawing_no": before["drawing_no"], "unit_no": before["unit_no"],
              "engine_version": before["report"]["engine_version"], "pipeline_version": before["pipeline_version"],
              "feature_version": before["feature_version"], "before": provenance(before), "after": provenance(after), **evidence}
    return dict(record, feedback_sha256=fingerprint(record))


def record_assets(record):
    for side in ("before", "after"):
        revision = record[side]
        yield revision["step_sha256"]
        yield revision["dwg_sha256"]
        for layout in revision.get("layouts", [revision]):
            yield layout["geometry_sha256"]
            yield layout["whole_slice"]["sha256"]


def check_isolation(records):
    seen, splits = set(), {}
    for record in records:
        edge = tuple(record[side]["drawing_id"] for side in ("before", "after"))
        if edge in seen:
            raise ValueError("Use one review pair per drawing revision edge")
        seen.add(edge)
        split = record["split"]
        for asset in record_assets(record):
            if splits.setdefault(asset, split) != split:
                raise ValueError("Identical CAD or image content appears in both dataset splits")


def export_dataset(conn, objects, customer, executable, policy_path, outline_layer, manifest_path):
    if not nonblank(customer) or not nonblank(outline_layer):
        raise ValueError("A customer and a designated outline layer are required")
    manifest, manifest_hash = load_document(manifest_path)
    policy, policy_hash = load_document(policy_path)
    with conn.transaction():
        conn.execute("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ, READ ONLY")
        records = [collect_pair(conn, objects, customer, executable, policy, policy_hash, outline_layer, pair)
                   for pair in pair_ids(manifest)]
    check_isolation(records)
    version = 2 if any("layout_comparisons" in record for record in records) else 1
    dataset = {"schema_version": version, "profile": f"machine-verified-rule-repairs-v{version}", "customer": customer,
               "manifest_sha256": manifest_hash, "policy_sha256": policy_hash, "records": records}
    return dict(dataset, dataset_sha256=fingerprint(dataset))


def publish(path, dataset):
    tmp = None
    try:
        with NamedTemporaryFile(dir=path.parent, delete=False) as stream:
            tmp = Path(stream.name)
            stream.write(canonical(dataset) + b"\n")
        tmp.replace(path)
    finally:
        if tmp is not None:
            tmp.unlink(missing_ok=True)


def main():
    parser = AcceptanceParser(description=__doc__)
    parser.add_argument("--env-file", type=Path)
    parser.add_argument("--customer", required=True)
    parser.add_argument("--policy", type=Path, required=True)
    parser.add_argument("--pairs", type=Path, required=True)
    parser.add_argument("--outline-layer", required=True)
    parser.add_argument("--compare-bin", type=Path, required=True)
    parser.add_argument("--output", type=Path, required=True)
    args = parser.parse_args()
    try:
        inputs = (args.env_file, args.policy, args.pairs, args.compare_bin)
        if args.output.resolve() in {path.resolve() for path in inputs if path is not None}:
            raise ValueError("The dataset output must be separate from its inputs")
        settings = environment(args.env_file)
        with connect(settings) as conn:
            dataset = export_dataset(conn, Objects(settings), args.customer, args.compare_bin.resolve(strict=True),
                                     args.policy, args.outline_layer, args.pairs)
        publish(args.output, dataset)
    except (ValueError, OSError, TypeError, KeyError, DatabaseError, BotoCoreError, ClientError, subprocess.SubprocessError) as error:
        print(f"Feedback export failed: {error}", file=sys.stderr)
        return 1
    print(json.dumps({"records": len(dataset["records"]), "dataset_sha256": dataset["dataset_sha256"]}))
    return 0


if __name__ == "__main__":
    sys.exit(main())
