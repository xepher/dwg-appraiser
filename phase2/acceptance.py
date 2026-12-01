"""Evaluate Phase 2 reports against a fixed set of human-reviewed annotations."""

import argparse
import json
import math
import os
import sys
from collections import Counter, defaultdict
from datetime import datetime
from hashlib import sha256
from pathlib import Path
from typing import TypeGuard

QUALITY_TARGETS = {"recall": (0.85, True), "false_alarm_fraction": (0.15, False),
                   "location_hit_rate": (0.90, True), "baseline_agreement": (0.85, True)}
LATENCY_TARGETS = {"catalog_p95_ms": (500, False), "task_p95_ms": (60_000, False)}


class AcceptanceParser(argparse.ArgumentParser):
    def error(self, message):
        self.print_usage(sys.stderr)
        self.exit(64, f"{self.prog}: error: {message}\n")


def load_document(path: Path):
    raw = path.read_bytes()
    try:
        data = json.loads(raw.decode("utf-8-sig"))
    except (UnicodeError, ValueError, RecursionError) as error:
        raise ValueError(f"Invalid JSON in {path.name}") from error
    if not isinstance(data, dict):
        raise TypeError(f"Expected an object in {path.name}")
    return data, sha256(raw).hexdigest()


def job_report(job):
    if "report" not in job:
        raise ValueError("Expected a complete review job from GET /api/reviews/{id}")
    report = job["report"]
    if report is not None and not isinstance(report, dict):
        raise TypeError("Review job report must be an object or null")
    return report


def rows(value, name):
    if not isinstance(value, list) or any(not isinstance(item, dict) for item in value):
        raise ValueError(f"{name} must be an array of objects")
    return value


def nonblank(value):
    return isinstance(value, str) and bool(value.strip())


def finite_number(value: object) -> TypeGuard[int | float]:
    return (type(value) is int or type(value) is float) and math.isfinite(value)


def bounds(value):
    if (not isinstance(value, list) or len(value) != 4 or not all(finite_number(v) for v in value)
            or value[2] < value[0] or value[3] < value[1]):
        raise ValueError("layout_bounds must contain four ordered finite coordinates")
    return value


def overlap(a, b):
    ax, ay, ar, at = a
    bx, by, br, bt = b
    intersection = max(0, min(ar, br) - max(ax, bx)) * max(0, min(at, bt) - max(ay, by))
    if not (br > bx and bt > by):
        # Deterministic checks can locate a crossing as a point or a line.
        return float(ax <= bx <= br <= ar and ay <= by <= bt <= at)
    union = (ar - ax) * (at - ay) + (br - bx) * (bt - by) - intersection
    return intersection / union


def ratio(numerator, denominator):
    return numerator / denominator if denominator else None


def quality(counts):
    return {"recall": ratio(counts["recognized"], counts["expected"]),
            "false_alarm_fraction": ratio(counts["alerts"] - counts["recognized"], counts["alerts"]),
            "location_hit_rate": ratio(counts["location_hits"], counts["location_checks"])}


def report_alerts(report, vision):
    findings = list(rows(report.get("findings"), "report findings"))
    for result in rows(vision.get("results"), "visual results"):
        pending = [
            *rows(result.get("unlocalized", []), "unlocalized visual alerts"),
            *rows(result.get("unverified", []), "unverified visual alerts"),
        ]
        if pending:
            slices = rows(report.get("slices"), "report slices")
            index = result.get("slice_id")
            if type(index) is not int or not 0 <= index < len(slices):
                raise ValueError("Pending visual alert has an invalid slice ID")
            findings.extend(dict(alert, location=None, layout=slices[index]["layout"]) for alert in pending)
    return findings


def matched_pairs(pairs, truth, findings):
    matched_defects, matched_findings = set(), set()
    for pair in rows(pairs, "matches"):
        defect_index, finding_index = pair.get("defect"), pair.get("finding")
        if (type(defect_index) is not int or type(finding_index) is not int
                or not 0 <= defect_index < len(truth) or not 0 <= finding_index < len(findings)
                or defect_index in matched_defects or finding_index in matched_findings):
            raise ValueError("Matches must use unique, in-range, zero-based indexes")
        expected, reported = truth[defect_index], findings[finding_index]
        if any(expected[key] != reported[key] for key in ("category", "layout")):
            raise ValueError("Matched defects must have the same category and layout")
        matched_defects.add(defect_index)
        matched_findings.add(finding_index)
        yield expected, reported


def annotation_counts(case, findings, threshold):
    truth = rows(case.get("defects"), "defects")
    by_category = defaultdict(Counter)
    for name, items in (("expected", truth), ("alerts", findings)):
        for item in items:
            if not nonblank(item.get("category")) or not nonblank(item.get("layout")):
                raise ValueError("Each defect and finding needs a category and layout")
            by_category[item["category"]][name] += 1
    for expected in truth:
        if expected.get("layout_bounds") is not None:
            bounds(expected["layout_bounds"])
    for expected, reported in matched_pairs(case.get("matches"), truth, findings):
        counts = by_category[expected["category"]]
        counts["recognized"] += 1
        if threshold is not None and expected.get("layout_bounds") is not None:
            counts["location_checks"] += 1
            location = reported.get("location")
            if location is not None and not isinstance(location, dict):
                raise TypeError("Finding location must be an object")
            actual = (location or {}).get("layout_bounds")
            if actual is not None and overlap(bounds(expected["layout_bounds"]), bounds(actual)) >= threshold:
                counts["location_hits"] += 1
    return sum(by_category.values(), Counter()), by_category


def task_latency(job):
    if "report" not in job or not job.get("created_at") or not job.get("finished_at"):
        return None
    start, finish = (datetime.fromisoformat(job[key]) for key in ("created_at", "finished_at"))
    if start.utcoffset() is None or finish.utcoffset() is None or finish < start:
        raise ValueError("Task timestamps must be ordered and include a time zone")
    return (finish - start).total_seconds() * 1000


def p95(values):
    return sorted(values)[math.ceil(len(values) * 0.95) - 1] if values else None


def baseline_agreement(review):
    if review is None:
        return None
    if not isinstance(review, dict):
        raise TypeError("baseline_review must be an object")
    if not nonblank(review.get("approval_ref")):
        return None
    checked, agreed = review.get("checked"), review.get("agreed")
    if type(checked) is not int or type(agreed) is not int or not 0 <= agreed <= checked or checked == 0:
        raise ValueError("Baseline review needs a positive checked count and a valid agreed count")
    return agreed / checked


def coverage_gaps(report, vision):
    eligible = vision.get("eligible")
    results = rows(vision.get("results"), "visual results")
    completed = {item["slice_id"] for item in results if item["status"] == "complete"}
    if type(eligible) is not int or eligible <= 0 or eligible != len(results) or eligible != len(completed):
        yield "visual_coverage_missing"
    benchmarks = rows(report.get("benchmarks", []), "benchmarks")
    if (report.get("benchmark_scope") != "approved" or len(benchmarks) != 3
            or len({item.get("drawing_id") for item in benchmarks}) != 3
            or not all(type(item.get("drawing_id")) is int and nonblank(item.get("approval_ref"))
                       for item in benchmarks)):
        yield "approved_top3_missing"


def evaluate(plan_path: Path):
    plan, _ = load_document(plan_path)
    if plan.get("schema_version") != 1:
        raise ValueError("Expected schema_version 1")
    cases = rows(plan.get("cases"), "cases")
    if not cases:
        raise ValueError("The evaluation set is empty")
    threshold = plan.get("location_iou")
    if threshold is not None and (not finite_number(threshold) or not 0 < threshold <= 1):
        raise ValueError("location_iou must be in (0, 1]")
    blocking = Counter()
    if threshold is None:
        blocking["location_threshold_missing"] += 1
    workload_ref = plan.get("workload_ref") if nonblank(plan.get("workload_ref")) else None
    if workload_ref is None:
        blocking["workload_evidence_missing"] += 1
    complex_groups = plan.get("latency_complexities", [])
    if not isinstance(complex_groups, list) or any(not nonblank(value) for value in complex_groups):
        raise ValueError("latency_complexities must be an array of complexity names")
    if not complex_groups:
        blocking["latency_complexities_missing"] += 1
    agreement = baseline_agreement(plan.get("baseline_review"))
    if agreement is None:
        blocking["baseline_review_missing"] += 1
    totals = Counter()
    groups = {name: defaultdict(Counter) for name in ("customer", "complexity", "category")}
    signatures = {}
    identities = set()
    candidate_paths = set()
    catalog_times, task_times = [], []
    annotated = 0
    for case in cases:
        report_path = (plan_path.parent / case["report"]).resolve()
        if report_path in candidate_paths:
            raise ValueError("A report must appear only once")
        candidate_paths.add(report_path)
        job, digest = load_document(report_path)
        if digest != case.get("report_sha256"):
            raise ValueError(f"Report checksum changed for {report_path.name}")
        report = job_report(job)
        if not report:
            blocking["report_missing"] += 1
            continue
        drawing, vision = report["drawing"], report["vision"]
        if not isinstance(drawing, dict) or not isinstance(vision, dict):
            raise TypeError("Report drawing and vision must be objects")
        customer = report["customer"]
        complexity = case.get("complexity") or drawing["unit_kind"]
        identity = (customer, drawing["unit_no"], drawing["revision"], drawing["step_sha256"], drawing["dwg_sha256"])
        if identity in identities:
            raise ValueError("The same source drawing revision has multiple reports")
        identities.add(identity)
        signature = (report["engine_version"], report["policy_sha256"], vision["model"], vision["prompt_version"])
        if signatures.setdefault(customer, signature) != signature:
            raise ValueError("Use a single engine, rule and model version for each customer")
        blocking.update(coverage_gaps(report, vision))
        lookup = report.get("catalog_lookup_ms")
        if not finite_number(lookup) or lookup < 0:
            blocking["catalog_latency_missing"] += 1
        else:
            catalog_times.append(lookup)
        if complexity in complex_groups:
            elapsed = task_latency(job)
            if elapsed is None:
                blocking["task_latency_missing"] += 1
            else:
                task_times.append(elapsed)
        if not nonblank(case.get("annotation_ref")):
            blocking["annotation_missing"] += 1
            continue
        annotated += 1
        counts, categories = annotation_counts(case, report_alerts(report, vision), threshold)
        totals.update(counts)
        groups["customer"][customer].update(counts)
        groups["complexity"][complexity].update(counts)
        for name, per_category in categories.items():
            groups["category"][name].update(per_category)

    metrics = {**quality(totals), "baseline_agreement": agreement,
               "catalog_p95_ms": p95(catalog_times), "task_p95_ms": p95(task_times)}
    unmet = []
    for metric, (target, minimum) in (QUALITY_TARGETS | LATENCY_TARGETS).items():
        observed = metrics[metric]
        if observed is None:
            blocking[f"{metric}_unmeasurable"] += 1
        elif (minimum and observed < target) or (not minimum and observed > target):
            unmet.append(metric)
    return {"status": "blocked" if blocking else "fail" if unmet else "pass", "cases": len(cases),
            "annotated_cases": annotated, "blocking_reasons": blocking, "unmet_targets": unmet,
            "location_iou": threshold, "metrics": metrics, "counts": totals,
            "latency_samples": {"catalog": len(catalog_times), "complex_tasks": len(task_times)},
            "latency_complexities": complex_groups, "workload_ref": workload_ref,
            "groups": {kind: {key: {"counts": counts, "quality": quality(counts)} for key, counts in values.items()}
                       for kind, values in groups.items()}}


def prepare(report_dir: Path, output: Path, threshold: float | None):
    reports = sorted(report_dir.glob("*.json"))
    if not reports:
        raise ValueError("No report JSON files were found")
    if output.exists() or any(output.resolve() == path.resolve() for path in reports):
        raise ValueError("Choose a new annotation file to avoid overwriting evidence")
    cases = []
    for path in reports:
        job, digest = load_document(path)
        report = job_report(job) or {}
        drawing = report.get("drawing", {})
        if not isinstance(drawing, dict):
            raise TypeError("Report drawing must be an object")
        try:
            relative = os.path.relpath(path.resolve(), output.resolve().parent)
        except ValueError:
            relative = str(path.resolve())
        cases.append({"report": relative, "report_sha256": digest, "annotation_ref": "",
                      "complexity": drawing.get("unit_kind"), "defects": [], "matches": []})
    document = {"schema_version": 1, "location_iou": threshold, "workload_ref": "",
                "latency_complexities": [], "baseline_review": None, "cases": cases}
    with output.open("x", encoding="utf-8") as stream:
        stream.write(json.dumps(document, ensure_ascii=False, indent=2) + "\n")


def main():
    parser = AcceptanceParser(description=__doc__)
    commands = parser.add_subparsers(dest="action", required=True)
    template = commands.add_parser("prepare", help="Create an unfilled annotation file for saved job JSONs")
    template.add_argument("reports", type=Path)
    template.add_argument("output", type=Path)
    template.add_argument("--location-iou", type=float)
    score = commands.add_parser("evaluate", help="Check approved references, quality and latency")
    score.add_argument("annotations", type=Path)
    args = parser.parse_args()
    try:
        if args.action == "prepare":
            prepare(args.reports, args.output, args.location_iou)
            return 0
        result = evaluate(args.annotations)
    except (OSError, KeyError, OverflowError, TypeError, ValueError) as error:
        if args.action == "prepare":
            print(str(error), file=sys.stderr)
            return 1
        result = {"status": "blocked", "blocking_reasons": {"invalid_evidence": 1}, "error": str(error)}
    print(json.dumps(result, ensure_ascii=True, allow_nan=False, indent=2))
    return {"pass": 0, "fail": 1, "blocked": 2}[result["status"]]


if __name__ == "__main__":
    raise SystemExit(main())
