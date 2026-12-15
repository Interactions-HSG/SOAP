"""Where downloaded images and videos live.

Media is always stored on the local disk under ``data/media/<platform>/<puppet>/``.
If ``SOAP_GCS_BUCKET`` is set, every file is additionally copied to that
Google Cloud Storage bucket (as in the original SOAP setup).
"""

from __future__ import annotations

import logging
import re
from pathlib import Path

from soap.config import Settings

log = logging.getLogger("soap.media")

_UNSAFE = re.compile(r"[^A-Za-z0-9._-]+")


def safe_name(text: str) -> str:
    """Make a string usable as a file or folder name."""
    return _UNSAFE.sub("_", text).strip("_") or "unnamed"


def upload_to_gcs(bucket_name: str, path: Path, object_name: str) -> str:
    """Copy one file into a Google Cloud Storage bucket and return its ``gs://`` address."""
    try:
        from google.cloud import storage
    except ImportError as exc:  # pragma: no cover - depends on the installation
        raise RuntimeError(
            "SOAP_GCS_BUCKET is set, but the Google Cloud Storage library is missing. "
            "Install it with: pip install google-cloud-storage"
        ) from exc
    blob = storage.Client().bucket(bucket_name).blob(object_name)
    blob.upload_from_filename(str(path))
    return f"gs://{bucket_name}/{object_name}"


class MediaStore:
    """Hands out the media folder of a puppet and mirrors files to the cloud."""

    def __init__(self, settings: Settings) -> None:
        self._settings = settings

    def folder(self, platform: str, puppet: str) -> Path:
        folder = self._settings.media_dir / safe_name(platform) / safe_name(puppet)
        folder.mkdir(parents=True, exist_ok=True)
        return folder

    def relative(self, path: Path) -> str:
        """Path as stored in the database: relative to the data directory."""
        try:
            return path.resolve().relative_to(self._settings.data_dir.resolve()).as_posix()
        except ValueError:
            return str(path)

    def absolute(self, stored: str) -> Path:
        path = Path(stored)
        return path if path.is_absolute() else self._settings.data_dir / path

    def mirror(self, platform: str, puppet: str, files: list[Path]) -> None:
        """Copy files to the bucket, if one is configured. Failures are logged, not fatal."""
        bucket = self._settings.gcs_bucket
        if not bucket:
            return
        for path in files:
            object_name = f"{safe_name(platform)}/{safe_name(puppet)}/{path.name}"
            try:
                upload_to_gcs(bucket, path, object_name)
            except Exception as exc:  # noqa: BLE001 - the local copy is still there
                log.warning("Could not copy %s to bucket %s: %s", path.name, bucket, exc)
