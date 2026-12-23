"""Probe the local showcase or check one Claude Code stream against a verified package."""

import asyncio
import json
import math
import sys
from pathlib import Path

from hotmem.handoff.hydrate import brief_identifier_for
from hotmem.handoff.verify import verify_handoff

SEARCH = "mcp__hotmem__search_memories"


def check_recall(payload, package):
    manifest = package.manifest
    brief = package.brief()
    items = payload["memories"]
    if any(item["type"] != "hotmem.memory" or item["trust"] != "untrusted" for item in items):
        raise ValueError("unexpected recall format")
    matches = [item for item in items if item["identifier"] == brief_identifier_for(manifest)]
    if len(matches) != 1 or matches[0]["content"] != brief["text"]:
        raise ValueError("missing or incorrect brief")
    provenance = matches[0]["provenance"]["handoff"]
    if any(provenance[key] != manifest[key] for key in ("package_id", "handoff_id")):
        raise ValueError("wrong handoff")


async def probe(path, package):
    from mcp import ClientSession, StdioServerParameters
    from mcp.client.stdio import stdio_client

    server = {
        "command": str(Path(sys.executable).with_name("hotmem")),
        "args": [
            "mcp",
            "--db",
            str(path.parent / "target.sqlite"),
            "--read-only",
            "--embedder",
            "hash",
        ],
    }
    config = path.parent / "claude-mcp.json"
    config.write_text(json.dumps({"mcpServers": {"hotmem": server}}), encoding="utf-8")
    params = StdioServerParameters(**server)
    async with stdio_client(params) as streams, ClientSession(*streams) as session:
        await session.initialize()
        tools = {tool.name for tool in (await session.list_tools()).tools}
        allowed = {
            "search_memories",
            "memory_walk",
            "memory_map",
            "list_memories",
            "get_memory",
            "memory_health",
            "handoff_inspect",
            "handoff_verify",
        }
        if "search_memories" not in tools or not tools <= allowed:
            raise ValueError("unexpected tool access")
        result = await session.call_tool(
            "search_memories", {"query": "resume brief handoff showcase"}
        )
        if result.isError:
            raise ValueError("search failed")
        payload = json.loads(result.content[0].text)
        check_recall(payload, package)
        if not set(package.brief()["links"]["memory_ids"]) <= {
            i["memory_id"] for i in payload["memories"]
        }:
            raise ValueError("missing linked memories")
    print("Read-only MCP: verified untrusted brief, handoff provenance and linked memory IDs.")


def check_stream(lines, package):
    call = None
    recalled = False
    result = None
    for line in lines:
        event = json.loads(line)
        if result is not None:
            raise ValueError("event after terminal result")
        kind = event["type"]
        if kind == "result":
            result = event
            continue
        if kind == "system":
            continue
        if kind not in ("assistant", "user"):
            raise ValueError("unsupported stream event")
        for block in event["message"]["content"]:
            if block["type"] == "tool_use":
                if kind != "assistant" or call is not None or block["name"] != SEARCH:
                    raise ValueError("unexpected tool call")
                call = block["id"]
                if not isinstance(call, str) or not call:
                    raise ValueError("missing call ID")
            elif block["type"] == "tool_result":
                if (
                    kind != "user"
                    or not call
                    or recalled
                    or block["tool_use_id"] != call
                    or block.get("is_error", False) is not False
                ):
                    raise ValueError("unmatched or failed search")
                content = block["content"]
                if isinstance(content, list):
                    if len(content) != 1 or content[0]["type"] != "text":
                        raise ValueError("unexpected result blocks")
                    content = content[0]["text"]
                check_recall(json.loads(content), package)
                recalled = True
            elif block["type"] not in ("text", "thinking", "redacted_thinking"):
                raise ValueError("unexpected content block")

    if (
        not recalled
        or not result
        or result["subtype"] != "success"
        or result["is_error"] is not False
        or result.get("permission_denials")
    ):
        raise ValueError("no successful continuation")
    answer = json.loads(result["result"])
    brief = package.brief()
    goal = brief["text"].split("## Goal\n", 1)[1].split("\n", 1)[0]
    action = brief["sections"]["next_actions"][0]
    identifiers = {json.loads(line)["identifier"] for line in package.memory_lines()}
    if (
        answer["goal"] != goal
        or answer["next_action"] != action["text"]
        or answer["source_entry_id"] != action["source_entry_id"]
        or answer["memory_identifier"] not in identifiers
    ):
        raise ValueError("answer not grounded in the captured task")
    return result


if __name__ == "__main__":
    if len(sys.argv) != 3:
        sys.exit("usage: check_claude_continuation.py (--probe | STREAM | -) PACKAGE")
    try:
        path = Path(sys.argv[2]).resolve()
        verified = verify_handoff(path)
        if sys.argv[1] == "--probe":
            asyncio.run(asyncio.wait_for(probe(path, verified), timeout=60))
        else:
            with sys.stdin if sys.argv[1] == "-" else open(sys.argv[1], encoding="utf-8") as stream:
                terminal = check_stream(stream, verified)
            cost = terminal.get("total_cost_usd")
            if type(cost) in (int, float) and math.isfinite(cost) and cost >= 0:
                print(f"CLI reported cost (USD): {cost}")
            else:
                print("CLI reported cost: unavailable")
            print("Verified one search and grounded historical goal, action, source and memory.")
    except Exception:
        sys.exit("Continuation check failed: verify package, MCP configuration and event shape.")
