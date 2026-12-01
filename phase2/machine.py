"""Generate owned CAD truth, verify references and evaluate deterministic quality."""

import json
import sys
from collections import Counter
from pathlib import Path

from botocore.exceptions import BotoCoreError, ClientError
from psycopg import Error as DatabaseError

from phase1.ingest import file_hash
from phase1.storage import MACHINE_APPROVAL_PREFIX, Objects, connect, environment
from phase2.acceptance import (
    QUALITY_TARGETS,
    AcceptanceParser,
    annotation_counts,
    bounds,
    finite_number,
    job_report,
    load_document,
    overlap,
    quality,
    report_alerts,
    rows,
)
from phase2.machine_fixtures import CATEGORIES, SCOPE, generate, validate_roundtrip
from phase2.machine_reference import audit_baselines, qualify


def source_identity(drawing):
    return tuple(drawing[name] for name in ("unit_no", "revision", "step_sha256", "dwg_sha256"))


def bound_source(folder: Path, case, source):
    name = case[source]
    if not isinstance(name, str) or Path(name).name != name:
        raise ValueError("Fixture source paths must be local filenames")
    file = (folder / name).resolve(strict=True)
    if file.parent != folder or file_hash(file) != case[f"{source}_sha256"]:
        raise ValueError("Generated CAD source checksum mismatch")
    return file


def automatic_matches(defects, findings):
    available = set(range(len(findings)))
    for index, defect in enumerate(defects):
        same = [i for i in available if all(findings[i][key] == defect[key] for key in ("category", "layout"))]
        if not same:
            continue
        expected = bounds(defect["layout_bounds"])

        def score(i, expected=expected):
            actual = (findings[i].get("location") or {}).get("layout_bounds")
            return overlap(expected, bounds(actual)) if actual is not None else 0.0

        selected = max(same, key=lambda i: (score(i), -i))
        available.remove(selected)
        yield {"defect": index, "finding": selected}


def machine_benchmark_coverage(report):
    benchmarks = rows(report["benchmarks"], "benchmarks")
    if report.get("benchmark_scope") != "approved" or len(benchmarks) != 3:
        return False
    ids = {item["drawing_id"] for item in benchmarks}
    refs = [item.get("approval_ref") for item in benchmarks]
    return report["drawing"]["id"] not in ids and len(ids) == 3 and all(isinstance(ref, str) and ref.startswith(MACHINE_APPROVAL_PREFIX)
        and len(ref.removeprefix(MACHINE_APPROVAL_PREFIX)) == 64
        and all(c in "0123456789abcdef" for c in ref.removeprefix(MACHINE_APPROVAL_PREFIX)) for ref in refs)


def evaluate(truth_path: Path, report_dir: Path, threshold: float):
    if not finite_number(threshold) or not 0 < threshold <= 1:
        raise ValueError("Location IoU must be in (0, 1]")
    truth, fingerprint = load_document(truth_path)
    if truth.get("schema_version") != 1 or truth.get("scope") != SCOPE:
        raise ValueError("Expected the verified generated CAD truth profile")
    manifest_cases = rows(truth.get("cases"), "fixture cases")
    cases = {source_identity(case): case for case in manifest_cases}
    if len(cases) != len(CATEGORIES) + 4 or len(manifest_cases) != len(cases):
        raise ValueError("Use the complete, distinct generated fixture set")
    recognized_kinds = Counter()
    root = truth_path.resolve().parent
    for case in cases.values():
        for source in ("step", "dwg"):
            bound_source(root, case, source)
        validate_roundtrip(bound_source(root, case, "design_dxf"), bound_source(root, case, "roundtrip"))
        defects = rows(case["defects"], "synthetic defects")
        if len(defects) > 1 or any(defect["layout"] != "Model" for defect in defects):
            raise ValueError("The fixture profile contains at most one injected defect per drawing")
        recognized_kinds.update(defect["category"] for defect in defects)
    if recognized_kinds != Counter(CATEGORIES):
        raise ValueError("Expected one injected case per versioned rule category")

    counts = Counter()
    problems = Counter()
    matches = set()
    engine_versions = set()
    for path in sorted(report_dir.glob("*.json")):
        job, _ = load_document(path)
        report = job_report(job)
        if report is None or job.get("status") not in ("complete", "partial"):
            problems["terminal_report_missing"] += 1
            continue
        identity = source_identity(report["drawing"])
        if (identity not in cases or identity in matches or report["customer"] != truth["customer"]
                or report["policy_sha256"] != truth["policy_sha256"]):
            raise ValueError("Use one report per declared input under the generated policy and customer")
        matches.add(identity)
        engine_versions.add(report["engine_version"])
        if not machine_benchmark_coverage(report):
            problems["machine_top3_missing"] += 1
        verified = {check["rule"] for check in rows(report["checks"], "checks")
                    if check["layout"] == "Model" and check["outcome"] in ("pass", "fail")}
        if not verified.issuperset(CATEGORIES):
            problems["fixture_rule_coverage_missing"] += 1
        case = cases[identity]
        defects = case["defects"]
        findings = [item for item in report_alerts(report, report["vision"]) if item["category"] in CATEGORIES]
        matched = list(automatic_matches(defects, findings))
        sample, _ = annotation_counts({"defects": defects, "matches": matched}, findings, threshold)
        counts.update(sample)
    if len(engine_versions) > 1:
        raise ValueError("Use the same engine version throughout the fixture cohort")
    if unmatched := len(cases) - len(matches):
        problems["fixture_reports_missing"] = unmatched
    metrics = quality(counts)
    violations = []
    for name, value in metrics.items():
        target, minimum = QUALITY_TARGETS[name]
        if value is None:
            problems[f"{name}_unmeasurable"] += 1
        elif (minimum and value < target) or (not minimum and value > target):
            violations.append(name)
    return {"scope": SCOPE, "truth_sha256": fingerprint, "status": "blocked" if problems else "fail" if violations else "pass",
            "cases": len(cases), "matched_reports": len(matches), "counts": counts, "metrics": metrics,
            "blocking_reasons": problems, "unmet_targets": violations}


def main():
    parser = AcceptanceParser(description=__doc__)
    actions = parser.add_subparsers(dest="action", required=True)
    seed = actions.add_parser("generate", help="Create CAD pairs and mechanically known truth")
    seed.add_argument("output", type=Path)
    seed.add_argument("--converter", type=Path, required=True, help="LibreDWG dxf2dwg executable")
    seed.add_argument("--decoder", type=Path, required=True, help="LibreDWG dwg2dxf executable")
    seed.add_argument("--customer", required=True)
    seed.add_argument("--policy", type=Path, default=Path("phase2/pilot-rules.json"))
    review = actions.add_parser("evaluate", help="Match saved reports against the generated CAD truth")
    review.add_argument("truth", type=Path)
    review.add_argument("reports", type=Path)
    review.add_argument("--location-iou", type=float, default=0.5)
    admission = actions.add_parser("qualify", help="Record evidence before admitting a reference")
    admission.add_argument("--env-file", type=Path)
    admission.add_argument("--customer", required=True)
    admission.add_argument("--drawing-id", type=int, required=True)
    admission.add_argument("--policy", type=Path, required=True)
    admission.add_argument("--outline-layer", required=True)
    audit = actions.add_parser("audit-baselines", help="Recompute approved baseline statistics and verify machine proofs")
    audit.add_argument("--env-file", type=Path)
    audit.add_argument("--customer", required=True)
    audit.add_argument("--policy", type=Path)
    args = parser.parse_args()
    try:
        if args.action == "generate":
            generate(args.output, args.converter, args.decoder, args.policy, args.customer)
            return 0
        if args.action == "qualify":
            config = environment(args.env_file)
            with connect(config) as conn:
                decision = qualify(conn, Objects(config), args.customer, args.drawing_id,
                                   file_hash(args.policy), args.outline_layer)
            print(json.dumps(decision, ensure_ascii=False, indent=2, allow_nan=False))
            return 0
        if args.action == "audit-baselines":
            with connect(environment(args.env_file)) as conn:
                result = audit_baselines(conn, args.customer, file_hash(args.policy) if args.policy else None)
        else:
            result = evaluate(args.truth, args.reports, args.location_iou)
    except (OSError, KeyError, TypeError, ValueError, OverflowError, BotoCoreError, ClientError, DatabaseError) as error:
        print(str(error), file=sys.stderr)
        return 2
    print(json.dumps(result, ensure_ascii=False, indent=2, allow_nan=False))
    return {"pass": 0, "fail": 1, "blocked": 2}[result["status"]]


if __name__ == "__main__":
    raise SystemExit(main())
