import unittest
from pathlib import Path
from tempfile import TemporaryDirectory

from phase1.ingest import file_hash
from phase2.machine import automatic_matches, bound_source
from phase2.machine_reference import rectangular_xy_outline


class MachineAcceptanceTests(unittest.TestCase):
    def test_xy_outline_requires_all_four_edges_and_matching_axes(self):
        entity = {"closed": True, "kind": "LWPOLYLINE", "bounds": [10, 15, 30, 45],
                  "segments": [[[10, 15], [30, 15]], [[30, 15], [30, 45]],
                               [[30, 45], [10, 45]], [[10, 45], [10, 15]]]}
        self.assertTrue(rectangular_xy_outline(entity, [20, 30, 5]))
        self.assertFalse(rectangular_xy_outline(entity, [30, 20, 5]))
        diagonal = [[10, 15], [30, 45]]
        self.assertFalse(rectangular_xy_outline({**entity, "segments": [diagonal, *entity["segments"][1:]]}, [20, 30, 5]))

    def test_automatic_matching_uses_best_region_within_same_layout_and_category(self):
        expected = {"category": "outside_frame", "layout": "Model", "layout_bounds": [4, 4, 6, 6]}
        findings = [{"category": "outside_frame", "layout": "Model", "location": {"layout_bounds": [80, 80, 90, 90]}},
                    {"category": "outside_frame", "layout": "Other", "location": {"layout_bounds": [4, 4, 6, 6]}},
                    {"category": "outside_frame", "layout": "Model", "location": {"layout_bounds": [5, 5, 5, 5]}}]
        self.assertEqual(list(automatic_matches([expected], findings)), [{"defect": 0, "finding": 2}])

    def test_fixture_source_must_match_the_bound_bytes(self):
        with TemporaryDirectory() as temporary:
            folder = Path(temporary).resolve()
            file = folder / "single.step"
            file.write_bytes(b"original")
            original = {"step": file.name, "step_sha256": file_hash(file)}
            bound_source(folder, original, "step")
            file.write_bytes(b"changed")
            with self.assertRaisesRegex(ValueError, "checksum"):
                bound_source(folder, original, "step")
            with self.assertRaisesRegex(ValueError, "filenames"):
                bound_source(folder, {**original, "step": "../single.step"}, "step")
