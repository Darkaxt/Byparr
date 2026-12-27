# Release

One release moves a committed version from `custom-post` to the running service.

1. **Test locally.** `uv sync --locked --group test --group dev`, then
   `python runtime/patch_geoip.py` with that environment (the image has the same
   patch). Run `ruff check` and the offline suite; the tests that need public
   websites are listed as `online` in `tools/release/qualify.sh`. A regression test
   must fail on the previous version.
2. **Commit, push, have the diff reviewed.** Build only the reviewed commit.
3. **Stage and qualify.** Set `BYPARR_PROXMOX_HOST`, then
   `sh tools/release/stage.sh SHA SITE_PACKAGES` and, in `/opt/byparr-build` on the
   server, `sh tools/release/qualify.sh`. Add `all` when browser, challenge or
   scripting code changed. It must end with `QUALIFIED`.
4. **Swap.** `python3 tools/release/swap.py` there. It takes only the qualified
   image, waits until the service is idle, gives late requests up to six minutes,
   keeps the old Compose file as the rollback and goes back by itself when the new version is not healthy or the
   swap is interrupted. Exit 2 means going back failed too.
5. **Check production.** `python3 tools/release/live.py` on the server, then
   `python tools/check_production.py --site URL --verbose` from the workstation,
   and a catalogue search from each client that uses the service.
6. **Record.** Update image, version and source label in `compose.production.yaml`
   and close the issues with the evidence.
7. **Clean up.** Remove `/opt/byparr-build` and older candidate images on the
   server; keep the running image and the one named in the newest
   `compose.rollback-pre-*.yaml`.

To go back by hand, copy that rollback file over `compose.yaml` and run
`docker compose up -d --pull never`.
