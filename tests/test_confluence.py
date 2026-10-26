"""Confluence on both deployments: Cloud's v2 API and Data Center's v1 one."""

from __future__ import annotations

import json
from types import SimpleNamespace

import httpx
import pytest

from sourcework.agents.confluence_agent import agent as confluence_agent
from sourcework.agents.orchestrator import pipeline
from sourcework.config import ConfluenceSettings
from sourcework.confluence import ConfluenceClient, ConfluenceError
from sourcework.models import InputRef, Modality

DC = ConfluenceSettings(base_url="https://wiki.example.com/confluence", api_token="pat-123")
CLOUD = ConfluenceSettings(
    base_url="https://acme.atlassian.net/wiki", email="me@example.com", api_token="tok"
)

DC_PAGE = {
    "id": "42",
    "type": "page",
    "title": "Hello",
    "space": {"key": "TRA"},
    "version": {"number": 4},
    "body": {"storage": {"value": "<h2>Goal</h2><p>Hello</p>", "representation": "storage"}},
    "_links": {
        "base": "https://wiki.example.com/confluence",
        "webui": "/spaces/TRA/pages/42/Hello",
    },
}


class FakeConfluence:
    """Answers ``"METHOD /path"`` from a table and keeps every request it saw."""

    def __init__(self, routes: dict[str, object]) -> None:
        self.routes = routes
        self.requests: list[httpx.Request] = []

    def __call__(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        body = self.routes.get(f"{request.method} {request.url.path}")
        if body is None:
            return httpx.Response(404, json={"message": f"no route {request.url.path}"})
        if isinstance(body, bytes):
            return httpx.Response(200, content=body)
        return httpx.Response(200, json=body)

    def client(self, cfg: ConfluenceSettings) -> ConfluenceClient:
        return ConfluenceClient(cfg, transport=httpx.MockTransport(self))

    def sent(self, method: str, path: str) -> dict:
        found = [r for r in self.requests if r.method == method and r.url.path == path]
        assert found, f"no {method} {path}"
        return json.loads(found[-1].content)


# -- which deployment ---------------------------------------------------------


@pytest.mark.parametrize(
    ("base_url", "deployment", "cloud"),
    [
        ("https://acme.atlassian.net/wiki", "auto", True),
        ("https://api.atlassian.com/ex/confluence/abc/wiki", "auto", True),
        ("https://confluence.example.com", "auto", False),
        ("https://wiki.acme.com", "cloud", True),
        ("https://acme.atlassian.net/wiki", "datacenter", False),
    ],
)
def test_the_deployment_follows_the_host_unless_it_is_stated(base_url, deployment, cloud):
    """`auto` is right for every Cloud site except one on a custom domain, which
    is what the explicit value is for. Wrong here, every call goes to an API the
    server does not have."""
    assert ConfluenceSettings(base_url=base_url, deployment=deployment).is_cloud is cloud


def test_a_misspelt_deployment_is_refused_rather_than_guessed():
    """Defaulting a typo to `auto` would send a Data Center token to the Cloud API
    as Basic auth, and the 401 would say nothing about why."""
    with pytest.raises(ValueError, match="deployment"):
        ConfluenceSettings(deployment="data-center")


def test_data_center_is_configured_by_a_token_alone():
    """A personal access token has no account email to go with it; requiring one
    would leave Data Center permanently 'not configured'."""
    assert ConfluenceSettings(base_url="https://wiki.example.com", api_token="pat").configured
    assert not ConfluenceSettings(
        base_url="https://acme.atlassian.net/wiki", api_token="tok"
    ).configured


async def test_a_data_center_token_travels_as_bearer_and_a_cloud_one_as_basic():
    """A PAT sent as Basic is rejected, and behind an SSO gateway Basic auth is
    often the one scheme that never reaches Confluence at all."""
    fake = FakeConfluence(
        {
            "GET /confluence/rest/api/content/42": DC_PAGE,
            "GET /wiki/api/v2/pages/42": {"id": "42"},
        }
    )
    async with fake.client(DC) as cc:
        await cc.get_page("42")
    async with fake.client(CLOUD) as cc:
        await cc.get_page("42")

    assert fake.requests[0].headers["Authorization"] == "Bearer pat-123"
    assert fake.requests[1].headers["Authorization"].startswith("Basic ")


# -- reading -----------------------------------------------------------------


async def test_a_data_center_page_is_read_through_the_v1_content_api():
    """Data Center has no v2. The body comes back in the same shape, so the
    storage reader and the page link work unchanged."""
    fake = FakeConfluence({"GET /confluence/rest/api/content/42": DC_PAGE})
    async with fake.client(DC) as cc:
        page = await cc.get_page("42")

    assert fake.requests[0].url.params["expand"] == "body.storage,version,space"
    assert ConfluenceClient.storage_body(page) == "<h2>Goal</h2><p>Hello</p>"
    assert cc.page_url(page) == "https://wiki.example.com/confluence/spaces/TRA/pages/42/Hello"


async def test_data_center_search_hits_reach_the_agent_with_their_space_key(monkeypatch):
    """Data Center's content search is reshaped into Cloud's result shape. Read
    as-is, every hit would lose its title and space and come back
    `confluence://UNKNOWN/<id>`."""
    fake = FakeConfluence(
        {
            "GET /confluence/rest/api/content/search": {
                "results": [
                    {
                        "id": "42",
                        "type": "page",
                        "title": "Hello",
                        "space": {"key": "TRA"},
                        "version": {"when": "2026-10-14T11:24:05.733+02:00"},
                        "_links": {"webui": "/spaces/TRA/pages/42/Hello"},
                    }
                ]
            }
        }
    )

    class Client(ConfluenceClient):
        def __init__(self) -> None:
            super().__init__(DC, transport=httpx.MockTransport(fake))

    monkeypatch.setattr(confluence_agent, "ConfluenceClient", Client)

    async def say(message: str) -> None:
        pass

    result = await confluence_agent.ConfluenceExecutor().search_pages(
        {"cql": "space = TRA", "limit": 10}, say
    )

    assert fake.requests[0].url.params["cql"] == "space = TRA"
    assert "space" in fake.requests[0].url.params["expand"]
    [hit] = result.hits
    assert (hit.page_id, hit.title, hit.space_key) == ("42", "Hello", "TRA")
    assert hit.url == "https://wiki.example.com/confluence/spaces/TRA/pages/42/Hello"
    assert hit.last_modified == "2026-10-14T11:24:05.733+02:00"


async def test_data_center_attachments_are_fetched_by_link_and_images_left_alone(monkeypatch):
    """Data Center keeps the media type under `extensions` and has no
    download-by-id endpoint. Without both handled, every image went to the
    document parser and every document 404'd - a page reported as read with
    none of its attachments in it."""
    fake = FakeConfluence(
        {
            "GET /confluence/rest/api/content/42": DC_PAGE,
            "GET /confluence/rest/api/content/42/child/attachment": {
                "results": [
                    {
                        "id": "att1",
                        "title": "diagram.png",
                        "extensions": {"mediaType": "image/png"},
                        "_links": {"download": "/download/attachments/42/diagram.png"},
                    },
                    {
                        "id": "att2",
                        "title": "notes.txt",
                        "extensions": {"mediaType": "text/plain"},
                        "_links": {"download": "/download/attachments/42/notes.txt?version=1"},
                    },
                ]
            },
            "GET /confluence/download/attachments/42/notes.txt": b"The site id is unique.",
        }
    )

    class Client(ConfluenceClient):
        def __init__(self) -> None:
            super().__init__(DC, transport=httpx.MockTransport(fake))

    monkeypatch.setattr(confluence_agent, "ConfluenceClient", Client)

    async def say(message: str) -> None:
        pass

    result = await confluence_agent.ConfluenceExecutor().fetch_page(
        {
            "uri": "https://wiki.example.com/confluence/spaces/TRA/pages/42/Hello",
            "include_attachments": True,
        },
        say,
    )

    paths = [r.url.path for r in fake.requests]
    assert "/confluence/download/attachments/42/notes.txt" in paths
    assert not any("diagram.png" in p for p in paths)
    assert not any("failed to read" in w for w in result.warnings)
    assert result.source.metadata["space_key"] == "TRA"


async def test_data_center_pages_through_results_without_losing_the_context_path():
    """v1 `_links.next` is relative to `_links.base`. Joined to the origin, as v2
    links are, `/confluence` drops out and page two is a 404 from another app."""
    seen: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        if request.url.params.get("start") == "1":
            return httpx.Response(200, json={"results": [{"id": "att2"}], "_links": {}})
        return httpx.Response(
            200,
            json={
                "results": [{"id": "att1"}],
                "_links": {"next": "/rest/api/content/42/child/attachment?limit=1&start=1"},
            },
        )

    async with ConfluenceClient(DC, transport=httpx.MockTransport(handler)) as cc:
        found = await cc.list_attachments("42")

    assert [a["id"] for a in found] == ["att1", "att2"]
    assert seen[1].url.path == "/confluence/rest/api/content/42/child/attachment"


async def test_a_data_center_attachment_link_to_another_host_is_not_fetched():
    """The link is server-controlled and fetched with the token. Followed
    blindly, a crafted attachment would hand the PAT to whoever it names."""
    fake = FakeConfluence({})
    async with fake.client(DC) as cc:
        with pytest.raises(ConfluenceError, match="cross-origin"):
            await cc.download_attachment("42", "att1", "https://evil.example.net/x")
    assert fake.requests == []


def test_a_data_center_viewpage_link_yields_its_space_and_page():
    assert ConfluenceClient.parse_confluence_uri(
        "https://wiki.example.com/pages/viewpage.action?pageId=42&spaceKey=TRA"
    ) == ("TRA", "42")


# -- writing -----------------------------------------------------------------


async def test_publishing_a_new_page_on_data_center_nests_the_body_and_names_the_space():
    """v1 write bodies are nested and spaces are keys. The v2 shape (flat body,
    `spaceId`) is a 400 there - or, worse, a space-id lookup on an API that
    does not exist."""
    fake = FakeConfluence(
        {
            "GET /confluence/rest/api/content": {"results": []},
            "POST /confluence/rest/api/content": {"id": "77", "version": {"number": 1}},
        }
    )
    async with fake.client(DC) as cc:
        page = await cc.upsert_page("TRA", "PRD", "<p>x</p>", parent_id="929048407")

    assert page["id"] == "77"
    assert fake.requests[0].url.params["spaceKey"] == "TRA"
    assert fake.requests[0].url.params["title"] == "PRD"
    assert fake.sent("POST", "/confluence/rest/api/content") == {
        "type": "page",
        "title": "PRD",
        "space": {"key": "TRA"},
        "body": {"storage": {"value": "<p>x</p>", "representation": "storage"}},
        "ancestors": [{"id": "929048407"}],
    }
    assert not any("/api/v2/" in r.url.path for r in fake.requests)


async def test_republishing_on_data_center_bumps_the_version_and_leaves_the_page_in_place():
    """Regenerating a PRD is the normal case. The version must be current + 1,
    and an update that named no ancestors must not have tried to move it."""
    fake = FakeConfluence(
        {
            "GET /confluence/rest/api/content": {"results": [{"id": "42"}]},
            "GET /confluence/rest/api/content/42": DC_PAGE,
            "PUT /confluence/rest/api/content/42": {"id": "42", "version": {"number": 5}},
        }
    )
    async with fake.client(DC) as cc:
        await cc.upsert_page("TRA", "Hello", "<p>new</p>")

    sent = fake.sent("PUT", "/confluence/rest/api/content/42")
    assert sent["version"]["number"] == 5
    assert sent["space"] == {"key": "TRA"}
    assert sent["body"]["storage"]["value"] == "<p>new</p>"
    assert "ancestors" not in sent


# -- routing -----------------------------------------------------------------


@pytest.mark.parametrize(
    ("cfg", "uri", "routed"),
    [
        (DC, "https://wiki.example.com/confluence/spaces/TRA/pages/42/Hello", True),
        (DC, "https://wiki.example.com/confluence/pages/viewpage.action?pageId=42", True),
        (DC, "https://wiki.example.com/jira/browse/ITB-1", False),
        (DC, "https://elsewhere.example.com/spaces/TRA/pages/42", False),
        (CLOUD, "https://acme.atlassian.net/wiki/spaces/TRA/pages/42", True),
        (CLOUD, "https://acme.atlassian.net/browse/ITB-1", False),
    ],
)
def test_a_page_url_is_routed_to_confluence_only_when_it_lives_under_the_base_url(
    monkeypatch, cfg, uri, routed
):
    """A Data Center URL has no `/wiki/` marker; without the base-URL match it
    would go to the ingestion agent, be fetched anonymously, and on an
    SSO-fronted wiki the login page would be read as a source. A Jira link on
    the same Cloud site stays out."""
    monkeypatch.setattr(pipeline, "settings", lambda: SimpleNamespace(confluence=cfg))
    assert (pipeline.classify(InputRef(uri=uri)) is Modality.CONFLUENCE) is routed
