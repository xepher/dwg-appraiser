import unittest

import numpy as np
from ezdxf.addons.drawing.matplotlib import MatplotlibBackend
from ezdxf.addons.drawing.properties import BackendProperties
from ezdxf.addons.drawing.recorder import Recorder
from ezdxf.math import Vec2
from ezdxf.npshapes import NumpyPath2d, NumpyPoints2d
from ezdxf.path import Path
from matplotlib.backends.backend_agg import FigureCanvasAgg
from matplotlib.figure import Figure

from phase1.raster import CanvasAxes, SheetBackend, replay_sheet


class RasterTests(unittest.TestCase):
    def test_batched_strokes_keep_agg_pixels_and_paint_order(self):
        drawing = Recorder()
        drawing.set_background("#ffffff")
        black = BackendProperties(color="#000000")
        gray = BackendProperties(color="#808080", lineweight=0.4)
        white = BackendProperties(color="#ffffff")
        strokes = [(Vec2(1, 2), Vec2(8, 7)), (Vec2(6, 2), Vec2(2, 8))]
        drawing.draw_solid_lines(strokes, black)
        drawing.draw_solid_lines(strokes[:1], black)
        drawing.draw_solid_lines([strokes[0], (Vec2(5, 4), Vec2(5 + 1e-10, 4)), strokes[1]], gray)
        drawing.draw_point(Vec2(7, 6), gray)
        drawing.draw_filled_polygon(NumpyPoints2d([Vec2(3, 3), Vec2(6, 4), Vec2(4, 7)]), white)
        drawing.draw_line(Vec2(2, 4), Vec2(9, 5), gray)
        curve = Path((0, 0))
        curve.curve3_to((9, 8), (6, 1))
        drawing.draw_path(NumpyPath2d(curve), gray)
        drawing.draw_solid_lines(strokes[1:], black)
        player = drawing.player()
        images = []
        for fixed in (False, True):
            figure = Figure(figsize=(2, 2), dpi=120)
            canvas = FigureCanvasAgg(figure)
            if fixed:
                axes = figure.add_axes((0, 0, 1, 1), axes_class=CanvasAxes)
                replay_sheet(player, SheetBackend(axes))
            else:
                axes = figure.add_axes((0, 0, 1, 1))
                player.replay(MatplotlibBackend(axes, adjust_figure=False))
            axes.set(xlim=(0, 10), ylim=(0, 10), aspect="auto")
            axes.set_axis_off()
            canvas.draw()
            images.append(np.asarray(canvas.buffer_rgba()).copy())
        np.testing.assert_array_equal(*images)
