"""M5: no guessable session key in dev, and reno-web listens on loopback unless told otherwise."""

import logging

import pytest
from pydantic import SecretStr

from reno_agents.config import DEFAULT_SECRET_KEY, Settings
from reno_agents.web.app import session_secret, web_host


def _settings(key: str, **extra: object) -> Settings:
    return Settings(secret_key=SecretStr(key), **extra)  # type: ignore[arg-type]


@pytest.mark.parametrize("key", [DEFAULT_SECRET_KEY, "ChangeMe", "xx-changeme-xx"])
def test_the_placeholder_is_never_used_to_sign_sessions_in_dev(
    key: str, caplog: pytest.LogCaptureFixture
) -> None:
    with caplog.at_level(logging.WARNING, logger="reno_agents.web.app"):
        first = session_secret(_settings(key))
        second = session_secret(_settings(key))
    assert first != key and second != key
    assert first != second  # a random key per call: sessions end when the process restarts
    assert len(first) >= 48
    assert "signed out" in caplog.text and key not in caplog.text


def test_a_key_the_operator_set_is_used_as_it_is() -> None:
    assert session_secret(_settings("my-own-long-random-dev-key")) == "my-own-long-random-dev-key"


def test_prod_uses_its_key_and_still_refuses_the_placeholder() -> None:
    strong = "q7Zk3VbN9xLp2WmT5yHs8DfG1aRc4EuJ"
    assert session_secret(_settings(strong, app_env="prod")) == strong
    with pytest.raises(ValueError):
        _settings(DEFAULT_SECRET_KEY, app_env="prod")


def test_the_server_listens_on_loopback_in_dev_and_everywhere_in_prod() -> None:
    assert web_host(_settings("x")) == "127.0.0.1"
    assert web_host(_settings("q7Zk3VbN9xLp2WmT5yHs8DfG1aRc4EuJ", app_env="prod")) == "0.0.0.0"  # noqa: S104
    assert web_host(_settings("x", web_host="192.0.2.7")) == "192.0.2.7"
    assert Settings(web_host="  ").web_host is None  # an empty value counts as unset
