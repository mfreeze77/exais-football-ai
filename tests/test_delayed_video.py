"""Keep the source clock when an audio track starts before the first video frame."""

import shutil
import zipfile

import pytest
from test_cv_workflow import import_run
from test_highlight_api import wait_for_job
from test_highlight_media import amplitudes, color_at, ffmpeg, options, segment
from test_recovery import artifact_path

from exais_football.frames import probe_frame_timing
from exais_football.highlight_media import render_highlight
from exais_football.media import export_trim, probe_video
from exais_football.portable import create_package, freeze_selection

pytestmark = pytest.mark.skipif(
    not shutil.which("ffmpeg") or not shutil.which("ffprobe"), reason="FFmpeg required"
)


@pytest.fixture(scope="module")
def delayed_video(tmp_path_factory):
    folder = tmp_path_factory.mktemp("late-video")
    video, source = folder / "picture.mp4", folder / "game.mp4"
    ffmpeg(
        "-f",
        "lavfi",
        "-i",
        "color=red:s=320x180:r=25:d=1",
        "-f",
        "lavfi",
        "-i",
        "color=blue:s=320x180:r=25:d=0.6",
        "-f",
        "lavfi",
        "-i",
        "color=lime:s=320x180:r=25:d=0.4",
        "-filter_complex",
        "[0:v][1:v][2:v]concat=n=3:v=1:a=0",
        "-c:v",
        "libx264",
        "-threads",
        "2",
        "-pix_fmt",
        "yuv420p",
        video,
    )
    ffmpeg(
        "-itsoffset",
        "0.6",
        "-i",
        video,
        "-f",
        "lavfi",
        "-i",
        "sine=frequency=660:duration=2.6",
        "-map",
        "0:v",
        "-map",
        "1:a",
        "-c:v",
        "copy",
        "-c:a",
        "aac",
        source,
    )
    assert probe_frame_timing(source)["timestamps"][0] == pytest.approx(0.6)
    return source


def assert_full_cut(path):
    assert probe_video(path)["duration"] == pytest.approx(2.6, abs=0.001)
    times = probe_frame_timing(path)["timestamps"]
    assert times == pytest.approx([0, *(0.6 + n / 25 for n in range(50))], abs=0.001)
    assert max(color_at(path, 0)) < 5
    assert color_at(path, 0.6)[0] > 240
    assert color_at(path, 1.6)[2] > 240
    assert color_at(path, 2.52)[1] > 240


def test_new_import_full_portable_and_overlay_reach_source_end(client, delayed_video, tmp_path):
    response = client.post(
        "/api/imports",
        files={"file": ("game.mp4", delayed_video.read_bytes(), "video/mp4")},
        data={"mute_source_audio": "true"},
    )
    assert response.status_code == 201, response.text
    clip = response.json()["clip"]
    assert clip["source_duration"] == clip["end_seconds"] == pytest.approx(2.6)
    catalog = client.app.state.catalog
    frozen = freeze_selection(catalog, [{"clip_id": clip["id"], "version": clip["version"]}], True)
    package = create_package(catalog, frozen)
    with zipfile.ZipFile(artifact_path(catalog, package)) as archive:
        portable = tmp_path / "export.mp4"
        portable.write_bytes(
            archive.read(next(p for p in archive.namelist() if p.endswith(".mp4")))
        )
    assert not probe_video(portable)["has_audio"]
    assert_full_cut(portable)
    run = import_run(client, clip, tmp_path)
    queued = client.post(f"/api/cv/runs/{run['id']}/overlays", json={"expected_review_revision": 0})
    assert queued.status_code == 202, queued.text
    finished = wait_for_job(client, queued.json()["id"])
    assert finished["status"] == "complete", finished
    assert_full_cut(artifact_path(catalog, finished["result"]))


@pytest.mark.parametrize("muted", [False, True])
def test_standalone_full_midplay_and_subframe_lead(delayed_video, tmp_path, muted):
    full, mid, edge = (tmp_path / name for name in ("full.mp4", "mid.mp4", "edge.mp4"))
    export_trim(delayed_video, full, 0, 2.6, muted)
    assert probe_video(full)["has_audio"] is not muted
    assert_full_cut(full)
    if not muted:
        assert amplitudes(full, 0.1)[1] > 500
    export_trim(delayed_video, mid, 2.0, 2.4, muted)
    assert color_at(mid, 0)[2] > 240 and color_at(mid, 0.2)[1] > 240
    export_trim(delayed_video, edge, 0.599, 0.70, muted)
    assert probe_frame_timing(edge)["timestamps"] == pytest.approx(
        [0, 0.001, 0.041, 0.081], abs=0.0001
    )
    assert probe_video(edge)["duration"] == pytest.approx(0.101, abs=0.001)


@pytest.mark.parametrize("muted", [False, True])
def test_highlight_orders_lead_only_cut_then_complete_play(delayed_video, tmp_path, muted):
    out = tmp_path / "highlight.mp4"
    clips = [
        {**segment(delayed_video, key, 0, end), "mute_source_audio": muted}
        for key, end in (("lead", 0.4), ("full", 2.6))
    ]
    render_highlight(clips, out, **options())
    assert probe_video(out)["duration"] == pytest.approx(3, abs=0.001)
    assert max(color_at(out, 0.1)) < 5 and max(color_at(out, 0.8)) < 5
    assert color_at(out, 1.0)[0] > 240 and color_at(out, 2.0)[2] > 240
    assert color_at(out, 2.95)[1] > 240
    for moment in (0.1, 0.7, 2.7):
        tone = amplitudes(out, moment)[1]
        assert tone < 20 if muted else tone > 500, (moment, tone)
