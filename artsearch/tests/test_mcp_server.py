"""
Tests for the MCP server at /mcp (artsearch/mcp_server.py), over HTTP through
the same WSGI router as prod. Qdrant and Jina are mocked via handle_search
and QdrantService.

Tool calls run in the MCP SDK's own threads, which use their own database
connections, hence django_db(transaction=True) wherever a tool touches the DB.
"""

import threading
from unittest.mock import MagicMock, patch

import httpx
import pytest
from django.utils import timezone
from qdrant_client import models

from artsearch import mcp_server
from artsearch.models import RequestSource, SearchLog
from artsearch.src.constants.work_types import SEARCHABLE_WORK_TYPES
from artsearch.src.utils.get_museums import get_museum_slugs

HEADERS = {
    "Content-Type": "application/json",
    "Accept": "application/json, text/event-stream",
}

FORMATTED_RESULT = {
    "title": "Titanernes fald",
    "artist": "Cornelis Cornelisz. van Haarlem",
    "work_types": ["Painting"],
    "thumbnail_url": "https://example.com/smk_KMS1.jpg",
    "production_date": "1588 - 1590",
    "object_number": "KMS1",
    "museum": "Statens Museum for Kunst",
    "museum_slug": "smk",
    "museum_db_id": "abc123",
    "source_url": "https://open.smk.dk/artwork/image/KMS1",
    "api_url": "https://example.com/api",
    "find_similar_query": "smk:KMS1",
    "score": 0.9,
}

SEARCH_RESULT = {
    "results": [FORMATTED_RESULT],
    "header_text": "Search results (125 works)",
    "error_message": None,
    "error_type": None,
    "total_works": 125,
}

COMPACT_RESULT = {
    "title": "Titanernes fald",
    "artist": "Cornelis Cornelisz. van Haarlem",
    "date": "1588 - 1590",
    "museum": "smk",
    "museum_name": "Statens Museum for Kunst",
    "object_number": "KMS1",
    "work_types": ["Painting"],
    "url": "http://testserver/artwork/smk/KMS1/",
    "thumbnail_url": "https://example.com/smk_KMS1.jpg",
}


def django_app(environ, start_response):
    start_response("200 OK", [("Content-Type", "text/plain")])
    return [b"django"]


@pytest.fixture
def client():
    transport = httpx.WSGITransport(app=mcp_server.mcp_router(django_app))
    with httpx.Client(transport=transport, base_url="http://testserver") as c:
        yield c


def rpc(client, method: str, params: dict | None = None) -> dict:
    response = client.post(
        "/mcp",
        headers=HEADERS,
        json={"jsonrpc": "2.0", "id": 1, "method": method, "params": params or {}},
    )
    assert response.status_code == 200, response.text
    return response.json()["result"]


def call_tool(client, name: str, **arguments) -> dict:
    return rpc(client, "tools/call", {"name": name, "arguments": arguments})


def error_text(result: dict) -> str:
    assert result["isError"] is True
    return result["content"][0]["text"]


@pytest.fixture
def mock_search():
    with patch.object(mcp_server, "handle_search", return_value=SEARCH_RESULT) as m:
        yield m


# ---- Transport and routing ----


@pytest.mark.integration
def test_other_paths_go_to_django(client):
    assert client.get("/").text == "django"
    assert client.get("/mcpx").text == "django"


@pytest.mark.integration
def test_get_is_refused(client):
    """A GET would open an endless event stream and block prod's only worker."""
    response = client.get("/mcp")
    assert response.status_code == 405
    assert response.headers["allow"] == "POST"


@pytest.mark.integration
def test_subscriptions_listen_is_refused_not_streamed(client):
    """
    Claude Code opens a `subscriptions/listen` stream on connect (protocol
    2026-07-28). The SDK serves it as a never-ending event stream, which held
    prod's only worker until the gunicorn timeout, so it must be refused, and
    the server must not advertise change notifications.
    """
    version = "2026-07-28"
    meta = {
        "io.modelcontextprotocol/protocolVersion": version,
        "io.modelcontextprotocol/clientInfo": {"name": "test", "version": "1"},
        "io.modelcontextprotocol/clientCapabilities": {},
    }

    def post(method: str, params: dict) -> httpx.Response:
        return client.post(
            "/mcp",
            headers={**HEADERS, "mcp-protocol-version": version, "mcp-method": method},
            json={"jsonrpc": "2.0", "id": 1, "method": method,
                  "params": {**params, "_meta": meta}},
        )

    capabilities = post("server/discover", {}).json()["result"]["capabilities"]
    assert capabilities["tools"]["listChanged"] is False
    assert capabilities["resources"]["subscribe"] is False

    # In a daemon thread, so a regression fails the test instead of hanging it
    responses: list[httpx.Response] = []
    thread = threading.Thread(
        target=lambda: responses.append(
            post("subscriptions/listen", {"notifications": {"toolsListChanged": True}})
        ),
        daemon=True,
    )
    thread.start()
    thread.join(timeout=10)
    assert responses, "subscriptions/listen did not return (endless stream)"
    assert responses[0].json()["error"]["code"] == -32601  # Method not found


@pytest.mark.integration
def test_trailing_slash_is_served_not_redirected(client):
    response = client.post(
        "/mcp/",
        headers=HEADERS,
        json={"jsonrpc": "2.0", "id": 1, "method": "tools/list", "params": {}},
    )
    assert response.status_code == 200
    assert response.json()["result"]["tools"]


@pytest.mark.integration
def test_unknown_host_is_refused(client):
    response = client.post(
        "/mcp", headers={**HEADERS, "Host": "evil.example"}, json={}
    )
    assert response.status_code == 400


# ---- Tool schemas ----


@pytest.mark.integration
def test_tools_list_has_typed_schemas(client):
    tools = {tool["name"]: tool for tool in rpc(client, "tools/list")["tools"]}

    assert set(tools) == {
        "search_artworks",
        "get_artwork",
        "find_similar_artworks",
        "random_artworks",
    }
    for tool in tools.values():
        assert tool["outputSchema"], f"{tool['name']} has no structured output"
        assert tool["annotations"]["readOnlyHint"] is True
        assert "ctx" not in tool["inputSchema"]["properties"]

    search = tools["search_artworks"]["inputSchema"]["properties"]
    assert search["mode"]["enum"] == ["image", "title"]
    museum_enum = search["museums"]["anyOf"][0]["items"]["enum"]
    assert museum_enum == get_museum_slugs()
    work_type_enum = search["work_types"]["anyOf"][0]["items"]["enum"]
    assert set(work_type_enum) == SEARCHABLE_WORK_TYPES
    assert search["limit"]["maximum"] == 24
    assert search["limit"]["default"] == 10


@pytest.mark.integration
def test_invalid_arguments_are_refused_before_searching(client, mock_search):
    assert "louvre" in error_text(
        call_tool(client, "search_artworks", query="x", museums=["louvre"])
    )
    assert error_text(call_tool(client, "search_artworks", query="x", limit=25))
    assert error_text(call_tool(client, "search_artworks", query="   "))
    assert error_text(call_tool(client, "random_artworks", offset=10**9))
    mock_search.assert_not_called()


# ---- search_artworks ----


@pytest.mark.integration
@pytest.mark.django_db(transaction=True)
def test_search_returns_compact_results(client, mock_search):
    result = call_tool(client, "search_artworks", query="  stormy sea  ")

    assert result["isError"] is False
    assert result["structuredContent"] == {
        "total_works": 125,
        "offset": 0,
        "results": [COMPACT_RESULT],
    }
    mock_search.assert_called_once_with(
        offset=0,
        query="stormy sea",
        limit=10,
        museums=None,
        work_types=None,
        search_mode="image",
        year_from=None,
        year_to=None,
    )


@pytest.mark.integration
@pytest.mark.django_db(transaction=True)
def test_thumbnail_url_is_quoted_like_url(client, mock_search):
    """Bucket keys hold the raw object number; both URLs must be usable as given."""
    odd = {
        **FORMATTED_RESULT,
        "museum_slug": "fng",
        "object_number": "A II 841:142/A, B",
        "thumbnail_url": "https://example.com/fng_A II 841:142/A, B.jpg",
    }
    mock_search.return_value = {**SEARCH_RESULT, "results": [odd]}

    result = call_tool(client, "search_artworks", query="woodblock print")

    artwork = result["structuredContent"]["results"][0]
    assert artwork["url"] == "http://testserver/artwork/fng/A%20II%20841:142/A,%20B/"
    assert artwork["thumbnail_url"] == "https://example.com/fng_A%20II%20841:142/A,%20B.jpg"


@pytest.mark.integration
@pytest.mark.django_db(transaction=True)
def test_search_passes_filters_and_swaps_reversed_years(client, mock_search):
    call_tool(
        client,
        "search_artworks",
        query="cholera",
        mode="title",
        museums=["smk", "rma"],
        work_types=["print"],
        year_from=1900,
        year_to=1800,
        limit=24,
        offset=24,
    )

    mock_search.assert_called_once_with(
        offset=24,
        query="cholera",
        limit=24,
        museums=["smk", "rma"],
        work_types=["print"],
        search_mode="title",
        year_from=1800,
        year_to=1900,
    )


@pytest.mark.integration
@pytest.mark.django_db(transaction=True)
def test_search_is_logged_with_source_mcp(client, mock_search):
    call_tool(
        client,
        "search_artworks",
        query="cholera",
        mode="title",
        museums=["smk"],
        year_from=1800,
    )
    # Filters covering everything are logged as empty, as for the API
    call_tool(client, "search_artworks", query="sea", museums=get_museum_slugs())

    logs = list(SearchLog.objects.order_by("id"))
    assert len(logs) == 2
    assert logs[0].source == RequestSource.MCP
    assert logs[0].query == "cholera"
    assert logs[0].search_mode == "title"
    assert logs[0].museums == ["smk"]
    assert logs[0].work_types == []
    assert logs[0].year_from == 1800
    assert logs[1].museums == []


@pytest.mark.integration
@pytest.mark.django_db(transaction=True)
def test_search_error_becomes_tool_error(client, mock_search):
    mock_search.return_value = {
        **SEARCH_RESULT,
        "results": [],
        "error_message": "No artworks found with the inventory number NOPE.",
    }
    result = call_tool(client, "search_artworks", query="NOPE")
    assert "No artworks found" in error_text(result)
    # A failed search doesn't use up the daily cap
    assert not SearchLog.objects.exists()


@pytest.mark.integration
@pytest.mark.django_db(transaction=True)
def test_daily_cap_refuses_search_without_logging_it(client, mock_search):
    with patch.object(mcp_server, "MCP_DAILY_SEARCH_CAP", 2):
        for _ in range(2):
            assert call_tool(client, "search_artworks", query="sea")["isError"] is False
        result = call_tool(client, "search_artworks", query="sea")

    assert "daily limit" in error_text(result)
    assert mock_search.call_count == 2
    assert SearchLog.objects.filter(source=RequestSource.MCP).count() == 2


@pytest.mark.integration
@pytest.mark.django_db(transaction=True)
def test_daily_cap_counts_only_todays_mcp_searches(client, mock_search):
    yesterday = timezone.now() - timezone.timedelta(days=1)
    old = SearchLog.objects.create(query="old", source=RequestSource.MCP)
    SearchLog.objects.filter(id=old.id).update(timestamp=yesterday)
    SearchLog.objects.create(query="from the website", source=RequestSource.WEB)

    with patch.object(mcp_server, "MCP_DAILY_SEARCH_CAP", 1):
        result = call_tool(client, "search_artworks", query="sea")

    assert result["isError"] is False


# ---- Rate limits ----


@pytest.mark.integration
@pytest.mark.django_db(transaction=True)
def test_rate_limit_is_per_ip_and_returns_tool_error(client, mock_search, settings):
    settings.RATELIMIT_ENABLE = True

    def search_from(ip: str) -> dict:
        response = client.post(
            "/mcp",
            headers={**HEADERS, "X-Real-IP": ip},
            json={
                "jsonrpc": "2.0",
                "id": 1,
                "method": "tools/call",
                "params": {"name": "random_artworks", "arguments": {}},
            },
        )
        return response.json()["result"]

    with patch.object(mcp_server, "RATE_LIMITS", ("2/m",)):
        assert search_from("203.0.113.1")["isError"] is False
        assert search_from("203.0.113.1")["isError"] is False
        assert "Rate limit" in error_text(search_from("203.0.113.1"))
        assert search_from("203.0.113.2")["isError"] is False


@pytest.mark.integration
@pytest.mark.django_db(transaction=True)
def test_rate_limited_search_is_not_logged(client, mock_search):
    with patch.object(mcp_server, "is_ratelimited", return_value=True):
        result = call_tool(client, "search_artworks", query="sea")

    assert "Rate limit" in error_text(result)
    mock_search.assert_not_called()
    assert not SearchLog.objects.exists()


# ---- find_similar_artworks and random_artworks ----


@pytest.mark.integration
@pytest.mark.django_db(transaction=True)
def test_find_similar_searches_by_object_number_without_logging(client, mock_search):
    result = call_tool(
        client,
        "find_similar_artworks",
        museum="smk",
        object_number="KKS10208/5",
        work_types=["drawing"],
        limit=5,
    )

    assert result["structuredContent"]["results"] == [COMPACT_RESULT]
    mock_search.assert_called_once_with(
        offset=0,
        query="smk:KKS10208/5",
        limit=5,
        museums=None,
        work_types=["drawing"],
        year_from=None,
        year_to=None,
    )
    assert not SearchLog.objects.exists()


@pytest.mark.integration
@pytest.mark.django_db(transaction=True)
def test_random_returns_seed(client, mock_search):
    given = call_tool(client, "random_artworks", seed="abc", museums=["met"])
    assert given["structuredContent"]["seed"] == "abc"
    assert mock_search.call_args.kwargs["seed"] == "abc"
    assert mock_search.call_args.kwargs["query"] == ""

    generated = call_tool(client, "random_artworks")
    assert generated["structuredContent"]["seed"]
    assert not SearchLog.objects.exists()


# ---- get_artwork ----


@pytest.mark.integration
@pytest.mark.django_db(transaction=True)
def test_get_artwork_returns_details(client):
    payload = {
        "museum": "smk",
        "object_number": "KKS10208/5",
        "museum_db_id": "abc123",
        "title": "Seated man",
        "artists": ["Wilhelm Bendz"],
        "production_date": "1825",
        "work_types": ["drawing"],
    }
    qdrant = MagicMock()
    qdrant.get_items_by_object_number.return_value = [
        models.Record(id=1, payload=payload)
    ]
    with patch.object(mcp_server, "QdrantService", return_value=qdrant):
        result = call_tool(
            client, "get_artwork", museum="smk", object_number=" KKS10208/5 "
        )

    artwork = result["structuredContent"]
    assert artwork["title"] == "Seated man"
    assert artwork["artist"] == "Wilhelm Bendz"
    assert artwork["url"] == "http://testserver/artwork/smk/KKS10208/5/"
    assert artwork["museum_page_url"].startswith("http")
    assert "museum_db_id" not in artwork
    qdrant.get_items_by_object_number.assert_called_once_with(
        object_number="KKS10208/5", object_museum="smk", with_payload=True, limit=1
    )


@pytest.mark.integration
@pytest.mark.django_db(transaction=True)
def test_get_artwork_not_found(client):
    qdrant = MagicMock()
    qdrant.get_items_by_object_number.return_value = []
    with patch.object(mcp_server, "QdrantService", return_value=qdrant):
        result = call_tool(client, "get_artwork", museum="smk", object_number="NOPE")

    assert "No artwork NOPE found" in error_text(result)
