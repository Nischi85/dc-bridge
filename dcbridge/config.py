"""Configuration models + loader for dc-bridge."""
from __future__ import annotations

import yaml
from pydantic import BaseModel, Field


class BridgeCfg(BaseModel):
    host: str = "0.0.0.0"
    port: int = 8000
    log_level: str = "INFO"


class AirDCPPCfg(BaseModel):
    url: str
    username: str
    password: str
    hub_urls: list[str] = Field(default_factory=list)
    # Minimum gap enforced between any two hub_search dispatches, across ALL
    # tracked items — not just within one item's own title-variant/episode
    # pacing (see PollerCfg.tv_search_gap_seconds). Concurrent poll_item runs
    # for different movies/series each fire their own hub_search calls with no
    # shared spacing; a hub's own flood protection can then silently drop
    # whichever one lands too soon after another, producing a false "0
    # results" (root-caused 2026-08-26 via a real Interstellar request: 0
    # results automated, hundreds found seconds later on a manual search /
    # forced re-poll once nothing else was contending for the hub).
    min_search_interval_seconds: float = 15.0


class ArrCfg(BaseModel):
    url: str
    api_key: str = ""


class JellyseerrCfg(BaseModel):
    url: str = ""
    api_key: str = ""
    active_statuses: list[str] = Field(default_factory=lambda: ["pending", "approved", "processing"])
    force_available_on_stuck: bool = True         # force Jellyseerr -> available when *arr won't import
    force_available_grace_hours: float = 6.0      # wait this long after the grab lands before giving up on *arr


class PathMap(BaseModel):
    linux_root: str
    windows_root: str


class PathTranslate(BaseModel):
    """Prefix substitution from an *arr-side path to a host filesystem path.
    Multiple rules are tried in order; the first matching prefix wins.
    Example: arr_prefix "/share" -> fs_prefix "/mnt/user/media/verified" turns the
    sonarr root folder "/share/TV/Example.Show" into the actual host path
    "/mnt/user/media/verified/TV/Example.Show".
    """
    arr_prefix: str
    fs_prefix: str


class LanguageRule(BaseModel):
    path_contains: str          # substring of the item's target dir (e.g. "TV.For.Children")
    languages: list[str] = []   # preference order, e.g. ["swedish", "english"]


class QualityCfg(BaseModel):
    # Name of the Sonarr/Radarr quality profile (same name in both apps, e.g.
    # "DC Single") that decides which qualities to grab and in what order. The
    # bridge looks it up by name and uses its allowed qualities (most-preferred
    # first) for ALL items, so you swap quality by editing one value. Empty =
    # use whatever profile each item is individually assigned in *arr.
    profile_name: str = ""
    # Ordered source+resolution preference, e.g. ["WEB 720p", "WEB 1080p", ...].
    # A release is accepted iff it matches at least one entry (all of the entry's
    # space-separated tokens present, case-insensitive substrings) and the
    # EARLIEST matching entry is the most preferred. Supersedes the legacy
    # accepted_keywords/resolutions pair below when set.
    priority: list[str] = []
    accepted_keywords: list[str] = []  # legacy: accepted source keywords (unordered)
    resolutions: list[str] = []        # legacy: accepted resolutions, in preference order
    episode_size_mb: tuple[int, int]
    movie_size_mb: tuple[int, int]
    # Within one quality tier, prefer a REPACK / PROPER (a scene re-release that
    # fixes the original — sync, corrupt volumes, wrong runtime). Only ever
    # breaks a tie inside a tier; never overrides the priority order itself.
    prefer_repack: bool = True
    # Per-path audio-language preference. For an item whose target dir contains
    # `path_contains`, releases are ranked by `languages` order ABOVE quality
    # tier — a preferred-language release wins over a better-quality one in
    # another language (kids can't read subs). "swedish" also matches NORDiC
    # multi-dub packs; a release with no language tag counts as "english".
    # First matching rule wins; empty list = no language preference (default).
    language_priority: list[LanguageRule] = []


class BackoffTier(BaseModel):
    older_than_days: int                # requests older than this enter the tier
    search_every_seconds: int           # minimum gap between searches once in tier


class PollerCfg(BaseModel):
    interval_seconds: int = 900
    per_item_jitter_seconds: int = 60
    air_offset_hours: float = 0  # wait this long after a TV episode airs before searching
    download_grace_hours: float = 24  # how long a queued grab may take before it's deemed stalled
    fresh_episode_hours: float = 48          # TV: an episode aired within this window
    fresh_episode_every_seconds: int = 7200  # is searched at most this gap apart (caps back-off)
    # TV search pacing. Each still-needed episode is searched in its OWN AirDC++
    # instance (searches into a shared instance clobber each other — only the last
    # survives). AirDC++ also throttles rapid searches, so consecutive episode
    # searches are spaced out. settle = wait for results after firing a search;
    # gap = extra pause before the next episode's search; max_per_poll bounds how
    # many episodes one poll searches (the rest are picked up next sweep).
    tv_search_settle_seconds: float = 15.0
    tv_search_gap_seconds: float = 15.0
    tv_max_search_per_poll: int = 8
    # A 'draining' TV backfill (more than tv_max_search_per_poll episodes wanted
    # at once) re-searches every sweep until it clears. If it keeps searching and
    # queuing NOTHING for this many polls in a row, its remaining episodes are
    # treated as currently-unavailable: search_backlog is cleared and the item
    # drops into the normal content-age back-off (so it stops blocking every
    # other item — hub searches are globally serialised). Any episode queued
    # resets the count. 0 disables (drain forever — the old behaviour).
    max_fruitless_drain_polls: int = 3
    # Stalled-grab fallback (TV episodes). A queued bundle that has downloaded 0
    # bytes and is older than stall_grace_minutes is treated as dead-sourced
    # ("File not available" / gone). The bridge removes it, remembers the release
    # so it's not re-grabbed, and re-searches — picking a different release and,
    # once a resolution's releases are exhausted, the next resolution in the
    # quality preference order. It gives up after max_stall_retries removals for
    # one episode (0 disables the whole fallback).
    stall_grace_minutes: float = 30.0
    # A 0-byte bundle whose source is still online is waiting for an upload
    # slot, not dead. It is never treated as stalled while a sibling episode
    # of the same series is downloading, and otherwise only after this long.
    stall_waiting_grace_hours: float = 6.0
    max_stall_retries: int = 4
    # When the canonical title's hub search returns 0 results, retry with up to
    # this many of TMDB's alternate titles (regional/translated names a scene
    # release sometimes follows instead) before conceding the sweep. 0 disables.
    alt_title_search_limit: int = 3
    backoff: list[BackoffTier] = Field(default_factory=list)
    # Content-age back-off (above) picks a tier from how OLD the content is, not
    # how many times a search has actually come up empty — so a freshly-
    # requested old title (e.g. a 2007 movie) can drop straight into the
    # harshest tier (backoff's longest gap, e.g. once a week) after just ONE
    # search that happened to find nothing, even though a scene hub's
    # availability genuinely fluctuates poll to poll and the very next search
    # might find hundreds of hits. Until an item has racked up this many
    # CONSECUTIVE real searches that queued nothing (tracked_items.
    # search_misses, reset the moment anything queues), compute_cadence caps
    # its gap at the gentlest configured backoff tier regardless of content
    # age — giving it a few real chances close together before conceding it's
    # actually hard to find. 0 disables (apply the content-age tier immediately,
    # the old behavior).
    miss_backoff_escalate_after: int = 3
    # When False (default), an episode/movie that was once fulfilled is NOT
    # re-downloaded if its file is later deleted — the completion marker keeps it
    # out of the search set. Set True for *arr-style behaviour: always re-grab a
    # monitored item whose file is missing. A deliberate Jellyseerr re-request
    # always re-fetches regardless of this setting.
    refetch_deleted: bool = False


class AutoSyncCfg(BaseModel):
    interval_seconds: int = 900  # 0 disables


class FsWatchCfg(BaseModel):
    """Watch the REAL media storage (not the *arr-visible path) for out-of-band
    deletions — e.g. a manual rm of a wrong-language release on rargate/rar2fs
    backed storage, which Radarr/Sonarr can never notice themselves because they
    only see the FUSE-mounted virtual view and that layer doesn't support
    unlink(). On a detected deletion the bridge triggers a targeted rescan so
    *arr's hasFile flips to false and the item re-enters the normal sync/search
    flow on its own — no manual "remember to rescan" step.

    Disabled by default: needs watch_root bind-mounted read-only into the
    container (this is a real host path, not translated through path_translate
    — point it at the same fs_prefix path_translate already resolves to, e.g.
    /mnt/zzd/share/fin) and the `watchfiles` dependency."""
    enabled: bool = False
    watch_root: str = ""
    # How long a burst of delete events for the same item is allowed to settle
    # before firing ONE rescan (watchfiles' own batching debounce, in seconds —
    # a whole-folder rm fires one event per file, not one for the folder).
    debounce_seconds: float = 5.0
    # How often the real-path -> item_id index (built from *arr's own path/
    # episodefile records) is rebuilt, so a movie/series added since the last
    # rebuild is still matchable.
    reindex_interval_seconds: int = 900


class AlertingCfg(BaseModel):
    """Periodically checks the bridge's own /metrics staleness canary plus
    rargate's status file for stuck releases, and pushes a notification when
    either goes non-zero — closing the gap where that data existed but nothing
    surfaced it (the class of incident behind this feature: a series' tracking
    sat frozen for a long time and nobody was told).

    method picks how the alert actually gets delivered, kept as a named
    dispatch so a new backend is a small addition, not a redesign:
      - "file": write the current problem state to alert_file as JSON. Used
        because unRAID's own notify script is a host-side PHP tool tied to
        /boot/config and /tmp/notifications — too much host state to bind-mount
        into a container — so a small host-side script/cron reads this file
        and calls notify natively instead (see deploy/alert-notify.sh).
        Dedup/cooldown is the READER's job (compare against what it last
        notified); this side just truthfully reports current state every check.
      - "webhook": not yet implemented — reserved for a future direct HTTP push
        (ntfy/Discord/etc.), which wouldn't need the host-side script at all.
    """
    enabled: bool = False
    method: str = "file"  # "file" | "webhook" (webhook not yet implemented)
    check_interval_seconds: int = 600
    alert_file: str = "/mnt/cache/dc-bridge/pending_alerts.json"
    rargate_status_file: str = ""  # e.g. /mnt/cache/rargate/rargate-status.json; "" = skip that check
    # rargate adds a release to stuck_releases the moment SFV validation has
    # failed 3 times — as little as ~20s into a large, perfectly healthy
    # in-progress download (seen live: two Harry Potter releases mid-transfer
    # both tripped it within 20-30s). Only count a release toward the alert
    # once it's been stuck at least this long — a real dead/incomplete
    # release stays stuck indefinitely, so this only delays the alert for a
    # genuine problem while filtering out every ordinary big download's
    # first few seconds.
    rargate_stuck_min_minutes: float = 30.0
    webhook_url: str = ""  # reserved for method="webhook"


class LoggingCfg(BaseModel):
    """File logging, on top of stdout (docker logs). Empty log_file = stdout only.
    The file resets on each start and rotates by size."""
    log_file: str = "/config/dc-bridge.log"
    max_size_mb: int = 50


class AutoApproveCfg(BaseModel):
    """Auto-approve PENDING Jellyseerr requests so they flow into *arr and get
    downloaded without manual approval. Movies are always approved; a TV request
    is approved only when its requested seasons total <= tv_max_episodes (season 0
    specials excluded), so a huge series isn't grabbed automatically. Disabled by
    default. Requires jellyseerr.url/api_key."""
    enabled: bool = False
    tv_max_episodes: int = 10


class ChildrenRoutingCfg(BaseModel):
    """Route children's content to dedicated *arr root folders by genre. When a
    movie/series carries any of `genres`, the bridge relocates its Radarr/Sonarr
    entry to the matching root (metadata move, moveFiles=false) so the download —
    and *arr's own management — lands there. Empty roots/genres disable it."""
    genres: list[str] = Field(default_factory=list)  # e.g. ["Family"]; empty disables
    movies_root: str = ""   # Radarr root, e.g. /share/Kids/Movies
    series_root: str = ""   # Sonarr root, e.g. /share/Kids/Series


class FiltersCfg(BaseModel):
    """Release denylists. A scene tag NOT listed is kept, so Nordic/East-Asian/MULTi
    tags are absent from the defaults on purpose. An empty list disables that filter."""
    # Foreign-DUB scene tags to reject (whole-token, case-insensitive).
    reject_dub_tags: list[str] = Field(default_factory=lambda: [
        "GERMAN", "FRENCH", "ITALIAN", "SPANISH", "POLISH", "RUSSIAN", "CZECH",
        "HUNGARIAN", "PORTUGUESE", "BRAZILIAN", "TURKISH", "DUTCH", "UKRAINIAN",
        "ROMANIAN", "BULGARIAN", "HINDI", "DANSK",
        "PL", "PLDUB", "PLSUB", "GER", "ITA", "SPA", "FRE", "RUS", "CZ", "HUN", "RO", "UA", "HEB",
    ])
    # Subtitle-language stems to reject on English-audio releases; each matches
    # "<stem>sub"/"<stem>subs" with an optional dot (DK -> DKsubs, DK.SUBS).
    reject_sub_tags: list[str] = Field(default_factory=lambda: ["DK", "DANiSH"])
    # Adult/porn scene tags to reject (whole-token). A request whose own title
    # carries one of these tags is exempt so its releases still match.
    reject_adult_tags: list[str] = Field(default_factory=lambda: ["XXX"])


class MatchCfg(BaseModel):
    """Match-correctness tuning. Most matching guards (movie title-at-start,
    anchored TV title, movie-vs-TV reject) are deliberately NOT configurable —
    they encode correctness, not taste, and loosening them re-opens wrong-grab
    bugs. The knobs here have a legitimate spread of user preference."""
    # Deprecated, no effect: a Season 0 special is grabbed when it is monitored
    # in Sonarr and either the series has an active Jellyseerr request (e.g. its
    # Specials season) or the bridge linked it to a requested season (below;
    # those are searched even after the request completes). Kept so old configs load.
    grab_specials: bool = False
    # Requesting a season in Jellyseerr also monitors (and so grabs) the Season 0
    # specials that belong to it, by Sonarr's placement fields or air date
    # (helpers.special_season_for). Only requests created on/after
    # specials_with_season_since (YYYY-MM-DD; empty = every active request), so
    # turning this on doesn't backfill specials for the whole existing library.
    specials_with_season: bool = True
    specials_with_season_since: str = ""
    # A movie's year, or (when tv_year_guard is on) a TV release's year if it
    # carries one, must be within ±this of the request/episode's broadcast year.
    year_tolerance: int = 1
    # Reject a TV release that carries a YEAR not within year_tolerance of the
    # specific episode's broadcast year — catches a same-titled remake produced
    # in a different year (e.g. a 2008 English "Wallander" release grabbed for
    # a 2005-aired episode of the Swedish original). A release with NO year is
    # never rejected by this (standard SxxExx naming legitimately omits it);
    # only a present, wrong year is a signal. Complements, not replaces,
    # require_release_tags — plenty of wrong-remake releases carry no year at
    # all and still need a tag override. False disables the guard entirely.
    tv_year_guard: bool = True
    # Title-word comparison tolerates a single trailing 's' between a title word
    # and the release's word ("fotboll" vs "fotbolls-EM") — Swedish-style compound
    # linking a scene release may render either way. False = exact words only.
    loose_trailing_s: bool = True
    # Don't search a movie until this many DAYS after its release date (digital,
    # else physical/cinema) — the movie equivalent of poller.air_offset_hours.
    # Scene WEB releases land around the digital date; bump this up if they tend to
    # appear later. 0 = search from the release date. Fractions allowed (0.5 = 12h).
    movie_release_offset_days: float = 0
    # Per-item required release tag(s), keyed by the bridge's item id (e.g.
    # "sonarr:845", as printed in its log lines). A release for that item must
    # carry at least one of the listed tags (same whole-token, case-insensitive
    # matching as filters.reject_dub_tags) or it's rejected. For a title that
    # collides with a differently-produced show of the same name (e.g. a
    # foreign original vs. an English-language remake, both plainly titled
    # "Wallander") where *arr's own language metadata can't be trusted to tell
    # them apart — Sonarr reported originalLanguage=English for the Swedish
    # 2005 series, so automatic detection isn't an option here.
    require_release_tags: dict[str, list[str]] = Field(default_factory=dict)
    # Per-item extra hub search titles, keyed by item id like the above — for a
    # series/movie released under a title *arr doesn't know (e.g. the original
    # Swedish "Vi pa Saltkrakan" for "Life on Seacrow Island", whose TMDB alt
    # titles only carry a German one). Tried FIRST, before the canonical title
    # and the TMDB alt titles, and not counted against alt_title_search_limit.
    extra_search_titles: dict[str, list[str]] = Field(default_factory=dict)
    # Single-season series (miniseries): treat a "Part N" or bare "EN" release
    # ("Title.1989.Part1.1080p...", "Title.E01.SWEDiSH...") as S01E0N, and search
    # the bare title (then "<title> Part") when the SxxExx searches find nothing.
    miniseries_part_numbering: bool = True


class Config(BaseModel):
    bridge: BridgeCfg = BridgeCfg()
    airdcpp: AirDCPPCfg
    sonarr: ArrCfg
    radarr: ArrCfg
    path_map: PathMap
    path_translate: list[PathTranslate] = Field(default_factory=list)
    quality: QualityCfg
    poller: PollerCfg = PollerCfg()
    auto_sync: AutoSyncCfg = AutoSyncCfg()
    fs_watch: FsWatchCfg = FsWatchCfg()
    alerting: AlertingCfg = AlertingCfg()
    jellyseerr: JellyseerrCfg = JellyseerrCfg()
    children_routing: ChildrenRoutingCfg = ChildrenRoutingCfg()
    logging: LoggingCfg = LoggingCfg()
    auto_approve: AutoApproveCfg = AutoApproveCfg()
    filters: FiltersCfg = FiltersCfg()
    match: MatchCfg = MatchCfg()


def load_config(path: str = "/config/config.yaml") -> Config:
    with open(path) as f:
        return Config.model_validate(yaml.safe_load(f))
