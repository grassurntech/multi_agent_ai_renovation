"""Exceptions from services map to status codes and escaped error pages (or HTMX fragments)."""

from collections.abc import Callable, Iterator

import pytest
from fastapi import APIRouter, FastAPI
from fastapi.testclient import TestClient

from reno_agents.calc.costing import MissingEstimate
from reno_agents.domain.enums import Event, Stage
from reno_agents.domain.lifecycle import GuardFailed, InvalidTransition

HOSTILE = "<script>alert(1)</script>"


def _raiser(exc: Exception) -> Callable[[], None]:
    def endpoint() -> None:
        raise exc

    return endpoint


@pytest.fixture
def err_client(app: FastAPI) -> Iterator[TestClient]:
    router = APIRouter()
    cases: dict[str, Exception] = {
        "perm": PermissionError(f"secret detail {HOSTILE}"),
        "lookup": LookupError("unit 123 belongs to someone else"),
        "transition": InvalidTransition(Stage.DRAFT, Event.QA_PASSED),
        "guard": GuardFailed([f"missing after media for {HOSTILE}"]),
        "value": ValueError(f"amount must be positive {HOSTILE}"),
        "estimate": MissingEstimate("line needs a PM estimate"),
        "boom": RuntimeError("database password is hunter2"),
    }
    for name, exc in cases.items():
        router.add_api_route(f"/_test/{name}", _raiser(exc), methods=["GET"])
    app.include_router(router)
    with TestClient(app, raise_server_exceptions=False) as c:
        yield c


@pytest.mark.parametrize(
    ("name", "status", "shown"),
    [
        ("perm", 403, None),
        ("lookup", 404, None),
        ("transition", 409, "is not allowed from stage"),
        ("guard", 409, "missing after media for"),
        ("value", 422, "amount must be positive"),
        ("estimate", 422, "line needs a PM estimate"),
    ],
)
def test_service_errors_map_to_status(
    err_client: TestClient, name: str, status: int, shown: str | None
) -> None:
    resp = err_client.get(f"/_test/{name}")
    assert resp.status_code == status
    assert HOSTILE not in resp.text
    if shown:
        assert shown in resp.text
        if name not in {"transition", "estimate"}:
            assert "&lt;script&gt;" in resp.text  # the reason is shown, escaped
    else:
        assert "secret detail" not in resp.text and "someone else" not in resp.text
    assert "<html" in resp.text.lower()


def test_unexpected_error_is_500_with_an_id_and_no_details(
    err_client: TestClient, caplog: pytest.LogCaptureFixture
) -> None:
    resp = err_client.get("/_test/boom")
    assert resp.status_code == 500
    assert "hunter2" not in resp.text
    assert "Error id" in resp.text
    error_id = resp.text.split("Error id")[1].split("<code>")[1].split("</code>")[0]
    assert error_id in caplog.text and "RuntimeError" in caplog.text


def test_htmx_requests_get_a_fragment(err_client: TestClient) -> None:
    resp = err_client.get("/_test/transition", headers={"HX-Request": "true"})
    assert resp.status_code == 409
    assert "<html" not in resp.text.lower()
    assert "is not allowed from stage" in resp.text


def test_unknown_route_renders_404_page(client: TestClient) -> None:
    resp = client.get("/no/such/page")
    assert resp.status_code == 404 and "<html" in resp.text.lower()


def test_wrong_method_is_405(client: TestClient) -> None:
    assert client.put("/login").status_code in (403, 405)


def test_missing_form_field_is_422_page(client: TestClient) -> None:
    from conftest import csrf

    resp = client.post("/login", data={"csrf_token": csrf(client)})
    assert resp.status_code == 422 and "<html" in resp.text.lower()
