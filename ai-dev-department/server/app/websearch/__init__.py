"""Web search for the agents: the user's search services with failover, DuckDuckGo last.

- services.py: the catalogue (Tavily, Exa, Brave, LangSearch, Firecrawl, Serper, SearXNG) and
  one small adapter per service, plus the DuckDuckGo fallback (no key);
- search.py: one search = the keys in the catalogue's order, the next one when a key is out of
  quota, refused or not answering; the keys' state is kept in the search_keys table.

The agents call it through the WebSearch tool: the «aidd» MCP server of Claude Code
(app/engine/mcp_server.py) and the built-in engine's tool (app/agents/tools.py).
"""
