"""Batch sources support file lists and non-recursive recording folders."""

import pytest

from holodoppler.cli import command
from holodoppler.cli.parser import parse_args


@pytest.mark.parametrize("mode", ["process", "preview"])
def test_batch_folder_processes_only_direct_recording_files(tmp_path, monkeypatch, mode):
    recordings = tmp_path / "recordings"
    recordings.mkdir()
    names = ["a.holo", "b.cine", "c.HOLO", "d.CINE"]
    for name in names + ["notes.txt", "e.holo.bak"]:
        (recordings / name).touch()
    nested = recordings / "nested.holo"
    nested.mkdir()
    (nested / "hidden.cine").touch()
    config = tmp_path / "config.yaml"
    config.touch()
    calls = []
    monkeypatch.setattr(command, "configure_logging", lambda: None)
    monkeypatch.setattr(command, "load_config", lambda path: {"pipeline_name": "default"})
    monkeypatch.setattr(command, "_run_pipeline", lambda *args: calls.append(args))

    assert command.main([mode, str(recordings), "-c", str(config)]) == 0
    assert [args[0] for args in calls] == [recordings / name for name in names]
    assert all(args[2] == command.PipelineMode(mode) for args in calls)


def test_batch_file_list_still_accepts_comments_and_skips_missing_files(tmp_path):
    recording = tmp_path / "input.holo"
    recording.touch()
    batch_file = tmp_path / "files.txt"
    batch_file.write_text(f"# Recordings\n\n{recording}\n{tmp_path / 'missing.cine'}\n",
                          encoding="utf-8")
    args = parse_args(["process", "--batch", str(batch_file)])
    assert command._read_batch_paths(args.batch) == [recording]


def test_batch_folder_with_no_direct_recordings_reports_error(tmp_path):
    (tmp_path / "notes.txt").touch()
    nested = tmp_path / "nested"
    nested.mkdir()
    (nested / "hidden.holo").touch()
    with pytest.raises(SystemExit, match="No .holo or .cine files found"):
        command._read_batch_paths(tmp_path)


def test_batch_rejects_missing_path(tmp_path):
    with pytest.raises(SystemExit) as error:
        parse_args(["process", "--batch", str(tmp_path / "missing")])
    assert error.value.code == 2


@pytest.mark.parametrize("flag", ["--list", "--batch"])
def test_mixed_list_expands_folders_in_place(tmp_path, monkeypatch, flag):
    monkeypatch.chdir(tmp_path)
    folder = tmp_path / "folder with spaces"
    folder.mkdir()
    (tmp_path / "empty").mkdir()
    for path in ["first.holo", "last.cine", folder / "Z.CINE", folder / "A.holo",
                 folder / "ignore.txt"]:
        (tmp_path / path).touch()
    (tmp_path / "files.txt").write_text(
        "first.holo\nempty\nfolder with spaces\nlast.cine\n", encoding="utf-8"
    )
    calls = []
    monkeypatch.setattr(command, "configure_logging", lambda: None)
    monkeypatch.setattr(command, "_run_pipeline", lambda path, *_: calls.append(path.name))
    assert command.main(["preview", flag, "files.txt"]) == 0
    assert calls == ["first.holo", "A.holo", "Z.CINE", "last.cine"]


@pytest.mark.parametrize("argv", [
    [], ["--batch", "."], ["--list", "."], ["README.md", "--list", "README.md"],
    ["README.md", "--unknown"], ["README.md", "--set", "broken"],
])
def test_invalid_inputs_and_options(argv):
    with pytest.raises(SystemExit) as error:
        parse_args(["process", *argv])
    assert error.value.code == 2


def test_gui_dispatch():
    assert parse_args([]).command == parse_args(["gui"]).command == "gui"


def test_pipeline_and_overrides(tmp_path, monkeypatch):
    config = tmp_path / "custom.yaml"
    config.write_text("pipeline_name: default\nbackend: auto\naccu: 1\n")
    calls = []
    monkeypatch.setattr(command, "configure_logging", lambda: None)
    monkeypatch.setitem(command.pipelines, "fast", lambda path, params, **kw: calls.append(params))
    assert command.main(["process", "README.md", "-p", "fast", "-c", str(config),
                         "--backend", "numpy", "--set", "accu=2", "--set", "accu=3",
                         "--set", "pixel_pitch=[1e-6, 2e-6]"]) == 0
    assert calls == [dict(pipeline_name="fast", backend="numpy", accu=3,
                          pixel_pitch=[1e-6, 2e-6])]
    assert command.main(["process", "README.md", "-p", "fast"]) == 0
    assert calls[-1] == {"pipeline_name": "fast"}
