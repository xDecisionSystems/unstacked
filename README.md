# unstacked

A file-based alternative to [BookStack](https://www.bookstackapp.com/).

Instead of storing books/chapters/pages in a database, `unstacked` keeps
them as plain markdown files in a git repo, laid out exactly the way
[mkdocs](https://www.mkdocs.org/) expects. Worst case, if the app and its
database disappear entirely, the content repo carries its build dependency
manifest and can be built into a working static site on its own.

A small database is still used, but only for users, groups, and
permissions — never for content.

## Key ideas

- **Content = files, not rows.** Books → folders, chapters → subfolders,
  pages → `.md` files under `content/docs/`, with a real `mkdocs.yml` next
  to them.
- **History = git, not a revisions table.** Every save is a commit in the
  local content repository. Off-site backup is optional: a private git remote
  is built in, while volume snapshots, rsync, or S3 sync work independently.
- **Database = users/groups/permissions only.** Groups are granted
  read/write access to specific chapters/pages via path-based rules.
- **AI-ready API.** Search and page-read are exposed through a shared module
  reused by the web app and a bearer-authenticated REST/OpenAPI surface — all
  filtered by the same permissions.
- **Public site is separately filtered.** The optional public webroot contains
  only explicitly public, non-draft books and pages. It is distinct from the
  private full MkDocs recovery export, which contains every non-draft page.

## Status

The application has a browser wiki for reading, editing, history/restore, and
basic administration, alongside the authenticated REST API. Every content
mutation is committed to the nested content Git repository as the acting user.
The browser administration screen is still being expanded; the API/OpenAPI
surface remains the complete operator interface for administration and backup
operations.

See [plans/plan_initial.md](plans/plan_initial.md) for the full architecture
and phased build plan, and [AGENTS.md](AGENTS.md) for contributor rules.

## Development setup

Python 3.10 or newer is required (the maintained navigation plugin requires
it). With `uv` installed:

```bash
uv sync --extra dev
uv run ruff check .
uv run pytest
```

Copy `.env.example` to `.env`, replace the API signing secret, then create the
initial admin and content repository:

```bash
uv run unstacked-bootstrap
uv run uvicorn --factory app.main:create_app
```

Bootstrap takes no arguments: it always creates exactly one initial
administrator, `admin` / `admin`, and forces a password change on first
login before that account can access content or issue an API token. Clients
subsequently exchange the (changed) password at `POST /api/auth/token`.
Re-running bootstrap is safe — if any user already exists, it leaves them
unchanged and does nothing.

## Public and management sites

Compose runs two loopback-only services intended for hostname-based reverse
proxying:

| Address | Local destination | Purpose |
|---|---:|---|
| `public.example.org` | `127.0.0.1:8081` | read-only, filtered static site |
| `manage.example.org` | `127.0.0.1:8001` | full Unstacked management app |

Point two Nginx Proxy Manager **Proxy Hosts** at these destinations. Users
reach both through ordinary HTTPS port 443; the different local ports are not
internet-facing. If Nginx Proxy Manager runs in Docker rather than on the host,
attach it and these services to a shared Docker network and proxy to the
service names (`public:8080` and `app:8000`) instead of loopback addresses.

If the reverse proxy instead runs on a *different* machine — for example,
reached only over a private mesh network like Tailscale rather than sharing
this Docker host — `127.0.0.1` is unreachable from it and every request will
502. Set `UNSTACKED_PUBLIC_BIND_ADDRESS` and/or `UNSTACKED_MANAGEMENT_BIND_ADDRESS`
to this host's address on that private network (e.g. its Tailscale IP) so the
port is published there instead. Never set either to `0.0.0.0`: that binds
every interface, including any public one this host has, undoing the "not
reachable from the Internet" protection loopback binding exists for.

The public service mounts only the generated `public-site` volume read-only.
It cannot reach the database, Git checkout, API signing secret, backup
credentials, editors, or management routes. The management app remains the
only writer and keeps the existing Unstacked login and ACL process unchanged.

Marking a book or Home public queues a filtered MkDocs build. A failed build
keeps the previous public site live. Content linking to omitted private
Markdown fails publication rather than leaking the target path in public HTML.

**Home widgets on the public site.** When Home is public, its widgets appear
below the page text as sections, in widget order. Each section's anchor comes
from the widget id (widget `hiring` is `#hiring`), so it stays the same when the
heading changes; a heading in the Home text with the same anchor is renamed to
`hiring-text`. The visitor is anonymous, so only public books count:

- a widget whose source page is not in a public book is left out, as is one
  that cannot be read or has invalid data (the wiki's Home shows the error);
- a card or featured item whose `target` is private, draft or missing is left
  out entirely, including its title and text;
- a Markdown link to private content inside a widget fails the build, as it
  does in a page;
- a draft source page still renders (sources are normally draft helper pages).

**Header menu.** A widget is listed in the public header menu only when its
source page's front matter says so. For the hiring widget:

```yaml
include_in_menu: true   # true or false; absent means false
link_name: Join xDS     # optional label, at most 40 characters
```

The entry reads "Join xDS" and links to `#hiring`, the section named after the
widget id. Without `link_name` the label is the widget's title (for a text
widget, its source page's title), so renaming the heading or the label never
changes the address. Entries follow widget order. Widgets with no source page
(`featured`, `horizontal-rule`) and widgets left out of the public site have no
entry. Set the option with the **Include in menu** checkbox in the source
page's editor, or send `include_in_menu` (and `link_name`; an empty string
removes it) to `PUT /api/ai/widget-sources/<path>`. Omitted values are kept, and
a text source takes them without `cards`. Changing them needs write access to
that source page (for Home's generated sources, to Home). A `link_name` alone
no longer lists a widget: add `include_in_menu: true`.

**Which menu the header shows** is an admin setting, under Settings → Public
website → Header menu, or `GET`/`PUT /api/admin/public-site/menu` with
`{"mode": "..."}`. It is stored as `public_menu` in Home's front matter, and
saving it rebuilds the public site.

| Mode | Header |
|---|---|
| `widgets` (default) | the widget menu; the theme's book menu while no widget is included |
| `books` | the theme's book menu only |
| `both` | the widget menu first, then the book menu |

The home page drops Previous/Next whenever the widget menu shows. The widget
menu and the setting work with the default `mkdocs` theme and the lab theme.

**Lab theme.** An optional look for the public site, suited to a research lab:
a plain header with menu, a light/dark/auto switch (remembered in the browser;
light without scripts), search, cards with filter buttons, and a footer. It is
off unless an admin picks it, under Settings → Appearance → Public website, or
with `PUT /api/admin/branding`. Saving rebuilds the public site.

```json
{"name": "Example Lab", "public_theme": "lab", "subtitle": "",
 "footer_text": "University of Example",
 "links": [{"label": "GitHub", "url": "https://github.com/example"}]}
```

| Setting | Where the lab theme shows it |
|---|---|
| Branding name | header and browser title |
| Branding logo | browser tab icon |
| `subtitle` (optional, 200) | under the name, and the page description |
| `footer_text` (optional, 500) | footer; no footer if empty |
| `links` (at most 8; `http`, `https`, `mailto`) | end of the header menu |
| Colour palette's **accent** | links, buttons and card edges; lightened or darkened as needed to stay readable. The other palette colours only affect the wiki |

Omitted values are kept; send `""` or `[]` to clear one. `"public_theme":
"default"` switches back. The theme replaces the one named in `mkdocs.yml` for
the public build only; the exported MkDocs project is unaffected.

Page layout follows ordinary Markdown:

- Home: a picture at the top, with the lines right under it that start with a
  link, becomes a side column. `###` heading and list pairs that follow each
  other sit side by side. Each `##` heading starts a section.
- Other pages: the title is the heading, tags are listed, and a last block that
  follows a `---` rule and starts with a picture becomes an author card.

Lab pages carry a Content-Security-Policy that makes the browser refuse anything
from another server, so **images, videos or frames hosted elsewhere do not
show**: upload them as assets. Ordinary links to other sites work.

**Code colouring.** Fenced code blocks that name a language are coloured when
the page is rendered (Pygments), in the wiki's page view and on the public site.
The stylesheet ships with the app, so nothing is loaded from another server. If
`mkdocs.yml` already configures `codehilite` or `pymdownx.highlight` /
`superfences`, that configuration is used instead.

The filter buttons come from a small script shipped with the site; without
script they are hidden and every card shows. The public build turns off the
theme's own highlighter, which would load from a third-party CDN.

Optionally, each successful public build can also be pushed to a GitHub Pages
repository (Settings → Public website → Publish to GitHub Pages, or
`GET`/`PUT`/`DELETE /api/admin/public-site/pages`). Only the filtered public
HTML is pushed, with a `.nojekyll` file and an optional `CNAME`. Use a
different repository from Git sync, which carries all content including drafts.
The Pages target has its own app-generated SSH deploy key and a pinned host
key, and it pushes fast-forward only, never with force. In GitHub, set the
repository's Pages source to "Deploy from a branch" on the configured branch
(default `gh-pages`, root folder). A failed push never fails the local build.

Deployments created before the shared volume's ownership fix have a root-owned
`public-site` volume, and the public site never builds there. Repair it once,
without deleting any data:

```bash
docker compose -f docker-compose.yaml run --rm --no-deps -u root app \
  sh -c 'find /app/public-site -mindepth 1 -maxdepth 1 ! -name site -exec rm -rf {} + ; chown -R unstacked:unstacked /app/public-site'
```

## Local Docker deployment

Docker Compose runs the API with two named volumes: `data` holds the SQLite
database and lock, while `content` holds the independent Git/MkDocs content
repository. Generate a production signing secret, then start it with:

```bash
export UNSTACKED_API_TOKEN_SECRET="$(python -c 'import secrets; print(secrets.token_urlsafe(48))')"
docker compose -f docker-compose.yaml up --build -d
curl http://127.0.0.1:8001/healthz
curl http://127.0.0.1:8081/
```

The container runs bootstrap on every start, which creates the one initial
administrator as `admin:admin` on an empty database (and does nothing otherwise). Its first
login is restricted to changing that default password; it cannot access content
or issue API tokens until the change succeeds.
The Compose configuration uses production mode, so it refuses to start without
the signing secret. Do not use `docker compose -f docker-compose.yaml down -v`
unless you intend to delete both the database and wiki content volumes.

The same `Dockerfile` is suitable for a Coolify Dockerfile deployment. Mount
persistent storage at `/app/data` and `/app/content`, expose container port
`8000`, set the production variables above, and configure one application
replica. Local disk remains complete application state. Optionally configure a
private git remote through the admin backup API, and independently snapshot
both volumes so the SQLite users/permissions database is protected too.

## Operating the service

### Upgrade and deploy

Keep both persistent directories before changing versions: `content/` is the
independent Git/MkDocs repository, and `data/` contains `app.db`, the content
lock, runtime backup configuration, and local secrets. For a source checkout,
fetch the intended revision, run `uv sync --extra dev`, then run `uv run ruff
check .` and `uv run pytest` before restarting the service. For Compose, pull
the intended source revision and use `docker compose -f docker-compose.yaml up
--build -d`; the application initializes its schema and content repository on
startup. Confirm `GET /healthz` before retiring the previous deployment.

Do not replace or discard persistent `content/` or `data/` as part of an
upgrade. Take a filesystem/platform snapshot first, and retain it until the
new instance is healthy. A Git remote is useful for content history, but it
does not contain the user and permission database.

### Rotate the signing secret

`UNSTACKED_API_TOKEN_SECRET` signs both API bearer tokens and browser sessions.
Generate a new random value of at least 32 bytes, update the production secret
in the deployment environment, and restart all application processes together.
For example:

```bash
python -c "import secrets; print(secrets.token_urlsafe(48))"
```

Rotation immediately invalidates existing browser sessions and bearer tokens;
users must sign in again and automation must obtain new tokens. Keep the old
secret only long enough to roll back a failed deployment, and never place it in
Git, a content remote, or an exported site. In development, when the variable
is unset, the application persists its generated secret at
`data/api_token_secret`; replacing or deleting that file has the same
invalidate-every-session-and-token effect.

### Permission model

Content permissions belong to groups and are path-prefix rules under `docs/`.
They are segment-aware: a rule for `handbook` matches `handbook/intro`, not
`handbook-old`. Access is default-deny. Among matching rules, the deepest path
wins; if several rules are equally specific, an explicit deny wins. Write is
never granted without read. Administrators bypass content ACLs, while inactive
accounts have no access.

Unreadable content is intentionally presented as missing rather than forbidden.
Navigation may show an ancestor only to reach a readable descendant; that does
not grant access to the ancestor's page. Create requires write access to its
parent; moving, renaming, and deleting content is additionally protected from
stranding exact or descendant permission rules, so an administrator must review
those grants first.

### API tokens and revocation

Bearer tokens are short-lived signed credentials; they are shown only when
issued and are not stored as token rows. A user can revoke all of their own
tokens, and an administrator can revoke all tokens for any user, through
`POST /api/auth/tokens/revoke`. This is intentionally account-wide revocation:
there is no per-token name, listing, or selective revocation. Password resets,
forced password changes, account deactivation, and signing-secret rotation also
invalidate affected credentials.

### Backup and guarded restore

Git synchronization is optional. The built-in Git target is any **private**
Git remote and synchronizes the complete `content/` repository, including
drafts and without per-user ACL filtering. Configure it as an administrator with
`GET`/`PUT`/`DELETE /api/admin/backup/config`; saving validates remote access
with a remote listing and a dry-run push before persisting the setting. A
supplied inline token is stored in an owner-only file under `data/` and is not
returned by the API. A saved runtime setting takes precedence over environment
settings; clearing it writes a tombstone, so an old environment value does not
silently reactivate backup after restart.

Use `POST /api/admin/backup/now` for an immediate non-force push. To restore,
use `POST /api/admin/backup/restore`. An empty destination is cloned and a
clean checkout that is behind is fast-forwarded. If local content is dirty,
ahead, or divergent, the first call creates and verifies a complete recovery
copy outside the target and returns a one-time confirmation ID. Submit that ID
in a second restore request to replace the checkout. Restore never silently
overwrites local work and never force-pushes. Keep the recovery copy until the
restored instance has been checked.

For a server backup rather than repository synchronization, configure the
separate SSH archive destination at `/api/admin/ssh-archive/config`. It sends
a private ZIP over SSH containing the full MkDocs source tree plus users,
groups, permissions, home features, branding, and theme settings. Import it
through `/api/admin/ssh-archive/restore/prepare` and confirm the one-time
restore ID to reconstruct the workspace. Archive transport credentials, SMTP
passwords, API signing secrets, and active sessions are deliberately excluded;
restoring also revokes prior browser/API credentials.

### Exports and disaster recovery

`GET /api/ai/export` is an ACL-filtered ZIP for the authenticated caller.
This is different from the administrator's static MkDocs export: that export
contains every non-draft page and has **no runtime ACL**. Treat that full
export, its build artifacts, and content Git remotes as private recovery
artifacts. The separately deployed public site is filtered from explicit
public flags before it is built, but it is still deliberately read-only.

If the application or database is lost, recover the wiki by restoring the
**entire** `content/` directory (not only `content/docs/`) and running its own
MkDocs build instructions. That restores non-draft content and Git history
without any application code. To restore users, groups, permissions, runtime
backup settings, and locally managed secrets, securely restore `data/` as well,
including `data/app.db`. If `data/` was not backed up, bootstrap a new admin
and recreate access control; do not assume the content Git remote contains it.

## AI content API

All `/api/ai/*` routes require `Authorization: Bearer <token>`.

| Method | Route | Purpose |
|---|---|---|
| `GET` | `/api/ai/tree` | List the ACL-filtered book/chapter/page tree. |
| `GET` | `/api/ai/content/{path}` | Return page metadata and Markdown; add `?download=true` for the raw `.md` file. |
| `GET` | `/api/ai/export` | Download an ACL-filtered ZIP of readable Markdown pages. |
| `POST` | `/api/ai/books` | Create a book (admin only). |
| `POST` | `/api/ai/books/{book}/chapters` | Create a chapter (admin only). |
| `POST` | `/api/ai/books/{book}/pages` | Create a page directly in a book. |
| `POST` | `/api/ai/books/{book}/chapters/{chapter}/pages` | Create a page in a chapter. |
| `POST` | `/api/ai/books/{book}/assets` | Upload one image (multipart `file`); requires write access to the book. |
| `GET` | `/api/ai/books/{book}/assets` | List the book's assets. |
| `DELETE` | `/api/ai/books/{book}/assets/{filename}` | Delete one asset. |
| `GET` | `/assets/{path}` | Serve one asset for the live app, `nosniff` and `inline`. |

Interactive request/response schemas are available at `/docs` while the app
is running.

### Assets

Uploads land in `content/docs/assets/<book>/` and are committed like any other
content change. What a file *is* comes from its own signature, never from its
name or declared `Content-Type`: only PNG, JPEG, GIF and WebP are accepted, and
each is parsed end to end, so a file with a second payload appended to it is
rejected rather than stored. SVG and every other scriptable or executable
format is refused by design. The submitted filename is slugified the same way a
page slug is, and the stored extension is rewritten to match the real format.

Reference an asset from Markdown with a **relative** link so the same page works
in the running app and in a standalone `mkdocs build`:

```markdown
![Logo](../assets/my-book/logo.png)          <!-- from a page in the book -->
![Logo](../../assets/my-book/logo.png)       <!-- from a page in a chapter -->
```

A static build serves the file straight from the built site; `/assets/{path}`
exists only for the live, permission-checked app, where an asset inherits the
ACL of the book that owns it.

### Card widgets and their source pages

A `data-cards` or `switching-cards` widget reads everything it shows from the
**front matter** of one Markdown page, its *source*: `widget` (the heading,
introduction and filter buttons) and `cards`. The page body is not read.

| Key | Fields |
| --- | --- |
| `widget` (optional) | `title`, `text` (Markdown), `continuous_scroll` (`true`/`false`, see below), `filters`: at most 20 of `{id, label}`; ids are unique letters, numbers, `-` or `_` |
| `cards` (required, at most 100) | `title` (required); optional `text` (Markdown), `label`, `date`, `url` (`http`/`https`), `target` (a book `website` or page `website/opening.md`), `filters` (ids from `widget.filters`) |

A `switching-cards` widget shows its cards in one row. When they do not fit,
the row scrolls and small left and right arrows appear (`data-cards` keeps its
grid). With `continuous_scroll: true` under `widget`, the row also moves by
itself, round and round. It waits while the pointer or keyboard focus is on a
card, stops for good once the reader uses an arrow or swipes, and does not move
for readers who ask their system for reduced motion.

All card values are text, so quote dates (`"2026"`, `"2026-05-01"`): unquoted, YAML
reads them as a number or a date and the card is refused.

Hiring cards with filters, for example `website/hiring-cards.md`:

```yaml
widget:
  title: Join the lab
  text: We are **recruiting**.
  filters:
    - id: graduate
      label: Graduate
    - id: undergraduate
      label: Undergraduate
cards:
  - title: PhD research assistant
    text: Human-AI collaboration and optimization.
    label: Open position
    date: "Fall 2027"
    filters: [graduate]
  - title: Undergraduate researcher
    url: https://example.org/apply
    filters: [undergraduate]
```

Grant cards, for example `website/grant-cards.md`:

```yaml
widget:
  title: Funded projects and grants
  filters:
    - id: active
      label: Active
    - id: completed
      label: Completed
cards:
  - title: Human-AI Collaboration
    text: Safer autonomous systems.
    label: Office of Naval Research
    date: "2024 to 2027"
    url: https://www.onr.navy.mil
    filters: [active]
  - title: Airspace Modeling
    label: NASA
    date: "2021 to 2023"
    target: website
    filters: [completed]
```

**Writing it.** Through the API (a JSON body with the same two keys):

```bash
# Create (201). Add "base_blob_sha" from the GET to update (200).
curl -X PUT "$BASE/api/ai/widget-sources/website/hiring-cards.md" \
  -H "Authorization: Bearer $TOKEN" -H "Content-Type: application/json" \
  -d '{"widget": {"title": "Join the lab"}, "cards": [{"title": "PhD student", "date": "2027"}]}'
curl "$BASE/api/ai/widget-sources/website/hiring-cards.md" -H "Authorization: Bearer $TOKEN"
```

`PUT` replaces `widget` and `cards` together (when sent) and keeps the page body unless
`markdown` is sent. A page it creates is a draft unless `"draft": false` is
sent. `POST /api/ai/books/{book}/pages` also accepts `widget`, `cards`,
`link_name` and `include_in_menu`. In
the browser, edit the source page and use **Card widget data**. Both refuse
anything the widget could not render, including a `target` the writer cannot
read.

**Connecting it.** In the widget tray, type the page's path under **Source
page**. A widget keeps the source it names; left blank, saving creates a
private starter at `widget-sources/home-<id>.md` (for Home). A new source must
be an existing page the editor can read. A generated path whose book or page
has since been renamed is generated afresh.

**Permissions.** A source in a book follows that book's permissions, so a Home
visitor who cannot read the book sees an empty widget. Generated Home sources
follow Home's permissions; they can be updated by path but are only created by
saving Home. Removing a widget deletes its generated source only if that file
holds no `widget` or `cards` data.

`GET /api/ai/content/index.md` returns the Home page and its widget list,
omitting source paths the caller may not read.

## LLM workflow

The website serves a maintained [llm-md](https://llm.md/) workflow at
`/llm.md`. It documents the authenticated AI content API and safe operating
rules without embedding secrets or an ACL-bypassing content index. The same
file is committed as `content/docs/llm.md`, rendered by MkDocs, and copied to
the root of static builds so it remains available when the site is recovered
from the content repository alone.

## Deploying with Coolify

A `Dockerfile` and `docker-compose.yaml` are both provided; Coolify can use
either depending on which resource type you create.

**State that must be persisted.** The app's entire state is two directories
— `content/` (the Git-backed wiki) and `data/` (SQLite database, the
inter-process lock file, and a generated API token secret). Both must be
mounted as persistent volumes, never left on the container's writable layer,
or a redeploy wipes the wiki.

### Option A — Dockerfile resource

1. In Coolify, create a new **Application** from this GitHub repo, branch
   `main`, build pack **Dockerfile**.
2. Under **Storage**, add two persistent volumes:
   - container path `/app/content`
   - container path `/app/data`
3. Under **Environment Variables**, set at minimum:
   - `UNSTACKED_ENVIRONMENT=production`
   - `UNSTACKED_API_TOKEN_SECRET` — generate one with
     `python -c "import secrets; print(secrets.token_urlsafe(48))"`;
     production refuses to start without this set explicitly (see
     [app/config.py](app/config.py)).
   - `UNSTACKED_TRUSTED_PROXY_HOPS=1` — Coolify puts its own Traefik proxy in
     front of the app, so the login rate limiter needs to know to trust one
     hop of `X-Forwarded-For`, or every client will share one bucket.
   - Any other tuning from [.env.example](.env.example) you want to override.
4. Set the exposed port to `8000` and the health check path to `/healthz`.
   The Compose file maps management host port
   `UNSTACKED_MANAGEMENT_HOST_PORT` (default `8001`) to that internal port.
   Set it to an unused server port only when using a host-level reverse proxy.
   (the `Dockerfile` already declares a `HEALTHCHECK` against it).
5. Deploy. `create_app()` runs the database migration and content-repo
   bootstrap automatically on startup — no separate init step is needed.

### Option B — Docker Compose resource

Point Coolify at `docker-compose.yaml` directly. It declares the same two
named volumes and reads its environment from Coolify's **Environment
Variables** UI (Coolify substitutes `${VAR}` at deploy time), so the same
variables from Option A step 3 apply — `UNSTACKED_API_TOKEN_SECRET` is
required and the compose file will refuse to deploy without it.

### First admin user (either option)

The container's start command runs `python -m app.bootstrap` before the
server, so a fresh deploy automatically gets one administrator,
`admin` / `admin`, forced to change that password on first login. On later
starts it is a no-op because a user already exists. Change the password
immediately after first sign-in.

### Backing up the wiki

Local `content/` and `data/` storage is sufficient to run the app; backup is
optional. The built-in target pushes the content repository to any private git
host. An administrator can configure, inspect, replace, or clear it at runtime
through `GET`/`PUT`/`DELETE /api/admin/backup/config`. Saving performs a
read-only remote listing and dry-run push before persistence, so unreachable
hosts, rejected credentials, and incompatible history fail immediately. A
supplied token is written to an owner-only file under `data/` and is never
returned by later reads. Once configured, `POST /api/admin/backup/now` triggers
a manual push and the debounced worker handles later content commits.

The browser administration screen can configure, test, clear, and manually
push the target. The authenticated admin API/OpenAPI page remains available
for automation and guarded restore. A saved runtime record wins over the
initial environment variables; clearing writes a tombstone so a stale variable
cannot silently turn backup back on after restart.

A Git target synchronizes content history, not `data/app.db`. The separate
SSH archive backup includes the permission database representation needed by
Unstacked, while excluding operational secrets. Snapshot both persistent
volumes through Coolify—or use rsync/S3 or another trusted external backup
mechanism—when those secrets or full deployment configuration also need
off-site recovery.

### What's actually live right now

The application provides a permission-checked browser wiki (`/`), login,
editor, page history/restore, and an administrator console (`/admin`), in
addition to `/api/ai/*`, `/healthz`, `/llm.md`, and `/docs`. Some management
and export controls continue to be completed in the web interface; use the
documented authenticated API when a browser control is not yet present.

## License

GPLv3 — see [LICENSE](LICENSE).
