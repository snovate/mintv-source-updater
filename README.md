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

## Self-hosting model

This repository is an implementation reference, not a shared public source service
or a promise that its generated playlists are suitable for every user. Operators
who want automatic updates should maintain their own source configuration, generated
snapshots, and client feed settings under infrastructure they control. Do not point
all installations at one maintainer-owned feed or assume that a public feed is
private, stable, or universally reachable.

The updater separates VOD, television, and live data so each can be curated and
validated independently. Adapt the upstream catalog list and health policy to the
operator's network, jurisdiction, and playback environment. The client should use
the operator's own published endpoint, retain its last-known-good local snapshot,
and fall back locally when a remote update is unavailable. Deployment credentials
and account-specific feed addresses should be configured by each operator and must
not be copied into this public documentation.

## Safety and scope

The updater parses only JSON catalogs, M3U and TVBox `lives[]` playlists. It never
downloads or executes upstream JAR, JavaScript, Python, DEX or APK plugins. The
VOD pipeline accepts only HTTP CMS APIs and filters obvious adult/advertising/
activation entries. Television and live outputs remain separate.

Upstream URLs are maintained in `sources.json`. Only public endpoints intended for
personal testing should be listed. Availability and legal permissions remain the
responsibility of the operator.

## Television route validation

The television pipeline requires FFmpeg to decode video for an 8-second sample
from each candidate route before it is eligible for `output/television.m3u`.
Audio-only routes and routes that do not yield decoded video frames fail closed.
The fastest selected route for each channel then receives a 125-second continuous
decode check. A route that fails this deep check is excluded; other short-decoded
routes for that channel may remain as backups. The workflow installs FFmpeg and
validates the decode markers on every published television route. `status.json`
reports sustained-test results and coverage for configured CCTV channel IDs.

These are point-in-time tests, not a guarantee that a route will remain available
later or sustain a full program. Only one route per channel receives the long test;
other listed routes have passed the short decode test. Neither duration proves the
channel named by playlist metadata, so channel identity remains `pending` until
independently confirmed. Missing CCTV coverage is reported explicitly and does not
block publication of other decoded channels. The minimum route-count safeguard
still retains the previous snapshot when too few routes pass. Missing channels
are never filled with unverified audio or mislabeled sources.

Manual runs can select `television_only` to refresh television without refreshing
VOD or live catalogs. Push-triggered runs also refresh television only; scheduled
runs retain the existing full-catalog update behavior.
