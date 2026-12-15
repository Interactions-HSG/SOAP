"""Download TikTok media into a folder.

Videos are fetched with yt-dlp from the public post page. If that fails, the
direct links TikTok put into the feed item are tried with plain ``requests``.
Nothing here needs a browser, so it also runs on a server or in Docker.
"""

from __future__ import annotations

import glob
import re
from collections.abc import Callable, Mapping
from pathlib import Path
from typing import Any
from urllib.parse import urlparse

import requests

from soap.platforms.base import MediaDownloadError

TIMEOUT_SECONDS = 60
USER_AGENT = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/124.0.0.0 Safari/537.36"
)

_UNFINISHED = (".part", ".ytdl", ".tmp")
_IMAGE_EXTENSIONS = ("jpg", "jpeg", "png", "webp", "gif", "heic")
_NOT_MEDIA = ("text/", "application/json", "application/xml")


def file_stem(post_id: Any) -> str:
    """The post id as the start of a file name. TikTok ids are plain numbers."""
    stem = str(post_id)
    if not re.fullmatch(r"[0-9]+", stem):
        raise MediaDownloadError(f"'{stem[:40]}' is not a TikTok post id, so no file can be named after it.")
    return stem


def saved_files(dest_dir: Path, stem: str) -> list[Path]:
    """Finished, non-empty files called ``<stem>.<extension>`` in ``dest_dir``."""
    return sorted(
        path
        for path in dest_dir.glob(f"{glob.escape(stem)}.*")
        if path.is_file() and path.suffix not in _UNFINISHED and path.stat().st_size > 0
    )


# -- yt-dlp ------------------------------------------------------------------
class YtDlpLog:
    """Hands yt-dlp's messages to a function instead of letting it print them."""

    def __init__(self, emit: Callable[[str], None]) -> None:
        self._emit = emit

    def debug(self, message: str) -> None:
        self._emit(str(message))

    info = warning = error = debug


def ytdlp_options(
    stem: str, dest_dir: Path, proxy: str | None = None, emit: Callable[[str], None] | None = None
) -> dict[str, Any]:
    """yt-dlp settings: one file ``<stem>.<extension>``, nothing printed, no browser cookies."""
    options: dict[str, Any] = {
        "paths": {"home": str(dest_dir)},
        "outtmpl": {"default": f"{stem}.%(ext)s"},
        "noplaylist": True,
        "quiet": True,
        "no_warnings": True,
        "noprogress": True,
        "color": "no_color",
        "socket_timeout": TIMEOUT_SECONDS,
        "logger": YtDlpLog(emit or (lambda message: None)),
    }
    if proxy:
        options["proxy"] = proxy
    return options


def download_with_ytdlp(
    url: str,
    stem: str,
    dest_dir: Path,
    proxy: str | None = None,
    emit: Callable[[str], None] | None = None,
) -> Path:
    """Let yt-dlp download the video behind ``url``. Raises whatever yt-dlp raises."""
    import yt_dlp  # imported late, so that check() can report it if the package is missing

    with yt_dlp.YoutubeDL(ytdlp_options(stem, dest_dir, proxy, emit)) as downloader:
        downloader.download([url])
    files = saved_files(dest_dir, stem)
    if not files:
        raise MediaDownloadError("it finished without writing a file")
    return files[0]


# -- direct links ------------------------------------------------------------
def request_headers(referer: str, extra: Mapping[str, str] | None = None) -> dict[str, str]:
    """Browser-like headers for TikTok's media servers, plus the ones TikAPI recommends."""
    headers = {"User-Agent": USER_AGENT, "Referer": referer}
    headers.update(extra or {})
    return headers


def image_extension(url: str) -> str:
    """Extension of an image link, ``jpg`` if the link does not show one."""
    extension = Path(urlparse(url).path).suffix.lstrip(".").lower()
    return extension if extension in _IMAGE_EXTENSIONS else "jpg"


def download_file(url: str, target: Path, headers: Mapping[str, str], proxy: str | None = None) -> Path:
    """Save ``url`` as ``target``. Raises :class:`MediaDownloadError` with the reason."""
    unfinished = target.with_name(target.name + ".part")
    proxies = {"http": proxy, "https": proxy} if proxy else None
    try:
        with requests.get(
            url, headers=dict(headers), proxies=proxies, stream=True, timeout=TIMEOUT_SECONDS
        ) as response:
            if response.status_code != 200:
                raise MediaDownloadError(f"the server answered with HTTP {response.status_code}")
            content_type = str(response.headers.get("Content-Type") or "").lower()
            if content_type.startswith(_NOT_MEDIA):
                raise MediaDownloadError(f"the server sent '{content_type}' instead of a media file")
            size = 0
            with open(unfinished, "wb") as file:
                for chunk in response.iter_content(chunk_size=65536):
                    file.write(chunk)
                    size += len(chunk)
        if size == 0:
            raise MediaDownloadError("the server sent an empty file")
        unfinished.replace(target)
    except (requests.RequestException, OSError) as exc:
        raise MediaDownloadError(f"{type(exc).__name__}: {exc}") from None
    finally:
        unfinished.unlink(missing_ok=True)
    return target
