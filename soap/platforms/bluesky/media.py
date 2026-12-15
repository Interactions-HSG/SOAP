"""Download images and videos of Bluesky posts.

All of Bluesky's media is public, so plain web requests are enough:

* images come from Bluesky's image CDN (the ``fullsize`` link of the post);
* videos are fetched as the original file from the *author's* server (their
  "PDS") through ``com.atproto.sync.getBlob``. The address of that server is
  looked up in the author's public DID document;
* if the original file cannot be fetched, the video stream (HLS playlist) is
  recorded with ``ffmpeg`` instead - the only step that needs an extra tool.
"""

from __future__ import annotations

import os
import re
import shutil
import subprocess
from pathlib import Path
from typing import Any
from urllib.parse import urlparse

import requests

from soap.platforms.base import MediaDownloadError

PLC_DIRECTORY = "https://plc.directory"
"""Public register that maps ``did:plc:...`` account ids to their servers."""

HTTP_TIMEOUT = (10, 60)  # seconds to connect, seconds of silence while reading
FFMPEG_TIMEOUT = 600  # seconds one video may take
CHUNK_SIZE = 256 * 1024

_VIDEO_EXTENSIONS = {"video/mp4": "mp4", "video/quicktime": "mov", "video/webm": "webm"}
_DID_PLC = re.compile(r"^did:plc:[a-z0-9]+$")
_DID_WEB = re.compile(r"^did:web:([A-Za-z0-9.-]+)$")


def is_web_url(url: Any) -> bool:
    """``True`` for http(s) links - the only kind SOAP downloads or hands to ffmpeg."""
    if not isinstance(url, str):
        return False
    parts = urlparse(url)
    return parts.scheme in ("http", "https") and bool(parts.netloc)


def image_extension(url: str) -> str:
    """Guess the file type of a CDN image; Bluesky's links end in e.g. ``@jpeg``."""
    name = urlparse(url).path.rsplit("/", 1)[-1]
    hint = name.rsplit("@", 1)[-1] if "@" in name else Path(name).suffix.lstrip(".")
    hint = hint.lower()
    if not hint.isalnum() or len(hint) > 5:
        return "jpg"
    return "jpg" if hint == "jpeg" else hint


def video_extension(mime_type: str | None) -> str:
    """File extension for an original video file (Bluesky stores mp4)."""
    return _VIDEO_EXTENSIONS.get((mime_type or "").lower(), "mp4")


def _proxies(proxy: str | None) -> dict[str, str] | None:
    return {"http": proxy, "https": proxy} if proxy else None


def _reason(error: BaseException) -> str:
    """Short reason for a failed request, without echoing addresses or credentials."""
    response = getattr(error, "response", None)
    status = getattr(response, "status_code", None)
    return f"HTTP {status}" if status else type(error).__name__


def _last_line(output: bytes | None, proxy: str | None) -> str:
    """Last line of ffmpeg's error output, with the proxy address blanked out."""
    lines = (output or b"").decode("utf-8", "replace").strip().splitlines()
    text = lines[-1][:200] if lines else "no error message"
    for secret in (proxy, urlparse(proxy or "").password):
        if secret:
            text = text.replace(secret, "***")
    return text


def save_url(url: str, target: Path, params: dict[str, str] | None = None, proxy: str | None = None) -> Path:
    """Stream ``url`` into ``target``. The file only appears once it is complete."""
    if not is_web_url(url):
        raise MediaDownloadError("The media link stored for this post is not a web address.")
    partial = target.with_name(target.name + ".part")
    try:
        with requests.get(
            url, params=params, stream=True, timeout=HTTP_TIMEOUT, proxies=_proxies(proxy)
        ) as response:
            response.raise_for_status()
            size = 0
            with partial.open("wb") as file:
                for chunk in response.iter_content(CHUNK_SIZE):
                    size += file.write(chunk)
        if size == 0:
            raise MediaDownloadError(f"{urlparse(url).netloc} returned an empty file.")
        partial.replace(target)
    except (requests.RequestException, OSError) as exc:
        raise MediaDownloadError(f"Download from {urlparse(url).netloc} failed ({_reason(exc)}).") from exc
    finally:
        partial.unlink(missing_ok=True)
    return target


def did_document_url(did: str) -> str | None:
    """Where the public DID document of an account can be read."""
    if _DID_PLC.match(did):
        return f"{PLC_DIRECTORY}/{did}"
    web = _DID_WEB.match(did)
    return f"https://{web.group(1)}/.well-known/did.json" if web else None


def find_pds(did: str, proxy: str | None = None) -> str:
    """Return the address of the server (PDS) that stores the files of account ``did``."""
    url = did_document_url(did)
    if url is None:
        raise MediaDownloadError("The author's account id has a format SOAP cannot look up.")
    try:
        response = requests.get(url, timeout=HTTP_TIMEOUT, proxies=_proxies(proxy))
        response.raise_for_status()
        document = response.json()
    except (requests.RequestException, ValueError) as exc:
        raise MediaDownloadError(f"Could not look up the author's server ({_reason(exc)}).") from exc
    services = document.get("service") if isinstance(document, dict) else None
    for service in services if isinstance(services, list) else []:
        if (
            isinstance(service, dict)
            and service.get("id") in ("#atproto_pds", f"{did}#atproto_pds")
            and service.get("type") == "AtprotoPersonalDataServer"
            and is_web_url(service.get("serviceEndpoint"))
        ):
            return service["serviceEndpoint"].rstrip("/")
    raise MediaDownloadError("The author's public account record names no server.")


def save_blob(pds: str, did: str, cid: str, target: Path, proxy: str | None = None) -> Path:
    """Download an original file from the author's server (``com.atproto.sync.getBlob``)."""
    return save_url(
        f"{pds}/xrpc/com.atproto.sync.getBlob", target, params={"did": did, "cid": cid}, proxy=proxy
    )


def save_hls_video(playlist_url: str | None, target: Path, proxy: str | None = None) -> Path:
    """Record a video stream (HLS playlist) into the mp4 file ``target`` with ffmpeg."""
    if not is_web_url(playlist_url):
        raise MediaDownloadError("Bluesky returned no streaming link for this video.")
    ffmpeg = shutil.which("ffmpeg")
    if ffmpeg is None:
        raise MediaDownloadError(
            "This video can only be saved from its stream, which needs the free tool 'ffmpeg'. "
            "Install it (macOS: 'brew install ffmpeg', Ubuntu/Debian: 'sudo apt install ffmpeg', "
            "Windows: https://ffmpeg.org/download.html) and run SOAP again."
        )
    environment = None
    if proxy:
        # ffmpeg reads plain http:// proxies from this variable and knows no other kind.
        if not proxy.lower().startswith("http://"):
            raise MediaDownloadError(
                "ffmpeg cannot use this puppet's proxy (it only supports http:// proxies), "
                "so the video stream was not downloaded."
            )
        environment = {**os.environ, "http_proxy": proxy}
    partial = target.with_name(f"{target.stem}.part{target.suffix}")
    command = [ffmpeg, "-nostdin", "-loglevel", "error", "-y", "-i", playlist_url, "-c", "copy", str(partial)]
    try:
        subprocess.run(command, check=True, capture_output=True, timeout=FFMPEG_TIMEOUT, env=environment)
        if not partial.is_file() or partial.stat().st_size == 0:
            raise MediaDownloadError("ffmpeg produced no video file.")
        partial.replace(target)
    except subprocess.TimeoutExpired as exc:
        raise MediaDownloadError(f"ffmpeg did not finish within {FFMPEG_TIMEOUT} seconds.") from exc
    except subprocess.CalledProcessError as exc:
        raise MediaDownloadError(
            f"ffmpeg could not save the video stream: {_last_line(exc.stderr, proxy)}"
        ) from exc
    except OSError as exc:
        raise MediaDownloadError(f"ffmpeg could not be run ({type(exc).__name__}).") from exc
    finally:
        partial.unlink(missing_ok=True)
    return target
