# Private local Docker deployment

This deployment serves a Vite-built React client and one Python FastAPI service behind Nginx. Search and tracking use the same RapidFuzz-based matcher and one SQLite database. Access is **local-only by default**.

## Start

Use Docker Desktop with Compose v2. In the repository root, prepare the ignored `backend/.env.local` file with:

```dotenv
# Keep the real read-only SharePoint sharing URL here, never in source control.
PLANNING_SOURCE_URL=
# Use an independently generated, random 64-character hexadecimal secret.
PROCUREMENT_DOCKER_API_KEY=<64 random hexadecimal characters>
PROCUREMENT_TIMEZONE=America/Chicago
```

Generate the secret with `openssl rand -hex 32` and put it in that file. Do not reuse a personal password. This Docker-specific variable does not enable key authentication on the separate localhost Python development server.

```sh
docker compose --env-file backend/.env.local up --build -d
docker compose --env-file backend/.env.local ps
```

Open **http://127.0.0.1:8080**. API documentation is available at **http://127.0.0.1:8080/docs**. Only after configuring an authorized source and replacing the placeholder hostname allowlist, use the site's read-only refresh action to load the vessel schedule. This fetches the configured workbook with HTTP GET; the workbook is never edited.

Docker deployment now requires employee login. On the first start, create the administrator at the local browser address yourself. There is no default account/password. For office-only HTTPS, individual invitations, and operational instructions see [Office deployment](../docs/OFFICE_DEPLOYMENT.md).

`--env-file` is required: Compose interpolation happens before container `env_file` loading. Startup fails if `PROCUREMENT_DOCKER_API_KEY` is missing. Never run or share `docker compose config` with real credentials: it renders expanded environment secrets.

## Isolation and secrets

- Only nginx publishes a port, bound to `127.0.0.1`. FastAPI has no host port.
- Both runtime processes are non-root. Containers have read-only root filesystems, dropped capabilities, and `no-new-privileges`.
- Nginx replaces client-supplied API keys with the private server-side key. Its template substitutes only `PROCUREMENT_DOCKER_API_KEY`; nginx variables remain intact.
- The source URL and key are passed at runtime, not copied into an image or JavaScript bundle. Docker administrators can inspect container environment/configuration; these are not secrets from the machine's administrator.
- `.dockerignore` excludes `.env` files, local databases, original spreadsheets, mailbox research, build products, and macOS native binaries.
- The sample image includes fictional fixtures in `app/data`. Never build it with real vendor files, correspondence or database snapshots.
- The network permits outbound HTTPS so the API can read SharePoint. No inbound API port is published; the proxy is the entry point.

The proxy key authenticates the proxy to the API, **not individual users**. Employee sessions are separately required by `PROCUREMENT_AUTH_REQUIRED=1`; admin/editor/viewer permissions are enforced by the API, including the legacy state route and API documentation. The proxy also rejects non-local Host values to prevent DNS rebinding. Use the reviewed `compose.office.yaml` overlay for a specific office LAN address and HTTPS; do not change the host binding to `0.0.0.0`. Public deployment needs a separate security review.

## Persistence and operations

SQLite lives in the named `procure-data` volume at `/var/lib/procure/procure.db`. Rebuilding/restarting containers preserves feedback, cases, notes, and local vessel snapshots. Initial seed import is idempotent. The original SharePoint workbook is separate from this volume and remains untouched.

```sh
# Read service health and logs without rendering environment secrets.
docker compose --env-file backend/.env.local ps
docker compose --env-file backend/.env.local logs --tail 100 api web

# Stop containers while retaining the named database volume.
docker compose --env-file backend/.env.local down
```

Do **not** add `--volumes`/`-v` to `down` unless intentionally deleting the app's persisted sourcing history. Back up SQLite using its online backup API or after stopping the application; do not copy only `procure.db` from a live WAL database and assume it is complete. Container storage is independent from the development server's `backend/data` directory.

## Build verification

The multi-stage build installs frontend dependencies from the lockfile, bundles the client, installs pinned Python dependencies including RapidFuzz, and runs the backend tests on Linux before creating the runtime image. The app no longer builds or loads its own C++ shared library. The [optional reference comparison](../docs/ENGINEERING.md#matching-and-ranking) runs separately. Check `/api/v1/health` for `status: ok` and `engine.engine: rapidfuzz` after rebuilding. The compatibility field `native_available` describes the retired application library and is expected to be false.

Direct dependencies are version-pinned. Container base images currently use version tags; for a controlled production release, record and pin reviewed image digests, add dependency vulnerability scanning, establish backups, and configure authenticated HTTPS ingress.
