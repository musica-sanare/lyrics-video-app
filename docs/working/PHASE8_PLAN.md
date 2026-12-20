[Docs index](../en/README.md)

# Phase 8 plan: videos with the song's original audio

Status: approved by the owner on 2026-12-20 with every recommended option (A1, B1, C1). The owner chose the same
day that the page offers two formats, both with the original audio, and no longer the H.264 video with AAC audio.

## Goal

Every video this app writes carries the song's audio exactly as it is in the song's audio file: the same samples,
never re-encoded to a lossy format. When rendering, the page lets the owner choose between two formats:

| Format | Video | Audio | File | For |
|---|---|---|---|---|
| Standard (default) | H.264, CRF 18, as today | The original audio, unchanged | `videos/<song file name>.mov` | Uploading (YouTube) and watching; about the size of today's `.mp4` plus the audio file |
| ProRes | ProRes 422 | The original audio, unchanged | `videos/<song file name>_prores.mov` | Editing in another app; about 1.2 GB a minute at 1080p30 |

Not in this phase: other video codecs or quality settings on the page; a lossless audio option inside `.mp4`
(Apple Lossless); changes to audio-spectrum-app; the preview video (it stays small and silent).

Inputs: [Decisions](DECISIONS.md) ADR-001 and ADR-007, `render.py`, `web/app.py`, `web/static/app.js`,
audio-spectrum-app's `EncodeSettings` and `render_video` (public API, tag `v0.5.0`).

## Today

- The page's "Render video" starts at once and writes `videos/<song file name>.mp4`: H.264 (CRF 18) with the audio
  encoded to AAC at 320 kbit/s by audio-spectrum-app's encoder. `lyrics-video render --codec prores` writes ProRes 422
  with 24-bit PCM audio into `.mov`; the page cannot choose it.
- Measured on 2026-12-20 with the owner's song (309.2 s, 24-bit 44.1 kHz WAV) and the video rendered from the page:
  - The `.mp4`'s audio has exactly the WAV's sample count, and cross-correlation at 14 points from 1 s to 306 s
    finds an offset of 0 samples, decoded both by ffmpeg and by Core Audio. The audio is in time, but AAC is lossy.
  - The drift the owner heard came from iMovie: its project runs at 29.97 fps and 48 kHz while the video is 30 fps.
    A 0.1 % retiming matches the drift that grows to about 0.3 s at the end. The old Unity spectrum videos (30 fps)
    drifted the same way in the same kind of project. Exporting from iMovie also re-encodes the audio.
  - The same 10 s rendered as H.264 (CRF 18) and as ProRes 422: 4.3 MB against 198 MB; SSIM 0.991 (worst frame
    0.991) and PSNR 43.1 dB between them. At normal viewing they look the same, and YouTube re-encodes either.
- audio-spectrum-app's `EncodeSettings(include_audio=False)` writes a video without audio. Its encoder writes to a
  temporary file next to the output and renames it only when ffmpeg succeeds.

## Options

### A. How the original audio gets into the video

| Option | For | Against | Recommendation |
|---|---|---|---|
| A1. This app renders the video without audio through `render_video`, then muxes the audio file into the final `.mov` with ffmpeg (stream copy) and checks the samples | No change to audio-spectrum-app; the audio is the file's own stream; both formats use one path | A second ffmpeg step in this repository; a temporary video file the size of the result | **Recommended** |
| A2. audio-spectrum-app gains an audio pass-through option (for example `EncodeSettings(audio="copy")`) and a new tag; this app sets it | One ffmpeg run; audio-spectrum-app's own videos gain it too | Work and a release in the other repository first, planned in its own workspace; this phase waits for it | Later, as a proposal for audio-spectrum-app |

### B. The command line

| Option | For | Against | Recommendation |
|---|---|---|---|
| B1. `lyrics-video render` writes the same two formats: `--codec h264` (default) is the standard `.mov`, `--codec prores` the ProRes `.mov`; `-o` must end in `.mov` | One rule everywhere: the audio is never re-encoded; the page and the command make the same files | The default file changes from `.mp4` to `.mov`; an `-o x.mp4` now fails with a message that says why | **Recommended** |
| B2. The command keeps `.mp4` with AAC as its default and adds the two formats | Old scripts keep working | A lossy-audio path stays, the opposite of the goal | Not recommended |

### C. The ProRes file name

| Option | Recommendation |
|---|---|
| C1. `<song file name>_prores.mov`, so the two formats never replace each other | **Recommended** |
| C2. The same name for both, replaced after asking | Not recommended: one format silently stands for the other |

## Design

### The render dialog (page)

"Render video" opens a dialog instead of starting at once:

```
┌─ Render video ──────────────────────────────────────┐
│ Format                                               │
│ (●) Standard: H.264 with the original audio (.mov)   │
│     Looks the same, small file. For YouTube.         │
│ ( ) ProRes: ProRes 422 with the original audio (.mov)│
│     For editing in another app. About 6.1 GB.        │
│                                                      │
│ Audio: the song's audio file as it is (no loss)      │
│ File: videos/<song file name>.mov                    │
│                                    [Cancel] [Render] │
└──────────────────────────────────────────────────────┘
```

- The last format chosen is remembered in the app's `settings.json`, like the last design of a new song; the first
  default is Standard.
- The ProRes size is estimated from the song's length, size and frame rate (about 0.32 bytes a pixel a frame,
  measured above). The standard size depends on the picture and is not estimated.
- The file line follows the choice. An existing file is replaced only after the confirmation asked today.
- The button keeps its rules: it waits for Save and for a timing file, and one render runs at a time.
- The render bar shows "Adding the audio…" during the mux step and, when done, "The audio matches the song's audio
  file." Cancel works in every step and leaves no file.
- All new strings in the page's four locales (English, Japanese, French, Spanish).

### Rendering and muxing (A1)

- `render.py`: `Codec` stays `"h264" | "prores"`; `SUFFIXES` becomes `.mov` for both, and `default_output` adds
  `_prores` for ProRes (C1). `prepare_render` asks `render_video` for a video without audio
  (`EncodeSettings(include_audio=False)`) into a hidden temporary file in the output folder.
- New module `soundtrack.py`, after the video is rendered:
  1. Probe the audio file with `ffprobe`: codec, sample rate, channels, sample format.
  2. Mux: `ffmpeg -i video -i audio -map 0:v:0 -map 1:a:0 -c:v copy` and, for the audio, `-c:a copy` when the whole
     song is rendered and `.mov` accepts the codec (PCM WAV and AIFF, AAC, ALAC, MP3). Otherwise (FLAC or Opus, or a
     part of the song from `--start`/`--duration`) the audio is decoded and written as PCM with the source's bit depth
     (`atrim` by samples for a part). PCM loses nothing, so the result decodes to the same samples as the source.
  3. Check: decode the output's audio and the source (the same range for a part) to 32-bit PCM and compare their MD5
     sums. A mismatch fails the render with a clear message and leaves no file.
  4. Write to a temporary name next to the output and rename it at the end; remove the temporary video on success,
     failure and cancel.
- The video keeps its length: the last frame may end up to one frame after the audio, as today.
- `PreparedRender` and the web `RenderTask` gain the step ("video", "audio") for the progress bar.
- audio-spectrum-app is used through its public API only and is not changed.

### API and command

- `POST /api/render` takes `{"overwrite": bool, "codec": "h264" | "prores"}` (default: the remembered choice).
  `GET /api/render/options` returns the two formats with their file names and the ProRes estimate for the dialog.
- `lyrics-video render` (B1): same flags; the default output is `videos/<song file name>.mov`; `--crf` still applies to
  H.264; `-o` must end in `.mov`.
- Videos written before this phase (`.mp4`) are left alone.

### Tests

Generated signals only (16-bit and 24-bit WAV, a FLAC made by ffmpeg from a generated WAV), short and small videos:

- Each format: the streams (H.264 or ProRes video, the audio codec kept), the file name, and decoded audio equal to
  the source sample for sample.
- A part of the song: the audio equals the source's samples in that range.
- FLAC source: PCM in the output with equal samples.
- A forced mismatch in the check fails the render and leaves no file; a cancel during the mux leaves no file and no
  temporary file.
- Command: the default `.mov`, `-o x.mp4` refused with its reason.
- Page API: the codec in the request, the remembered choice, the options route, the token on the new route.

### Documentation

- User guide (English and Japanese): the dialog, the two formats, the command's default file, and a note that
  editors such as iMovie retime a 30 fps video in a 29.97 fps project (the video's `[video] fps` can match the
  project when a video is edited further).
- Architecture (English and Japanese): `soundtrack.py` after `render_video`.
- ADR-016: the original audio muxed by this app, never re-encoded (A1, B1, C1); ADR-007 gets an update line.
- Both doc indexes: this plan and the acceptance report.

## Milestones and commits

| Milestone | Commit | Content |
|---|---|---|
| 0. Plan | `docs: add Phase 8 plan` | This plan, linked from both indexes |
| 1. Original audio | `feat: keep the original audio in videos` | `soundtrack.py`, `.mov` for both formats, `_prores`, the check, the command, tests, docs |
| 2. Render dialog | `feat: choose the video format when rendering` | The dialog, the remembered choice, the options route, locales, tests, docs |
| 3. Owner's check | none | The owner renders the new song in both formats from the page and plays them; the full-song audio is measured again against the WAV |
| 4. Acceptance | `docs: accept Phase 8` | ADR-016, `PHASE8_ACCEPTANCE.md`, version 0.7.0 |

## Acceptance criteria

| Criterion | How it is checked |
|---|---|
| Both formats decode to the audio file's samples exactly, for the whole song and for a part | Tests; the owner's song measured in milestone 3 |
| No lossy re-encoding of the audio anywhere in `render` or on the page | Code review; tests on the output's audio codec |
| The page offers the two formats, remembers the choice and shows the file name | The owner tries it |
| Standard video looks like today's video at a similar size (plus the audio file) | The owner's check; file sizes recorded |
| A failed check or a cancel leaves no video and no temporary file | Tests |
| audio-spectrum-app is unchanged and used through its public API only | Review |
| Docs in English and Japanese | Hash check |

## Questions for the owner

Answers (2026-12-20): the owner accepted every recommendation.

- Q1: A1; audio-spectrum-app stays unchanged.
- Q2: B1; the command writes the same two `.mov` formats.
- Q3: C1; the ProRes file is `<song file name>_prores.mov`.

The questions as asked:

- Q1. Option A1: this app adds the original audio after rendering, with a sample check, and audio-spectrum-app stays
  unchanged (recommended)? A pass-through option in audio-spectrum-app (A2) can be proposed in its own workspace later.
- Q2. Option B1: the command writes the same two `.mov` formats, so its default file changes from `.mp4` to `.mov`
  (recommended)?
- Q3. Option C1: the ProRes file is `<song file name>_prores.mov` (recommended)?
