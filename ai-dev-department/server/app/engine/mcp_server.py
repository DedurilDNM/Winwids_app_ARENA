"""The «aidd» MCP server Claude Code gets in every chat: the app's own tools.

- SendFile:   show a file of the project in the chat (a live prototype, an image, a table,
              a document to download).
- Screenshot: look at an HTML page of the project (desktop and phone) - the pictures come
              back to the model.
- WebSearch:  search the web with the user's search services (Tavily, Exa, Brave …) and
              failover between them; DuckDuckGo when none answers (app/websearch).
- Preview:    run a service the agent built (a command listening on $PORT) so the user can open
              and click it from the chat; Screenshot can look at it (app/agents/preview.py).

It runs inside the sandbox next to Claude Code (python3 -I, the standard library only) and
does the work through the server: POST AIDD_URL/<token>/aidd/<tool>. Protocol: MCP over
stdio, one JSON-RPC message per line.
"""

import json
import os
import sys
import urllib.request

URL = os.environ.get("AIDD_URL", "").rstrip("/")
VERSION = "2025-06-18"

TOOLS = [
    {"name": "SendFile",
     "description": "Show a finished file to the user in the chat: an HTML page opens as a live prototype, images "
                    "and PDF are shown, spreadsheets as a table, any file can be downloaded. Use it for deliverables "
                    "(prototypes, documents, reports, screenshots), not for every file you touch. The user does not "
                    "see files you do not send.",
     "inputSchema": {"type": "object", "properties": {
         "path": {"type": "string", "description": "the file, relative to the project folder"},
         "caption": {"type": "string", "description": "one line: what to look at"}}, "required": ["path"]}},
    {"name": "Screenshot",
     "description": "Open an HTML page of the project in a browser and look at it: returns screenshots (desktop "
                    "1440x900 and phone 390x844) as images you can see; they are also saved in screenshots/. Use it "
                    "to check a prototype or a web page you made, fix what looks wrong, and look again. For a "
                    "running service give url (the address Preview returned) instead of path.",
     "inputSchema": {"type": "object", "properties": {
         "path": {"type": "string", "description": "an .html file of the project, e.g. prototype/index.html"},
         "url": {"type": "string", "description": "a page of the running preview: http://127.0.0.1:<port>/..."},
         "viewport": {"type": "string", "enum": ["both", "desktop", "phone"]},
         "full_page": {"type": "boolean", "description": "the whole page (up to 3 screens), not one screen"}}}},
    {"name": "WebSearch",
     "description": "Search the web. Returns titles, URLs, dates and snippets of the top results; then read the "
                    "pages you need with WebFetch. Use it for anything current or that you are not sure of: news, "
                    "versions, prices, docs, errors. Write the query like in a search engine (keywords, the "
                    "product name, the year); for recent news set recency.",
     "inputSchema": {"type": "object", "properties": {
         "query": {"type": "string", "description": "the search query"},
         "max_results": {"type": "integer", "minimum": 1, "maximum": 15, "description": "default 8"},
         "recency": {"type": "string", "enum": ["day", "week", "month", "year"],
                     "description": "only pages from the last day / week / month / year"}},
         "required": ["query"]}},
    {"name": "Preview",
     "description": "Run a service you built (web app with a backend, API with a page, dashboard) on the server so "
                    "the user can open it from the chat and click through it. Give the shell command that starts it "
                    "in the foreground and listens on 127.0.0.1:$PORT (e.g. «python3 app.py», «uvicorn main:app "
                    "--host 127.0.0.1 --port $PORT», «npx vite preview --host 127.0.0.1 --port $PORT»). It "
                    "keeps running after your turn; calling Preview again restarts it. The user opens it under a "
                    "path prefix: use relative URLs in pages and fetch calls (./api/items, not /api/items). A "
                    "static site needs no Preview: SendFile its index.html. Returns the local address and the "
                    "service's first output.",
     "inputSchema": {"type": "object", "properties": {
         "command": {"type": "string", "description": "shell command, foreground, listening on $PORT"},
         "cwd": {"type": "string", "description": "folder of the project to run it in (default: the root)"},
         "path": {"type": "string", "description": "the page to open first, default /"},
         "title": {"type": "string", "description": "a short name for the user"},
         "stop": {"type": "boolean", "description": "stop the running preview instead"}}}},
]


BASH = {"name": "Bash",
        "description": "Run a shell command in your Linux sandbox (a container on a separate VM, root, internet), "
                       "in the project folder (/work). Returns its output and exit code. Install what you need "
                       "(apt-get, pip, npm). For a service that must keep running use Preview instead.",
        "inputSchema": {"type": "object", "properties": {
            "command": {"type": "string", "description": "the bash command"},
            "timeout": {"type": "number", "description": "seconds, default 120, at most 600"}},
            "required": ["command"]}}
if os.environ.get("AIDD_REMOTE_BASH") == "1":
    TOOLS.append(BASH)
NAMES = {t["name"] for t in TOOLS}


def call_server(tool, args):
    req = urllib.request.Request(f"{URL}/aidd/{tool.lower()}", data=json.dumps(args).encode(),
                                 headers={"content-type": "application/json"}, method="POST")
    with urllib.request.urlopen(req, timeout=700 if tool == "Bash" else 180) as resp:
        return json.loads(resp.read() or b"{}")


def handle(msg):
    method, mid = msg.get("method"), msg.get("id")
    if method == "initialize":
        return {"protocolVersion": (msg.get("params") or {}).get("protocolVersion") or VERSION,
                "capabilities": {"tools": {}}, "serverInfo": {"name": "aidd", "version": "1.0"}}
    if method == "tools/list":
        return {"tools": TOOLS}
    if method == "tools/call":
        params = msg.get("params") or {}
        name, args = params.get("name"), params.get("arguments") or {}
        if name not in NAMES:
            return {"content": [{"type": "text", "text": f"unknown tool {name}"}], "isError": True}
        try:
            out = call_server(name, args)
        except Exception as exc:  # the server is not reachable: say so, do not crash
            return {"content": [{"type": "text", "text": f"{name} failed: {exc}"}], "isError": True}
        content = [{"type": "text", "text": out.get("text", "")}]
        content += [{"type": "image", "data": i["data"], "mimeType": i["mime"]} for i in out.get("images", [])]
        return {"content": content, "isError": bool(out.get("is_error"))}
    if method == "ping":
        return {}
    if mid is None:
        return None  # a notification
    raise LookupError(method)


def main():
    for line in sys.stdin:
        line = line.strip()
        if not line:
            continue
        try:
            msg = json.loads(line)
        except ValueError:
            continue
        mid = msg.get("id")
        try:
            result = handle(msg)
            if mid is None:
                continue
            reply = {"jsonrpc": "2.0", "id": mid, "result": result}
        except LookupError as exc:
            reply = {"jsonrpc": "2.0", "id": mid, "error": {"code": -32601, "message": f"no method {exc}"}}
        sys.stdout.write(json.dumps(reply) + "\n")
        sys.stdout.flush()


if __name__ == "__main__":
    main()
