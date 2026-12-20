import io
import json
import re
import shutil
import subprocess
import threading
import time
from pathlib import Path

import numpy as np
import pytest
from audio_spectrum import Cancelled
from fastapi.testclient import TestClient
from PIL import Image
from signals import write_sine
from test_render import probe

from lyrics_video.cli import EXIT_FAILED, main
from lyrics_video.config import load_song
from lyrics_video.render import prores_bytes
from lyrics_video.still import make_stills
from lyrics_video.web import app as web_app
from lyrics_video.web.app import STATIC, Songs, SyncSession, create_app

TOKEN = "test-token"
HOST = "testserver"
LYRICS = "一行目\n\n三行目;下の行\n"
TIMED = [{"rows": ["一行目"], "start": 0.5, "end": None}, {"rows": ["三行目", "下の行"], "start": 1.5, "end": 2.5}]


def make_song(folder: Path, font: Path, timing: bool = True) -> Path:
    write_sine(folder / "tone.wav", seconds=3.0)
    Image.new("RGB", (640, 480), (30, 60, 90)).save(folder / "bg.png")
    (folder / "lyrics.txt").write_text(LYRICS, encoding="utf-8")
    song = folder / "song.toml"
    song.write_text(
        ('timing = "lyrics.lrc"\n' if timing else "")
        + 'audio = "tone.wav"\nbackground_image = "bg.png"\ntitle = "Title"\n'
        + f'[fonts]\ndefault = "{font}"\n[video]\nwidth = 480\nheight = 270\n',
        encoding="utf-8",
    )
    return song


@pytest.fixture
def song(tmp_path, sans_font):
    return make_song(tmp_path, sans_font)


@pytest.fixture
def client(song):
    return TestClient(create_app(SyncSession(load_song(song)), TOKEN, {HOST}))


def get(client, path, headers=None):
    return client.get(path, headers={"X-Token": TOKEN, **(headers or {})})


def post(client, path, body):
    return client.post(path, json=body, headers={"X-Token": TOKEN})


def test_api_requests_need_the_token(client):
    assert client.get("/api/song").status_code == 403
    assert client.get("/api/song", headers={"X-Token": "wrong"}).status_code == 403
    assert client.post("/api/timing", json={"lines": TIMED}).status_code == 403
    assert get(client, "/api/song").status_code == 200


def test_the_token_in_the_url_is_accepted_for_the_audio_only(client):
    assert client.get(f"/api/audio?token={TOKEN}").status_code == 200
    assert client.get("/api/audio?token=wrong").status_code == 403
    assert client.get("/api/audio?token=ü").status_code == 403
    assert client.get(f"/api/song?token={TOKEN}").status_code == 403
    assert client.post(f"/api/timing?token={TOKEN}", json={"lines": TIMED}).status_code == 403


def test_foreign_hosts_are_refused(client):
    assert client.get("/", headers={"Host": "evil.example"}).status_code == 403
    assert get(client, "/api/song", headers={"Host": "evil.example"}).status_code == 403


def test_the_page_and_no_cross_origin_headers(client):
    response = client.get("/", headers={"Origin": "http://evil.example"})

    assert response.status_code == 200
    assert "app.js" in response.text
    assert not any(name.lower().startswith("access-control-") for name in response.headers)


def test_the_audio_can_be_read_in_ranges(client, song):
    whole = (song.parent / "tone.wav").read_bytes()

    response = client.get(f"/api/audio?token={TOKEN}", headers={"Range": "bytes=100-199"})

    assert response.status_code == 206
    assert response.content == whole[100:200]
    assert response.headers["content-range"] == f"bytes 100-199/{len(whole)}"


def test_first_load_takes_the_lines_from_the_lyrics(client):
    data = get(client, "/api/song").json()

    assert data["lines"] == [{"rows": ["一行目"], "start": None, "end": None}, {"rows": ["三行目", "下の行"], "start": None, "end": None}]
    assert (data["timing_exists"], data["timing_configured"], data["changes"]) == (False, True, [])
    assert (data["timing_file"], data["lyrics_file"], data["title"]) == ("lyrics.lrc", "lyrics.txt", "Title")
    assert data["duration"] == pytest.approx(3.0)
    assert (data["lead"], data["fade"], data["transition"]) == (0.2, 0.3, "sequential")


def test_saving_writes_the_timing_and_keeps_a_backup(client, song):
    timing = song.parent / "lyrics.lrc"

    assert post(client, "/api/timing", {"lines": TIMED}).json() == {"timing_file": "lyrics.lrc"}
    first = timing.read_text(encoding="utf-8")
    assert first == "[00:00.50]一行目\n[00:01.50]三行目;下の行\n[00:02.50]\n"
    assert not (song.parent / "lyrics.lrc.bak").exists()

    moved = [dict(TIMED[0], start=0.6), TIMED[1]]
    assert post(client, "/api/timing", moved).status_code == 422
    assert post(client, "/api/timing", {"lines": moved}).status_code == 200
    assert (song.parent / "lyrics.lrc.bak").read_text(encoding="utf-8") == first
    assert get(client, "/api/song").json()["lines"][0]["start"] == 0.6


def test_a_round_trip_keeps_the_times(client):
    lines = [{"rows": ["一行目"], "start": 0.37, "end": 1.01}, {"rows": ["三行目", "下の行"], "start": 1.42, "end": None}]

    post(client, "/api/timing", {"lines": lines})

    assert get(client, "/api/song").json()["lines"] == lines


@pytest.mark.parametrize(
    ("lines", "message"),
    [
        ([dict(TIMED[0], start=2.0), TIMED[1]], "line 2"),
        ([dict(TIMED[0], start=2.9, end=3.5)], "after the end of the song"),
        ([{"rows": ["a;b"], "start": 0.5, "end": None}], "line 1"),
        ([{"rows": [""], "start": 0.5, "end": None}], "line 1"),
        ([{"rows": ["a"], "start": None, "end": 1.0}], "an end time needs a start time"),
    ],
)
def test_invalid_timing_is_not_saved(client, song, lines, message):
    response = post(client, "/api/timing", {"lines": lines})

    assert response.status_code == 400
    assert message in response.json()["message"]
    assert not (song.parent / "lyrics.lrc").exists()


def test_a_changed_lyrics_file_keeps_the_times_of_unchanged_lines(client, song):
    post(client, "/api/timing", {"lines": TIMED})
    (song.parent / "lyrics.txt").write_text("一行目\n新しい行\n三行目;下の行\n", encoding="utf-8")

    data = get(client, "/api/song").json()

    assert data["lines"] == [TIMED[0], {"rows": ["新しい行"], "start": None, "end": None}, TIMED[1]]
    assert data["changes"] == [{"kind": "added", "rows": ["新しい行"]}]


def test_stills_are_the_frames_of_the_video(client, song):
    post(client, "/api/timing", {"lines": TIMED})
    make_stills(load_song(song), [1.0, 2.0])

    for seconds in (1.0, 2.0):
        response = post(client, "/api/still", {"lines": TIMED, "time": seconds})
        assert response.headers["content-type"] == "image/png"
        page = np.asarray(Image.open(io.BytesIO(response.content)))
        expected = np.asarray(Image.open(song.parent / f"stills/soft_{seconds:g}s.png"))
        assert np.array_equal(page, expected)


def test_stills_follow_unsaved_times(client):
    one = post(client, "/api/still", {"lines": TIMED, "time": 1.0}).content
    moved = post(client, "/api/still", {"lines": [dict(TIMED[0], start=1.2), TIMED[1]], "time": 1.0}).content

    assert one != moved


def test_a_still_outside_the_song_is_an_error(client):
    response = post(client, "/api/still", {"lines": TIMED, "time": 9.0})

    assert response.status_code == 400
    assert "outside" in response.json()["message"]


def test_without_a_timing_key_the_timing_goes_next_to_the_lyrics(tmp_path, sans_font):
    song = make_song(tmp_path, sans_font, timing=False)
    client = TestClient(create_app(SyncSession(load_song(song)), TOKEN, {HOST}))

    assert get(client, "/api/song").json()["timing_configured"] is False
    post(client, "/api/timing", {"lines": TIMED})
    assert (tmp_path / "lyrics.lrc").is_file()


def test_sync_reports_song_errors_before_serving(tmp_path, sans_font, capsys):
    song = make_song(tmp_path, sans_font)
    song.write_text(song.read_text(encoding="utf-8").replace('audio = "tone.wav"\n', ""), encoding="utf-8")

    assert main(["sync", str(song), "--no-browser"]) == EXIT_FAILED
    assert "audio is not set" in capsys.readouterr().err


def messages(code):
    return json.loads((STATIC / "i18n" / f"{code}.json").read_text(encoding="utf-8"))["messages"]


@pytest.mark.parametrize("code", ["ja", "es", "fr"])
def test_messages_are_complete_in_every_language(code):
    english = messages("en")
    translated = messages(code)

    assert translated.keys() == english.keys()
    for key, text in english.items():
        assert set(re.findall(r"\{\w+\}", translated[key])) == set(re.findall(r"\{\w+\}", text)), key
        assert len(re.findall(r"\[\[", translated[key])) == len(re.findall(r"\[\[", text)), key


def test_every_message_the_page_uses_exists():
    script = (STATIC / "app.js").read_text(encoding="utf-8")
    page = (STATIC / "index.html").read_text(encoding="utf-8")
    used = set(re.findall(r'\bt\("([a-z_]+\.[a-z_.]+)"', script)) | set(re.findall(r'data-i18n="([^"]+)"', page))
    used |= {"play.pause", "help.tap", "help.adjust", "notice.added", "notice.removed"}
    used |= {"transition.crossfade", "transition.sequential"}

    assert used - messages("en").keys() == set()


# --- Rendering from the page ---------------------------------------------------------------------------------------


@pytest.fixture
def session(song):
    session = SyncSession(load_song(song))
    yield session
    session.close()


@pytest.fixture
def render_client(session):
    return TestClient(create_app(session, TOKEN, {HOST}))


def wait_for_render(client, timeout=60.0):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        snapshot = get(client, "/api/render").json()
        if snapshot["state"] != "running":
            return snapshot
        time.sleep(0.05)
    raise AssertionError("the render did not finish")


class HeldRender:
    """Stands in for the real render: runs until released or cancelled, so tests can act while it runs."""

    def __init__(self):
        self.release = threading.Event()

    def __call__(self, prepared, progress=None, cancel=None, step=None):
        progress(0, 10)
        while not self.release.is_set():
            if cancel():
                raise Cancelled("cancelled")
            time.sleep(0.01)
        progress(10, 10)
        if step is not None:
            step("audio")


@pytest.fixture
def held(monkeypatch):
    held = HeldRender()
    monkeypatch.setattr(web_app, "render", held)
    yield held
    held.release.set()


@pytest.mark.skipif(shutil.which("ffmpeg") is None, reason="ffmpeg is not installed")
def test_the_page_renders_the_saved_timing(render_client, song):
    post(render_client, "/api/timing", {"lines": TIMED})

    started = post(render_client, "/api/render", {})
    snapshot = wait_for_render(render_client)

    assert started.status_code == 200 and started.json()["state"] == "running"
    assert snapshot["state"] == "done", snapshot
    assert snapshot["output"] == "videos/song.mov"
    assert snapshot["frame"] == snapshot["frames"] == 90
    assert snapshot["step"] == "audio"
    assert [path.name for path in (song.parent / "videos").iterdir()] == ["song.mov"]


def test_rendering_needs_saved_timing(render_client):
    response = post(render_client, "/api/render", {})

    assert response.status_code == 400
    assert "save the timing first" in response.json()["message"]


def test_one_render_at_a_time_and_no_saving_while_it_runs(render_client, held):
    post(render_client, "/api/timing", {"lines": TIMED})
    assert post(render_client, "/api/render", {}).json()["state"] == "running"

    second = post(render_client, "/api/render", {})
    saving = post(render_client, "/api/timing", {"lines": TIMED})

    assert (second.status_code, second.json()["code"]) == (409, "busy")
    assert (saving.status_code, saving.json()["code"]) == (409, "busy")
    held.release.set()
    assert wait_for_render(render_client)["state"] == "done"
    assert post(render_client, "/api/timing", {"lines": TIMED}).status_code == 200


def test_an_existing_video_is_replaced_only_when_asked(render_client, song, held):
    post(render_client, "/api/timing", {"lines": TIMED})
    video = song.parent / "videos" / "song.mov"
    video.parent.mkdir()
    video.write_bytes(b"kept")

    refused = post(render_client, "/api/render", {})
    allowed = post(render_client, "/api/render", {"overwrite": True})

    assert (refused.status_code, refused.json()["code"]) == (409, "output_exists")
    assert refused.json()["message"] == "videos/song.mov exists"
    assert allowed.json()["state"] == "running"


def test_the_render_dialog_offers_two_formats(render_client, session):
    options = get(render_client, "/api/render/options").json()

    assert options["codec"] == "h264"
    assert [(item["codec"], item["output"]) for item in options["formats"]] == [
        ("h264", "videos/song.mov"),
        ("prores", "videos/song_prores.mov"),
    ]
    assert options["formats"][0]["bytes"] is None
    assert options["formats"][1]["bytes"] == prores_bytes(session.song, session.preview.duration) > 0


def test_the_chosen_format_is_rendered_and_remembered(render_client, held):
    post(render_client, "/api/timing", {"lines": TIMED})

    started = post(render_client, "/api/render", {"codec": "prores"})
    post(render_client, "/api/render/cancel", {})
    wait_for_render(render_client)

    assert started.json()["output"] == "videos/song_prores.mov"
    assert get(render_client, "/api/render/options").json()["codec"] == "prores"
    assert post(render_client, "/api/render", {}).json()["output"] == "videos/song_prores.mov"


def test_an_unknown_format_is_refused(render_client):
    post(render_client, "/api/timing", {"lines": TIMED})

    assert post(render_client, "/api/render", {"codec": "mp4"}).status_code == 422


def test_cancelling_a_render(render_client, held):
    post(render_client, "/api/timing", {"lines": TIMED})
    post(render_client, "/api/render", {})

    post(render_client, "/api/render/cancel", {})

    assert wait_for_render(render_client)["state"] == "cancelled"


def test_stopping_the_server_cancels_the_render(render_client, session, held):
    post(render_client, "/api/timing", {"lines": TIMED})
    post(render_client, "/api/render", {})

    session.render.stop()

    assert not session.render.running()
    assert session.render.snapshot(session.song.path.parent)["state"] == "cancelled"


def test_show_in_finder_only_for_the_finished_video(render_client, song, held, monkeypatch):
    opened = []
    monkeypatch.setattr(web_app.subprocess, "run", lambda command, check: opened.append(command))
    post(render_client, "/api/timing", {"lines": TIMED})
    assert post(render_client, "/api/render/reveal", {}).status_code == 400

    post(render_client, "/api/render", {})
    held.release.set()
    wait_for_render(render_client)
    (song.parent / "videos").mkdir(exist_ok=True)
    (song.parent / "videos" / "song.mov").write_bytes(b"video")

    assert post(render_client, "/api/render/reveal", {}).status_code == 200
    assert opened == [["open", "-R", str(song.parent / "videos" / "song.mov")]]


def test_render_routes_need_the_token(render_client):
    assert render_client.get("/api/render").status_code == 403
    assert render_client.get("/api/render/options").status_code == 403
    for path in ("/api/render", "/api/render/cancel", "/api/render/reveal"):
        assert render_client.post(path, json={}).status_code == 403


def test_an_unexpected_failure_is_reported(render_client, monkeypatch):
    def broken(prepared, progress=None, cancel=None, step=None):
        raise OSError("disk full")

    monkeypatch.setattr(web_app, "render", broken)
    post(render_client, "/api/timing", {"lines": TIMED})
    post(render_client, "/api/render", {})

    snapshot = wait_for_render(render_client)

    assert snapshot["state"] == "failed"
    assert snapshot["error"] == {"code": "OSError", "message": "disk full"}


# --- The preview video ---------------------------------------------------------------------------------------------


def preview_url(token=TOKEN):
    return f"/api/preview/video?token={token}"


@pytest.mark.skipif(shutil.which("ffmpeg") is None, reason="ffmpeg is not installed")
def test_the_preview_is_made_from_unsaved_lines(render_client, session, song):
    started = post(render_client, "/api/preview", {"lines": TIMED})
    snapshot = wait_for_render(render_client)
    response = render_client.get(preview_url())

    assert started.json()["kind"] == "preview"
    assert snapshot["state"] == "done", snapshot
    assert snapshot["output"] is None
    assert not (song.parent / "lyrics.lrc").exists() and not (song.parent / "videos").exists()
    assert response.status_code == 200 and response.headers["content-type"] == "video/mp4"
    video = session.preview_folder / web_app.PREVIEW_FILE
    streams = probe(video)
    assert "audio" not in streams
    assert (streams["video"]["width"], streams["video"]["height"]) == (480, 270)
    assert int(streams["video"]["nb_read_frames"]) == 3 * 15


@pytest.mark.skipif(shutil.which("ffmpeg") is None, reason="ffmpeg is not installed")
def test_the_preview_shows_the_captions_of_the_stills(render_client, session):
    post(render_client, "/api/preview", {"lines": TIMED})
    wait_for_render(render_client)
    frames = subprocess.run(
        ["ffmpeg", "-v", "error", "-i", str(session.preview_folder / web_app.PREVIEW_FILE), "-f", "rawvideo",
         "-pix_fmt", "rgb24", "-"],
        capture_output=True, check=True,
    ).stdout
    frames = np.frombuffer(frames, dtype=np.uint8).reshape(-1, 270, 480, 3).astype(int)

    for seconds in (0.2, 1.0, 2.0):
        still = np.asarray(Image.open(io.BytesIO(post(render_client, "/api/still", {"lines": TIMED, "time": seconds}).content)))
        frame = frames[round(seconds * 15)]
        assert np.abs(frame - still).mean() < 6, seconds
    # The captions differ between those times, so the comparison above would notice a wrong caption.
    assert np.abs(frames[3] - frames[30]).mean() > 1


def test_no_preview_before_one_is_made(render_client):
    assert render_client.get(preview_url()).status_code == 404


def test_the_preview_needs_the_token(render_client):
    assert render_client.get(preview_url("wrong")).status_code == 403
    assert render_client.post("/api/preview", json={"lines": TIMED}).status_code == 403


def test_invalid_lines_make_no_preview(render_client, session):
    response = post(render_client, "/api/preview", {"lines": [dict(TIMED[0], start=9.0)]})

    assert response.status_code == 400
    assert session.preview_folder is None


def test_one_preview_or_render_at_a_time_and_saving_during_a_preview(render_client, held):
    post(render_client, "/api/timing", {"lines": TIMED})
    assert post(render_client, "/api/preview", {"lines": TIMED}).json()["state"] == "running"

    render_refused = post(render_client, "/api/render", {})
    preview_refused = post(render_client, "/api/preview", {"lines": TIMED})
    saving = post(render_client, "/api/timing", {"lines": TIMED})

    assert (render_refused.status_code, render_refused.json()["code"]) == (409, "busy")
    assert "preview" in render_refused.json()["message"]
    assert preview_refused.status_code == 409
    assert saving.status_code == 200
    held.release.set()
    assert wait_for_render(render_client)["state"] == "done"
    held.release.clear()
    assert post(render_client, "/api/render", {}).json()["kind"] == "video"
    assert post(render_client, "/api/preview", {"lines": TIMED}).status_code == 409


def test_show_in_finder_is_not_for_the_preview(render_client, held, monkeypatch):
    monkeypatch.setattr(web_app.subprocess, "run", lambda command, check: None)
    post(render_client, "/api/preview", {"lines": TIMED})
    held.release.set()
    wait_for_render(render_client)

    assert post(render_client, "/api/render/reveal", {}).status_code == 400


def test_closing_the_session_removes_the_preview(render_client, session, held):
    post(render_client, "/api/preview", {"lines": TIMED})
    folder = session.preview_folder

    session.close()

    assert not session.render.running()
    assert not folder.exists() and session.preview_folder is None


def test_the_page_learns_the_preview_size(client):
    assert get(client, "/api/song").json()["preview"] == {"width": 480, "height": 270, "fps": 15.0}


# --- The Design mode -----------------------------------------------------------------------------------------------

BOLD_TITLE = {"name": "soft", "overrides": {"title": {"bold": True}}}


def test_the_page_learns_the_design_and_its_bases(client):
    design = get(client, "/api/song").json()["design"]

    assert (design["name"], design["overrides"]) == ("soft", {})
    assert set(design["bases"]) == {"classic", "panel", "soft"}
    assert design["bases"]["soft"]["caption"]["style"] == "gradient"
    assert design["bases"]["soft"]["title"]["color"] == [255, 255, 255]


def test_stills_follow_the_unsaved_design(client, song):
    saved = post(client, "/api/still", {"lines": TIMED, "time": 1.0}).content
    bold = post(client, "/api/still", {"lines": TIMED, "time": 1.0, "design": BOLD_TITLE}).content
    again = post(client, "/api/still", {"lines": TIMED, "time": 1.0}).content

    assert bold != saved
    assert again == saved
    assert "bold" not in song.read_text(encoding="utf-8")


def test_an_invalid_design_is_named(client):
    response = post(client, "/api/still", {"lines": TIMED, "time": 1.0, "design": {"name": "soft", "overrides": {"title": {"size": -5}}}})

    assert response.status_code == 400
    assert "design.title.size" in response.json()["message"]


def test_saving_the_design_writes_the_song_file(client, song):
    response = post(client, "/api/design", BOLD_TITLE)

    assert response.json() == {"song_file": "song.toml"}
    assert "[design.title]\nbold = true" in song.read_text(encoding="utf-8")
    assert (song.parent / "song.toml.bak").exists()
    assert get(client, "/api/song").json()["design"]["overrides"] == {"title": {"bold": True}}
    assert load_song(song).design.title.bold


def test_no_design_is_saved_while_a_video_renders(render_client, song, held):
    post(render_client, "/api/timing", {"lines": TIMED})
    post(render_client, "/api/render", {})

    response = post(render_client, "/api/design", BOLD_TITLE)

    assert (response.status_code, response.json()["code"]) == (409, "busy")
    assert "bold" not in song.read_text(encoding="utf-8")


def test_the_preview_uses_the_unsaved_design(render_client, monkeypatch):
    started = []
    monkeypatch.setattr(web_app, "render", lambda prepared, progress=None, cancel=None, step=None: started.append(prepared))

    post(render_client, "/api/preview", {"lines": TIMED, "design": BOLD_TITLE})
    wait_for_render(render_client)

    assert started[0].job.backdrop.design.title.bold


def test_the_fonts_of_this_mac_and_of_the_song(client, sans_font, monkeypatch):
    monkeypatch.setattr(web_app, "FONT_FOLDERS", ())

    fonts = get(client, "/api/fonts").json()

    assert {"path": str(sans_font), "face": 0, "name": "Hiragino Sans W3"} in fonts
    assert all(not font["name"].startswith(".") for font in fonts)


def test_stills_follow_an_unsaved_spectrum(client):
    taller = {"name": "soft", "overrides": {"spectrum": {"look": {"max_height": 0.9}}}}
    wrong = {"name": "soft", "overrides": {"spectrum": {"look": {"kind": "perspective"}}}}

    saved = post(client, "/api/still", {"lines": TIMED, "time": 1.0}).content
    tall = post(client, "/api/still", {"lines": TIMED, "time": 1.0, "design": taller}).content
    refused = post(client, "/api/still", {"lines": TIMED, "time": 1.0, "design": wrong})

    assert tall != saved
    assert refused.status_code == 400 and "look.kind" in refused.json()["message"]


TALL_SPECTRUM = {"name": "soft", "overrides": {"spectrum": {"preset": "bars", "look": {"max_height": 0.5}}}}


def test_the_page_learns_the_presets_and_the_song_files_spectrum(client):
    spectrum = get(client, "/api/song").json()["design"]["spectrum"]

    assert {"default", "bars", "unity-classic"} <= set(spectrum["presets"])
    assert spectrum["presets"]["default"]["look"]["max_height"] == 0.3
    assert spectrum["presets"]["unity-classic"]["look"]["kind"] == "perspective"
    assert (spectrum["song_preset"], spectrum["song_set"]) == (None, [])


def test_the_song_files_own_spectrum_is_reported(tmp_path, sans_font):
    song = make_song(tmp_path, sans_font)
    song.write_text(song.read_text(encoding="utf-8") + '[spectrum]\npreset = "glow"\nset = ["look.mirror=false"]\n', encoding="utf-8")

    spectrum = SyncSession(load_song(song)).design_state()["spectrum"]

    assert (spectrum["song_preset"], spectrum["song_set"]) == ("glow", ["look.mirror=false"])


def test_saving_the_spectrum_writes_preset_tables(client, song):
    post(client, "/api/design", TALL_SPECTRUM)

    text = song.read_text(encoding="utf-8")
    assert '[design.spectrum]\npreset = "bars"' in text and "[design.spectrum.look]\nmax_height = 0.5" in text
    assert load_song(song).design.spectrum.look == {"max_height": 0.5}


def test_the_preview_uses_the_unsaved_spectrum(render_client, monkeypatch):
    started = []
    monkeypatch.setattr(web_app, "render", lambda prepared, progress=None, cancel=None, step=None: started.append(prepared))

    post(render_client, "/api/preview", {"lines": TIMED, "design": TALL_SPECTRUM})
    wait_for_render(render_client)

    assert started[0].job.preset.look.max_height == 0.5


# --- Named designs -------------------------------------------------------------------------------------------------


def test_saving_the_page_design_as_a_named_design(client, song, user_designs):
    response = post(client, "/api/design/save-as", {"name": "夏の雨", "design": BOLD_TITLE})

    assert response.json()["name"] == "夏の雨"
    assert response.json()["base"]["title"]["bold"] is True
    assert (user_designs / "夏の雨.toml").exists()
    assert "夏の雨" not in song.read_text(encoding="utf-8"), "the song file changes only on Save"
    design = get(client, "/api/song").json()["design"]
    assert "夏の雨" in design["bases"] and design["builtins"] == ["classic", "panel", "soft"]


def test_a_named_design_is_replaced_only_when_asked(client, user_designs):
    post(client, "/api/design/save-as", {"name": "mine", "design": BOLD_TITLE})

    refused = post(client, "/api/design/save-as", {"name": "mine", "design": TALL_SPECTRUM})
    allowed = post(client, "/api/design/save-as", {"name": "mine", "design": TALL_SPECTRUM, "overwrite": True})

    assert (refused.status_code, refused.json()["code"]) == (409, "output_exists")
    assert allowed.status_code == 200 and allowed.json()["base"]["spectrum"]["look"] == {"max_height": 0.5}
    assert (user_designs / "mine.toml.bak").exists()


@pytest.mark.parametrize("name", ["soft", "a/b", ""])
def test_names_a_named_design_cannot_have(client, user_designs, name):
    response = post(client, "/api/design/save-as", {"name": name, "design": BOLD_TITLE})

    assert response.status_code == 400
    assert list(user_designs.iterdir()) == []


def test_the_designs_folder_opens_in_the_finder(client, user_designs, monkeypatch):
    opened = []
    monkeypatch.setattr(web_app.subprocess, "run", lambda command, check: opened.append(command))
    user_designs.rmdir()

    post(client, "/api/design/folder", {})

    assert opened == [["open", str(user_designs)]] and user_designs.is_dir()


# --- The start page, switching songs, quitting ----------------------------------------------------------------------


class Dialog:
    """Stands in for the Finder's dialog: answers with a path, or None as if cancelled."""

    def __init__(self, answer):
        self.answer = answer
        self.asked = []

    def __call__(self, kind, prompt):
        self.asked.append((kind, prompt))
        return self.answer


def app_client(songs=None, stop=None, dialog=None):
    stopped = []
    app = create_app(
        songs or Songs(), TOKEN, {HOST}, stop=stop or (lambda: stopped.append(True)), choose=dialog or Dialog(None)
    )
    client = TestClient(app)
    client.stopped = stopped
    return client


def other_song(tmp_path, sans_font, title):
    folder = tmp_path / title
    folder.mkdir()
    song = make_song(folder, sans_font)
    song.write_text(song.read_text(encoding="utf-8").replace('title = "Title"', f'title = "{title}"'), encoding="utf-8")
    return song


def test_without_a_song_the_start_page(tmp_path):
    client = app_client()

    missing = get(client, "/api/song")

    assert (missing.status_code, missing.json()["code"]) == (404, "no_song")
    assert get(client, "/api/songs").json() == {"current": None, "recent": []}


def test_opening_songs_one_after_the_other(tmp_path, sans_font):
    client = app_client()
    first, second = other_song(tmp_path, sans_font, "First"), other_song(tmp_path, sans_font, "Second")

    post(client, "/api/songs/open", {"path": str(first)})
    opened = post(client, "/api/songs/open", {"path": str(second)}).json()

    assert opened["current"]["title"] == "Second"
    assert [entry["title"] for entry in opened["recent"]] == ["Second", "First"]
    assert get(client, "/api/song").json()["title"] == "Second"


def test_a_song_that_does_not_load_keeps_the_open_one(tmp_path, sans_font):
    client = app_client()
    song = other_song(tmp_path, sans_font, "Good")
    post(client, "/api/songs/open", {"path": str(song)})

    response = post(client, "/api/songs/open", {"path": str(tmp_path / "nothing.toml")})

    assert response.status_code == 400 and "not found" in response.json()["message"]
    assert get(client, "/api/song").json()["title"] == "Good"


def test_no_other_song_while_a_video_renders(render_client, tmp_path, sans_font, held):
    post(render_client, "/api/timing", {"lines": TIMED})
    post(render_client, "/api/render", {})

    response = post(render_client, "/api/songs/open", {"path": str(other_song(tmp_path, sans_font, "Other"))})

    assert (response.status_code, response.json()["code"]) == (409, "busy")


def test_opening_another_song_closes_the_old_one(tmp_path, sans_font, monkeypatch):
    first = SyncSession(load_song(other_song(tmp_path, sans_font, "First")))
    closed = []
    monkeypatch.setattr(first, "close", lambda: closed.append(True))
    client = app_client(Songs(first))

    post(client, "/api/songs/open", {"path": str(other_song(tmp_path, sans_font, "Second"))})

    assert closed == [True]


def test_choosing_a_song_file_in_the_finder(tmp_path):
    chosen = tmp_path / "song.toml"
    dialog = Dialog(chosen)
    client = app_client(dialog=dialog)

    answer = post(client, "/api/choose", {"kind": "song", "prompt": "Choose a song"}).json()
    cancelled = post(app_client(dialog=Dialog(None)), "/api/choose", {"kind": "song", "prompt": "Choose"}).json()
    unknown = post(client, "/api/choose", {"kind": "anything", "prompt": "x"})

    assert answer == {"path": str(chosen)} and cancelled == {"path": None}
    assert dialog.asked == [("song", "Choose a song")]
    assert unknown.status_code == 422


def test_only_one_finder_dialog_at_a_time(tmp_path):
    opened, release = threading.Event(), threading.Event()

    def slow_dialog(kind, prompt):
        opened.set()
        release.wait(5)
        return tmp_path / "song.toml"

    client = app_client(dialog=slow_dialog)
    first = {}
    waiting = threading.Thread(target=lambda: first.update(post(client, "/api/choose", {"kind": "song"}).json()))
    waiting.start()
    assert opened.wait(5)
    second = post(client, "/api/choose", {"kind": "audio"})
    release.set()
    waiting.join(5)
    after = post(client, "/api/choose", {"kind": "song"})

    assert second.status_code == 409 and second.json()["code"] == "dialog_open"
    assert first == {"path": str(tmp_path / "song.toml")} and after.status_code == 200


def test_quitting(tmp_path):
    client = app_client()

    assert post(client, "/api/quit", {}).status_code == 200
    assert client.stopped == [True]


def test_quitting_while_a_video_renders_needs_force(render_client, session, held):
    stopped = []
    client = app_client(Songs(session), stop=lambda: stopped.append(True))
    post(client, "/api/timing", {"lines": TIMED})
    post(client, "/api/render", {})

    refused = post(client, "/api/quit", {})
    forced = post(client, "/api/quit", {"force": True})

    assert (refused.status_code, refused.json()["code"]) == (409, "busy")
    assert forced.status_code == 200 and stopped == [True]
    assert session.render.snapshot(session.song.path.parent)["state"] == "cancelled"


def test_the_start_page_routes_need_the_token():
    client = app_client()

    assert client.get("/api/songs").status_code == 403
    assert client.get("/api/ping").status_code == 403
    for path in ("/api/songs/open", "/api/choose", "/api/quit", "/api/songs/new", "/api/song/settings"):
        assert client.post(path, json={"path": "x"}).status_code == 403


def test_every_request_counts_as_the_page_being_open():
    songs = Songs()
    songs.last_request = 0.0
    client = app_client(songs)

    get(client, "/api/ping")

    assert songs.last_request > 0.0


# --- New songs, files not found, the Song mode ----------------------------------------------------------------------


def new_song_files(folder: Path) -> dict:
    folder.mkdir(parents=True, exist_ok=True)
    write_sine(folder / "tone.wav", seconds=3.0)
    Image.new("RGB", (640, 480), (30, 60, 90)).save(folder / "bg.png")
    (folder / "words.txt").write_text(LYRICS, encoding="utf-8")
    return {
        "audio": str(folder / "tone.wav"),
        "background_image": str(folder / "bg.png"),
        "lyrics": str(folder / "words.txt"),
    }


def test_a_new_song_from_files_in_any_folder(tmp_path, sans_font):
    client = app_client()
    files = new_song_files(tmp_path / "music")

    request = {**files, "title": "", "credits": ["by Me", " "], "design": "panel", "font": str(sans_font)}
    state = post(client, "/api/songs/new", request).json()

    assert state["current"]["title"] == "tone"
    assert (tmp_path / "music" / "tone.toml").exists()
    song = get(client, "/api/song").json()
    assert song["settings"]["credits"] == ["by Me"] and song["timing_file"] == "tone.lrc"
    assert get(client, "/api/designs").json()["last"] == "panel"
    assert get(client, "/api/designs").json()["last_font"] == str(sans_font)


def test_a_new_song_goes_to_the_chosen_folder_and_never_replaces_one(tmp_path, sans_font):
    client = app_client()
    files = new_song_files(tmp_path / "music")
    (tmp_path / "songs").mkdir()
    request = {**files, "folder": str(tmp_path / "songs"), "font": str(sans_font)}

    post(client, "/api/songs/new", request)
    again = post(client, "/api/songs/new", request)

    assert (tmp_path / "songs" / "tone.toml").exists()
    assert (again.status_code, again.json()["code"]) == (409, "output_exists")


def test_missing_files_are_chosen_again(tmp_path, sans_font):
    client = app_client()
    files = new_song_files(tmp_path / "music")
    post(client, "/api/songs/new", {**files, "font": str(sans_font)})
    (tmp_path / "music" / "bg.png").rename(tmp_path / "moved.png")

    refused = post(client, "/api/songs/open", {"path": str(tmp_path / "music" / "tone.toml")})
    repaired = post(
        client,
        "/api/songs/repair",
        {"path": refused.json()["path"], "settings": {"background_image": str(tmp_path / "moved.png")}},
    )

    assert (refused.status_code, refused.json()["code"]) == (409, "missing_files")
    assert refused.json()["missing"] == {"background_image": str(tmp_path / "music" / "bg.png")}
    assert repaired.status_code == 200
    assert get(client, "/api/song").json()["settings"]["background_image"] == str((tmp_path / "moved.png").resolve())


def test_changing_the_song_settings(client, song):
    state = post(client, "/api/song/settings", {"title": "Renamed", "credits": ["one"]}).json()

    assert state["current"]["title"] == "Renamed"
    assert 'title = "Renamed"' in song.read_text(encoding="utf-8")
    assert get(client, "/api/song").json()["settings"]["credits"] == ["one"]


def test_no_song_settings_while_a_video_renders(render_client, song, held):
    post(render_client, "/api/timing", {"lines": TIMED})
    post(render_client, "/api/render", {})

    response = post(render_client, "/api/song/settings", {"title": "Renamed"})

    assert (response.status_code, response.json()["code"]) == (409, "busy")
    assert "Renamed" not in song.read_text(encoding="utf-8")


def test_show_a_song_file_in_the_finder(client, song, monkeypatch):
    opened = []
    monkeypatch.setattr(web_app.subprocess, "run", lambda command, check: opened.append(command))

    post(client, "/api/song/reveal", {"key": "audio"})

    assert opened == [["open", "-R", str(song.parent / "tone.wav")]]
    assert post(client, "/api/song/reveal", {"key": "anything"}).status_code == 422


def test_fonts_without_a_song(monkeypatch):
    monkeypatch.setattr(web_app, "FONT_FOLDERS", ())

    assert get(app_client(), "/api/fonts").json() == []
