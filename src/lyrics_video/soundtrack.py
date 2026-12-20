"""The song's own audio in the finished video: muxed unchanged after the frames are rendered, then checked (ADR-016).

The frames come from audio-spectrum-app's `render_video` without audio. ffmpeg then copies the audio file's stream
into the `.mov` next to the frames. Where a copy is not possible (a codec `.mov` cannot hold, or a part of the song),
the audio is decoded and stored as PCM, which loses nothing more. Either way the output's decoded samples must equal
the audio file's decoded samples, or the video is not written.
"""

import json
import math
import os
import shutil
import subprocess
import time
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path

from audio_spectrum import Cancelled

from lyrics_video.errors import SpectrumError

CancelCheck = Callable[[], bool]

# Codecs whose stream a `.mov` holds as it is: PCM in every common sample format and Apple Lossless.
PCM_CODECS = {
    f"pcm_{kind}{suffix}"
    for kind in ("s16", "s24", "s32", "f32", "f64")
    for suffix in ("le", "be")
} | {"pcm_u8", "pcm_s8"}
LOSSLESS_COPY = PCM_CODECS | {"alac"}
# Lossy codecs that a `.mov` holds; copied when the check confirms the samples, decoded to PCM otherwise.
LOSSY_COPY = {"aac", "mp3"}
# PCM for a decoded stream, by the decoder's sample format, so the stored samples are exactly the decoded ones.
PCM_FOR_SAMPLE_FORMAT = {"u8": "pcm_u8", "s16": "pcm_s16le", "s32": "pcm_s32le", "flt": "pcm_f32le", "dbl": "pcm_f64le"}
POLL_SECONDS = 0.05


@dataclass(frozen=True)
class AudioStream:
    codec: str
    sample_rate: int
    channels: int
    sample_format: str
    bits: int
    """Bits per sample the source really carries (for example 24 for a 24-bit FLAC decoded to 32-bit samples)."""

    def pcm_codec(self) -> str:
        """PCM that holds this stream's decoded samples exactly."""
        if self.codec in PCM_CODECS:
            return self.codec
        base = self.sample_format.removesuffix("p")
        if base == "s32" and self.bits == 24:
            return "pcm_s24le"
        return PCM_FOR_SAMPLE_FORMAT.get(base, "pcm_f64le")


@dataclass(frozen=True)
class VideoPart:
    """A video of part of the song: frames `first_frame` to `first_frame + frames` of the whole song's video."""

    first_frame: int
    frames: int
    fps: float

    @classmethod
    def starting_at(cls, start: float, frames: int, fps: float) -> "VideoPart":
        """The part whose first frame is on screen at `start`: frame n is shown from n / fps, as audio-spectrum-app
        picks it."""
        return cls(math.floor(start * fps + 1e-9), frames, fps)

    def samples(self, sample_rate: int) -> "AudioRange":
        """The samples under these frames. A range past the end of the audio stops at its end."""
        return AudioRange(
            round(self.first_frame * sample_rate / self.fps),
            round((self.first_frame + self.frames) * sample_rate / self.fps),
        )


@dataclass(frozen=True)
class AudioRange:
    """Samples `first` to `last` (exclusive) of the audio file."""

    first: int
    last: int


def probe_audio(path: Path) -> AudioStream:
    """The first audio stream of `path`."""
    command = [
        _tool("ffprobe"), "-v", "error", "-select_streams", "a:0", "-show_entries",
        "stream=codec_name,sample_rate,channels,sample_fmt,bits_per_raw_sample,bits_per_sample",
        "-of", "json", str(path),
    ]
    result = subprocess.run(command, capture_output=True, text=True)
    streams = json.loads(result.stdout or "{}").get("streams", []) if result.returncode == 0 else []
    if not streams:
        raise SpectrumError(f"{path}: no audio stream found ({result.stderr.strip() or 'ffprobe found nothing'})")
    stream = streams[0]
    bits = int(stream.get("bits_per_raw_sample") or 0) or int(stream.get("bits_per_sample") or 0)
    return AudioStream(
        codec=stream["codec_name"],
        sample_rate=int(stream["sample_rate"]),
        channels=int(stream["channels"]),
        sample_format=stream.get("sample_fmt", ""),
        bits=bits,
    )


def add_soundtrack(
    video: Path,
    audio_path: Path,
    output: Path,
    part: VideoPart | None = None,
    cancel: CancelCheck | None = None,
) -> str:
    """Write `output` (a `.mov`): the frames of `video` and the audio of `audio_path` (the samples under `part`, for a
    part of the song), with the same samples. Returns how the audio was stored: "copy" or the PCM codec. Leaves no
    file on failure."""
    stream = probe_audio(audio_path)
    audio_range = part.samples(stream.sample_rate) if part is not None else None
    partial = output.with_name(f".{output.stem}.partial-{os.getpid()}{output.suffix}")
    attempts = []
    if audio_range is None and stream.codec in LOSSLESS_COPY | LOSSY_COPY:
        attempts.append("copy")
    attempts.append(stream.pcm_codec())
    try:
        for audio_codec in attempts:
            _mux(video, audio_path, partial, audio_codec, audio_range, cancel)
            if _same_samples(partial, audio_path, audio_range, cancel):
                partial.replace(output)
                return audio_codec
            if audio_codec == "copy" and stream.codec in LOSSY_COPY:
                continue  # a lossy stream whose copy decodes differently (priming, edit lists): store PCM instead
            break
        raise SpectrumError(
            f"the audio in {output.name} does not match {audio_path.name} sample for sample; no video was written"
        )
    finally:
        partial.unlink(missing_ok=True)


def _mux(
    video: Path, audio_path: Path, output: Path, audio_codec: str, audio_range: AudioRange | None,
    cancel: CancelCheck | None,
) -> None:
    command = [
        _tool("ffmpeg"), "-y", "-v", "error", "-i", str(video), "-i", str(audio_path),
        "-map", "0:v:0", "-map", "1:a:0", "-map_chapters", "-1", "-c:v", "copy",
    ]
    if audio_range is not None:
        command += ["-af", f"atrim=start_sample={audio_range.first}:end_sample={audio_range.last},asetpts=N/SR/TB"]
    command += ["-c:a", audio_codec, "-movflags", "+faststart", str(output)]
    _run(command, cancel, f"adding the audio to {output.name}")


def _same_samples(video: Path, audio_path: Path, audio_range: AudioRange | None, cancel: CancelCheck | None) -> bool:
    trim = None
    if audio_range is not None:
        trim = f"atrim=start_sample={audio_range.first}:end_sample={audio_range.last}"
    return _decoded_md5(video, None, cancel) == _decoded_md5(audio_path, trim, cancel)


def _decoded_md5(path: Path, trim: str | None, cancel: CancelCheck | None) -> str:
    """MD5 of the first audio stream decoded to 64-bit floats, which hold every common sample format exactly."""
    command = [_tool("ffmpeg"), "-v", "error", "-i", str(path), "-map", "0:a:0"]
    if trim is not None:
        command += ["-af", trim]
    command += ["-c:a", "pcm_f64le", "-f", "md5", "-"]
    return _run(command, cancel, f"checking the audio of {path.name}").strip()


def _run(command: list[str], cancel: CancelCheck | None, what: str) -> str:
    """Run ffmpeg, stopping it when `cancel` says so (raises `Cancelled`); returns its standard output."""
    process = subprocess.Popen(command, stdout=subprocess.PIPE, stderr=subprocess.PIPE, start_new_session=True)
    try:
        while process.poll() is None:
            if cancel is not None and cancel():
                process.terminate()
                process.wait()
                raise Cancelled(f"{what} was cancelled")
            time.sleep(POLL_SECONDS)
        stdout, stderr = process.communicate()
    finally:
        if process.poll() is None:
            process.kill()
            process.wait()
    if process.returncode != 0:
        raise SpectrumError(f"ffmpeg failed while {what}: {stderr.decode(errors='replace').strip()}")
    return stdout.decode()


def _tool(name: str) -> str:
    path = shutil.which(name)
    if path is None:
        raise SpectrumError(f"{name} is not installed (brew install ffmpeg)")
    return path
