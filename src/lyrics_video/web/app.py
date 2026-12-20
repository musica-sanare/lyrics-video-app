"""The sync page's HTTP API and page. Every request must come to an expected host, and API requests must carry the
session token, so other web pages in the browser cannot drive the server (Phase 2 plan, "The page")."""

import dataclasses
import hmac
import io
import mimetypes
import shutil
import subprocess
import tempfile
import threading
import time
from collections.abc import Callable
from pathlib import Path
from typing import Any, Literal

from audio_spectrum import AudioSpectrumError, Cancelled, Preview, builtin_preset_names, user_preset_names
from fastapi import FastAPI, Request
from fastapi.responses import FileResponse, HTMLResponse, JSONResponse, Response
from fastapi.staticfiles import StaticFiles
from PIL import Image
from pydantic import BaseModel, Field

from lyrics_video.backdrop import LyricsBackdrop, timed_captions
from lyrics_video.app_files import add_recent, read_settings, recent_songs, remember
from lyrics_video.config import (
    Song,
    create_song,
    load_song,
    missing_files,
    preset_values,
    save_user_design,
    song_design,
    spectrum_preset,
    write_design,
    write_song_settings,
)
from lyrics_video.design import Design, builtin_design_names, user_design_folder, user_design_names
from lyrics_video.errors import ConfigError, LyricsVideoError, OutputExistsError
from lyrics_video.fonts import FONT_FOLDERS, font_faces
from lyrics_video.lyrics import read_lyrics
from lyrics_video.render import (
    Codec,
    PreparedRender,
    default_output,
    prepare_preview,
    prepare_render,
    preview_size,
    prores_bytes,
    render,
)
from lyrics_video.timing import Merged, TimedLine, check_inside, check_lines, merge, read_lrc, write_lrc
from lyrics_video.web import dialogs

TOKEN_HEADER = "x-token"
# Audio and video elements cannot send headers, so these routes also take the token as a query parameter.
AUDIO_ROUTE = "/api/audio"
PREVIEW_ROUTE = "/api/preview/video"
MEDIA_ROUTES = {AUDIO_ROUTE, PREVIEW_ROUTE}
PREVIEW_FILE = "preview.mp4"
STATIC = Path(__file__).parent / "static"
# How long stopping the server waits for a cancelled render to remove its temporary file.
SHUTDOWN_WAIT_SECONDS = 10.0


class LineData(BaseModel):
    rows: list[str]
    start: float | None = None
    end: float | None = None


class TimingRequest(BaseModel):
    lines: list[LineData]


class DesignRequest(BaseModel):
    """A design as the Design mode edits it: the base design's name and the song file's overrides."""

    name: str
    overrides: dict[str, Any] = {}


class SaveAsRequest(BaseModel):
    """Save the page's design as a user design `name`; replacing one needs `overwrite`."""

    name: str
    design: DesignRequest
    overwrite: bool = False


class PreviewRequest(TimingRequest):
    design: DesignRequest | None = None
    """The page's design, saved or not; the song file's when missing."""


class StillRequest(PreviewRequest):
    time: float = Field(ge=0.0)


class RenderBusyError(LyricsVideoError):
    """A render is running; the page answers 409."""

    code = "busy"


class RenderOutputExistsError(LyricsVideoError):
    """The video exists; the page asks before replacing it."""

    code = "output_exists"


class PreviewMissingError(LyricsVideoError):
    """No preview has been rendered yet; the page answers 404."""

    code = "no_preview"


class NoSongError(LyricsVideoError):
    """The page asked for the open song, but none is open (the start page)."""

    code = "no_song"


class DialogOpenError(LyricsVideoError):
    """A Finder dialog is already open; the page answers 409 instead of opening a second one."""

    code = "dialog_open"


class MissingFilesError(LyricsVideoError):
    """Files the song file names do not exist; the page lets the owner choose them again."""

    code = "missing_files"

    def __init__(self, path: Path, missing: dict[str, str]):
        super().__init__(f"{path.name}: {len(missing)} file(s) not found")
        self.path = path
        self.missing = missing


class NewSongRequest(BaseModel):
    audio: str = Field(min_length=1)
    background_image: str = Field(min_length=1)
    lyrics: str = Field(min_length=1)
    title: str = ""
    credits: list[str] = []
    design: str = "soft"
    font: str | None = None
    folder: str | None = None
    """Where the song file goes; next to the audio when missing."""


class SettingsRequest(BaseModel):
    """Song file settings to change; settings left out stay as they are. `font` None removes `fonts.default`."""

    title: str | None = None
    credits: list[str] | None = None
    audio: str | None = None
    background_image: str | None = None
    lyrics: str | None = None
    font: str | None = None


class RepairRequest(BaseModel):
    path: str = Field(min_length=1)
    settings: SettingsRequest


class ChooseRequest(BaseModel):
    kind: Literal["song", "audio", "image", "lyrics", "font", "folder"]
    prompt: str = Field(default="", max_length=dialogs.MAX_PROMPT)


class RevealRequest(BaseModel):
    key: Literal["audio", "background_image", "lyrics"]


class OpenRequest(BaseModel):
    path: str = Field(min_length=1)


class QuitRequest(BaseModel):
    force: bool = False
    """Cancel a running render to quit."""


class RenderRequest(BaseModel):
    overwrite: bool = False
    codec: Codec | None = None
    """The video format; None means the one chosen last (`remembered_codec`)."""


CODECS: tuple[Codec, ...] = ("h264", "prores")


def remembered_codec() -> Codec:
    """The video format chosen last on the page, standard (H.264) at first."""
    codec = read_settings().get("render_codec")
    return codec if codec in CODECS else "h264"


class RenderTask:
    """The one render the page can run at a time, in a background thread: the video, or the preview before it
    (`kind`). The page polls `snapshot`."""

    def __init__(self) -> None:
        self.lock = threading.Lock()
        self.cancel = threading.Event()
        self.thread: threading.Thread | None = None
        self.kind = "video"
        self.state = "idle"
        self.frame = 0
        self.frames = 0
        self.step = "frames"
        """"frames" while the frames render, "audio" while the song's audio is added and checked."""
        self.output: Path | None = None
        self.untimed = 0
        self.started = 0.0
        self.seconds: float | None = None
        self.error: dict | None = None

    def running(self) -> bool:
        return self.thread is not None and self.thread.is_alive()

    def running_video(self) -> bool:
        return self.running() and self.kind == "video"

    def start(self, prepared: PreparedRender, kind: str = "video") -> None:
        self.cancel.clear()
        with self.lock:
            self.kind, self.state, self.frame, self.frames, self.seconds, self.error = kind, "running", 0, 0, None, None
            self.step = "frames"
            self.output, self.untimed, self.started = prepared.output, len(prepared.untimed), time.monotonic()
        self.thread = threading.Thread(target=self._run, args=(prepared,), daemon=True)
        self.thread.start()

    def _run(self, prepared: PreparedRender) -> None:
        try:
            render(prepared, progress=self._progress, cancel=self.cancel.is_set, step=self._step)
        except Cancelled:
            state, error = "cancelled", None
        except Exception as failure:  # reported to the page, which otherwise would wait for this render forever
            state, error = "failed", {"code": type(failure).__name__, "message": str(failure)}
        else:
            state, error = "done", None
        with self.lock:
            self.state, self.error, self.seconds = state, error, time.monotonic() - self.started

    def _progress(self, done: int, total: int) -> None:
        with self.lock:
            self.frame, self.frames = done, total

    def _step(self, step: str) -> None:
        with self.lock:
            self.step = step

    def snapshot(self, folder: Path) -> dict:
        with self.lock:
            output = self.output
            name = None
            if output is not None and self.kind == "video":
                name = str(output.relative_to(folder)) if output.is_relative_to(folder) else str(output)
            elapsed = self.seconds if self.seconds is not None else time.monotonic() - self.started
            return {
                "kind": self.kind, "state": self.state, "step": self.step, "frame": self.frame, "frames": self.frames,
                "output": name,
                "untimed": self.untimed, "elapsed": elapsed if self.state != "idle" else 0.0, "error": self.error,
            }

    def stop(self) -> None:
        """Cancel a running render and wait for it, so no temporary file is left when the server stops."""
        self.cancel.set()
        if self.thread is not None:
            self.thread.join(SHUTDOWN_WAIT_SECONDS)


class SyncSession:
    """One song: its audio decoded once, and one backdrop whose captions change between stills."""

    def __init__(self, song: Song):
        if song.audio is None:
            raise ConfigError(f"{song.path}: audio is not set (the song file for the spectrum)")
        self.song = song
        self.timing_path = song.timing or song.lyrics.with_suffix(".lrc")
        self.lock = threading.Lock()
        try:
            self.preview = Preview(song.audio, song.video.fps)
            self.preset = spectrum_preset(song)
        except AudioSpectrumError as error:
            raise ConfigError(str(error)) from None
        self.duration = self.preview.duration
        self.fonts: list[dict] | None = None
        self.backdrop = LyricsBackdrop.for_song(song, [], self.duration)
        self.backdrop.prepare(song.video.width, song.video.height)
        self.render = RenderTask()
        # Held while a render is checked and started, so two requests cannot start two renders.
        self.starting = threading.Lock()
        # The preview video lives in a temporary folder of the session, made on first use and removed by `close`.
        self.preview_folder: Path | None = None

    def load(self) -> dict:
        """The lines to time: the timing file merged with the lyrics file, or the lyrics file alone at first."""
        separator = self.song.separator
        if self.timing_path.exists():
            timed = read_lrc(self.timing_path, separator)
            merged = merge(timed, read_lyrics(self.song.lyrics, separator)) if self.song.lyrics.exists() else Merged(
                timed, []
            )
        else:
            merged = Merged([TimedLine(c.rows) for c in read_lyrics(self.song.lyrics, separator)], [])
        style = self.song.design.caption
        width, height, fps = preview_size(self.song)
        return {
            "title": self.song.title or self.song.path.parent.name,
            "song_file": self.song.path.name,
            "timing_file": self.timing_path.name,
            "timing_exists": self.timing_path.exists(),
            "timing_configured": self.song.timing is not None,
            "lyrics_file": self.song.lyrics.name,
            "duration": self.duration,
            "separator": separator,
            "lead": style.lead_seconds,
            "fade": style.fade_seconds,
            "transition": style.transition,
            "settings": self.settings(),
            "preview": {"width": width, "height": height, "fps": fps},
            "design": self.design_state(),
            "lines": [dataclasses.asdict(line) for line in merged.lines],
            "changes": [dataclasses.asdict(change) for change in merged.changes],
        }

    def design_state(self) -> dict:
        """The song file's design, and the values of each design the page can start from (to show what changed)."""
        names = [*builtin_design_names(), *user_design_names()]
        if self.song.design_name not in names:
            names.append(self.song.design_name)
        bases = {name: self._design(DesignRequest(name=name)).model_dump(mode="json") for name in names}
        return {
            "name": self.song.design_name,
            "overrides": self.song.design_overrides,
            "bases": bases,
            "builtins": builtin_design_names(),
            "spectrum": self.spectrum_state(bases),
        }

    def spectrum_state(self, bases: dict[str, dict]) -> dict:
        """The presets the page can start the spectrum from, with their values, and what the song file's own
        `[spectrum]` sets: it wins over the design, so the page says so."""
        names = [*builtin_preset_names(), *user_preset_names()]
        chosen = [base["spectrum"]["preset"] for base in bases.values()]
        chosen += [self.song.design_overrides.get("spectrum", {}).get("preset"), self.song.spectrum_preset]
        names += [name for name in dict.fromkeys(chosen) if name and name not in names]
        return {
            "presets": {name: preset_values(name, self.song) for name in names},
            "song_preset": self.song.spectrum_preset,
            "song_set": list(self.song.spectrum_set),
        }

    def _design(self, request: DesignRequest | None) -> Design:
        if request is None:
            return self.song.design
        return song_design(self.song.path, request.name, request.overrides)

    def _preset_for(self, design: Design):
        if design.spectrum == self.song.design.spectrum:
            return self.preset
        return spectrum_preset(self.song, design)

    def font_list(self) -> list[dict]:
        """The faces of the font files on this Mac and next to the song file's fonts; listed once per session."""
        if self.fonts is None:
            design = self.song.design
            named = [self.song.default_font, design.title.font, design.caption.font, design.credits.font]
            self.fonts = font_list([font.parent for font in named if font is not None])
        return self.fonts

    def settings(self) -> dict:
        """The song file's title, credits, files and font, for the Song mode."""
        song = self.song
        files = {key: str(getattr(song, key)) if getattr(song, key) else None for key in ("audio", "background_image")}
        return {
            "title": song.title,
            "credits": list(song.credits),
            **files,
            "lyrics": str(song.lyrics),
            "font": str(song.default_font) if song.default_font else None,
        }

    def save_design(self, request: DesignRequest) -> dict:
        """Write the design into the song file's `[design]` (keeping a `.bak`); the session then uses the saved file."""
        if self.render.running_video():
            raise RenderBusyError("a video is being rendered; save after it is done or cancelled")
        self._design(request)
        song = write_design(self.song.path, request.name, request.overrides)
        with self.lock:
            self.song = song
            self.preset = self._preset_for(song.design)
            self.backdrop.set_design(song.design)
        return {"song_file": song.path.name}

    def save_as(self, request: SaveAsRequest) -> dict:
        """Save the page's design, saved in the song file or not, as a user design; returns its values as a base."""
        design = self._design(request.design)
        self._preset_for(design)
        save_user_design(self.song, design, request.name, request.overwrite)
        return {"name": request.name, "base": self._design(DesignRequest(name=request.name)).model_dump(mode="json")}

    def lines(self, request: TimingRequest) -> list[TimedLine]:
        lines = [TimedLine(tuple(line.rows), line.start, line.end) for line in request.lines]
        check_lines(lines, self.song.separator)
        check_inside(lines, self.duration, "timing")
        return lines

    def save(self, request: TimingRequest) -> dict:
        if self.render.running_video():
            raise RenderBusyError("a video is being rendered; save after it is done or cancelled")
        lines = self.lines(request)
        write_lrc(self.timing_path, lines, self.song.separator, backup=True)
        return {"timing_file": self.timing_path.name}

    def start_render(self, overwrite: bool, codec: Codec | None = None) -> None:
        """Render the saved timing file, never the page's unsaved edits, to the `render` command's default file for
        `codec` (the one chosen last if None), and remember the choice."""
        codec = codec or remembered_codec()
        if not self.starting.acquire(blocking=False):
            raise RenderBusyError("a video is already being rendered")
        try:
            self._refuse_while_running()
            song = dataclasses.replace(self.song, timing=self.timing_path)
            if not self.timing_path.exists():
                raise ConfigError(f"{self.timing_path.name} does not exist yet; save the timing first")
            output = default_output(song, codec=codec)
            if output.exists() and not overwrite:
                raise RenderOutputExistsError(f"{output.relative_to(self.song.path.parent)} exists")
            remember(render_codec=codec)
            self.render.start(prepare_render(song, output=output, overwrite=overwrite, codec=codec))
        finally:
            self.starting.release()

    def render_options(self) -> dict:
        """The formats the render dialog offers: each one's file and, for ProRes, an estimated size."""
        folder = self.song.path.parent
        return {
            "codec": remembered_codec(),
            "formats": [
                {
                    "codec": codec,
                    "output": str(default_output(self.song, codec=codec).relative_to(folder)),
                    "bytes": prores_bytes(self.song, self.preview.duration) if codec == "prores" else None,
                }
                for codec in CODECS
            ],
        }

    def start_preview(self, request: PreviewRequest) -> None:
        """Render the preview from the page's current lines and design, saved or not, into a temporary folder."""
        lines = self.lines(request)
        song = dataclasses.replace(self.song, design=self._design(request.design))
        if not self.starting.acquire(blocking=False):
            raise RenderBusyError("a video is already being rendered")
        try:
            self._refuse_while_running()
            if self.preview_folder is None:
                self.preview_folder = Path(tempfile.mkdtemp(prefix="lyrics-video-preview-"))
            output = self.preview_folder / PREVIEW_FILE
            self.render.start(prepare_preview(song, lines, self.duration, output), kind="preview")
        finally:
            self.starting.release()

    def _refuse_while_running(self) -> None:
        if self.render.running():
            kind = "a preview" if self.render.kind == "preview" else "a video"
            raise RenderBusyError(f"{kind} is already being rendered")

    def preview_video(self) -> Path:
        """The last finished preview; a preview being rendered replaces it only when it is done."""
        if self.preview_folder is None or not (self.preview_folder / PREVIEW_FILE).exists():
            raise PreviewMissingError("there is no preview video yet")
        return self.preview_folder / PREVIEW_FILE

    def close(self) -> None:
        """Stop a running render and remove the preview, when the server stops."""
        self.render.stop()
        if self.preview_folder is not None:
            shutil.rmtree(self.preview_folder, ignore_errors=True)
            self.preview_folder = None

    def reveal(self) -> None:
        """Select the finished video in the Finder; only the file this session rendered."""
        output = self.render.output
        if self.render.kind != "video" or self.render.state != "done" or output is None or not output.exists():
            raise ConfigError("there is no finished video to show")
        subprocess.run(["open", "-R", str(output)], check=False)

    def still(self, request: StillRequest) -> bytes:
        lines = self.lines(request)
        design = self._design(request.design)
        video = self.song.video
        with self.lock:
            self.backdrop.set_design(design)
            self.backdrop.set_captions(timed_captions(lines, self.duration))
            preset = self._preset_for(design)
            try:
                [frame] = self.preview.frames(preset, [request.time], video.width, video.height, backdrop=self.backdrop)
            except AudioSpectrumError as error:
                raise ConfigError(str(error)) from None
        buffer = io.BytesIO()
        Image.fromarray(frame).save(buffer, format="PNG", compress_level=1)
        return buffer.getvalue()


def font_list(extra_folders: list[Path]) -> list[dict]:
    """The faces of the font files in macOS's font folders and in `extra_folders`, with paths as `~/...`."""
    home = Path.home()
    return [
        {
            "path": f"~/{face.path.relative_to(home)}" if face.path.is_relative_to(home) else str(face.path),
            "face": face.face,
            "name": f"{face.family} {face.style}".strip(),
        }
        for face in font_faces([*FONT_FOLDERS, *dict.fromkeys(extra_folders)])
    ]


class Songs:
    """The song open on the page, if any: one at a time, replaced when the page opens another.

    `last_request` is when the page last asked for anything; the app stops itself after a while without requests.
    """

    def __init__(self, session: SyncSession | None = None):
        self.session = session
        self.lock = threading.Lock()
        self.last_request = time.monotonic()
        self.fonts: list[dict] | None = None
        if session is not None:
            add_recent(session.song.path, session.song.title)

    def current(self) -> SyncSession:
        if self.session is None:
            raise NoSongError("no song is open")
        return self.session

    def open(self, path: Path) -> None:
        """Open another song file. Refused while a video or preview renders; the old session is closed."""
        with self.lock:
            if self.session is not None and self.session.render.running():
                raise RenderBusyError("a video is being rendered; open another song after it is done or cancelled")
            song = load_song(path)
            missing = missing_files(song)
            if missing:
                raise MissingFilesError(song.path, missing)
            session = SyncSession(song)
            session.load()
            old, self.session = self.session, session
            if old is not None:
                old.close()
            add_recent(session.song.path, session.song.title)

    def font_list(self) -> list[dict]:
        """The open song's font list, or macOS's fonts when no song is open (for a new song)."""
        if self.session is not None:
            return self.session.font_list()
        if self.fonts is None:
            self.fonts = font_list([])
        return self.fonts

    def create(self, request: "NewSongRequest") -> None:
        """Write a new song file next to the audio (or in the chosen folder), then open it."""
        audio = Path(request.audio).expanduser()
        folder = Path(request.folder).expanduser() if request.folder else audio.parent
        font = Path(request.font).expanduser() if request.font else None
        create_song(
            folder / f"{audio.stem}.toml",
            audio,
            Path(request.background_image).expanduser(),
            Path(request.lyrics).expanduser(),
            request.title.strip() or audio.stem,
            [line.strip() for line in request.credits if line.strip()],
            request.design,
            font,
        )
        remember(last_design=request.design, last_font=request.font)
        self.open(folder / f"{audio.stem}.toml")

    def change(self, path: Path, values: dict) -> None:
        """Write new settings into a song file, then open it (again): a new audio file needs decoding anyway."""
        if self.rendering():
            raise RenderBusyError("a video is being rendered; change the song after it is done or cancelled")
        write_song_settings(path, values)
        self.open(path)

    def state(self) -> dict:
        """The open song and the recent songs, for the start page."""
        current = None
        if self.session is not None:
            song = self.session.song
            current = {"path": str(song.path.resolve()), "title": song.title or song.path.parent.name}
        return {"current": current, "recent": recent_songs()}

    def rendering(self) -> bool:
        return self.session is not None and self.session.render.running()

    def quit(self, force: bool) -> None:
        """Get ready to stop: refused while a render runs unless `force`, which cancels it."""
        if self.rendering() and not force:
            raise RenderBusyError("a video is being rendered; cancel it to quit")
        self.close()

    def close(self) -> None:
        if self.session is not None:
            self.session.close()


def create_app(
    songs: "Songs | SyncSession",
    token: str,
    allowed_hosts: set[str],
    stop: Callable[[], None] = lambda: None,
    choose: Callable[[str, str], Path | None] = dialogs.choose,
) -> FastAPI:
    """The page and its API. `songs` holds the open song (a session alone opens that song); `stop` stops the server
    (for Quit); `choose` shows the Finder's dialogs by kind (replaced in tests)."""
    if isinstance(songs, SyncSession):
        songs = Songs(songs)
    app = FastAPI(docs_url=None, redoc_url=None, openapi_url=None)
    expected = token.encode()
    dialog_lock = threading.Lock()

    @app.middleware("http")
    async def guard(request: Request, call_next):
        # A foreign Host header means DNS rebinding; a missing token means another page in the browser.
        if request.headers.get("host") not in allowed_hosts:
            return _error(403, "forbidden", "unexpected host")
        if request.url.path.startswith("/api/"):
            supplied = request.headers.get(TOKEN_HEADER, "")
            if request.url.path in MEDIA_ROUTES and not supplied:
                supplied = request.query_params.get("token", "")
            if not hmac.compare_digest(supplied.encode(), expected):
                return _error(403, "forbidden", "missing or wrong session token")
            songs.last_request = time.monotonic()
        return await call_next(request)

    @app.exception_handler(LyricsVideoError)
    async def app_error(request: Request, error: LyricsVideoError):
        if isinstance(error, MissingFilesError):
            body = {"code": error.code, "message": str(error), "path": str(error.path), "missing": error.missing}
            return JSONResponse(body, status_code=409)
        if isinstance(error, (RenderBusyError, RenderOutputExistsError, DialogOpenError)):
            return _error(409, error.code, str(error))
        if isinstance(error, OutputExistsError):
            return _error(409, "output_exists", str(error))
        if isinstance(error, (PreviewMissingError, NoSongError)):
            return _error(404, error.code, str(error))
        return _error(400, type(error).__name__, str(error))

    @app.get("/", response_class=HTMLResponse)
    def page() -> str:
        return (STATIC / "index.html").read_text(encoding="utf-8")

    app.mount("/static", StaticFiles(directory=STATIC), name="static")

    @app.get("/api/ping")
    def ping() -> dict:
        return {}

    @app.get("/api/songs")
    def song_list() -> dict:
        return songs.state()

    @app.post("/api/songs/open")
    def open_song(request: OpenRequest) -> dict:
        songs.open(Path(request.path).expanduser())
        return songs.state()

    @app.post("/api/choose")
    def choose_path(request: ChooseRequest) -> dict:
        # The dialog takes a moment to appear; a second click in the meantime must not open another one.
        if not dialog_lock.acquire(blocking=False):
            raise DialogOpenError("a Finder dialog is already open")
        try:
            chosen = choose(request.kind, request.prompt)
        finally:
            dialog_lock.release()
        return {"path": str(chosen) if chosen else None}

    @app.get("/api/designs")
    def design_names() -> dict:
        names = [*builtin_design_names(), *user_design_names()]
        settings = read_settings()
        last = settings.get("last_design")
        return {"names": names, "last": last if last in names else "soft", "last_font": settings.get("last_font")}

    @app.post("/api/songs/new")
    def new_song(request: NewSongRequest) -> dict:
        songs.create(request)
        return songs.state()

    @app.post("/api/songs/repair")
    def repair_song(request: RepairRequest) -> dict:
        songs.change(Path(request.path).expanduser(), request.settings.model_dump(exclude_unset=True))
        return songs.state()

    @app.post("/api/song/settings")
    def change_song(request: SettingsRequest) -> dict:
        songs.change(songs.current().song.path, request.model_dump(exclude_unset=True))
        return songs.state()

    @app.post("/api/song/reveal")
    def reveal_file(request: RevealRequest) -> dict:
        path = getattr(songs.current().song, request.key)
        if path is None or not path.exists():
            raise ConfigError(f"the {request.key} file does not exist")
        subprocess.run(["open", "-R", str(path)], check=False)
        return {}

    @app.post("/api/quit")
    def quit_app(request: QuitRequest) -> dict:
        songs.quit(request.force)
        stop()
        return {}

    @app.get("/api/song")
    def song() -> dict:
        return songs.current().load()

    @app.get(AUDIO_ROUTE)
    def audio() -> FileResponse:
        media_type = mimetypes.guess_type(songs.current().song.audio.name)[0] or "application/octet-stream"
        return FileResponse(songs.current().song.audio, media_type=media_type)

    @app.post("/api/timing")
    def save(request: TimingRequest) -> dict:
        return songs.current().save(request)

    @app.post("/api/still")
    def still(request: StillRequest) -> Response:
        return Response(songs.current().still(request), media_type="image/png")

    @app.get("/api/render")
    def render_state() -> dict:
        return songs.current().render.snapshot(songs.current().song.path.parent)

    @app.post("/api/render")
    def start_render(request: RenderRequest) -> dict:
        songs.current().start_render(request.overwrite, request.codec)
        return songs.current().render.snapshot(songs.current().song.path.parent)

    @app.get("/api/render/options")
    def render_options() -> dict:
        return songs.current().render_options()

    @app.post("/api/render/cancel")
    def cancel_render() -> dict:
        songs.current().render.cancel.set()
        return songs.current().render.snapshot(songs.current().song.path.parent)

    @app.post("/api/preview")
    def start_preview(request: PreviewRequest) -> dict:
        songs.current().start_preview(request)
        return songs.current().render.snapshot(songs.current().song.path.parent)

    @app.post("/api/design")
    def save_design(request: DesignRequest) -> dict:
        return songs.current().save_design(request)

    @app.post("/api/design/save-as")
    def save_as(request: SaveAsRequest) -> dict:
        return songs.current().save_as(request)

    @app.post("/api/design/folder")
    def show_design_folder() -> dict:
        folder = user_design_folder()
        folder.mkdir(parents=True, exist_ok=True)
        subprocess.run(["open", str(folder)], check=False)
        return {}

    @app.get("/api/fonts")
    def fonts() -> list[dict]:
        return songs.font_list()

    @app.get(PREVIEW_ROUTE)
    def preview_video() -> FileResponse:
        path = songs.current().preview_video()
        return FileResponse(path, media_type="video/mp4", headers={"Cache-Control": "no-store"})

    @app.post("/api/render/reveal")
    def reveal() -> dict:
        songs.current().reveal()
        return {}

    return app


def _error(status: int, code: str, message: str) -> JSONResponse:
    return JSONResponse({"code": code, "message": message}, status_code=status)
