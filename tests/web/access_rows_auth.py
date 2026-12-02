"""Access-matrix rows for ``web/routes/auth.py``."""

from access_matrix import ANY_USER, PUBLIC, Row

ROWS: list[Row] = [
    Row("GET", "/healthz", PUBLIC, ok=frozenset({200})),
    Row("GET", "/login", PUBLIC, ok=frozenset({200})),
    Row(
        "POST",
        "/login",
        PUBLIC,
        ok=frozenset({401}),
        data={"email": "nobody@example.com", "password": "not the password"},
    ),
    Row("POST", "/logout", ANY_USER, ok=frozenset({303})),
]
