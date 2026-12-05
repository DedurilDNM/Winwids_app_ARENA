"""Check agents' web search from the server shell, the same way agents call it.

    cd /opt/Winwids_app_ARENA/ai-dev-department/server
    sudo -u "$(stat -c %U data)" .venv/bin/python -m app.websearch "fastapi latest version"

Runs one search for every user who has search keys (or once without keys: DuckDuckGo only)
and prints which service answered, what was skipped and why, and the first results.
Keys are read from the database; nothing secret is printed.
"""
from __future__ import annotations

import asyncio
import sys

from sqlalchemy import func, select

from app.db import SessionLocal
from app.models import SearchKey, User
from app.websearch.search import web_search


async def main(query: str) -> int:
    async with SessionLocal() as db:
        rows = (await db.execute(select(User.id, User.email, func.count(SearchKey.id))
                                 .join(SearchKey, SearchKey.user_id == User.id).group_by(User.id))).all()
    targets = [(uid, name, n) for uid, name, n in rows] or [(None, "(no search keys)", 0)]
    failed = 0
    for uid, name, n in targets:
        out = await web_search(uid, query, max_results=3)
        print(f"\n== {name}: {n} key(s)")
        for t in out.tried:
            print(f"   skipped {t['name'] or t['service']} {t['label']}: {t['error']}")
        if out.ok and out.results:
            print(f"   OK: {out.service_name} answered, {len(out.results)} results")
            for r in out.results:
                print(f"   - {r['title'] or r['url']}\n     {r['url']}")
        else:
            failed += 1
            print("   FAILED: no service returned results")
    return 1 if failed else 0


if __name__ == "__main__":
    q = " ".join(sys.argv[1:]) or "fastapi latest version"
    sys.exit(asyncio.run(main(q)))
