"""Season 0 specials: linking a special to its season, recognising releases
that name a special by title, and monitoring season-linked specials in Sonarr.

Real case: Altered Carbon. TVDB/Sonarr carry S00E01 "The History of
Immortality" (2018-01-31) and S00E02 "Altered Carbon: Resleeved" (2020-03-19)
with no airsBefore/After fields; the scene release of the latter is
'Altered.Carbon.Resleeved.2020.720p.WEB.X264-AMRAP' (no S00Exx marker).
"""
import asyncio
import json

import httpx

from dcbridge import arr, poller
from dcbridge.config import ArrCfg, Config, MatchCfg, PathMap
from dcbridge.helpers import (
    special_distinct_tokens,
    special_release_matches,
    special_search_words,
    special_season_for,
)
from dcbridge.state import State
from tests.test_release_candidates import _cfg, _dir_result

AC = "Altered Carbon"
STARTS = {1: "2018-02-02", 2: "2020-02-27"}


# --- helpers ------------------------------------------------------------------

def test_distinct_tokens_drop_series_title_and_filler():
    assert special_distinct_tokens(AC, "Altered Carbon: Resleeved") == ["resleeved"]
    assert special_distinct_tokens(AC, "The History of Immortality") == ["history", "immortality"]
    assert special_distinct_tokens(AC, "Altered Carbon Special") == []
    assert special_search_words(AC, "Altered Carbon: Resleeved") == "resleeved"


def test_release_matches_title_named_special():
    ok = lambda n, t="Altered Carbon: Resleeved": special_release_matches(n, AC, t)
    assert ok("Altered.Carbon.Resleeved.2020.720p.WEB.X264-AMRAP")
    assert ok("Altered.Carbon.Resleeved.2020.1080p.NF.WEB-DL.DDP5.1.x264-NTG")
    assert not ok("Altered.Carbon.S02E01.NORDiC.720p.WEBRip.DDP5.1.x264-DBRETAiL")
    assert not ok("Altered.Carbon.S02.1080p.WEB.x264-GROUP")          # season pack
    assert not ok("Altered.Carbon.2018.720p.WEB.x264-X")              # lacks "resleeved"
    assert not ok("Resleeved.Altered.Carbon.2020.720p.WEB-X")         # title not leading
    assert not ok("Altered.Carbon.Resleeved.2020.720p", "Altered Carbon Special")  # nothing distinctive
    assert special_release_matches(
        "Altered.Carbon.The.History.of.Immortality.720p.WEB.x264-X", AC, "The History of Immortality")


def test_special_season_by_air_date():
    assert special_season_for({"airDate": "2018-01-31"}, STARTS) == 1   # 2 days before S1
    assert special_season_for({"airDate": "2020-03-19"}, STARTS) == 2   # 3 weeks into S2
    assert special_season_for({"airDate": "2019-06-01"}, STARTS) == 1   # between seasons
    assert special_season_for({"airDate": "2017-01-01"}, STARTS) is None  # long before S1
    assert special_season_for({}, STARTS) is None
    assert special_season_for({"airDate": "2020-03-19"}, {}) is None


def test_special_season_prefers_sonarr_placement():
    assert special_season_for({"airsAfterSeasonNumber": 1, "airDate": "2020-03-19"}, STARTS) == 1
    assert special_season_for({"airsBeforeSeasonNumber": 2}, STARTS) == 1
    assert special_season_for({"airsBeforeSeasonNumber": 2, "airsBeforeEpisodeNumber": 3}, STARTS) == 2
    assert special_season_for({"airsBeforeSeasonNumber": 1}, STARTS) == 1


# --- poller -------------------------------------------------------------------

def _item(**extra):
    return {"id": "sonarr:824", "kind": "tv", "title": AC, "year": 2018,
            "target_dir_fs": "/mnt/zzd/share/fin/TV.Series/Altered.Carbon", "quality_priority": [],
            "alt_titles": [], "episode_air_years": {"S00E02": 2020, "S02E01": 2020},
            "special_titles": {"S00E02": "Altered Carbon: Resleeved"}, **extra}


def test_select_candidates_maps_title_named_special():
    names = [
        "Altered.Carbon.Resleeved.2020.720p.WEB.X264-AMRAP",
        "Altered.Carbon.S02E01.NORDiC.720p.WEBRip.DDP5.1.x264-DBRETAiL",
        "Altered.Carbon.2018.720p.WEB.x264-X",
    ]
    results = [_dir_result(n, f"/TV/{n}/", 3000, f"d{i}") for i, n in enumerate(names)]
    item = _item()
    out = poller._select_candidates(results, "tv", AC, item, _cfg(), [], {"S00E02"}, item["id"])
    assert {k: [g["release_name"] for g in v] for k, v in out.items()} == {
        "S00E02": ["Altered.Carbon.Resleeved.2020.720p.WEB.X264-AMRAP"],
    }


def test_special_not_matched_when_not_needed():
    results = [_dir_result("Altered.Carbon.Resleeved.2020.720p.WEB.X264-AMRAP", "/TV/x/", 3000, "d0")]
    item = _item()
    assert poller._select_candidates(results, "tv", AC, item, _cfg(), [], {"S02E01"}, item["id"]) == {}


def test_scope_to_requested_seasons_keeps_specials():
    keys = {"S00E02", "S01E01", "S02E01"}
    assert poller._scope_to_requested_seasons(keys, {"requested_seasons": [2]}) == {"S00E02", "S02E01"}


def test_bundle_keys_recognise_title_named_special():
    item = _item(monitored_keys=["S00E02"])
    assert poller._bundle_episode_keys(_cfg(), item, "Altered.Carbon.Resleeved.2020.720p.WEB.X264-AMRAP") == ["S00E02"]
    assert poller._bundle_episode_keys(_cfg(), item, "Altered.Carbon.S02E03.720p.WEB-X") == ["S02E03"]


# --- state --------------------------------------------------------------------

def test_state_special_titles_and_linked_specials(tmp_path):
    st = State(str(tmp_path / "s.db"))
    asyncio.run(st.add_item(id_="sonarr:824", kind="tv", title=AC, target_dir_fs="/x",
                            monitored_keys=None))
    asyncio.run(st.set_special_titles("sonarr:824", {"S00E02": "Resleeved"}))
    assert asyncio.run(st.get_item("sonarr:824"))["special_titles"] == {"S00E02": "Resleeved"}
    assert asyncio.run(st.get_linked_specials("sonarr:824")) == set()
    asyncio.run(st.add_linked_specials("sonarr:824", ["S00E02"]))
    asyncio.run(st.add_linked_specials("sonarr:824", ["S00E02"]))
    assert asyncio.run(st.get_linked_specials("sonarr:824")) == {"S00E02"}


# --- link_season_specials (Sonarr API) ----------------------------------------

EPISODES = [
    {"id": 1, "seasonNumber": 1, "episodeNumber": 1, "airDate": "2018-02-02", "hasFile": True, "monitored": True},
    {"id": 2, "seasonNumber": 2, "episodeNumber": 1, "airDate": "2020-02-27", "hasFile": True, "monitored": True},
    {"id": 10, "seasonNumber": 0, "episodeNumber": 1, "airDate": "2018-01-31", "hasFile": False, "monitored": False,
     "title": "The History of Immortality"},
    {"id": 11, "seasonNumber": 0, "episodeNumber": 2, "airDate": "2020-03-19", "hasFile": False, "monitored": False,
     "title": "Altered Carbon: Resleeved"},
]


def _link(tmp_path, seasons, episodes=EPISODES, pre_linked=()):
    monitored: list = []

    def handler(req: httpx.Request) -> httpx.Response:
        if req.method == "GET" and req.url.path == "/api/v3/episode":
            return httpx.Response(200, json=episodes)
        if req.method == "PUT" and req.url.path == "/api/v3/episode/monitor":
            monitored.append(json.loads(req.content))
            return httpx.Response(202, json=[])
        return httpx.Response(404)

    cfg = Config.model_construct(
        path_map=PathMap(linux_root="/x", windows_root="Z:"),
        sonarr=ArrCfg(url="http://sonarr:8989", api_key="k"),
        match=MatchCfg(),
    )
    st = State(str(tmp_path / "s.db"))
    if pre_linked:
        asyncio.run(st.add_linked_specials("sonarr:824", list(pre_linked)))

    async def run():
        async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as http:
            return await arr.link_season_specials(cfg, st, http, "sonarr:824", set(seasons))

    return asyncio.run(run()), monitored, st


def test_link_monitors_only_the_requested_seasons_special(tmp_path):
    keys, monitored, st = _link(tmp_path, {2})
    assert keys == ["S00E02"]
    assert monitored == [{"episodeIds": [11], "monitored": True}]
    assert asyncio.run(st.get_linked_specials("sonarr:824")) == {"S00E02"}


def test_link_skips_already_linked_and_season_zero(tmp_path):
    keys, monitored, _ = _link(tmp_path, {2}, pre_linked=["S00E02"])
    assert keys == [] and monitored == []
    keys, monitored, _ = _link(tmp_path, {0})
    assert keys == [] and monitored == []


def test_link_skips_specials_on_disk_or_monitored(tmp_path):
    eps = [dict(e) for e in EPISODES]
    eps[3]["hasFile"] = True
    eps[2]["monitored"] = True
    keys, monitored, _ = _link(tmp_path, {1, 2}, episodes=eps)
    assert keys == [] and monitored == []


def test_since_epoch():
    assert arr._since_epoch("2026-12-22") == 1797897600
    assert arr._since_epoch("") == 0
    assert arr._since_epoch("garbage") == 0


# --- season-linked specials outlive the request --------------------------------

def test_scope_only_keys_restricts_to_linked_specials():
    item = {"requested_seasons": [2], "only_keys": ["S00E02"]}
    assert poller._scope_to_requested_seasons({"S00E01", "S00E02", "S02E01"}, item) == {"S00E02"}


def test_pending_linked_specials(tmp_path):
    st = State(str(tmp_path / "s.db"))
    asyncio.run(st.add_linked_specials("sonarr:824", ["S00E02", "S00E05"]))
    item = {"id": "sonarr:824", "monitored_keys": ["S00E02", "S02E01"]}
    assert asyncio.run(poller._pending_linked_specials(st, item)) == {"S00E02"}
    assert asyncio.run(poller._pending_linked_specials(st, {"id": "sonarr:824", "monitored_keys": []})) == set()


def test_special_keys_in_queue():
    bundles = [{"name": "Altered.Carbon.Resleeved.2020.720p.WEB.X264-AMRAP"},
               {"name": "Altered.Carbon.S02E01.720p.WEB-X"},
               {"name": "Other.Show.Resleeved.2020.720p.WEB-X"}]
    assert poller._special_keys_in_queue(bundles, _item()) == {"S00E02"}
    assert poller._special_keys_in_queue(bundles, _item(special_titles={})) == set()
