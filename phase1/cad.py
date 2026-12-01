"""Read a DWG through an isolated DXF conversion, then record and render its sheets."""

import math
import random
import re
import shutil
import subprocess
from collections import Counter
from itertools import pairwise
from pathlib import Path

from ezdxf.addons.drawing import config, recorder
from ezdxf.addons.drawing.frontend import Frontend
from ezdxf.addons.drawing.matplotlib import MatplotlibBackend
from ezdxf.addons.drawing.properties import RenderContext
from ezdxf.entities.insert import Insert
from ezdxf.entities.lwpolyline import LWPolyline
from ezdxf.entities.mtext import MText
from ezdxf.entities.polyline import Polyline
from ezdxf.entities.text import Text
from ezdxf.entities.viewport import Viewport
from ezdxf.filemanagement import readfile
from ezdxf.fonts import fonts
from ezdxf.lldxf.const import VSF_PERSPECTIVE_MODE
from matplotlib.backends.backend_agg import FigureCanvasAgg
from matplotlib.figure import Figure

from phase1.legacy_dxf import strip_null_root_entries

TEXT_TYPES = {"TEXT", "MTEXT", "ATTRIB", "ATTDEF"}
FLATTENING_DISTANCE = 0.01
TARGET_DPI = 300
MAX_PIXELS = 24_000_000
EXTERNAL_TYPES = {"IMAGE", "OLE2FRAME", "ACAD_PROXY_ENTITY", "PDFUNDERLAY", "DGNUNDERLAY", "DWFUNDERLAY"}


def convert_dwg(source: Path, destination: Path, converter: Path) -> dict:
    with source.open("rb") as stream:
        version = stream.read(6)
    if not re.fullmatch(rb"AC10\d{2}", version):
        raise ValueError(f"Unrecognized DWG signature: {source.name}")
    scratch = destination.parent / "converter"
    scratch.mkdir()
    copy = scratch / "input.dwg"
    converted = scratch / "output.dxf"
    shutil.copyfile(source, copy)
    # LibreDWG 0.15 cannot open Windows verbatim paths passed as file arguments.
    result = subprocess.run(
        [str(converter), "-o", converted.name, copy.name],
        cwd=scratch, capture_output=True, timeout=180, check=False,
    )
    (scratch / "conversion.log").write_bytes(result.stdout + b"\n" + result.stderr)
    if result.returncode or not converted.is_file() or not converted.stat().st_size:
        raise ValueError(f"DWG conversion failed (exit {result.returncode}): {source.name}")
    converted.replace(destination)
    repairs = strip_null_root_entries(destination) if version == b"AC1015" else 0
    release = subprocess.run([str(converter), "--version"], capture_output=True, timeout=10, check=True)
    return {"dwg_version": version.decode("ascii"), "warnings": result.stderr.lower().count(b"warning:"),
            "converter_version": release.stdout.decode(errors="replace").strip(),
            "removed_root_placeholders": repairs}


def xy(point):
    return [float(point.x), float(point.y)]


def bounds_list(box):
    return [*xy(box.extmin), *xy(box.extmax)]


def segments(record):
    if isinstance(record, recorder.SolidLinesRecord):
        vertices = iter(record.lines.vertices())
        return [[xy(a), xy(b)] for a, b in zip(vertices, vertices, strict=True)]
    if isinstance(record, recorder.PathRecord):
        return [
            [xy(a), xy(b)]
            for path in record.path.sub_paths()
            for a, b in pairwise(path.flattening(FLATTENING_DISTANCE))
        ]
    if isinstance(record, recorder.PointsRecord):
        vertices = list(record.points.vertices())
        if len(vertices) == 2:
            return [[xy(vertices[0]), xy(vertices[1])]]
    return []


class SheetRecorder(recorder.Recorder):
    def __init__(self):
        super().__init__()
        self.viewport = None
        self.item_stack = []
        self.entities = []

    def enter_entity(self, entity, properties):
        self.item_stack.append((entity, None))

    def exit_entity(self, entity):
        self.item_stack.pop()

    def store(self, record, properties):
        super().store(record, properties)
        if not self.item_stack:
            return
        bbox = record.bbox()
        if not bbox.has_data:
            return
        bounds = bounds_list(bbox)
        if not all(math.isfinite(value) for value in bounds):
            raise ValueError("Drawing contains non-finite sheet coordinates")
        entity, item = self.item_stack[-1]
        if item is None:
            kind = entity.dxftype()
            viewport = self.viewport
            item = {
                "kind": kind,
                "handle": entity.dxf.handle,
                "root_handle": properties.handle,
                "root_kind": self.item_stack[0][0].dxftype(),
                "layer": properties.layer,
                "block_path": [
                    {"handle": parent.dxf.handle, "insert_matrix": list(parent.matrix44())}
                    for parent, _ in self.item_stack[:-1] if isinstance(parent, Insert)
                ],
                "viewport": viewport["handle"] if viewport else None,
                "bounds": bounds,
                "segments": [],
                "closed": isinstance(entity, (LWPolyline, Polyline)) and entity.is_closed,
                "text": None,
                "text_height": None,
                "text_style": None,
            }
            if isinstance(entity, (MText, Text)):
                item["text"] = entity.plain_text()
                item["text_style"] = entity.dxf.style
                height = entity.dxf.char_height if isinstance(entity, MText) else entity.dxf.height
                item["text_height"] = height * (viewport["scale"] if viewport else 1.0)
            self.item_stack[-1] = (entity, item)
            self.entities.append(item)
        else:
            old = item["bounds"]
            item["bounds"] = [min(old[0], bounds[0]), min(old[1], bounds[1]), max(old[2], bounds[2]), max(old[3], bounds[3])]
        if item["kind"] not in TEXT_TYPES:
            item["segments"].extend(segments(record))


class SheetFrontend(Frontend):
    def __init__(self, document, backend):
        drawing_config = config.Configuration(
            color_policy=config.ColorPolicy.BLACK,
            background_policy=config.BackgroundPolicy.WHITE,
            image_policy=config.ImagePolicy.IGNORE,
            max_flattening_distance=FLATTENING_DISTANCE,
        )
        super().__init__(RenderContext(document), backend, drawing_config)
        self.viewports = []
        self.sheet_backend = backend

    def draw_viewport(self, vp):
        if vp.dxf.status < 1:
            return
        handle = vp.dxf.handle
        if not vp.is_top_view or vp.dxf.flags & VSF_PERSPECTIVE_MODE:
            return
        matrix = vp.get_transformation_matrix()
        origin = matrix.transform((0, 0, 0))
        x = matrix.transform_direction((1, 0, 0))
        y = matrix.transform_direction((0, 1, 0))
        first, last = vp.clipping_rect()
        entry = {
            "handle": handle,
            "bounds": [*xy(first), *xy(last)],
            "scale": vp.get_scale(),
            "rotation_deg": vp.dxf.view_twist_angle,
            "model_to_layout": [x.x, y.x, origin.x, x.y, y.y, origin.y],
            "rectangular_clip": not vp.has_extended_clipping_path,
        }
        self.viewports.append(entry)
        self.sheet_backend.viewport = entry
        try:
            super().draw_viewport(vp)
        finally:
            self.sheet_backend.viewport = None


def paper_dimensions(sheet):
    if sheet.name == "Model":
        return None
    settings = sheet.dxf_layout.dxf
    if settings.plot_paper_units not in (0, 1) or settings.paper_width <= 0 or settings.paper_height <= 0:
        return None
    factor = 25.4 if settings.plot_paper_units == 0 else 1.0
    dims = [settings.paper_width * factor, settings.paper_height * factor]
    if settings.plot_rotation in (1, 3):
        dims.reverse()
    return dims


def render_png(player, bounds, paper, path):
    x0, y0, x1, y1 = bounds
    side = max(x1 - x0, y1 - y0)
    pad = side * 0.015
    bounds = [x0 - pad, y0 - pad, x1 + pad, y1 + pad]
    ww, hh = bounds[2] - bounds[0], bounds[3] - bounds[1]
    target_side = (max(paper) if paper else 420.0) * TARGET_DPI / 25.4
    scale = min(target_side / max(ww, hh), math.sqrt(MAX_PIXELS / (ww * hh)))
    width, height = max(1, round(ww * scale)), max(1, round(hh * scale))
    figure = Figure(figsize=((width + 0.01) / TARGET_DPI, (height + 0.01) / TARGET_DPI), dpi=TARGET_DPI)
    canvas = FigureCanvasAgg(figure)
    axes = figure.add_axes((0, 0, 1, 1))
    player.replay(MatplotlibBackend(axes, adjust_figure=False))
    axes.set(xlim=(bounds[0], bounds[2]), ylim=(bounds[1], bounds[3]), aspect="auto")
    axes.set_axis_off()
    axes.set_position((0, 0, 1, 1))
    canvas.print_png(path)
    width, height = canvas.get_width_height()
    return {"bounds": bounds, "width": width, "height": height, "target_dpi": TARGET_DPI}


def active_model_viewports(sheet):
    return [viewport for viewport in sheet.query("VIEWPORT")
            if isinstance(viewport, Viewport) and viewport.dxf.id != 1 and viewport.dxf.status > 0]


def has_external_graphics(document, layouts):
    visited = set()
    pending = list(layouts)
    while pending:
        for entity in pending.pop():
            if entity.dxftype() in EXTERNAL_TYPES:
                return True
            if not isinstance(entity, Insert):
                continue
            name = entity.dxf.name.casefold()
            if name in visited:
                continue
            visited.add(name)
            block = document.blocks.get(name)
            if block is None or block.block.is_xref or block.block.is_xref_overlay:
                return True
            pending.append(block)
    return False


def render_layout(frontend, sheet):
    active = active_model_viewports(sheet)
    for viewport in active:
        # ezdxf may otherwise discard a real model-space viewport with status 1.
        viewport.dxf.status += 1
    state = random.getstate()
    try:
        # ezdxf jitters HATCH origins. Preserve that behavior reproducibly per sheet.
        random.seed(0)
        frontend.draw_layout(sheet, filter_func=lambda entity: not isinstance(entity, Viewport)
                             or entity.dxf.id != 1)
    finally:
        random.setstate(state)
        for viewport in active:
            viewport.dxf.status -= 1
    expected = {viewport.dxf.handle for viewport in active}
    rendered = {viewport["handle"] for viewport in frontend.viewports}
    return sorted(expected - rendered), bool(active)


def sheet_flags(document, layouts, frontend, omitted, ambiguous, unverified_fonts):
    flags = []
    if omitted:
        flags.append("unsupported_viewports")
    if ambiguous:
        flags.append("ambiguous_sheet_viewport")
    if any(not viewport["rectangular_clip"] for viewport in frontend.viewports):
        flags.append("non_rectangular_viewport_clip")
    if has_external_graphics(document, layouts):
        flags.append("external_or_proxy_graphics")
    if unverified_fonts:
        flags.append("font_substitution_possible")
    return flags


def export_sheets(dxf: Path, output: Path):
    document = readfile(dxf)
    sheets = []
    unrendered = []
    model = document.modelspace()
    layouts = [sheet for sheet in document.layouts if sheet.name != "Model"] + [model]
    for sheet in layouts:
        if sheet.name == "Model" and sheets:
            break
        sheet_viewports = [vp for vp in sheet.query("VIEWPORT") if isinstance(vp, Viewport) and vp.dxf.id == 1]
        ambiguous = [vp.dxf.handle for vp in sheet_viewports if vp.dxf.status > 1 or len(sheet_viewports) > 1]
        backend = SheetRecorder()
        frontend = SheetFrontend(document, backend)
        omitted_viewports, has_model_views = render_layout(frontend, sheet)
        player = backend.player()
        bbox = player.bbox()
        if not bbox.has_data or max(bbox.size) <= 0:
            if has_model_views or ambiguous:
                unrendered.append({"layout": sheet.name, "omitted_viewports": omitted_viewports,
                                   "ambiguous_sheet_viewports": ambiguous})
            continue
        bounds = bounds_list(bbox)
        if not all(math.isfinite(value) for value in bounds):
            raise ValueError(f"Invalid drawing bounds for layout {sheet.name}")
        paper = paper_dimensions(sheet)
        slug = f"sheet-{len(sheets) + 1:02d}"
        png = output / f"{slug}.png"
        render = render_png(player, bounds, paper, png)
        inventory = Counter(entity.dxftype() for entity in sheet)
        visible_styles = {entity["text_style"] for entity in backend.entities if entity["text_style"]}
        requested_fonts = sorted({style.dxf.font for style in document.styles
                                  if style.dxf.name in visible_styles and style.dxf.font})
        unverified_fonts = [name for name in requested_fonts if not fonts.font_manager.has_font(name)]
        flags = sheet_flags(document, [sheet, model] if has_model_views else [sheet], frontend,
                            omitted_viewports, ambiguous, unverified_fonts)
        attributes = [
            {"block": entity.dxf.name, "handle": entity.dxf.handle,
             "fields": {attr.dxf.tag: attr.dxf.text for attr in entity.attribs}}
            for entity in sheet.query("INSERT") if isinstance(entity, Insert) and entity.attribs
        ]
        sheets.append({
            "name": sheet.name, "slug": slug, "png": png.name,
            "units": document.units, "paper_mm": paper, "render": render,
            "entities": backend.entities, "inventory": dict(inventory),
            "viewports": frontend.viewports, "unsupported_viewports": omitted_viewports,
            "ambiguous_sheet_viewports": ambiguous,
            "attributes": attributes, "flags": flags,
            "requested_fonts": requested_fonts, "unverified_fonts": unverified_fonts,
        })
    if not sheets:
        raise ValueError("DWG has no drawable layout or model-space geometry")
    return sheets, unrendered
