"""Every answer that is not what GitHub sends comes back as a GitHubError.

The module promises one GitHubError, with a sentence, for everything that goes
wrong on the wire: the CLI prints it and the MCP server returns it. A page that
is not JSON escaped as JSONDecodeError and `releaseradar sync` ended in a
traceback; so did an error body that is JSON but not an object, and a rate-limit
reset that is not a time. These answers are derived: a captive portal or a proxy
answers 200 with HTML on a hotel's Wi-Fi, and the rest is what the code must
not trip on.
"""

from __future__ import annotations

import httpx
import pytest

from releaseradar import github as gh
from tests.conftest import API

REPO = f"{API}/repos/octo/demo"
PORTAL = httpx.Response(200, text="<html>captive portal</html>", headers={"content-type": "text/html"})


def test_a_page_that_is_not_json_is_a_github_error(github):
    github.get(f"{REPO}/issues").mock(return_value=PORTAL)
    with pytest.raises(gh.GitHubError) as caught:
        gh.fetch_issues("octo", "demo")
    assert str(caught.value) == (
        "GitHub's answer for octo/demo is not JSON (text/html): "
        "something other than GitHub may be answering, such as a captive portal or a proxy."
    )


def test_a_repository_record_that_is_not_json_counts_nothing(github):
    """`open_items` says None for a record it cannot read; it does not raise."""
    github.get(REPO).mock(return_value=PORTAL)
    assert gh.open_items("octo", "demo") is None


@pytest.mark.parametrize("body", [["boom"], "bad gateway", 7])
def test_an_error_body_that_is_not_an_object_still_explains_the_status(github, body):
    github.get(REPO).mock(return_value=httpx.Response(502, json=body))
    with pytest.raises(gh.GitHubError) as caught:
        gh.repo_exists("octo", "demo")
    assert str(caught.value) == "GitHub answered 502 for octo/demo."


def test_an_error_message_is_still_read_from_an_object(github):
    github.get(REPO).mock(return_value=httpx.Response(502, json={"message": "Server Error"}))
    with pytest.raises(gh.GitHubError, match=r"^GitHub answered 502 for octo/demo: Server Error$"):
        gh.repo_exists("octo", "demo")


@pytest.mark.parametrize("reset", [
    "99999999999999999999",     # past any datetime: OverflowError
    chr(0xB2),                  # SUPERSCRIPT TWO: a digit to str.isdigit, not to int()
    chr(0x661) + chr(0x662),    # Arabic-Indic digits: int() reads them, GitHub never sends them
], ids=["overflow", "superscript", "arabic-indic"])
def test_a_reset_that_is_not_a_time_leaves_the_time_out(github, reset):
    # As bytes off the wire: httpx reads a header that is not ASCII as UTF-8
    limited = httpx.Response(403, headers=[(b"x-ratelimit-remaining", b"0"), (b"x-ratelimit-limit", b"60"),
                                           (b"x-ratelimit-reset", reset.encode("utf-8"))])
    github.get(f"{REPO}/issues").mock(return_value=limited)
    with pytest.raises(gh.GitHubError) as caught:
        gh.fetch_issues("octo", "demo")
    assert str(caught.value) == (
        "GitHub API rate limit exceeded (60 requests per hour); "
        "set GITHUB_TOKEN to raise it from 60 to 5000 requests per hour."
    )


def test_a_reset_in_year_5138_is_a_github_error_on_every_platform(github):
    """Windows' C runtime refuses it (OSError) where Linux reads a date: either way the
    answer is the rate-limit sentence, with or without its time."""
    limited = httpx.Response(403, headers={"x-ratelimit-remaining": "0", "x-ratelimit-limit": "60",
                                           "x-ratelimit-reset": "99999999999"})
    github.get(f"{REPO}/issues").mock(return_value=limited)
    with pytest.raises(gh.GitHubError, match=r"^GitHub API rate limit exceeded \(60 requests per hour"):
        gh.fetch_issues("octo", "demo")


def test_a_reset_that_is_a_time_is_still_given(github):
    limited = httpx.Response(403, headers={"x-ratelimit-remaining": "0", "x-ratelimit-limit": "60",
                                           "x-ratelimit-reset": "1764700200"})
    github.get(f"{REPO}/issues").mock(return_value=limited)
    with pytest.raises(gh.GitHubError, match=r"resets at 18:30 UTC"):
        gh.fetch_issues("octo", "demo")
