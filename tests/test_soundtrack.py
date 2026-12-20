import json
import shutil
import subprocess
from pathlib import Path

import numpy as np
import pytest
from audio_spectrum import Cancelled
from signals import SAMPLE_RATE, write_sine

from lyrics_video import soundtrack
from lyrics_video.errors import SpectrumError
from lyrics_video.soundtrack import AudioRange, VideoPart, add_soundtrack, probe_audio

pytestmark = pytest.mark.skipif(shutil.which("ffmpeg") is None, reason="ffmpeg is not installed")

FPS = 10


def silent_video(path: Path, seconds: float = 1.0) -> Path:
    subprocess.run(
        ["ffmpeg", "-v", "error", "-f", "lavfi", "-i", f"color=c=blue:s=64x36:r={FPS}:d={seconds}",
         "-c:v", "libx264", "-pix_fmt", "yuv420p", str(path)],
        check=True,
    )
    return path


def decoded(path: Path) -> np.ndarray:
    """The first audio stream as 64-bit floats, (samples, channels)."""
    result = subprocess.run(
        ["ffmpeg", "-v", "error", "-i", str(path), "-map", "0:a:0", "-c:a", "pcm_f64le", "-f", "f64le", "-"],
        capture_output=True, check=True,
    )
    return np.frombuffer(result.stdout, dtype=np.float64).reshape(-1, 2)


def streams(path: Path) -> dict:
    result = subprocess.run(
        ["ffprobe", "-v", "error", "-show_entries", "stream=codec_type,codec_name", "-of", "json", str(path)],
        capture_output=True, text=True, check=True,
    )
    return {stream["codec_type"]: stream["codec_name"] for stream in json.loads(result.stdout)["streams"]}


def aac_file(folder: Path) -> Path:
    path = folder / "tone.m4a"
    subprocess.run(
        ["ffmpeg", "-v", "error", "-i", str(write_sine(folder / "for_aac.wav")), "-c:a", "aac", str(path)], check=True
    )
    return path


@pytest.mark.parametrize(
    ("name", "subtype", "stored", "codec"),
    [
        ("tone.wav", "PCM_16", "copy", "pcm_s16le"),
        ("tone.wav", "PCM_24", "copy", "pcm_s24le"),
        ("tone.wav", "FLOAT", "copy", "pcm_f32le"),
        ("tone.aiff", "PCM_24", "copy", "pcm_s24be"),
        ("tone.flac", "PCM_24", "pcm_s24le", "pcm_s24le"),
        ("tone.flac", "PCM_16", "pcm_s16le", "pcm_s16le"),
    ],
)
def test_the_whole_song_keeps_every_sample(tmp_path, name, subtype, stored, codec):
    audio = write_sine(tmp_path / name, seconds=1.0, subtype=subtype)
    video = silent_video(tmp_path / "frames.mov")

    assert add_soundtrack(video, audio, tmp_path / "out.mov") == stored

    assert streams(tmp_path / "out.mov") == {"video": "h264", "audio": codec}
    assert np.array_equal(decoded(tmp_path / "out.mov"), decoded(audio))
    assert sorted(path.name for path in tmp_path.iterdir()) == sorted([name, "frames.mov", "out.mov"])


def test_aac_is_copied_or_stored_as_its_decoded_samples(tmp_path):
    audio = aac_file(tmp_path)

    stored = add_soundtrack(silent_video(tmp_path / "frames.mov"), audio, tmp_path / "out.mov")

    assert stored in {"copy", "pcm_f32le"}
    assert np.array_equal(decoded(tmp_path / "out.mov"), decoded(audio))


def test_a_part_keeps_the_samples_under_its_frames(tmp_path):
    audio = write_sine(tmp_path / "tone.wav", seconds=2.0, subtype="PCM_24")
    part = VideoPart.starting_at(0.5, 3, FPS)

    stored = add_soundtrack(silent_video(tmp_path / "frames.mov", 0.3), audio, tmp_path / "out.mov", part)

    assert stored == "pcm_s24le"
    assert part.samples(SAMPLE_RATE) == AudioRange(24000, 38400)
    assert np.array_equal(decoded(tmp_path / "out.mov"), decoded(audio)[24000:38400])


def test_a_part_starts_on_the_frame_audio_spectrum_app_shows():
    assert VideoPart.starting_at(2.3, 1, 30).first_frame == 69
    assert VideoPart.starting_at(0.05, 1, 10).first_frame == 0
    assert VideoPart(5, 10, 10).samples(44100) == AudioRange(22050, 66150)


def test_a_mismatch_writes_no_video(tmp_path, monkeypatch):
    audio = write_sine(tmp_path / "tone.wav", subtype="PCM_24")
    video = silent_video(tmp_path / "frames.mov")
    monkeypatch.setattr(soundtrack, "_decoded_md5", lambda path, trim, cancel: str(path))

    with pytest.raises(SpectrumError, match="does not match tone.wav sample for sample"):
        add_soundtrack(video, audio, tmp_path / "out.mov")

    assert sorted(path.name for path in tmp_path.iterdir()) == ["frames.mov", "tone.wav"]


def test_a_lossy_copy_that_decodes_differently_is_stored_as_pcm(tmp_path, monkeypatch):
    audio = aac_file(tmp_path)
    real = soundtrack._decoded_md5
    calls = []

    def first_check_fails(path, trim, cancel):
        calls.append(path)
        return "different" if len(calls) == 1 else real(path, trim, cancel)

    monkeypatch.setattr(soundtrack, "_decoded_md5", first_check_fails)

    assert add_soundtrack(silent_video(tmp_path / "frames.mov"), audio, tmp_path / "out.mov") == "pcm_f32le"
    assert np.array_equal(decoded(tmp_path / "out.mov"), decoded(audio))


def test_cancelling_leaves_no_file(tmp_path):
    audio = write_sine(tmp_path / "tone.wav")
    video = silent_video(tmp_path / "frames.mov")

    with pytest.raises(Cancelled):
        add_soundtrack(video, audio, tmp_path / "out.mov", cancel=lambda: True)

    assert sorted(path.name for path in tmp_path.iterdir()) == ["frames.mov", "tone.wav"]


def test_a_file_without_audio_is_refused(tmp_path):
    video = silent_video(tmp_path / "frames.mov")

    with pytest.raises(SpectrumError, match="no audio stream"):
        probe_audio(video)
    with pytest.raises(SpectrumError, match="no audio stream"):
        add_soundtrack(video, video, tmp_path / "out.mov")
    assert not (tmp_path / "out.mov").exists()


def test_the_pcm_for_decoded_samples():
    stream = soundtrack.AudioStream
    assert stream("flac", 48000, 2, "s32", 24).pcm_codec() == "pcm_s24le"
    assert stream("flac", 48000, 2, "s16", 16).pcm_codec() == "pcm_s16le"
    assert stream("aac", 48000, 2, "fltp", 0).pcm_codec() == "pcm_f32le"
    assert stream("opus", 48000, 2, "flt", 0).pcm_codec() == "pcm_f32le"
    assert stream("pcm_s24be", 48000, 2, "s32", 24).pcm_codec() == "pcm_s24be"
    assert stream("weird", 48000, 2, "s64", 0).pcm_codec() == "pcm_f64le"
