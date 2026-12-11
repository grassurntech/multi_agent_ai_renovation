# Security

## Threat model
- **Public repository.** Anything committed is public; a leaked key or personal detail cannot be recalled.
- **Untrusted uploads.** Inventory and labor CSVs are admin uploads but treated as hostile: text cells that start like a formula (`=`, or `+`, `-`, `@` followed by something a spreadsheet could run) or contain control characters are refused (spreadsheet formula injection), sizes are capped (300-char cells, 200 columns, 20,000 rows, 500 errors), and parse failures become row errors.
- **Untrusted media.** Photos and videos are typed by magic bytes only (never the filename), size-capped while streaming (50 MB photo, 500 MB video, 100 per upload, 200 per unit and phase) and pixel-capped (80 MP, decompression bombs refused). Photos are re-encoded from pixels, so EXIF/GPS and other metadata are dropped (the ICC profile is kept). Videos are remuxed keeping only the first real video and audio stream, without metadata or H.264 SEI; MJPEG is refused. Storage keys are generated and path-checked. ffmpeg runs with an argument list, a pinned input format and protocol, and a timeout, never a shell. Once a unit is ready to lease it takes no more media.
- **Untrusted text on screen and on export.** Autoescape on every template, no `|safe` and no inline script (the CSP forbids it); PDFs draw text and never parse markup; every CSV cell is neutralised against formulas.
- **Prompt injection.** Text inside photos, videos, notes and descriptions is data, not instructions (`SAFETY_PREAMBLE` on every agent). Agents have no tools, and every answer is reconciled against the records, so injected text can at worst change a judgement: it cannot move a stage, store money or store a foreign id ([tool-free-agents.md](design-docs/tool-free-agents.md)). Untrusted text is put on one line with `|` column separators removed before it reaches a model. Line descriptions typed on the plan page reach the QA agent that way, with amounts masked, and never the Planner. The one free model paragraph that leaves the app, the daily highlights, is filtered by code: sentences with links, addresses or figures not in the facts are dropped.
- **The "not being renovated" note** (up to 500 characters, typed by a field inspector or PM) goes to the Assessor as one line of data in its message, never in its instruction and never to another agent. The model only marks what the note covers; code leaves marked findings out where they stay visible, and never a `safety` or `system_level` one. Accepted: with a note present, a note or text in a photo could still sway which findings are marked, reported or how severe they are called. The same people may already remove any issue by hand.
- **Untrusted model output.** Agent output is validated and reconciled against records, guards fail closed, and errors are `ValueError`/`TypeError` with bounded messages.

## Secrets handling
- Never commit secrets; use environment variables / a secrets manager. `.env` is git-ignored; `.env.example` holds placeholders only, and nothing loads `.env` automatically.
- gitleaks runs as a pre-commit hook (`.pre-commit-config.yaml`) and over full history in CI (checksum-verified download, actions pinned by SHA).
- `tests/test_repo_hygiene.py` fails the build on an email outside the reserved example domains or a key-shaped string in any tracked file, and, in the upstream repository, on a commit-author email outside the allowed list (GitHub `noreply`, `example.com`, the project's own domain).
- `.gitleaksignore` lists, by exact finding, made-up test values the scan may skip; read the value before adding a line. Entries name a commit, so squashing or rebasing that commit brings the finding back.
- A start-up settings error prints variable names and reasons, never values. The admin settings page masks secrets.
- Vulnerabilities are reported via GitHub private vulnerability reporting (`SECURITY.md` at the repo root); no contact emails in the repo.

## Dependencies
- `litellm` is optional (`providers` extra) and pinned `>=1.84,!=1.82.7,!=1.82.8`: those two versions contained unauthorized code (Google ADK advisory, March 2026). Don't loosen the pin. A model name containing `/` is routed through LiteLLM.
- `google-adk>=2.15,<3`.

## AuthN / AuthZ
- **Accounts.** Built in; scrypt hashes; passwords 12–256 characters. New addresses must pass one strict rule (`emailaddr.py`), checked again before send, so a crafted address can't add a recipient. Sign-in and password reset look accounts up more loosely, so older accounts are not locked out.
- **Lockout.** 5 attempts, then 15 minutes, per account. Each attempt is counted and committed before the password check, so parallel guesses can't slip past, and every path runs a password check, whether or not the account exists.
- **Sessions.** Signed cookie (HttpOnly, SameSite=Lax, Secure in prod), 12 h; a password change, deactivation or logout ends all of a user's sessions. Prod refuses a placeholder or short `RENO_SECRET_KEY`. Dev replaces a blank or placeholder key with a random one per process, and `reno-web` listens on loopback unless `RENO_WEB_HOST` or prod says otherwise.
- **Requests.** Every state change is a POST with the session's CSRF token; every response carries a CSP, `nosniff` and a referrer policy.
- **Authorisation.** Checked in the route and again in the service (`set_expected_delivery`, `create_user`, `set_password` and `reference_history` rely on the route alone). Ids are looked up through their unit (404 outside it). Roles don't imply each other, and the last active admin can't be removed.
- **Which units.** One rule (`services/access.py`) behind every page, list, file and download: admins see all units; a PM, inspector or QA reviewer those that name them while they are active and hold the role; an asset manager those with a pending approval or one they decided themselves; leasing the finished-work photos of ready units. Anything else answers 404, after the role check. Acting also needs the matching place on the unit ([unit-assignment.md](design-docs/unit-assignment.md)).
- **Separation of duties.** An asset manager never decides their own request; only the unit's PM signs POs and records costs; the QA reviewer can't be the unit's PM, whoever completed the work, or anyone who acted as PM on the unit. The unit's inspector may also be its reviewer (accepted).
- **Editing a scope.** Only the unit's PM while it is planned, and an active asset manager (never on their own request) while it waits for their decision. Money is recomputed by code, never taken from the form, and every change is logged with old and new values. A decision carries a fingerprint of the scope the page showed and is refused if the scope has changed.
- **Unit budget.** It can only tighten auto-approval (the lower of it and the company limit). After the first submit the PM can only lower it, so a scope sent back as over budget can't return auto-approved.
- **Unit dates.** Only the unit's PM sets the ready-to-lease date. The move-in date is the PM's, or leasing's and an admin's while the unit is ready to lease; only leasing or an admin marks it leased. Every change is logged with the old and new date.
- **Vendors and commissions.** PMs and admins add and edit vendors, admins deactivate them. Only the unit's PM commissions, changes, cancels or invoices a vendor's work, while it is approved or in progress. A quote over plan is decided by an active asset manager who didn't ask for it, who is shown what approving does to the budget; a decision on a changed figure is refused. Ids are looked up through the unit.
- **Leasing** sees only after photos of units that are ready to lease, and can change only their move-in date and leased mark.

## Known risks
- Anyone who knows an address can keep that account locked; there is no per-IP limit (TD-024).
- The daily highlights, and the QA report summary, can still carry text steered by an upload (TD-020, TD-023).
- No HSTS; the no-JS upload forms put the CSRF token in the URL; photos stay in a browser cache for an hour after sign-out (TD-024).
- A field label or instruction inside a photo, or wording in a typed line description, can still sway a model's judgement; code bounds what it can change, not whether the judgement is right.
- A unit's PM sees the email of inspectors who share a name. Names that only look alike get no email, and may carry text-direction characters (TD-033).
- A person taken off a unit can still see media their browser cached, for up to an hour; a request already running completes. Issue and upload services rely on the route for the assignment check (TD-034).
- Not verified on real services: PostgreSQL locking, ffmpeg stripping outside CI, real SMTP, GCS and models.
