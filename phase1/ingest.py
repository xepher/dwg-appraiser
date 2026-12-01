"""Run the Phase 1 extraction and ingest pipeline on a manifest of paired files."""

import hashlib
import json
import shutil
import statistics
import subprocess
import sys
from pathlib import Path
from tempfile import TemporaryDirectory

from phase1.cad import convert_dwg, export_sheets
from phase1.storage import FEATURE_VERSION, PIPELINE_VERSION, store_sample


def write_json(path: Path, data):
    path.write_text(json.dumps(data, ensure_ascii=False, allow_nan=False, indent=2) + "\n", encoding="utf-8")


def write_geometry(path: Path, sheet: dict):
    encode = json.JSONEncoder(ensure_ascii=False, allow_nan=False, separators=(",", ":")).encode
    metadata = {key: value for key, value in sheet.items() if key != "entities"}
    with path.open("w", encoding="utf-8", newline="\n") as stream:
        # Serialize one entity at a time so no complete JSON string is built in memory.
        stream.write(encode(metadata)[:-1] + ',"entities":[' if metadata else '{"entities":[')
        for index, entity in enumerate(sheet["entities"]):
            if index:
                stream.write(",")
            stream.write(encode(entity))
        stream.write("]}\n")


def read_json(path: Path):
    try:
        return json.loads(path.read_text(encoding="utf-8-sig"))
    except (OSError, ValueError) as exc:
        raise ValueError(f"Could not read JSON from {path.name}: {exc}") from exc


def load_samples(manifest: Path):
    data = read_json(manifest)
    if data.get("schema_version") != 1 or not data.get("samples"):
        raise ValueError("Manifest needs schema_version 1 and a nonempty samples list")
    identities = set()
    for given in data["samples"]:
        sample = dict(given)
        for field in ("customer", "unit_no", "unit_kind", "revision", "step", "dwg"):
            if not isinstance(sample.get(field), str) or not sample[field].strip():
                raise ValueError(f"Manifest sample needs {field}")
            sample[field] = sample[field].strip()
        sample.setdefault("drawing_no", sample["unit_no"])
        sample.setdefault("drawing_revision", sample["revision"])
        sample.setdefault("review_status", "pending")
        for field in ("drawing_no", "drawing_revision"):
            if not isinstance(sample[field], str) or not sample[field].strip():
                raise ValueError(f"Manifest sample needs {field}")
        state = sample["review_status"]
        if state not in ("approved", "pending", "pilot", "rejected"):
            raise ValueError(f"Invalid review_status: {state}")
        if state in ("approved", "rejected") and (
            not isinstance(sample.get("approval_ref"), str) or not sample["approval_ref"].strip()
        ):
            raise ValueError(f"A drawing marked {state} needs its approval_ref")
        for role, extensions in (("step", {".step", ".stp"}), ("dwg", {".dwg"})):
            actual = (manifest.parent / sample[role]).resolve()
            if actual.suffix.lower() not in extensions:
                raise ValueError(f"Unexpected {role} suffix: {actual.name}")
            sample[role] = actual
            sample.setdefault(f"{role}_source", str(actual))
        identity = tuple(sample[key] for key in ("customer", "unit_no", "revision", "drawing_no", "drawing_revision"))
        if identity in identities:
            raise ValueError(f"Duplicate manifest sample identity: {identity}")
        identities.add(identity)
        yield sample


def file_hash(path: Path) -> str:
    with path.open("rb") as stream:
        return hashlib.file_digest(stream, "sha256").hexdigest()


def snapshot(original: Path, working: Path):
    before = original.stat()
    shutil.copyfile(original, working)
    after = original.stat()
    if not before.st_size or (before.st_size, before.st_mtime_ns) != (after.st_size, after.st_mtime_ns):
        raise ValueError(f"Empty or changing source file: {original.name}")
    return file_hash(working)


def run_core(exe: Path, args: list[Path]):
    result = subprocess.run([str(exe), *(str(path) for path in args)], capture_output=True, timeout=180, check=False)
    if result.returncode:
        raise ValueError(f"{exe.name} failed: {result.stderr.decode(errors='replace').strip()}")
    try:
        return json.loads(result.stdout)
    except ValueError as exc:
        raise ValueError(f"{exe.name} returned invalid JSON") from exc


def aggregate_metrics(sheets):
    layouts = [sheet["metrics"] for sheet in sheets]
    counts = {}
    for key in ("entity_count", "text_count", "text_line_overlap_count", "out_of_frame_count", "title_candidate_count"):
        values = [layout[key] for layout in layouts]
        counts[key] = sum(values) if all(value is not None for value in values) else None
    formats = [layout["paper_mm"] for layout in layouts if layout["paper_mm"] is not None]
    largest = sorted(max(formats, key=lambda dims: dims[0] * dims[1])) if formats else None
    blank = [layout["blank_fraction"] for layout in layouts if layout["blank_fraction"] is not None]
    relative_heights = [layout["text_height_to_frame_height"] for layout in layouts
                        if layout["text_height_to_frame_height"] is not None]
    scales = [scale for layout in layouts for scale in layout["viewport_scales"] if scale > 0]
    return {**counts, "sheet_count": len(layouts), "blank_fraction": statistics.fmean(blank) if blank else None,
            "paper_long_mm": largest[1] if largest else None, "paper_short_mm": largest[0] if largest else None,
            "layer_count": len({layer for layout in layouts for layer in layout["layers"]}),
            "text_height_to_frame_height": statistics.median(relative_heights) if relative_heights else None,
            "viewport_count": len(scales), "viewport_scale_median": statistics.median(scales) if scales else None}


def ingest_sample(conn, objects, sample, converter: Path, core_dir: Path, work: Path, *, keep_existing=False):
    suffix = ".exe" if sys.platform == "win32" else ""
    with TemporaryDirectory(prefix="cad-", dir=work) as temporary:
        root = Path(temporary)
        step = root / "source.step"
        dwg = root / "source.dwg"
        step_hash, dwg_hash = snapshot(sample["step"], step), snapshot(sample["dwg"], dwg)
        measurements_path = root / "measurements.json"
        result = subprocess.run([sys.executable, "-m", "phase1.step", str(step), str(measurements_path)],
                                capture_output=True, timeout=180, check=False)
        if result.returncode:
            raise ValueError(f"STEP extraction failed for {sample['step'].name}: {result.stderr.decode(errors='replace').strip()}")
        measurements = read_json(measurements_path)
        features = run_core(core_dir / f"phase1-features{suffix}", [measurements_path])
        if features["version"] != FEATURE_VERSION:
            raise ValueError("Rust feature version differs from the database contract")
        dxf = root / "converted.dxf"
        conversion = convert_dwg(dwg, dxf, converter)
        sheets, unrendered = export_sheets(dxf, root)
        reports, slices = [], []
        image_paths = {}
        for sheet in sheets:
            geometry = root / f"{sheet['slug']}.json"
            write_geometry(geometry, sheet)
            del sheet["entities"]
            report = run_core(core_dir / f"phase1-layout{suffix}", [geometry, root])
            reports.append(report)
            image_paths[sheet["slug"]] = (root / sheet["png"], geometry)
            slices.extend(dict(mapping, layout=sheet["name"]) for mapping in report["slices"])
        if file_hash(sample["step"]) != step_hash or file_hash(sample["dwg"]) != dwg_hash:
            raise ValueError("Source file changed during extraction")
        customer = sample["customer"]
        model = objects.put(customer, step)
        drawing = objects.put(customer, dwg)
        converted = objects.put(customer, dxf)
        for mapping in slices:
            mapping["asset"] = objects.put(customer, root / mapping["file"])
        for sheet, report in zip(sheets, reports, strict=True):
            png, geometry = image_paths[sheet["slug"]]
            report["png"] = objects.put(customer, png)
            report["geometry"] = objects.put(customer, geometry)
            report["units"] = sheet["units"]
            report["unsupported_viewports"] = sheet["unsupported_viewports"]
            report["ambiguous_sheet_viewports"] = sheet["ambiguous_sheet_viewports"]
            report["unverified_fonts"] = sheet["unverified_fonts"]
            report.pop("slices")
        flags = {f for report in reports for f in report["flags"]}
        if unrendered:
            flags.add("unrendered_paperspace_layouts")
        assets = {"step": model, "dwg": drawing, "dxf": converted, "layouts": reports,
                  "pipeline_version": PIPELINE_VERSION, "conversion": conversion,
                  "license": sample.get("license"), "unrendered_layouts": unrendered}
        unit_id, drawing_id, review_status = store_sample(conn, sample, model, drawing, measurements, features,
                                                          aggregate_metrics(reports), assets, slices,
                                                          keep_existing=keep_existing)
        return {"unit_id": unit_id, "drawing_id": drawing_id, "unit_no": sample["unit_no"],
                "customer": customer, "layouts": len(sheets), "slices": len(slices),
                "review_status": review_status, "measurements": measurements,
                "flags": sorted(flags), "unrendered_layouts": unrendered}
