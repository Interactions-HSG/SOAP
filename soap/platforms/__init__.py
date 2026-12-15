"""Platform adapters: one folder per platform.

Adapters are imported lazily, so a missing third-party library for one
platform never stops the others from working.
"""

from __future__ import annotations

import importlib

from soap.config import ConfigError
from soap.platforms.base import EngagementBlocked, LoginError, MediaDownloadError, Platform, PlatformError

_REGISTRY = {
    "instagram": "soap.platforms.instagram:InstagramPlatform",
    "tiktok": "soap.platforms.tiktok:TikTokPlatform",
    "x": "soap.platforms.x:XPlatform",
    "bluesky": "soap.platforms.bluesky:BlueskyPlatform",
    "demo": "soap.platforms.demo:DemoPlatform",
}


def get_platform_class(name: str) -> type[Platform]:
    """Return the adapter class for ``name`` (``instagram``, ``tiktok``, ...)."""
    try:
        module_name, class_name = _REGISTRY[name].split(":")
    except KeyError:
        raise ConfigError(
            f"Unknown platform '{name}'. Available: {', '.join(sorted(_REGISTRY))}"
        ) from None
    try:
        module = importlib.import_module(module_name)
    except ImportError as exc:
        raise ConfigError(
            f"The '{name}' platform needs a Python package that is not installed ({exc}). "
            "Run: pip install -r requirements.txt"
        ) from exc
    return getattr(module, class_name)


__all__ = [
    "EngagementBlocked",
    "LoginError",
    "MediaDownloadError",
    "Platform",
    "PlatformError",
    "get_platform_class",
]
