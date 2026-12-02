"""One strict rule for an email address, shared by the user form and the outbox.

An address is stored and later sent by ``smtplib``, which re-reads the ``To`` header with its own
parser. A string that one validator accepts but the mail library reads differently (an RFC 2047
encoded word such as ``=?utf-8?q?a=40evil.example=2C?=pm@example.com``, group syntax such as
``evil.example:pm@example.com``) would send the message somewhere else. So the rule here is a
whitelist of plain characters, and the standard library's parser must read the result back as
exactly the same single address.
"""

import re
from email.utils import getaddresses

LOCAL_MAX = 64
ADDRESS_MAX = 254
# The local part takes letters, digits and ``. _ % + - ' ! # $ & * / ^ ` { | } ~``; it never takes
# ``= ? : , ; < > ( ) [ ] " \`` or spaces, which is everything that gives the mail parser another
# reading (encoded words, groups, lists, quoting). Labels are ASCII letters, digits and hyphens
# (an international name must be written in its ``xn--`` form); the last one is letters only, or
# a ``xn--`` label, so no bare IP or number.
_LOCAL = re.compile(r"[A-Za-z0-9_%+'!#$&*/^`{|}~-]+(?:\.[A-Za-z0-9_%+'!#$&*/^`{|}~-]+)*")
_LABEL = re.compile(r"[A-Za-z0-9](?:[A-Za-z0-9-]{0,61}[A-Za-z0-9])?")
_TLD = re.compile(r"[A-Za-z]{2,63}|xn--[A-Za-z0-9-]{2,59}")


def strict_address(raw: str) -> str:
    """``raw`` stripped, if it is one plain address (local part, ``@``, dotted domain whose last
    label is letters only); else ``ValueError``."""
    if not isinstance(raw, str):
        raise TypeError("an address must be a string")
    addr = raw.strip()
    local, at, domain = addr.rpartition("@")
    labels = domain.split(".")
    if (
        not at
        or len(addr) > ADDRESS_MAX
        or not 0 < len(local) <= LOCAL_MAX
        or not _LOCAL.fullmatch(local)
        or len(labels) < 2
        or not all(_LABEL.fullmatch(label) for label in labels)
        or not _TLD.fullmatch(labels[-1])
    ):
        raise ValueError("not a plain email address")
    if getaddresses([addr]) != [("", addr)]:  # the mail library must read the same one address
        raise ValueError("not a plain email address")
    return addr
