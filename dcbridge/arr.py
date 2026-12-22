"""Sonarr/Radarr/Jellyseerr interaction: sync, auto-approve, rescan, reconcile, availability, children routing."""
from __future__ import annotations
import logging
import time
from datetime import UTC, datetime
from pathlib import Path
from typing import Optional
import httpx
log = logging.getLogger("dc_bridge")
from dcbridge.config import (
    ChildrenRoutingCfg,
    Config,
)
from dcbridge.helpers import (
    special_season_for,
    _EPOCH_ISO,
    _fetch_quality_profiles,
    _iso_to_epoch,
    _truncate,
    _utc_iso,
    folder_name_is_scene_safe,
    season_of_episode_key,
    title_to_folder_name,
)
from dcbridge.util import (
    arr_to_fs,
    http_session,
)
from dcbridge.state import (
    State,
)


def _is_children_genre(genres: Optional[list], want: list[str]) -> bool:
    g = {x.lower() for x in (genres or [])}
    return any(w.lower() in g for w in want)


def _movie_year(m: dict) -> Optional[int]:
    """The movie's year for the release year-guard. Radarr reports year 0 for an
    announced film with no dates yet (e.g. "Road House 2", requested 2026-12-06,
    TMDB says 2027). 0 must not reach the poller as "unknown, allow anything":
    that let 'Road.House.2024...' through for "Road House 2". Fall back to the
    year of the first known release date; None when there is none at all (the
    poller then refuses to grab - no real release can exist yet)."""
    y = m.get("year")
    if y:
        return int(y)
    for k in ("inCinemas", "digitalRelease", "physicalRelease"):
        d = m.get(k) or ""
        if len(d) >= 4 and d[:4].isdigit() and d[:4] != "9999":
            return int(d[:4])
    return None


def _movie_release_date(m: dict) -> Optional[str]:
    """Web/disc availability date (ISO UTC) — used for both the pre-release gate and
    content-age back-off. Prefer digitalRelease (when WEB scene releases appear),
    then physicalRelease, then inCinemas, then <year>-01-01; None when unknown.
    Deliberately NOT the earliest date: a film that left cinemas months ago but just
    hit digital should count as freshly available, not old."""
    for k in ("digitalRelease", "physicalRelease", "inCinemas"):
        if m.get(k):
            return m[k]
    y = m.get("year")
    return f"{int(y)}-01-01T00:00:00Z" if y else None


def _alt_titles(entity: dict) -> list[str]:
    """Extract TMDB's alternate titles (e.g. regional/translated names) from a
    Radarr movie's or Sonarr series' alternateTitles array. Scene releases
    sometimes follow one of these instead of the canonical title, so the
    poller retries with them when the canonical title's hub search misses."""
    seen: set[str] = set()
    out: list[str] = []
    for t in entity.get("alternateTitles") or []:
        title = (t.get("title") or "").strip()
        if title and title not in seen:
            seen.add(title)
            out.append(title)
    return out


def _named_profile_priority(profile_name: str, by_name: dict, app: str) -> Optional[list]:
    """Resolve quality.profile_name to its priority list. None means 'not using a
    named profile' — fall back to each item's own assigned profile. Warns (once per
    sync) if a name is set but absent in this app."""
    if not profile_name:
        return None
    prio = by_name.get(profile_name)
    if prio is None:
        log.warning(
            "%s sync: quality.profile_name %r not found (have %s); "
            "falling back to each item's assigned profile",
            app, profile_name, sorted(n for n in by_name if n),
        )
        return None
    return prio


async def route_children_movie(
    url: str, h: dict, http: httpx.AsyncClient, cr: ChildrenRoutingCfg, movie: dict
) -> Optional[str]:
    """If `movie` is a children's title not already under the children's movies
    root, relocate it in Radarr (rootFolderPath + path, moveFiles=false) and return
    the new rootFolderPath. Returns None when disabled / not children's / already
    routed / already has a file (don't orphan an existing download)."""
    if not (cr.movies_root and cr.genres):
        return None
    if not _is_children_genre(movie.get("genres"), cr.genres):
        return None
    new_root = cr.movies_root.rstrip("/")
    if (movie.get("rootFolderPath") or "").rstrip("/") == new_root:
        return None
    if movie.get("hasFile"):
        log.debug("children-route: movie %r already has a file; leaving it put", movie.get("title"))
        return None
    folder = Path(movie.get("path") or "").name
    body = dict(movie)
    body["rootFolderPath"] = new_root
    body["path"] = f"{new_root}/{folder}" if folder else new_root
    try:
        r = await http.put(
            f"{url}/api/v3/movie/{movie['id']}", headers=h,
            params={"moveFiles": "false"}, json=body,
        )
        if r.status_code in (200, 201, 202):
            log.info("children-route: moved movie %r -> %s", movie.get("title"), body["path"])
            return new_root
        log.warning("children-route: PUT movie %s -> %s %s", movie.get("id"), r.status_code, _truncate(r.text))
    except Exception as e:
        log.warning("children-route movie %s failed: %s", movie.get("id"), e)
    return None


async def route_children_series(
    url: str, h: dict, http: httpx.AsyncClient, cr: ChildrenRoutingCfg, series: dict
) -> Optional[str]:
    """As route_children_movie but for a Sonarr series — relocate to the children's
    series root and return the new series path. Skips when the series already has
    any episode file (don't orphan existing downloads)."""
    if not (cr.series_root and cr.genres):
        return None
    if not _is_children_genre(series.get("genres"), cr.genres):
        return None
    new_root = cr.series_root.rstrip("/")
    cur_path = (series.get("path") or "").rstrip("/")
    if cur_path == new_root or cur_path.startswith(new_root + "/"):
        return None
    if (series.get("statistics") or {}).get("episodeFileCount"):
        log.debug("children-route: series %r already has file(s); leaving it put", series.get("title"))
        return None
    folder = Path(cur_path).name if cur_path else ""
    new_path = f"{new_root}/{folder}" if folder else new_root
    body = dict(series)
    body["rootFolderPath"] = new_root
    body["path"] = new_path
    try:
        r = await http.put(
            f"{url}/api/v3/series/{series['id']}", headers=h,
            params={"moveFiles": "false"}, json=body,
        )
        if r.status_code in (200, 201, 202):
            log.info("children-route: moved series %r -> %s", series.get("title"), new_path)
            return new_path
        log.warning("children-route: PUT series %s -> %s %s", series.get("id"), r.status_code, _truncate(r.text))
    except Exception as e:
        log.warning("children-route series %s failed: %s", series.get("id"), e)
    return None


async def _sync_sonarr(cfg: Config, state: State, http: httpx.AsyncClient) -> dict:
    """Pull all monitored series from sonarr, register as tracked items, and
    mark each already-downloaded episode as completed.

    A series with nothing currently wanted (no monitored-missing aired episode)
    and nothing scheduled (no known next air date, not even an undated TBA
    placeholder) is dropped instead of tracked: whatever was requested is fully
    delivered, and there's no confirmed future content to wait for. This is
    re-evaluated from Sonarr's live episode list every sync, so it's not a
    one-way door — the moment a new season is actually requested and Sonarr
    starts monitoring real (or TBA) episodes for it, the series is picked back
    up automatically on the next sync. An ongoing/mid-season show never hits
    this: it always has either an aired-but-missing episode or a next_air date
    until its current run is fully downloaded.
    """
    url = cfg.sonarr.url.rstrip("/")
    key = cfg.sonarr.api_key
    if not key:
        return {"error": "sonarr.api_key not configured"}
    h = {"X-Api-Key": key}
    r = await http.get(f"{url}/api/v3/series", headers=h)
    r.raise_for_status()
    series_list = r.json()
    profiles_by_id, profiles_by_name = await _fetch_quality_profiles(url, h, http)
    named_priority = _named_profile_priority(cfg.quality.profile_name, profiles_by_name, "sonarr")
    added = 0
    skipped = 0
    dropped_complete = 0
    pre_completed = 0
    for s in series_list:
        if not s.get("monitored"):
            skipped += 1
            continue
        sid = s["id"]
        item_id = f"sonarr:{sid}"
        title = s.get("title") or "?"
        # Children's-genre routing: relocate the series to the kids' Sonarr root
        # before we derive the target, so the download nests under it.
        routed = await route_children_series(url, h, http, cfg.children_routing, s)
        if routed:
            s["path"] = routed
        # Fix a non-scene-safe folder name (e.g. non-ASCII "Midgård") before
        # deriving the download target, same spot as children-routing above.
        # Gate on the folder name already in hand: reconcile re-fetches the
        # series itself, so calling it unconditionally cost one Sonarr GET per
        # series per sync for a condition that is almost never true.
        arr_path = s.get("path") or ""
        if arr_path and not folder_name_is_scene_safe(Path(arr_path).name):
            fixed = await reconcile_series_ascii_path(cfg, item_id)
            if fixed:
                s["path"] = fixed
                arr_path = fixed
        if not arr_path:
            log.warning("sonarr sync: series %s (%s) has no path; skipping", sid, title)
            skipped += 1
            continue
        target_dir_fs = arr_to_fs(arr_path, cfg.path_translate)

        # Walk every episode BEFORE deciding whether to (keep) track this series:
        # mark already-downloaded ones completed, and from the monitored-but-missing
        # ones derive the air-date gate — air_anchor_utc = newest wanted episode
        # that has ALREADY aired; next_air_utc = soonest wanted episode still to
        # air. Season 0 specials are ignored (never queued).
        rep = await http.get(f"{url}/api/v3/episode", params={"seriesId": sid}, headers=h)
        if rep.status_code != 200:
            # Can't confirm completion OR outstanding work from a failed fetch —
            # touching nothing (vs. a prior stale bug that silently zeroed
            # air_anchor/next_air/wanted_keys here) avoids both a false-complete
            # eviction and a false-empty search set on a transient Sonarr hiccup.
            log.warning(
                "sonarr sync: episode fetch for %s (%s) -> %s; leaving tracking state untouched",
                sid, title, rep.status_code,
            )
            skipped += 1
            continue

        air_anchor: str | None = None
        next_air: str | None = None
        wanted_keys: list[str] = []  # monitored, no file, already aired (+offset)
        episode_years: dict[str, int] = {}  # ekey -> broadcast year, for the TV year guard
        special_titles: dict[str, str] = {}  # wanted S00 key -> special's title
        now_e = int(time.time())
        offset = int(cfg.poller.air_offset_hours * 3600)
        for ep in rep.json():
            season = ep.get("seasonNumber")
            epnum = ep.get("episodeNumber")
            if season is None or epnum is None:
                continue
            ekey = f"S{int(season):02d}E{int(epnum):02d}"
            air = ep.get("airDateUtc")
            if air and air[:4].isdigit():
                episode_years[ekey] = int(air[:4])
            if ep.get("hasFile"):
                await state.mark_completed(item_id, ekey, None, "(pre-existing)")
                pre_completed += 1
                continue
            if not ep.get("monitored"):
                continue
            # A monitored Season 0 special is wanted: Sonarr leaves specials
            # unmonitored unless someone asked for them (Jellyseerr's Specials
            # season, a season-linked special, or by hand). Keep its title —
            # scene releases usually name a special by title, not S00Exx.
            if int(season) == 0:
                special_titles[ekey] = ep.get("title") or ""
            if not air:
                # Undated (TBA) -> treat as available now (sentinel anchor).
                if air_anchor is None:
                    air_anchor = _EPOCH_ISO
                wanted_keys.append(ekey)
                continue
            # Searchable only at airdate + configured offset.
            eff_e = _iso_to_epoch(air) + offset
            eff = _utc_iso(eff_e)
            if eff_e > now_e:
                if next_air is None or eff < next_air:
                    next_air = eff
            else:
                if air_anchor is None or eff > air_anchor:
                    air_anchor = eff
                wanted_keys.append(ekey)

        if not wanted_keys and next_air is None:
            # Nothing outstanding, nothing scheduled: whatever was requested is
            # fully delivered and no future season is known/requested yet. Drop
            # it — see docstring for why this isn't a one-way door.
            if await state.get_item(item_id):
                await state.remove_item(item_id)
                log.info(
                    "sonarr sync: %s fully delivered, nothing scheduled -> dropped from tracking",
                    title,
                )
            dropped_complete += 1
            skipped += 1
            continue

        await state.add_item(
            id_=item_id,
            kind="tv",
            title=title,
            target_dir_fs=target_dir_fs,
            monitored_keys=None,
            year=s.get("year"),
        )
        added += 1
        await state.set_tv_air(item_id, air_anchor, next_air)
        await state.set_monitored_keys(item_id, wanted_keys)
        await state.set_episode_air_years(item_id, episode_years)
        await state.set_special_titles(item_id, special_titles)
        await state.set_alt_titles(item_id, _alt_titles(s))
        await state.set_quality_priority(
            item_id,
            named_priority if named_priority is not None
            else (profiles_by_id.get(s.get("qualityProfileId")) or []),
        )
        await state.set_last_synced_at(item_id, int(time.time()))
    log.info(
        "sonarr sync: %d series tracked, %d skipped (%d dropped as fully delivered), %d episodes pre-marked completed",
        added,
        skipped,
        dropped_complete,
        pre_completed,
    )
    return {
        "tracked": added,
        "skipped": skipped,
        "dropped_complete": dropped_complete,
        "pre_completed_episodes": pre_completed,
    }


async def _sync_radarr(cfg: Config, state: State, http: httpx.AsyncClient) -> dict:
    """Pull all monitored movies from radarr, register as tracked items, and
    mark already-downloaded movies as completed.

    A movie that already has a file is dropped instead of tracked: unlike a TV
    series, a movie never gets "another season" — once it's on disk there is
    nothing left this bridge could ever usefully search for again. (The poller
    already treated a completed movie as a permanent no-op via the completed-table
    fast-skip; this just stops it from also occupying a slot in the tracked list.)
    """
    url = cfg.radarr.url.rstrip("/")
    key = cfg.radarr.api_key
    if not key:
        return {"error": "radarr.api_key not configured"}
    h = {"X-Api-Key": key}
    r = await http.get(f"{url}/api/v3/movie", headers=h)
    r.raise_for_status()
    movies = r.json()
    profiles_by_id, profiles_by_name = await _fetch_quality_profiles(url, h, http)
    named_priority = _named_profile_priority(cfg.quality.profile_name, profiles_by_name, "radarr")
    added = 0
    skipped = 0
    dropped_complete = 0
    pre_completed = 0
    for m in movies:
        if not m.get("monitored"):
            skipped += 1
            continue
        mid = m["id"]
        item_id = f"radarr:{mid}"
        title = m.get("title") or "?"
        if m.get("hasFile"):
            if await state.get_item(item_id):
                await state.remove_item(item_id)
                log.info("radarr sync: %s already downloaded -> dropped from tracking", title)
            dropped_complete += 1
            pre_completed += 1
            skipped += 1
            continue
        # Children's-genre routing: relocate the movie to the kids' Radarr root
        # before we derive the target, so the download lands under it.
        routed = await route_children_movie(url, h, http, cfg.children_routing, m)
        if routed:
            m["rootFolderPath"] = routed
        # Use the root folder, not the "Title (Year)" wrapper — see handler note.
        arr_root = m.get("rootFolderPath") or ""
        if not arr_root:
            fp = m.get("folderPath") or m.get("path") or ""
            if fp:
                arr_root = str(Path(fp).parent)
        if not arr_root:
            log.warning("radarr sync: movie %s (%s) has no root/folder path; skipping", mid, title)
            skipped += 1
            continue
        target_dir_fs = arr_to_fs(arr_root, cfg.path_translate)
        await state.add_item(
            id_=item_id,
            kind="movie",
            title=title,
            target_dir_fs=target_dir_fs,
            monitored_keys=["movie"],
            year=_movie_year(m),
        )
        await state.set_quality_priority(
            item_id,
            named_priority if named_priority is not None
            else (profiles_by_id.get(m.get("qualityProfileId")) or []),
        )
        await state.set_release_date(item_id, _movie_release_date(m))
        await state.set_alt_titles(item_id, _alt_titles(m))
        await state.set_last_synced_at(item_id, int(time.time()))
        added += 1
    log.info(
        "radarr sync: %d movies tracked, %d skipped (%d dropped as already downloaded), %d pre-marked completed",
        added,
        skipped,
        dropped_complete,
        pre_completed,
    )
    return {
        "tracked": added,
        "skipped": skipped,
        "dropped_complete": dropped_complete,
        "pre_completed_movies": pre_completed,
    }


async def resync_one_series(cfg: Config, state: State, sid: str) -> bool:
    """Immediate, single-series equivalent of _sync_sonarr's per-item work.

    A fresh request must supersede the periodic (~15 min) sync, not wait for
    it: _sync_sonarr only touches the whole catalog on its own schedule, so an
    item whose cached monitored_keys predates a just-requested new season can
    sit there stale until the next cycle happens to run. Called from the
    react_to_* paths right before poll_item, this re-fetches just this one
    series + its episodes straight from Sonarr and writes fresh
    monitored_keys/air_anchor/next_air/episode_years, so the very next
    poll_item call already sees current data instead of relying solely on
    poll_item's own live-fallback (sonarr_monitored_missing_keys), which only
    covers the fully-unaired-series case.

    Returns True if the series ended up with something wanted/scheduled
    (state written), False otherwise (not monitored, no path, fetch failed, or
    genuinely nothing outstanding right now) — mirrors _sync_sonarr's own
    don't-touch-existing-state-on-failure caution."""
    if not cfg.sonarr.api_key or not sid.isdigit():
        return False
    url = cfg.sonarr.url.rstrip("/")
    h = {"X-Api-Key": cfg.sonarr.api_key}
    item_id = f"sonarr:{sid}"
    async with http_session() as http:
        r = await http.get(f"{url}/api/v3/series/{sid}", headers=h)
        if r.status_code != 200:
            log.warning("resync_one_series %s: GET series -> %s", sid, r.status_code)
            return False
        s = r.json()
        if not s.get("monitored"):
            return False
        title = s.get("title") or "?"
        routed = await route_children_series(url, h, http, cfg.children_routing, s)
        if routed:
            s["path"] = routed
        arr_path = s.get("path") or ""
        if arr_path and not folder_name_is_scene_safe(Path(arr_path).name):
            fixed = await reconcile_series_ascii_path(cfg, item_id)
            if fixed:
                s["path"] = fixed
                arr_path = fixed
        if not arr_path:
            log.warning("resync_one_series %s (%s): no path; skipping", sid, title)
            return False
        target_dir_fs = arr_to_fs(arr_path, cfg.path_translate)

        rep = await http.get(f"{url}/api/v3/episode", params={"seriesId": sid}, headers=h)
        if rep.status_code != 200:
            log.warning(
                "resync_one_series %s (%s): episode fetch -> %s", sid, title, rep.status_code,
            )
            return False

        air_anchor: str | None = None
        next_air: str | None = None
        wanted_keys: list[str] = []
        episode_years: dict[str, int] = {}
        special_titles: dict[str, str] = {}
        now_e = int(time.time())
        offset = int(cfg.poller.air_offset_hours * 3600)
        for ep in rep.json():
            season = ep.get("seasonNumber")
            epnum = ep.get("episodeNumber")
            if season is None or epnum is None:
                continue
            ekey = f"S{int(season):02d}E{int(epnum):02d}"
            air = ep.get("airDateUtc")
            if air and air[:4].isdigit():
                episode_years[ekey] = int(air[:4])
            if ep.get("hasFile"):
                await state.mark_completed(item_id, ekey, None, "(pre-existing)")
                continue
            if not ep.get("monitored"):
                continue
            # A monitored Season 0 special is wanted: Sonarr leaves specials
            # unmonitored unless someone asked for them (Jellyseerr's Specials
            # season, a season-linked special, or by hand). Keep its title —
            # scene releases usually name a special by title, not S00Exx.
            if int(season) == 0:
                special_titles[ekey] = ep.get("title") or ""
            if not air:
                if air_anchor is None:
                    air_anchor = _EPOCH_ISO
                wanted_keys.append(ekey)
                continue
            eff_e = _iso_to_epoch(air) + offset
            eff = _utc_iso(eff_e)
            if eff_e > now_e:
                if next_air is None or eff < next_air:
                    next_air = eff
            else:
                if air_anchor is None or eff > air_anchor:
                    air_anchor = eff
                wanted_keys.append(ekey)

        if not wanted_keys and next_air is None:
            return False

        profiles_by_id, profiles_by_name = await _fetch_quality_profiles(url, h, http)
        named_priority = _named_profile_priority(cfg.quality.profile_name, profiles_by_name, "sonarr")

        await state.add_item(
            id_=item_id, kind="tv", title=title, target_dir_fs=target_dir_fs,
            monitored_keys=None, year=s.get("year"),
        )
        await state.set_tv_air(item_id, air_anchor, next_air)
        await state.set_monitored_keys(item_id, wanted_keys)
        await state.set_episode_air_years(item_id, episode_years)
        await state.set_special_titles(item_id, special_titles)
        await state.set_alt_titles(item_id, _alt_titles(s))
        await state.set_quality_priority(
            item_id,
            named_priority if named_priority is not None
            else (profiles_by_id.get(s.get("qualityProfileId")) or []),
        )
        await state.set_last_synced_at(item_id, int(time.time()))
    log.info(
        "resync_one_series %s (%s): %d key(s) wanted (superseding periodic sync)",
        sid, title, len(wanted_keys),
    )
    return True


async def resync_one_movie(cfg: Config, state: State, mid: str) -> bool:
    """Immediate, single-movie equivalent of _sync_radarr's per-item work — same
    supersede-the-periodic-sync rationale as resync_one_series."""
    if not cfg.radarr.api_key or not mid.isdigit():
        return False
    url = cfg.radarr.url.rstrip("/")
    h = {"X-Api-Key": cfg.radarr.api_key}
    item_id = f"radarr:{mid}"
    async with http_session() as http:
        r = await http.get(f"{url}/api/v3/movie/{mid}", headers=h)
        if r.status_code != 200:
            log.warning("resync_one_movie %s: GET movie -> %s", mid, r.status_code)
            return False
        m = r.json()
        if not m.get("monitored"):
            return False
        title = m.get("title") or "?"
        if m.get("hasFile"):
            return False  # already delivered — nothing to supersede
        routed = await route_children_movie(url, h, http, cfg.children_routing, m)
        if routed:
            m["rootFolderPath"] = routed
        arr_root = m.get("rootFolderPath") or ""
        if not arr_root:
            fp = m.get("folderPath") or m.get("path") or ""
            if fp:
                arr_root = str(Path(fp).parent)
        if not arr_root:
            log.warning("resync_one_movie %s (%s): no root/folder path; skipping", mid, title)
            return False
        target_dir_fs = arr_to_fs(arr_root, cfg.path_translate)
        profiles_by_id, profiles_by_name = await _fetch_quality_profiles(url, h, http)
        named_priority = _named_profile_priority(cfg.quality.profile_name, profiles_by_name, "radarr")
        await state.add_item(
            id_=item_id, kind="movie", title=title, target_dir_fs=target_dir_fs,
            monitored_keys=["movie"], year=_movie_year(m),
        )
        await state.set_quality_priority(
            item_id,
            named_priority if named_priority is not None
            else (profiles_by_id.get(m.get("qualityProfileId")) or []),
        )
        await state.set_release_date(item_id, _movie_release_date(m))
        await state.set_alt_titles(item_id, _alt_titles(m))
        await state.set_last_synced_at(item_id, int(time.time()))
    log.info("resync_one_movie %s (%s): superseding periodic sync", mid, title)
    return True


async def fetch_movie_item(cfg: Config, movie_id: str) -> Optional[dict]:
    """A fresh, ephemeral item dict for ONE Radarr movie, in the shape
    list_release_candidates/select_release expect — built straight from
    Radarr, never touching tracked_items. Unlike resync_one_movie, this
    works for ANY movie, including one that already hasFile (the whole
    point of "check other releases" is browsing alternatives to something
    you already have) and doesn't require `monitored` — a human explicitly
    asking for this item is reason enough. Returns None if the movie
    doesn't exist, or has no resolvable root folder."""
    if not cfg.radarr.api_key or not movie_id.isdigit():
        return None
    url = cfg.radarr.url.rstrip("/")
    h = {"X-Api-Key": cfg.radarr.api_key}
    async with http_session() as http:
        r = await http.get(f"{url}/api/v3/movie/{movie_id}", headers=h)
        if r.status_code != 200:
            log.warning("fetch_movie_item %s: GET movie -> %s", movie_id, r.status_code)
            return None
        m = r.json()
        arr_root = m.get("rootFolderPath") or ""
        if not arr_root:
            fp = m.get("folderPath") or m.get("path") or ""
            if fp:
                arr_root = str(Path(fp).parent)
        if not arr_root:
            log.warning("fetch_movie_item %s (%s): no root/folder path", movie_id, m.get("title"))
            return None
        target_dir_fs = arr_to_fs(arr_root, cfg.path_translate)
        profiles_by_id, profiles_by_name = await _fetch_quality_profiles(url, h, http)
        named_priority = _named_profile_priority(cfg.quality.profile_name, profiles_by_name, "radarr")
    return {
        "id": f"radarr:{movie_id}", "kind": "movie", "title": m.get("title") or "?",
        "year": _movie_year(m), "target_dir_fs": target_dir_fs, "alt_titles": _alt_titles(m),
        "quality_priority": named_priority if named_priority is not None
        else (profiles_by_id.get(m.get("qualityProfileId")) or []),
    }


async def fetch_series_item(cfg: Config, series_id: str) -> Optional[dict]:
    """Same as fetch_movie_item, for ONE Sonarr series — works regardless
    of hasFile/monitored, since browsing alternatives for an episode you
    already have is exactly the point. episode_air_years is populated so
    match.tv_year_guard still applies to a hand-picked release the same as
    an automatic one. Returns None if the series doesn't exist or has no
    resolvable path."""
    if not cfg.sonarr.api_key or not series_id.isdigit():
        return None
    url = cfg.sonarr.url.rstrip("/")
    h = {"X-Api-Key": cfg.sonarr.api_key}
    async with http_session() as http:
        r = await http.get(f"{url}/api/v3/series/{series_id}", headers=h)
        if r.status_code != 200:
            log.warning("fetch_series_item %s: GET series -> %s", series_id, r.status_code)
            return None
        s = r.json()
        arr_path = s.get("path") or ""
        if not arr_path:
            log.warning("fetch_series_item %s (%s): no path", series_id, s.get("title"))
            return None
        target_dir_fs = arr_to_fs(arr_path, cfg.path_translate)

        episode_years: dict[str, int] = {}
        special_titles: dict[str, str] = {}
        rep = await http.get(f"{url}/api/v3/episode", params={"seriesId": series_id}, headers=h)
        if rep.status_code == 200:
            for ep in rep.json():
                season, epnum = ep.get("seasonNumber"), ep.get("episodeNumber")
                air = ep.get("airDateUtc")
                if season is None or epnum is None:
                    continue
                if int(season) == 0:
                    special_titles[f"S00E{int(epnum):02d}"] = ep.get("title") or ""
                if not air or not air[:4].isdigit():
                    continue
                episode_years[f"S{int(season):02d}E{int(epnum):02d}"] = int(air[:4])

        profiles_by_id, profiles_by_name = await _fetch_quality_profiles(url, h, http)
        named_priority = _named_profile_priority(cfg.quality.profile_name, profiles_by_name, "sonarr")
    return {
        "id": f"sonarr:{series_id}", "kind": "tv", "title": s.get("title") or "?",
        "alt_titles": _alt_titles(s),
        "year": s.get("year"), "target_dir_fs": target_dir_fs,
        "episode_air_years": episode_years,
        "special_titles": special_titles,
        "quality_priority": named_priority if named_priority is not None
        else (profiles_by_id.get(s.get("qualityProfileId")) or []),
    }


async def _count_requested_episodes(
    base: str, h: dict, http: httpx.AsyncClient, tmdb_id, seasons: list,
) -> Optional[int]:
    """Total episodes across the requested season numbers (season 0 specials
    excluded), via Jellyseerr's TV details. None if it can't be determined."""
    want = {s.get("seasonNumber") for s in (seasons or []) if s.get("seasonNumber")}
    if not tmdb_id or not want:
        return None
    try:
        r = await http.get(f"{base}/api/v1/tv/{tmdb_id}", headers=h)
        if r.status_code != 200:
            return None
        total = 0
        for s in (r.json().get("seasons") or []):
            if s.get("seasonNumber") in want:
                total += int(s.get("episodeCount") or 0)
        return total
    except Exception:
        return None


async def auto_approve_requests(cfg: Config, http: httpx.AsyncClient) -> dict:
    """Approve PENDING Jellyseerr requests so they flow into *arr and download:
    movies always; a TV request only when its requested seasons total
    <= tv_max_episodes. Runs before the syncs so newly-approved items are picked
    up the same cycle. No-op unless auto_approve.enabled."""
    aa = cfg.auto_approve
    js = cfg.jellyseerr
    if not (aa.enabled and js.url and js.api_key):
        return {"skipped": "disabled"}
    base = js.url.rstrip("/")
    h = {"X-Api-Key": js.api_key}
    approved = 0
    left_pending = 0
    skip = 0
    while True:
        try:
            r = await http.get(
                f"{base}/api/v1/request",
                params={"filter": "pending", "take": 100, "skip": skip},
                headers=h,
            )
        except Exception as e:
            log.warning("auto-approve: list pending failed: %s", e)
            break
        if r.status_code != 200:
            log.warning("auto-approve: list pending -> %s", r.status_code)
            break
        body = r.json()
        results = body.get("results", []) if isinstance(body, dict) else []
        if not results:
            break
        for req in results:
            req_id = req.get("id")
            media = req.get("media") or {}
            mtype = media.get("mediaType") or req.get("type")
            if mtype == "movie":
                ok, reason = True, "movie"
                eps = None
            elif mtype == "tv":
                eps = await _count_requested_episodes(
                    base, h, http, media.get("tmdbId"), req.get("seasons")
                )
                ok = eps is not None and eps <= aa.tv_max_episodes
                reason = f"tv {eps} ep"
            else:
                ok, reason, eps = False, mtype, None
            if not ok:
                left_pending += 1
                log.info("auto-approve: leaving request %s pending (%s > %s ep)",
                         req_id, eps, aa.tv_max_episodes)
                continue
            try:
                ar = await http.post(f"{base}/api/v1/request/{req_id}/approve", headers=h)
                if ar.status_code in (200, 201):
                    approved += 1
                    log.info("auto-approve: approved request %s (%s)", req_id, reason)
                else:
                    log.warning("auto-approve: approve %s -> %s %s",
                                req_id, ar.status_code, _truncate(ar.text))
            except Exception as e:
                log.warning("auto-approve: approve %s failed: %s", req_id, e)
        page_info = body.get("pageInfo") or {}
        total = int(page_info.get("results") or 0)
        skip += 100
        if skip >= total:
            break
    if approved or left_pending:
        log.info("auto-approve: approved=%d left_pending=%d", approved, left_pending)
    return {"approved": approved, "left_pending": left_pending}


async def link_season_specials(
    cfg: Config, state: State, http: httpx.AsyncClient, item_id: str, seasons: set[int]
) -> list[str]:
    """Monitor in Sonarr the Season 0 specials that belong to the requested
    `seasons` (match.specials_with_season), so the normal sync then wants and
    grabs them. Each special is linked once (state.linked_specials): one the
    user unmonitors afterwards is left alone. Specials already on disk or
    already monitored are skipped. Returns the keys newly monitored."""
    prefix, _, sid = item_id.partition(":")
    seasons = {s for s in seasons if s and s > 0}
    if prefix != "sonarr" or not sid.isdigit() or not seasons or not cfg.sonarr.api_key:
        return []
    base = cfg.sonarr.url.rstrip("/")
    h = {"X-Api-Key": cfg.sonarr.api_key}
    r = await http.get(f"{base}/api/v3/episode", params={"seriesId": sid}, headers=h)
    if r.status_code != 200:
        log.warning("specials: episode fetch for %s -> %s", item_id, r.status_code)
        return []
    eps = r.json()
    starts: dict[int, str] = {}
    for e in eps:
        sn, air = e.get("seasonNumber"), (e.get("airDate") or "")
        if isinstance(sn, int) and sn > 0 and air and (sn not in starts or air < starts[sn]):
            starts[sn] = air
    done = await state.get_linked_specials(item_id)
    ids: list[int] = []
    keys: list[str] = []
    for e in eps:
        if e.get("seasonNumber") != 0 or e.get("hasFile") or e.get("monitored"):
            continue
        key = f"S00E{int(e.get('episodeNumber') or 0):02d}"
        if key in done or special_season_for(e, starts) not in seasons:
            continue
        ids.append(e["id"])
        keys.append(key)
    if not ids:
        return []
    m = await http.put(
        f"{base}/api/v3/episode/monitor", json={"episodeIds": ids, "monitored": True}, headers=h
    )
    if m.status_code not in (200, 202):
        log.warning("specials: monitor %s %s -> %s %s", item_id, keys, m.status_code, _truncate(m.text))
        return []
    await state.add_linked_specials(item_id, keys)
    log.info("specials: %s — monitored %s (linked to requested season(s) %s)",
             item_id, ",".join(keys), ",".join(map(str, sorted(seasons))))
    return keys


def _since_epoch(day: str) -> int:
    """'YYYY-MM-DD' -> epoch seconds (UTC midnight); 0 when empty/invalid."""
    try:
        return int(datetime.strptime(day.strip(), "%Y-%m-%d").replace(tzinfo=UTC).timestamp())
    except (ValueError, AttributeError):
        return 0


def _request_ts(req: dict) -> int:
    """A Jellyseerr request's createdAt as epoch seconds (0 if missing)."""
    created = req.get("createdAt")
    if not created:
        return 0
    try:
        return int(datetime.fromisoformat(created).timestamp())
    except ValueError:
        return 0


async def _sync_jellyseerr(cfg: Config, state: State, http: httpx.AsyncClient) -> dict:
    """Stamp each tracked_item with its Jellyseerr request status (when active).

    Resets all request_status to NULL first, then for each filter in
    `active_statuses` fetches the matching requests (paginated) and sets
    request_status on the matched arr items via media.externalServiceId.

    Match rule:
      Jellyseerr request -> ('movie' or 'tv') + media.externalServiceId
                         -> bridge tracked_item id 'radarr:<id>' / 'sonarr:<id>'
    """
    js = cfg.jellyseerr
    if not js.url or not js.api_key:
        return {"skipped": "jellyseerr.url/api_key not configured"}
    h = {"X-Api-Key": js.api_key}
    base = js.url.rstrip("/")

    # NOTE: we deliberately do NOT clear all statuses up front. That left a window
    # where every item was NULL until the re-stamp finished, and a poller sweep
    # landing in it saw "0 items to search". Instead we keep prior statuses during
    # the fetch, remember which items are active this run, and demote only the
    # now-stale ones atomically at the end (clear_request_statuses_except).
    seen_ids: set[str] = set()
    per_status: dict[str, int] = {}
    matched_total = 0
    unmatched_total = 0
    # TV: union of season numbers across every active request for a series (a
    # show can have more than one active request at once, e.g. season 1 still
    # processing and season 5 freshly approved) — the actual scope of what
    # should be searched, as opposed to whatever Sonarr happens to have
    # monitored (which can include seasons monitored long before this item was
    # ever actively tracked). Applied by the poller via requested_seasons.
    requested_seasons: dict[str, set[int]] = {}
    # Most recent createdAt across every active request for an item. Jellyseerr
    # models each requested TV season as its OWN request object with its own
    # createdAt (a series can accumulate one per season over time), so this must
    # take the max seen per item_id rather than stamping whatever request happens
    # to be processed last -- otherwise a freshly-requested season's timestamp
    # can be overwritten by an older season's request later in the same loop,
    # silently hiding the new request from the "search a freshly-requested item
    # immediately" fast path behind the item's oldest season's age instead.
    request_created_at: dict[str, int] = {}
    # Seasons whose Season 0 specials should come along (match.specials_with_season).
    specials_on = cfg.match.specials_with_season
    specials_since = _since_epoch(cfg.match.specials_with_season_since)
    link_seasons: dict[str, set[int]] = {}
    for status in js.active_statuses:
        seen_in_status = 0
        skip = 0
        page_size = 100
        while True:
            r = await http.get(
                f"{base}/api/v1/request",
                params={"filter": status, "take": page_size, "skip": skip},
                headers=h,
            )
            if r.status_code != 200:
                log.warning(
                    "jellyseerr: filter=%s skip=%d -> %s %s",
                    status,
                    skip,
                    r.status_code,
                    _truncate(r.text),
                )
                break
            body = r.json()
            results = body.get("results", []) if isinstance(body, dict) else []
            if not results:
                break
            for req in results:
                seen_in_status += 1
                media = req.get("media") or {}
                ext_id = media.get("externalServiceId")
                mtype = media.get("mediaType") or req.get("type")
                if ext_id is None or mtype not in ("movie", "tv"):
                    unmatched_total += 1
                    continue
                # Jellyseerr media.status: 1 unknown · 2 pending · 3 processing ·
                # 4 partially available · 5 available. Skip fully-available items
                # for both movies AND TV so the active worklist matches what
                # Jellyseerr's UI calls "not (fully) available". For ongoing TV,
                # when sonarr discovers a new episode it updates Jellyseerr and
                # the series flips back to status=4 (partially available); the
                # auto-sync 15min later puts it back into the worklist.
                media_status = media.get("status")
                if media_status == 5:
                    unmatched_total += 1
                    continue
                prefix = "radarr" if mtype == "movie" else "sonarr"
                item_id = f"{prefix}:{ext_id}"
                ok = await state.set_request_status(item_id, status)
                if ok:
                    matched_total += 1
                    seen_ids.add(item_id)
                    # Remember the Jellyseerr media id so the bridge can flip the
                    # request to "available" once its download lands on disk.
                    await state.set_jellyseerr_media_id(item_id, media.get("id"))
                    if mtype == "tv":
                        nums = {
                            s.get("seasonNumber") for s in (req.get("seasons") or [])
                            if s.get("seasonNumber") is not None
                        }
                        requested_seasons.setdefault(item_id, set()).update(nums)
                        if specials_on and _request_ts(req) >= specials_since:
                            link_seasons.setdefault(item_id, set()).update(nums)
                    # Stamp the request's createdAt so age-based back-off has
                    # a reference timestamp. Jellyseerr returns ISO Z strings.
                    created = req.get("createdAt")
                    if created:
                        try:
                            ts = int(datetime.fromisoformat(created.replace("Z", "+00:00")).timestamp())
                            request_created_at[item_id] = max(request_created_at.get(item_id, 0), ts)
                        except Exception:
                            pass
                else:
                    unmatched_total += 1
            page_info = body.get("pageInfo") or {}
            total = int(page_info.get("results") or 0)
            skip += page_size
            if skip >= total:
                break
        per_status[status] = seen_in_status

    # Atomically demote items that are no longer active this run (no all-NULL window).
    await state.clear_request_statuses_except(seen_ids)
    for item_id, seasons in requested_seasons.items():
        await state.set_requested_seasons(item_id, sorted(seasons))
    for item_id, ts in request_created_at.items():
        await state.set_request_created_at(item_id, ts)
    for item_id, nums in link_seasons.items():
        try:
            if await link_season_specials(cfg, state, http, item_id, nums):
                # Pick the newly monitored specials up now, not at the next sync.
                await resync_one_series(cfg, state, item_id.partition(":")[2])
        except Exception:
            log.exception("specials: linking for %s failed", item_id)

    log.info(
        "jellyseerr sync: per-status=%s matched=%d unmatched=%d",
        per_status,
        matched_total,
        unmatched_total,
    )
    return {
        "per_status_count": per_status,
        "matched_to_tracked": matched_total,
        "unmatched": unmatched_total,
    }


async def sonarr_imported_episode_keys(cfg: Config, item_id: str) -> Optional[set[str]]:
    """SxxExx keys Sonarr currently holds a file for, in one series — one API
    call, shared by arr_has_imported's TV branch and the per-episode import
    reconciliation in poller.py's verify_tv_imports. None on any error
    (unreachable, non-200, series id missing) — never treated as 'nothing
    imported', so callers never act on uncertainty."""
    prefix, _, sid = item_id.partition(":")
    if prefix != "sonarr" or not sid.isdigit() or not cfg.sonarr.api_key:
        return None
    base = cfg.sonarr.url.rstrip("/")
    try:
        async with http_session() as http:
            r = await http.get(
                f"{base}/api/v3/episode",
                params={"seriesId": sid, "includeEpisodeFile": "true"},
                headers={"X-Api-Key": cfg.sonarr.api_key},
            )
        if r.status_code != 200:
            return None
        return {
            f"S{int(e.get('seasonNumber', 0)):02d}E{int(e.get('episodeNumber', 0)):02d}"
            for e in r.json() if e.get("hasFile")
        }
    except Exception as e:
        log.warning("sonarr_imported_episode_keys %s failed: %s", item_id, e)
        return None


async def sonarr_manual_import_releases(
    cfg: Config, item_id: str, releases: list[tuple[str, str]]
) -> int:
    """Import completed grabs whose video file name Sonarr can't parse, telling
    it the episode explicitly. A RescanSeries only reads the file name, so an
    obfuscated one ("afo-myadventureswithsuperman-0305-720-web.mkv", seen
    2026-10-18) never imports however often it fires — but the release folder
    the bridge grabbed into names the episode, quality and group. For each
    (SxxExx key, release folder) this asks Sonarr's manual-import scan about
    the folder and imports its one video file as that episode, with quality,
    languages and group parsed from the folder name.

    Deliberately narrow: skipped unless the folder holds exactly one non-sample
    video file that Sonarr raises no rejection for and hasn't matched to a
    different episode. Returns the number of files submitted (the command runs
    asynchronously; the next verify_tv_imports sweep confirms it)."""
    prefix, _, sid = item_id.partition(":")
    if prefix != "sonarr" or not sid.isdigit() or not cfg.sonarr.api_key or not releases:
        return 0
    base = cfg.sonarr.url.rstrip("/")
    h = {"X-Api-Key": cfg.sonarr.api_key}
    files: list[dict] = []
    try:
        async with http_session() as http:
            sr = await http.get(f"{base}/api/v3/series/{sid}", headers=h)
            er = await http.get(f"{base}/api/v3/episode", params={"seriesId": sid}, headers=h)
            if sr.status_code != 200 or er.status_code != 200:
                return 0
            series_path = (sr.json().get("path") or "").rstrip("/")
            ep_ids = {
                f"S{int(e.get('seasonNumber', 0)):02d}E{int(e.get('episodeNumber', 0)):02d}": e.get("id")
                for e in er.json()
            }
            for key, rel in releases:
                eid, season = ep_ids.get(key), season_of_episode_key(key)
                if not (series_path and eid and season is not None):
                    continue
                folder = f"{series_path}/Season.{season}/{rel}"
                mr = await http.get(
                    f"{base}/api/v3/manualimport",
                    params={"folder": folder, "seriesId": sid, "filterExistingFiles": "true"},
                    headers=h,
                )
                if mr.status_code != 200:
                    continue
                # Inside a series folder Sonarr scans the whole series and
                # ignores the sub-folder asked for — keep only this release.
                prefix_l = folder.lower() + "/"
                rows = [
                    r for r in mr.json()
                    if (r.get("path") or "").lower().startswith(prefix_l)
                    and "/sample/" not in (r.get("path") or "").lower()
                    and not Path(r.get("path") or "").stem.lower().endswith("sample")
                ]
                if len(rows) != 1:
                    log.info("manual import %s %s: %d video file(s) in %r — skipping",
                             item_id, key, len(rows), rel)
                    continue
                row = rows[0]
                matched = {e.get("id") for e in row.get("episodes") or []}
                if row.get("rejections") or (matched and matched != {eid}):
                    log.info("manual import %s %s: Sonarr rejects/mismatches %r — skipping",
                             item_id, key, row.get("path"))
                    continue
                pr = await http.get(f"{base}/api/v3/parse", params={"title": rel}, headers=h)
                info = (pr.json() or {}).get("parsedEpisodeInfo") if pr.status_code == 200 else None
                if not info or not info.get("quality"):
                    continue
                files.append({
                    "path": row["path"],
                    "folderName": rel,
                    "seriesId": int(sid),
                    "episodeIds": [eid],
                    "quality": info["quality"],
                    "languages": [
                        lang for lang in (info.get("languages") or [])
                        if lang.get("name") != "Unknown"
                    ] or row.get("languages") or info.get("languages") or [],
                    "releaseGroup": info.get("releaseGroup") or "",
                })
            if not files:
                return 0
            cr = await http.post(
                f"{base}/api/v3/command",
                headers={**h, "Content-Type": "application/json"},
                json={"name": "ManualImport", "files": files, "importMode": "auto"},
            )
        if cr.status_code not in (200, 201):
            log.warning("ManualImport for %s -> %s", item_id, cr.status_code)
            return 0
        log.info("poll %s: manual-imported %d unparseable file(s) by release folder: %s",
                 item_id, len(files), ", ".join(f["folderName"] for f in files))
        return len(files)
    except Exception as e:
        log.warning("sonarr_manual_import_releases %s failed: %s", item_id, e)
        return 0


async def arr_has_imported(
    cfg: Config, item: dict, completed_keys: Optional[set[str]] = None
) -> Optional[bool]:
    """Has *arr actually imported the bridge's grab? Used to keep the Jellyseerr
    force-available fallback honest — we only force-mark when this is definitively
    False. Returns True (imported — nothing to do), False (not imported — candidate
    for force-mark), or None (unknown/transient error — never act on uncertainty).

    Movie: Radarr `hasFile`. TV: Sonarr has a file for every episode the bridge
    grabbed (`completed_keys`, the SxxExx markers) — judged against only those
    episodes, never the whole series."""
    prefix, _, sid = item["id"].partition(":")
    if not sid.isdigit():
        return None
    try:
        if prefix == "radarr":
            if not cfg.radarr.api_key:
                return None
            base = cfg.radarr.url.rstrip("/")
            async with http_session() as http:
                r = await http.get(
                    f"{base}/api/v3/movie/{sid}",
                    headers={"X-Api-Key": cfg.radarr.api_key},
                )
            if r.status_code != 200:
                return None
            return bool(r.json().get("hasFile"))
        if prefix == "sonarr":
            if not completed_keys:
                return None
            have = await sonarr_imported_episode_keys(cfg, item["id"])
            if have is None:
                return None
            return completed_keys.issubset(have)  # imported iff every grabbed ep has a file
    except Exception as e:
        log.warning("arr_has_imported %s failed: %s", item["id"], e)
    return None


async def sonarr_monitored_missing_keys(cfg: Config, sid: str) -> Optional[set[str]]:
    """All monitored, file-less episode keys of a series — REGARDLESS of air date
    (season 0 specials excluded). Backs the initial probe search of a fresh
    request: the synced monitored_keys only carry aired episodes, so a fully
    unaired series would otherwise have nothing to search for. None on any error."""
    if not cfg.sonarr.api_key or not sid.isdigit():
        return None
    base = cfg.sonarr.url.rstrip("/")
    try:
        async with http_session() as http:
            r = await http.get(
                f"{base}/api/v3/episode",
                params={"seriesId": sid},
                headers={"X-Api-Key": cfg.sonarr.api_key},
            )
        if r.status_code != 200:
            return None
        return {
            f"S{int(e.get('seasonNumber', 0)):02d}E{int(e.get('episodeNumber', 0)):02d}"
            for e in r.json()
            if e.get("monitored") and not e.get("hasFile")
            and int(e.get("seasonNumber", 0)) != 0
        }
    except Exception as e:
        log.warning("sonarr_monitored_missing_keys %s failed: %s", sid, e)
        return None


async def mark_jellyseerr_available(cfg: Config, item_id: str, media_id: Optional[int]) -> bool:
    """Flip a Jellyseerr media to 'available' (status 5) — the bridge drops scene
    folders Radarr never imports, so Jellyseerr would otherwise sit on 'processing'
    forever. Idempotent. Returns True on success."""
    if not (cfg.jellyseerr.url and cfg.jellyseerr.api_key and media_id):
        return False
    base = cfg.jellyseerr.url.rstrip("/")
    try:
        async with http_session() as http:
            r = await http.post(
                f"{base}/api/v1/media/{media_id}/available",
                headers={"X-Api-Key": cfg.jellyseerr.api_key},
                json={"is4k": False},
            )
        if r.status_code == 200:
            log.info("poll %s: Jellyseerr media %s marked available", item_id, media_id)
            return True
        log.warning("jellyseerr available media %s -> %s", media_id, r.status_code)
    except Exception as e:
        log.warning("jellyseerr available media %s failed: %s", media_id, e)
    return False


async def retry_failed_jellyseerr_requests(cfg: Config, http: httpx.AsyncClient) -> dict:
    """Jellyseerr's "request whole collection" feature fires several
    near-simultaneous adds for different movies/series; Radarr/Sonarr's own
    add endpoint isn't safe under that concurrency and can 409 on a genuine
    database race — this is NOT a real failure, the media was actually added
    by whichever request won the race (Radarr's own error message says so
    outright: "This might happen if the movie already exists, in which case
    you can safely ignore this error"). Jellyseerr has no way to know that on
    its own and just marks its side of the losing request FAILED forever.

    Seen live (2026-08-22): 3 of 5 Underworld movies requested as a
    collection came back FAILED this way despite all 5 actually landing in
    Radarr — found only by the next day's jellyseerr_pipeline_audit user
    script (a separate, pre-existing daily check), fixed by hand via
    Jellyseerr's own /retry endpoint. This closes that gap automatically:
    retries ONLY requests where the underlying movie/series already exists
    in Radarr/Sonarr (the exact signature of this race) — a genuine failure
    (bad root folder, real connectivity issue, etc.) has no matching *arr
    entry and is deliberately left alone rather than retried forever, so the
    daily audit still catches real problems."""
    js = cfg.jellyseerr
    if not (js.url and js.api_key):
        return {"skipped": "disabled"}
    base = js.url.rstrip("/")
    h = {"X-Api-Key": js.api_key}
    retried = 0
    left_failed = 0
    skip = 0
    while True:
        try:
            r = await http.get(
                f"{base}/api/v1/request",
                params={"filter": "failed", "take": 100, "skip": skip},
                headers=h,
            )
        except Exception as e:
            log.warning("retry-failed: list failed requests failed: %s", e)
            break
        if r.status_code != 200:
            log.warning("retry-failed: list failed requests -> %s", r.status_code)
            break
        body = r.json()
        results = body.get("results", []) if isinstance(body, dict) else []
        if not results:
            break
        for req in results:
            req_id = req.get("id")
            media = req.get("media") or {}
            mtype = media.get("mediaType") or req.get("type")
            exists = False
            try:
                if mtype == "movie" and cfg.radarr.api_key and media.get("tmdbId"):
                    rr = await http.get(
                        f"{cfg.radarr.url.rstrip('/')}/api/v3/movie",
                        params={"tmdbId": media["tmdbId"]},
                        headers={"X-Api-Key": cfg.radarr.api_key},
                    )
                    exists = rr.status_code == 200 and bool(rr.json())
                elif mtype == "tv" and cfg.sonarr.api_key and media.get("tvdbId"):
                    sr = await http.get(
                        f"{cfg.sonarr.url.rstrip('/')}/api/v3/series",
                        params={"tvdbId": media["tvdbId"]},
                        headers={"X-Api-Key": cfg.sonarr.api_key},
                    )
                    exists = sr.status_code == 200 and bool(sr.json())
            except Exception as e:
                log.debug("retry-failed: existence check for request %s failed: %s", req_id, e)
            if not exists:
                left_failed += 1
                continue
            try:
                rr = await http.post(f"{base}/api/v1/request/{req_id}/retry", headers=h)
                if rr.status_code == 200:
                    retried += 1
                    log.info(
                        "retry-failed: retried request %s (%s already in *arr — was a false FAILED)",
                        req_id, mtype,
                    )
                else:
                    log.warning("retry-failed: retry %s -> %s", req_id, rr.status_code)
                    left_failed += 1
            except Exception as e:
                log.warning("retry-failed: retry %s failed: %s", req_id, e)
                left_failed += 1
        page_info = body.get("pageInfo") or {}
        total = int(page_info.get("results") or 0)
        skip += 100
        if skip >= total:
            break
    if retried or left_failed:
        log.info("retry-failed: retried=%d left_failed=%d", retried, left_failed)
    return {"retried": retried, "left_failed": left_failed}


async def trigger_arr_rescan(cfg: Config, item_id: str) -> None:
    """Targeted rescan of ONE series/movie folder (RescanSeries/RescanMovie by id
    — NOT a whole-library scan) so *arr imports the freshly-downloaded files and
    marks them present. That flips Jellyseerr to available AND makes the bridge's
    air-gate stop searching the item (it keys off Sonarr/Radarr hasFile)."""
    prefix, _, sid = item_id.partition(":")
    if prefix == "sonarr":
        base, key, cmd, idk = cfg.sonarr.url, cfg.sonarr.api_key, "RescanSeries", "seriesId"
    elif prefix == "radarr":
        base, key, cmd, idk = cfg.radarr.url, cfg.radarr.api_key, "RescanMovie", "movieId"
    else:
        return
    if not (key and sid.isdigit()):
        return
    try:
        async with http_session() as http:
            r = await http.post(
                f"{base.rstrip('/')}/api/v3/command",
                headers={"X-Api-Key": key, "Content-Type": "application/json"},
                json={"name": cmd, idk: int(sid)},
            )
        if r.status_code in (200, 201):
            log.info("poll %s: triggered targeted %s", item_id, cmd)
        else:
            log.warning("%s for %s -> %s", cmd, item_id, r.status_code)
    except Exception as e:
        log.warning("trigger_arr_rescan %s failed: %s", item_id, e)


async def reconcile_movie_path(cfg: Config, item_id: str, release_name: str) -> None:
    """Point the Radarr movie at the scene download folder so RescanMovie imports
    the file *in place*. Jellyseerr creates the movie with Radarr's own folder name
    (e.g. 'The Odyssey (2026)'), but dc-bridge downloads into the scene-named folder
    ('The.Odyssey.2026.1080p.WEB...'). Without this, the scene folder stays UNMAPPED
    in Radarr's Library Import and the movie stays 'missing'. The source is a
    read-only mount (e.g. a FUSE layer like rargate), so we adopt the folder in
    place (renameMovies/move stays off) — never move/copy.
    Idempotent: skips the PUT once the path already matches. Movies only; TV nests
    its episodes inside the series folder, which RescanSeries already picks up."""
    prefix, _, sid = item_id.partition(":")
    if prefix != "radarr" or not (cfg.radarr.api_key and sid.isdigit()):
        return
    if not release_name or release_name == "(pre-existing)":
        return
    base = cfg.radarr.url.rstrip("/")
    h = {"X-Api-Key": cfg.radarr.api_key, "Content-Type": "application/json"}
    try:
        async with http_session() as http:
            r = await http.get(f"{base}/api/v3/movie/{sid}", headers=h)
            if r.status_code != 200:
                log.warning("reconcile path %s: GET movie -> %s", item_id, r.status_code)
                return
            movie = r.json()
            root = (movie.get("rootFolderPath") or "").rstrip("/")
            if not root:
                cur = movie.get("path") or ""
                root = str(Path(cur).parent) if cur else ""
            if not root:
                log.warning("reconcile path %s: no root folder; skipping", item_id)
                return
            new_path = f"{root}/{release_name}"
            if (movie.get("path") or "").rstrip("/") == new_path:
                return  # already mapped to the scene folder
            movie["path"] = new_path
            pr = await http.put(
                f"{base}/api/v3/movie/{sid}",
                headers=h,
                params={"moveFiles": "false"},
                json=movie,
            )
            if pr.status_code in (200, 201, 202):
                log.info("poll %s: repointed Radarr path -> %s", item_id, new_path)
            else:
                log.warning(
                    "reconcile path %s: PUT movie -> %s %s",
                    item_id, pr.status_code, pr.text[:200],
                )
    except Exception as e:
        log.warning("reconcile_movie_path %s failed: %s", item_id, e)


async def reconcile_series_ascii_path(cfg: Config, item_id: str) -> Optional[str]:
    """If a Sonarr series' folder name carries a non-scene-safe character (e.g.
    "Hem.till.Midgård" — Sonarr transliterates nothing), rename it in place to
    the scene-style ASCII form ("Hem.till.Midgard"). Unlike reconcile_movie_path,
    this touches Sonarr's OWN writable library layer (not a read-only scene
    source), so Sonarr does a real move (moveFiles=true). No-op when the folder
    is already scene-safe, or when the series already has episode file(s) (don't
    orphan an existing download — mirrors route_children_series's guard).
    Returns the new path on success, else None."""
    prefix, _, sid = item_id.partition(":")
    if prefix != "sonarr" or not (cfg.sonarr.api_key and sid.isdigit()):
        return None
    base = cfg.sonarr.url.rstrip("/")
    h = {"X-Api-Key": cfg.sonarr.api_key, "Content-Type": "application/json"}
    try:
        async with http_session() as http:
            r = await http.get(f"{base}/api/v3/series/{sid}", headers=h)
            if r.status_code != 200:
                log.warning("reconcile series path %s: GET series -> %s", item_id, r.status_code)
                return None
            series = r.json()
            cur_path = (series.get("path") or "").rstrip("/")
            folder = Path(cur_path).name if cur_path else ""
            if not folder or folder_name_is_scene_safe(folder):
                return None
            if (series.get("statistics") or {}).get("episodeFileCount"):
                log.warning(
                    "reconcile series path %s: folder %r not scene-safe but has "
                    "episode file(s); leaving it put", item_id, folder,
                )
                return None
            root = str(Path(cur_path).parent)
            new_folder = title_to_folder_name(series.get("title") or folder)
            new_path = f"{root}/{new_folder}"
            series["path"] = new_path
            pr = await http.put(
                f"{base}/api/v3/series/{sid}",
                headers=h,
                params={"moveFiles": "true"},
                json=series,
            )
            if pr.status_code in (200, 201, 202):
                log.info("reconcile series path %s: renamed %s -> %s", item_id, cur_path, new_path)
                return new_path
            log.warning(
                "reconcile series path %s: PUT series -> %s %s",
                item_id, pr.status_code, pr.text[:200],
            )
    except Exception as e:
        log.warning("reconcile_series_ascii_path %s failed: %s", item_id, e)
    return None


