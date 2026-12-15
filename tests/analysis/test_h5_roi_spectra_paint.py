"""Painted ROI geometry and spectrum checks without opening a Tk window."""
from types import SimpleNamespace

import numpy as np
import pytest
from matplotlib.backends.backend_agg import FigureCanvasAgg
from matplotlib.figure import Figure
from PIL import Image

from scripts.h5_exploration import h5_roi_spectra as viewer


def test_separate_regions_merge_and_split():
    mask = np.zeros((9, 15), dtype=bool)
    viewer.paint_segment(mask, (2, 4), (2, 4), 1, True)
    viewer.paint_segment(mask, (12, 4), (12, 4), 1, True)
    regions = list(viewer.painted_regions(mask))
    assert len(regions) == 2
    assert regions[0][0] == (1, 4, 3, 6)
    assert sum(region.sum() for _, region in regions) == mask.sum()
    viewer.paint_segment(mask, (2, 4), (12, 4), 1, True)
    assert len(list(viewer.painted_regions(mask))) == 1
    viewer.paint_segment(mask, (7, 0), (7, 8), 1, False)
    assert len(list(viewer.painted_regions(mask))) == 2
    assert len(list(viewer.painted_regions(np.eye(3, dtype=bool)))) == 1
    assert list(viewer.painted_regions(np.zeros((3, 3), dtype=bool))) == []


@pytest.mark.parametrize('pixelwise', [False, True])
@pytest.mark.parametrize('normalization', ['none', 'density', 'peak', 'unit_area'])
def test_only_painted_pixels_contribute(pixelwise, normalization):
    spectrum = np.arange(1, 49, dtype=float).reshape(8, 2, 3)
    mask = np.array([[True, False, False], [True, True, False]])
    frequency = np.fft.fftshift(np.fft.fftfreq(8, 1 / 80))
    expected = viewer.prepare_roi_spectrum(
        spectrum[:, mask].reshape(8, 1, -1), frequency, 80, pixelwise, normalization)
    spectrum[:, ~mask] = 1e9
    actual = viewer.prepare_roi_spectrum(
        spectrum, frequency, 80, pixelwise, normalization, mask=mask)
    for result, reference in zip(actual, expected):
        np.testing.assert_allclose(result, reference)


def test_invalid_mask():
    for mask in (np.zeros((2, 3), dtype=bool), np.ones((3, 2), dtype=bool)):
        with pytest.raises(ValueError, match='ROI mask'):
            viewer.prepare_roi_spectrum(np.ones((8, 2, 3)), np.arange(8), 80, mask=mask)


def make_app():
    app = viewer.App.__new__(viewer.App)
    app.fig = Figure()
    app.canvas = FigureCanvasAgg(app.fig)
    app.image_ax, app.spectrum_ax = app.fig.subplots(1, 2)
    app.moment = np.zeros((10, 20))
    app.image_ax.imshow(app.moment)
    app.paint_mask = np.zeros(app.moment.shape, dtype=bool)
    app.paint_preview = app.image_ax.imshow(np.zeros((10, 20, 4)))
    app.paint_previous = None
    app.roi_tool = SimpleNamespace(get=lambda: 'Paint')
    app.brush_radius = SimpleNamespace(get=lambda: 1)
    app.toolbar = SimpleNamespace(mode='')
    app.pixelwise_normalization = SimpleNamespace(get=lambda: False)
    app.log_log = SimpleNamespace(get=lambda: False)
    app.colors = [f'C{i}' for i in range(10)]
    app.rois = []
    app.entries = [dict(spectrum=np.ones((8, 10, 20)),
                        freq=np.fft.fftshift(np.fft.fftfreq(8, 1 / 80)), fs=80)]
    return app


def test_paint_events_rebuild_curves_preserve_rectangles_and_clear():
    app = make_app()

    def event(x, y):
        return SimpleNamespace(xdata=x, ydata=y, inaxes=app.image_ax, button=1)

    def stroke(x0, x1):
        app.paint_press(event(x0, 4))
        app.paint_motion(event(x1, 4))
        app.paint_release(event(x1, 4))

    stroke(2, 3)
    app.select(event(16, 1), event(18, 2))
    stroke(12, 13)
    assert len(app.rois) == 3
    assert len(app.spectrum_ax.lines) == 3
    assert len({lines[0].base_label for _, lines in app.rois}) == 3
    assert len({lines[0].get_color() for _, lines in app.rois}) == 3
    assert sum(lines[0].roi_mask is None for _, lines in app.rois) == 1
    stroke(3, 12)
    assert len(app.rois) == len(app.spectrum_ax.lines) == 2
    app.roi_tool = SimpleNamespace(get=lambda: 'Erase')
    app.brush_radius = SimpleNamespace(get=lambda: 50)
    stroke(0, 19)
    assert len(app.rois) == len(app.spectrum_ax.lines) == 1
    assert app.rois[0][1][0].roi_mask is None
    app.clear()
    assert not app.rois
    assert not app.paint_mask.any()
    assert not app.spectrum_ax.lines
    assert app.spectrum_ax.get_legend() is None


def test_toolbar_and_leaving_image_do_not_paint_bridges():
    app = make_app()
    event = SimpleNamespace(xdata=2, ydata=4, inaxes=app.image_ax, button=1)
    app.toolbar.mode = 'pan/zoom'
    app.paint_press(event)
    assert not app.paint_mask.any()
    app.toolbar.mode = ''
    app.paint_press(event)
    app.paint_motion(SimpleNamespace(inaxes=None, xdata=None, ydata=None))
    event.xdata = 12
    app.paint_motion(event)
    app.paint_release(event)
    assert len(app.rois) == 2


@pytest.mark.parametrize('mode', ['L', 'RGB', 'RGBA', 'P', 'I;16'])
def test_png_mask_formats(tmp_path, mode):
    expected = np.array([[False, True, False], [True, False, True]])
    image = Image.fromarray(expected.astype(np.uint8) * 255).convert(mode)
    path = tmp_path / 'mask.png'
    image.save(path)
    np.testing.assert_array_equal(viewer.load_png_mask(path, expected.shape), expected)


def test_png_transparency_including_black_foreground(tmp_path):
    # RGB values under transparent pixels do not select them; opaque black is selected.
    rgba = np.array([[[255, 255, 255, 0], [0, 0, 0, 255]]], dtype=np.uint8)
    path = tmp_path / 'alpha.png'
    Image.fromarray(rgba).save(path)
    np.testing.assert_array_equal(viewer.load_png_mask(path, (1, 2)), [[False, True]])
    palette = Image.fromarray(np.array([[0, 1]], dtype=np.uint8)).convert('P')
    palette.info['transparency'] = 0
    palette.save(path)
    np.testing.assert_array_equal(viewer.load_png_mask(path, (1, 2)), [[False, True]])


def test_png_invalid_dimensions_empty_and_wrong_format(tmp_path):
    path = tmp_path / 'mask.png'
    Image.new('L', (3, 2)).save(path)
    with pytest.raises(ValueError, match='must match'):
        viewer.load_png_mask(path, (3, 2))
    with pytest.raises(ValueError, match='no foreground'):
        viewer.load_png_mask(path, (2, 3))
    Image.new('L', (3, 2)).save(path, format='BMP')
    with pytest.raises(ValueError, match='PNG'):
        viewer.load_png_mask(path, (2, 3))


def test_import_each_file_is_one_roi_and_survives_painting(tmp_path, monkeypatch):
    app = make_app()
    mask = np.zeros((10, 20), dtype=np.uint8)
    mask[1, 2] = mask[8, 17] = 255  # Disconnected regions in the same file.
    first, second = tmp_path / 'first.png', tmp_path / 'second.png'
    Image.fromarray(mask).save(first)
    Image.fromarray(mask).save(second)  # Overlap across files must not merge them.
    monkeypatch.setattr(viewer.filedialog, 'askopenfilenames',
                        lambda **kwargs: (str(first), str(second)))
    app.import_png_masks()
    assert len(app.rois) == len(app.spectrum_ax.lines) == 2
    for (_, lines), name in zip(app.rois, ('first.png', 'second.png')):
        line = lines[0]
        assert line.roi_mask.sum() == 2
        assert name in line.base_label
        assert not line.roi_painted
    assert not app.paint_mask.any()
    event = SimpleNamespace(xdata=10, ydata=4, inaxes=app.image_ax, button=1)
    app.paint_press(event)
    app.paint_release(event)
    assert len(app.rois) == 3
    assert sum(lines[0].roi_painted for _, lines in app.rois) == 1
    app.clear()
    assert not app.rois


def test_failed_or_cancelled_import_preserves_rois(tmp_path, monkeypatch):
    app = make_app()
    path = tmp_path / 'good.png'
    Image.new('L', (20, 10), 255).save(path)
    errors = []
    monkeypatch.setattr(viewer.messagebox, 'showerror', lambda *args: errors.append(args))
    for paths in ((str(path), str(tmp_path / 'missing.png')), ()):
        monkeypatch.setattr(viewer.filedialog, 'askopenfilenames', lambda **kwargs: paths)
        app.import_png_masks()
        assert not app.rois
        assert not app.paint_mask.any()
    assert len(errors) == 1
