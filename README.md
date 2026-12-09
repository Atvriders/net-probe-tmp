# net-probe-tmp

Outside-in speed and ping check of a self-hosted site, run every 30 minutes on a GitHub-hosted runner, and optionally from
other people's internet connections by a small Docker reporter (see below).

- `pulse.py`: the check (Python standard library only). Targets come from repository secrets. Nothing that
  identifies the target is printed or stored.
- `.github/workflows/pulse.yml`: runs at :07 and :37 past each hour (GitHub may start scheduled runs late), plus manual runs.
- Results: `results.csv` on the `data` branch, one row per check.
- Dashboard: `index.html`, served by GitHub Pages, charts `results.csv` and the reporters' results (pick one under "From").
- Docker reporter: `reporter.py`, `Dockerfile`, `docker-compose.yml` (its settings are in that file). The `image`
  workflow builds `ghcr.io/atvriders/net-probe-tmp` (amd64 + arm64) whenever they change.

Each check measures, from wherever GitHub runs it:

| column | meaning |
|---|---|
| `colo` | Cloudflare data center the check went through |
| `edge_ms` | TCP round trip to Cloudflare (network distance) |
| `cf_ping_ms`, `speed_ping_ms`, `jf_ping_ms` | request round trip (median of 10) to Cloudflare's own server, the speed-test server, the media server |
| `cf_mbps` | one-connection download from Cloudflare's own server (baseline: is the runner itself fine?) |
| `site_mbps`, `site_worst_1s_mbps` | 10-second one-connection download from the speed-test server, and its slowest second |
| `jf_mbps`, `jf_worst_1s_mbps` | the same from the media server, using its own bandwidth-test endpoint (a locked-down account's token, secret `JF_TOKEN`) |
| `upload_mbps` | 25 MB upload to the speed-test server |
| `retest_mbps` | second download 15 s later, only when the first check looked bad |
| `status` | `ok`, `ISSUE` (see `notes`), or `runner-slow` (the cloud runner's own network was poor) |
| `source` | `cloud` for these runs, otherwise the Docker reporter's name |

To stop the checks, disable the `pulse` workflow in the Actions tab (or archive or delete the repository).

## Run a reporter with Docker

A reporter runs the same check from another internet connection (a viewer's home, a friend's house) and adds its results
to the dashboard under its own name. It writes to [net-probe-reports](https://github.com/Atvriders/net-probe-reports), a
data-only repository, with its own deploy key, so it never gets access to this repository or its secrets.

1. Put `docker-compose.yml` in a folder and fill in its settings (under `environment:`): `REPORTER_NAME` (shown
   publicly, so no full names or addresses), the two site addresses, and optionally a media-server account for its
   download test. If a password is in it, keep the file private.
2. Start it and watch the first check: `docker compose up -d && docker compose logs -f`
3. The log shows this reporter's key, a line like `ssh-ed25519 AAAA... site-pulse home-1`. The repository owner adds it
   at **net-probe-reports → Settings → Deploy keys → Add deploy key**, with **Allow write access** ticked. Results taken
   before that are kept and sent with the next check.

Checks run every `INTERVAL_MINUTES` (default 30), 15 to 25 minutes after the cloud checks' start times so they don't
compete for the server's bandwidth. With the sizes in `docker-compose.yml` a check uses about 115 MB (about 5.5 GB a day at
every 30 minutes), so use 60 or more on a capped connection. The container also keeps every result in its volume
(`/data/history.csv`).

- Update: `docker compose pull && docker compose up -d`
- Stop: `docker compose down` (add `-v` to also delete its key and local results), then delete its deploy key.
