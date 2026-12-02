import unittest
from hashlib import sha256
from pathlib import Path
from struct import pack
from tempfile import TemporaryDirectory
from unittest.mock import patch

from ezdxf.filemanagement import new
from ezdxf.fonts import fonts
from ezdxf.fonts.font_face import FontFace

from phase1.cad import export_sheets, inline_text_fonts, prepare_styles
from phase1.font_assets import CachedFont, FontCatalog, FontSource
from phase1.storage import improves_font_evidence

NAME = "generated-font-proof.shx"


def stroke_font():
    symbols = {
        0: b"Proof\0" + bytes([32, 16, 0]),
        32: b" \0" + bytes([2, 8, 16, 0, 0]),
        65: b"A\0" + bytes([8, 14, 32, 8, 14, 224, 2, 8, 4, 0, 0]),
    }
    return (b"AutoCAD-86 shapes 1.0\r\n\x1a" + pack("<HHH", 0, 65, len(symbols))
            + b"".join(pack("<HH", code, len(data)) for code, data in symbols.items())
            + b"".join(symbols.values()) + b"EOF")


def drawing(path, *, embedded: str | None = None):
    doc = new("R2018" if embedded is not None else "R2000", units=4)
    doc.styles.get("Standard").dxf.font = NAME.upper()
    model = doc.modelspace()
    model.add_line((0, 0), (100, 60))
    if embedded is None:
        model.add_text("AAA", height=12, dxfattribs={"insert": (12, 26)})
    else:
        title = doc.blocks.new("TITLE")
        insert = model.add_blockref(title.name, (0, 0))
        attribute = insert.add_attrib("NOTE", "A", insert=(12, 26))
        body = model.add_mtext(embedded, dxfattribs={"insert": (12, 26), "char_height": 12})
        attribute.embed_mtext(body)
    doc.saveas(path)


class CadFontTests(unittest.TestCase):
    def test_hash_mismatch_leaves_cache_absent(self):
        with TemporaryDirectory() as work:
            cache = Path(work) / "fonts"
            catalog = FontCatalog({NAME: FontSource("http://unused.test/font", "1" * 64)}, cache)
            with patch.object(catalog, "fetch", return_value=b"invalid"), self.assertLogs("phase1.font_assets"):
                self.assertEqual(catalog.prepare([NAME]), {NAME: None})
            self.assertFalse(cache.exists())

    def test_registration_error_keeps_font_warning(self):
        with TemporaryDirectory() as work:
            root = Path(work)
            dxf = root / "text.dxf"
            drawing(dxf)
            raw = stroke_font()
            catalog = FontCatalog({NAME: FontSource("http://unused.test/font", sha256(raw).hexdigest())}, root / "fonts")
            with (patch.object(catalog, "fetch", return_value=raw),
                  patch.object(fonts.font_manager, "scan_folder", side_effect=KeyError("private diagnostic")),
                  self.assertLogs("phase1.font_assets") as logs):
                sheets, _ = export_sheets(dxf, root, font_catalog=catalog)
            self.assertIn("font_substitution_possible", sheets[0]["flags"])
            self.assertEqual(sheets[0]["unverified_fonts"], [NAME.upper()])
            self.assertNotIn("private diagnostic", "\n".join(logs.output))

    def test_catalog_hash_takes_precedence_over_same_name(self):
        with TemporaryDirectory() as work:
            origin = FontSource("http://unused.test/font", "1" * 64)
            catalog = FontCatalog({NAME: origin}, Path(work))
            installed = CachedFont(FontFace(filename=origin.sha256 + ".shx"), origin.sha256, frozenset({65}))
            with (patch.object(fonts.font_manager, "has_font", return_value=True),
                  patch.object(catalog, "materialize", return_value=installed) as materialize):
                self.assertEqual(catalog.prepare([NAME]), {NAME: installed})
            materialize.assert_called_once()

    def test_inline_parser_distinguishes_escaped_text_from_font_changes(self):
        model = new().modelspace()
        literal = model.add_mtext(r"Open C:\\folder\PNext paragraph")
        override = model.add_mtext(r"{\fC:\cad\inline.shx|b0|i0;A}")
        self.assertEqual(inline_text_fonts(literal), set())
        self.assertEqual(inline_text_fonts(override), {"inline.shx"})

    def test_embedded_mtext_uses_cached_shx_and_checks_all_lines(self):
        with TemporaryDirectory() as work:
            root = Path(work)
            raw = stroke_font()
            digest = sha256(raw).hexdigest()
            catalog = FontCatalog({NAME: FontSource("http://unused.test/font", digest)}, root / "fonts")
            dxf = root / "attributes.dxf"
            drawing(dxf, embedded=r"AAA\PAA")
            fallback, _ = export_sheets(dxf, root)
            fallback_png = (root / fallback[0]["png"]).read_bytes()
            with patch.object(catalog, "fetch", return_value=raw) as fetch:
                rendered, _ = export_sheets(dxf, root, font_catalog=catalog)
                fetch.assert_called_once()
            sheet = rendered[0]
            self.assertIn("ATTRIB", {item["kind"] for item in sheet["entities"]})
            self.assertEqual(sheet["verified_fonts"], {NAME.upper(): digest})
            self.assertEqual(catalog.loaded[digest, ".shx"].face.filename, digest + ".shx")
            self.assertNotEqual((root / sheet["png"]).read_bytes(), fallback_png)
            drawing(dxf, embedded=r"AAA\PB")
            with patch.object(catalog, "fetch", side_effect=AssertionError("Unexpected cache miss")):
                missing, _ = export_sheets(dxf, root, font_catalog=catalog)
            self.assertEqual(missing[0]["unverified_fonts"], [NAME.upper()])

    def test_embedded_inline_override_reported_on_unconfigured_style(self):
        with TemporaryDirectory() as work:
            root = Path(work)
            catalog = FontCatalog({}, root / "fonts")
            dxf = root / "inline.dxf"
            drawing(dxf, embedded=r"AAA\P{\fC:\cad\inline.shx|b0|i0;A}")
            sheets, _ = export_sheets(dxf, root, font_catalog=catalog)
            self.assertIn("inline.shx", sheets[0]["unverified_fonts"])

    def test_used_style_precedes_unused_style_in_download_budget(self):
        doc = new()
        unused = "aaa-unused.shx"
        doc.styles.get("Standard").dxf.font = NAME
        doc.styles.new("Unused", dxfattribs={"font": unused})
        doc.modelspace().add_text("A")
        origin = FontSource("http://unused.test/font", "1" * 64)
        catalog = FontCatalog(dict.fromkeys((unused, NAME), origin), Path("unused"))
        with patch.object(catalog, "materialize", return_value=None) as materialize:
            prepare_styles(doc, catalog)
        self.assertEqual([call.args[0] for call in materialize.call_args_list], [NAME, unused])

    def test_refresh_adds_verified_font_and_preserves_other_evidence(self):
        layout = {"layout": "Model", "units": 4, "flags": [], "unverified_fonts": []}
        pinned = dict(layout, verified_fonts={NAME: "1" * 64})
        old = {"layouts": [layout]}
        new_assets = {"layouts": [pinned]}
        self.assertTrue(improves_font_evidence(old, new_assets))
        historical = {key: value for key, value in layout.items() if key != "units"}
        self.assertTrue(improves_font_evidence({"layouts": [historical]}, new_assets))
        self.assertFalse(improves_font_evidence(new_assets, new_assets))
        rotated = dict(pinned, verified_fonts={NAME: "2" * 64})
        self.assertTrue(improves_font_evidence(new_assets, {"layouts": [rotated]}))
        replacement = dict(pinned, verified_fonts={"other.shx": "3" * 64})
        self.assertFalse(improves_font_evidence(new_assets, {"layouts": [replacement]}))
        for regression in ({"flags": ["unsupported_viewports"]}, {"units": 0}, {"unverified_fonts": ["other.shx"]}):
            with self.subTest(regression=regression):
                self.assertFalse(improves_font_evidence(old, {"layouts": [pinned | regression]}))
