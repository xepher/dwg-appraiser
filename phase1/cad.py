"""Read a DWG through an isolated DXF conversion, then record and render its sheets."""

import math
import random
import re
import shutil
import subprocess
from collections import Counter
from itertools import pairwise
from pathlib import Path, PureWindowsPath
from typing import cast

import numpy as np
from ezdxf.addons.drawing import config, recorder
from ezdxf.addons.drawing.frontend import Frontend
from ezdxf.addons.drawing.properties import RenderContext
from ezdxf.entities.attrib import BaseAttrib
from ezdxf.entities.insert import Insert
from ezdxf.entities.lwpolyline import LWPolyline
from ezdxf.entities.mtext import MText
from ezdxf.entities.polyline import Polyline
from ezdxf.entities.text import Text
from ezdxf.entities.viewport import Viewport
from ezdxf.filemanagement import readfile
from ezdxf.fonts import fonts
from ezdxf.lldxf.const import VSF_PERSPECTIVE_MODE
from ezdxf.lldxf.validator import make_table_key
from ezdxf.math import BoundingBox2d
from ezdxf.tools.text import MTextContext, MTextParser, TokenType

from phase1.font_assets import CachedFont, FontCatalog, font_key
from phase1.legacy_dxf import strip_null_root_entries
from phase1.raster import render_png

TEXT_TYPES = {"TEXT", "MTEXT", "ATTRIB", "ATTDEF"}
FLATTENING_DISTANCE = 0.01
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
        return record.lines.np_vertices().reshape(-1, 2, 2)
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
    def __init__(self, configured_styles: dict[str, CachedFont | None] | None = None):
        super().__init__()
        self.check_inline_fonts = configured_styles is not None
        self.configured_styles = configured_styles or {}
        self.unverified_styles: set[str] = set()
        self.inline_fonts: set[str] = set()
        self.viewport = None
        self.item_stack = []
        self.entities = []
        self.bounds = BoundingBox2d()

    def enter_entity(self, entity, properties):
        self.item_stack.append((entity, None))

    def exit_entity(self, entity):
        _, item = self.item_stack.pop()
        if item is None:
            return
        pieces = item["segments"]
        if len(pieces) == 1:
            item["segments"] = pieces[0]
        elif pieces:
            item["segments"] = np.concatenate(pieces)

    def record_font_evidence(self, entity, plain_text: str):
        style = make_table_key(entity.dxf.style)
        font = self.configured_styles.get(style)
        text_entity = entity
        if isinstance(entity, BaseAttrib) and entity.has_embedded_mtext_entity:
            text_entity = entity.virtual_mtext_entity()
            plain_text = entity.plain_mtext()
        inline_fonts = inline_text_fonts(text_entity)
        self.inline_fonts.update(inline_fonts)
        if font and (inline_fonts or not font.supports(plain_text)):
            self.unverified_styles.add(style)

    def store(self, record, properties):
        super().store(record, properties)
        bbox = record.bbox()
        if not bbox.has_data:
            return
        self.bounds.extend((bbox.extmin, bbox.extmax))
        if not self.item_stack:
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
                item["text"] = cast(str, entity.plain_text())
                item["text_style"] = entity.dxf.style
                if self.check_inline_fonts:
                    self.record_font_evidence(entity, item["text"])
                height = entity.dxf.char_height if isinstance(entity, MText) else entity.dxf.height
                item["text_height"] = height * (viewport["scale"] if viewport else 1.0)
            self.item_stack[-1] = (entity, item)
            self.entities.append(item)
        else:
            old = item["bounds"]
            item["bounds"] = [min(old[0], bounds[0]), min(old[1], bounds[1]), max(old[2], bounds[2]), max(old[3], bounds[3])]
        if item["kind"] not in TEXT_TYPES:
            lines = segments(record)
            if len(lines):
                item["segments"].append(lines)


class SheetFrontend(Frontend):
    def __init__(self, document, backend):
        drawing_config = config.Configuration(
            color_policy=config.ColorPolicy.BLACK,
            background_policy=config.BackgroundPolicy.WHITE,
            image_policy=config.ImagePolicy.IGNORE,
            max_flattening_distance=FLATTENING_DISTANCE,
        )
        context = RenderContext(document)
        for style, resource in backend.configured_styles.items():
            if resource is not None:
                context.fonts[style] = resource.face
        super().__init__(context, backend, drawing_config)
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


def inline_text_fonts(entity) -> set[str]:
    if not isinstance(entity, MText) or r"\f" not in entity.text.lower():
        return set()
    context = MTextContext()
    base_face = context.font_face
    families = {PureWindowsPath(token.ctx.font_face.family).name for token in MTextParser(entity.text, context)
                if token.type in (TokenType.WORD, TokenType.STACK) and token.ctx.font_face is not base_face}
    families.discard("")
    return families


def prepare_styles(document, font_catalog):
    if font_catalog is None:
        return None
    style_fonts = {make_table_key(style.dxf.name): font_key(style.dxf.font) for style in document.styles}
    candidates = set(style_fonts.values()) & font_catalog.sources.keys()
    used = set()
    if len(candidates) > 1:
        used = {style_fonts.get(make_table_key(entity.dxf.style))
                for entity in document.entitydb.values() if isinstance(entity, (MText, Text)) and entity.is_alive}
    preferred = candidates & used
    prepared = font_catalog.prepare(sorted(preferred) + sorted(candidates - preferred))
    return {style: prepared[name] for style, name in style_fonts.items() if name in prepared}


def sheet_fonts(document, backend):
    styles = {make_table_key(style.dxf.name): style for style in document.styles}
    visible = {make_table_key(entity["text_style"]) for entity in backend.entities if entity["text_style"]}
    requested, unverified, verified = set(backend.inline_fonts), set(backend.inline_fonts), {}
    for key in visible & styles.keys():
        style = styles[key]
        if bigfont := style.dxf.bigfont:
            requested.add(bigfont)
            unverified.add(bigfont)
        if not (name := style.dxf.font):
            continue
        requested.add(name)
        loaded = backend.configured_styles.get(key)
        if loaded and key not in backend.unverified_styles:
            verified[name] = loaded.sha256
        elif key in backend.configured_styles or not fonts.font_manager.has_font(name):
            unverified.add(name)
    return sorted(requested), sorted(unverified), {name: digest for name, digest in verified.items() if name not in unverified}


def export_sheets(dxf: Path, output: Path, *, font_catalog: FontCatalog | None = None):
    document = readfile(dxf)
    configured_styles = prepare_styles(document, font_catalog)
    sheets = []
    unrendered = []
    model = document.modelspace()
    layouts = [sheet for sheet in document.layouts if sheet.name != "Model"] + [model]
    for sheet in layouts:
        if sheet.name == "Model" and sheets:
            break
        sheet_viewports = [vp for vp in sheet.query("VIEWPORT") if isinstance(vp, Viewport) and vp.dxf.id == 1]
        ambiguous = [vp.dxf.handle for vp in sheet_viewports if vp.dxf.status > 1 or len(sheet_viewports) > 1]
        backend = SheetRecorder(configured_styles)
        frontend = SheetFrontend(document, backend)
        omitted_viewports, has_model_views = render_layout(frontend, sheet)
        player = backend.player()
        bbox = backend.bounds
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
        requested_fonts, unverified_fonts, verified_fonts = sheet_fonts(document, backend)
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
        if verified_fonts:
            sheets[-1]["verified_fonts"] = verified_fonts
    if not sheets:
        raise ValueError("DWG has no drawable layout or model-space geometry")
    return sheets, unrendered
