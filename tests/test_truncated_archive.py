"""A recording that was cut short must be reported as PARTIAL (exit 4), never as
fully converted (exit 0). The readable frames are still written."""
import datetime
import json
import struct
import zipfile
from pathlib import Path

import pytest

from g64conv import format as g64
from g64conv.writer import build_header, frame_bytes

START = g64.datetime_to_filetime(datetime.datetime(2020, 1, 1, tzinfo=datetime.timezone.utc))


def _synthetic(n: int = 5) -> tuple[bytes, list[int], int]:
    """Header, ``n`` frames (100 ms apart), end marker and an empty seek table.
    Returns (data, offset of each frame, offset of the end marker)."""
    buf = bytearray(build_header("trunc"))
    offsets = []
    seq = 1
    for i in range(n):
        offsets.append(len(buf))
        nal = bytes([0x65]) + bytes(range(256)) * 2  # IDR slice-shaped bytes, one RTP packet
        fb, seq = frame_bytes(START + i * 1_000_000, [nal], seq, i * 9000)
        buf += fb
    end = len(buf)
    buf += struct.pack("<q", -1) + struct.pack("<i", 0)
    return bytes(buf), offsets, end


def _frame_end(data: bytes, offset: int) -> int:
    return offset + 13 + struct.unpack_from("<I", data, offset + 9)[0] + 4


# ---------------------------------------------------------------- parsing (no ffmpeg, no PyAV needed)

def test_intact_archive_is_not_truncated():
    data, _, _ = _synthetic()
    seg = g64.Segment.parse("cam.g64", data)
    assert len(seg.frames) == 5
    assert not seg.truncated and seg.truncation is None


@pytest.mark.parametrize("extra", [0, 3, 8, 10], ids=["no-end-marker", "inside-end-marker",
                                                       "after-end-marker", "inside-seek-table"])
def test_clean_ends_are_not_truncation(extra):
    """A file ending exactly on a frame boundary, inside or after the end marker,
    has lost no frame and is not truncation."""
    data, _, end = _synthetic()
    seg = g64.Segment.parse("cam.g64", data[:end + extra])
    assert len(seg.frames) == 5
    assert not seg.truncated


def test_cut_on_any_frame_boundary_is_not_truncation():
    data, offsets, _ = _synthetic()
    for k, off in enumerate(offsets):
        seg = g64.Segment.parse("cam.g64", data[:off])
        assert len(seg.frames) == k and not seg.truncated


def test_cut_inside_payload_is_truncation():
    data, offsets, _ = _synthetic()
    cut = offsets[3] + 30
    seg = g64.Segment.parse("cam.g64", data[:cut])
    assert len(seg.frames) == 3                      # frames 0-2 are still readable
    tr = seg.truncation
    assert seg.truncated and tr is not None
    assert tr.offset == offsets[3] and tr.file_size == cut
    assert tr.filetime == START + 3 * 1_000_000
    assert tr.bytes_missing == _frame_end(data, offsets[3]) - cut
    assert not tr.payload_complete
    d = tr.to_dict()
    assert d["offset"] == offsets[3] and d["frame_time_utc"] == "2020-01-01T00:00:00.300000+00:00"
    # the generator API keeps yielding the readable frames
    assert len(list(g64.iter_frames(data[:cut], g64.first_frame_offset(data, seg.header.header_size), 0))) == 3


def test_cut_inside_frame_header_is_truncation():
    data, offsets, _ = _synthetic()
    seg = g64.Segment.parse("cam.g64", data[:offsets[2] + 10])    # time field whole, size field cut
    assert len(seg.frames) == 2
    assert seg.truncation.offset == offsets[2]
    assert seg.truncation.filetime == START + 2 * 1_000_000
    assert seg.truncation.bytes_missing is None


def test_cut_inside_frame_time_is_truncation():
    data, offsets, _ = _synthetic()
    seg = g64.Segment.parse("cam.g64", data[:offsets[2] + 5])
    assert len(seg.frames) == 2
    assert seg.truncated and seg.truncation.filetime is None


def test_cut_inside_trailer_keeps_frame_but_is_truncation():
    data, offsets, _ = _synthetic()
    cut = _frame_end(data, offsets[3]) - 2
    seg = g64.Segment.parse("cam.g64", data[:cut])
    assert len(seg.frames) == 4                      # frame 3's payload is whole, so it is read
    assert seg.truncated and seg.truncation.payload_complete
    assert seg.truncation.offset == offsets[3] and seg.truncation.bytes_missing == 2


# ---------------------------------------------------------------- conversion (ffmpeg + PyAV)

def _half(path: Path, out: Path) -> Path:
    """Cut an archive to half its bytes, nudged off a frame boundary if it lands on one."""
    data = path.read_bytes()
    seg = g64.Segment.parse(path.name, data)
    boundaries = {f.offset for f in seg.frames}
    cut = len(data) // 2
    if cut in boundaries:
        cut += 1
    out.write_bytes(data[:cut])
    return out


def test_cli_reports_cut_archive_as_partial(tmp_path, sample_video):
    pytest.importorskip("av")
    from g64conv.cli import main
    from g64conv.writer import write_g64

    full = Path(write_g64(sample_video, str(tmp_path / "cam.g64"))[0])
    trunc = _half(full, tmp_path / "trunc.g64")
    readable = len(g64.Segment.parse("trunc.g64", trunc.read_bytes()).frames)
    assert 0 < readable < 20

    rc = main(["convert", str(trunc), "-o", str(tmp_path / "out"), "--quiet", "--report", str(tmp_path / "r.json")])
    assert rc == 4                                   # PARTIAL, not "everything converted and verified"
    rep = json.loads((tmp_path / "r.json").read_text())[0]
    assert rep["status"] == "PARTIAL"
    assert rep["frames_written"] == readable         # the readable frames are still written ...
    assert rep["verify"]["mp4_decoded_frames"] == readable   # ... and verified
    assert rep["frames_damaged"] == 1
    assert rep["frames_in_archive"] == readable + 1
    assert [t["segment"] for t in rep["truncated_segments"]] == ["trunc.g64"]
    assert rep["truncated_segments"][0]["file_size"] == trunc.stat().st_size
    assert rep["segments"][0]["truncated"] is True
    assert rep["truncated_segments"][0]["frame_time_utc"] in rep["damaged_frame_times_utc"]
    assert Path(rep["output"]).exists()


def test_cli_file_ending_on_frame_boundary_is_ok(tmp_path, sample_video):
    pytest.importorskip("av")
    from g64conv.cli import main
    from g64conv.writer import write_g64

    full = Path(write_g64(sample_video, str(tmp_path / "cam.g64"))[0])
    data = full.read_bytes()
    seg = g64.Segment.parse("cam.g64", data)
    cut = tmp_path / "ten.g64"
    cut.write_bytes(data[:seg.frames[10].offset])   # ends exactly after frame 9, no end marker

    rc = main(["convert", str(cut), "-o", str(tmp_path / "out"), "--quiet", "--report", str(tmp_path / "r.json")])
    assert rc == 0
    rep = json.loads((tmp_path / "r.json").read_text())[0]
    assert rep["status"] == "OK" and rep["frames_written"] == 10 and rep["frames_damaged"] == 0
    assert rep["truncated_segments"] == []


def test_trailer_cut_frame_is_written_and_flagged(tmp_path, sample_video):
    pytest.importorskip("av")
    from g64conv.archive import discover
    from g64conv.convert import convert_source, verify
    from g64conv.writer import write_g64

    full = Path(write_g64(sample_video, str(tmp_path / "cam.g64"))[0])
    data = full.read_bytes()
    fr = g64.Segment.parse("cam.g64", data).frames[12]
    p = tmp_path / "t.g64"
    p.write_bytes(data[:fr.payload_offset + fr.payload_size + 1])   # payload whole, trailer cut
    r = convert_source(discover(str(p))[0], str(tmp_path / "out"))
    assert r.frames_written == 13 and r.frames_in_archive == 13
    assert r.frames_damaged == 1
    assert r.damaged_frame_times_utc == [fr.time.isoformat()]
    assert r.truncated_segments[0]["frame_payload_complete"] is True
    assert verify(r), r.verify


def test_truncated_middle_segment_is_named_and_later_segments_still_written(tmp_path, sample_video):
    pytest.importorskip("av")
    from g64conv.archive import discover
    from g64conv.cli import main
    from g64conv.convert import convert_source, verify
    from g64conv.writer import write_g64x

    arc = Path(write_g64x(sample_video, str(tmp_path / "s.g64x"), segment_seconds=0.7))
    with zipfile.ZipFile(arc) as zf:
        members = [(i.filename, zf.read(i.filename)) for i in zf.infolist()]
    seg_names = [n for n, _ in members if n.endswith(".g64")]
    assert len(seg_names) == 3
    middle = seg_names[1]
    lost = 0
    rebuilt = tmp_path / "cut.g64x"
    with zipfile.ZipFile(rebuilt, "w", compression=zipfile.ZIP_STORED) as zf:
        for name, data in members:
            body = data
            if name == middle:
                seg = g64.Segment.parse(name, data)
                fr = seg.frames[3]
                lost = len(seg.frames) - 3
                body = data[:fr.payload_offset + 20]
            zf.writestr(name, body)

    r = convert_source(discover(str(rebuilt))[0], str(tmp_path / "out"))
    assert [t["segment"] for t in r.truncated_segments] == [middle]
    assert [s["truncated"] for s in r.segments] == [False, True, False]
    assert r.frames_written == 20 - lost
    assert r.frames_damaged == 1
    assert r.duration_s == 1.9                       # the last segment was still converted
    # the cut took a keyframe with it, so the next segment's frames up to the following
    # keyframe have no reference pictures; verification attributes them to the truncation
    assert r.frames_after_truncation_gap > 0
    assert verify(r), r.verify
    undecoded = r.verify.get("undecoded_frames_attributed_to_truncation", 0)
    assert 0 <= undecoded <= r.frames_after_truncation_gap
    assert r.verify["mp4_decoded_frames"] == r.frames_written - undecoded

    rc = main(["convert", str(rebuilt), "-o", str(tmp_path / "cli"), "--quiet", "--report", str(tmp_path / "r.json")])
    assert rc == 4
    assert json.loads((tmp_path / "r.json").read_text())[0]["status"] == "PARTIAL"
