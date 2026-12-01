"""Route modules. Each defines ``router``; ``web.app.include_routes`` finds them all.

Rules for a route module (see docs/FRONTEND.md):
- state changes are POST and go through a Phase 2 service; never write ``unit.stage``;
- model work is enqueued as a job, never called in the request;
- unit-scoped ids are looked up with ``deps.owned`` (404 outside the unit);
- add the module's routes to the access matrix in ``tests/web/access_rows_<area>.py``.
"""
