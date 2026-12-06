"""Tests for remove_finished_tv_bundles's on-disk completeness cross-check.

Regression test for the Outer Banks S05E04 incident: AirDC++ reported a TV
bundle "completed" (status.completed=True) while the base .rar volume never
actually arrived — only .r00/.r01/... parts were present. The old code
trusted the flag blindly and called mark_completed, permanently blocking
re-search since Sonarr's own hasFile stayed false and nothing else caught
the gap. These tests run the async function directly via asyncio.run (no
pytest-asyncio dependency needed for one small test module).
"""
import asyncio

from dcbridge.config import ArrCfg, Config, PathMap
from dcbridge.poller import remove_finished_tv_bundles


class FakeState:
    def __init__(self):
        self.completed: list[tuple] = []
        self.failed: list[tuple] = []

    async def mark_completed(self, item_id, key, size, name):
        self.completed.append((item_id, key, size, name))

    async def add_failed_release(self, item_id, key, release_name):
        self.failed.append((item_id, key, release_name))


class FakeAirDCPP:
    def __init__(self, dir_items):
        self._dir_items = dir_items
        self.removed_bundle_ids: list[int] = []

    async def list_dir(self, smb_path):
        return self._dir_items

    async def remove_bundle(self, bundle_id, remove_finished=False):
        self.removed_bundle_ids.append(bundle_id)
        return True


def _cfg():
    # sonarr.api_key left blank so trigger_arr_rescan's `if not (key and ...)`
    # guard no-ops it — this test is about the completeness check, not *arr.
    return Config.model_construct(
        path_map=PathMap(linux_root="/mnt/user/media/verified", windows_root="Z:"),
        sonarr=ArrCfg(url="http://sonarr:8989"),
    )


def _item():
    return {"id": "sonarr:663", "title": "Outer Banks", "target_dir_fs": "/mnt/user/media/verified/Outer Banks"}


def _bundle(name="Outer.Banks.S05E04.1080p.WEB.H264-CAKES"):
    return {"id": 42, "name": name, "status": {"completed": True}}


def test_completed_bundle_missing_rar_is_not_marked_done_but_recorded_failed():
    # Only .r00/.r01 parts present, no .rar and no video file — this is the
    # exact Outer Banks S05E04 shape.
    dir_items = [
        {"name": "Outer.Banks.S05E04.1080p.WEB.H264-CAKES.r00", "type": {"id": "file"}},
        {"name": "Outer.Banks.S05E04.1080p.WEB.H264-CAKES.r01", "type": {"id": "file"}},
    ]
    ad = FakeAirDCPP(dir_items)
    state = FakeState()
    suspect_count = asyncio.run(
        remove_finished_tv_bundles(ad, state, _cfg(), _item(), [_bundle()])
    )
    assert suspect_count == 1
    assert state.completed == []
    assert state.failed == [("sonarr:663", "S05E04", "Outer.Banks.S05E04.1080p.WEB.H264-CAKES")]
    assert ad.removed_bundle_ids == [42]


def test_completed_bundle_with_rar_present_is_marked_done_normally():
    dir_items = [
        {"name": "Outer.Banks.S05E04.1080p.WEB.H264-CAKES.r00", "type": {"id": "file"}},
        {"name": "Outer.Banks.S05E04.1080p.WEB.H264-CAKES.rar", "type": {"id": "file"}},
    ]
    ad = FakeAirDCPP(dir_items)
    state = FakeState()
    suspect_count = asyncio.run(
        remove_finished_tv_bundles(ad, state, _cfg(), _item(), [_bundle()])
    )
    assert suspect_count == 0
    assert state.failed == []
    assert len(state.completed) == 1
    assert state.completed[0][:2] == ("sonarr:663", "S05E04")


def test_unverifiable_dir_listing_falls_back_to_trusting_the_completed_flag():
    # list_dir returning None means "couldn't check" (transient webapi issue),
    # not "confirmed missing" — must not block completion on uncertainty.
    ad = FakeAirDCPP(None)
    state = FakeState()
    suspect_count = asyncio.run(
        remove_finished_tv_bundles(ad, state, _cfg(), _item(), [_bundle()])
    )
    assert suspect_count == 0
    assert state.failed == []
    assert len(state.completed) == 1


def test_sfv_manifest_takes_precedence_and_catches_a_last_volume_only_grab(tmp_path):
    # A stricter case than the pure last-file heuristic can catch: the
    # release folder genuinely only has 2 of the manifest's volumes, but one
    # of them IS the last (.rar) — _release_complete alone would call this
    # done. The SFV cross-check must not, since it reads the real backing
    # storage directly rather than trusting AirDC++'s dir listing at all.
    name = "Outer.Banks.S05E04.1080p.WEB.H264-CAKES"
    release_dir = tmp_path / "Season.5" / name
    release_dir.mkdir(parents=True)
    all_volumes = [f"{name.lower()}.r{i:02d}" for i in range(10)] + [f"{name.lower()}.rar"]
    sfv = release_dir / f"{name.lower()}.sfv"
    sfv.write_text("".join(f"{v} DEADBEEF\n" for v in all_volumes), encoding="utf-8")
    (release_dir / f"{name.lower()}.r00").write_bytes(b"x")
    (release_dir / f"{name.lower()}.rar").write_bytes(b"x")  # last volume present...

    item = {"id": "sonarr:663", "title": "Outer Banks", "target_dir_fs": str(tmp_path)}
    # AirDC++'s own view would wrongly call it done (only checks for .rar) —
    # confirms the SFV check is what's actually catching this, not the fallback.
    ad = FakeAirDCPP([{"name": f"{name.lower()}.rar", "type": {"id": "file"}}])
    state = FakeState()
    suspect_count = asyncio.run(
        remove_finished_tv_bundles(ad, state, _cfg(), item, [_bundle(name)])
    )
    assert suspect_count == 1
    assert state.completed == []


def test_sfv_manifest_verifies_a_genuinely_complete_release(tmp_path):
    name = "Outer.Banks.S05E04.1080p.WEB.H264-CAKES"
    release_dir = tmp_path / "Season.5" / name
    release_dir.mkdir(parents=True)
    all_volumes = [f"{name.lower()}.r{i:02d}" for i in range(3)] + [f"{name.lower()}.rar"]
    sfv = release_dir / f"{name.lower()}.sfv"
    sfv.write_text("".join(f"{v} DEADBEEF\n" for v in all_volumes), encoding="utf-8")
    for v in all_volumes:
        (release_dir / v).write_bytes(b"x")

    item = {"id": "sonarr:663", "title": "Outer Banks", "target_dir_fs": str(tmp_path)}
    ad = FakeAirDCPP(None)  # never consulted — the SFV check wins outright
    state = FakeState()
    suspect_count = asyncio.run(
        remove_finished_tv_bundles(ad, state, _cfg(), item, [_bundle(name)])
    )
    assert suspect_count == 0
    assert len(state.completed) == 1


# ── season-less naming (Girls und Panzer, 2026-10-25) ─────────────────────
# A single-season series grabbed as "Title.E01..." has no SxxExx marker.
# The finished bundle was never marked done, so the series re-queued the
# same releases every sweep ("File exists on the disk already").

from dcbridge.config import MatchCfg  # noqa: E402
from dcbridge.util import _series_keys_in_queue  # noqa: E402

PANZER = "Girls.und.Panzer.E01.1080p.BluRay.x264-WaLMaRT"


def _panzer_item(keys=("S01E01", "S01E02", "S00E01")):
    return {"id": "sonarr:851", "title": "Girls und Panzer",
            "target_dir_fs": "/mnt/user/media/verified/Girls und Panzer",
            "monitored_keys": [k for k in keys if not k.startswith("S00")],
            "episode_air_years": {k: 2012 for k in keys}}


def _cfg_match():
    cfg = _cfg()
    cfg.match = MatchCfg()
    return cfg


def test_finished_seasonless_bundle_of_a_single_season_series_is_marked_done():
    ad = FakeAirDCPP([{"name": "wmt-panzer_01_1080.rar", "type": {"id": "file"}}])
    state = FakeState()
    asyncio.run(remove_finished_tv_bundles(ad, state, _cfg_match(), _panzer_item(), [_bundle(PANZER)]))
    assert [c[1] for c in state.completed] == ["S01E01"]
    assert ad.removed_bundle_ids == [42]


def test_seasonless_bundle_of_a_multi_season_series_is_left_alone():
    ad = FakeAirDCPP([{"name": "wmt-panzer_01_1080.rar", "type": {"id": "file"}}])
    state = FakeState()
    item = _panzer_item(keys=("S01E01", "S02E01"))
    asyncio.run(remove_finished_tv_bundles(ad, state, _cfg_match(), item, [_bundle(PANZER)]))
    assert state.completed == [] and ad.removed_bundle_ids == []


def test_queued_seasonless_bundle_counts_as_in_queue_only_when_asked():
    bundles = [{"name": PANZER}]
    assert _series_keys_in_queue(bundles, "Girls und Panzer") == set()
    assert _series_keys_in_queue(bundles, "Girls und Panzer", seasonless=True) == {"S01E01"}
