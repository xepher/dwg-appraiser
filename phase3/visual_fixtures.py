"""Generate and certify owned DWGs for the two CAD-checkable visual claims."""

import subprocess
import sys
from collections import Counter
from pathlib import Path
from tempfile import TemporaryDirectory

from ezdxf import bbox
from ezdxf.entities.viewport import Viewport
from ezdxf.filemanagement import new, readfile
from ezdxf.lldxf.const import DXFError

from phase1.cad import convert_dwg
from phase1.ingest import file_hash, write_json
from phase2.acceptance import AcceptanceParser
from phase2.machine_fixtures import write_box

SCOPE = "observable-visual-geometry-v1"
CATEGORIES = ("annotation_density", "layout_balance")
NAMES = tuple(f"VISUAL-{i:02d}" for i in range(1, 5))


def write_design(path, index):
    doc = new("R2000", units=4)
    doc.styles.get("Standard").dxf.font = "Arial.ttf"
    model = doc.modelspace()
    width, height = 85 + index * 7, 48 + index * 3
    model.add_lwpolyline([(0, 0), (width, 0), (width, height), (0, height)], close=True)
    if index <= 2:
        model.add_text("CHECK", height=9, dxfattribs={"insert": (20, 82)})
        model.add_text("CHECK", height=9, dxfattribs={"insert": (26 if index == 2 else 85, 84)})
    else:
        sheet = doc.layouts.new("Sheet")
        sheet.page_setup(size=(297, 210), margins=(0, 0, 0, 0), units="mm")
        sheet.add_lwpolyline([(0, 0), (297, 0), (297, 210), (0, 210)], close=True)
        for slot, x in enumerate((88, 137 if index == 4 else 213), 2):
            sheet.add_viewport(center=(x, 102), size=(92, 100), view_center_point=(width / 2, height / 2),
                               view_height=135, status=slot)
    doc.saveas(path)
    return width, height


def signature(document):
    def points(value):
        return tuple(round(number, 7) for number in value)

    def describe(entity):
        attr = entity.dxf
        kind = entity.dxftype()
        if kind == "TEXT":
            return (kind, attr.text, points(attr.insert), attr.style, points((attr.height, attr.rotation, attr.width,
                                                                            attr.oblique, attr.halign, attr.valign)))
        if kind == "LWPOLYLINE":
            return kind, entity.closed, tuple(points(p) for p in entity.get_points("xyseb"))
        if kind == "VIEWPORT":
            return (kind, points(attr.center), points(attr.view_center_point), points(attr.view_target_point),
                    points(attr.view_direction_vector), points((attr.width, attr.height, attr.view_height, attr.view_twist_angle)),
                    entity.has_extended_clipping_path, attr.status > 0)
        raise ValueError("Unexpected entity in the controlled visual fixture")

    return (document.units, document.styles.get("Standard").dxf.font,
            {layout.name: Counter(describe(entity) for entity in layout if entity.dxftype() != "VIEWPORT" or entity.dxf.id != 1)
             for layout in document.layouts})


def verified_findings(design, decoded, index):
    expected = readfile(design)
    actual = readfile(decoded)
    if signature(expected) != signature(actual):
        raise ValueError("DWG readback differs from the controlled visual design")
    if index <= 2:
        layout, category = "Model", CATEGORIES[0]
        boxes = [bbox.extents([entity]) for entity in actual.modelspace().query("TEXT")]
        rectangles = [(box.extmin, box.extmax) for box in boxes]
    else:
        layout, category = "Sheet", CATEGORIES[1]
        rectangles = [entity.clipping_rect() for entity in actual.layouts.get(layout).query("VIEWPORT")
                      if isinstance(entity, Viewport) and entity.dxf.id != 1]
    (low_a, high_a), (low_b, high_b) = rectangles
    x0, y0 = max(low_a.x, low_b.x), max(low_a.y, low_b.y)
    x1, y1 = min(high_a.x, high_b.x), min(high_a.y, high_b.y)
    defects = [{"category": category, "layout": layout, "layout_bounds": [x0, y0, x1, y1]}] if x0 < x1 and y0 < y1 else []
    if bool(defects) != (index in (2, 4)):
        raise ValueError("Independent visual readback did not preserve the injected geometry")
    return defects


def generate(output, converter, decoder, customer):
    output = output.resolve()
    output.mkdir()
    cases = []
    for index, unit in enumerate(NAMES, 1):
        step, dwg, design, roundtrip = (output / f"{unit}.{ext}" for ext in ("step", "dwg", "dxf", "verified.dxf"))
        w, h = write_design(design, index)
        write_box(step, (w, h, 7 + index))
        result = subprocess.run([str(converter), "--as", "r2000", "-o", dwg.name, design.name], cwd=output,
                                capture_output=True, check=False, timeout=30)
        if result.returncode or not dwg.is_file():
            raise ValueError("The controlled visual DWG could not be generated")
        with TemporaryDirectory(dir=output) as scratch:
            decoded = Path(scratch) / "decoded.dxf"
            convert_dwg(dwg, decoded, decoder)
            defects = verified_findings(design, decoded, index)
            decoded.replace(roundtrip)
        case = {"unit_no": unit, "revision": "1", "defects": defects}
        for label, asset in (("step", step), ("dwg", dwg), ("design_dxf", design), ("roundtrip", roundtrip)):
            case[label] = asset.name
            case[f"{label}_sha256"] = file_hash(asset)
        cases.append(case)
    write_json(output / "truth.json", {"schema_version": 1, "scope": SCOPE, "customer": customer, "cases": cases})


def main():
    parser = AcceptanceParser(description=__doc__)
    parser.add_argument("output", type=Path)
    parser.add_argument("--converter", type=Path, required=True)
    parser.add_argument("--decoder", type=Path, required=True)
    parser.add_argument("--customer", required=True)
    args = parser.parse_args()
    try:
        generate(args.output, args.converter.resolve(strict=True), args.decoder.resolve(strict=True), args.customer)
    except (ValueError, OSError, RuntimeError, DXFError, subprocess.SubprocessError) as error:
        print(f"Visual fixture generation failed: {error}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
