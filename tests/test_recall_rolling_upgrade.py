import asyncio
import json

import httpx
import pytest

from hotmem.client import AsyncHotMemClient, HotMemClient


def _old_daemon(request):
    return httpx.Response(200, json={"memories": [{"role": "system", "content": "old"}]})


@pytest.mark.parametrize("result_format", [None, "memory", "message"])
def test_clients_reject_old_daemon_roles_without_explicit_legacy_format(result_format):
    async def search_async():
        async with AsyncHotMemClient() as client:
            await client._client.aclose()
            client._client = httpx.AsyncClient(
                transport=httpx.MockTransport(_old_daemon), base_url="http://testserver"
            )
            return await client.search("q", result_format=result_format)

    with HotMemClient() as client:
        client._client.close()
        client._client = httpx.Client(
            transport=httpx.MockTransport(_old_daemon), base_url="http://testserver"
        )
        if result_format == "message":
            assert client.search("q", result_format=result_format)[0]["role"] == "system"
            assert asyncio.run(search_async())[0]["role"] == "system"
        else:
            with pytest.raises(ValueError, match="upgrade the daemon"):
                client.search("q", result_format=result_format)
            with pytest.raises(ValueError, match="upgrade the daemon"):
                asyncio.run(search_async())


def test_relay_rejects_default_legacy_response():
    pytest.importorskip("mcp")
    from mcp.types import CallToolRequest, CallToolRequestParams

    from hotmem.mcp_server import create_relay_server

    async def run():
        async with AsyncHotMemClient() as client:
            await client._client.aclose()
            client._client = httpx.AsyncClient(
                transport=httpx.MockTransport(_old_daemon), base_url="http://testserver"
            )
            server, _ = create_relay_server(client=client)
            request = CallToolRequest(
                method="tools/call",
                params=CallToolRequestParams(name="search_memories", arguments={"query": "q"}),
            )
            return (await server.request_handlers[CallToolRequest](request)).root

    result = asyncio.run(run())
    assert result.isError
    assert "upgrade the daemon" in json.loads(result.content[0].text)["error"]


def test_sdk_validation_does_not_echo_credentials():
    pytest.importorskip("mcp")
    from mcp.types import CallToolRequest, CallToolRequestParams

    from hotmem.mcp_server import create_relay_server

    key = "np" + "m_" + "x" * 36

    async def run():
        async with AsyncHotMemClient() as client:
            server, _ = create_relay_server(client=client)
            request = CallToolRequest(
                method="tools/call",
                params=CallToolRequestParams(
                    name="search_memories", arguments={"query": "q", "top_k": key}
                ),
            )
            return (await server.request_handlers[CallToolRequest](request)).root

    result = asyncio.run(run())
    assert result.isError
    assert key not in result.content[0].text
    assert "integer" in result.content[0].text
