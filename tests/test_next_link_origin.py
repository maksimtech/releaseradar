"""The next page is fetched from https://api.github.com and nowhere else.

`_follow` refuses a redirect off api.github.com before it is sent, because the
client carries the token. GitHub's `Link: rel="next"` is a second way of saying
where the next request goes, and `_paginate` followed it to any host, plain
http included, with the token. These pages are derived: GitHub was not seen
linking anywhere but to itself, and these are the cases it must not.
"""

from __future__ import annotations

import httpx
import pytest

from releaseradar import github as gh
from tests.conftest import API, recorded

RELEASES = f"{API}/repos/octo/demo/releases"


def first_page(next_url: str) -> httpx.Response:
    body = recorded("gh_cookieradar_releases.json")["body"][:2]
    return httpx.Response(200, json=body, headers={"link": f'<{next_url}>; rel="next"'})


def sent_to(github) -> list[str]:
    """Where each request went, scheme, host and port included, query left out.

    Read from the requests themselves: respx may match a route on the host
    alone, so "the foreign route was not called" would not prove that nothing
    went to another port."""
    return [str(call.request.url.copy_with(query=None)) for call in github.calls]


@pytest.mark.parametrize("next_url", [
    "http://evil.example/steal?page=2",
    "https://evil.example/repos/octo/demo/releases?page=2",
    "http://api.github.com/repos/octo/demo/releases?page=2",
    "https://api.github.com.evil.example/repos/octo/demo/releases?page=2",
    "https://api.github.com:8443/repos/octo/demo/releases?page=2",
])
def test_a_next_link_off_api_github_com_is_refused_and_not_requested(github, next_url):
    github.get(RELEASES).mock(side_effect=[first_page(next_url), httpx.Response(200, json=[])])
    github.get(next_url).mock(return_value=httpx.Response(200, json=[]))
    with pytest.raises(gh.GitHubError, match="not followed"):
        gh.fetch_releases("octo", "demo", token="ghp_must_stay_with_github")
    assert sent_to(github) == [RELEASES]


def test_the_refusal_names_the_host_and_never_the_token(github):
    github.get(RELEASES).mock(return_value=first_page("http://evil.example/steal?page=2"))
    github.get("http://evil.example/steal").mock(return_value=httpx.Response(200, json=[]))
    with pytest.raises(gh.GitHubError) as caught:
        gh.fetch_releases("octo", "demo", token="ghp_must_stay_with_github")
    # The whole message, not a substring of it: the host it names is the one the
    # link pointed at, and nothing in it is the token.
    assert str(caught.value) == (
        "GitHub linked the next page of octo/demo to http://evil.example: not followed, "
        "the token goes to https://api.github.com only."
    )


def test_a_redirect_to_another_port_of_api_github_com_is_refused_too(github):
    """The origin is scheme, host and port: the rule is the same one for both."""
    location = "https://api.github.com:8443/repos/octo/demo/releases"
    github.get(RELEASES).mock(side_effect=[httpx.Response(301, headers={"location": location}),
                                           httpx.Response(200, json=[])])
    github.get(location).mock(return_value=httpx.Response(200, json=[]))
    with pytest.raises(gh.GitHubError, match="redirected .* not followed"):
        gh.fetch_releases("octo", "demo", token="ghp_must_stay_with_github")
    assert sent_to(github) == [RELEASES]


def test_a_relative_next_link_is_read_against_api_github_com(github):
    second = f"{API}/repositories/1/releases?per_page=100&page=2"
    github.get(RELEASES).mock(return_value=first_page("/repositories/1/releases?per_page=100&page=2"))
    github.get(second).mock(return_value=httpx.Response(200, json=[]))
    assert len(gh.fetch_releases("octo", "demo")) == 2


def test_a_next_link_on_api_github_com_is_still_followed(github):
    second = f"{API}/repositories/1/releases?per_page=100&page=2"
    github.get(RELEASES).mock(return_value=first_page(second))
    github.get(second).mock(return_value=httpx.Response(200, json=[]))
    assert len(gh.fetch_releases("octo", "demo")) == 2
