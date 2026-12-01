# MinTV Source Updater

GitHub Actions periodically fetches public source catalogs/playlists and publishes
three independent data-only snapshots:

- `output/vod.json`: HTTP CMS `sites` only (`type` 0/1); no Spider/JAR/plugin execution.
- `output/television.m3u`: TV channel playlist snapshot.
- `output/live.m3u`: live channel playlist snapshot.

The workflow runs daily at 20:17 UTC (04:17 China Standard Time) and can also be
run manually from the Actions tab. It keeps prior output files if a source group
fails or parses to an empty result. Each output is written atomically and validated
before GitHub Actions commits it.

## Setup

1. Create a public repository named `mintv-source-updater` under the GitHub account
   used by MinTV.
2. Push this directory to the `main` branch.
3. In **Settings → Actions → General**, allow workflows to read and write repository
   contents. `GITHUB_TOKEN` is supplied by GitHub Actions; no personal token is stored.
4. Run **Actions → Update MinTV source snapshots → Run workflow** once.
5. Confirm the three files appear under `output/`.

The client feed URLs are:

```text
https://cdn.jsdelivr.net/gh/snovate/mintv-source-updater@main/output/vod.json
https://cdn.jsdelivr.net/gh/snovate/mintv-source-updater@main/output/television.m3u
https://cdn.jsdelivr.net/gh/snovate/mintv-source-updater@main/output/live.m3u
```

Raw GitHub fallbacks are configured in the Android client. Remote snapshots are
optional additions: a missing/failed/empty remote never replaces local or last-good
client data.

## Safety and scope

The updater parses only JSON catalogs, M3U and TVBox `lives[]` playlists. It never
downloads or executes upstream JAR, JavaScript, Python, DEX or APK plugins. The
VOD pipeline accepts only HTTP CMS APIs and filters obvious adult/advertising/
activation entries. Television and live outputs remain separate.

Upstream URLs are maintained in `sources.json`. Only public endpoints intended for
personal testing should be listed. Availability and legal permissions remain the
responsibility of the operator.
