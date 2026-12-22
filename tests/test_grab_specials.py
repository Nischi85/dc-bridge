"""match.grab_specials: Season 0 specials. Sonarr's S00E01 for Altered Carbon is
the anime film "Altered Carbon: Resleeved" (aired 2020-03-19), which the scene
releases under its own name — "Altered.Carbon.Resleeved.2020.1080p.WEB..." —
with no S00E01 marker, so it can only be matched by its episode title."""
import asyncio

from dcbridge import poller
from dcbridge.helpers import special_keys_from_name, special_search_title, special_title_tokens
from dcbridge.util import _series_keys_in_queue

from tests.test_language_title_fallback import QueryAd
from tests.test_release_candidates import _cfg, _dir_result

SPECIALS = {"S00E01": "Altered Carbon: Resleeved"}
YEARS = {"S01E01": 2018, "S02E01": 2020, "S02E08": 2020, "S00E01": 2020}

RESLEEVED = "Altered.Carbon.Resleeved.2020.1080p.NF.WEB-DL.DDP5.1.x264-NTb"
RESLEEVED_SWE = "Altered.Carbon.Resleeved.SWEDiSH.720p.WEB.h264-X"
EPISODE = "Altered.Carbon.S02E08.1080p.WEB.h264-METCON"


def _item(specials=SPECIALS):
    return {"id": "sonarr:77", "kind": "tv", "title": "Altered Carbon", "year": 2018,
            "target_dir_fs": "/mnt/zzd/share/fin/TV.Series/Altered.Carbon", "quality_priority": [],
            "alt_titles": [], "episode_air_years": YEARS, "special_titles": specials}


def _specials_cfg(on=True):
    cfg = _cfg()
    cfg.match.grab_specials = on
    return cfg


def _results(*names):
    return [_dir_result(n, f"/TV/{n}/", 4000, f"d{i}") for i, n in enumerate(names)]


# ── helpers ──────────────────────────────────────────────────────────────


def test_special_title_tokens_strip_the_series_title():
    assert special_title_tokens(["Altered Carbon"], "Altered Carbon: Resleeved") == ["resleeved"]
    assert special_title_tokens(["Altered Carbon"], "Resleeved") == ["resleeved"]


def test_special_title_tokens_refuse_generic_titles():
    for t in ("TBA", "Special", "Behind the Scenes", "Episode 1", "", "Altered Carbon"):
        assert special_title_tokens(["Altered Carbon"], t) == [], t


def test_special_search_title():
    assert special_search_title("Altered Carbon", "Altered Carbon: Resleeved") == "Altered Carbon resleeved"
    assert special_search_title("Altered Carbon", "TBA") is None
    # Under a configured extra title the canonical series name is still dropped.
    assert special_search_title("Kolfiber", "Altered Carbon: Resleeved", ("Altered Carbon",)) \
        == "Kolfiber resleeved"


def test_special_keys_from_name_matches_a_title_named_special():
    match = lambda n: special_keys_from_name(n, "Altered Carbon", SPECIALS)
    assert match(RESLEEVED) == ["S00E01"]
    assert match(RESLEEVED_SWE) == ["S00E01"]          # language tag opens the tag block
    assert match("Altered.Carbon.Resleeved.1080p.WEB.h264-X") == ["S00E01"]


def test_special_keys_from_name_rejects_lookalikes():
    match = lambda n: special_keys_from_name(n, "Altered Carbon", SPECIALS)
    assert match(EPISODE) == []                                         # a real episode marker
    assert match("Altered.Carbon.S00E01.1080p.WEB-X") == []            # marker: normal path
    assert match("Altered.Carbon.Resleeved.Behind.The.Scenes.1080p.WEB-X") == []  # title continues
    assert match("Altered.Carbon.Something.Else.2020.1080p.WEB-X") == []
    assert match("Carbon.Resleeved.2020.1080p.WEB-X") == []            # series title missing
    assert match("Altered.Carbon.Resleeved") == []                      # no tag block at all


def test_special_keys_from_name_refuses_to_guess_between_two_equal_specials():
    two = {"S00E01": "Altered Carbon: Resleeved", "S00E02": "Resleeved"}
    assert special_keys_from_name(RESLEEVED, "Altered Carbon", two) == []


def test_special_keys_from_name_ignores_non_special_keys():
    assert special_keys_from_name(RESLEEVED, "Altered Carbon", {"S02E09": "Resleeved"}) == []


# ── candidate selection ──────────────────────────────────────────────────


def test_select_candidates_maps_the_title_named_special_to_s00e01():
    item = _item()
    out = poller._select_candidates(_results(RESLEEVED, EPISODE), "tv", item["title"], item,
                                    _specials_cfg(), [], {"S00E01", "S02E08"}, item["id"])
    assert {k: [g["release_name"] for g in v] for k, v in out.items()} == {
        "S00E01": [RESLEEVED], "S02E08": [EPISODE],
    }


def test_select_candidates_ignores_specials_with_grab_specials_off():
    item = _item()
    out = poller._select_candidates(_results(RESLEEVED, "Altered.Carbon.S00E01.1080p.WEB-X"),
                                    "tv", item["title"], item, _specials_cfg(False), [],
                                    {"S00E01"}, item["id"])
    assert out == {}


def test_select_candidates_applies_the_year_guard_to_a_special():
    item = _item()
    wrong_year = "Altered.Carbon.Resleeved.2016.1080p.WEB-X"
    assert poller._select_candidates(_results(wrong_year), "tv", item["title"], item,
                                     _specials_cfg(), [], {"S00E01"}, item["id"]) == {}


def test_select_candidates_only_queues_a_special_that_is_needed():
    item = _item()
    assert poller._select_candidates(_results(RESLEEVED), "tv", item["title"], item,
                                     _specials_cfg(), [], {"S02E08"}, item["id"]) == {}


# ── queue / bundle bookkeeping ───────────────────────────────────────────


def test_bundle_episode_keys_read_a_title_named_special():
    # Without this a finished special bundle was never marked done, and the
    # poller re-queued it every sweep.
    assert poller._bundle_episode_keys(_specials_cfg(), _item(), RESLEEVED) == ["S00E01"]
    assert poller._bundle_episode_keys(_specials_cfg(False), _item(), RESLEEVED) == []


def test_series_keys_in_queue_counts_a_queued_special():
    cfg, item = _specials_cfg(), _item()
    keys = _series_keys_in_queue(
        [{"name": RESLEEVED}, {"name": EPISODE}], "Altered Carbon",
        special_key_fn=lambda n: poller._special_keys(cfg, item, n),
    )
    assert keys == {"S00E01", "S02E08"}
    assert _series_keys_in_queue([{"name": RESLEEVED}], "Altered Carbon") == set()


def test_requested_season_scope_keeps_specials_only_with_grab_specials():
    item = dict(_item(), requested_seasons=[2])
    keys = {"S00E01", "S01E01", "S02E08"}
    assert poller._scope_to_requested_seasons(keys, item, _specials_cfg()) == {"S00E01", "S02E08"}
    assert poller._scope_to_requested_seasons(keys, item, _specials_cfg(False)) == {"S02E08"}
    assert poller._scope_to_requested_seasons(keys, item) == {"S02E08"}


# ── manual "check other releases" listing ────────────────────────────────


def test_listing_falls_back_to_a_search_by_the_special_title():
    ad = QueryAd({"Altered Carbon resleeved": _results(RESLEEVED)})
    out = asyncio.run(poller.list_release_candidates(_specials_cfg(), ad, _item(), "S00E01", wait=0))
    assert [c["release_name"] for c in out] == [RESLEEVED]
    assert any(q.endswith("S00E01") for q in ad.hub_searches)
    assert any("resleeved" in q.lower() for q in ad.hub_searches)


def test_listing_does_not_search_by_special_title_with_grab_specials_off():
    ad = QueryAd({"Altered Carbon resleeved": _results(RESLEEVED)})
    out = asyncio.run(poller.list_release_candidates(_specials_cfg(False), ad, _item(), "S00E01", wait=0))
    assert out == []
    assert not any("resleeved" in q.lower() for q in ad.hub_searches)
