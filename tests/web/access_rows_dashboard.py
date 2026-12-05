"""Access-matrix rows for ``web/routes/{dashboard,units,media,leasing}.py`` (Phase 3 Task 8).

A leasing-only user is sent from ``/`` to ``/leasing`` (303), which the default ``ok`` allows.
The media rows use an id that doesn't exist: the matrix checks who may ask (403 for the rest),
and a missing media id is 404 for the roles that may. The bytes are covered in
``test_media_routes.py``.
"""

from collections.abc import Mapping

from access_matrix import ANY_USER, Row, World

from reno_agents.db.models import User

UNIT_ROLES = frozenset({"field_inspector", "pm", "asset_manager", "qa_reviewer", "admin"})
LEASING_ROLES = frozenset({"leasing", "pm", "asset_manager", "admin"})
# Leasing may fetch finished-work photos of units that are ready to lease. The matrix's unit is a
# draft and its media id doesn't exist, so every allowed role gets a 404 here.
MEDIA_ROLES = UNIT_ROLES | {"leasing"}


def _unit(world: World, user: User | None) -> Mapping[str, str]:
    return {"unit_id": world.unit_id}


def _section(world: World, user: User | None) -> Mapping[str, str]:
    return {"unit_id": world.unit_id, "section": "media"}


def _media(world: World, user: User | None) -> Mapping[str, str]:
    return {"unit_id": world.unit_id, "media_id": "no-such-media"}


def _frame(world: World, user: User | None) -> Mapping[str, str]:
    return {"unit_id": world.unit_id, "media_id": "no-such-media", "frame_id": "no-such-frame"}


ROWS: list[Row] = [
    Row("GET", "/", ANY_USER),
    Row("GET", "/leasing", LEASING_ROLES, ok=frozenset({200})),
    Row("GET", "/units/{unit_id}", UNIT_ROLES, ok=frozenset({200}), params=_unit),
    Row("GET", "/units/{unit_id}/_{section}", UNIT_ROLES, ok=frozenset({200}), params=_section),
    Row(
        "GET",
        "/units/{unit_id}/media/{media_id}",
        MEDIA_ROLES,
        ok=frozenset({404}),
        params=_media,
    ),
    Row(
        "GET",
        "/units/{unit_id}/media/{media_id}/view",
        MEDIA_ROLES,
        ok=frozenset({404}),
        params=_media,
    ),
    Row(
        "GET",
        "/units/{unit_id}/media/{media_id}/thumb",
        MEDIA_ROLES,
        ok=frozenset({404}),
        params=_media,
    ),
    Row(
        "GET",
        "/units/{unit_id}/media/{media_id}/frames/{frame_id}",
        MEDIA_ROLES,
        ok=frozenset({404}),
        params=_frame,
    ),
]
