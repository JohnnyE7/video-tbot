import asyncio
import json
import logging
import os
import sys
import time
from collections import OrderedDict
from dataclasses import dataclass
from pathlib import Path
from urllib.parse import urlsplit

from bot.config import Config

logger = logging.getLogger(__name__)

PROBE_TIMEOUT = 120
DOWNLOAD_TIMEOUT = 60 * 60
UPDATE_TIMEOUT = 5 * 60
PROBE_CACHE_TTL = 24 * 60 * 60
PROBE_CACHE_SIZE = 200
THUMBNAIL_TIMEOUT = 60
# Telegram ignores a thumbnail larger than 320 px on either side.
THUMBNAIL_SIDE = 320
COVER_STEM = "cover"

# 0 means "no explicit resolution": the site did not report any.
BEST_AVAILABLE = 0


class YtDlpError(Exception):
    """A failure whose message is safe and useful to show to the user."""


@dataclass(frozen=True)
class Quality:
    height: int
    size: int | None


@dataclass(frozen=True)
class VideoInfo:
    title: str
    description: str
    duration: int | None
    qualities: tuple[Quality, ...]
    audio_size: int | None = None
    # Identifies the video itself: its links differ, for example by YouTube's share parameter.
    video_key: str | None = None
    has_music: bool = False


@dataclass(frozen=True)
class DownloadedVideo:
    path: Path
    width: int | None
    height: int | None
    duration: int | None
    thumbnail: Path | None = None


@dataclass(frozen=True)
class DownloadedAudio:
    path: Path
    title: str | None
    performer: str | None
    duration: int | None
    thumbnail: Path | None = None


def _short_side(fmt: dict) -> int | None:
    """Vertical videos are named by width: 1080x1920 is 1080p, as in yt-dlp's own sorting."""
    width, height = fmt.get("width"), fmt.get("height")
    return min(width, height) if width and height else height


def _estimate_size(fmt: dict, duration: float | None) -> int | None:
    size = fmt.get("filesize") or fmt.get("filesize_approx")
    if size:
        return int(size)
    if fmt.get("tbr") and duration:
        return int(fmt["tbr"] * 125 * duration)  # tbr is in kbit/s
    return None


def _bitrate(fmt: dict) -> float:
    return fmt.get("tbr") or 0


def _is_h264(fmt: dict) -> bool:
    return (fmt.get("vcodec") or "").startswith(("avc", "h264"))


def _is_tiktok_url(url: str) -> bool:
    host = urlsplit(url).hostname or ""
    return host == "tiktok.com" or host.endswith(".tiktok.com")


def _usable_formats(info: dict) -> list[dict]:
    formats = [fmt for fmt in info.get("formats") or [] if not fmt.get("has_drm")]
    if info.get("extractor_key") == "TikTok" and any(f.get("vcodec") != "none" for f in formats):
        # music.playUrl can contain only the backing track. Use the published video's mix.
        return [f for f in formats if f.get("vcodec") != "none" and f.get("acodec") != "none"]
    return formats


def _best_audio(formats: list[dict]) -> dict | None:
    audio_only = [
        fmt for fmt in formats if fmt.get("vcodec") == "none" and fmt.get("acodec") != "none"
    ]
    # Mirrors the "acodec:aac" preference of the download selector.
    return max(
        audio_only,
        key=lambda fmt: ((fmt.get("acodec") or "").startswith("mp4a"), _bitrate(fmt)),
        default=None,
    )


def parse_audio_size(info: dict) -> int | None:
    """Sites like TikTok have no separate audio stream, so its size stays unknown."""
    best_audio = _best_audio(_usable_formats(info))
    return _estimate_size(best_audio, info.get("duration")) if best_audio else None


def parse_qualities(info: dict) -> tuple[Quality, ...]:
    """Lists the available resolutions, best first, with sizes where they can be estimated."""
    duration = info.get("duration")
    formats = _usable_formats(info)
    best_audio = _best_audio(formats)

    # Mirrors the "vcodec:h264" preference, so the estimate matches what gets downloaded.
    best_by_height: dict[int, dict] = {}
    for fmt in formats:
        height = _short_side(fmt)
        if fmt.get("vcodec") == "none" or not height:
            continue
        current = best_by_height.get(height)
        if current is None or (_is_h264(fmt), _bitrate(fmt)) > (_is_h264(current), _bitrate(current)):
            best_by_height[height] = fmt

    qualities = []
    for height in sorted(best_by_height, reverse=True):
        fmt = best_by_height[height]
        size = _estimate_size(fmt, duration)
        if size is not None and fmt.get("acodec") == "none" and best_audio:
            audio_size = _estimate_size(best_audio, duration)
            size = size + audio_size if audio_size else size
        qualities.append(Quality(height, size))
    return tuple(qualities)


def parse_info(info: dict) -> VideoInfo:
    # An Instagram carousel comes as a playlist; the bot works with its first video.
    if info.get("_type") == "playlist":
        entries = [entry for entry in info.get("entries") or [] if entry]
        if not entries:
            raise YtDlpError("По этой ссылке нет видео.")
        info = entries[0]

    if info.get("live_status") in ("is_live", "is_upcoming"):
        raise YtDlpError("Прямые эфиры скачать нельзя: дождитесь, когда появится запись.")

    video_key = f"{info.get('extractor_key')}:{info['id']}" if info.get("id") else None
    if info.get("extractor_key") == "TikTok" and video_key:
        # Previously cached files may contain only the backing music.
        video_key += ":embedded-audio"
    duration = info.get("duration")
    return VideoInfo(
        title=(info.get("title") or "").strip(),
        description=(info.get("description") or "").strip(),
        duration=int(duration) if duration else None,
        qualities=parse_qualities(info),
        audio_size=parse_audio_size(info),
        video_key=video_key,
        has_music=info.get("extractor_key") == "TikTok" and any(
            fmt.get("format_id") == "audio" and fmt.get("vcodec") == "none"
            and fmt.get("acodec") != "none" and not fmt.get("has_drm")
            for fmt in info.get("formats") or []
        ),
    )


def friendly_error(stderr: str) -> str:
    errors = [line for line in stderr.splitlines() if line.startswith("ERROR:")]
    details = errors[-1].removeprefix("ERROR:").strip() if errors else ""
    lowered = details.lower()

    if "no suitable extractor" in lowered:
        return "Нужна ссылка на конкретное видео, а не на плейлист или профиль."
    if "unable to obtain file audio codec" in lowered:
        return "В этом видео нет звука."
    if any(word in lowered for word in ("private", "login", "log in", "sign in", "cookies")):
        return "Видео недоступно без входа: оно закрытое или площадка требует cookies."
    if any(word in lowered for word in ("no video", "no formats", "requested format")):
        return "В этой публикации не нашлось видео: возможно, там только фото."
    if any(word in lowered for word in ("unavailable", "removed", "deleted", "not available")):
        return "Видео удалено или недоступно."
    return f"Не получилось обработать ссылку.\n{details[:300]}".strip()


def _child_env() -> dict[str, str]:
    # Without this, Windows consoles decode output in the legacy code page.
    return {**os.environ, "PYTHONUTF8": "1", "PYTHONIOENCODING": "utf-8"}


class YtDlp:
    def __init__(self, config: Config) -> None:
        self._config = config
        self._probes: OrderedDict[str, tuple[float, VideoInfo]] = OrderedDict()

    def _base_args(self) -> list[str]:
        args = [
            sys.executable, "-m", "yt_dlp",
            "--ignore-config",
            "--no-playlist",
            "--playlist-items", "1",
            "--no-warnings",
            "--no-progress",
            # Rejects anything outside these sites, including yt-dlp's generic extractor.
            "--use-extractors", "youtube,tiktok,vm.tiktok,instagram",
        ]
        if self._config.cookies_file:
            args += ["--cookies", self._config.cookies_file]
        if self._config.proxy:
            args += ["--proxy", self._config.proxy]
        return args

    async def _run(self, args: list[str], timeout: int) -> str:
        process = await asyncio.create_subprocess_exec(
            *args,
            stdin=asyncio.subprocess.DEVNULL,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
            env=_child_env(),
        )
        try:
            stdout, stderr = await asyncio.wait_for(process.communicate(), timeout)
        except TimeoutError:
            process.kill()
            await process.wait()
            raise YtDlpError("Площадка отвечает слишком долго, попробуйте ещё раз.") from None

        error_text = stderr.decode("utf-8", "replace")
        if process.returncode != 0:
            logger.warning("yt-dlp failed: %s", error_text)
            raise YtDlpError(friendly_error(error_text))
        return stdout.decode("utf-8", "replace")

    async def probe(self, url: str) -> VideoInfo:
        cached = self._probes.get(url)
        if cached and time.monotonic() - cached[0] < PROBE_CACHE_TTL:
            return cached[1]

        output = await self._run(
            [*self._base_args(), "--dump-single-json", "--", url], PROBE_TIMEOUT
        )
        info = parse_info(json.loads(output))
        self._probes[url] = (time.monotonic(), info)
        self._probes.move_to_end(url)
        while len(self._probes) > PROBE_CACHE_SIZE:
            self._probes.popitem(last=False)
        return info

    async def download(self, url: str, height: int, directory: Path) -> DownloadedVideo:
        # H.264 + AAC in MP4 is what plays inline on every Telegram client.
        sort = "vcodec:h264,acodec:aac,ext:mp4:m4a"
        if height != BEST_AVAILABLE:
            sort = f"res:{height},{sort}"

        path = directory / "video.mp4"
        metadata = await self._fetch(
            url,
            path,
            [
                "--format", "b[vcodec!=none][acodec!=none]" if _is_tiktok_url(url) else "bv*+ba/b",
                "--format-sort", sort,
                "--merge-output-format", "mp4",
                "--remux-video", "mp4",
                # Moves the index to the start of the file so playback starts immediately.
                "--postprocessor-args", "Merger+ffmpeg:-movflags +faststart",
                "--postprocessor-args", "VideoRemuxer+ffmpeg:-movflags +faststart",
            ],
        )
        return DownloadedVideo(
            path=path,
            width=metadata.get("width"),
            height=metadata.get("height"),
            duration=_whole_seconds(metadata),
            thumbnail=await make_thumbnail(path.parent, fallback=path),
        )

    async def download_audio(
        self, url: str, directory: Path, *, music_only: bool = False
    ) -> DownloadedAudio:
        selector = "b[acodec!=none]" if _is_tiktok_url(url) else "ba/b"
        if music_only:
            if not _is_tiktok_url(url):
                raise YtDlpError("Музыкальная дорожка доступна только для TikTok.")
            selector = "audio[vcodec=none]"
        path = directory / "audio.m4a"
        metadata = await self._fetch(
            url,
            path,
            [
                "--format", selector,
                "--format-sort", "acodec:aac",
                # Telegram's audio player takes MP3 and M4A; AAC sources are copied as is.
                "--extract-audio",
                "--audio-format", "m4a",
                "--audio-quality", "0",
            ],
        )
        return DownloadedAudio(
            path=path,
            title=(metadata.get("track") or "Музыка TikTok") if music_only else metadata.get("title"),
            performer=metadata.get("artist") if music_only else metadata.get("uploader"),
            duration=None if music_only else _whole_seconds(metadata),
            thumbnail=await make_thumbnail(path.parent),
        )

    async def _fetch(self, url: str, path: Path, format_args: list[str]) -> dict:
        limit = self._config.upload_limit
        output = await self._run(
            [
                *self._base_args(),
                *format_args,
                "--max-filesize", str(limit),
                "--paths", str(path.parent),
                "--output", f"{path.stem}.%(ext)s",
                # The site's own cover, as in its feed. A missing one is only a warning.
                "--write-thumbnail",
                "--output", f"thumbnail:{COVER_STEM}.%(ext)s",
                "--print", "after_move:%(.{width,height,duration,title,uploader,track,artist})j",
                "--",
                url,
            ],
            DOWNLOAD_TIMEOUT,
        )

        if not path.exists():
            # yt-dlp exits cleanly when --max-filesize skips the only format.
            raise YtDlpError("Файл не помещается в лимит Telegram.")
        if path.stat().st_size > limit:
            raise YtDlpError(
                f"Файл получился {format_size(path.stat().st_size)}, "
                f"а лимит Telegram {format_size(limit)}."
            )

        lines = output.strip().splitlines()
        return json.loads(lines[-1]) if lines else {}


async def make_thumbnail(directory: Path, fallback: Path | None = None) -> Path | None:
    """Shrinks the site's cover, or takes the first frame of `fallback`, to fit Telegram.

    Telegram doesn't always make a preview itself, for example for HEVC or AV1 video.
    """
    source = next(directory.glob(f"{COVER_STEM}.*"), fallback)
    if source is None:
        return None

    thumbnail = directory / "thumbnail.jpg"
    side = THUMBNAIL_SIDE
    process = await asyncio.create_subprocess_exec(
        "ffmpeg", "-nostdin", "-loglevel", "error", "-y",
        "-i", str(source),
        "-frames:v", "1",
        "-vf", f"scale={side}:{side}:force_original_aspect_ratio=decrease",
        "-q:v", "4",
        str(thumbnail),
        stdin=asyncio.subprocess.DEVNULL,
        stdout=asyncio.subprocess.DEVNULL,
        stderr=asyncio.subprocess.PIPE,
    )
    try:
        _, stderr = await asyncio.wait_for(process.communicate(), THUMBNAIL_TIMEOUT)
    except TimeoutError:
        process.kill()
        await process.wait()
        logger.warning("Making a thumbnail timed out")
        return None
    if process.returncode != 0 or not thumbnail.exists():
        logger.warning("Making a thumbnail failed: %s", stderr.decode("utf-8", "replace"))
        return None
    return thumbnail


def _whole_seconds(metadata: dict) -> int | None:
    duration = metadata.get("duration")
    return int(duration) if duration else None


def format_size(size: int) -> str:
    if size >= 1000 * 1000 * 1000:
        return f"{size / (1000 * 1000 * 1000):.1f} ГБ"
    return f"{max(size // (1000 * 1000), 1)} МБ"


async def update_forever() -> None:
    """Sites break yt-dlp regularly, so a stale copy eventually stops working."""
    while True:
        process = await asyncio.create_subprocess_exec(
            sys.executable, "-m", "pip", "install", "--quiet", "--upgrade", "--pre",
            "yt-dlp[default,curl-cffi]",
            stdin=asyncio.subprocess.DEVNULL,
            stdout=asyncio.subprocess.DEVNULL,
            stderr=asyncio.subprocess.PIPE,
            env=_child_env(),
        )
        try:
            _, stderr = await asyncio.wait_for(process.communicate(), UPDATE_TIMEOUT)
        except TimeoutError:
            process.kill()
            await process.wait()
            logger.warning("yt-dlp update timed out")
        else:
            if process.returncode == 0:
                logger.info("yt-dlp is up to date")
            else:
                logger.warning("yt-dlp update failed: %s", stderr.decode("utf-8", "replace"))
        await asyncio.sleep(24 * 60 * 60)
