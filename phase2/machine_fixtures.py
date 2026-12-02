"""Create CAD fixtures and their truth before any review runs."""

import subprocess
from collections import Counter
from pathlib import Path
from tempfile import TemporaryDirectory

from ezdxf import bbox
from ezdxf.entities.insert import Insert
from ezdxf.entities.leader import Leader
from ezdxf.entities.lwpolyline import LWPolyline
from ezdxf.filemanagement import new, readfile

from phase1.cad import convert_dwg
from phase1.ingest import file_hash, write_json
from phase1.step import occt
from phase2.acceptance import load_document

SCOPE = "generated-cad-rules-v2"
CATEGORIES = ("text_overlap", "leader_crossing", "outside_frame", "title")
OUTLINE_LAYER = "OUTLINE"


def write_box(path: Path, dimensions: tuple[int, int, int]):
    solid = occt.BRepPrimAPI.BRepPrimAPI_MakeBox(*dimensions).Shape()
    writer = occt.STEPControl.STEPControl_Writer()
    success = occt.IFSelect.IFSelect_RetDone
    if writer.Transfer(solid, occt.STEPControl.STEPControl_AsIs) != success or writer.Write(str(path)) != success:
        raise ValueError("Cannot write the generated STEP box")


def write_drawing(path: Path, width: int, height: int, defect: str | None):
    doc = new("R2000", units=4)
    doc.styles.get("Standard").dxf.font = "Arial.ttf"
    doc.layers.new(OUTLINE_LAYER)
    model = doc.modelspace()
    model.add_lwpolyline([(0, 0), (200, 0), (200, 140), (0, 140)], close=True)
    model.add_lwpolyline([(30, 35), (30 + width, 35), (30 + width, 35 + height), (30, 35 + height)],
                         close=True, dxfattribs={"layer": OUTLINE_LAYER})
    title = doc.blocks.new("TITLE")
    title.add_lwpolyline([(0, 0), (52, 0), (52, 14), (0, 14)], close=True)
    title.add_attdef("NUMBER", (4, 4), height=4)
    block = model.add_blockref("TITLE", (140, 12))
    block.add_auto_attribs({"NUMBER": "" if defect == "title" else "CAD-A"})
    area = None
    if defect == "text_overlap":
        text = model.add_text("TEST", height=6, dxfattribs={"insert": (150, 51)})
        text_box = bbox.extents([text])
        area = [text_box.extmin.x, text_box.extmin.y, text_box.extmax.x, text_box.extmax.y]
        y = (area[1] + area[3]) / 2
        model.add_line((area[0] - 2, y), (area[2] + 2, y))
    elif defect == "leader_crossing":
        model.add_leader([(144, 74), (176, 106)])
        model.add_leader([(144, 106), (176, 74)])
        area = [159, 89, 161, 91]
    elif defect == "outside_frame":
        model.add_line((204, 76), (212, 76))
        area = [203, 75, 213, 77]
    elif defect == "title":
        area = [140, 12, 192, 26]
    doc.saveas(path)
    return [] if defect is None else [{"category": defect, "layout": "Model", "layout_bounds": area}]


def drawing_signature(path: Path):
    def xyz(point):
        return tuple(round(value, 6) for value in point)

    def entity_signature(entity):
        kind, attrs = entity.dxftype(), entity.dxf
        if isinstance(entity, LWPolyline):
            return kind, attrs.layer, entity.closed, tuple(xyz(p) for p in entity.get_points("xy"))
        if isinstance(entity, Leader):
            return kind, tuple(xyz(p) for p in entity.vertices)
        if isinstance(entity, Insert):
            fields = tuple(sorted((att.dxf.tag, att.dxf.text) for att in entity.attribs if att.dxf.text))
            return kind, attrs.name, xyz(attrs.insert), fields
        if kind == "LINE":
            return kind, xyz(attrs.start), xyz(attrs.end)
        if kind in ("TEXT", "ATTDEF"):
            return kind, xyz(attrs.insert), round(attrs.height, 6), attrs.text, attrs.style
        raise ValueError(f"Unexpected entity in generated CAD fixture: {kind}")

    document = readfile(path)
    return (document.units, Counter(map(entity_signature, document.modelspace())),
            Counter(map(entity_signature, document.blocks["TITLE"])))


def validate_roundtrip(original: Path, decoded: Path):
    if drawing_signature(original) != drawing_signature(decoded):
        raise ValueError("DWG round-trip changed fixture geometry or a labeled defect")


def fixture_case(index):
    defect = (None, None, None, None, *CATEGORIES)[index - 1]
    return (80 + index * 4, 54 + index * 2, 9 + index), defect


def generate(output: Path, converter: Path, decoder: Path, policy_path: Path, customer: str):
    if not customer.strip() or len(customer) > 120:
        raise ValueError("Provide a valid synthetic customer")
    converter = converter.resolve(strict=True)
    decoder = decoder.resolve(strict=True)
    output = output.resolve()
    output.mkdir()
    base_policy, _ = load_document(policy_path)
    policy = {**base_policy, "version": SCOPE,
              "required_layers": [OUTLINE_LAYER], "required_title_fields": ["NUMBER"],
              "title_block_names": ["TITLE"], "model_space_exempt_rules": ["paper", "scale"],
              "visual_weight": 0}
    write_json(output / "rules.json", policy)
    samples, cases = [], []
    for index in range(1, len(CATEGORIES) + 5):
        unit = f"MACHINE-{index:02d}"
        step, dxf, dwg = (output / f"{unit}.{suffix}" for suffix in ("step", "dxf", "dwg"))
        dimensions, defect = fixture_case(index)
        write_box(step, dimensions)
        truth = write_drawing(dxf, dimensions[0], dimensions[1], defect)
        result = subprocess.run([str(converter), "--as", "r2000", "-o", dwg.name, dxf.name],
                                cwd=output, capture_output=True, check=False, timeout=30)
        if result.returncode or not dwg.is_file() or not dwg.stat().st_size:
            raise ValueError(f"Cannot convert generated drawing {unit}")
        roundtrip = output / f"{unit}.verified.dxf"
        with TemporaryDirectory(dir=output) as scratch:
            decoded = Path(scratch) / "decoded.dxf"
            convert_dwg(dwg, decoded, decoder)
            validate_roundtrip(dxf, decoded)
            decoded.replace(roundtrip)
        samples.append({"customer": customer, "unit_no": unit, "unit_kind": "part", "revision": "1",
                        "step": step.name, "dwg": dwg.name})
        cases.append({"unit_no": unit, "revision": "1", "step": step.name, "dwg": dwg.name,
                      "step_sha256": file_hash(step), "dwg_sha256": file_hash(dwg),
                      "design_dxf": dxf.name, "design_dxf_sha256": file_hash(dxf),
                      "roundtrip": roundtrip.name, "roundtrip_sha256": file_hash(roundtrip), "defects": truth})
    write_json(output / "manifest.json", {"schema_version": 1, "samples": samples})
    write_json(output / "truth.json", {"schema_version": 1, "scope": SCOPE, "customer": customer,
                                       "policy_sha256": file_hash(output / "rules.json"), "cases": cases})
