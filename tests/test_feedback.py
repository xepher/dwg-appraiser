import io
import unittest
from hashlib import sha256
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import Mock

from phase3.assets import asset_key, copy_verified
from phase3.evaluate import findings_for
from phase3.feedback import (
    canonical,
    check_isolation,
    group_split,
    pair_ids,
    publish,
    same_affine,
    verified_fixes,
)
from phase3.visual_fixtures import SCOPE as VISUAL_SCOPE


class FeedbackTests(unittest.TestCase):
    def test_revision_pairs_are_ordered_without_inferring_revision_lineage(self):
        pairs = [{"before_review": 9, "after_review": 5}, {"before_review": 2, "after_review": 8}]
        self.assertEqual(pair_ids({"schema_version": 1, "pairs": pairs}), [(2, 8), (9, 5)])
        with self.assertRaisesRegex(ValueError, "listed once"):
            pair_ids({"schema_version": 1, "pairs": pairs + [pairs[0]]})
        with self.assertRaisesRegex(ValueError, "positive review IDs"):
            pair_ids({"schema_version": 1, "pairs": [{"before_review": True, "after_review": 7}]})

    def test_partition_rejects_duplicate_edges_and_identical_images(self):
        def record(start, split):
            def revision(number):
                return {"drawing_id": number, "step_sha256": f"step-{number}", "dwg_sha256": f"dwg-{number}",
                        "geometry_sha256": f"geometry-{number}", "whole_slice": {"sha256": "same-image"}}

            return {"before": revision(start), "after": revision(start + 1), "split": split}

        train, holdout = record(1, "train"), record(3, "holdout")
        check_isolation([train, record(3, "train")])
        with self.assertRaisesRegex(ValueError, "Identical CAD or image content"):
            check_isolation([train, holdout])
        with self.assertRaisesRegex(ValueError, "drawing revision edge"):
            check_isolation([train, train])
        self.assertNotEqual(group_split("a", "01")[0], group_split("b", "01")[0])

    def test_visual_alerts_and_residual_rule_defects_do_not_become_fix_labels(self):
        rule = "text_overlap"
        borderline = {"rule": rule, "outcome": "pass", "actual": 1}
        original = {"category": rule, "source": "rule", "layout": "Model", "handles": ["AA", "BB"],
                    "location": {"slice_id": 0, "layout_bounds": [2, 2, 4, 4], "pixel_bounds": [3, 3, 6, 6]},
                    "actual": 2}
        before = {"checks": [{"rule": rule, "outcome": "fail", "actual": 2}],
                  "findings": [original, {"source": "vision"}]}
        proof = {"engine_version": "current", "changes": [{"removed": 1}], "before": before,
                 "after": {"checks": [borderline], "findings": []}}
        rows = [{"report": {"engine_version": "current", **proof[side]}} for side in ("before", "after")]
        with self.assertRaisesRegex(ValueError, "residual defects"):
            verified_fixes(proof, *rows)
        borderline["actual"] = 0
        fixes = verified_fixes(proof, *rows)
        self.assertEqual(len(fixes), 1)
        self.assertEqual((fixes[0]["category"], fixes[0]["after_actual"]), (rule, 0))

    def test_visual_measurement_distinguishes_unverified_alerts_from_missing_requests(self):
        candidate = {"category": "layout_balance"}
        observed = {"slice_id": 0, "status": "complete", "unverified": [candidate]}
        row = {"layouts": {"Sheet": {"layout": {"flags": []}}}, "report": {
            "findings": [], "slices": [{"layout": "Sheet", "level": "whole"}],
            "vision": {"status": "partial", "eligible": 1, "results": [observed]},
        }}
        self.assertEqual(findings_for(VISUAL_SCOPE, row), [{**candidate, "layout": "Sheet", "location": None}])
        observed["status"] = "invalid_or_unavailable"
        with self.assertRaisesRegex(ValueError, "completed visual requests"):
            findings_for(VISUAL_SCOPE, row)

    def test_whole_image_mapping_accepts_only_adjacent_float_render_rounding(self):
        stored = [0.21324218749999999, 0, 0, 0, -0.2132421875, 210]
        replay = [0.2132421875, 0, 0, 0, -0.2132421875, 210]
        self.assertTrue(same_affine(stored, replay))
        self.assertFalse(same_affine(stored, [*replay[:-1], 210.0001]))
        self.assertFalse(same_affine(stored, [*replay[:-1], float("inf")]))
        self.assertFalse(same_affine(stored, replay[:-1]))

    def test_checksum_mismatch_is_a_rejected_asset(self):
        objects = Mock()
        objects.client.get_object.return_value = {"Body": io.BytesIO(b"different")}
        digest = sha256(b"reference").hexdigest()
        manifest = {"sha256": digest, "bytes": 9, "key": asset_key("test", digest, ".json")}
        with self.assertRaisesRegex(ValueError, "checksum differs"):
            copy_verified(objects, "test", manifest, (".json",), 1024, io.BytesIO())

    def test_failed_serialization_preserves_existing_output(self):
        with TemporaryDirectory() as scratch:
            path = Path(scratch) / "dataset.json"
            publish(path, {"records": []})
            with self.assertRaises(ValueError):
                publish(path, {"records": [float("nan")]})
            self.assertEqual(path.read_bytes(), canonical({"records": []}) + b"\n")
            self.assertEqual(list(path.parent.iterdir()), [path])
