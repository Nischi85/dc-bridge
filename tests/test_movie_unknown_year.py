"""Announced movies with no year (Radarr year 0, no dates) must not grab anything.

Real incident 2026-12-06: a Jellyseerr request for "Road House 2" (2027, only
announced) reached dc-bridge with year 0, which disabled the movie year guard,
and 'Road.House.2024.MULTI.1080p.WEB.H264-HiggsBoson' was queued."""
from dcbridge import poller
from dcbridge.arr import _movie_year

from tests.test_release_candidates import _cfg, _dir_result

ROAD_HOUSE = [
    "Road.House.2024.MULTI.1080p.WEB.H264-HiggsBoson",
    "Road.House.1989.1080p.BluRay.x264-Japhson",
    "Road.House.2.2006.1080p.BluRay.x264-OFT",
]


def _item(year):
    return {"id": "radarr:4430", "kind": "movie", "title": "Road House 2", "year": year,
            "target_dir_fs": "/mnt/zzd/share/fin/Movies", "quality_priority": [], "alt_titles": []}


def _select(year):
    results = [_dir_result(n, f"/Movies/{n}/", 9000, f"d{i}") for i, n in enumerate(ROAD_HOUSE)]
    item = _item(year)
    out = poller._select_candidates(results, "movie", item["title"], item, _cfg(), [],
                                    {"movie"}, item["id"])
    return [c["release_name"] for cands in out.values() for c in cands]


def test_movie_year_from_radarr_year():
    assert _movie_year({"year": 2024}) == 2024


def test_movie_year_zero_falls_back_to_release_dates():
    assert _movie_year({"year": 0, "inCinemas": "2027-06-05T00:00:00Z"}) == 2027
    assert _movie_year({"year": 0, "digitalRelease": "2027-08-01T00:00:00Z"}) == 2027


def test_movie_year_unknown_is_none():
    assert _movie_year({"year": 0}) is None
    assert _movie_year({"year": 0, "inCinemas": "9999-12-31T00:00:00Z"}) is None


def test_no_year_grabs_nothing():
    assert _select(None) == []
    assert _select(0) == []


def test_known_year_still_rejects_other_road_house_films():
    names = _select(2027)
    assert "Road.House.2024.MULTI.1080p.WEB.H264-HiggsBoson" not in names
    assert "Road.House.1989.1080p.BluRay.x264-Japhson" not in names
