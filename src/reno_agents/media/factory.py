"""``make_store(settings)``: the media store the settings ask for.

Wave 0 serves the local store. Task 4 adds the GCS store (``RENO_MEDIA_BACKEND=gcs``, optional
``gcs`` extra) here; until then that backend raises a clear error at start-up.
"""

from reno_agents.config import Settings
from reno_agents.media.store import LocalMediaStore, MediaStore


def make_store(settings: Settings) -> MediaStore:
    if settings.media_backend == "local":
        return LocalMediaStore(settings.resolve(settings.media_root))
    raise RuntimeError(
        f"media backend {settings.media_backend!r} isn't available in this build; "
        "use RENO_MEDIA_BACKEND=local"
    )
