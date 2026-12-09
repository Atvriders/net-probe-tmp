# net-probe-tmp

Outside-in speed and ping check of a self-hosted site, run every 30 minutes on a GitHub-hosted runner.

- `pulse.py`: the check (Python standard library only). Targets come from repository secrets. Nothing that
  identifies the target is printed or stored.
- `.github/workflows/pulse.yml`: runs at :07 and :37 past each hour (GitHub may start scheduled runs late), plus manual runs.
- Results: `results.csv` on the `data` branch, one row per check.
- Dashboard: `index.html`, served by GitHub Pages, charts `results.csv`.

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
| `status` | `ok`, `ISSUE` (see `notes`), or `runner-slow` (the runner's own network was poor) |

To stop the checks, disable the `pulse` workflow in the Actions tab (or archive or delete the repository).
