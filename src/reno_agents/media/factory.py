"""``make_store(settings)``: the media store the settings ask for.

``RENO_MEDIA_BACKEND=local`` (default) keeps files under ``media_root``. ``gcs`` keeps them in
``RENO_GCS_BUCKET`` and needs the optional ``gcs`` extra; without it this raises a clear error at
start-up. S3 is interface-only: implement ``MediaStore`` and add a branch here.
"""

from reno_agents.config import Settings
from reno_agents.media.store import LocalMediaStore, MediaStore


def make_store(settings: Settings) -> MediaStore:
    if settings.media_backend == "local":
        return LocalMediaStore(settings.resolve(settings.media_root))
    if settings.media_backend == "gcs":
        from reno_agents.media.gcs import GcsMediaStore

        if not settings.gcs_bucket:  # Settings refuses this already; kept for type narrowing
            raise RuntimeError("RENO_GCS_BUCKET is required when RENO_MEDIA_BACKEND=gcs")
        return GcsMediaStore(settings.gcs_bucket)
    raise RuntimeError(f"unknown media backend {settings.media_backend!r}")
