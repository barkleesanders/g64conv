"""`g64conv transcode` must never let one input's result replace another's.

The output name comes only from the input's file name, so a/clip.mp4 and b/clip.mp4 sent to one
output directory map to the same path. The CLI catches that before ffmpeg runs, reports the later
input as FAILED naming both inputs, leaves the first result alone and exits 3."""

import os
import subprocess

import pytest

from g64conv.cli import EXIT_FAIL, EXIT_OK, main
from g64conv.transcode import output_path, transcode

ALL_FORMATS = ["mkv", "mov", "webm", "gif", "frames", "hls"]


def _clip(ffmpeg, path, duration):
    os.makedirs(os.path.dirname(path), exist_ok=True)
    subprocess.run([ffmpeg, "-v", "error", "-y", "-f", "lavfi", "-i", f"testsrc2=size=64x48:rate=5:duration={duration}",
                    "-c:v", "libx264", "-pix_fmt", "yuv420p", path], check=True)
    return path


@pytest.fixture
def two_clips(tmp_path, ffmpeg):
    """Two different videos that share the file name clip.mp4 (1 s and 2 s long)."""
    a = _clip(ffmpeg, str(tmp_path / "a" / "clip.mp4"), 1)
    b = _clip(ffmpeg, str(tmp_path / "b" / "clip.mp4"), 2)
    out = tmp_path / "out"
    out.mkdir()
    return a, b, str(out)


def _duration(path):
    return float(subprocess.run(["ffprobe", "-v", "error", "-show_entries", "format=duration", "-of", "csv=p=0", path],
                                capture_output=True, text=True, check=True).stdout.strip())


def test_output_path_matches_transcode(sample_video, tmp_path):
    for fmt in ALL_FORMATS:
        assert transcode(sample_video, fmt, str(tmp_path)) == output_path(sample_video, fmt, str(tmp_path))
    assert output_path(sample_video, "mp4", str(tmp_path)) == sample_video


def test_reproduction_from_the_report(two_clips, capsys):
    a, b, out = two_clips
    rc = main(["transcode", a, b, "--format", "mkv", "-o", out, "--no-color"])
    lines = capsys.readouterr().out.splitlines()
    assert rc == EXIT_FAIL
    assert sum(ln.startswith("OK") for ln in lines) == 1
    failed = [ln for ln in lines if ln.startswith("FAILED")]
    assert len(failed) == 1
    assert a in failed[0] and b in failed[0]
    assert failed[0].index(b) < failed[0].index(a)  # the later input is the one reported
    # the first input's video survived (1 s), the second never got written over it (2 s)
    assert _duration(os.path.join(out, "clip.mkv")) == pytest.approx(1.0, abs=0.3)


@pytest.mark.parametrize("fmt", ALL_FORMATS)
def test_every_format_keeps_first_result(two_clips, fmt, capsys):
    a, b, out = two_clips
    rc = main(["transcode", a, b, "--format", fmt, "-o", out, "--no-color"])
    lines = capsys.readouterr().out.splitlines()
    assert rc == EXIT_FAIL
    first = output_path(a, fmt, out)
    assert first == output_path(b, fmt, out)
    assert lines[0].startswith("OK") and lines[0].endswith(first)
    assert lines[1].startswith("FAILED") and a in lines[1] and b in lines[1]
    # what is on disk is still a's result (1 s, 5 frames), not b's (2 s, 10 frames)
    if fmt == "frames":
        assert len(os.listdir(first)) == 5
    elif fmt == "hls":
        assert _duration(os.path.join(first, "index.m3u8")) == pytest.approx(1.0, abs=0.3)
    else:
        assert _duration(first) == pytest.approx(1.0, abs=0.3)


def test_collision_found_before_ffmpeg_runs(two_clips, capsys, monkeypatch):
    """With the later input colliding, ffmpeg is called once (for the first input) and never for the second."""
    import g64conv.transcode as tmod

    calls = []
    real = tmod.run_ffmpeg_progress

    def spy(cmd, *args, **kw):
        calls.append(cmd)
        return real(cmd, *args, **kw)

    monkeypatch.setattr(tmod, "run_ffmpeg_progress", spy)
    a, b, out = two_clips
    assert main(["transcode", a, b, "--format", "gif", "-o", out, "--no-color"]) == EXIT_FAIL
    capsys.readouterr()
    assert len(calls) == 1
    assert a in calls[0] and b not in calls[0]


def test_dry_run_reports_collision_and_writes_nothing(two_clips, capsys):
    a, b, out = two_clips
    rc = main(["transcode", a, b, "--format", "hls", "--format", "frames", "-o", out, "--dry-run", "--no-color"])
    lines = capsys.readouterr().out.splitlines()
    assert rc == EXIT_FAIL
    assert [ln.split()[0] for ln in lines] == ["DRY-RUN", "DRY-RUN", "FAILED", "FAILED"]
    assert all(a in ln and b in ln for ln in lines[2:])
    assert os.listdir(out) == []


def test_dry_run_without_collision_is_ok(two_clips, capsys):
    a, _, out = two_clips
    assert main(["transcode", a, "--format", "mkv", "-o", out, "--dry-run", "--no-color"]) == EXIT_OK
    assert os.listdir(out) == []


def test_third_input_names_the_first_owner(two_clips, tmp_path, ffmpeg, capsys):
    a, b, out = two_clips
    c = _clip(ffmpeg, str(tmp_path / "c" / "clip.mp4"), 1)
    rc = main(["transcode", a, b, c, "--format", "mov", "-o", out, "--no-color"])
    lines = capsys.readouterr().out.splitlines()
    assert rc == EXIT_FAIL
    failed = [ln for ln in lines if ln.startswith("FAILED")]
    assert len(failed) == 2
    assert b in failed[0] and a in failed[0]
    assert c in failed[1] and a in failed[1]


def test_different_names_do_not_collide(two_clips, tmp_path, ffmpeg, capsys):
    """Different names, no clash: every output is written and the run exits 0."""
    a, _, out = two_clips
    other = _clip(ffmpeg, str(tmp_path / "b" / "other.mp4"), 1)
    assert main(["transcode", a, other, "--format", "mkv", "--format", "gif", "-o", out, "--no-color"]) == EXIT_OK
    capsys.readouterr()
    assert sorted(os.listdir(out)) == ["clip.gif", "clip.mkv", "other.gif", "other.mkv"]


def test_same_names_without_shared_out_dir_do_not_collide(two_clips, capsys):
    a, b, _ = two_clips
    assert main(["transcode", a, b, "--format", "mkv", "--no-color"]) == EXIT_OK
    capsys.readouterr()
    assert _duration(os.path.join(os.path.dirname(a), "clip.mkv")) == pytest.approx(1.0, abs=0.3)
    assert _duration(os.path.join(os.path.dirname(b), "clip.mkv")) == pytest.approx(2.0, abs=0.3)


def test_rerunning_one_input_replaces_its_own_output(two_clips, ffmpeg, capsys):
    a, _, out = two_clips
    assert main(["transcode", a, "--format", "mkv", "-o", out, "--no-color"]) == EXIT_OK
    assert _duration(os.path.join(out, "clip.mkv")) == pytest.approx(1.0, abs=0.3)
    _clip(ffmpeg, a, 2)  # the same input file, now different content
    assert main(["transcode", a, "--format", "mkv", "-o", out, "--no-color"]) == EXIT_OK
    capsys.readouterr()
    assert _duration(os.path.join(out, "clip.mkv")) == pytest.approx(2.0, abs=0.3)


def test_same_input_named_twice_is_not_a_collision(two_clips, capsys):
    a, _, out = two_clips
    same = os.path.join(os.path.dirname(a), ".", "clip.mp4")
    assert main(["transcode", a, same, "--format", "webm", "-o", out, "--no-color"]) == EXIT_OK
    assert "FAILED" not in capsys.readouterr().out
