import json
import unittest
from contextlib import redirect_stderr, redirect_stdout
from hashlib import sha256
from io import StringIO
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

from phase2.acceptance import evaluate, main, prepare


class AcceptanceTests(unittest.TestCase):
    def setUp(self):
        folder = TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.root = Path(folder.name)
        self.reports = self.root / "reports"
        self.reports.mkdir()
        self.plan = self.root / "plan.json"

    def fixture(self, *, benchmark_scope="approved", findings=None):
        report = {
            "engine_version": "example-engine", "policy_sha256": "abc", "customer": "synthetic",
            "drawing": {"unit_no": "example", "revision": "1", "step_sha256": "1" * 64,
                        "dwg_sha256": "2" * 64, "unit_kind": "part"},
            "benchmark_scope": benchmark_scope,
            "benchmarks": [{"drawing_id": i, "approval_ref": f"synthetic-{i}"} for i in range(2, 5)],
            "catalog_lookup_ms": 17,
            "vision": {"model": "test", "prompt_version": "test", "eligible": 1,
                       "results": [{"status": "complete", "slice_id": 0}]},
            "findings": findings if findings is not None else [
                {"category": "leader_crossing", "layout": "Sheet", "location": {"layout_bounds": [4, 4, 4, 4]}}
            ],
        }
        job = {"created_at": "2026-01-02 10:00:00+00", "finished_at": "2026-01-02 10:00:25+00", "report": report}
        path = self.reports / "job.json"
        path.write_text(json.dumps(job), encoding="utf-8")
        prepare(self.reports, self.plan, 0.5)
        return path

    def update_case(self, **fields):
        plan = json.loads(self.plan.read_text(encoding="utf-8"))
        plan["cases"][0].update(fields)
        self.plan.write_text(json.dumps(plan), encoding="utf-8")

    def annotate(self, **fields):
        plan = json.loads(self.plan.read_text(encoding="utf-8"))
        plan.update(workload_ref="synthetic-workload", latency_complexities=["part"],
                    baseline_review={"approval_ref": "synthetic-baseline", "checked": 10, "agreed": 9})
        plan["cases"][0].update(annotation_ref="human-fixture", **fields)
        self.plan.write_text(json.dumps(plan), encoding="utf-8")

    def test_unfilled_pilot_reports_are_blocked(self):
        self.fixture(benchmark_scope="pilot")
        result = evaluate(self.plan)
        self.assertEqual(result["status"], "blocked")
        self.assertEqual(result["blocking_reasons"]["annotation_missing"], 1)
        self.assertEqual(result["blocking_reasons"]["approved_top3_missing"], 1)
        self.assertEqual(result["blocking_reasons"]["baseline_review_missing"], 1)
        self.assertEqual(result["blocking_reasons"]["workload_evidence_missing"], 1)
        self.assertIsNone(result["metrics"]["recall"])

    def test_reviewed_crossing_point_inside_label_box_counts_as_hit(self):
        self.fixture()
        self.annotate(defects=[{"category": "leader_crossing", "layout": "Sheet", "layout_bounds": [3, 3, 5, 5]}],
                      matches=[{"defect": 0, "finding": 0}])
        result = evaluate(self.plan)
        self.assertEqual(result["status"], "pass")
        self.assertEqual(result["metrics"], {"recall": 1, "false_alarm_fraction": 0, "location_hit_rate": 1,
                                             "baseline_agreement": 0.9, "catalog_p95_ms": 17, "task_p95_ms": 25_000})

    def test_wrong_region_missed_defect_and_unmatched_alarm_count_separately(self):
        self.fixture(findings=[{"category": "annotation_density", "layout": "Sheet",
                                "location": {"layout_bounds": [0, 0, 100, 100]}},
                               {"category": "local_detail", "layout": "Sheet", "location": None}])
        self.annotate(defects=[{"category": "annotation_density", "layout": "Sheet", "layout_bounds": [1, 1, 3, 3]},
                               {"category": "text_overlap", "layout": "Sheet"}],
                      matches=[{"defect": 0, "finding": 0}])
        result = evaluate(self.plan)
        self.assertEqual(result["status"], "fail")
        self.assertEqual(result["metrics"]["recall"], 0.5)
        self.assertEqual(result["metrics"]["false_alarm_fraction"], 0.5)
        self.assertEqual(result["metrics"]["location_hit_rate"], 0)

    def test_unlocalized_candidate_counts_as_an_alert_and_can_miss_localization(self):
        path = self.fixture()
        job = json.loads(path.read_text(encoding="utf-8"))
        job["report"]["slices"] = [{"layout": "Sheet"}]
        job["report"]["vision"]["results"][0]["unlocalized"] = [{"category": "local_detail"}]
        path.write_text(json.dumps(job), encoding="utf-8")
        self.annotate(defects=[{"category": "leader_crossing", "layout": "Sheet", "layout_bounds": [3, 3, 5, 5]}],
                      matches=[{"defect": 0, "finding": 0}])
        self.update_case(report_sha256=sha256(path.read_bytes()).hexdigest())
        self.assertEqual(evaluate(self.plan)["metrics"]["false_alarm_fraction"], 0.5)
        self.update_case(defects=[{"category": "local_detail", "layout": "Sheet", "layout_bounds": [3, 3, 5, 5]}],
                         matches=[{"defect": 0, "finding": 1}])
        self.assertEqual(evaluate(self.plan)["metrics"]["location_hit_rate"], 0)

    def test_incomplete_report_has_a_distinct_cli_status(self):
        path = self.fixture()
        for evidence in ('{"report":{"drawing":{}}}', '{"report":[]}', '[' * 2000 + ']' * 2000):
            with self.subTest(prefix=evidence[:32]):
                path.write_text(evidence, encoding="utf-8")
                self.update_case(report_sha256=sha256(path.read_bytes()).hexdigest())
                stdout = StringIO()
                with patch("sys.argv", ["acceptance", "evaluate", str(self.plan)]), redirect_stdout(stdout):
                    self.assertEqual(main(), 2)
                result = json.loads(stdout.getvalue())
                self.assertEqual(result["status"], "blocked")
                self.assertEqual(result["blocking_reasons"], {"invalid_evidence": 1})

    def test_cli_usage_error_has_a_separate_exit_code(self):
        with patch("sys.argv", ["acceptance", "evaluate"]), redirect_stderr(StringIO()), self.assertRaises(SystemExit) as error:
            main()
        self.assertEqual(error.exception.code, 64)

    def test_modified_report_and_duplicate_pair_are_rejected(self):
        report = self.fixture()
        self.annotate(defects=[{"category": "leader_crossing", "layout": "Sheet"}],
                      matches=[{"defect": 0, "finding": 0}, {"defect": 0, "finding": 0}])
        with self.assertRaisesRegex(ValueError, "unique"):
            evaluate(self.plan)
        with report.open("a", encoding="utf-8") as stream:
            stream.write("\n")
        with self.assertRaisesRegex(ValueError, "checksum"):
            evaluate(self.plan)
