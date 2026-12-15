from __future__ import annotations

import pytest

from rekordboxaz import beatport
from rekordboxaz.beatport import BeatportAuthError


def test_access_token_requires_the_environment_variable(monkeypatch):
    monkeypatch.delenv(beatport.TOKEN_ENV, raising=False)
    with pytest.raises(BeatportAuthError) as excinfo:
        beatport.access_token()
    assert beatport.TOKEN_ENV in str(excinfo.value)


def test_blank_token_is_treated_as_unset(monkeypatch):
    monkeypatch.setenv(beatport.TOKEN_ENV, "   ")
    with pytest.raises(BeatportAuthError):
        beatport.access_token()


def test_access_token_is_returned_stripped(monkeypatch):
    monkeypatch.setenv(beatport.TOKEN_ENV, "  a-token\n")
    assert beatport.access_token() == "a-token"


def test_lookups_refuse_without_a_token(monkeypatch):
    monkeypatch.delenv(beatport.TOKEN_ENV, raising=False)
    with pytest.raises(BeatportAuthError):
        beatport.lookup_genre("orbit7x", "Lightgrid")
    with pytest.raises(BeatportAuthError):
        beatport.lookup_track_versions("orbit7x", "Lightgrid")
    with pytest.raises(BeatportAuthError):
        beatport.lookup_genres([("orbit7x", "Lightgrid")])


def test_lookup_genre_reads_the_first_genre_it_finds(monkeypatch):
    calls: list[tuple[str, dict]] = []

    def fake_get(path, token, params):
        calls.append((path, params))
        if "isrc" in params:
            return {"results": []}
        return {"results": [{"genre": {"name": "Tech House"}}]}

    monkeypatch.setattr(beatport, "_get", fake_get)
    assert beatport.lookup_genre("orbit7x", "Lightgrid", isrc="US123", token="t") == "Tech House"
    assert [params for _path, params in calls] == [{"isrc": "US123"}, {"artist_name": "orbit7x", "name": "Lightgrid"}]


def test_lookup_genre_returns_none_when_every_request_fails(monkeypatch):
    def fake_get(path, token, params):
        raise ValueError("bad payload")

    monkeypatch.setattr(beatport, "_get", fake_get)
    assert beatport.lookup_genre("orbit7x", "Lightgrid", token="t") is None


def test_requests_carry_a_timeout(monkeypatch):
    seen: dict = {}

    class Response:
        def raise_for_status(self):
            pass

        def json(self):
            return {"results": []}

    def fake_requests_get(url, headers, params, timeout):
        seen.update(url=url, headers=headers, timeout=timeout)
        return Response()

    monkeypatch.setattr(beatport.requests, "get", fake_requests_get)
    beatport._get("catalog/tracks/", "a-token", {"isrc": "US1"})

    assert seen["timeout"] == beatport.REQUEST_TIMEOUT_S
    assert seen["headers"] == {"Authorization": "Bearer a-token"}
    assert seen["url"].startswith(beatport.API)
