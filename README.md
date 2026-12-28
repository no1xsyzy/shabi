# Shabi

**English** · [简体中文](README.zh-CN.md)

Shabi is a self-hosted media library with BitTorrent downloads, feed subscriptions and Jellyfin-compatible playback. Theatre loads the configuration and manages Python actors hosted by [celeb](packages/celeb). The release library is a server-rendered Theatre Act that uses the host's bundled htmx. No frontend build step is required.

## Content sources and copyright

**The Shabi project does not host or distribute pirated media.** The software ships without movies, TV episodes, music or preset media subscriptions. Its built-in search queries third-party indexes. You can also add feeds, magnet links or torrent URLs. A search result or feed entry does not establish permission to use the work.

Before downloading, playing or sharing a work, make sure you have the right to do so. **BitTorrent can upload pieces to other peers while downloading** and continues seeding by default after completion. Permission to download a work may not cover redistribution. Check the permissions and filters before subscribing, since Shabi automatically queues matching items.

## Start Shabi

Install [uv](https://docs.astral.sh/uv/getting-started/installation/) and run this from the workspace root. The native libtorrent wheels require CPython 3.12 or 3.13. uv selects a compatible interpreter.

```powershell
uv run python -m celeb
```

- Open [Releases](http://127.0.0.1:8765/?act=library) to search by group or edition. The management tab shows actor states and logs and can stop the application.
- Open [Jellyfin](http://127.0.0.1:8765/?act=jellyfin) to view connection details, manage the local password or sign out a player.

### Configuration and upgrades

The default command reads [celeb.toml](celeb.toml) from the working directory. To select a file explicitly, run `uv run python -m celeb -c celeb.toml`. Only load trusted configuration files, since they can import Python modules. In Python, import `Theatre` from `celeb.theatre` and call `Theatre.load(path)`.

- When upgrading, move `name`, `tray` and `hosting` out of `[theatre]` to the top of the file. Replace each `[[actors]]` entry with a named table such as `[actors.rss]` and include the name in nested tables such as `[actors.rss.scraper]`. The table name supplies the default actor ID.
- Each `id` must be unique across the host, top-level actors and nested actors. Define a shared actor once and refer to it by its ID string. For example, after defining storage with `id = "catalogue"`, use `storage = "catalogue"` in other services. Duplicate definitions report both configuration paths.
- Put local changes in `celeb.override.toml` beside the main file. Git ignores this file. Theatre merges tables by key, so settings under `[actors.jellyfin]` leave the other services intact. Arrays are still replaced in full.
- Sentry is disabled by default. To enable it, set `sentry.dsn = { env = "SHABI_SENTRY_DSN" }` in the local override file. Store the value in the environment or an adjacent `.env` file. The environment takes precedence. Review which error details may be sent to a third party before enabling it. Keep local settings, secrets and logs private.

## Group playlists

In [Releases](http://127.0.0.1:8765/?act=library), use **Play group (M3U)** to download a playlist or right-click the link and copy its address into mpv. For example, run `mpv "http://127.0.0.1:8765/act/library/groups/<group-uuid>.m3u"` with the actual group UUID. A fresh request includes the entire group regardless of UI filters, chooses the highest available revision of each episode and places extras last. The playlist and its media URLs require the local Theatre server. Playback through this route does not update Jellyfin history.

## Jellyfin and Infuse

The supplied configuration runs a Jellyfin-compatible Direct Play provider. It uses one household profile. No external Jellyfin server, cloud account or server claim is required.

### Local and LAN access

By default, only this computer can reach the management UI and Jellyfin. Set a unique password in the local [Jellyfin](http://127.0.0.1:8765/?act=jellyfin) tab first. The initial password is blank, so enabling LAN access without a password lets anyone on the allowed subnet sign in. The tab can also remove the password or revoke device sessions.

To play from other devices, copy [celeb.override.toml.example](celeb.override.toml.example) to `celeb.override.toml`. If the file already exists, keep its settings and add `lan_interface` under `[actors.jellyfin]`. Uncomment the setting, replace the example with the server’s private IPv4 address and prefix, then restart Shabi. Remove that line and restart to return to local-only access. Keep local configuration and `.shabi` out of shared archives.

Theatre stays on loopback. Jellyfin listens on TCP 8096 and answers discovery requests on UDP 7359 on loopback and the specified LAN address. The prefix limits access to the trusted subnet. If the address is unavailable, the service stays local. Set `discovery_port = 0` to disable discovery. Use this HTTP service only on trusted networks. Do not forward these ports to the internet. Restrict firewall rules to this program, address and subnet.

From another device, check `http://<server-ip>:8096/System/Info/Public` using the server's LAN address. Manual setup requires only TCP 8096.

### Connect Infuse

1. Add a Jellyfin share using the server's LAN address. On the computer running Shabi, use `127.0.0.1`. Set the port to `8096` and turn HTTPS off.
2. Sign in as `Shabi` with the password you set above.
3. Select TV Shows, Movies or Music. Direct Mode loads the server's metadata on demand. The provider has no web player, transcoder, cloud discovery or Quick Connect. Clients must support the original codecs.

Storage supplies completed media, byte ranges and all persistent state. Series correspond to release groups. Regular episodes use the inferred season number, extras use Specials. Multiple editions of an episode share an ID and playback history. The preferred revision comes first. Unnumbered videos appear as movies. Media source selection, embedded tracks and matching sidecar subtitles are available for Direct Play.

Keep `ffprobe` and `ffmpeg` with the `fd` protocol on PATH for media inspection and individual thumbnails. The provider samples keyframes away from the intro and compares their visual signatures. Cached images and existing positions from the retired Plex provider are reused when available. Old state is left intact. New progress uses `jellyfin.progress` in 100 ns ticks. Stopping after 90% marks an item watched. Device token digests and an optional salted password hash live in `jellyfin.account`.

Infuse receives a private HTTP URL with a single hexadecimal filename and the original file extension. The path contains no release title or query parameters. The link grants access to one version for up to 12 hours on the configured network. It survives a Shabi restart with the same address and storage. Signing out, changing the password or replacing that version invalidates it. Infuse can cache playback information until the app quits, so fully quit and reopen it after upgrading from the old URL format. Other clients retain the standard authenticated Jellyfin routes.

## Find releases

Use [Search](http://127.0.0.1:8765/?act=search) to compare Bangumi subjects with DMHY, bangumi.moe and Nyaa anime results. Queries go to the selected sources and the configured Bangumi scraper. Refine the Bangumi keyword separately if titles differ. To attach metadata, select a subject or paste its URL before choosing **Download** or **Subscribe to this search**. You can also leave **No subject** selected. A single download creates no subscription.

- The search uses the upstream RSS feed for Nyaa and bangumi.moe. DMHY uses its paginated listing, with a first-page RSS fallback. Refine DMHY results by team, uploader or category. A title tag sets the local title filter. The **Source RSS** link opens the upstream feed without local filters.
- The subscription saves the search terms, selected source and filters. The first check queues all matches in the current feed, including items beyond the preview. Confirm the filters before subscribing.
- Use the date and subtitle controls or append filters such as `date:2026Q1..2026Q2 lang:has:简`. Dates are inclusive in UTC+8. Year, quarter and ISO calendar dates work with open bounds such as `date:2026-04-01..`. A date filter excludes undated items. Subtitle filters use title tags. `lang:简` requires an exact match, while `lang:has:简` includes bilingual releases.
- [BitTorrent](http://127.0.0.1:8765/?act=bt) also accepts a magnet or HTTP(S) torrent URL through **New task**. A title and Bangumi subject are optional. Storage keeps unfinished tasks across restarts. These transfers use the same IP filtering and seeding limits as subscriptions.

## Subscribe and download

1. Open [Subscriptions](http://127.0.0.1:8765/?act=rss). Enter a trusted RSS or Atom URL. Optionally set a name, a case-insensitive title substring and a [Bangumi](https://github.com/bangumi/api/blob/master/open-api/v0.yaml) subject link such as `https://bgm.tv/subject/123`. The first check queues **all matching items**. Ensure you have permission to download and share them.
2. Save to check immediately. Use **Check now** to retry before the next scheduled check (15 minutes). Each subscription has a stable key. A GUID, Atom ID or source URL identifies an edition within it. Edits apply to new releases. Deleting a subscription leaves existing files and queued transfers intact.
3. Follow [BitTorrent](http://127.0.0.1:8765/?act=bt) for progress, peers, speed, share ratio and seeding time. By default, seeding stops when the upload-to-download ratio reaches 10 or after 7 days of active seeding, whichever comes first. You can change both limits globally here. Setting either limit to zero stops seeding after completion. Uploads can still occur during the download. Raising the limits can resume a previously limited seed. **Pause** and **Resume** apply to one task. Manual pauses survive restarts and changes to seeding limits. An underline marks a reached limit. The peer count `4(1)` means four connected peers, one sending or receiving payload data.
4. Check [Releases](http://127.0.0.1:8765/?act=library) for grouped editions and availability. [Storage](http://127.0.0.1:8765/?act=storage) shows disk capacity, free space and media usage by Release Group. Sort by size, name or release count. Expand a group to see individual editions and partial downloads. Shared media counts once. Completed editions become visible to the Jellyfin API. Select TV Shows, Movies or Music on a Direct Play client.

Right-click a release or group heading in **Releases** to open the actions menu. Right-click again while it is open for the browser menu. You can remove one version, all versions of an episode, or an entire group. The confirmation includes entries hidden by filters. Deletion permanently removes the selected records, stops their tasks and deletes unshared media, including partial downloads. Subscriptions stay active. Storage remembers removed IDs under `removed/` to keep the same feed entries from returning on the next poll.

Subscriptions show a warning after more than ten days without a new match. The most recent matching publication date takes precedence. A newly discovered undated item uses the time it was first seen. An empty feed starts aging when added, or when first opened after upgrading. Rechecking an unchanged feed does not reset the clock.

Subscriptions live in `.shabi/subscriptions.json`, separate from the startup configuration. Each new Release carries the subscription's optional canonical URL in `scrape_hints["bgm"]`. The default scraper contacts Bangumi only for hinted releases. A failed lookup can be retried without blocking playback. Transfer counters and limits live in `.shabi/transfers.json`. Keep these files and the catalogue private because source URLs can contain credentials.

## Data and lifecycle

The supplied configuration shares one Storage actor between the library, RSS, BitTorrent and Jellyfin. Its `root` is the entire `.shabi` directory. Back up that directory as a unit. The supplied `[actors.library.storage.state_aliases]` preserves the previous locations of subscriptions, transfers, rules, peer history and checkpoints. Keep these mappings when upgrading an existing library. Unmapped keys are stored under `state/`.

Older records with `media_path` are resolved against managed media IDs and converted to media references on the next save. The filesystem backend records the owning plugin class of each native workspace under `owners/` on first use. Other plugins read completed media via Storage. They never need access to the workspace.

Following [MusicBrainz release groups](https://musicbrainz.org/doc/Release_Group), each Release represents an edition and belongs to exactly one ReleaseGroup. Each JSON file includes the group snapshot and its stable ID.

For TV subjects, the scraper follows unambiguous links to earlier TV broadcasts using Bangumi's prequel and sequel relations and air dates. Each subject remains a separate group. This heuristic can disagree with a particular TV database, especially for split seasons or spin-offs. To specify a season, set `season_overrides = { "418229" = 2 }` under `[actors.rss.scraper]` and restart. The example is commented out by default.

Enter a Bangumi **subject** URL on the subscription. The canonical URL identifies a group across feeds. The subject ID and metadata live on that group. The scraper reads the episode number from the feed title, falling back to a single local video filename, then matches the [Bangumi episode list](https://github.com/bangumi/api/blob/master/open-api/v0.yaml) by chapter type and number. Conflicting local and series numbering stays unmatched. A release keeps its original title, its episode ID in `external_ids["bgm"]`, and its own episode metadata. Existing subject-only records are enriched on startup without fetching the media again. With no subject hint, the default scraper can still group numbered editions by series name locally.

For example, `[04]` and `[04v2]` appear together as separate releases of one episode. The newer revision sorts first. Each keeps its own torrent, UUID and media directory. Neither is deleted automatically.

The BT view counts unpaused torrents announcing to trackers or DHT as active. Reaching a limit pauses that torrent and takes it out of automatic queue management. The shared libtorrent port remains available to other torrents. The BTN indicator reports rule loading separately.

- `shabi-core` defines the models and actor interfaces. Plugins enrich the supplied Release in place, return it and own only their `metadata[cls]` namespace. Storage preserves unfamiliar namespaces.
- `shabi-download-bittorrent-rss` handles discovery and polling. It uses the configured actor interfaces, without importing the other plugins. New entries are saved before download. Unfinished entries are reloaded even after they disappear from the feed. The included configuration checks progress every five seconds. Failed operations retry on the next feed poll.
- `shabi-download-bittorrent` runs libtorrent in process. It accepts magnet links and HTTP(S) torrent files. Calling `await downloader.download(release)` inside `async with downloader.context()` starts or checks a transfer. Only a verified complete torrent sets `release.media`. The native engine uses the workspace returned by `storage.local_fs_cache(release.id, plugin=self.cls)`. Completed torrents can resume seeding within the current limits.
- `shabi-storage-filesystem` atomically replaces `.shabi/releases/<uuid>.json` and leaves downloaded media in place under `.shabi/media`. Use a single writer per subscription. The optional Library Act can read any StorageActor.
- `shabi-scrape-bgm` records subject details. `shabi-provide-jellyfin` uses the optional Bangumi summary and year if present. It also works without a scraper.

## Fast resume

Storage keeps native libtorrent checkpoints alongside other plugin state. The default configuration writes `.shabi/resume/<release-id>.fastresume` on completion, pause, clean shutdown and every 300 seconds for modified torrents. Adjust `checkpoint_seconds` on the downloader. Keep these files private since they can contain tracker URLs and peer addresses.

The first run with existing downloads still checks them. Later starts reuse the saved piece map if the checkpoint, source, save path, file sizes and modification times match. A changed file triggers piece verification using the cached metainfo. Missing or corrupt checkpoints fall back to the original torrent URL or magnet. A fast restart cannot detect changes that preserve both size and timestamp. Click a transfer title or its peer count and select **Force recheck** to verify the entire torrent. A limited seed stays stopped after the check.

## Peer filtering

The downloader loads [PBH-BTN's combined rules](https://github.com/PBH-BTN/BTN-Collected-Rules) (CC BY 4.0) directly into a [libtorrent IP filter](https://libtorrent.org/reference-Filter.html) before starting transfers. Local behavior checks and manual bans share that filter. Refreshing the subscription preserves active local bans. Expiring a ban preserves any overlapping BTN rules. No external downloader or PeerBanHelper service is required.

The local checks follow the approach of [PeerBanHelper's ProgressCheatBlocker](https://github.com/PBH-BTN/PeerBanHelper/blob/dev/src/main/java/com/ghostchu/peerbanhelper/module/impl/rule/ProgressCheatBlocker.java). Adjust the defaults in `[actors.rss.downloader.peer_policy]` in `celeb.toml`.

- Once a second, track payload sent per torrent and IPv4 address or IPv6 /64, including across reconnects. Short connections between samples can be missed. Progress is self-reported. Shared addresses and prefixes can group multiple clients.
- For torrents of at least 50,000,000 bytes, allow 30 seconds for progress to catch up if it trails the uploaded fraction (capped at 100%) by over 10 percentage points or falls over 7 points from its peak. A disconnect resets the grace period.
- Immediately ban excessive downloads above 1.5 times the larger of torrent size and the minimum size. Automatic bans apply to the tracked address or prefix across all torrents for 24 hours.
- Click the peer count to view a transfer's live peers or manually block one exact address for the same duration. Expand **Ban history & IP filter activity** for recent local decisions and this session's IP filter events.

With the provided configuration, local counters and ban history are stored beside the transfer checkpoint in `.shabi/transfers.peers.json`. Inactive counters and expired records are pruned after 14 days. The downloader does not submit peer data to BTN. The libtorrent fingerprint and user agent follow the installed library defaults.

The default refresh period is six hours. Empty or malformed updates leave the current filter and cache intact. The default configuration starts the BT session on demand. If the rules are unavailable, the last valid cache is used. Without valid rules transfers wait, while the UI and Jellyfin remain accessible. A trusted mirror may be configured with `rules_url`. The default peer listener uses port 6881 on IPv4 and IPv6. Configure `listen_interfaces` and `enable_dht` on the downloader if needed.

## Verify

```powershell
uv run python -m unittest discover -s tests -v
uv run ruff check packages/shabi-* tests
uv run python -m black --check packages/shabi-* tests
```

Tests use local temporary storage, a loopback libtorrent transfer, a local Theatre server and mocked external HTTP services.

The Infuse Direct regression walks through sign-in, library discovery, preferences, browsing, Direct Play, progress updates and logout. It runs offline. To also check response shapes against [Jellyfin 10.10.7 OpenAPI](https://api.jellyfin.org/openapi/stable/jellyfin-openapi-10.10.7.json), save the specification locally and point the test at it.

```powershell
$env:SHABI_JELLYFIN_OPENAPI = "jellyfin-openapi-10.10.7.json"
uv run python -m unittest tests.test_jellyfin.JellyfinTests.test_infuse_direct_flow
```

Authenticated clients see the same library IDs in virtual folders, media folders and user views. Virtual folders expose no mount paths. Plugin discovery and optional media such as theme songs return empty results. Library administration, transcoding and the InfuseSync plugin are outside the Direct Play provider. Storage saves client display preferences and household playback settings under `jellyfin.preferences`.

## License

This project is licensed under the [GNU Affero General Public License, version 3](LICENSE) (`AGPL-3.0-only`). Bundled third-party libraries retain [their own licenses](packages/celeb/THIRD_PARTY.md). The software license grants no rights to media content.
