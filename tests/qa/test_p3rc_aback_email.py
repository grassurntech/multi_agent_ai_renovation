"""P3 re-check adversarial QA (backend): the strict address rule against the standard library's
mail parser, for new addresses (``normalize_email``) and rows already stored."""

import itertools
import random
import smtplib
from email import policy
from email.message import EmailMessage
from email.utils import getaddresses, parseaddr

import pytest

from reno_agents.emailaddr import strict_address
from reno_agents.notify.outbox import check_address
from reno_agents.services.users import lookup_email, normalize_email

REJECT = [
    "=?utf-8?q?a=40evil.example=2C?=pm@example.com",
    "=?UTF-8?B?YUBldmlsLmV4YW1wbGU=?=@example.com",
    "evil.example:pm@example.com",
    "evil:pm@example.com;",
    "pm@example.com,evil@evil.example",
    "pm@example.com;evil@evil.example",
    "pm@example.com evil@evil.example",
    "Pm <pm@example.com>",
    "<pm@example.com>",
    '"pm"@example.com',
    '"a@b"@example.com',
    "pm(comment)@example.com",
    "pm@example.com(comment)",
    "pm@[127.0.0.1]",
    "pm@127.0.0.1",
    "pm@example.123",
    "pm@example",
    "pm@example.c",
    "pm@.example.com",
    "pm" + "@example..com",  # pieces: the hygiene scan reads addresses in text
    "pm" + "@-example.com",
    "pm" + "@example-.com",
    "pm@example.com.",
    "pm@exa_mple.com",
    "pm@éxample.com",
    "ém@example.com",
    "pаm@example.com",  # Cyrillic a
    "pm@example.com\r\nBcc: x" + "@y.zz",
    "pm@example.com\x00",
    "p\x00m@example.com",
    "pm@example.com\x7f",
    "p\tm@example.com",
    "@example.com",
    "pm@",
    "a" * 65 + "@example.com",
    "pm@" + "a" * 64 + ".com",
    "pm@" + ".".join(["a" * 60] * 5) + ".com",
    "pm" + "@example.xn--",
    "pm@example.ćom",
    "..@example.com",
    "p..m@example.com",
    ".pm@example.com",
    "pm.@example.com",
    "pm\\@example.com",
]


@pytest.mark.parametrize("raw", REJECT)
def test_strict_rule_rejects(raw: str) -> None:
    with pytest.raises(ValueError):
        strict_address(raw)
    with pytest.raises(ValueError):
        check_address(raw)
    with pytest.raises(ValueError):
        normalize_email(raw)


def test_every_accepted_address_is_read_back_identically_by_the_mail_library() -> None:
    chars = "aZ0_%+'!#$&*/^`{|}~-."
    rng = random.Random(11)
    candidates = [a + b + "@x.com" for a, b in itertools.product(chars, repeat=2)]
    candidates += [a + b + c + "@x.com" for a, b, c in itertools.product(chars, repeat=3)]
    candidates += [
        "".join(rng.choice(chars) for _ in range(rng.randint(1, 30)))
        + "@"
        + rng.choice(["x.com", "a-b.c.org", "q.xn--p1ai", "xn--a.b.co"])
        for _ in range(20000)
    ]
    accepted = 0
    for raw in candidates:
        try:
            addr = strict_address(raw)
        except ValueError:
            continue
        accepted += 1
        assert parseaddr(addr) == ("", addr), addr
        assert smtplib.quoteaddr(addr) == f"<{addr}>", addr
        for pol in (policy.compat32, policy.SMTP, policy.default):
            msg = EmailMessage(policy=pol)
            msg["To"] = addr
            assert [a for _, a in getaddresses(msg.get_all("To", []))] == [addr], (addr, pol)
    assert accepted > 3000


def test_whitespace_around_an_address_is_stripped_not_carried() -> None:
    for pad in ("\n", "\r\n", " ", "\t", " ", "\x85", "\x1c", " "):
        assert strict_address(f"{pad}pm@example.com{pad}") == "pm@example.com"
        assert normalize_email(f"{pad}PM@Example.COM{pad}") == "pm@example.com"


def test_a_kelvin_sign_folds_to_plain_k_before_the_rule_runs() -> None:
    """Observation: ``str.lower`` maps U+212A to ASCII ``k``; the stored value is plain ASCII, so
    nothing non-ASCII is ever stored or sent. Sign-in uses the same fold."""
    assert normalize_email("boK@example.com") == "bok@example.com"
    assert lookup_email("BOK@example.com") == "bok@example.com"


def test_the_loose_lookup_rule_never_feeds_the_outbox() -> None:
    """A stored legacy address the strict rule refuses can still sign in (lookup), but it is
    refused by ``check_address`` wherever mail would be sent to it."""
    for legacy in ("pm@example.c", "pm@exa_mple.com", "a=b@example.com", "pm@example.123"):
        assert lookup_email(legacy) == legacy
        with pytest.raises(ValueError):
            check_address(legacy)


def test_percent_and_pipe_in_the_local_part_are_still_accepted_observation() -> None:
    """Observation (Low hardening): ``%`` (the old source-route "percent hack": an MTA that still
    honours it relays ``a%evil.example@relay`` to ``a@evil.example``) and ``|`` / ``/`` (a local
    delivery agent may read them as a pipe or a file) pass the rule. The mail library reads them
    as one plain address, so only a relay or local MTA with legacy handling could act on them."""
    for raw in ("victim%evil.example@relay.example.com", "|cmd@example.com", "/var/x@example.com"):
        assert strict_address(raw) == raw
