import math
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory

from ezdxf.filemanagement import new
from PIL import Image

from phase1.__main__ import affine
from phase1.cad import export_sheets
from phase1.ingest import load_samples, write_json
from phase1.step import extract_step, occt


class StepTests(unittest.TestCase):
    def test_native_box_dimensions_and_volume(self):
        with TemporaryDirectory() as folder:
            step = Path(folder) / "box.step"
            solid = occt.BRepPrimAPI.BRepPrimAPI_MakeBox(10.0, 20.0, 30.0).Shape()
            writer = occt.STEPControl.STEPControl_Writer()
            mode = occt.STEPControl.STEPControl_AsIs
            self.assertEqual(writer.Transfer(solid, mode), occt.IFSelect.IFSelect_RetDone)
            self.assertEqual(writer.Write(str(step)), occt.IFSelect.IFSelect_RetDone)
            data = extract_step(step)
            for got, expected in zip(data["dimensions_mm"], [10, 20, 30], strict=True):
                self.assertAlmostEqual(got, expected)
            self.assertAlmostEqual(data["volume_mm3"], 6_000)
            self.assertEqual(data["part_instances"], 1)
            self.assertTrue(data["step_length_units"])

    def test_inch_declarations_return_millimetres(self):
        with TemporaryDirectory() as folder:
            step = Path(folder) / "box-inch.step"
            writer = occt.STEPControl.STEPControl_Writer()
            settings = occt.Interface.Interface_Static
            original = settings.CVal_s("write.step.unit")
            try:
                self.assertTrue(settings.SetCVal_s("write.step.unit", "INCH"))
                solid = occt.BRepPrimAPI.BRepPrimAPI_MakeBox(254.0, 508.0, 762.0).Shape()
                self.assertEqual(writer.Transfer(solid, occt.STEPControl.STEPControl_AsIs), occt.IFSelect.IFSelect_RetDone)
                self.assertEqual(writer.Write(str(step)), occt.IFSelect.IFSelect_RetDone)
            finally:
                settings.SetCVal_s("write.step.unit", original)
            data = extract_step(step)
            self.assertEqual(data["step_length_units"], ["INCH"])
            for got, expected in zip(data["dimensions_mm"], [254, 508, 762], strict=True):
                self.assertAlmostEqual(got, expected)


class DrawingTests(unittest.TestCase):
    def test_two_layouts_with_rotated_and_scaled_viewport_anchors(self):
        document = new("R2013", units=4)
        model = document.modelspace()
        model.add_line((-30, 0), (30, 0))
        document.add_xref_def("sample-external.dwg", "external")
        wrapper = document.blocks.new("wrapper")
        wrapper.add_blockref("external", (0, 0))
        model.add_blockref("wrapper", (0, 0))
        for name, angle, view_height in (("A", 30, 150), ("B", -45, 75)):
            sheet = document.layouts.new(name)
            sheet.page_setup(size=(420, 297), margins=(0, 0, 0, 0), units="mm")
            sheet.add_lwpolyline([(0, 0), (420, 0), (420, 297), (0, 297)], close=True)
            viewport = sheet.add_viewport(center=(200, 130), size=(200, 120), view_center_point=(0, 0), view_height=view_height)
            viewport.dxf.view_twist_angle = angle
            main_viewport = next(vp for vp in sheet.viewports() if vp.dxf.id == 1)
            if name == "A":
                main_viewport.dxf.status = 0
                viewport.dxf.status = 1
            else:
                main_viewport.dxf.status = 2
        unsupported = document.layouts.new("C")
        perspective = unsupported.add_viewport(center=(40, 40), size=(30, 30), view_center_point=(0, 0), view_height=30)
        perspective.dxf.view_direction_vector = (1, 0, 0)
        with TemporaryDirectory() as folder:
            root = Path(folder)
            dxf = root / "fixture.dxf"
            document.saveas(dxf)
            sheets, unrendered = export_sheets(dxf, root)
            self.assertEqual([layout["layout"] for layout in unrendered], ["C"])
            self.assertEqual([sheet["name"] for sheet in sheets], ["A", "B"])
            self.assertIn("ambiguous_sheet_viewport", sheets[1]["flags"])
            self.assertNotIn("unsupported_viewports", sheets[0]["flags"])
            for sheet, angle, view_height in zip(sheets, [30, -45], [150, 75], strict=True):
                self.assertEqual(len(sheet["viewports"]), 1)
                self.assertIn("external_or_proxy_graphics", sheet["flags"])
                view = sheet["viewports"][0]
                scale = 120 / view_height
                point = [200 + 10 * scale * math.cos(math.radians(angle)), 130 + 10 * scale * math.sin(math.radians(angle))]
                actual = affine(view["model_to_layout"], 10, 0)
                for got, expected in zip(actual, point, strict=True):
                    self.assertAlmostEqual(got, expected)
                render = sheet["render"]
                x0, y0, x1, y1 = render["bounds"]
                x = round((point[0] - x0) / (x1 - x0) * render["width"])
                y = round((y1 - point[1]) / (y1 - y0) * render["height"])
                with Image.open(root / sheet["png"]) as image:
                    region = image.convert("L").crop((x - 4, y - 4, x + 5, y + 5))
                    self.assertLess(min(region.tobytes()), 160)
                self.assertTrue(any(entity["viewport"] == view["handle"] for entity in sheet["entities"]))


class ManifestTests(unittest.TestCase):
    def test_approved_sample_requires_provenance(self):
        with TemporaryDirectory() as folder:
            manifest = Path(folder) / "manifest.json"
            sample = {
                "customer": "origin", "unit_no": "1", "unit_kind": "part", "revision": "a",
                "step": "sample.stp", "dwg": "sample.dwg", "review_status": "approved",
            }
            write_json(manifest, {"schema_version": 1, "samples": [sample]})
            with self.assertRaisesRegex(ValueError, "approval_ref"):
                list(load_samples(manifest))
            sample["review_status"] = "rejected"
            write_json(manifest, {"schema_version": 1, "samples": [sample]})
            with self.assertRaisesRegex(ValueError, "approval_ref"):
                list(load_samples(manifest))
            sample["approval_ref"] = "example test review"
            write_json(manifest, {"schema_version": 1, "samples": [sample, sample]})
            with self.assertRaisesRegex(ValueError, "Duplicate"):
                list(load_samples(manifest))
