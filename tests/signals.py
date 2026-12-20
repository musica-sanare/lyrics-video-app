"""Synthetic test signals. Tests never use real songs."""

from pathlib import Path

import numpy as np
import soundfile

SAMPLE_RATE = 48000


def write_sine(
    path: Path, frequency: float = 440.0, seconds: float = 1.0, amplitude: float = 0.5, subtype: str | None = None
) -> Path:
    """A stereo sine; `subtype` is soundfile's sample format, such as "PCM_24" (its default for the file type if
    None). The right channel is a fifth higher, so swapped or mixed channels show in a sample comparison."""
    t = np.arange(round(seconds * SAMPLE_RATE)) / SAMPLE_RATE
    left = (amplitude * np.sin(2 * np.pi * frequency * t)).astype(np.float32)
    right = (amplitude * np.sin(2 * np.pi * frequency * 1.5 * t)).astype(np.float32)
    soundfile.write(path, np.stack([left, right], axis=1), SAMPLE_RATE, subtype=subtype)
    return path


def write_silence(path: Path, seconds: float = 1.0) -> Path:
    return write_sine(path, seconds=seconds, amplitude=0.0)
