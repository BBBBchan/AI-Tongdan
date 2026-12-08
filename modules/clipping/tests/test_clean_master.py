"""Verify recoverable clean cuts using actual decoded pixels and audio."""
import hashlib
from io import BytesIO
import json
from pathlib import Path
import struct

import imageio_ffmpeg
from PIL import Image, ImageChops, ImageStat
import pytest

from clipper import render
from clipper.config import ROOT, Settings
from clipper.store import Store


async def fixture_video(settings, path, audio=True):
    # The selected interval begins between keyframes. A stream-copy trim or a
    # misplaced seek would retain the red lead-in instead of the blue content.
    args = [settings.ffmpeg, "-hide_banner", "-loglevel", "error", "-y",
            "-f", "lavfi", "-i", "color=c=red:s=640x360:r=25:d=1",
            "-f", "lavfi", "-i", "color=c=navy:s=640x360:r=25:d=3",
            "-f", "lavfi", "-i", "color=c=green:s=640x360:r=25:d=2"]
    if audio:
        args += ["-f", "lavfi", "-i", "aevalsrc=exprs='0.2*if(lt(t,1),sin(2*PI*440*t),"
                 "if(lt(t,4),sin(2*PI*880*t),sin(2*PI*1760*t)))':s=44100:d=6"]
    args += ["-filter_complex", "[0:v][1:v][2:v]concat=n=3:v=1:a=0,"
             "drawbox=x=170:y=100:w=65:h=45:color=white:t=4[v]", "-map", "[v]",
             "-c:v", "libx264", "-pix_fmt", "yuv420p", "-g", "250", "-keyint_min", "250",
             "-sc_threshold", "0", "-threads", "1", "-filter_complex_threads", "1"]
    if audio:
        args += ["-map", "3:a:0", "-c:a", "aac"]
    await render.command([*args, path])


async def frame(settings, path, second, scale=None):
    args = [settings.ffmpeg, "-hide_banner", "-loglevel", "error", "-ss", str(second),
            "-i", path, "-frames:v", "1", "-threads", "1"]
    if scale:
        args += ["-vf", f"scale={scale[0]}:{scale[1]}"]
    data = await render.command([*args, "-f", "image2pipe", "-c:v", "png", "-"])
    return Image.open(BytesIO(data)).convert("RGB")


def settings_for(tmp_path):
    font = ROOT / "static/fonts/NotoSansCJKsc-Bold.otf"
    if not font.is_file():
        pytest.skip("Run scripts/setup_assets.py first")
    settings = Settings(data_dir=tmp_path, ffmpeg=imageio_ffmpeg.get_ffmpeg_exe(), font=str(font))
    settings.audio_config = lambda: {}
    return settings


def make_job(store, source, *, audio=True):
    session = store.create_session(mode="file", title="Clean master recovery", duration=6)
    store.add_segment(session["id"], 0, 6, source)
    event = store.add_event(session["id"], "transcript", 1.2, 3.2, "这句字幕不能烧进可重制母版")
    anchor = store.add_anchor(session["id"], start=1.12, end=3.36, timestamp=2,
        title="保留原始画面", evidence_ids=[event])
    job = store.create_job(anchor["id"], session["id"], anchor=anchor,
        options={"captions": True, "cover": False, "emphasis": False,
                 "focus_region": {"x": .2, "y": .2, "w": .3, "h": .3, "start": 1.2, "end": 3.2}})
    return job


@pytest.mark.asyncio
@pytest.mark.parametrize("audio", [True, False])
async def test_clean_cut_survives_source_cleanup_and_has_no_added_caption_or_focus(tmp_path, audio):
    settings = settings_for(tmp_path)
    source = tmp_path / "source.mp4"
    await fixture_video(settings, source, audio)
    original_frame = await frame(settings, source, 2)
    store = Store(tmp_path)
    try:
        job = make_job(store, source, audio=audio)
        await render.Renderer(settings, store).run(job["id"])
        result = store.job(job["id"])
        assert result["status"] == "complete", result.get("error")
        folder = tmp_path / "exports" / job["id"]
        clean, final = folder / "clean.mp4", folder / "clip.mp4"
        assert clean.is_file() and not clean.is_symlink()
        clean_info, final_info = await render.probe(settings, clean), await render.probe(settings, final)
        assert (clean_info["width"], clean_info["height"]) == (640, 360)
        assert (final_info["width"], final_info["height"]) == (1920, 1080)
        assert clean_info["duration"] == pytest.approx(2.24, abs=.08)
        assert clean_info["duration"] == pytest.approx(final_info["duration"], abs=.03)
        assert clean_info["audio"] is final_info["audio"] is audio
        receipt = json.loads((folder / "clean-master.json").read_text())
        assert receipt["sha256"] == hashlib.sha256(clean.read_bytes()).hexdigest()
        assert receipt["source_range"] == {"start": 1.12, "end": 3.36}
        assert receipt["media_clock"]["session_offset"] == 1.12
        assert result["clean_master"] == receipt
        assert json.loads((folder / "metadata.json").read_text())["clean_master"] == receipt
        assert result["evidence_snapshot"][0]["text"] == "这句字幕不能烧进可重制母版"

        # Removing the original recording must not break the retained cut.
        source.unlink()
        master_frame = await frame(settings, clean, .88)
        final_frame = await frame(settings, final, .88, scale=(640, 360))
        assert max(ImageStat.Stat(ImageChops.difference(master_frame, original_frame)).mean) < 2
        # Both the bottom caption and the separate focus box appear only on
        # the finished output. Pixel checks are independent of metadata flags.
        for box in ((0, 285, 640, 360), (128, 72, 320, 180)):
            difference = ImageStat.Stat(ImageChops.difference(
                final_frame.crop(box), master_frame.crop(box))).mean
            assert max(difference) > 2
        if audio:
            assert receipt["audio_packet_sha256"] == await render.audio_packet_hash(settings, final)
            pcm = await render.command([settings.ffmpeg, "-loglevel", "error", "-i", clean,
                "-vn", "-map", "0:a:0", "-ac", "1", "-ar", "16000", "-f", "s16le", "-"])
            assert len(pcm) / 2 / 16000 == pytest.approx(2.24, abs=.08)
            samples = struct.unpack('<'+'h'*(len(pcm)//2), pcm)[3200:19200]
            crossings = sum(a <= 0 < b for a, b in zip(samples, samples[1:]))
            assert crossings == pytest.approx(880, abs=3)
        else:
            assert receipt["audio_packet_sha256"] is None
        assert not list(folder.glob('.clean-*.mp4'))
    finally:
        store.close()


@pytest.mark.asyncio
async def test_master_timeline_failure_cannot_publish_partial_master_or_complete_job(tmp_path, monkeypatch):
    settings = settings_for(tmp_path)
    source = tmp_path / "source.mp4"
    await fixture_video(settings, source, False)
    store = Store(tmp_path)
    try:
        job = make_job(store, source, audio=False)
        folder = tmp_path / "exports" / job["id"]
        folder.mkdir(parents=True)
        # A failed replacement must preserve any previously committed master.
        (folder / "clean.mp4").write_bytes(b"previous-complete-master")
        (folder / "clean-master.json").write_text('{"previous":true}')
        actual_probe = render.probe

        async def invalid_master_clock(settings, path):
            info = await actual_probe(settings, path)
            if Path(path).name.startswith('.clean-'):
                info["duration"] += 5
            return info

        monkeypatch.setattr(render, "probe", invalid_master_clock)
        await render.Renderer(settings, store).run(job["id"])
        assert store.job(job["id"])["status"] == "failed"
        assert "母版时间轴" in store.job(job["id"])["error"]
        assert (folder / "clean.mp4").read_bytes() == b"previous-complete-master"
        assert json.loads((folder / "clean-master.json").read_text()) == {"previous": True}
        assert not list(folder.glob('.clean-*.mp4'))
    finally:
        store.close()
