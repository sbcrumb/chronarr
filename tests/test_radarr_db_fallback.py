"""
Covers the DB-outage recovery fix: a Radarr DB connection that is briefly
unreachable (startup race, network blip) must not permanently strand movie
date lookups on a dead "API mode disabled" path, and a record already
written from a weak fallback (TMDB release date, file mtime) must not be
cached forever once Radarr becomes reachable again.
"""
import time

import pytest

from clients.radarr_client import RadarrClient
from clients.radarr_db_client import RadarrDbClient
from core.instance_registry import _connect_db_with_retry, _DB_CONNECT_ATTEMPTS
from processors.movie_processor import _is_authoritative_source


# ---------------------------------------------------------------------------
# _is_authoritative_source
# ---------------------------------------------------------------------------

@pytest.mark.parametrize("source", [
    "radarr:db.history.import",
    "radarr:db.history.grab",
    "radarr:db.file.dateAdded",
    "radarr:api.history",
])
def test_authoritative_sources_are_trusted(source):
    assert _is_authoritative_source(source) is True


@pytest.mark.parametrize("source", [
    None,
    "",
    "tmdb:digital (validated)",
    "tmdb:digital (validated)_as_dateadded",
    "release_date_fallback",
    "file:mtime",
    "webhook:fallback_timestamp",
    "manual_review_required",
    "nfo_fallback:tmdb:digital (validated)",
])
def test_weak_sources_are_not_trusted(source):
    assert _is_authoritative_source(source) is False


# ---------------------------------------------------------------------------
# RadarrClient API fallback when no DB client is available
# ---------------------------------------------------------------------------

@pytest.fixture
def api_only_client(monkeypatch):
    """A RadarrClient with no DB access at all — the state the Grandma's Boy
    bug left the real container in."""
    monkeypatch.setattr("clients.radarr_client.RadarrDbClient", None)
    client = RadarrClient(base_url="http://radarr:7878", api_key="key", instance_name="radarr")
    assert client.db_client is None
    return client


def test_movie_by_imdb_falls_back_to_api_when_no_db_client(api_only_client, monkeypatch):
    movies = [
        {"id": 1, "imdbId": "tt1111111", "title": "Other Movie", "year": 2020},
        {"id": 42, "imdbId": "tt0456554", "title": "Grandmas Boy", "year": 2006},
    ]
    monkeypatch.setattr(api_only_client, "_get", lambda path, params=None: movies if path == "/api/v3/movie" else None)

    result = api_only_client.movie_by_imdb("tt0456554")

    assert result is not None
    assert result["id"] == 42
    assert result["title"] == "Grandmas Boy"


def test_movie_by_imdb_api_fallback_returns_none_when_not_found(api_only_client, monkeypatch):
    monkeypatch.setattr(api_only_client, "_get", lambda path, params=None: [])
    assert api_only_client.movie_by_imdb("tt9999999") is None


def test_get_movie_import_date_falls_back_to_api_history(api_only_client, monkeypatch):
    def fake_get(path, params=None):
        if path == "/api/v3/movie/42":
            return {"id": 42, "imdbId": "tt0456554", "title": "Grandmas Boy", "year": 2006}
        if path == "/api/v3/history":
            return [{
                "eventType": 3,
                "date": "2026-12-11T20:51:01Z",
                "data": {"importedPath": "/downloads/Grandmas.Boy.2006.[imdb-tt0456554]/file.mkv"},
            }]
        return None

    monkeypatch.setattr(api_only_client, "_get", fake_get)

    date_iso, source = api_only_client.get_movie_import_date(42)

    assert date_iso == "2026-12-11T20:51:01+00:00"
    assert source == "radarr:api.history"


def test_get_movie_import_date_reports_no_date_when_api_has_no_history(api_only_client, monkeypatch):
    def fake_get(path, params=None):
        if path == "/api/v3/movie/42":
            return {"id": 42, "imdbId": "tt0456554", "title": "Grandmas Boy", "year": 2006}
        return []  # no history events, no error

    monkeypatch.setattr(api_only_client, "_get", fake_get)

    date_iso, source = api_only_client.get_movie_import_date(42)

    assert date_iso is None
    assert source == "radarr:api.no_date_found"


def test_db_client_error_falls_back_to_api_instead_of_giving_up(monkeypatch):
    """A DB client that's present but errors mid-query (e.g. the connection
    dropped) should still fall back to the API, not give up immediately."""
    monkeypatch.setattr("clients.radarr_client.RadarrDbClient", None)
    client = RadarrClient(base_url="http://radarr:7878", api_key="key", instance_name="radarr")

    class _FlakyDb:
        def get_movie_by_imdb(self, imdb_id):
            raise RuntimeError("connection reset")

    client.db_client = _FlakyDb()
    monkeypatch.setattr(client, "_get", lambda path, params=None: [{"id": 7, "imdbId": "tt0456554", "title": "X", "year": 2020}])

    result = client.movie_by_imdb("tt0456554")
    assert result is not None
    assert result["id"] == 7


# ---------------------------------------------------------------------------
# instance_registry retry-with-backoff
# ---------------------------------------------------------------------------

def test_connect_db_with_retry_succeeds_after_transient_failures(monkeypatch):
    monkeypatch.setattr(time, "sleep", lambda _seconds: None)
    attempts = {"count": 0}

    def flaky_build():
        attempts["count"] += 1
        if attempts["count"] < 3:
            raise ConnectionError("db not ready yet")
        return "connected"

    result = _connect_db_with_retry(flaky_build, "[radarr] Radarr")

    assert result == "connected"
    assert attempts["count"] == 3


def test_connect_db_with_retry_gives_up_after_max_attempts(monkeypatch):
    monkeypatch.setattr(time, "sleep", lambda _seconds: None)
    attempts = {"count": 0}

    def always_fails():
        attempts["count"] += 1
        raise ConnectionError("db unreachable")

    with pytest.raises(ConnectionError):
        _connect_db_with_retry(always_fails, "[radarr] Radarr")

    assert attempts["count"] == _DB_CONNECT_ATTEMPTS


# ---------------------------------------------------------------------------
# RadarrDbClient._get_connection per-call retry (a *live* DB blip, not just a
# startup race — e.g. a network switch rebooting mid-run)
# ---------------------------------------------------------------------------

def _bare_db_client():
    """A RadarrDbClient with __init__ (and its connection test) skipped."""
    client = object.__new__(RadarrDbClient)
    client.db_type = "postgresql"
    client.instance_name = "radarr"
    return client


def test_get_connection_retries_transient_failure_then_succeeds(monkeypatch):
    monkeypatch.setattr(time, "sleep", lambda _seconds: None)
    client = _bare_db_client()
    attempts = {"count": 0}

    def flaky_connect():
        attempts["count"] += 1
        if attempts["count"] < 2:
            raise ConnectionError("network unreachable")
        return "a real connection"

    monkeypatch.setattr(client, "_connect", flaky_connect)

    assert client._get_connection() == "a real connection"
    assert attempts["count"] == 2


def test_get_connection_gives_up_after_max_attempts(monkeypatch):
    monkeypatch.setattr(time, "sleep", lambda _seconds: None)
    client = _bare_db_client()

    monkeypatch.setattr(client, "_connect", lambda: (_ for _ in ()).throw(ConnectionError("still down")))

    with pytest.raises(ConnectionError):
        client._get_connection()


# ---------------------------------------------------------------------------
# TV side: the same "don't cache a weak fallback source forever" bug existed
# in TVProcessor's scan-time Tier 1 (the webhook fast path is intentionally
# exempt — see _get_webhook_episode_date's docstring, which this is the
# validation layer for).
# ---------------------------------------------------------------------------

from processors.tv_processor import _is_authoritative_episode_source


def test_sonarr_history_import_is_authoritative():
    assert _is_authoritative_episode_source("sonarr:history.import") is True


@pytest.mark.parametrize("source", [
    None,
    "",
    "sonarr:no_import_date",
    "sonarr:aired_fallback",
    "external",
    "external_fallback",
    "aired_fallback",
    "aired_only_fallback",
    "unknown",
    "sonarr:webhook",
])
def test_weak_episode_sources_are_not_authoritative(source):
    assert _is_authoritative_episode_source(source) is False
