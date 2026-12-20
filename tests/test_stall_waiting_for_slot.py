"""remove_stalled_tv_bundles must not treat a 0-byte bundle as dead while its
source is online and simply waiting for an upload slot.

Regression for The Secrets of Your Food (2026-12-19): S01E01-E03 were queued
from one sharer; E02/E03 sat at 0 bytes behind E01's transfer, were declared
"dead sources" at the 30-minute mark, blocklisted, and the retry then found
only those (excluded) releases on the hub — the episodes never downloaded.
"""
import asyncio

from dcbridge.config import Config, PathMap, PollerCfg
from dcbridge.poller import _retryable_failed_releases, remove_stalled_tv_bundles
from dcbridge.state import State

NOW = 1_800_000_000
TITLE = "The Secrets of Your Food"


class FakeState:
    def __init__(self):
        self.failed: list[tuple] = []

    async def get_failed_releases(self, item_id, key):
        return {r for i, k, r in self.failed if i == item_id and k == key}

    async def add_failed_release(self, item_id, key, release_name):
        self.failed.append((item_id, key, release_name))


class FakeAirDCPP:
    def __init__(self):
        self.removed: list[int] = []

    async def remove_bundle(self, bundle_id, remove_finished=False):
        self.removed.append(bundle_id)
        return True


def _cfg(**poller):
    return Config.model_construct(
        path_map=PathMap(linux_root="/mnt/x", windows_root="Z:"),
        poller=PollerCfg(**poller),
    )


def _item():
    return {"id": "sonarr:880", "title": TITLE, "monitored_keys": ["S01E01", "S01E02", "S01E03"]}


def _b(id_, ep, *, age_min, online, done=0.0, speed=0.0):
    return {
        "id": id_,
        "name": f"The.Secrets.of.Your.Food.S01E0{ep}.Some.Title.1080p.WEBRip.x264-CBFM",
        "status": {"completed": False, "id": "queued"},
        "downloaded_bytes": done,
        "speed": speed,
        "time_added": NOW - age_min * 60,
        "sources": {"online": online, "total": 1},
    }


def _run(bundles, cfg=None):
    ad, st = FakeAirDCPP(), FakeState()
    n = asyncio.run(remove_stalled_tv_bundles(ad, st, cfg or _cfg(), _item(), bundles, NOW))
    return n, ad, st


def test_waiting_behind_running_sibling_is_kept():
    bundles = [
        _b(1, 1, age_min=40, online=1, done=5e8, speed=9e5),
        _b(2, 2, age_min=40, online=1),
        _b(3, 3, age_min=40, online=1),
    ]
    n, ad, st = _run(bundles)
    assert n == 0 and ad.removed == [] and st.failed == []
    assert len(bundles) == 3


def test_waiting_behind_sibling_kept_even_past_waiting_grace():
    bundles = [_b(1, 1, age_min=60 * 10, online=1, done=1e9, speed=5e5),
               _b(2, 2, age_min=60 * 10, online=1)]
    n, ad, _ = _run(bundles)
    assert n == 0 and ad.removed == []


def test_online_without_active_sibling_gets_waiting_grace():
    n, ad, _ = _run([_b(2, 2, age_min=120, online=1)])
    assert n == 0 and ad.removed == []


def test_online_without_active_sibling_stalls_after_waiting_grace():
    n, ad, st = _run([_b(2, 2, age_min=7 * 60, online=1)])
    assert n == 1 and ad.removed == [2]
    assert st.failed and st.failed[0][1] == "S01E02"


def test_no_online_source_still_stalls_after_short_grace():
    bundles = [_b(1, 1, age_min=40, online=1, done=5e8, speed=9e5),
               _b(2, 2, age_min=40, online=0)]
    n, ad, _ = _run(bundles)
    assert n == 1 and ad.removed == [2]
    assert [b["id"] for b in bundles] == [1]


def test_missing_sources_field_behaves_like_offline():
    b = _b(2, 2, age_min=40, online=0)
    del b["sources"]
    n, ad, _ = _run([b])
    assert n == 1 and ad.removed == [2]


def test_within_short_grace_nothing_happens():
    n, ad, _ = _run([_b(2, 2, age_min=10, online=0)])
    assert n == 0 and ad.removed == []


# --- last-resort retry of a blocklisted release -----------------------------

def test_refailing_a_release_refreshes_failed_at(tmp_path, monkeypatch):
    st = State(str(tmp_path / "s.db"))
    monkeypatch.setattr("dcbridge.state.time.time", lambda: 1000)
    asyncio.run(st.add_failed_release("sonarr:880", "S01E02", "Rel-A"))
    monkeypatch.setattr("dcbridge.state.time.time", lambda: 5000)
    asyncio.run(st.add_failed_release("sonarr:880", "S01E02", "Rel-A"))
    assert asyncio.run(st.get_failed_release_times("sonarr:880", "S01E02")) == {"Rel-A": 5000}
    assert asyncio.run(st.get_failed_releases("sonarr:880", "S01E02")) == {"Rel-A"}


def test_retryable_only_after_cooldown(tmp_path, monkeypatch):
    st = State(str(tmp_path / "s.db"))
    monkeypatch.setattr("dcbridge.state.time.time", lambda: NOW - 7 * 3600)
    asyncio.run(st.add_failed_release("sonarr:880", "S01E02", "Old"))
    monkeypatch.setattr("dcbridge.state.time.time", lambda: NOW - 3600)
    asyncio.run(st.add_failed_release("sonarr:880", "S01E02", "Recent"))
    got = asyncio.run(_retryable_failed_releases(st, _cfg(), "sonarr:880", ["S01E02"], NOW))
    assert got == {"Old"}


def test_retry_disabled_with_zero_cooldown(tmp_path):
    st = State(str(tmp_path / "s.db"))
    asyncio.run(st.add_failed_release("sonarr:880", "S01E02", "Old"))
    cfg = _cfg(stall_waiting_grace_hours=0)
    assert asyncio.run(_retryable_failed_releases(st, cfg, "sonarr:880", ["S01E02"], NOW + 10**6)) == set()
