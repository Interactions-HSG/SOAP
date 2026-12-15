# Adding a platform

Each platform is one folder under `soap/platforms/` with one class. The rest of SOAP (database,
classifier, loop, CLI) does not need to change.

## 1. Write the adapter

Create `soap/platforms/myplatform/__init__.py`:

```python
from pathlib import Path

from soap.models import MEDIA_VIDEO, Post
from soap.platforms.base import LoginError, MediaDownloadError, Platform


class MyPlatform(Platform):
    name = "myplatform"
    required_credentials = ("USERNAME", "PASSWORD")   # read as <ACCOUNT>_USERNAME, ... from .env
    required_packages = ("some_client_library",)

    def login(self) -> None:
        username = self.puppet.credential(self.settings, "USERNAME")
        password = self.puppet.credential(self.settings, "PASSWORD")
        ...  # raise LoginError("clear message without secrets") on failure

    def fetch_feed(self, limit: int) -> list[Post]:
        items = ...  # what the platform recommends to this account, in feed order
        return [
            Post(
                platform=self.name,
                post_id=str(item["id"]),
                url=item["url"],
                author=item["author"],
                text=item["caption"],
                media_type=MEDIA_VIDEO,
                raw=item,          # the complete payload, must be JSON-serialisable
                handle=item,       # anything you need later; not stored
            )
            for item in items[:limit]
        ]

    def download_media(self, post: Post, dest_dir: Path) -> list[Path]:
        ...  # save as dest_dir / f"{post.post_id}.mp4" (a unique name per post); raise MediaDownloadError on failure

    def engage(self, post: Post) -> list[str]:
        ...  # like the post; raise PlatformError if that fails
        return ["like"]  # [] only if there was nothing to do (already liked)
```

Rules:

- `download_media` and `engage` must also work when `post.handle` is `None`. That happens when a
  post is loaded from the database after a restart; only `post_id`, `url`, `author`, `media_type`
  and `raw` are available then.
- Only passive signals (like, save). No comments, follows, shares or messages.
- Never log passwords, tokens or cookies. Use `self.log`.
- Cache login sessions with `self.session_file("session.json")` – that folder is never committed.
- Read platform-specific settings with `self.puppet.option("name", default)`; they come from the
  `options:` block in `puppets.yaml`.
- Use `self.puppet.proxy(self.settings)` for the puppet's proxy, if any.

## 2. Register it

Add one line to `_REGISTRY` in `soap/platforms/__init__.py` and the name to `SUPPORTED_PLATFORMS`
in `soap/config.py`.

## 3. Test it without the network

Copy one of the files in `tests/platforms/` and replace the client library with a fake. Tests must
never contact a real platform. Run `python -m pytest`.

## 4. Document it

Add a short `README.md` to the platform folder: what account/keys are needed, the `.env`
variables, the `options`, what "engage" does, and known limitations.
