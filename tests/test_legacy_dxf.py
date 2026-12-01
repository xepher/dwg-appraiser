import unittest
from pathlib import Path
from subprocess import CompletedProcess
from tempfile import TemporaryDirectory
from unittest.mock import patch

from ezdxf.filemanagement import new, readfile

from phase1.cad import convert_dwg
from phase1.ingest import read_json, write_geometry
from phase1.legacy_dxf import strip_null_root_entries


class LegacyDictionaryTests(unittest.TestCase):
    def test_converter_repairs_staged_r2000_root_without_changing_source(self):
        with TemporaryDirectory() as folder:
            root = Path(folder)
            source, destination = root / "drawing.dwg", root / "converted.dxf"
            clean = root / "fixture.dxf"
            drawing = new("R2000")
            drawing.modelspace().add_line((0, 0), (123, 45))
            drawing.rootdict.add_new_dict("ACAD_SCALELIST")
            drawing.saveas(clean)
            original = clean.read_bytes()
            eol = b"\r\n" if b"\r\n" in original else b"\n"
            lines = original.splitlines(keepends=True)
            index = next(i for i in range(1, len(lines) - 2)
                         if lines[i].strip() == b"ACAD_SCALELIST"
                         and lines[i - 1].strip() == b"3" and lines[i + 1].strip() in (b"350", b"360")) + 3
            marker = eol.join([b"  3", b"", b"350", b"0", b"360", b"0", b""])
            malformed = b"".join(lines[:index]) + marker + b"".join(lines[index:])
            clean.write_bytes(malformed)
            with self.assertRaisesRegex(ValueError, "Invalid handle 0"):
                readfile(clean)

            def run(args, *, cwd=None, **_kwargs):
                if cwd is not None:
                    (cwd / args[2]).write_bytes(malformed)
                return CompletedProcess(args, 0, b"dwg2dxf 0.15\n", b"")

            for version, expected, normalized in [(b"AC1015", original, 1), (b"AC1032", malformed, 0)]:
                with self.subTest(version=version), TemporaryDirectory(dir=root) as work:
                    source.write_bytes(version + b" fixture")
                    destination = Path(work) / destination.name
                    with patch("phase1.cad.subprocess.run", side_effect=run):
                        metadata = convert_dwg(source, destination, root / "converter.exe")
                    self.assertEqual(source.read_bytes(), version + b" fixture")
                    self.assertEqual(destination.read_bytes(), expected)
                    self.assertEqual(metadata["removed_root_placeholders"], normalized)
                    if normalized:
                        entity, = readfile(destination).modelspace().query("LINE")
                        self.assertEqual(tuple(entity.dxf.end), (123, 45, 0))
                        self.assertEqual(strip_null_root_entries(destination), 0)

    def test_compact_sheet_serialization_keeps_coordinates_and_unicode(self):
        with TemporaryDirectory() as folder:
            path = Path(folder) / "sheet.json"
            sheet = {"name": "模型\n空间", "entities": [{"text": "尺寸", "segments": [[[0, 1], [2, 3]]]}]}
            write_geometry(path, sheet)
            self.assertEqual(read_json(path), sheet)
            self.assertIn(b'"entities":[{', path.read_bytes())

    def test_compact_sheet_rejects_nonfinite_coordinates(self):
        with TemporaryDirectory() as folder:
            path = Path(folder) / "sheet.json"
            sheet = {"entities": [{"segments": [[[0, 1], [2, float("nan")]]]}]}
            with self.assertRaisesRegex(ValueError, "non-finite segment"):
                write_geometry(path, sheet)
