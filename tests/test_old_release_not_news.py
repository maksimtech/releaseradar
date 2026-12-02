"""A release published before the last sync is recorded, not announced.

`release_published` is "a release that was not there at the last sync". A tag
the database has never stored is not always one: the first sync stores the
first page of releases only, and a release deleted from that page lets an older
one move up into it, unseen and long published. Issues and pull requests have
`_closed_before` for the same case; releases had nothing, and the older one was
announced as if it had just come out.

The clock of the sync is fixed with `_now`, and every date below is relative
to it. The releases are cookieradar's recorded v2026.44 with the tag and the
date changed — derived.
"""

from __future__ import annotations

import zlib

import httpx
import pytest

from releaseradar import db as _db
from releaseradar import sync
from releaseradar.sync import sync_repo
from tests.conftest import API, empty_page, recorded
from tests.test_sync import track

BASE = f"{API}/repos/maksimtech/cookieradar"
SEED = "2026-10-01T12:00:00Z"
LATER = "2026-10-02T12:00:00Z"


def release(tag: str, published_at: str | None) -> dict:
    real = recorded("gh_cookieradar_releases.json")["body"][0]
    return {**real, "id": zlib.crc32(tag.encode()), "tag_name": tag, "name": tag,
            "published_at": published_at, "draft": published_at is None}


@pytest.fixture
def releases(github, monkeypatch):
    """The releases route, with issues and pull requests empty, and a clock."""
    github.get(f"{BASE}/issues").mock(return_value=empty_page())
    github.get(f"{BASE}/pulls").mock(return_value=empty_page())
    clock = {"now": SEED}
    monkeypatch.setattr(sync, "_now", lambda: clock["now"])
    route = github.get(f"{BASE}/releases")
    route.clock = clock
    return route


def two_syncs(db_path, route, first: list[dict], second: list[dict]) -> list[dict]:
    track(db_path, "maksimtech", "cookieradar")
    route.mock(return_value=httpx.Response(200, json=first))
    sync_repo("maksimtech", "cookieradar", db_path=db_path)
    route.clock["now"] = LATER
    route.mock(return_value=httpx.Response(200, json=second))
    return sync_repo("maksimtech", "cookieradar", db_path=db_path)


def test_an_old_release_that_moves_up_after_a_deletion_is_not_news(db_path, releases):
    """The seed stores v3 and v2; v1 is on page two and is never read. v2 is
    deleted, v1 moves up into the first page: it was published in September."""
    v3, v2, v1 = (release(t, f"2026-09-0{d}T00:00:00Z") for t, d in (("v3", 3), ("v2", 2), ("v1", 1)))
    events = two_syncs(db_path, releases, [v3, v2], [v3, v1])
    assert events == []


def test_the_old_release_is_still_stored(db_path, releases):
    """Not announcing it is not forgetting it: the next sync must know the tag,
    or it would read every page again looking for one it knows."""
    v3, v2, v1 = (release(t, f"2026-09-0{d}T00:00:00Z") for t, d in (("v3", 3), ("v2", 2), ("v1", 1)))
    two_syncs(db_path, releases, [v3, v2], [v3, v1])
    database = _db.open_db(db_path)
    repo_id = database.get_repo_id("maksimtech", "cookieradar")
    assert repo_id is not None
    assert database.release_tags(repo_id) >= {"v3", "v1"}


def test_releases_that_were_drafts_at_the_seed_and_published_before_it_are_not_news(db_path, releases):
    """A seed that saw only drafts stored nothing. Releases published before it
    that show up later are history; one published after it is news."""
    drafts = [release("v9-draft", None)]
    old = [release("v1", "2026-08-01T00:00:00Z"), release("v2", "2026-09-15T00:00:00Z")]
    new = release("v3", "2026-10-02T09:00:00Z")
    events = two_syncs(db_path, releases, drafts, [new, *old])
    assert [e["tag"] for e in events] == ["v3"]


def test_a_release_published_after_the_last_sync_is_news(db_path, releases):
    v1 = release("v1", "2026-09-01T00:00:00Z")
    v2 = release("v2", "2026-10-01T18:00:00Z")
    events = two_syncs(db_path, releases, [v1], [v2, v1])
    assert events == [{"kind": "release_published", "tag": "v2", "name": "v2"}]


def test_a_release_published_just_before_the_last_sync_is_still_news(db_path, releases):
    """The same margin as issues (SINCE_MARGIN, #56): a release GitHub had not
    listed yet when the last sync read the page, or a clock a little ahead."""
    v1 = release("v1", "2026-09-01T00:00:00Z")
    v2 = release("v2", "2026-10-01T11:58:00Z")
    events = two_syncs(db_path, releases, [v1], [v2, v1])
    assert [e["tag"] for e in events] == ["v2"]


def test_a_release_published_long_before_the_margin_is_not(db_path, releases):
    v1 = release("v1", "2026-09-01T00:00:00Z")
    v2 = release("v2", "2026-10-01T11:54:00Z")
    events = two_syncs(db_path, releases, [v1], [v2, v1])
    assert events == []
