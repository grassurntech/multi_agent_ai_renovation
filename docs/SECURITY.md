# Security

## Threat model
- **Public repository.** Anything committed is public; a leaked key or personal detail cannot be recalled.
- **Untrusted uploads.** Inventory and labor CSVs are admin uploads but treated as hostile: text cells starting with `= + - @` or containing control characters are refused (spreadsheet formula injection), sizes are capped (300-char cells, 200 columns, 20,000 rows, 500 errors), and parse failures become row errors.
- **Untrusted media.** Photos and videos are typed by magic bytes only (never the filename), size-capped (50 MB photo, 500 MB video, 100 per upload) and pixel-capped (80 MP, decompression bombs refused). Photos are re-encoded from pixels, so EXIF/GPS and other metadata are dropped; videos are remuxed with `-map_metadata -1`. Storage keys are generated and path-checked. ffmpeg runs with an argument list and a timeout, never a shell.
- **Prompt injection.** Text inside photos, videos, notes and descriptions is data, not instructions (`SAFETY_PREAMBLE` on every agent). Agents have no tools, and every answer is reconciled against the records, so injected text can at worst change a judgement: it cannot move a stage, store money or store a foreign id ([tool-free-agents.md](design-docs/tool-free-agents.md)). Untrusted text is put on one line with `|` column separators removed before it reaches a model.
- **Untrusted model output.** Agent output is validated and reconciled against records, guards fail closed, and errors are `ValueError`/`TypeError` with bounded messages.

## Secrets handling
- Never commit secrets; use environment variables / a secrets manager. `.env` is git-ignored; `.env.example` holds placeholders only, and nothing loads `.env` automatically.
- gitleaks runs as a pre-commit hook (`.pre-commit-config.yaml`) and over full history in CI (checksum-verified download, actions pinned by SHA).
- `tests/test_repo_hygiene.py` fails the build on a non-`example.com` email or a key-shaped string in any tracked file, and on a commit-author email outside the allowed list (GitHub `noreply`, `example.com`, the project's own domain).
- Vulnerabilities are reported via GitHub private vulnerability reporting (`SECURITY.md` at the repo root); no contact emails in the repo.

## Dependencies
- `litellm` is optional (`providers` extra) and pinned `>=1.84,!=1.82.7,!=1.82.8`: those two versions contained unauthorized code (Google ADK advisory, March 2026). Don't loosen the pin. A model name containing `/` is routed through LiteLLM.
- `google-adk>=2.15,<3`.

## AuthN / AuthZ
Phase 3 adds accounts and sessions. The services already enforce role rules: only an asset manager decides a scope or change request and never their own; only the unit's PM signs POs and records costs; the QA reviewer can't be the unit's PM or whoever marked the work complete.

## Known risks
- Video metadata stripping copies every video stream: attached cover pictures and extra tracks (and MJPEG frames) keep their EXIF, possibly GPS (TD-018).
- H.264 SEI user data survives the stream copy (TD-009).
- A field label typed inside a description (e.g. "installed: …") still reaches the QA model as text (TD-019).
- Formula-like text hidden behind invisible characters passes the CSV guard; any export must still escape cells (TD-001).
