# MinTV Source Updater

GitHub Actions periodically fetches public source catalogs/playlists and publishes
three independent data-only snapshots:

- `output/vod.json`: HTTP CMS `sites` only (`type` 0/1); no Spider/JAR/plugin execution.
- `output/television.m3u`: TV channel playlist snapshot.
- `output/live.m3u`: live channel playlist snapshot.

The workflow checks hourly at minute 17. Each category normally refreshes every
24 hours; a verified count below its target triggers replenishment, with a 1–6 hour
failure backoff. Manual runs bypass the due-time check. These are scheduling
targets: GitHub may delay scheduled jobs. No long-running service is required.
Each nonempty output is validated and replaced atomically, with a `.previous`
snapshot. Failed or empty updates preserve the prior file; corrupt files recover
from a valid backup or are quarantined rather than served as an empty catalog.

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
VOD pipeline accepts only HTTP CMS APIs and rejects advertising/activation
entries. Television and live outputs remain separate.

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
block publication of other decoded channels. Minimum counts trigger replenishment,
never veto partial successful updates. Historical temporary failures may remain
explicitly marked `pending` / `historical-unverified`; they do not count as verified.
Routes failing the sustained video test are excluded immediately. Neither pending
routes nor missing channels are presented as successfully decoded.

Manual runs can select `television_only` to refresh television without refreshing
VOD or live catalogs. Other manual/push runs update all three catalogs independently.

## Incremental refresh and retirement

Each worker isolates exceptions. Successful candidates update/add records, ordered
ahead of temporary failures. Existing failed candidates remain pending until at
least three failed rounds and 24 hours since the first failure, then retire; a
successful probe restores them. Caps remain 500 VOD sources, 3000 television/live
routes per category and five routes per channel. Targets (100 / 1000 / 1000) never
count pending records or force a file to be replaced with an empty result.

`output/status.json` preserves each category's last successful result and reports
the latest attempt separately, including trigger, failure streak and outcome.
Partial publication, full publication and failure retaining the previous file are
distinct in the Actions summary. Available, pending, added and retired/replaced
counts and CCTV coverage gaps are reported. Green workflow status is not evidence
that every category refreshed or every route is playable from every network.

## Content labels and independent targets

The same three catalog files carry `contentRating`: `noadult`, `adult`, or
`unknown`. Explicit upstream categories are preferred; conflicting adult evidence
cannot be downgraded to ordinary content. Unclassified records fail closed and
are hidden even after unlock. Feed hints in `sources.json` are operator-maintained
classification assertions, not proof about every upstream record.

Normal available targets remain 100 VOD sources and 1000 routes each for television
and live. Adult available targets are 20 / 100 / 100, with adult caps 50 / 500 / 500.
The original shared totals remain 500 / 3000 / 3000, and each channel has at most
five routes. Normal records take priority; adult records never satisfy a normal
minimum or increase the shared cap. A shortfall triggers replenishment with backoff,
and is reported explicitly. A target is not a promise that enough verified candidates
exist. Individual failures do not block other records or the other rating group.

## Optional catalog encryption (disabled by default)

`MINTV_ENCRYPT_CATALOGS` defaults to `false`. AES-256-GCM code is present on the
updater and Android client, but no deployment key is provided. To enable later,
the operator supplies a Base64-encoded 32-byte key in the Actions secret
`MINTV_CATALOG_KEY`, a nonempty key identifier in repository variable
`MINTV_CATALOG_KEY_ID`, and builds the APK using the same two environment variables.
Only after installing that compatible APK should the repository variable
`MINTV_ENCRYPT_CATALOGS` be set to `true`.

Each file uses an authenticated envelope with a fresh 12-byte nonce. The catalog
name, version and key identifier are authenticated to prevent cross-file substitution.
Backups are encrypted too when enabled. Decryption, authentication or validation
failure preserves the client/server last-good file. Status and health reports
are not catalog payloads and remain readable; enabling encryption does not erase
plaintext from Git history or previously downloaded copies.

Encryption obscures catalog plaintext; a key embedded in an APK can be extracted
and does not establish exclusive authorization to that client. Password unlock
controls visibility independently of transport encryption.
