[Docs index](../en/README.md)

# Phase 8 acceptance: videos with the song's original audio

Status: accepted by the owner on 2026-12-20. Version 0.7.0.

Plan: [PHASE8_PLAN.md](PHASE8_PLAN.md). Decision: ADR-016 in [DECISIONS.md](DECISIONS.md). Machine: Apple M1
(8 cores), Python 3.13, audio-spectrum-app 0.5.0 (tag `v0.5.0`), ffmpeg 9.0.2, uv 0.13.5.

## 1. Delivered

| Milestone | Commit | Content |
|---|---|---|
| 0. Plan | `91c155b` | Plan; approved with every recommendation (A1, B1, C1) |
| 1. Original audio | `df0a8e2` | `soundtrack.py`: the song's audio muxed into a `.mov` unchanged and checked sample for sample; `.mov` for both formats, `_prores` for ProRes; the command, tests, docs |
| 2. Render dialog | `0a06ac3` | The page's dialog with Standard and ProRes, the file name, the ProRes size estimate and the remembered choice; `GET /api/render/options`; the audio step in the render bar; four locales, tests, docs |
| 3. Owner's check | none | The owner rendered the new song from the page and played it (section 2) |
| 4. Acceptance | this commit | ADR-016, this report, version 0.7.0 |

## 2. The owner's results

- **The page works.** The owner restarted the app, rendered the new song (309.2 s, 24-bit 44.1 kHz WAV) in the
  standard format from the dialog and reported no problem.
- **The audio is the WAV's audio.** The owner's video (`h264` video, `pcm_s24le` audio, 9,277 frames at 30 fps)
  holds exactly the WAV's bytes: the raw PCM of both, extracted with `-c:a copy`, compared equal with `cmp`. This is
  a second check beside the app's own MD5 check of the decoded samples.
- **The remembered choice is kept.** The app's `settings.json` holds `render_codec` after the render.

## 3. Acceptance criteria

| Criterion | Result | Evidence |
|---|---|---|
| Both formats decode to the audio file's samples exactly, for the whole song and for a part | Met | `test_soundtrack.py` (WAV 16 and 24 bit, float, AIFF, FLAC, AAC, a part by sample); `test_render.py` for H.264 and ProRes, whole and part; the owner's song (section 2) |
| No lossy re-encoding of the audio anywhere in `render` or on the page | Met | Review: the frames are rendered with `include_audio=False`, the audio is copied or stored as PCM; tests on the output's audio codec |
| The page offers the two formats, remembers the choice and shows the file name | Met | The owner's check; a page check with a generated song (ProRes chosen, `videos/song_prores.mov`, `Esc` closes without rendering); `test_web.py` |
| Standard video looks like today's video at a similar size (plus the audio file) | Met | Same H.264 CRF 18 frames; 164 MB for the new song, of which 82 MB is the audio |
| A failed check or a cancel leaves no video and no temporary file | Met | `test_a_failed_audio_check_leaves_no_file`, `test_cancelling_while_the_audio_is_added_leaves_no_file`, the soundtrack tests; no hidden files left after the real render |
| audio-spectrum-app is unchanged and used through its public API only | Met | `render_video`, `RenderJob`, `EncodeSettings` only; the sibling repository was not touched |
| Docs in English and Japanese | Met | Translation hashes match |

Test suite: 333 tests, all passing (312 before this phase).

## 4. Measurements

On the 8-core M1, with other work running, for the new song (309.2 s, 1920×1080, 30 fps).

| Step | Result |
|---|---|
| Whole standard render from the command, frames and audio | 146.6 s (47 % of the song's length) |
| Standard video | 164 MB: about 82 MB of PCM audio, the rest H.264 |
| ProRes 422 estimate shown in the dialog | about 6.1 GB (measured about 158 Mbit/s in the plan) |
| H.264 CRF 18 against ProRes 422 on the same 10 s | SSIM 0.991, PSNR 43.1 dB; 4.3 MB against 198 MB |

## 5. Findings

- **The drift was iMovie's, not the app's.** The old video's AAC audio started at sample 0 and kept time. iMovie's
  29.97 fps project played the 30 fps video 0.1 % slower, so the WAV laid over it drifted by about 0.31 s over the
  song. The old Unity spectrum videos drifted the same way for the same reason.
- **`.mov` keeps every common lossless form as it is.** PCM in both byte orders and ALAC are copied; FLAC is stored as
  the PCM its decoder gives (`s32` with 24 bits becomes `pcm_s24le`), so no sample changes.
- **A part needs cutting by sample, not by time.** `atrim` with `start_sample` and `end_sample` from the first frame
  (`floor(start × fps)`) gives the exact samples under the part's frames.
- **macOS names files decomposed.** A title from the audio file's name showed び as ひ plus a lone dakuten;
  normalizing song text to NFC (`adbb7e7`, before this phase) fixed it.

## 6. Open items

- The ProRes format from the page on the owner's song (about 6 GB), if the owner wants it; it was checked with a
  generated song and the tests.
- A look on GitHub at the Mermaid layer diagram changed in ARCHITECTURE (en, ja), after the next push.
- A possible audio pass-through option in audio-spectrum-app (A2), proposed in its own workspace only if wanted.
- Carried over: MusicXML draft timing and automatic alignment, line clips, a measured render time with a heavier
  spectrum, only if the owner still wants them.
