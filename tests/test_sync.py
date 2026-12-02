"""What a sync records and what it reports — GitHub replayed from recordings."""

from __future__ import annotations

import sqlite3
from datetime import UTC, datetime, timedelta
from pathlib import Path

import httpx
import pytest

from releaseradar import db as _db
from releaseradar import github as gh
from releaseradar.sync import NotTracked, invalid_repos, shown_repo, sync_all, sync_repo, untrack_invalid
from tests.conftest import API, empty_page, recorded, replay, route_repo


def track(db_path: Path, owner: str, name: str) -> _db._DB:
    database = _db.open_db(db_path)
    database.add_repo(owner, name)
    return database


def after_the_last_sync() -> str:
    """A GitHub timestamp later than any `last_synced_at` this test run can write.

    A derived transition has to carry an `updated_at` after the previous sync,
    or the pull-request walk cuts it as already seen — which is correct, and is
    how a fixed "12:00:00Z" turned a test red the moment the clock passed noon.
    """
    return (datetime.now(UTC) + timedelta(hours=1)).strftime("%Y-%m-%dT%H:%M:%SZ")


def an_hour_later(items: list[dict]) -> list[dict]:
    """The same items with `updated_at` moved forward one hour and nothing else
    touched — what a comment or a label does to an issue."""
    later = []
    for item in items:
        stamp = item["updated_at"]
        hour = (int(stamp[11:13]) + 1) % 24
        later.append({**item, "updated_at": f"{stamp[:11]}{hour:02d}{stamp[13:]}"})
    return later


class TestFirstSync:
    def test_it_seeds_the_state_and_reports_nothing(self, db_path, github):
        """17 releases of cookieradar, published before anyone tracked the repo: the
        first sync stores them and emits no event, because it saw no transition."""
        route_repo(github, "maksimtech", "cookieradar",
                   "gh_codecov-mcp_issues_all.json", "gh_codecov-mcp_pulls_all.json", "gh_cookieradar_releases.json")
        database = track(db_path, "maksimtech", "cookieradar")

        events = sync_repo("maksimtech", "cookieradar", db_path=db_path)

        assert events == []
        summary = database.repo_summary("maksimtech", "cookieradar")
        assert summary["latest_release"]["tag_name"] == "v2026.44"
        assert summary["last_synced_at"] is not None
        assert database.recent_events() == []

    def test_it_asks_for_what_is_open_now_and_nothing_older(self, db_path, github):
        """What was closed before anyone watched is not a transition this tracker
        can report; for python/cpython it is 146 000 items against 9 700 open."""
        routes = route_repo(github, "psf", "requests", "gh_requests_issues_open_5.json",
                            "gh_requests_pulls_open_5.json", "gh_codecov-mcp_releases.json")
        track(db_path, "psf", "requests")
        sync_repo("psf", "requests", db_path=db_path)
        for name in ("issues", "pulls"):
            params = routes[name].calls.last.request.url.params
            assert params["state"] == "open", name
            assert "since" not in params, name

    def test_an_empty_repository_syncs_to_nothing(self, db_path, github):
        route_repo(github, "maksimtech", "codecov-mcp",
                   "gh_codecov-mcp_issues_all.json", "gh_codecov-mcp_pulls_all.json", "gh_codecov-mcp_releases.json")
        database = track(db_path, "maksimtech", "codecov-mcp")
        assert sync_repo("maksimtech", "codecov-mcp", db_path=db_path) == []
        summary = database.repo_summary("maksimtech", "codecov-mcp")
        assert (summary["open_issues"], summary["open_prs"], summary["latest_release"]) == (0, 0, None)


class TestLaterSyncs:
    def test_the_second_sync_asks_only_for_what_changed(self, db_path, github):
        routes = route_repo(github, "psf", "requests", "gh_requests_issues_open_5.json",
                            "gh_requests_pulls_open_5.json", "gh_codecov-mcp_releases.json")
        database = track(db_path, "psf", "requests")
        sync_repo("psf", "requests", db_path=db_path)
        first = database.repo_summary("psf", "requests")["last_synced_at"]

        sync_repo("psf", "requests", db_path=db_path)

        from releaseradar.sync import SINCE_MARGIN

        params = routes["issues"].calls.last.request.url.params
        # From SINCE_MARGIN before the last sync, for a local clock ahead of GitHub's (#56)
        stored = datetime.strptime(first, "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=UTC)
        assert params["since"] == (stored - SINCE_MARGIN).strftime("%Y-%m-%dT%H:%M:%SZ")
        assert params["state"] == "all", "closed since the last sync is where the transitions are"
        assert routes["pulls"].calls.last.request.url.params["state"] == "all"

    def test_an_update_without_a_state_change_is_not_an_event(self, db_path, github):
        first = recorded("gh_requests_issues_open_5.json")["body"]
        base = f"{API}/repos/psf/requests"
        issues = github.get(f"{base}/issues").mock(return_value=httpx.Response(200, json=first))
        github.get(f"{base}/pulls").mock(return_value=empty_page())
        github.get(f"{base}/releases").mock(return_value=empty_page())
        track(db_path, "psf", "requests")
        sync_repo("psf", "requests", db_path=db_path)

        issues.mock(return_value=httpx.Response(200, json=an_hour_later(first)))
        assert sync_repo("psf", "requests", db_path=db_path) == []

    def test_closing_an_issue_is_an_event(self, db_path, github):
        first = recorded("gh_requests_issues_open_5.json")["body"]
        base = f"{API}/repos/psf/requests"
        issues = github.get(f"{base}/issues").mock(return_value=httpx.Response(200, json=first))
        github.get(f"{base}/pulls").mock(return_value=empty_page())
        github.get(f"{base}/releases").mock(return_value=empty_page())
        database = track(db_path, "psf", "requests")
        sync_repo("psf", "requests", db_path=db_path)

        when = after_the_last_sync()
        closed = [{**i, "state": "closed", "closed_at": when, "updated_at": when}
                  if i["number"] == 7630 else i for i in first]
        issues.mock(return_value=httpx.Response(200, json=closed))
        events = sync_repo("psf", "requests", db_path=db_path)

        assert events == [{"kind": "issue_closed", "number": 7630, "title": "Incorrect type annotation for iter_lines"}]
        pending = database.pending_events()
        assert [(e["kind"], e["ref_number"]) for e in pending] == [("issue_closed", 7630)]

    def test_a_pull_request_that_appears_merged_is_one_event(self, db_path, github):
        """Opened and merged between two syncs: the tracker saw it arrive merged, and
        says `pr_merged`, not `pr_opened` followed by nothing."""
        prs = recorded("gh_requests_pulls_open_5.json")["body"]
        base = f"{API}/repos/psf/requests"
        github.get(f"{base}/issues").mock(return_value=empty_page())
        pulls = github.get(f"{base}/pulls").mock(return_value=httpx.Response(200, json=prs[1:]))
        github.get(f"{base}/releases").mock(return_value=empty_page())
        track(db_path, "psf", "requests")
        sync_repo("psf", "requests", db_path=db_path)

        when = after_the_last_sync()
        merged = {**prs[0], "state": "closed", "merged_at": when, "updated_at": when}
        pulls.mock(return_value=httpx.Response(200, json=[merged, *prs[1:]]))
        events = sync_repo("psf", "requests", db_path=db_path)

        assert [(e["kind"], e["number"]) for e in events] == [("pr_merged", prs[0]["number"])]

    def test_a_new_release_is_an_event_and_a_known_one_is_not(self, db_path, github):
        releases = recorded("gh_cookieradar_releases.json")["body"]
        base = f"{API}/repos/maksimtech/cookieradar"
        github.get(f"{base}/issues").mock(return_value=empty_page())
        github.get(f"{base}/pulls").mock(return_value=empty_page())
        route = github.get(f"{base}/releases").mock(return_value=httpx.Response(200, json=releases[1:]))
        track(db_path, "maksimtech", "cookieradar")
        sync_repo("maksimtech", "cookieradar", db_path=db_path)

        # Published after the seed, as a new release is: the recorded date is
        # before it, and a release published before the last sync is history (#91).
        route.mock(return_value=httpx.Response(200, json=[
            {**releases[0], "published_at": after_the_last_sync()}, *releases[1:]]))
        events = sync_repo("maksimtech", "cookieradar", db_path=db_path)

        assert events == [{"kind": "release_published", "tag": "v2026.44", "name": "CookieRadar 2026.44"}]
        assert sync_repo("maksimtech", "cookieradar", db_path=db_path) == []

    def test_a_draft_release_is_neither_stored_nor_an_event(self, db_path, github):
        """Derived from the recorded v2026.44: a draft has `published_at: null`."""
        real = recorded("gh_cookieradar_releases.json")["body"][0]
        draft = {**real, "id": real["id"] + 1, "tag_name": "v2026.45-draft", "name": "draft",
                 "draft": True, "published_at": None}
        base = f"{API}/repos/maksimtech/cookieradar"
        github.get(f"{base}/issues").mock(return_value=empty_page())
        github.get(f"{base}/pulls").mock(return_value=empty_page())
        route = github.get(f"{base}/releases").mock(return_value=httpx.Response(200, json=[real]))
        database = track(db_path, "maksimtech", "cookieradar")
        sync_repo("maksimtech", "cookieradar", db_path=db_path)

        route.mock(return_value=httpx.Response(200, json=[draft, real]))
        try:
            events = sync_repo("maksimtech", "cookieradar", db_path=db_path)
        except sqlite3.IntegrityError as exc:
            pytest.fail(f"draft release crashed the sync: {exc}")

        assert events == []
        assert database.repo_summary("maksimtech", "cookieradar")["latest_release"]["tag_name"] == "v2026.44"


class TestALocalClockAhead:
    """#56: `last_synced_at` is the local clock, and is sent to GitHub as `since`. A
    clock ahead by δ skipped whatever changed in those δ seconds, for good: the
    pull-request walk cut it, and an item first seen closed inside the gap was
    taken as "closed before the last sync" and recorded without an event. Measured
    here: 0.7–1.6 s. The sync now asks from `SINCE_MARGIN` earlier; the state
    comparison drops what it sees twice."""

    STORED = "2026-11-27T10:00:00Z"
    A_SECOND_BEFORE = "2026-11-27T09:59:59Z"

    def _after_a_first_sync(self, db_path, github):
        base = f"{API}/repos/psf/requests"
        routes = {kind: github.get(f"{base}/{kind}").mock(return_value=empty_page())
                  for kind in ("issues", "pulls", "releases")}
        database = track(db_path, "psf", "requests")
        sync_repo("psf", "requests", db_path=db_path)
        database.set_last_synced(database.get_repo_id("psf", "requests"), self.STORED)
        return routes

    def _item(self, number, state, when, **extra):
        return {"number": number, "title": f"item {number}", "state": state, "created_at": "2026-11-20T00:00:00Z",
                "updated_at": when, "closed_at": when if state == "closed" else None,
                "html_url": f"https://github.com/psf/requests/issues/{number}", **extra}

    def test_github_is_asked_from_the_margin_before_the_stored_time(self, db_path, github):
        from releaseradar.sync import SINCE_MARGIN

        routes = self._after_a_first_sync(db_path, github)
        sync_repo("psf", "requests", db_path=db_path)
        expected = (datetime(2026, 11, 27, 10, tzinfo=UTC) - SINCE_MARGIN).strftime("%Y-%m-%dT%H:%M:%SZ")
        assert routes["issues"].calls.last.request.url.params["since"] == expected
        assert timedelta(seconds=2) <= SINCE_MARGIN

    @pytest.mark.parametrize("stored", ["2026-11-27T10:00:00.123456+00:00", "2026-11-27 10:00:00",
                                        "2026-11-27T11:00:00+01:00"])
    def test_a_stored_time_in_another_iso_form_is_read_too(self, db_path, github, stored):
        from releaseradar.sync import SINCE_MARGIN

        routes = self._after_a_first_sync(db_path, github)
        database = _db.open_db(db_path)
        database.set_last_synced(database.get_repo_id("psf", "requests"), stored)
        sync_repo("psf", "requests", db_path=db_path)
        since = routes["issues"].calls.last.request.url.params["since"]
        assert since == (datetime(2026, 11, 27, 10, tzinfo=UTC) - SINCE_MARGIN).strftime("%Y-%m-%dT%H:%M:%SZ")

    def test_a_pull_request_updated_a_second_before_the_stored_time_is_seen(self, db_path, github):
        routes = self._after_a_first_sync(db_path, github)
        routes["pulls"].mock(return_value=httpx.Response(
            200, json=[self._item(9001, "open", self.A_SECOND_BEFORE, merged_at=None, body="")]))
        events = sync_repo("psf", "requests", db_path=db_path)
        assert events == [{"kind": "pr_opened", "number": 9001, "title": "item 9001"}]

    def test_an_issue_closed_a_second_before_the_stored_time_is_news(self, db_path, github):
        routes = self._after_a_first_sync(db_path, github)
        routes["issues"].mock(return_value=httpx.Response(
            200, json=[self._item(9002, "closed", self.A_SECOND_BEFORE)]))
        events = sync_repo("psf", "requests", db_path=db_path)
        assert events == [{"kind": "issue_closed", "number": 9002, "title": "item 9002"}]

    def test_an_issue_closed_an_hour_before_is_still_not_news(self, db_path, github):
        """What `_closed_before` is for stays: closed long before anyone watched,
        brought back by a comment, it is recorded and not announced."""
        routes = self._after_a_first_sync(db_path, github)
        routes["issues"].mock(return_value=httpx.Response(
            200, json=[self._item(9003, "closed", "2026-11-27T09:00:00Z")]))
        assert sync_repo("psf", "requests", db_path=db_path) == []


class TestRefusals:
    def test_a_repository_nobody_tracked_is_refused(self, db_path, github):
        with pytest.raises(NotTracked, match="releaseradar track psf/requests"):
            sync_repo("psf", "requests", db_path=db_path)
        assert _db.open_db(db_path).list_repos() == []

    def test_a_github_error_leaves_the_state_as_it_was(self, db_path, github):
        """The 404 arrives on the first request; nothing was written, and the repo
        is still waiting for its first sync."""
        github.get(f"{API}/repos/maksimtech/does-not-exist-xyz/issues").mock(
            return_value=replay("gh_missing_repo_issues_404.json"))
        database = track(db_path, "maksimtech", "does-not-exist-xyz")
        with pytest.raises(gh.GitHubError, match="not found"):
            sync_repo("maksimtech", "does-not-exist-xyz", db_path=db_path)
        assert database.repo_summary("maksimtech", "does-not-exist-xyz")["last_synced_at"] is None


class TestSyncAll:
    def test_every_tracked_repository_is_synced_and_one_failure_does_not_stop_the_rest(self, db_path, github):
        route_repo(github, "maksimtech", "codecov-mcp",
                   "gh_codecov-mcp_issues_all.json", "gh_codecov-mcp_pulls_all.json", "gh_codecov-mcp_releases.json")
        github.get(f"{API}/repos/maksimtech/does-not-exist-xyz/issues").mock(
            return_value=replay("gh_missing_repo_issues_404.json"))
        database = track(db_path, "maksimtech", "codecov-mcp")
        database.add_repo("maksimtech", "does-not-exist-xyz")

        results, errors = sync_all(db_path=db_path)

        assert results == {"maksimtech/codecov-mcp": []}
        assert list(errors) == ["maksimtech/does-not-exist-xyz"]
        assert "not found" in errors["maksimtech/does-not-exist-xyz"]

    def test_a_malformed_tracked_name_is_reported_and_the_others_still_sync(self, db_path, github):
        """`track psf/requests#x` was accepted before names were checked: the
        fragment was dropped, GET /repos/psf/requests answered 200, and the row
        stayed. Its sync walked the repository object as a page of issues and
        raised a TypeError that stopped sync_all for every repository — the CLI,
        the dashboard's poller and the MCP tool (seen live on 2026-11-17). Such a
        row is now refused by name, before anything is asked of GitHub."""
        github.get(f"{API}/repos/psf/requests").mock(return_value=replay("gh_codecov-mcp_repo.json"))
        route_repo(github, "maksimtech", "cookieradar", empty_page(), empty_page(), "gh_cookieradar_releases.json")
        database = track(db_path, "maksimtech", "cookieradar")
        database.add_repo("psf", "requests#x")
        database.add_repo("..", "..")

        results, errors = sync_all(db_path=db_path)

        assert results == {"maksimtech/cookieradar": []}
        # Named as `list` and `untrack --invalid` show them: repr, so nothing in
        # the name is taken for a control character or markup where it is printed.
        assert sorted(errors) == ["'../..'", "'psf/requests#x'"]
        assert "releaseradar untrack --invalid" in errors["'psf/requests#x'"]
        assert github.calls.call_count == 3  # the three walks of cookieradar, and nothing else

    def test_an_unexpected_failure_in_one_repository_does_not_stop_the_rest(self, db_path, github):
        """Whatever goes wrong with one repository is that repository's error. An
        issue without a number — derived from the recording by dropping the field —
        is not something GitHub sends, and a KeyError is what it raised."""
        broken = [{k: v for k, v in issue.items() if k != "number"}
                  for issue in recorded("gh_requests_issues_open_5.json")["body"]]
        route_repo(github, "psf", "requests", httpx.Response(200, json=broken), empty_page(), empty_page())
        route_repo(github, "maksimtech", "cookieradar", empty_page(), empty_page(), "gh_cookieradar_releases.json")
        database = track(db_path, "psf", "requests")
        database.add_repo("maksimtech", "cookieradar")

        results, errors = sync_all(db_path=db_path)

        assert results == {"maksimtech/cookieradar": []}
        assert list(errors) == ["psf/requests"]
        assert "KeyError" in errors["psf/requests"]
        assert database.repo_summary("psf", "requests")["last_synced_at"] is None

    def test_sync_repo_refuses_a_malformed_name_without_asking_github(self, db_path, github):
        track(db_path, "..", "users")
        with pytest.raises(gh.InvalidRepoName):
            sync_repo("..", "users", db_path=db_path)
        assert github.calls.call_count == 0


class TestInvalidStoredNames:
    """Rows an earlier version stored under names GitHub could not have given:
    no command that checks its name can reach them, so they are found by name
    and removed together, without anyone typing their exact bytes."""

    def test_a_valid_name_is_shown_as_it_is_and_an_invalid_one_as_its_repr(self):
        assert shown_repo("psf", "requests") == "psf/requests"
        assert shown_repo("psf", "re\x00quests") == "'psf/re\\x00quests'"
        assert shown_repo("a[/]", "b") == "'a[/]/b'"

    def test_only_the_invalid_rows_are_found(self, db_path):
        database = track(db_path, "psf", "requests")
        for owner, name in (("psf", "re\x00quests"), ("psf", "re\nquests"), ("..", "..")):
            database.add_repo(owner, name)
        assert invalid_repos(database) == [
            ("..", ".."), ("psf", "re\x00quests"), ("psf", "re\nquests")]

    def test_untrack_invalid_removes_them_with_their_data_and_nothing_else(self, db_path):
        database = track(db_path, "psf", "requests")
        valid_id = int(database.get_repo("psf", "requests")["id"])
        database.add_event(valid_id, "issue_opened", ref_number=1)
        for owner, name in (("psf", "re\x00quests"), ("psf", "requests#x")):
            repo_id = database.add_repo(owner, name)
            database.add_event(repo_id, "issue_opened", ref_number=2)

        removed = untrack_invalid(db_path)

        assert removed == ["'psf/re\\x00quests'", "'psf/requests#x'"]
        assert [(r["owner"], r["name"]) for r in database.list_repos()] == [("psf", "requests")]
        assert [e["ref_number"] for e in database.recent_events(10)] == [1]
        assert untrack_invalid(db_path) == []


class TestRepositoriesWithoutPullRequests:
    """torvalds/linux, the README's own first example: GitHub serves the repository,
    an empty issue list (`has_issues: false`) and an empty release list, and
    answers 404 to every `/pulls` query — pull requests are switched off there
    entirely (the search API finds none). Recorded on 2026-10-10, after the
    first user of 2026.1 hit it: `track` succeeded and `sync` reported the
    repository as not found."""

    def route_linux(self, github):
        base = f"{API}/repos/torvalds/linux"
        github.get(base).mock(return_value=replay("gh_linux_repo.json"))
        return route_repo(github, "torvalds", "linux",
                          "gh_linux_issues_all.json", "gh_linux_pulls_404.json", "gh_linux_releases.json")

    def test_a_404_on_pulls_alone_is_not_a_missing_repository(self, db_path, github):
        self.route_linux(github)
        database = track(db_path, "torvalds", "linux")
        warnings: list[str] = []

        events = sync_repo("torvalds", "linux", db_path=db_path, on_warning=warnings.append)

        assert events == []
        assert database.repo_summary("torvalds", "linux")["last_synced_at"] is not None
        assert warnings and "pull requests" in warnings[0] and "torvalds/linux" in warnings[0]

    def test_the_repository_is_asked_about_once_and_only_on_the_404(self, db_path, github):
        routes = self.route_linux(github)
        track(db_path, "torvalds", "linux")
        sync_repo("torvalds", "linux", db_path=db_path)
        repo_calls = [c for c in github.calls if c.request.url.path == "/repos/torvalds/linux"]
        assert len(repo_calls) == 1
        assert routes["issues"].called and routes["releases"].called

    def test_a_repository_that_is_really_gone_is_still_not_found(self, db_path, github):
        """The same 404 on /pulls with the repository itself answering 404: gone."""
        github.get(f"{API}/repos/maksimtech/does-not-exist-xyz").mock(return_value=replay("gh_missing_repo_404.json"))
        github.get(f"{API}/repos/maksimtech/does-not-exist-xyz/issues").mock(
            return_value=replay("gh_missing_repo_issues_404.json"))
        track(db_path, "maksimtech", "does-not-exist-xyz")
        with pytest.raises(gh.GitHubError, match="not found"):
            sync_repo("maksimtech", "does-not-exist-xyz", db_path=db_path)


class TestProgress:
    """The first sync of python/cpython took two minutes behind a spinner that said
    "Syncing all tracked repos…" and nothing else. Now it says how far it is."""

    def test_the_first_sync_says_how_much_of_the_open_set_it_has(self, db_path, github):
        github.get(f"{API}/repos/torvalds/linux").mock(return_value=replay("gh_linux_repo.json"))
        route_repo(github, "torvalds", "linux",
                   "gh_linux_issues_all.json", "gh_linux_pulls_404.json", "gh_linux_releases.json")
        track(db_path, "torvalds", "linux")
        lines: list[str] = []

        sync_repo("torvalds", "linux", db_path=db_path, on_progress=lines.append)

        expected = recorded("gh_linux_repo.json")["body"]["open_issues_count"]
        assert lines, "no progress at all — not even the opening line"
        assert all(line.startswith("torvalds/linux: ") for line in lines)
        assert any(f"of ~{expected:,} open issues and pull requests" in line for line in lines)
        assert all("requests so far" in line for line in lines)

    def test_later_syncs_count_without_a_total_and_cost_no_extra_request(self, db_path, github):
        routes = route_repo(github, "psf", "requests", "gh_requests_issues_open_5.json",
                            "gh_requests_pulls_open_5.json", "gh_codecov-mcp_releases.json")
        track(db_path, "psf", "requests")
        sync_repo("psf", "requests", db_path=db_path)
        lines: list[str] = []

        sync_repo("psf", "requests", db_path=db_path, on_progress=lines.append)

        assert lines and all("of ~" not in line for line in lines)
        assert any("issues" in line and "pull requests" in line for line in lines)
        assert not any(c.request.url.path == "/repos/psf/requests" for c in github.calls)
        assert routes["issues"].called

    def test_without_a_listener_nothing_extra_is_asked(self, db_path, github):
        route_repo(github, "maksimtech", "codecov-mcp",
                   "gh_codecov-mcp_issues_all.json", "gh_codecov-mcp_pulls_all.json", "gh_codecov-mcp_releases.json")
        track(db_path, "maksimtech", "codecov-mcp")
        sync_repo("maksimtech", "codecov-mcp", db_path=db_path)
        assert not any(c.request.url.path == "/repos/maksimtech/codecov-mcp" for c in github.calls)

    def test_the_three_walks_run_side_by_side(self, db_path, github):
        """Each walk is a chain of round trips; three chains in sequence are three
        times the wait. The replay answers after a pause, and the sync finishes
        in well under three pauses."""
        import time

        def slow(name):
            def respond(request):
                time.sleep(0.4)
                return replay(name)
            return respond

        base = f"{API}/repos/maksimtech/cookieradar"
        github.get(f"{base}/issues").mock(side_effect=slow("gh_codecov-mcp_issues_all.json"))
        github.get(f"{base}/pulls").mock(side_effect=slow("gh_codecov-mcp_pulls_all.json"))
        github.get(f"{base}/releases").mock(side_effect=slow("gh_cookieradar_releases.json"))
        track(db_path, "maksimtech", "cookieradar")

        started = time.perf_counter()
        sync_repo("maksimtech", "cookieradar", db_path=db_path)
        elapsed = time.perf_counter() - started

        assert elapsed < 1.0, f"{elapsed:.2f}s: the walks ran one after another"
