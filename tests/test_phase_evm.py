"""Final phase magnification and its optional pipeline integration."""
from unittest.mock import Mock

import numpy as np
import pytest

from holodoppler.core.phase_evm import phase_evm


@pytest.mark.parametrize("shape", [(1, 9, 13), (4, 9, 13), (80, 16, 16)])
def test_static_sequence_preserved(shape):
    image = np.random.default_rng(42).random(shape[1:], dtype=np.float32)
    frames = np.broadcast_to(image, shape).copy()
    np.testing.assert_allclose(phase_evm(frames), frames, atol=1e-5)


def test_motion_in_temporal_passband_is_magnified():
    t = np.arange(120) / 30
    x = np.arange(32)
    frames = np.broadcast_to(
        (100 + 40 * np.cos(2 * np.pi * (x[None, :] - 0.1 * np.sin(2 * np.pi * t[:, None])) / 8))[:, None, :],
        (120, 32, 32)).copy().astype(np.float32)
    enhanced = phase_evm(frames)
    assert np.isfinite(enhanced).all()
    assert enhanced.std(axis=0).mean() > 2 * frames.std(axis=0).mean()


def test_cancellation_releases_temporary_workspaces(tmp_path, monkeypatch):
    import importlib
    from tempfile import TemporaryDirectory
    from holodoppler.core.progress import ProcessingCancelled

    module = importlib.import_module("holodoppler.core.phase_evm")
    monkeypatch.setattr(module, "TemporaryDirectory",
                        lambda **kw: TemporaryDirectory(dir=tmp_path, **kw))
    reporter = Mock()
    reporter.check_cancelled.side_effect = [None, None, ProcessingCancelled()]
    with pytest.raises(ProcessingCancelled):
        phase_evm(np.ones((16, 8, 8), np.float32), progress_callback=reporter)
    assert list(tmp_path.iterdir()) == []


@pytest.mark.parametrize("live", [False, True])
@pytest.mark.parametrize("ecc", [False, True])
@pytest.mark.parametrize("formats", [["avi"], ["mp4"], ["avi", "mp4"], []])
def test_final_evm_export(tmp_path, monkeypatch, live, ecc, formats):
    from holodoppler import backend
    from holodoppler.pipelines import main_default as pipeline
    from holodoppler.saving.default_output import DefaultOutput
    from test_default_output import reader
    from test_default_pipeline_contract import parameters

    backend.set_backend("numpy")
    p = parameters(live_saving=live, image_registration_with_ecc=ecc,
                   square=True, numpy_num_workers=0,
                   outputs={"moment0ff_evm": formats}, output_fps=24)
    source = reader(tmp_path)
    source.read_frames = lambda **kw: np.ones((8, 3, 5), np.float32)
    image = np.arange(15, dtype=np.float32).reshape(3, 5)
    monkeypatch.setattr(pipeline, "_process_one_batch", lambda *a, **kw:
                        ({"moment0ff": image.copy()}, None))
    monkeypatch.setattr(pipeline, "register_with_ecc", lambda *a, **kw: np.zeros((2, 2)))
    monkeypatch.setattr(pipeline, "apply_ecc_registration", lambda value, *a, **kw: value + 10)
    enhance = Mock(side_effect=lambda frames, **kw: frames + 1)
    monkeypatch.setattr(pipeline, "phase_evm", enhance)
    writers = {fmt: Mock() for fmt in formats}
    opened = []

    def open_video(self, name, fmt):
        opened.append((name, fmt))
        return writers[fmt]

    monkeypatch.setattr(DefaultOutput, "_open_video", open_video)
    with DefaultOutput(source, p) as destination:
        pipeline._process_to_output(source, p, [0, 8], destination, None)
    if formats:
        enhance.assert_called_once()
        actual = enhance.call_args.args[0]
        expected = pipeline._finalize_spatial_result({"moment0ff": image + (10 if ecc else 0)}, p)["moment0ff"]
        assert actual.shape == (2, 5, 5)
        np.testing.assert_allclose(actual, np.stack([expected] * 2))
        assert enhance.call_args.kwargs["fps"] == 24
        assert set(opened) == {("moment0ff_evm", fmt) for fmt in formats}
        for writer in writers.values():
            assert writer.append_data.call_count == 2
            writer.close.assert_called_once()
    else:
        enhance.assert_not_called()
        assert opened == []
