"""
Tests for the date hand-off on a move: get_dates_for_instance / carry_dates
in core/database.py and the /api/dates/query and /api/dates/carry handlers
in api/routes.py. The rule: the date something was first added holds,
whichever instance it lives on and however often it moves.
"""
import asyncio
from datetime import datetime

import pytest
from fastapi import HTTPException

from api import routes
from api.models import DateCarryRequest, DateQueryRequest


def _ep_date(db, imdb_id, instance, season, episode):
    with db.get_connection() as conn:
        cursor = conn.cursor()
        cursor.execute("""
            SELECT dateadded, source FROM episodes WHERE imdb_id = %s AND instance = %s AND season = %s AND episode = %s
        """, (imdb_id, instance, season, episode))
        return cursor.fetchone()


def test_query_finds_rows_under_either_imdb_id_and_keeps_the_oldest(db):
    # The folder said tt33040971, the arr says tt33022310: the old rows are
    # under the folder's id.
    db.upsert_series("tt33040971", path="/tv/Show [imdb-tt33040971]", instance="sonarr")
    db.upsert_episode_date("tt33040971", 1, 1, aired=None, dateadded="2025-09-04T10:27:00",
                           source="sonarr", instance="sonarr")
    db.upsert_series("tt33022310", path="/tv/Show", instance="sonarr")
    db.upsert_episode_date("tt33022310", 1, 1, aired=None, dateadded="2026-12-17T21:11:18",
                           source="sonarr", instance="sonarr")
    db.upsert_episode_date("tt33022310", 1, 2, aired=None, dateadded="2025-09-11T10:31:00",
                           source="sonarr", instance="sonarr")

    got = asyncio.run(routes.query_dates(DateQueryRequest(
        media_type="series", instance="sonarr", imdb_ids=["tt33022310", "tt33040971"]), {"db": db}))

    assert got == {"episodes": [
        {"season": 1, "episode": 1, "dateadded": "2025-09-04T10:27:00"},
        {"season": 1, "episode": 2, "dateadded": "2025-09-11T10:31:00"},
    ]}


def test_query_for_a_movie_nobody_tracks_returns_no_date(db):
    got = asyncio.run(routes.query_dates(DateQueryRequest(
        media_type="movie", instance="radarr", imdb_ids=["tt0000001"]), {"db": db}))
    assert got == {"dateadded": None}


def test_carry_older_date_replaces_a_fresh_one_and_creates_missing_rows(db):
    db.upsert_series("tt33022310", path="/strm/Show", instance="sonarr_strm")
    db.upsert_episode_date("tt33022310", 1, 1, aired=None, dateadded="2026-12-17T21:11:18",
                           source="sonarr", instance="sonarr_strm")

    got = asyncio.run(routes.carry_dates(DateCarryRequest(
        media_type="series", imdb_id="tt33022310", instance="sonarr_strm",
        episodes=[{"season": 1, "episode": 1, "dateadded": "2025-09-04T10:27:00Z"},
                  {"season": 1, "episode": 2, "dateadded": "2025-09-11T10:31:00Z"}]), {"db": db}))

    assert got == {"updated": 1, "created": 1, "kept": 0}
    assert str(_ep_date(db, "tt33022310", "sonarr_strm", 1, 1)["dateadded"]).startswith("2025-09-04")
    created = _ep_date(db, "tt33022310", "sonarr_strm", 1, 2)
    assert str(created["dateadded"]).startswith("2025-09-11") and created["source"] == "carried:move"


def test_carry_never_makes_a_date_newer(db):
    db.upsert_series("tt1", path="/strm/Show", instance="sonarr_strm")
    db.upsert_episode_date("tt1", 1, 1, aired=None, dateadded="2020-01-01T00:00:00",
                           source="sonarr", instance="sonarr_strm")

    got = asyncio.run(routes.carry_dates(DateCarryRequest(
        media_type="series", imdb_id="tt1", instance="sonarr_strm",
        episodes=[{"season": 1, "episode": 1, "dateadded": "2025-01-01T00:00:00Z"}]), {"db": db}))

    assert got == {"updated": 0, "created": 0, "kept": 1}
    assert _ep_date(db, "tt1", "sonarr_strm", 1, 1)["dateadded"] == "2020-01-01T00:00:00"


def test_carry_a_movie_date(db):
    db.upsert_movie_dates("tt2", released=None, dateadded="2026-12-15T03:58:11", source="radarr",
                          title="Paper Tiger", year=2026, instance="radarr_strm")
    asyncio.run(routes.carry_dates(DateCarryRequest(
        media_type="movie", imdb_id="tt2", instance="radarr_strm", dateadded="2024-02-03T04:05:06Z"), {"db": db}))
    assert str(db.get_movie_dates("tt2", "radarr_strm")["dateadded"]).startswith("2024-02-03")


def test_carry_rejects_an_unreadable_date(db):
    with pytest.raises(HTTPException) as exc:
        asyncio.run(routes.carry_dates(DateCarryRequest(
            media_type="movie", imdb_id="tt3", instance="radarr_strm", dateadded="last tuesday"), {"db": db}))
    assert exc.value.status_code == 400
