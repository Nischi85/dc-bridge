"""Download/completion tracking + the per-item poll loop, schedule report, and webhook event handlers."""
from __future__ import annotations
import asyncio
import logging
import random
import re
import time
from pathlib import Path

import httpx
from typing import Any, Optional
from fastapi import FastAPI
log = logging.getLogger("dc_bridge")

SCHEDULE_FILE = "/config/schedule.txt"  # live snapshot, rewritten each sweep

from dcbridge.config import (
    Config,
)
from dcbridge.metrics import (
    counters,
)
from dcbridge.helpers import (
    _SEASON_OR_EP_RE,
    _YEAR_RE,
    _fmt_dur,
    _utc_iso,
    compute_cadence,
    episode_keys_from_name,
    is_single_season,
    single_season_episode_keys,
    special_keys_from_name,
    special_search_title,
    has_preferred_language,
    has_unwanted_subs,
    is_adult_release,
    is_disc_source_release,
    is_foreign_language,
    is_repack,
    is_sd_release,
    loosen_hyphens_for_search,
    movie_title_prefix_ok,
    passes_quality,
    rank_alt_titles,
    release_has_required_tag,
    release_languages,
    release_matches_title,
    release_matches_year,
    release_starts_with_title,
    resolve_lang_priority,
    sanitize_for_dc_search,
    to_ascii,
    score_result,
    season_of_episode_key,
    title_before_subtitle_separator,
    tv_release_extra_words_ok,
    tv_release_matches_year,
)
from dcbridge.util import (
    _HUB_PATH_SEP,
    _is_directory_result,
    _movie_in_queue,
    _release_complete,
    _release_complete_on_disk,
    _series_keys_in_queue,
    _sfv_verified_complete,
    _to_smb_dir,
    arr_to_fs,
    http_session,
    spawn_task,
)
from dcbridge.state import (
    State,
)
from dcbridge.airdcpp import (
    AirDCPP,
)
from dcbridge.arr import (
    _sync_jellyseerr,
    _sync_radarr,
    _sync_sonarr,
    arr_has_imported,
    auto_approve_requests,
    mark_jellyseerr_available,
    reconcile_movie_path,
    reconcile_series_ascii_path,
    resync_one_movie,
    resync_one_series,
    sonarr_imported_episode_keys,
    sonarr_manual_import_releases,
    sonarr_monitored_missing_keys,
    trigger_arr_rescan,
)


async def _resync_one_item(cfg: Config, state: State, item_id: str) -> None:
    """Force a fresh, single-item Sonarr/Radarr sync ahead of a reactive poll —
    see resync_one_series/resync_one_movie: a new/changed request must supersede
    the periodic ~15 min sync, not wait for it. Best-effort: logged, never raised,
    so a resync hiccup falls back to whatever poll_item already does with
    (possibly stale) cached state instead of aborting the reaction."""
    prefix, _, sid = item_id.partition(":")
    try:
        if prefix == "sonarr":
            await resync_one_series(cfg, state, sid)
        elif prefix == "radarr":
            await resync_one_movie(cfg, state, sid)
    except Exception:
        log.exception("_resync_one_item %s failed", item_id)


async def react_to_request(app: FastAPI, item_id: str) -> None:
    """Fired (in the background) when Radarr/Sonarr adds an item — i.e. a request
    was just approved. Stamps Jellyseerr status and searches this one item right
    away, so an approval downloads in seconds instead of waiting up to a full
    poller sweep + sync (~15-30 min)."""
    cfg: Config = app.state.cfg
    state: State = app.state.state
    ad: AirDCPP = app.state.airdcpp
    try:
        if cfg.jellyseerr.url and cfg.jellyseerr.api_key:
            async with http_session() as http:
                await _sync_jellyseerr(cfg, state, http)
        # Supersede the periodic sync: force this one item's Sonarr/Radarr state
        # current right now rather than trusting whatever the last ~15 min sync
        # cached, so poll_item never has to fall back on stale monitored_keys.
        await _resync_one_item(cfg, state, item_id)
        # Re-read so the item carries its freshly-stamped request_status AND the
        # resync above; poll_item reads both off this dict, so a concurrent sync
        # can't race it to NULL and the resync isn't wasted on a stale copy.
        item = await state.get_item(item_id)
        if item:
            await poll_item(cfg, state, ad, item)
    except Exception:
        log.exception("react_to_request %s failed", item_id)


async def react_to_jellyseerr(app: FastAPI) -> None:
    """Fired (in the background) when Jellyseerr reports a request change. Re-stamps
    request statuses, then immediately searches every active item that has NOT been
    searched since its request was created — i.e. a freshly-requested episode/movie —
    so it downloads in seconds instead of waiting up to a full poller sweep + sync.

    Covers the gap the *arr add-webhooks miss: a new episode of an already-added
    series fires no SeriesAdd, so only Jellyseerr signals it's newly wanted. The
    last_searched < request_created guard makes this a no-op for items already
    searched/queued, so reacting to any request event is safe and idempotent."""
    cfg: Config = app.state.cfg
    state: State = app.state.state
    ad: AirDCPP = app.state.airdcpp
    try:
        if cfg.jellyseerr.url and cfg.jellyseerr.api_key:
            async with http_session() as http:
                # Approve first: a freshly-created request is PENDING until the
                # bridge approves it (Jellyseerr's own auto-approve is off), which
                # otherwise waits for the periodic sync. Approving here flips it to
                # processing so the sync below can match + search it immediately.
                try:
                    await auto_approve_requests(cfg, http)
                except Exception:
                    log.exception("react_to_jellyseerr: auto-approve failed")
                result = await _sync_jellyseerr(cfg, state, http)
                # Jellyseerr can fire this webhook a moment before the request's
                # media object has externalServiceId linked back to the *arr
                # series/movie (seen when re-requesting a title *arr already has,
                # e.g. after "clear data"), which makes that item unmatched on
                # this pass. Retry once after a short delay instead of leaving it
                # to wait out the full periodic sync interval.
                if result.get("unmatched"):
                    await asyncio.sleep(5)
                    result = await _sync_jellyseerr(cfg, state, http)
                    if result.get("unmatched"):
                        log.info(
                            "react_to_jellyseerr: still unmatched=%d after retry",
                            result["unmatched"],
                        )
        for item in await state.list_items():
            if not item.get("request_status"):
                continue
            rc = item.get("request_created_at")
            ls = item.get("last_searched_at")
            if rc and (ls is None or ls < rc):
                # Re-request override: a deliberate fresh request should bring back
                # even parts that were once fulfilled and later deleted. Drop the
                # completion markers that predate this request so the missing pieces
                # re-enter the search set; still-present files get re-marked on the
                # next *arr sync. (No-op when refetch_deleted is on — nothing held.)
                if not cfg.poller.refetch_deleted:
                    for _k, _rel, _qat in await state.get_completed_keys(item["id"]):
                        if _qat < rc:
                            await state.clear_completed(item["id"], _k)
                log.info(
                    "jellyseerr react: searching freshly-requested %s (%s)",
                    item["id"], item.get("title"),
                )
                # Supersede the periodic sync for this one item, same as
                # react_to_request — a freshly-requested item must not search
                # against whatever monitored_keys the last ~15 min sync happened
                # to have cached; re-read after so poll_item sees the fresh copy.
                await _resync_one_item(cfg, state, item["id"])
                fresh = await state.get_item(item["id"]) or item
                await poll_item(cfg, state, ad, fresh)
    except Exception:
        log.exception("react_to_jellyseerr failed")


async def handle_sonarr_event(app: FastAPI, ev) -> None:
    cfg: Config = app.state.cfg
    state: State = app.state.state
    et = ev.eventType
    if et == "Test":
        return
    if et in {"SeriesAdd", "SeriesAdded", "Series", "SeriesEdit"} and ev.series:
        s = ev.series
        sid = str(s.get("id"))
        title = s.get("title") or "?"
        arr_path = s.get("path") or ""
        if not arr_path:
            log.warning("sonarr %s: no series.path in payload; cannot determine target dir", sid)
            return
        # Fix a non-scene-safe folder name (e.g. non-ASCII "Midgård") before
        # deriving the download target.
        fixed = await reconcile_series_ascii_path(cfg, f"sonarr:{sid}")
        if fixed:
            arr_path = fixed
        target_dir_fs = arr_to_fs(arr_path, cfg.path_translate)
        if target_dir_fs == arr_path:
            log.warning("sonarr %s (%s): no path_translate rule matched %r", sid, title, arr_path)
        await state.add_item(
            id_=f"sonarr:{sid}",
            kind="tv",
            title=title,
            target_dir_fs=target_dir_fs,
            monitored_keys=None,  # season list TBD via Sonarr API; for now: all
            year=s.get("year"),
        )
        log.info("tracked TV series: %s -> %s", title, target_dir_fs)
        # React immediately (search now) instead of waiting for the next sweep.
        spawn_task(react_to_request(app, f"sonarr:{sid}"))
    elif et in {"SeriesDelete", "SeriesDeleted"} and ev.series:
        await state.remove_item(f"sonarr:{ev.series.get('id')}")


async def handle_radarr_event(app: FastAPI, ev) -> None:
    cfg: Config = app.state.cfg
    state: State = app.state.state
    et = ev.eventType
    if et == "Test":
        return
    if et in {"MovieAdded", "MovieAdd", "Movie", "MovieEdit"} and ev.movie:
        m = ev.movie
        mid = str(m.get("id"))
        title = m.get("title") or "?"
        # The user's library convention puts release-name folders directly under
        # the Movies root, NOT inside radarr's "Title (Year)" wrapper. So target
        # is the root folder; the bridge appends <release_name>\ at poll time.
        # Prefer the explicit rootFolderPath if radarr provides it (v4+); else
        # derive it as the parent of folderPath.
        arr_root = m.get("rootFolderPath") or ""
        if not arr_root:
            fp = m.get("folderPath") or ""
            if fp:
                arr_root = str(Path(fp).parent)
        if not arr_root:
            log.warning(
                "radarr %s: no rootFolderPath/folderPath in payload; cannot determine target dir",
                mid,
            )
            return
        target_dir_fs = arr_to_fs(arr_root, cfg.path_translate)
        if target_dir_fs == arr_root:
            log.warning("radarr %s (%s): no path_translate rule matched %r", mid, title, arr_root)
        await state.add_item(
            id_=f"radarr:{mid}",
            kind="movie",
            title=title,
            target_dir_fs=target_dir_fs,
            monitored_keys=["movie"],
            year=m.get("year"),
        )
        log.info("tracked movie: %s -> %s", title, target_dir_fs)
        # React immediately (search now) instead of waiting for the next sweep.
        spawn_task(react_to_request(app, f"radarr:{mid}"))
    elif et in {"MovieDelete", "MovieDeleted"} and ev.movie:
        await state.remove_item(f"radarr:{ev.movie.get('id')}")


# ── Poller ───────────────────────────────────────────────────────────────────


# A *arr that refuses the connection is usually mid-restart (the nightly image
# update): wait this long and try once more before calling the sync failed.
AUTO_SYNC_RETRY_DELAY_SECONDS = 30


async def _sync_with_retry(name: str, sync, *args) -> bool:
    """Run one service's sync; on a connection/timeout error retry once after a
    short wait. Returns False if it still failed. A transport error is logged as
    one WARNING line (a restarting container is routine); anything else keeps
    its full traceback."""
    for attempt in (1, 2):
        try:
            await sync(*args)
            return True
        except httpx.TransportError as e:
            if attempt == 1:
                log.info("auto-sync: %s unreachable (%s: %s); retrying in %ss",
                         name, type(e).__name__, e, AUTO_SYNC_RETRY_DELAY_SECONDS)
                await asyncio.sleep(AUTO_SYNC_RETRY_DELAY_SECONDS)
                continue
            log.warning("auto-sync: %s still unreachable after a retry (%s: %s)",
                        name, type(e).__name__, e)
        except Exception:
            log.exception("auto-sync: %s failed", name)
            return False
    return False


async def auto_sync_loop(app: FastAPI) -> None:
    """Periodically re-import items from sonarr/radarr and stamp Jellyseerr
    request statuses, so new requests start getting polled without a manual
    POST /sync. Errors are logged but never crash the loop.
    """
    cfg: Config = app.state.cfg
    state: State = app.state.state
    interval = cfg.auto_sync.interval_seconds
    log.info("auto-sync starting (every %ss)", interval)
    await asyncio.sleep(10)  # let webhook server settle first
    while True:
        try:
            async with http_session() as http:
                # Approve qualifying pending requests first so they reach *arr and
                # are picked up by the syncs below in this same cycle.
                try:
                    await auto_approve_requests(cfg, http)
                except Exception:
                    log.exception("auto-sync: auto-approve failed")
                if not await _sync_with_retry("sonarr", _sync_sonarr, cfg, state, http):
                    counters.sync_errors += 1
                if not await _sync_with_retry("radarr", _sync_radarr, cfg, state, http):
                    counters.sync_errors += 1
                if cfg.jellyseerr.url and cfg.jellyseerr.api_key:
                    try:
                        await _sync_jellyseerr(cfg, state, http)
                    except Exception:
                        log.exception("auto-sync: jellyseerr failed")
                        counters.sync_errors += 1
            # Refresh the schedule snapshot now that statuses are freshly stamped,
            # so the file is current within seconds of a restart / sync — not only
            # on the next 15-min poller sweep.
            try:
                await write_schedule_report(state, cfg, app.state.airdcpp, int(time.time()))
            except Exception:
                log.exception("auto-sync: schedule report failed")
        except Exception:
            log.exception("auto-sync loop iteration crashed")
        await asyncio.sleep(interval)




async def write_schedule_report(
    state: State, cfg: "Config", ad: AirDCPP, now_ts: int,
    completion: Optional[dict[str, str]] = None,
) -> None:
    """Emit the current search schedule for every active item to the docker log
    and to a live snapshot file (SCHEDULE_FILE). Shows last search, next-due, and
    the reason (gated until air / back-off tier / due now / download state).
    Fetches its own worklist so it can run from the poller sweep AND after each
    sync. An empty worklist (e.g. a sweep that raced the startup sync) is logged
    but does NOT overwrite the file, so a good snapshot is never clobbered.

    `completion` is an optional sweep-scoped {item_id: status} cache so this and
    poll_item don't each fire a separate AirDC++ list_dir for the same movie;
    when None (e.g. from auto-sync), the status is computed live."""
    items = await state.list_items()
    if cfg.jellyseerr.url and cfg.jellyseerr.api_key:
        active = set(cfg.jellyseerr.active_statuses)
        items = [it for it in items if it.get("request_status") in active]
    rows = []
    for it in sorted(items, key=lambda x: (x["kind"], (x["title"] or "").lower())):
        iid, kind = it["id"], it["kind"]
        title = (it["title"] or "")[:34]
        marker = await state.get_completed(iid, "movie") if kind == "movie" else None
        if marker is None:
            comp = None
        elif completion is not None and iid in completion:
            comp = completion[iid]
        else:
            comp = await movie_completion(ad, cfg, it, marker[0], marker[1], now_ts)
        if comp == "complete":
            status, nxt = "done", "downloaded"
        elif comp == "downloading":
            status, nxt = "downloading", f"queued {_fmt_dur(now_ts - marker[1])} ago"
        else:
            # no marker, or a stalled marker we'll prune & re-search
            c = compute_cadence(it, cfg, now_ts)
            status = c["status"]
            tail = "retry: prior grab stalled" if comp == "stalled" else c["detail"]
            if c["due"]:
                nxt = f"now ({tail})"
            elif c["next_due"]:
                nxt = f"in {_fmt_dur(c['next_due'] - now_ts)} ({tail})"
            else:
                nxt = tail
        last = it.get("last_searched_at")
        last_s = f"{_fmt_dur(now_ts - int(last))} ago" if last else "never"
        rows.append(f"  {iid:<12} {kind:<5} {title:<34} {status:<9} last {last_s:<12} next {nxt}")
    report = (
        f"search schedule @ {_utc_iso(now_ts)} — {len(rows)} active item(s)\n"
        + "\n".join(rows)
    )
    log.info("%s", report)
    if not rows:
        return  # don't clobber a good snapshot with a transient/race-empty worklist
    try:
        await asyncio.to_thread(Path(SCHEDULE_FILE).write_text, report + "\n")
    except OSError as e:
        log.warning("could not write schedule file %s: %s", SCHEDULE_FILE, e)


async def poller_loop(app: FastAPI) -> None:
    cfg: Config = app.state.cfg
    state: State = app.state.state
    ad: AirDCPP = app.state.airdcpp
    interval = cfg.poller.interval_seconds
    jitter = cfg.poller.per_item_jitter_seconds
    log.info("poller starting (every %ss, jitter %ss)", interval, jitter)

    # small initial delay so webhooks / *arr can settle on first boot
    await asyncio.sleep(15)

    while True:
        try:
            items = await state.list_items()
            now_ts = int(time.time())
            # With the Jellyseerr filter active, only items carrying an active
            # request are relevant. Drop everything else from the worklist so it
            # is neither walked nor allowed to delay the items that matter.
            if cfg.jellyseerr.url and cfg.jellyseerr.api_key:
                active = set(cfg.jellyseerr.active_statuses)
                kept = [it for it in items if it.get("request_status") in active]
                # Completion follow-up must outlive the request status: a movie
                # whose grab landed but which *arr never imported would otherwise
                # be dropped here the moment its request leaves `processing`,
                # stranding the release on disk forever (no reconcile, no rescan).
                # Re-admit inactive movies whose completed grab is still on disk
                # but unimported, so poll_item's completion path keeps firing
                # until the import sticks. Once *arr confirms the import we stamp
                # an `import_verified` marker so the steady state costs nothing.
                # Files deleted after fulfilment stay excluded (completion is not
                # 'complete'), preserving refetch_deleted=false semantics.
                kept_ids = {it["id"] for it in kept}
                for it in items:
                    if it["id"] in kept_ids or it["kind"] != "movie":
                        continue
                    # A transient *arr/AirDC++ error (e.g. a momentary auth 401)
                    # while probing ONE movie must not abort the whole sweep — skip
                    # this item and let the next sweep retry it.
                    try:
                        marker = await state.get_completed(it["id"], "movie")
                        if marker is None or marker[0] == "(pre-existing)":
                            continue
                        if await state.is_completed(it["id"], "import_verified"):
                            continue
                        imported = await arr_has_imported(cfg, it)
                        if imported is True:
                            await state.mark_completed(
                                it["id"], "import_verified", None, "(verified)"
                            )
                            continue
                        if imported is None:
                            continue  # *arr unreachable; retry next sweep
                        comp = await movie_completion(
                            ad, cfg, it, marker[0], marker[1], now_ts
                        )
                    except Exception:
                        log.exception("completion follow-up probe failed for %s", it.get("id"))
                        continue
                    if comp == "complete":
                        log.info(
                            "completion follow-up: %s (%s) landed but not imported"
                            " — re-admitting to worklist", it["id"], it.get("title"),
                        )
                        kept.append(it)
                items = kept
            log.info("poller sweep: %d item(s) to search", len(items))
            # One disk probe per movie for the whole sweep, shared by the schedule
            # report and every poll_item, instead of each re-probing the same movie.
            # Least-recently-searched first: a fresh request (last_searched_at=0)
            # or a long-overdue item gets its turn before one that just ran, so a
            # single slow/large backfill can't keep newer requests waiting out a
            # whole sweep (hub searches are globally serialised).
            items.sort(key=lambda it: int(it.get("last_searched_at") or 0))
            completion = await build_completion_cache(ad, cfg, state, items, now_ts)
            # One AirDC++ queue snapshot for the whole sweep — the queue is global,
            # so every poll_item shares it instead of re-fetching per item.
            bundles = await ad.list_bundles() or []
            await write_schedule_report(state, cfg, ad, now_ts, completion)
            for it in items:
                searched = False
                try:
                    searched = await poll_item(cfg, state, ad, it, completion, bundles)
                except Exception:
                    log.exception("poll_item failed for %s", it.get("id"))
                    counters.poll_errors += 1
                # Jitter only spreads real AirDC++ searches; skipped or backed-off
                # items cost nothing, so due items are never held back.
                if searched:
                    await asyncio.sleep(random.uniform(0, jitter))
        except Exception:
            log.exception("poller loop iteration crashed")
        await asyncio.sleep(interval)




async def movie_completion(
    ad: AirDCPP, cfg: Config, item: dict, release_name: Optional[str],
    queued_at: int, now_ts: int,
) -> str:
    """Classify a movie's completed marker against what's actually on disk (via
    the AirDC++ filesystem API): 'complete' (file present), 'downloading' (not
    there yet but queued recently — still within the grace window), or 'stalled'
    (gone/partial past grace → the grab failed and should be retried).

    Markers from a Radarr `hasFile=true` sync ('(pre-existing)') and any path we
    can't translate are trusted as complete — they aren't bridge downloads."""
    if not release_name or release_name == "(pre-existing)":
        return "complete"
    # Prefer the SFV manifest cross-check (reads the real backing storage
    # directly) over the weaker last-file-presence heuristic below — it
    # catches a release AirDC++ reports "completed" despite most of its RAR
    # volumes actually missing, which _release_complete alone cannot (see
    # _sfv_verified_complete's docstring for the live incident that found this).
    sfv_verdict = _sfv_verified_complete(Path(item["target_dir_fs"]) / release_name)
    if sfv_verdict is not None:
        if sfv_verdict:
            return "complete"
    else:
        try:
            smb = _to_smb_dir(item["target_dir_fs"], cfg.path_map) + release_name + "\\"
        except Exception:
            return "complete"
        items = await ad.list_dir(smb)
        if items is None:
            return "complete"  # AirDC++ error — don't disrupt on a transient failure
        if items and _release_complete(items):
            return "complete"
    grace = int(cfg.poller.download_grace_hours * 3600)
    if now_ts - int(queued_at or 0) < grace:
        return "downloading"
    return "stalled"


async def build_completion_cache(
    ad: AirDCPP, cfg: Config, state: State, items: list[dict], now_ts: int
) -> dict[str, str]:
    """Probe each movie's on-disk completion ONCE per sweep, so write_schedule_report
    and poll_item reuse the result instead of each firing its own AirDC++ list_dir
    for the same movie. Only movies with a completed marker are probed; everything
    else is absent from the map (callers compute live / treat absent as no marker)."""
    cache: dict[str, str] = {}
    for it in items:
        if it["kind"] != "movie":
            continue
        marker = await state.get_completed(it["id"], "movie")
        if marker is None:
            continue
        cache[it["id"]] = await movie_completion(ad, cfg, it, marker[0], marker[1], now_ts)
    return cache


async def remove_completed_bundle(ad: AirDCPP, release_name: str) -> None:
    """Clear a finished download's bundle from the AirDC++ queue (keeps the files
    on disk). Matches by release-folder name; no-op if it's already gone."""
    try:
        for b in (await ad.list_bundles()) or []:
            if b.get("name") == release_name:
                if await ad.remove_bundle(b["id"], remove_finished=False):
                    log.info("removed finished bundle %r from AirDC++ queue", release_name)
                return
    except Exception as e:
        log.warning("remove_completed_bundle %r failed: %s", release_name, e)


async def remove_finished_tv_bundles(
    ad: AirDCPP, state: State, cfg: Config, item: dict, bundles: list[dict]
) -> int:
    """Clear FINISHED episode bundles for this series from the queue (files stay on
    disk). Matches by series title so it tidies both bridge- and user-queued
    episodes. If anything finished, fire ONE targeted *arr rescan for the series
    (debounced: only when something was actually removed, never per-episode).

    Before trusting AirDC++'s "completed" flag, cross-checks against the real
    backing storage — preferably the release's own .sfv manifest
    (_sfv_verified_complete, every listed volume must actually be present),
    falling back to movie_completion's weaker last-file-presence heuristic
    (_release_complete) when no readable .sfv is found. Two distinct live
    incidents motivated this, both "AirDC++ says completed, files disagree":
    Outer Banks S05E04 was missing its LAST .rNN part while claiming
    complete (caught by the .rar-presence check alone); Underworld: Evolution
    (a movie, same root cause, see _sfv_verified_complete's docstring) had
    only 2 of 87 expected volumes on disk yet still passed a last-file-only
    check because one of the two present was the last volume — the manifest
    cross-check is what actually catches that case. Either way, marking a
    falsely-"completed" episode done would permanently stop the bridge from
    ever re-searching it, since nothing else would have caught the on-disk
    gap (Sonarr's own hasFile stays false, but the bridge's own
    completed-keys dedup doesn't look at that).

    A falsely-"completed" bundle is treated like a stalled one: removed from
    the queue, its release recorded as failed (so retry picks something else),
    and dropped from the shared `bundles` snapshot so this sweep's
    in_queue_keys doesn't still count it — same mutate-in-place contract as
    remove_stalled_tv_bundles. Returns the count of such removals, added into
    the same search_backlog forcing as remove_stalled_tv_bundles's `freed`.
    """
    item_id, title = item["id"], item["title"]
    target_dir_fs = item["target_dir_fs"]
    removed = False
    suspect_ids: set = set()
    for b in bundles:
        name = b.get("name") or ""
        st = b.get("status") or {}
        eks = _bundle_episode_keys(cfg, item, name)
        if not (st.get("completed") and eks and release_matches_title(name, title, anchored=True)):
            continue

        verified = True
        try:
            season = season_of_episode_key(eks[0]) or 0
            sfv_verdict = _sfv_verified_complete(Path(target_dir_fs) / f"Season.{season}" / name)
            if sfv_verdict is not None:
                verified = sfv_verdict
            else:
                smb_dir = _to_smb_dir(target_dir_fs, cfg.path_map) + f"Season.{season}\\" + name + "\\"
                dir_items = await ad.list_dir(smb_dir)
                if dir_items is not None:  # None = couldn't check (transient) — don't block on uncertainty
                    verified = _release_complete(dir_items)
        except Exception:
            log.debug("poll %s: completeness verify failed for %r (treating as verified)", item_id, name)

        if not verified:
            log.warning(
                "poll %s: %r reported complete by AirDC++ but the expected .rar/video "
                "file is missing on disk — treating as a dead grab, not marking done",
                item_id, name,
            )
            if await ad.remove_bundle(b["id"], remove_finished=False):
                for ek in eks:
                    await state.add_failed_release(item_id, ek, name)
                suspect_ids.add(b["id"])
            continue

        if await ad.remove_bundle(b["id"], remove_finished=False):
            # Mark the episode done immediately so we don't re-grab it in the
            # window before the next Sonarr sync sets hasFile=true.
            for ek in eks:
                await state.mark_completed(item_id, ek, None, name)
            log.info("poll %s: removed finished episode bundle %r from queue", item_id, name)
            removed = True
    if suspect_ids:
        bundles[:] = [b for b in bundles if b.get("id") not in suspect_ids]
    if removed:
        await trigger_arr_rescan(cfg, item_id)
    return len(suspect_ids)


async def _retryable_failed_releases(
    state: State, cfg: Config, item_id: str, keys, now_ts: int
) -> set[str]:
    """Blocklisted releases for `keys` whose block is older than the cooldown
    (stall_waiting_grace_hours). Used only as a last resort when the hub has
    nothing else for an episode: a hub hit means some online user shares the
    release right now, so a release that stalled long ago is worth one more
    try rather than leaving the episode missing forever. Re-failing refreshes
    failed_at, so a truly unavailable release is retried at most once per
    cooldown."""
    cooldown = cfg.poller.stall_waiting_grace_hours * 3600
    if cooldown <= 0:
        return set()
    out: set[str] = set()
    for k in keys:
        for name, failed_at in (await state.get_failed_release_times(item_id, k)).items():
            if now_ts - failed_at >= cooldown:
                out.add(name)
    return out


def _bundle_sources_online(b: dict) -> int:
    """Online source count of an AirDC++ queue bundle (0 if absent/garbled)."""
    src = b.get("sources")
    if not isinstance(src, dict):
        return 0
    try:
        return int(src.get("online") or 0)
    except (TypeError, ValueError):
        return 0


def _sibling_bundle_active(cfg: Config, item: dict, bundles: list[dict], me: dict) -> bool:
    """True if another unfinished bundle of the same item is downloading —
    i.e. `me` is most likely waiting for that transfer's slot to free up."""
    title = item["title"]
    for o in bundles:
        if o is me or o.get("id") == me.get("id"):
            continue
        name = o.get("name") or ""
        if not _bundle_episode_keys(cfg, item, name) or not release_matches_title(name, title, anchored=True):
            continue
        st = o.get("status") or {}
        if st.get("completed"):
            continue
        if float(o.get("speed") or 0) > 0 or float(o.get("downloaded_bytes") or 0) > 0:
            return True
    return False


async def remove_stalled_tv_bundles(
    ad: AirDCPP, state: State, cfg: Config, item: dict, bundles: list[dict], now_ts: int
) -> int:
    """Detect episode bundles that stalled on dead sources (0 bytes downloaded past
    the grace window — the "File not available" case) and clear them so the episode
    re-enters the search set. The stalled release is recorded so the retry skips it
    and picks a different release / next resolution. After max_stall_retries
    removals for one episode we stop (leave it queued) and warn, to avoid churn.

    Mutates `bundles` in place: removed bundles are dropped from the shared snapshot
    so this sweep's in_queue_keys no longer counts them and the key is re-searched.
    Returns the number of bundles removed."""
    if cfg.poller.max_stall_retries <= 0 or cfg.poller.stall_grace_minutes <= 0:
        return 0
    item_id, title = item["id"], item["title"]
    grace = cfg.poller.stall_grace_minutes * 60
    dropped: set = set()
    for b in bundles:
        name = b.get("name") or ""
        st = b.get("status") or {}
        eks = _bundle_episode_keys(cfg, item, name)
        if not eks or not release_matches_title(name, title, anchored=True):
            continue
        if st.get("completed") or float(b.get("downloaded_bytes") or 0) > 0:
            continue  # done, or actually making progress — leave it alone
        age = now_ts - int(b.get("time_added") or now_ts)
        if age < grace:
            continue  # still within the grace window; sources may yet connect
        if _bundle_sources_online(b) > 0:
            # 0 bytes but a source is online: the sharer is there and just
            # hasn't given us a slot yet — typically because they're already
            # sending us a sibling episode (DC hubs allow 1-2 slots per user).
            # Seen live 2026-12-19: The Secrets of Your Food S01E02/E03 queued
            # with E01 from the same user were "stalled" at 30 min while E01
            # was still downloading, blocklisted, and the only release on the
            # hub was then excluded forever. A "File not available" source is
            # dropped by AirDC++, so a truly dead bundle shows 0 online.
            if _sibling_bundle_active(cfg, item, bundles, b):
                continue  # queued behind our own running download
            if age < cfg.poller.stall_waiting_grace_hours * 3600:
                continue  # online but slot-starved: give it much longer
        # Give up after enough retries for any of this bundle's episodes.
        maxed = False
        for ek in eks:
            if len(await state.get_failed_releases(item_id, ek)) >= cfg.poller.max_stall_retries:
                maxed = True
        if maxed:
            log.warning("poll %s: %r stalled but retry limit reached — leaving it queued", item_id, name)
            continue
        if await ad.remove_bundle(b["id"], remove_finished=False):
            for ek in eks:
                await state.add_failed_release(item_id, ek, name)
            dropped.add(b["id"])
            log.info("poll %s: removed stalled bundle %r (dead sources) — will retry another release",
                     item_id, name)
    if dropped:
        bundles[:] = [b for b in bundles if b.get("id") not in dropped]
    return len(dropped)


async def verify_tv_imports(cfg: Config, state: State, item: dict, now_ts: int) -> int:
    """Confirms Sonarr actually imported every episode this item's bridge grabs
    completed — remove_finished_tv_bundles firing trigger_arr_rescan proves a
    rescan was *requested*, not that it *succeeded*. Seen live: AirDC++ finished
    a grab, dc-bridge marked it complete and fired the one-shot rescan, but
    Sonarr's own file-matcher silently failed to import that specific file
    (every sibling episode with the identical naming pattern parsed and
    imported fine; this one alone came back "quality: Unknown, no episode
    match") — the episode just sat missing forever with no further retry,
    since remove_finished_tv_bundles only rescans once, at the moment the
    bundle disappears from AirDC++'s queue.

    For a still-not-imported episode, first checks whether the grab is even
    complete on disk (_release_complete_on_disk). A partial/dead grab — the
    Reacher S04E02 case, 2026-09-09: `.r00`–`.r10` on disk but no `.rar`
    first volume and no `.sfv`, so rargate strict-hides it and Sonarr has
    nothing to import — will never import no matter how many rescans fire,
    and the completed marker permanently blocks a re-search. Such an episode
    is treated like a stalled bundle (remove_stalled_tv_bundles): the marker
    is dropped, the release blocklisted (`failed_releases`), and the count
    returned so the caller forces a re-search this sweep. This mirrors the
    movie side's `_classify_movie_completion` "stalled" path.

    Mirrors arr.py's movie-side import_verified marker (same `completed`
    table, so no schema change) but per episode key — a "<key>:verified"
    marker never collides with a real SxxExx key, and a show can have some
    episodes verified while others are still pending. Once verified, a key
    costs one query-less early-return on every later sweep.

    Kept cheap on purpose: bails immediately (no Sonarr call) for the
    overwhelming common case of nothing pending, and only re-triggers a
    rescan for keys that have been stuck past a grace period — never every
    sweep. Returns the number of markers invalidated as broken grabs.
    """
    item_id = item["id"]
    markers = await state.get_completed_keys(item_id)  # [(key, release_name, queued_at), ...]
    pending = [
        (k, rel, qat) for k, rel, qat in markers
        if rel and rel != "(pre-existing)" and ":" not in k
    ]
    if not pending:
        return 0
    unverified = [
        (k, rel, qat) for k, rel, qat in pending
        if not await state.is_completed(item_id, f"{k}:verified")
    ]
    if not unverified:
        return 0

    grace = max(cfg.poller.interval_seconds * 2, 1800)
    due = [(k, rel, qat) for k, rel, qat in unverified if now_ts - int(qat or 0) >= grace]
    if not due:
        return 0  # still within the grace window; give the one-shot rescan time to land

    have = await sonarr_imported_episode_keys(cfg, item_id)
    if have is None:
        return 0  # Sonarr unreachable; retry next sweep rather than act on uncertainty

    series_root = Path(item["target_dir_fs"])
    try:
        # Off the event loop: a hung bind mount must not stall every other task.
        root_ok = await asyncio.to_thread(series_root.is_dir)
    except OSError:
        root_ok = False

    newly_verified = invalidated = 0
    stuck: list[tuple[str, str]] = []
    for key, rel, _qat in due:
        if key in have:
            await state.mark_completed(item_id, f"{key}:verified", None, "(verified)")
            newly_verified += 1
            continue
        # Not imported. Before re-nudging Sonarr, check the grab is actually
        # complete on disk — a partial/dead grab never imports, and its
        # marker would block a re-search forever.
        broken = False
        if root_ok:
            season = season_of_episode_key(key) or 0
            broken = _release_complete_on_disk(series_root / f"Season.{season}" / rel) is False
        if broken:
            await state.clear_completed(item_id, key)
            await state.add_failed_release(item_id, key, rel)
            invalidated += 1
            log.warning(
                "poll %s: %s completed grab %r is incomplete/gone on disk — dropping "
                "the marker and re-searching for a fresh release",
                item_id, key, rel,
            )
        else:
            stuck.append((key, rel))
    if newly_verified:
        log.info("poll %s: confirmed %d episode(s) actually imported by Sonarr", item_id, newly_verified)
    if stuck:
        # A rescan only reads file names; an obfuscated one ("afo-...-0305-...mkv")
        # never parses, so import those by their release folder instead.
        imported = await sonarr_manual_import_releases(cfg, item_id, stuck)
        if imported < len(stuck):
            log.warning(
                "poll %s: %d episode(s) completed by the bridge %.0fmin+ ago still not "
                "imported by Sonarr — retrying targeted rescan",
                item_id, len(stuck) - imported, grace / 60,
            )
            await trigger_arr_rescan(cfg, item_id)
    return invalidated


def _bundle_episode_keys(cfg: Config, item: dict, name: str) -> list[str]:
    """Episode keys an AirDC++ bundle covers. A single-season series may be
    grabbed under season-less naming ("Girls.und.Panzer.E01..."), which
    episode_keys_from_name can't read: without this, such a finished bundle
    was never marked done or imported, and the series re-queued the same
    releases every sweep (AirDC++: "File exists on the disk already", found
    2026-10-25)."""
    eks = episode_keys_from_name(name)
    if not eks and _part_numbering_applies(cfg, item, item.get("monitored_keys") or []):
        eks = single_season_episode_keys(name)
    if not eks:
        eks = _special_keys(cfg, item, name)
    return eks


def _special_keys(cfg: Config, item: dict, name: str, title: Optional[str] = None) -> list[str]:
    """The Season 0 special a title-named release is (match.grab_specials) —
    "Altered.Carbon.Resleeved.2020..." -> ['S00E01'] — via the special titles
    Sonarr sync stored. [] with grab_specials off, for a release carrying an
    SxxExx marker, or when nothing matches. `title` is the series title the
    release was searched under (an alternate title, say); defaults to the
    canonical one."""
    if not cfg.match.grab_specials:
        return []
    special_titles = item.get("special_titles") or {}
    if not special_titles:
        return []
    canonical = item.get("title") or ""
    return special_keys_from_name(
        name, title or canonical, special_titles, cfg.match.loose_trailing_s,
        alt_series_titles=(canonical,) if title and title != canonical else (),
    )


def _part_numbering_applies(cfg: Config, item: dict, needed_keys) -> bool:
    """match.miniseries_part_numbering for a single-season series. Season info
    comes from the episode list sync stores; the needed keys stand in before
    the first sync."""
    if not cfg.match.miniseries_part_numbering:
        return False
    return is_single_season(list((item.get("episode_air_years") or {}).keys()) or list(needed_keys))


def _select_candidates(
    results: list[dict], kind: str, title: str, item: dict, cfg: Config,
    item_priority: list[str], needed_keys: set[str], item_id: str,
    exclude_releases: set[str] = frozenset(), require_year: bool = False,
) -> dict[str, list[dict[str, Any]]]:
    """Group raw hub hits into release folders and apply the accept/reject guards
    (quality, adult, foreign-language dub, unwanted subs, title, year, season).

    `require_year` disables the normal yearless-release exemption in the
    year guard below, for both movies and TV — for a short/truncated title
    variant (e.g. the pre-subtitle-separator fallback), a short generic name
    trivially satisfies the title guards for ANY same-named release (a
    2-word franchise like "Spider-Man" for movies; a bare "Chernobyl" for TV,
    which — real incident — matched the wholly unrelated HBO 2019 miniseries
    while actually searching for the 2014 series "Chernobyl: Zone of
    Exclusion"), so the year becomes the only thing left distinguishing the
    requested title from every other entry; a yearless release can't be
    trusted to be the right one and must be rejected outright instead of
    exempted. See tv_release_matches_year's own docstring for the TV case.

    Returns {episode_key (or "movie") -> [candidate release dicts]}. Pure and
    synchronous — it neither touches the network nor state, so all side effects
    stay in poll_item / _queue_candidates.
    """
    # Build release-folder candidates from DIRECTORY results only — a scene
    # release is a whole folder, queued by its `id` so AirDC++ pulls it intact.
    # Loose file hits are ignored.
    groups: dict[str, dict[str, Any]] = {}
    for r in results:
        if not _is_directory_result(r):
            continue
        path = r.get("path") or ""
        release_name = (r.get("name") or path).rstrip("/").rsplit(_HUB_PATH_SEP, 1)[-1]
        if not release_name:
            continue
        g = groups.setdefault(
            path.rstrip("/"),
            {"release_name": release_name, "total_size": 0, "dir_id": None},
        )
        g["dir_id"] = r.get("id")
        g["total_size"] = max(g["total_size"], int(r.get("size") or 0))

    # Evaluate each release-folder group as a candidate.
    candidates_by_key: dict[str, list[dict[str, Any]]] = {}
    part_mode = kind == "tv" and _part_numbering_applies(cfg, item, needed_keys)
    for parent_dir, g in groups.items():
        release_name = g["release_name"]
        total_size = g["total_size"]
        # Skip releases a prior grab stalled on (dead sources) so the retry moves
        # to a different release / the next resolution instead of re-queuing it.
        if release_name in exclude_releases:
            log.debug("poll %s: skip %r — previously stalled release", item_id, release_name)
            continue
        if not passes_quality(release_name, total_size, kind, cfg.quality, item_priority):
            continue
        # Disc-source reject: DVDR/DVD-R means an untouched disc dump (a raw
        # .img/.iso, or VIDEO_TS with no single playable file) — reject by
        # name outright, since a whole-folder hub result has no file listing
        # to check.
        if is_disc_source_release(release_name):
            log.debug("poll %s: skip %r — disc source (DVDR)", item_id, release_name)
            continue
        # Adult-content reject: scene porn is tagged XXX and often shares a
        # word with a real title (e.g. "Roccos.World.Feet.Obsession.2.XXX").
        if is_adult_release(release_name, title):
            log.debug("poll %s: skip %r — adult/XXX content", item_id, release_name)
            continue
        # Language guard: reject foreign-language dubs (POLISH, GERMAN,
        # FRENCH, …) so e.g. 'In.The.Cut.2003.POLISH.720p.WEB' isn't grabbed
        # over the English BluRay. See _FOREIGN_LANG_RE for the kept/rejected
        # set (Nordic, East Asian and MULTi tags are not rejected by default).
        if is_foreign_language(release_name):
            log.debug("poll %s: skip %r — foreign-language dub", item_id, release_name)
            continue
        # Subtitle guard: reject releases muxed with unwanted foreign subs
        # (e.g. 'Custom.DKsubs' Danish subs) even when the audio is English.
        if has_unwanted_subs(release_name):
            log.debug("poll %s: skip %r — unwanted foreign subs", item_id, release_name)
            continue
        # Per-item required-tag allowlist (match.require_release_tags): for a
        # title that collides with a differently-produced same-named show, a
        # release must carry one of the configured tags (e.g. SWEDiSH) or it's
        # rejected — a no-op for every item not explicitly configured.
        required_tags = cfg.match.require_release_tags.get(item_id)
        if required_tags and not release_has_required_tag(release_name, required_tags):
            log.debug("poll %s: skip %r — missing required tag %s",
                      item_id, release_name, required_tags)
            continue
        # Movie title guard: the release must START with the movie title
        # (movies have no anchored-phrase guard like TV). Rejects a different
        # film that merely contains the title mid-name — e.g. the right year
        # but wrong movie "WhatsApp.Obsession.The.Murder...2026" for the movie
        # "Obsession", or "Roccos...Obsession.XXX". Scene abbreviation of long
        # subtitles is tolerated (first 2 words), so "Johan.Falk.GSI..." passes.
        if kind == "movie" and not release_starts_with_title(
            release_name, title, cfg.match.loose_trailing_s
        ):
            log.debug("poll %s: skip %r — not the requested movie (title not at start)",
                      item_id, release_name)
            continue
        # Reject a different, longer-titled film that merely begins with the same
        # words — e.g. 'The.Odyssey.with.Dan.Snow.2026' for the movie 'The Odyssey'.
        # The release's pre-year tokens must be a prefix of the requested title.
        if kind == "movie" and not movie_title_prefix_ok(
            release_name, title, cfg.match.loose_trailing_s
        ):
            log.debug("poll %s: skip %r — title has extra words before year, not %r",
                      item_id, release_name, title)
            continue
        # Year guard for movies: a sequel request ("...2", 2026) must not grab
        # the same-title older film. DVD/SD releases legitimately omit the year,
        # so a YEARLESS SD release is normally allowed; a yearless HD release, or
        # an SD release with a WRONG year, is rejected. require_year drops that
        # exemption (see the require_year note in the docstring above).
        # No known year at all (Radarr year 0 and no release dates = an
        # announced/TBA film): nothing can be verified, and no real release
        # exists yet, so anything the hubs return is a different film - e.g.
        # 'Road.House.2024...' for "Road House 2" (2026-12-06).
        if kind == "movie" and not item.get("year"):
            log.debug("poll %s: skip %r — movie has no known year yet (announced/TBA)",
                      item_id, release_name)
            continue
        if kind == "movie" and not release_matches_year(
            release_name, item.get("year"), tolerance=cfg.match.year_tolerance
        ):
            if require_year or not (is_sd_release(release_name) and not _YEAR_RE.search(release_name)):
                log.debug(
                    "poll %s: skip %r — year mismatch (want %s±%s)%s",
                    item_id, release_name, item.get("year"), cfg.match.year_tolerance,
                    " [strict: short-title fallback]" if require_year else "",
                )
                continue
        if kind == "tv":
            # Title guard: the hub search is a loose token match, so a search
            # for "Bad Judge" returns "Judge.Judy..." and "Star City" returns
            # "Star.Trek.Picard...Stardust.City". Reject any release whose name
            # doesn't carry the requested series title as a contiguous phrase.
            if not release_matches_title(release_name, title, anchored=True):
                log.debug(
                    "poll %s: skip %r — title doesn't match series %r",
                    item_id, release_name, title,
                )
                continue
            # Same-title different-series guard: words (or a wrong year) wedged
            # between the series title and the SxxExx marker mean a different
            # work wearing this series' name — e.g. the older Wallander film
            # adaptations 'Wallander.Hundarna.I.Riga.S01E01' /
            # 'Wallander.Villospar.2001.S01E03' for the 2005 series.
            if not tv_release_extra_words_ok(
                release_name, title, item.get("year"),
                cfg.match.year_tolerance, cfg.match.loose_trailing_s,
            ):
                log.debug(
                    "poll %s: skip %r — extra words/wrong year between series title and episode marker",
                    item_id, release_name,
                )
                continue
            eks = episode_keys_from_name(release_name)
            if not eks and part_mode and tv_release_extra_words_ok(
                release_name, title, item.get("year"),
                cfg.match.year_tolerance, cfg.match.loose_trailing_s, part_marker=True,
            ):
                eks = single_season_episode_keys(release_name)
            if not eks:
                # A special released under its own name, no S00Exx marker
                # ("Altered.Carbon.Resleeved.2020..."). Only with grab_specials.
                eks = _special_keys(cfg, item, release_name, title)
            if not eks:
                continue
            for ek in eks:
                # Skip Season 0 specials (S00Exx) unless match.grab_specials is set.
                if ek.upper().startswith("S00") and not cfg.match.grab_specials:
                    log.debug("poll %s: skip %r — season 0 special", item_id, release_name)
                    continue
                # Only queue still-needed episodes (wanted, not already queued,
                # not already downloaded) — never re-grab one we have or one
                # that's already downloading.
                if ek not in needed_keys:
                    continue
                # Per-episode year guard: reject a release whose carried year
                # doesn't match THIS episode's actual broadcast year — falls
                # back to the show's overall year if the specific episode's
                # air date isn't known yet (e.g. right after a fresh add,
                # before the first full sync populates episode_air_years).
                if cfg.match.tv_year_guard:
                    want_year = (item.get("episode_air_years") or {}).get(ek) or item.get("year")
                    if not tv_release_matches_year(release_name, want_year, cfg.match.year_tolerance, require_year):
                        log.debug(
                            "poll %s: skip %r — year mismatch for %s (want %s±%s)%s",
                            item_id, release_name, ek, want_year, cfg.match.year_tolerance,
                            " [strict: short-title fallback]" if require_year else "",
                        )
                        continue
                candidates_by_key.setdefault(ek, []).append(
                    {**g, "parent_dir": parent_dir}
                )
        else:
            # Reject TV releases that loosely matched the movie title (e.g.
            # "Deep Water" -> "Deep.Water.Salvage.S01..."). A movie folder
            # should never contain a season pack or episode-numbered release,
            # so reject any season/episode marker (bare Sxx, SxxExx, "Season N").
            if _SEASON_OR_EP_RE.search(release_name):
                log.debug(
                    "poll %s: skip %r — looks like a TV release (season/episode), not a movie",
                    item_id, release_name,
                )
                continue
            candidates_by_key.setdefault("movie", []).append(
                {**g, "parent_dir": parent_dir}
            )
    return candidates_by_key


async def _queue_candidates(
    ad: AirDCPP, state: State, cfg: Config, iid: str, kind: str, item_id: str,
    candidates_by_key: dict[str, list[dict[str, Any]]], in_queue_keys: set[str],
    target_base_smb: str, item_priority: list[str],
    lang_priority: Optional[list[str]] = None,
) -> int:
    """Queue the best release for each still-needed key into AirDC++, mirroring
    the hub's sub-folder layout (Sample/, etc.) under the destination. Returns the
    number of keys queued. Movie keys get a completed marker here; TV done-ness
    comes from hasFile/finish, so TV keys are tracked via the live queue instead.
    """
    queued = 0
    # Queue episodes oldest-first (S01E01 before S01E02, season 1 before 2).
    # Keys are zero-padded SxxExx so a plain lexicographic sort is already
    # chronological; the lone "movie" key is unaffected.
    for key in sorted(candidates_by_key):
        candidates = candidates_by_key[key]
        if key in in_queue_keys:
            continue  # already in the AirDC++ queue (bridge- or user-queued)
        # Movies dedup on the completed marker (verified on disk by the
        # fast-skip); TV relies on the live queue check above, so an episode
        # you remove from the queue gets searched & re-grabbed next sweep.
        # refetch_deleted off (default) also keeps a deleted-after-fulfilment
        # movie from being re-grabbed; on = *arr-style always re-fetch.
        if kind == "movie" and not cfg.poller.refetch_deleted \
                and await state.is_completed(item_id, key):
            continue
        best = max(
            candidates,
            key=lambda g: score_result(
                g["release_name"], g["total_size"], cfg.quality, item_priority, lang_priority
            ),
        )
        release_name: str = best["release_name"]

        # Season layer for TV (sonarr's seasonFolderFormat is "Season.{season}"
        # — dot, not space). Movies go straight under the movie root.
        if kind == "tv":
            season_num = season_of_episode_key(key) or 0
            parent_for_folder = target_base_smb + f"Season.{season_num}\\"
        else:
            parent_for_folder = target_base_smb

        # Queue the entire release folder by its directory id into the PARENT
        # dir. AirDC++ recreates the release folder under the parent, so we
        # pass the parent (not the release folder) to avoid a name/name nest.
        resp = await ad.queue_result(iid, best["dir_id"], parent_for_folder)
        if resp is not None:
            bid = (resp.get("bundle_info") or {}).get("id")
            if kind == "movie":  # TV done-ness comes from hasFile/finish, not queue time
                await state.mark_completed(
                    item_id, key, str(bid) if bid else None, release_name
                )
            queued += 1
            log.info(
                "queue %s key=%s folder=%r -> %s OK (whole folder)",
                item_id, key, release_name, parent_for_folder,
            )
        else:
            log.warning(
                "queue %s key=%s folder=%r -> failed",
                item_id, key, release_name,
            )
    return queued


def _scope_to_requested_seasons(keys: set[str], item: dict, cfg: Optional[Config] = None) -> set[str]:
    """Restrict episode keys to item['requested_seasons'] (the season(s) an
    active Jellyseerr request actually asked for), when known. A series can
    have Sonarr-monitored seasons well beyond what was ever requested — e.g.
    leftover monitoring from before this item was ever actively tracked — and
    without this, the drain-everything-monitored/oldest-first search would grab
    all of it, not just the requested season. No-op when requested_seasons is
    unset (Jellyseerr integration off, or not yet synced) — same fail-open as
    the rest of the Jellyseerr-gated behavior.

    With match.grab_specials on, Season 0 is always kept: Jellyseerr normally
    can't request specials at all, so a monitored special only got into the
    wanted set because someone monitored it in Sonarr on purpose."""
    seasons = item.get("requested_seasons")
    if not seasons:
        return keys
    want = set(seasons)
    if cfg is not None and cfg.match.grab_specials:
        want.add(0)
    return {k for k in keys if season_of_episode_key(k) in want}


# "Check other releases" candidate cache — one browse-then-pick session per
# (item, key). Its whole purpose is letting select_release skip a second
# hub search: AirDC++ keeps a search instance (and its results, addressable
# by tth for a download call) alive server-side for a while on its own
# (~30 min, observed) regardless of whether we hang onto it — so NOT
# calling delete_instance right after listing means a same-session "Use
# this" click can queue straight from the instance the listing already
# made, with no re-search. Kept under this TTL to stay safely inside
# AirDC++'s own expiry; select_release re-searches (the old, always-correct
# behavior) as a fallback whenever the cache has nothing usable — expired,
# evicted, or dc-bridge restarted since. A private hub can flag/kick a
# client for searching too often, so avoiding a redundant search here
# matters, not just latency.
_CANDIDATE_CACHE_TTL_SECONDS = 25 * 60
_CANDIDATE_CACHE: dict[str, dict[str, Any]] = {}


def _candidate_cache_key(item_id: str, key: str) -> str:
    return f"{item_id}:{key}"


def _purge_expired_candidate_cache_entries() -> list[dict]:
    """Drop (and return, for the caller to delete_instance) every cache
    entry past its TTL — opportunistic, called from both entry points so
    no separate background task is needed. AirDC++ would expire the
    instance itself either way; this just stops dc-bridge's own dict
    growing unbounded across many browsed-but-never-picked items."""
    now = time.time()
    expired = [k for k, v in _CANDIDATE_CACHE.items() if now - v["created_at"] > _CANDIDATE_CACHE_TTL_SECONDS]
    return [_CANDIDATE_CACHE.pop(k) for k in expired]


async def _delete_instance_if_unreferenced(ad: AirDCPP, iid: int) -> None:
    """A season listing (list_season_candidates) caches ONE search instance
    under every episode key it covers — only delete the instance once no
    remaining cache entry still points at it."""
    if any(v["iid"] == iid for v in _CANDIDATE_CACHE.values()):
        return
    try:
        await ad.delete_instance(iid)
    except Exception:
        log.debug("delete_instance %s failed (ignored)", iid)


async def _evict_candidate_cache(ad: AirDCPP, cache_key: str) -> None:
    entry = _CANDIDATE_CACHE.pop(cache_key, None)
    if entry is not None:
        await _delete_instance_if_unreferenced(ad, entry["iid"])


# Scene tags that end the title part of a folder named after a whole release
# ("Skrotnisse.Och.Hans.Vanner.1985.SWEDiSH.PROPER.DVDRip.XviD-iLS").
_FOLDER_TAG_RE = re.compile(
    r"\b(?:S\d{1,2}(?:E\d{1,3})?|SWEDiSH|NORDiC|DANiSH|NORWEGiAN|FiNNiSH|PROPER|REPACK|iNTERNAL|"
    r"COMPLETE|DVDRip|BDRip|BluRay|WEB(?:-?DL|Rip)?|HDTV|XviD|x26[45]|H\.?26[45]|\d{3,4}p)\b.*$",
    re.I,
)
_TRAILING_YEAR_RE = re.compile(r"\s*\(?\b(?:19|20)\d{2}\)?\s*$")


def _title_words(t: str) -> str:
    """A title reduced for comparison: ASCII words only, "&" read as "and", and a
    trailing year or "(US)"-style country tag dropped — so "Dr. Phil"/"Dr.Phil",
    "Superman & Lois"/"Superman.And.Lois" and "Paradise (2025)"/"Paradise"
    count as the same title."""
    t = to_ascii(t).lower().replace("&", " and ").replace("'", "")
    t = re.sub(r"\s*\((?:us|uk|au|nz|ca)\)\s*$", "", t)
    t = _TRAILING_YEAR_RE.sub("", t)
    return " ".join(re.findall(r"[a-z0-9]+", t))


def _folder_title(item: dict) -> str:
    """The title a TV series' library folder spells ("…/Series/I.Mumindalen" ->
    "I Mumindalen"), cut before any scene tags and trailing year. The folder is
    usually named after the releases actually grabbed, which may follow a
    title *arr doesn't list (Moomin's Swedish releases are "I.Mumindalen.
    S01E01…", and TMDB's alt titles have only "Mumins 1990"). "" for a movie
    (its target is the shared movies root, not a per-title folder)."""
    if item.get("kind") != "tv" or not item.get("target_dir_fs"):
        return ""
    name = re.sub(r"[._]+", " ", Path(item["target_dir_fs"]).name)
    name = _FOLDER_TAG_RE.sub("", name)
    return _TRAILING_YEAR_RE.sub("", name).strip()


def _dedupe_titles(titles: list[str]) -> list[str]:
    """`titles` in order, dropping blanks and any that compare equal
    (_title_words) to an earlier one."""
    seen: set[str] = set()
    out = []
    for t in titles:
        w = _title_words(t or "")
        if w and w not in seen:
            seen.add(w)
            out.append(t)
    return out


def _extra_search_titles(cfg: Config, item: dict) -> list[str]:
    """match.extra_search_titles configured for this item (titles *arr doesn't
    know it by), minus any that compare equal to the canonical title."""
    return _dedupe_titles([item["title"], *cfg.match.extra_search_titles.get(item["id"], [])])[1:]


def _listing_title_variants(cfg: Config, item: dict) -> list[str]:
    """Titles the human-triggered listing/select pair searches under — any
    configured extra titles first (they're configured BECAUSE the canonical
    title doesn't find the releases), then the series' own folder title (same
    reason, automatically — a person picks from the listing, so a looser
    title is safe here; polls don't use it), then the canonical title, then
    the same ranked alt titles a poll would fall back to."""
    title = item["title"]
    extras = _extra_search_titles(cfg, item)
    rest = _dedupe_titles(
        [title] + rank_alt_titles(title, list(item.get("alt_titles") or []))[: max(0, cfg.poller.alt_title_search_limit)]
    )
    known = {_title_words(t) for t in extras + rest}
    folder = _folder_title(item)
    return extras + ([folder] if folder and _title_words(folder) not in known else []) + rest


def _single_season_fallback_queries(title_query: str, key: str = "") -> list[str]:
    """Hub queries for a single-season series whose releases carry no SxxExx.
    For one episode `key`, "<title> E07" first — a bare-title search of a long
    series is truncated by the hub's per-user result caps (100 results only
    reached E10 of Vi pa Saltkrakan's 13). Then the bare title — it returns
    "Title.Part1..." and "Title.E01..." releases alike, so a few old "Part N"
    rips can't stop the search short of the "EN" ones (a lone "E" can't be a
    search term: it matches nearly everything) — then "<title> Part" in case
    the bare title's results were truncated before the Part releases."""
    episode = [f"{title_query} E{key.upper().split('E', 1)[1]}"] if key else []
    return episode + [title_query, f"{title_query} Part"]


def _candidate_rows(
    cfg: Config, groups: list[dict], item_priority: list[str], lang_priority: list[str],
) -> list[dict]:
    """The listing's per-release rows, scored and sorted best first. Several
    users sharing the same release (copies differing slightly in size) collapse
    to its best-scored copy — select_release picks the source by name anyway."""
    rows = sorted((
        {
            "release_name": g["release_name"],
            "size_bytes": g["total_size"],
            "score": score_result(g["release_name"], g["total_size"], cfg.quality, item_priority, lang_priority),
            "languages": sorted(release_languages(g["release_name"])),
            "is_repack": is_repack(g["release_name"]),
            "whole_folder": bool(g.get("dir_id")),
        }
        for g in groups
    ), key=lambda c: c["score"], reverse=True)
    seen: set[str] = set()
    return [r for r in rows if not (r["release_name"] in seen or seen.add(r["release_name"]))]


async def _search_listing_variant(
    cfg: Config, ad: AirDCPP, item: dict, key: str, title_variant: str, wait: float,
    item_priority: list[str],
) -> tuple[Optional[int], int, list[dict]]:
    """One hub search under `title_variant` + the normal guards. Returns
    (instance_id, raw result count, passing groups for `key`)."""
    title_query = loosen_hyphens_for_search(sanitize_for_dc_search(title_variant))
    search_query = f"{title_query} {key}" if item["kind"] == "tv" else title_query
    iid, results = await ad.search_release_candidates(search_query, wait)
    if iid is None:
        return None, 0, []
    groups = _select_candidates(
        results, item["kind"], title_variant, item, cfg, item_priority, {key}, item["id"],
    ).get(key, [])
    sp_title = (
        special_search_title(title_variant, (item.get("special_titles") or {}).get(key) or "",
                             (item.get("title") or "",))
        if item["kind"] == "tv" and cfg.match.grab_specials and season_of_episode_key(key) == 0
        else None
    )
    if not groups and sp_title:
        # Title-named Season 0 special — see the same fallback in poll_item.
        try:
            await ad.delete_instance(iid)
        except Exception:
            log.debug("delete_instance %s failed (ignored)", iid)
        iid, results = await ad.search_release_candidates(
            loosen_hyphens_for_search(sanitize_for_dc_search(sp_title)), wait,
        )
        if iid is None:
            return None, 0, []
        groups = _select_candidates(
            results, item["kind"], title_variant, item, cfg, item_priority, {key}, item["id"],
        ).get(key, [])
    if not groups and item["kind"] == "tv" and _part_numbering_applies(cfg, item, {key}):
        # Miniseries "Part N" / bare "EN" naming — see the same fallback in poll_item.
        for fallback in _single_season_fallback_queries(title_query, key):
            try:
                await ad.delete_instance(iid)
            except Exception:
                log.debug("delete_instance %s failed (ignored)", iid)
            iid, results = await ad.search_release_candidates(fallback, wait)
            if iid is None:
                return None, 0, []
            groups = _select_candidates(
                results, item["kind"], title_variant, item, cfg, item_priority, {key}, item["id"],
            ).get(key, [])
            if groups:
                break
    return iid, len(results), groups


async def list_release_candidates(
    cfg: Config, ad: AirDCPP, item: dict, key: str, wait: float = 8.0,
) -> list[dict]:
    """Human-triggered only (media-audit's "Check other releases" button,
    via web.py's GET /candidates/{item}): one hub search, returning every
    release that passes the SAME guards a normal poll applies
    (_select_candidates — quality, adult, language, title, year, season),
    scored the SAME way score_result would rank them for this item, sorted
    best first. Queues nothing. `key` is "movie" for a movie, or one
    SxxExx episode key for TV — a release is per-episode on the scene, so
    "candidates for a whole series" wouldn't mean anything.

    Leaves the search instance OPEN and caches it (see _CANDIDATE_CACHE)
    so a same-session select_release can queue without searching again —
    only deleted here if nothing passed the guards (nothing worth keeping
    alive) or a stale entry for this exact (item, key) already existed
    (a fresh browse supersedes an old uncommitted one)."""
    item_id = item["id"]
    cache_key = _candidate_cache_key(item_id, key)

    for stale in _purge_expired_candidate_cache_entries():
        await _delete_instance_if_unreferenced(ad, stale["iid"])
    await _evict_candidate_cache(ad, cache_key)

    item_priority = item.get("quality_priority") or []
    lang_priority = resolve_lang_priority(cfg.quality, item.get("target_dir_fs"))

    # Same language-aware title fallback as a poll: canonical title first; if
    # it yields nothing, or nothing in the preferred language, try the ranked
    # alt titles and keep the first that has a preferred-language release
    # (else the first that had anything at all).
    iid, groups, n_results = None, [], 0
    for title_variant in _listing_title_variants(cfg, item):
        v_iid, v_n, v_groups = await _search_listing_variant(
            cfg, ad, item, key, title_variant, wait, item_priority,
        )
        if v_iid is None:
            continue
        n_results += v_n
        preferred = bool(v_groups) and has_preferred_language([g["release_name"] for g in v_groups], lang_priority)
        if v_groups and (iid is None or preferred):
            if iid is not None:
                await ad.delete_instance(iid)
            iid, groups = v_iid, v_groups
        else:
            await ad.delete_instance(v_iid)
        if preferred:
            break
    if iid is None:
        log.info("candidates %s key=%s: %d hub result(s) -> 0 passing candidate(s)", item_id, key, n_results)
        return []

    _CANDIDATE_CACHE[cache_key] = {
        "iid": iid, "by_name": {g["release_name"]: g for g in groups}, "created_at": time.time(),
    }
    out = _candidate_rows(cfg, groups, item_priority, lang_priority)
    log.info("candidates %s key=%s: %d hub result(s) -> %d passing candidate(s)",
             item_id, key, n_results, len(out))
    return out


async def _search_season_variant(
    cfg: Config, ad: AirDCPP, item: dict, season: int, keys: set[str], title_variant: str,
    wait: float, item_priority: list[str],
) -> tuple[Optional[int], int, dict[str, list[dict]]]:
    """One hub search for a whole season ("<title> S05E" — a substring term,
    so it matches every episode's release folder at once) + the normal
    guards. Returns (instance_id, raw result count, passing groups by key)."""
    title_query = loosen_hyphens_for_search(sanitize_for_dc_search(title_variant))
    iid, results = await ad.search_release_candidates(f"{title_query} S{season:02d}E", wait)
    if iid is None:
        return None, 0, {}
    by_key = _select_candidates(results, "tv", title_variant, item, cfg, item_priority, keys, item["id"])
    if not by_key and _part_numbering_applies(cfg, item, keys):
        # Miniseries "Part N" / bare "EN" naming — see the same fallback in poll_item.
        for fallback in _single_season_fallback_queries(title_query):
            try:
                await ad.delete_instance(iid)
            except Exception:
                log.debug("delete_instance %s failed (ignored)", iid)
            iid, results = await ad.search_release_candidates(fallback, wait)
            if iid is None:
                return None, 0, {}
            by_key = _select_candidates(results, "tv", title_variant, item, cfg, item_priority, keys, item["id"])
            if by_key:
                break
    return iid, len(results), by_key


# At most this many "<title> S01E1"-style follow-up searches per season
# listing (one per block of ten episodes the first search missed).
_SEASON_BLOCK_SEARCH_LIMIT = 5


async def list_season_candidates(
    cfg: Config, ad: AirDCPP, item: dict, season: int, episode_keys: list[str], wait: float = 8.0,
) -> dict[str, list[dict]]:
    """Season-wide form of list_release_candidates — media-audit's "Replace
    season" panel. ONE hub search per title variant covers every episode of
    the season, instead of one search per episode. Returns {episode key ->
    candidates, scored and sorted best first}; a key with nothing passing is
    simply absent. Queues nothing.

    The one search instance is cached under EVERY episode key it covers, so
    each episode's select_release can still queue straight from it with no
    re-search; the instance is only deleted once the last of those entries
    is spent or expires (_delete_instance_if_unreferenced)."""
    item_id = item["id"]
    keys = set(episode_keys)

    for stale in _purge_expired_candidate_cache_entries():
        await _delete_instance_if_unreferenced(ad, stale["iid"])
    for key in keys:
        await _evict_candidate_cache(ad, _candidate_cache_key(item_id, key))

    item_priority = item.get("quality_priority") or []
    lang_priority = resolve_lang_priority(cfg.quality, item.get("target_dir_fs"))

    # Same language-aware title fallback as list_release_candidates.
    iid, by_key, n_results, win_title = None, {}, 0, ""
    for title_variant in _listing_title_variants(cfg, item):
        v_iid, v_n, v_by_key = await _search_season_variant(
            cfg, ad, item, season, keys, title_variant, wait, item_priority,
        )
        if v_iid is None:
            continue
        n_results += v_n
        names = [g["release_name"] for groups in v_by_key.values() for g in groups]
        preferred = bool(names) and has_preferred_language(names, lang_priority)
        if v_by_key and (iid is None or preferred):
            if iid is not None:
                await ad.delete_instance(iid)
            iid, by_key, win_title = v_iid, v_by_key, title_variant
        else:
            await ad.delete_instance(v_iid)
        if preferred:
            break
    if iid is None:
        log.info("candidates %s season=%s: %d hub result(s) -> 0 passing candidate(s)", item_id, season, n_results)
        return {}
    iid_by_key = dict.fromkeys(by_key, iid)

    # Hub users cap the results they return per search, so a long season's
    # one search comes back cut short (Moomin: 61 results reached E10 of 29).
    # Re-ask, under the title that worked, for each block of ten the missing
    # episodes fall in — "<title> S01E1" matches E10-E19 as a substring term —
    # a few searches instead of one per missing episode.
    missing = keys - set(by_key)
    blocks = sorted({k.upper()[:-1] for k in missing if re.fullmatch(r"S\d{2}E\d{2}", k, re.I)})
    if by_key and missing and len(blocks) <= _SEASON_BLOCK_SEARCH_LIMIT:
        title_query = loosen_hyphens_for_search(sanitize_for_dc_search(win_title))
        # Season-less naming ("Title.E07…", single-season series) needs "E1",
        # not "S01E1", to match.
        seasonless = not any(
            episode_keys_from_name(g["release_name"]) for groups in by_key.values() for g in groups
        )
        for block in blocks:
            want = {k for k in missing if k.upper().startswith(block)}
            term = block[block.index("E"):] if seasonless else block
            b_iid, results = await ad.search_release_candidates(f"{title_query} {term}", wait)
            if b_iid is None:
                continue
            n_results += len(results)
            b_by_key = _select_candidates(results, "tv", win_title, item, cfg, item_priority, want, item_id)
            if not b_by_key:
                await ad.delete_instance(b_iid)
                continue
            for key, groups in b_by_key.items():
                by_key[key], iid_by_key[key] = groups, b_iid

    now = time.time()
    out: dict[str, list[dict]] = {}
    for key, groups in by_key.items():
        _CANDIDATE_CACHE[_candidate_cache_key(item_id, key)] = {
            "iid": iid_by_key[key], "by_name": {g["release_name"]: g for g in groups}, "created_at": now,
        }
        out[key] = _candidate_rows(cfg, groups, item_priority, lang_priority)
    log.info("candidates %s season=%s: %d hub result(s) -> candidates for %d/%d episode(s)",
             item_id, season, n_results, len(out), len(keys))
    return out


async def select_release(
    cfg: Config, state: State, ad: AirDCPP, item: dict, key: str, release_name: str,
) -> Optional[int]:
    """Human-triggered only (POST /candidates/{item}/select) — queues one
    release NAMED by the caller (from a prior list_release_candidates
    call) in place of whatever's at this key now. media-audit deletes the
    old file/*arr record BEFORE calling this — dc-bridge's own fin mount
    is read-only (see docker run), so it has no way to do that part
    itself. This function is purely dc-bridge's own side of a "replace":

      1. Drop the completed marker for this key (movie: "movie"; TV: the
         episode key) so it's not treated as already-satisfied.
      2. Remove any AirDC++ bundle still occupying this key — a stale one
         left over from the old grab, or a same-named one a user queued —
         so the queue below doesn't collide or get skipped as
         already-in-queue.
      3. Queue `release_name`, either straight from the still-open
         instance the matching list_release_candidates call cached (no
         second hub search — see _CANDIDATE_CACHE), or, if that's gone
         (expired past _CANDIDATE_CACHE_TTL_SECONDS, evicted by a newer
         browse, or dc-bridge restarted since), by re-running the search +
         the SAME guards a normal poll applies (_select_candidates) and
         confirming `release_name` is still among the results — a human's
         pick is never queued unvalidated, whichever path is taken.
      4. Queue it via the existing _queue_candidates (identical to what a
         normal poll would do once it had picked this as the winner).

    Returns the number queued (0 or 1), or None if `release_name` isn't
    resolvable at all (cache miss AND gone from a fresh search) — the
    caller (web.py) turns that into a 404 rather than silently queueing
    something else."""
    kind = item["kind"]
    title = item["title"]
    item_id = item["id"]
    cache_key = _candidate_cache_key(item_id, key)

    await state.clear_completed(item_id, key)
    bundles = await ad.list_bundles() or []
    for b in bundles:
        name = b.get("name") or ""
        if kind == "movie":
            occupies_key = release_matches_title(name, title, anchored=True) \
                and release_matches_year(name, item.get("year"))
        else:
            occupies_key = release_matches_title(name, title, anchored=True) \
                and key in _bundle_episode_keys(cfg, item, name)
        if occupies_key and b.get("id") is not None:
            await ad.remove_bundle(b["id"], remove_finished=False)
            log.warning("select %s: removed stale bundle %r occupying %s", item_id, name, key)

    item_priority = item.get("quality_priority") or []
    lang_priority = resolve_lang_priority(cfg.quality, item.get("target_dir_fs"))
    target_base_smb = _to_smb_dir(item["target_dir_fs"], cfg.path_map)

    cached = _CANDIDATE_CACHE.get(cache_key)
    if cached is not None and time.time() - cached["created_at"] <= _CANDIDATE_CACHE_TTL_SECONDS \
            and release_name in cached["by_name"]:
        iid = cached["iid"]
        chosen = [cached["by_name"][release_name]]
        try:
            queued = await _queue_candidates(
                ad, state, cfg, iid, kind, item_id,
                {key: chosen}, set(), target_base_smb, item_priority, lang_priority,
            )
        finally:
            _CANDIDATE_CACHE.pop(cache_key, None)
            await _delete_instance_if_unreferenced(ad, iid)
        log.warning("select %s: queued=%s release=%r key=%s (from the cached listing, no re-search)",
                    item_id, bool(queued), release_name, key)
        return queued

    # Cache miss — the listing expired, was superseded, or this dc-bridge
    # process restarted since. Fall back to the original always-correct
    # path: search again and re-validate before queueing.
    _CANDIDATE_CACHE.pop(cache_key, None)
    # The release may only be findable under an alt title (see
    # list_release_candidates) — try each until it turns up.
    queued = None
    for title_variant in _listing_title_variants(cfg, item):
        iid, _n, groups = await _search_listing_variant(
            cfg, ad, item, key, title_variant, 8.0, item_priority,
        )
        if iid is None:
            continue
        try:
            chosen = [g for g in groups if g["release_name"] == release_name]
            if not chosen:
                continue
            queued = await _queue_candidates(
                ad, state, cfg, iid, kind, item_id,
                {key: chosen}, set(), target_base_smb, item_priority, lang_priority,
            )
            break
        finally:
            try:
                await ad.delete_instance(iid)
            except Exception:
                log.debug("delete_instance %s failed (ignored)", iid)
    if queued is None:
        return None

    log.warning("select %s: queued=%s release=%r key=%s (cache miss, re-searched)",
                item_id, bool(queued), release_name, key)
    return queued


_ITEM_POLL_LOCKS: dict[str, asyncio.Lock] = {}


def _item_poll_lock(item_id: str) -> asyncio.Lock:
    """One lock per tracked item, created on first use."""
    lock = _ITEM_POLL_LOCKS.get(item_id)
    if lock is None:
        lock = asyncio.Lock()
        _ITEM_POLL_LOCKS[item_id] = lock
    return lock


async def poll_item(
    cfg: Config, state: State, ad: AirDCPP, item: dict,
    completion: Optional[dict[str, str]] = None,
    bundles: Optional[list[dict]] = None,
    force: bool = False,
) -> bool:
    """Serialize search rounds per item so overlapping webhook reactions can't
    double-grab. Jellyseerr fires several events for one new request (MEDIA_PENDING,
    MEDIA_APPROVED), each spawning a react task; run concurrently they both snapshot
    an empty AirDC++ queue before either queues, so the in-queue guard passes twice
    and two quality tiers of the same movie download at once (seen live: a WEB-DL
    and a BluRay of 'Normal' both queued). Under the lock the second run re-reads a
    fresh queue and no-ops via the existing _movie_in_queue / cadence guards.

    `force` (manual /poll only) bypasses the schedule gate — back-off and
    air/release gating — but none of the correctness guards."""
    async with _item_poll_lock(str(item["id"])):
        return await _poll_item(cfg, state, ad, item, completion, bundles, force)


async def _poll_item(
    cfg: Config, state: State, ad: AirDCPP, item: dict,
    completion: Optional[dict[str, str]] = None,
    bundles: Optional[list[dict]] = None,
    force: bool = False,
) -> bool:
    """Run one search round for one tracked item; queue matches not yet completed.

    The scene-release model: each TV episode is its own folder on the hub, holding
    a multi-volume RAR set (.rar/.r00/.r01/...) plus companions (.sfv, .nfo, sample).
    We don't get the folder as one result — we get every file inside it as a
    separate hit. So we:
      1) Group hits by their hub parent directory (the release folder).
      2) Evaluate quality on the RELEASE FOLDER NAME (which carries the WEB / 1080p /
         release group metadata) and on the SUM of file sizes.
      3) Extract the episode key from the release folder name (S03E04 etc.).
      4) Dedup per (item, episode_key) — once an episode is queued, we never
         queue it again, regardless of later/better releases.
      5) Queue every file in the matching release folder with the same
         target_directory so the whole release lands intact next to the media
         library — matching the complete-release layout.
      6) Delete the search instance after.
    """
    title = item["title"]
    kind = item["kind"]
    item_id = item["id"]
    target_dir_fs = item["target_dir_fs"]
    # Quality preference comes from this item's Sonarr/Radarr profile (resolved at
    # sync time); empty falls back to the config quality rules.
    item_priority = item.get("quality_priority") or []
    # Per-path audio-language preference (quality.language_priority) — e.g.
    # Swedish-then-English for anything under TV.For.Children. Empty otherwise.
    lang_priority = resolve_lang_priority(cfg.quality, target_dir_fs)

    # Fast-skip movies whose grab is genuinely done. A completed marker only
    # records that we QUEUED a release — verify it actually landed on disk (via
    # AirDC++) before trusting it. A missing/partial grab past the grace window
    # is treated as stalled: prune the marker and re-search (the now-deployed
    # year/season guards stop it re-grabbing the wrong release).
    if kind == "movie":
        marker = await state.get_completed(item_id, "movie")
        if marker:
            rel, qat = marker
            if completion is not None and item_id in completion:
                comp = completion[item_id]
            else:
                comp = await movie_completion(ad, cfg, item, rel, qat, int(time.time()))
            if comp == "complete":
                # Download landed — clear the finished bundle from the queue (files
                # stay on disk) and fire a targeted Radarr rescan so it imports the
                # movie and marks it present (Jellyseerr availability + stops the
                # bridge re-searching it). Availability itself stays *arr/Jellyfin's
                # job; the bridge only nudges the rescan.
                if rel and rel != "(pre-existing)":
                    await remove_completed_bundle(ad, rel)
                    # Repoint Radarr at the scene folder BEFORE the rescan so it
                    # imports the file in place instead of leaving it unmapped.
                    await reconcile_movie_path(cfg, item_id, rel)
                    await trigger_arr_rescan(cfg, item_id)
                    # Verified fallback (opt-in): if Radarr STILL hasn't imported
                    # after the grace window, force the Jellyseerr request to
                    # available so it doesn't sit on "processing" forever.
                    if cfg.jellyseerr.force_available_on_stuck:
                        media_id = item.get("jellyseerr_media_id")
                        grace = cfg.jellyseerr.force_available_grace_hours * 3600
                        if media_id and (int(time.time()) - int(qat or 0)) >= grace \
                                and await arr_has_imported(cfg, item) is False:
                            await mark_jellyseerr_available(cfg, item_id, media_id)
                return False
            if comp == "downloading":
                log.debug("poll %s: movie still downloading, skipping", item_id)
                return False
            log.info("poll %s: prior grab %r stalled/missing — re-searching", item_id, rel)
            await state.clear_completed(item_id, "movie")

    # Verified fallback for stuck TV (opt-in): when the series is done from the
    # air-gate's view but Sonarr never imported the episodes the bridge grabbed,
    # force the Jellyseerr request to available so it doesn't sit on "processing"
    # forever. A still-airing series (cadence != "complete") is never force-marked.
    if kind == "tv" and cfg.jellyseerr.force_available_on_stuck:
        now_ts = int(time.time())
        if compute_cadence(item, cfg, now_ts).get("status") == "complete":
            markers = await state.get_completed_keys(item_id)  # [(key, release_name, queued_at), ...]
            keys = {k for k, _rel, _qat in markers}
            newest = max((int(q or 0) for _k, _r, q in markers), default=0)
            media_id = item.get("jellyseerr_media_id")
            grace = cfg.jellyseerr.force_available_grace_hours * 3600
            if keys and media_id and (now_ts - newest) >= grace \
                    and await arr_has_imported(cfg, item, completed_keys=keys) is False:
                await mark_jellyseerr_available(cfg, item_id, media_id)
                return False

    # Jellyseerr-driven filter: when configured, only poll items currently
    # carrying an active Jellyseerr request. Items without a request stamp
    # (request_status is NULL) are skipped — the bridge becomes a strict
    # Jellyseerr worklist instead of polling everything in *arr.
    if cfg.jellyseerr.url and cfg.jellyseerr.api_key:
        rs = item.get("request_status")
        if rs not in cfg.jellyseerr.active_statuses:
            log.debug(
                "poll %s: request_status=%r not in active list, skipping",
                item_id,
                rs,
            )
            return False

    # The AirDC++ queue is global, so the poller sweep fetches it once and shares
    # the snapshot across every item via `bundles`. Fall back to a direct fetch
    # for the one-off /poll endpoint, which passes no cache.
    if bundles is None:
        bundles = await ad.list_bundles() or []

    # TV: snapshot the AirDC++ queue once. Clear finished episode bundles (files
    # stay on disk) + targeted-rescan the series so *arr imports them; and note
    # which episodes already have a bundle so we neither search nor re-grab them
    # (covers both bridge- and user-queued episodes).
    in_queue_keys: set[str] = set()
    needed_keys: set[str] = set()
    if kind == "tv":
        wanted = set(item.get("monitored_keys") or [])
        tv_bundles = bundles
        suspect = await remove_finished_tv_bundles(ad, state, cfg, item, tv_bundles)
        # Clear dead-sourced (stalled) bundles BEFORE reading the queue, so their
        # episodes re-enter needed_keys and get retried with a different release.
        freed = await remove_stalled_tv_bundles(ad, state, cfg, item, tv_bundles, int(time.time()))
        freed += suspect
        # verify_tv_imports also drops the marker for any "completed" grab that
        # turns out incomplete on disk (a partial/dead grab that will never
        # import) — folded into `freed` so those re-search this sweep too.
        freed += await verify_tv_imports(cfg, state, item, int(time.time()))
        if freed:
            # Force this item due THIS sweep (the cadence gate below runs next):
            # a backed-off series must re-search the episodes we just freed now,
            # not wait out its back-off tier. Persist so it keeps draining.
            item["search_backlog"] = max(int(item.get("search_backlog") or 0), freed)
            await state.set_search_backlog(item_id, item["search_backlog"])
        in_queue_keys = _series_keys_in_queue(
            tv_bundles, title, seasonless=_part_numbering_applies(cfg, item, wanted),
            special_key_fn=lambda n: _special_keys(cfg, item, n),
        )
        # Still needed = wanted, minus what's already in the queue, minus what we
        # already have (completed markers / Sonarr hasFile). This is what we search
        # for and queue; removing a queued (un-finished) episode brings it back.
        # With refetch_deleted off (default), the completed markers also keep a
        # once-fulfilled-then-deleted episode from being re-grabbed; turning it on
        # restores *arr-style "always re-fetch missing monitored episodes".
        done = set() if cfg.poller.refetch_deleted else {
            k for k, _, _ in await state.get_completed_keys(item_id)
        }
        needed_keys = _scope_to_requested_seasons(wanted - in_queue_keys - done, item, cfg)

    now_ts = int(time.time())

    # Schedule decision (TV air-date gate, then age back-off) — shared with the
    # schedule report via compute_cadence so the two never drift.
    decision = compute_cadence(item, cfg, now_ts)
    if not decision["due"]:
        if not force:
            log.debug("poll %s: %s — %s, skipping", item_id, decision["status"], decision["detail"])
            return False
        log.info("poll %s: forced — bypassing schedule gate (%s, %s)",
                 item_id, decision["status"], decision["detail"])
    if decision["status"] == "aired":
        log.info("poll %s: episode aired %s — searching now",
                 item_id, item.get("air_anchor_utc"))
    elif decision["status"] == "initial":
        log.info("poll %s: fresh request — initial search (availability gate bypassed this once)",
                 item_id)

    # Queue-aware: don't spam the DC hubs for anything already in the AirDC++
    # queue (yours or the bridge's). Remove a bundle and it re-enters the search
    # set automatically next sweep (unless *arr now reports it present).
    if kind == "tv":
        if not needed_keys and decision["status"] == "initial":
            # Fully-unaired series: the synced monitored_keys only carry AIRED
            # episodes, so the probe search would have nothing to look for. Pull
            # the monitored, file-less episode list live from Sonarr (any air
            # status) for this one search; the per-poll cap bounds the burst.
            sid = item_id.partition(":")[2]
            live = await sonarr_monitored_missing_keys(cfg, sid)
            if live:
                needed_keys = _scope_to_requested_seasons(live - in_queue_keys - done, item, cfg)
                log.info("poll %s: initial search across %d monitored episode(s) (incl. unaired)",
                         item_id, len(needed_keys))
        if not needed_keys:
            await state.set_search_backlog(item_id, 0)  # nothing left; resume normal cadence
            await state.set_drain_misses(item_id, 0)
            if decision["status"] == "initial" and await state.get_completed_keys(item_id):
                # Spend the fresh-request probe when the series has completion
                # history — a re-request of an already-complete series must not
                # stay 'initial' every sweep (this return skips the stamp below),
                # re-fetching from Sonarr each time and never settling back to
                # 'complete', which the force-available flow keys on. A series
                # with NO history is instead a just-added one whose Sonarr
                # episode metadata hasn't landed yet: leave the probe live so
                # the next sweep retries, rather than burning it on an empty
                # fetch and dropping a 2000s-era series into the 7-day tier.
                await state.set_last_searched_at(item_id, now_ts)
            log.info("poll %s: all wanted episodes already queued or downloaded — not searching", item_id)
            return False
    elif kind == "movie" and _movie_in_queue(bundles, title, item.get("year")):
        log.debug("poll %s: movie already in the AirDC++ queue — not searching", item_id)
        return False

    try:
        target_base_smb = _to_smb_dir(target_dir_fs, cfg.path_map)
    except ValueError as e:
        log.error("poll_item: path translation failed for %r: %s", target_dir_fs, e)
        return False

    query = loosen_hyphens_for_search(sanitize_for_dc_search(title))
    if query != title:
        log.debug("poll %s: sanitized query %r -> %r", item_id, title, query)
    log.info("poll %s [%s] q=%r target=%s", item_id, kind, query, target_base_smb)

    # Stamp the search time as early as we know we're committing to one — this
    # keeps the back-off honest even if the hub_search itself fails downstream.
    await state.set_last_searched_at(item_id, now_ts)
    queued = 0
    if kind == "tv":
        # Per-episode search, each in its OWN instance. Firing multiple searches
        # into one shared instance clobbers earlier ones (AirDC++ keeps only the
        # last query's results — and only its tth is queueable), which is why a
        # broad/batched search grabbed only the highest episode. AirDC++ also
        # throttles rapid searches, so we settle for results after each search and
        # pause before the next. Only still-needed (wanted, un-queued) episodes are
        # searched, capped per poll; any remainder is picked up on the next sweep.
        eks = sorted(needed_keys)
        cap = max(1, cfg.poller.tv_max_search_per_poll)
        # On a multi-sweep drain, rotate the window so successive polls cover NEW
        # episodes instead of re-searching the lowest `cap` every time. drain_misses
        # advances while stuck and resets on progress, so it doubles as the
        # rotation counter — no extra state needed.
        if len(eks) > cap:
            off = (int(item.get("drain_misses") or 0) * cap) % len(eks)
            eks = eks[off:] + eks[:off]
        deferred = eks[cap:]
        # Keep the item due every sweep until this backlog drains (see
        # compute_cadence 'draining'), instead of falling into the age back-off
        # with episodes still un-searched.
        await state.set_search_backlog(item_id, len(deferred))
        if deferred:
            log.info("poll %s: %d episode(s) this poll, %d deferred to next sweep: %s",
                     item_id, cap, len(deferred), ",".join(deferred))
        batch = eks[:cap]
        total_results = 0
        # Canonical title first, then its pre-subtitle-separator short form (if any),
        # then alt titles as fallback per episode (only spent when earlier variants
        # miss) — same rationale as the movie branch below: a scene release's wording
        # can diverge from TMDB's canonical title, including dropping a subtitle tail
        # entirely.
        # Configured extra titles go first: they exist because the canonical
        # title doesn't find this item's releases.
        ep_title_variants = _extra_search_titles(cfg, item) + [title]
        ep_short_title = title_before_subtitle_separator(title)
        if ep_short_title:
            ep_title_variants.append(ep_short_title)
        ep_title_variants += rank_alt_titles(title, list(item.get("alt_titles") or []))[
            : max(0, cfg.poller.alt_title_search_limit)
        ]
        found_keys: set[str] = set()
        for idx, ek in enumerate(batch):
            exclude = await state.get_failed_releases(item_id, ek)
            for vi, title_variant in enumerate(ep_title_variants):
                ep_query = query if title_variant == title else loosen_hyphens_for_search(sanitize_for_dc_search(title_variant))
                ep_iid, results = await ad.search_release_candidates(
                    f"{ep_query} {ek}", cfg.poller.tv_search_settle_seconds,
                )
                if ep_iid is None:
                    continue
                try:
                    total_results += len(results)
                    candidates_by_key = _select_candidates(
                        results, kind, title_variant, item, cfg, item_priority, {ek}, item_id,
                        exclude_releases=exclude,
                        require_year=(title_variant == ep_short_title),
                    )
                    if not candidates_by_key and exclude:
                        retry = await _retryable_failed_releases(
                            state, cfg, item_id, [ek], int(time.time()))
                        if retry:
                            candidates_by_key = _select_candidates(
                                results, kind, title_variant, item, cfg, item_priority, {ek}, item_id,
                                exclude_releases=exclude - retry,
                                require_year=(title_variant == ep_short_title),
                            )
                            if candidates_by_key:
                                log.info("poll %s: %s — only previously-stalled release(s) on the hub;"
                                         " retrying one (blocked over the cooldown ago)", item_id, ek)
                    if candidates_by_key:
                        found_keys.add(ek)
                        if title_variant != title:
                            log.info("poll %s: %s matched via alternate title %r",
                                     item_id, ek, title_variant)
                        queued += await _queue_candidates(
                            ad, state, cfg, ep_iid, kind, item_id,
                            candidates_by_key, in_queue_keys, target_base_smb, item_priority,
                            lang_priority,
                        )
                        break
                finally:
                    try:
                        await ad.delete_instance(ep_iid)
                    except Exception:
                        log.debug("delete_instance %s failed (ignored)", ep_iid)
                # No match yet — pace out the next attempt (next alt title, or
                # next episode) so AirDC++'s throttle doesn't drop it.
                if vi < len(ep_title_variants) - 1:
                    await asyncio.sleep(cfg.poller.tv_search_gap_seconds)
            if idx < len(batch) - 1:
                await asyncio.sleep(cfg.poller.tv_search_gap_seconds)
        # Season 0 specials released under their own name never match an
        # "<title> S00Exx" query: search "<title> <special title>" instead
        # ("Altered Carbon Resleeved"), under the canonical title and any
        # configured extra titles.
        special_titles = item.get("special_titles") or {}
        for ek in sorted(set(batch) - found_keys):
            if not cfg.match.grab_specials or season_of_episode_key(ek) != 0:
                continue
            exclude = await state.get_failed_releases(item_id, ek)
            for sp_series in _extra_search_titles(cfg, item) + [title]:
                sp_title = special_search_title(sp_series, special_titles.get(ek) or "", (title,))
                if not sp_title:
                    continue
                await asyncio.sleep(cfg.poller.tv_search_gap_seconds)
                sp_iid, results = await ad.search_release_candidates(
                    loosen_hyphens_for_search(sanitize_for_dc_search(sp_title)),
                    cfg.poller.tv_search_settle_seconds,
                )
                if sp_iid is None:
                    continue
                try:
                    total_results += len(results)
                    candidates_by_key = _select_candidates(
                        results, kind, sp_series, item, cfg, item_priority, {ek}, item_id,
                        exclude_releases=exclude,
                    )
                    if not candidates_by_key and exclude:
                        retry = await _retryable_failed_releases(
                            state, cfg, item_id, [ek], int(time.time()))
                        if retry:
                            candidates_by_key = _select_candidates(
                                results, kind, sp_series, item, cfg, item_priority, {ek}, item_id,
                                exclude_releases=exclude - retry,
                            )
                    if candidates_by_key:
                        found_keys.add(ek)
                        log.info("poll %s: special %s matched by its title (%r)", item_id, ek, sp_title)
                        queued += await _queue_candidates(
                            ad, state, cfg, sp_iid, kind, item_id,
                            candidates_by_key, in_queue_keys, target_base_smb, item_priority,
                            lang_priority,
                        )
                        break
                finally:
                    try:
                        await ad.delete_instance(sp_iid)
                    except Exception:
                        log.debug("delete_instance %s failed (ignored)", sp_iid)
        part_keys = set(batch) - found_keys
        if part_keys and _part_numbering_applies(cfg, item, needed_keys):
            # Miniseries named "Title.Part1..." / "Title.E01..." never match an
            # SxxExx query — one bare "<title>" search (then "<title> Part")
            # covers every remaining episode. Under the canonical title
            # and any configured extra titles (not the TMDB alts: that would
            # multiply searches on every poll of every miniseries).
            for fb_title in _extra_search_titles(cfg, item) + [title]:
                fb_query = query if fb_title == title else loosen_hyphens_for_search(sanitize_for_dc_search(fb_title))
                for fallback in _single_season_fallback_queries(fb_query):
                    if not part_keys:
                        break
                    await asyncio.sleep(cfg.poller.tv_search_gap_seconds)
                    part_iid, results = await ad.search_release_candidates(
                        fallback, cfg.poller.tv_search_settle_seconds,
                    )
                    if part_iid is None:
                        continue
                    try:
                        total_results += len(results)
                        exclude = set()
                        for k in part_keys:
                            exclude |= await state.get_failed_releases(item_id, k)
                        candidates_by_key = _select_candidates(
                            results, kind, fb_title, item, cfg, item_priority, part_keys, item_id,
                            exclude_releases=exclude,
                        )
                        if not candidates_by_key and exclude:
                            retry = await _retryable_failed_releases(
                                state, cfg, item_id, part_keys, int(time.time()))
                            if retry:
                                candidates_by_key = _select_candidates(
                                    results, kind, fb_title, item, cfg, item_priority, part_keys, item_id,
                                    exclude_releases=exclude - retry,
                                )
                                if candidates_by_key:
                                    log.info("poll %s: %s — only previously-stalled release(s) on the hub;"
                                             " retrying (blocked over the cooldown ago)",
                                             item_id, ",".join(sorted(candidates_by_key)))
                        if candidates_by_key:
                            log.info("poll %s: %s matched via season-less naming (%r)",
                                     item_id, ",".join(sorted(candidates_by_key)), fallback)
                            part_keys -= set(candidates_by_key)
                            queued += await _queue_candidates(
                                ad, state, cfg, part_iid, kind, item_id,
                                candidates_by_key, in_queue_keys, target_base_smb, item_priority,
                                lang_priority,
                            )
                    finally:
                        try:
                            await ad.delete_instance(part_iid)
                        except Exception:
                            log.debug("delete_instance %s failed (ignored)", part_iid)
        log.info("poll %s: searched %d episode(s), %d hub result(s), queued %d",
                 item_id, len(batch), total_results, queued)
        # Fruitless-drain backoff: a 'draining' item that keeps searching and
        # queuing nothing burns the (globally serialised) search slot every sweep
        # and blocks every other item. After cfg.poller.max_fruitless_drain_polls
        # such polls in a row, clear search_backlog so it drops into the normal
        # content-age back-off; any episode queued resets the count so a backfill
        # that IS making progress keeps its fast drain.
        if decision["status"] == "draining" and cfg.poller.max_fruitless_drain_polls > 0:
            if queued:
                await state.set_drain_misses(item_id, 0)
            else:
                misses = int(item.get("drain_misses") or 0) + 1
                if misses >= cfg.poller.max_fruitless_drain_polls:
                    await state.set_search_backlog(item_id, 0)
                    await state.set_drain_misses(item_id, 0)
                    log.info("poll %s: %d fruitless drain poll(s) — clearing backlog;"
                             " %d wanted episode(s) drop to normal back-off",
                             item_id, misses, len(needed_keys))
                else:
                    await state.set_drain_misses(item_id, misses)
    else:
        # Canonical title first, then its pre-subtitle-separator short form (if any) —
        # a scene release commonly drops a documentary/subtitle's descriptive tail
        # entirely (e.g. "Title – long descriptive subtitle" -> "Title.2026...", never
        # carrying the subtitle words at all), which an AND-matched full-title query
        # can never match — then up to alt_title_search_limit of TMDB's alternate
        # titles as further fallbacks, since scene releases sometimes follow a
        # regional/translated title's wording instead of the canonical one.
        title_variants = _extra_search_titles(cfg, item) + [title]
        short_title = title_before_subtitle_separator(title)
        if short_title:
            title_variants.append(short_title)
        title_variants += rank_alt_titles(title, list(item.get("alt_titles") or []))[
            : max(0, cfg.poller.alt_title_search_limit)
        ]
        matched_title = title
        winning_iid = None
        candidates_by_key: dict[str, list[dict[str, Any]]] = {}
        attempted = False
        # When a language rule applies, a variant whose candidates are all in a
        # less-preferred language is only a fallback: keep trying the remaining
        # variants for a preferred-language release (e.g. Swedish dubs of
        # "Philosopher's Stone" are scene-named after the US "Sorcerer's Stone").
        # Releases already tried and rejected for this movie (stall fallback, or
        # a manual blocklist entry) — same exclusion the TV branch applies per
        # episode, keyed on the lone "movie" key.
        movie_exclude = await state.get_failed_releases(item_id, "movie")
        for vi, title_variant in enumerate(title_variants):
            variant_query = query if title_variant == title else loosen_hyphens_for_search(sanitize_for_dc_search(title_variant))
            iid, results = await ad.search_release_candidates(variant_query, 8.0)
            if iid is None:
                continue
            attempted = True
            keep = False  # True once this instance is the winner (queued after the loop)
            try:
                log.info(
                    "poll %s: %d hub result(s) for %r%s",
                    item_id, len(results), variant_query,
                    "" if title_variant == title else " (alt title fallback)",
                )
                variant_candidates = _select_candidates(
                    results, kind, title_variant, item, cfg, item_priority, needed_keys, item_id,
                    exclude_releases=movie_exclude,
                    require_year=(title_variant == short_title),
                )
                if variant_candidates:
                    names = [g["release_name"] for gs in variant_candidates.values() for g in gs]
                    preferred = has_preferred_language(names, lang_priority)
                    if winning_iid is None or preferred:
                        if winning_iid is not None:
                            try:
                                await ad.delete_instance(winning_iid)
                            except Exception:
                                log.debug("delete_instance %s failed (ignored)", winning_iid)
                        matched_title, candidates_by_key, winning_iid = title_variant, variant_candidates, iid
                        keep = True
                    if preferred:
                        break
                    log.info("poll %s: no %s release under %r, trying remaining title variant(s)",
                             item_id, lang_priority[0], title_variant)
            finally:
                if not keep:
                    try:
                        await ad.delete_instance(iid)
                    except Exception:
                        log.debug("delete_instance %s failed (ignored)", iid)
            if vi < len(title_variants) - 1:
                await asyncio.sleep(cfg.poller.tv_search_gap_seconds)
        if not attempted:
            return False
        if matched_title != title:
            log.info("poll %s: matched via alternate title %r", item_id, matched_title)
        queued = 0
        if winning_iid is not None:
            try:
                queued = await _queue_candidates(
                    ad, state, cfg, winning_iid, kind, item_id,
                    candidates_by_key, in_queue_keys, target_base_smb, item_priority,
                    lang_priority,
                )
            finally:
                try:
                    await ad.delete_instance(winning_iid)
                except Exception:
                    log.debug("delete_instance %s failed (ignored)", winning_iid)

    if queued:
        log.info("poll %s: queued %d new key(s) total", item_id, queued)
        counters.items_queued += queued
        # If a queued release already exists on disk, AirDC++ instant-completes
        # it without leaving a bundle to catch — so nudge a targeted *arr rescan
        # so it imports them (hasFile=true) and they leave the wanted set,
        # instead of being re-queued every sweep.
        if kind == "tv":
            await trigger_arr_rescan(cfg, item_id)
        await state.set_search_misses(item_id, 0)
    else:
        # A real search round-trip that queued nothing — see
        # compute_cadence/miss_backoff_escalate_after: this keeps a
        # freshly-requested old title from dropping straight into the
        # harshest content-age back-off tier after just one empty search.
        await state.set_search_misses(item_id, int(item.get("search_misses") or 0) + 1)

    # We issued an AirDC++ search round-trip for this item; the poller uses this
    # to spend its inter-search jitter only on real searches.
    counters.searches_run += 1
    return True


# ── Entrypoint ───────────────────────────────────────────────────────────────


