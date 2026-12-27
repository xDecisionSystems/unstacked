# LOG.md

A running log of changes made by AI coding agents in this repo, so Claude
Code and Codex (and human reviewers) can see what the other did — even
between commits. See [AGENTS.md](AGENTS.md) for the logging rules.

Newest entry at the top. Only the most recent **15** entries are kept —
when a new entry would make 16, the oldest entry is deleted, regardless of
how long any entry is.

---

## 2026-12-26 21:16 UTC — Claude Code

Widget source pages have an `include_in_menu` option (checkbox "Include in menu", API, default false); only ticked widgets are in the public header menu. Admins choose widgets / books / both (Home front matter `public_menu`, `/api/admin/public-site/menu`). Fenced code is coloured at build/render time with Pygments on the public site and in the wiki page view.

Files: app/card_data.py, app/content.py, app/ai_service.py, app/ai_api.py, app/admin_api.py, app/web.py, app/render.py, app/code_highlight.py, app/static/code.css, app/public_widgets.py, app/public_theme/main.html, app/templates/, pyproject.toml, uv.lock, tests/, README.md, LOG.md

## 2026-12-26 20:38 UTC — Claude Code

Widget source pages can set `link_name` (API, page editor, validated); the public site's header menu is built from those names and links to each widget's section, replacing the book menu when any is set.

Files: app/card_data.py, app/content.py, app/ai_service.py, app/ai_api.py, app/web.py, app/templates/editor.html, app/public_widgets.py, app/public_theme/, app/public_assets/menu.js, tests/test_public_widgets.py, tests/test_card_sources.py, README.md, LOG.md

## 2026-12-26 20:23 UTC — Claude Code

The public site now renders the Home widgets as anchored sections, filtered for an anonymous visitor (private, draft or missing targets are dropped), with shipped CSS/JS; the theme's CDN highlight.js is off in the public build.

Files: app/public_widgets.py, app/public_hook.py, app/public_site.py, app/templates/public/widgets.html, app/public_assets/widgets.css, app/static/widget_filters.js, app/render.py, app/home_widgets.py, tests/test_public_widgets.py, README.md, LOG.md

## 2026-12-26 20:11 UTC — Claude Code

Card widget sources can now be authored: GET/PUT /api/ai/widget-sources/{path}, `widget`/`cards` on page create, and a "Card widget data" editor field, all using the renderer's validation (app/card_data.py). A widget keeps the `source` it names instead of being overwritten; generated sources holding card data are no longer pruned; GET /api/ai/content/index.md returns Home; README documents the format.

Files: app/card_data.py, app/home_widgets.py, app/content.py, app/ai_service.py, app/ai_api.py, app/web.py, app/templates/editor.html, app/templates/home_editor.html, app/templates/_widget_editor.html, app/static/widget_editor.js, tests/test_card_sources.py, tests/test_home_widgets.py, README.md, LOG.md

## 2026-10-03 07:42 UTC — Claude Code

Generated SSH deploy keys can now be deleted: DELETE /api/admin/backup/deploy-key and DELETE /api/admin/public-site/pages/deploy-key (409 while the linked target uses the key — unlink first), with "Delete deploy key" buttons beside Generate in both forms. Tests added.

Files: app/backup_config.py, app/admin_api.py, app/templates/admin.html, tests/test_backup_config.py, tests/test_pages_publish.py, LOG.md

## 2026-10-03 07:27 UTC — Claude Code

Buttons in the new backup/Pages action rows rendered touching: /static was cache-busted with the commit, which is "unknown" without SOURCE_COMMIT, so browsers kept stale style.css lacking the new rules. Static URLs (CSS and JS) now use a content hash of app/static (app.state.asset_version); action-row buttons also have whitespace between them so they never touch even without CSS, and the gap is 12px.

Files: app/main.py, app/templates/*.html (static ?v=), app/templates/admin.html, app/static/style.css, tests/test_web.py, LOG.md

## 2026-10-03 07:11 UTC — Claude Code

Added optional GitHub Pages publication of the filtered public site (new app/pages_publish.py; admin API under /api/admin/public-site/pages; UI in Settings → Public website). Own deploy key/known_hosts/config in data/, fast-forward-only push to a configurable branch (default gh-pages) with .nojekyll and optional CNAME; triggered after each successful public build via PublicSiteBuilder.on_published. Also fixed a pre-existing Docker bug: the shared public-site volume was seeded root-owned from the nginx image so the app (UID 999) could never build the public site — pinned app UID/GID 999 and made the nginx image ship an empty UID-999 html dir; README has a one-time repair command for existing volumes.

Files: app/pages_publish.py, app/admin_api.py, app/public_site.py, app/public_site_runtime.py, app/backup_config.py, app/templates/admin.html, app/static/style.css, tests/test_pages_publish.py, Dockerfile, deploy/public.Dockerfile, README.md, LOG.md

## 2026-10-03 06:53 UTC — Claude Code

Redesigned the Git backup form (user found it ugly): labelled URL field, SSH/HTTPS toggle that shows only the relevant fields (auto-switches from the URL), numbered SSH steps, public key in a copyable monospace box, key path tucked under "Use an existing key file", fingerprint in monospace, and one action row. Submit nulls the inactive mode's credentials.

Files: app/templates/admin.html, app/static/style.css, LOG.md

## 2026-10-03 06:21 UTC — Claude Code

Git backup form now supports SSH/GitHub deploy keys: URL field accepts git@ URLs, SSH key path + fingerprint check fields added (the JS existed but the form lacked them), and new GET/POST /api/admin/backup/deploy-key generates an ed25519 key in data/ and returns only the public half (replace needs explicit confirm). Test added.

Files: app/backup_config.py, app/admin_api.py, app/templates/admin.html, tests/test_backup_config.py, LOG.md

## 2026-10-03 06:02 UTC — Claude Code

Docker image now runs `python -m app.bootstrap` before uvicorn so a fresh deploy gets `admin`/`admin` (forced password change) without a manual step; README updated.

Files: Dockerfile, README.md, LOG.md

## 2026-09-23 18:10 UTC — Claude Code
Fixed every uploaded image (page images and page-card images) rendering
broken in the browser: `GET /assets/...` depended on the bearer-only
`get_rate_limited_ai_user`, but a plain `<img src>` sends only the session
cookie, so browsers always got 401. Added an `_asset_viewer` dependency that
takes a bearer token when present (keeping the AI rate limit) and otherwise
the session cookie via `require_normal_web_user`; book ACLs still decide
access and unauthenticated requests still get 401.

Tests: Ruff passes; `tests/test_assets.py` passes, including a new
browser-session test. Full suite: only the mkdocs-dependent
`test_public_site.py` failures, which need the `mkdocs` executable on PATH.
- Files: `app/ai_api.py`, `tests/test_assets.py`, `LOG.md`

## 2026-09-16 06:09 UTC — Claude Code
Fixed a real vulnerability the user spotted by asking the right question:
`clear-inactive` deleting a revoked `ApiToken` row could resurrect that
token, since `get_current_user`'s revocation check only fires when a row
still exists, and individual revoke deliberately never bumps the account's
`api_token_generation` (that's what keeps it from logging out every other
token). Added a `generation` column recorded at issuance; both
clear-inactive endpoints now only delete a row once it is provably inert on
its own -- expired, or superseded by a later generation bump -- never one
that was merely individually revoked.

Tests: Ruff and full pytest suite pass (same pre-existing mkdocs-dependent
failures as before); rewrote the clear-inactive tests to prove the fix
(a revoked-but-unexpired row survives clearing and the token it describes
stays rejected; a generation-superseded row is removed).
- Files: `app/admin_api.py`, `app/ai_api.py`, `app/models.py`,
  `app/migrations/versions/20260916_0005_api_token_generation.py`,
  `tests/test_admin_api.py`, `tests/test_ai_api.py`, `LOG.md`

## 2026-09-16 05:58 UTC — Claude Code
Removed the "Revoke every token for one account" dropdown form from the
Settings token panel: the per-token trash-can icons plus the "My tokens"
and "All tokens (every user)" heading actions already cover every case it
handled, per the user's observation that it was now redundant. The
underlying `/api/auth/tokens/revoke` endpoint is untouched -- the "My
tokens" heading action still calls it for the caller's own account.

Tests: Focused admin-console/token tests pass.
- Files: `app/templates/admin.html`, `LOG.md`

## 2026-09-16 05:52 UTC — Claude Code
Added a "clear" action (distinct X-in-circle icon, next to the existing
revoke trash-can) beside "My tokens" and "All tokens (every user)" that
permanently deletes already-revoked or expired `api_token` rows -- pure
housekeeping, never touches an active token. New endpoints
`POST /api/auth/tokens/clear-inactive` (self, in `ai_api.py`) and
`POST /api/admin/tokens/clear-inactive` (every user, admin-only, in
`admin_api.py`), each returning how many rows were removed.

Tests: Ruff and full pytest suite pass (same pre-existing mkdocs-dependent
failures as before).
- Files: `app/admin_api.py`, `app/ai_api.py`, `app/templates/admin.html`,
  `tests/test_admin_api.py`, `tests/test_ai_api.py`, `LOG.md`

## 2026-09-16 04:58 UTC — Claude Code
Replaced the token tables' text "Revoke" buttons with a trash-can icon
(reusing the existing group-delete SVG, generalized into a shared
`.icon-delete` class), and added the same icon next to the "My tokens" and
"All tokens (every user)" headings to revoke everything in that scope at
once. The latter needed a new admin-only `POST /api/admin/tokens/revoke-all`
endpoint -- there was previously no way to revoke literally every token for
every user in one action, only one account at a time.

Tests: Ruff and full pytest suite pass (same pre-existing mkdocs-dependent
failures as before).
- Files: `app/admin_api.py`, `app/static/style.css`,
  `app/templates/admin.html`, `tests/test_admin_api.py`, `LOG.md`
