"""Render recorded drawing geometry to a PNG with a fixed canvas transform."""

import math
from collections.abc import Sequence
from typing import cast

import numpy as np
from ezdxf.addons.drawing import recorder
from ezdxf.addons.drawing.matplotlib import SCATTER_POINT_SIZE, MatplotlibBackend
from matplotlib import rcParams
from matplotlib.axes import Axes
from matplotlib.backends.backend_agg import FigureCanvasAgg
from matplotlib.collections import Collection
from matplotlib.figure import Figure
from matplotlib.path import Path
from matplotlib.transforms import Transform

TARGET_DPI = 300
MAX_PIXELS = 24_000_000
LINE_BATCH_SIZE = 65_536


class CanvasAxes(Axes):
    # The canvas extent is known from the recorder, so artists need no autoscale pass.
    def add_line(self, line):
        self.add_artist(line)
        return line

    def add_patch(self, p):
        self.add_artist(p)
        return p

    def add_collection(self, collection, autolim=True):
        return super().add_collection(collection, autolim=False)


class SegmentCollection(Collection):
    unit_segment = Path([[0.0, 0.0], [1.0, 0.0]])

    def __init__(self, segments: np.ndarray, *, linewidth: float, color: str, zorder: int):
        super().__init__(linewidths=linewidth, edgecolors=color, facecolors="none", capstyle="butt",
                         antialiaseds=rcParams["lines.antialiased"], zorder=zorder)
        lines = np.asarray(segments, dtype=np.float64)
        direction = lines[:, 1] - lines[:, 0]
        transforms = np.zeros((len(lines), 3, 3))
        transforms[:, :2, 0] = direction
        transforms[:, 0, 1] = -direction[:, 1]
        transforms[:, 1, 1] = direction[:, 0]
        transforms[:, :2, 2] = lines[:, 0]
        transforms[:, 2, 2] = 1.0
        # Agg paints each stroke separately. Reuse its path instead of allocating one per line.
        self.segment_paths = [self.unit_segment] * len(lines)
        self.segment_transforms = transforms

    def get_paths(self):
        return self.segment_paths

    def get_transforms(self):
        # Collection passes the base class's raw affine matrices to Agg despite the stub type.
        return cast(Sequence[Transform], self.segment_transforms)


class SheetBackend(MatplotlibBackend):
    def __init__(self, axes):
        super().__init__(axes, adjust_figure=False)
        self.strokes: list[np.ndarray] = []
        self.stroke_style: tuple[str, float] | None = None
        self.stroke_count = 0

    def draw_strokes(self, points, properties):
        lines = points.reshape(-1, 2, 2)
        start, end = lines[:, 0], lines[:, 1]
        # Match Vec2.isclose and the upstream treatment of zero-length strokes.
        difference = np.abs(start - end)
        tolerance = np.maximum(1e-12, 1e-9 * np.maximum(np.abs(start), np.abs(end)))
        dots = np.all(difference <= tolerance, axis=1)
        if np.any(dots):
            self.flush_strokes()
            self.ax.scatter(start[dots, 0], start[dots, 1], s=SCATTER_POINT_SIZE,
                            c=properties.color, zorder=self._get_z())
            lines = lines[~dots]
        if not len(lines):
            return
        style = (properties.color, self.get_lineweight(properties))
        if self.stroke_style != style or self.stroke_count + len(lines) > LINE_BATCH_SIZE:
            self.flush_strokes()
            self.stroke_style = style
        self.strokes.append(lines)
        self.stroke_count += len(lines)

    def flush_strokes(self):
        if not self.strokes:
            return
        lines = self.strokes[0] if len(self.strokes) == 1 else np.concatenate(self.strokes)
        assert self.stroke_style is not None
        color, width = self.stroke_style
        self.ax.add_collection(SegmentCollection(lines, linewidth=width, color=color, zorder=self._get_z()))
        self.strokes.clear()
        self.stroke_count = 0


def replay_sheet(player, backend):
    backend.configure(player.config)
    backend.set_background(player.background)
    for record, properties in player.recordings():
        if isinstance(record, recorder.SolidLinesRecord):
            backend.draw_strokes(record.lines.np_vertices(), properties)
            continue
        backend.flush_strokes()
        if isinstance(record, recorder.PointsRecord):
            count = len(record.points)
            if count > 2:
                backend.draw_filled_polygon(record.points, properties)
            elif count == 2:
                start, end = record.points.vertices()
                backend.draw_line(start, end, properties)
            elif count == 1:
                backend.draw_point(record.points.vertices()[0], properties)
        elif isinstance(record, recorder.PathRecord):
            backend.draw_path(record.path, properties)
        elif isinstance(record, recorder.FilledPathsRecord):
            backend.draw_filled_paths(record.paths, properties)
        elif isinstance(record, recorder.ImageRecord):
            backend.draw_image(record.image_data, properties)
        else:
            raise TypeError(f"Unsupported drawing record: {type(record).__name__}")
    backend.flush_strokes()
    backend.finalize()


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
    axes = figure.add_axes((0, 0, 1, 1), axes_class=CanvasAxes)
    replay_sheet(player, SheetBackend(axes))
    axes.set(xlim=(bounds[0], bounds[2]), ylim=(bounds[1], bounds[3]), aspect="auto")
    axes.set_axis_off()
    axes.set_position((0, 0, 1, 1))
    canvas.print_png(path, pil_kwargs={"compress_level": 1})
    width, height = canvas.get_width_height()
    return {"bounds": bounds, "width": width, "height": height, "target_dpi": TARGET_DPI}
