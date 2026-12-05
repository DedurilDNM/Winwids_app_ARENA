"""Live previews of services the agents built (app/agents/preview.py): the link the user clicks.

GET  /api/chats/{id}/app-status            -> {running, title, path, command} or {none: true}
POST /api/chats/{id}/app-link              -> {url, title}: starts the saved service when it is not running
POST /api/chats/{id}/app-stop              -> {stopped}
ANY  /api/chats/{id}/app/{user}/{exp}/{sig}/{path}  -> the running service, through this server

The link is signed (PREVIEW_LINK_HOURS) and needs no login, so it opens in a new tab or on a phone.
What the service sends runs in its own sandbox (CSP sandbox without allow-same-origin: an opaque
origin), so its scripts can never reach the app or the user's session. The service sees requests
without the app's cookies or authorization. The prefix is not the service's root, so absolute paths
in its pages (href="/x", url(/x), fetch("/api")) are rewritten to the prefix, and a small script
adds storage the sandbox lacks (localStorage, cookies in memory).
"""

from __future__ import annotations

import hashlib
import hmac
import re
import time
from typing import Annotated

import httpx
from fastapi import APIRouter, Depends, HTTPException, Request, status
from fastapi.responses import HTMLResponse, Response, StreamingResponse
from sqlalchemy.ext.asyncio import AsyncSession

from app.agents import preview as pv
from app.config import get_settings
from app.deps import get_current_user, get_db
from app.models import Chat, User

router = APIRouter(prefix="/api/chats", tags=["previews"])

SANDBOX = "sandbox allow-scripts allow-forms allow-modals allow-popups allow-popups-to-escape-sandbox allow-downloads"
HOP = {"connection", "keep-alive", "proxy-authenticate", "proxy-authorization", "te", "trailer", "trailers",
       "transfer-encoding", "upgrade", "host", "content-length", "accept-encoding", "cookie", "authorization",
       "origin", "referer"}
DROP_OUT = {"connection", "keep-alive", "transfer-encoding", "content-length", "content-encoding",
            "content-security-policy", "content-security-policy-report-only", "x-frame-options",
            "strict-transport-security", "set-cookie", "access-control-allow-origin",
            "access-control-allow-credentials", "location"}
MAX_REWRITE = 8_000_000


def _sign(user_id: int, chat_id: int, exp: int) -> str:
    key = (get_settings().JWT_SECRET or "aidd").encode()
    return hmac.new(key, f"app|{user_id}|{chat_id}|{exp}".encode(), hashlib.sha256).hexdigest()[:40]


def link_for(user_id: int, chat_id: int, path: str = "/") -> str:
    exp = int(time.time()) + 3600 * int(get_settings().PREVIEW_LINK_HOURS)
    return f"/api/chats/{chat_id}/app/{user_id}/{exp}/{_sign(user_id, chat_id, exp)}/{path.lstrip('/')}"


async def _own(db: AsyncSession, user: User, chat_id: int) -> Chat:
    chat = await db.get(Chat, chat_id)
    if chat is None or chat.user_id != user.id:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Chat not found")
    return chat


@router.get("/{chat_id}/app-status")
async def app_status(chat_id: int, user: Annotated[User, Depends(get_current_user)],
                     db: Annotated[AsyncSession, Depends(get_db)]) -> dict:
    return pv.status(await _own(db, user, chat_id))


@router.post("/{chat_id}/app-link")
async def app_link(chat_id: int, user: Annotated[User, Depends(get_current_user)],
                   db: Annotated[AsyncSession, Depends(get_db)]) -> dict:
    chat = await _own(db, user, chat_id)
    try:
        p = await pv.ensure_chat(chat)
    except pv.PreviewError as exc:
        raise HTTPException(status.HTTP_502_BAD_GATEWAY, f"The service did not start: {str(exc)[:600]}") from None
    if p is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "This chat has no running service")
    return {"url": link_for(user.id, chat.id, p.path), "title": p.title, "expires_in": 3600 * get_settings().PREVIEW_LINK_HOURS}


@router.post("/{chat_id}/app-stop")
async def app_stop(chat_id: int, user: Annotated[User, Depends(get_current_user)],
                   db: Annotated[AsyncSession, Depends(get_db)]) -> dict:
    chat = await _own(db, user, chat_id)
    return {"stopped": await pv.stop(pv.key_for(chat.workspace, chat.id))}


# ------------------------------------------------------------------ the proxy

def shim(prefix: str) -> str:
    """Runs first in every proxied page: absolute paths go under the prefix; storage works in the sandbox."""
    p = prefix.replace("\\", "\\\\").replace('"', '\\"')
    return ("<script>(function(){var P=\"" + p + "\";"
            "function fx(u){if(typeof u!=='string')return u;if(u.charAt(0)==='/'&&u.charAt(1)!=='/'&&u.indexOf(P)!==0)"
            "return P+u.slice(1);var o=location.protocol+'//'+location.host+'/';if(u.indexOf(o)===0&&u.indexOf(o+P.slice(1))!==0)"
            "return P+u.slice(o.length);return u}"
            "var F=window.fetch;if(F)window.fetch=function(i,o){try{if(typeof i==='string')i=fx(i);"
            "else if(i&&i.url&&!(i.url.indexOf(location.protocol+'//'+location.host+P)===0)&&i.url.indexOf(location.protocol+'//'+location.host+'/')===0)"
            "i=new Request(fx(i.url),i)}catch(e){}return F.call(this,i,o)};"
            "var X=XMLHttpRequest.prototype.open;XMLHttpRequest.prototype.open=function(m,u){arguments[1]=fx(u);return X.apply(this,arguments)};"
            "if(window.EventSource){var E=window.EventSource;window.EventSource=function(u,c){return new E(fx(u),c)};window.EventSource.prototype=E.prototype}"
            "function M(){var d={};return{getItem:function(k){return Object.prototype.hasOwnProperty.call(d,k)?d[k]:null},"
            "setItem:function(k,v){d[k]=String(v)},removeItem:function(k){delete d[k]},clear:function(){d={}},"
            "key:function(i){return Object.keys(d)[i]||null},get length(){return Object.keys(d).length}}}"
            "['localStorage','sessionStorage'].forEach(function(n){try{window[n].getItem('x')}catch(e){try{"
            "Object.defineProperty(window,n,{value:M(),configurable:true})}catch(e2){}}});"
            "try{document.cookie}catch(e){var c={};try{Object.defineProperty(document,'cookie',{configurable:true,"
            "get:function(){return Object.keys(c).map(function(k){return k+'='+c[k]}).join('; ')},"
            "set:function(v){var kv=String(v).split(';')[0],i=kv.indexOf('=');if(i>0)c[kv.slice(0,i).trim()]=kv.slice(i+1)}})}catch(e2){}}"
            "})();</script>")


_ATTR = re.compile(r"""(\s(?:src|href|action|poster|data|formaction)\s*=\s*["']?)/(?!/)""", re.I)
_CSS_URL = re.compile(r"""(url\(\s*["']?)/(?!/)""", re.I)
_IMPORT = re.compile(r"""(@import\s+["'])/(?!/)""", re.I)
_META_CSP = re.compile(r"""<meta[^>]+http-equiv\s*=\s*["']?content-security-policy[^>]*>""", re.I)


def rewrite_html(text: str, prefix: str) -> str:
    text = _META_CSP.sub("", text)
    text = _ATTR.sub(lambda m: m.group(1) + prefix, text)
    text = _CSS_URL.sub(lambda m: m.group(1) + prefix, text)
    tag = shim(prefix)
    head = re.search(r"<head[^>]*>", text, re.I)
    if head:
        return text[:head.end()] + tag + text[head.end():]
    html = re.search(r"<html[^>]*>", text, re.I)
    if html:
        return text[:html.end()] + tag + text[html.end():]
    return tag + text


def rewrite_css(text: str, prefix: str) -> str:
    return _IMPORT.sub(lambda m: m.group(1) + prefix, _CSS_URL.sub(lambda m: m.group(1) + prefix, text))


def _location(value: str, prefix: str, port: int) -> str:
    for origin in (f"http://127.0.0.1:{port}/", f"http://localhost:{port}/"):
        if value.startswith(origin):
            return prefix + value[len(origin):]
    if value.startswith("/") and not value.startswith("//"):
        return prefix + value[1:]
    return value


def _cookie(value: str, prefix_root: str) -> str:
    """The service's cookie, kept to its own previews' path (never the app's)."""
    parts = [x.strip() for x in value.split(";")]
    parts = [x for x in parts if not x.lower().startswith(("path=", "domain="))]
    return "; ".join(parts + [f"Path={prefix_root}"])


def _page(title: str, text: str, code: int) -> HTMLResponse:
    from html import escape

    body = (f"<!doctype html><meta charset=utf-8><meta name=viewport content='width=device-width'><title>{escape(title)}</title>"
            "<body style='font:15px system-ui;background:#1a1915;color:#e8e6df;display:grid;place-items:center;min-height:90vh'>"
            f"<div style='max-width:560px;padding:24px'><h2 style='font-weight:600'>{escape(title)}</h2>"
            f"<pre style='white-space:pre-wrap;color:#a8a59b'>{escape(text)}</pre></div>")
    return HTMLResponse(body, status_code=code, headers={"Content-Security-Policy": SANDBOX, "Cache-Control": "no-store"})


def _cors(request: Request) -> dict:
    return {"Access-Control-Allow-Origin": "*", "Access-Control-Allow-Methods": "GET, POST, PUT, PATCH, DELETE, OPTIONS",
            "Access-Control-Allow-Headers": request.headers.get("access-control-request-headers") or "*",
            "Access-Control-Max-Age": "600"}


_CLIENTS: dict[int, httpx.AsyncClient] = {}


def _client() -> httpx.AsyncClient:
    """One connection pool per event loop (the server has one; tests start several)."""
    import asyncio

    loop = id(asyncio.get_running_loop())
    client = _CLIENTS.get(loop)
    if client is None or client.is_closed:
        client = _CLIENTS[loop] = httpx.AsyncClient(timeout=httpx.Timeout(120, connect=10), follow_redirects=False,
                                                    trust_env=False)
    return client


@router.api_route("/{chat_id}/app/{user_id}/{exp}/{sig}/{path:path}",
                  methods=["GET", "POST", "PUT", "PATCH", "DELETE", "OPTIONS", "HEAD"], include_in_schema=False)
async def app_proxy(chat_id: int, user_id: int, exp: int, sig: str, path: str, request: Request,
                    db: Annotated[AsyncSession, Depends(get_db)]) -> Response:
    if exp < time.time() or not hmac.compare_digest(sig, _sign(user_id, chat_id, exp)):
        return _page("Ссылка устарела", "Откройте превью ещё раз из чата AIDD.", 403)
    chat = await db.get(Chat, chat_id)
    if chat is None or chat.user_id != user_id:
        return _page("Нет такого превью", "", 404)
    if request.method == "OPTIONS":  # the sandboxed page is another origin: its fetch asks first
        return Response(status_code=204, headers=_cors(request))
    try:
        p = await pv.ensure_chat(chat)
    except pv.PreviewError as exc:
        return _page("Сервис не запустился", str(exc)[:3000], 502)
    if p is None:
        return _page("Превью не запущено", "В этом чате сервис ещё не запускали.", 404)
    pv.touch(p)
    prefix_root = f"/api/chats/{chat_id}/app/"
    prefix = f"{prefix_root}{user_id}/{exp}/{sig}/"
    url = p.local_url + path + (f"?{request.url.query}" if request.url.query else "")
    headers = {k: v for k, v in request.headers.items() if k.lower() not in HOP and not k.lower().startswith("x-forwarded")}
    headers["accept-encoding"] = "identity"
    client = _client()
    try:
        upstream = await client.send(client.build_request(request.method, url, headers=headers,
                                                          content=await request.body()), stream=True)
    except httpx.HTTPError as exc:
        return _page("Сервис не отвечает", f"{type(exc).__name__}. Последний вывод сервиса:\n{p.tail(30)}", 502)
    out = {k: v for k, v in upstream.headers.items() if k.lower() not in DROP_OUT}
    out.update({"Content-Security-Policy": SANDBOX, "Access-Control-Allow-Origin": "*",
                "X-Content-Type-Options": "nosniff", "Referrer-Policy": "no-referrer", "Cache-Control": "no-store"})
    if "location" in upstream.headers:
        out["Location"] = _location(upstream.headers["location"], prefix, p.port)
    cookies = [_cookie(v, prefix_root) for k, v in upstream.headers.multi_items() if k.lower() == "set-cookie"]
    kind = upstream.headers.get("content-type", "").lower()
    if request.method != "HEAD" and ("text/html" in kind or "text/css" in kind):
        try:
            raw = b""
            async for chunk in upstream.aiter_bytes():
                raw += chunk
                if len(raw) > MAX_REWRITE:
                    break
        finally:
            await upstream.aclose()
        charset = (re.search(r"charset=([\w-]+)", kind) or [None, "utf-8"])[1]
        try:
            text = raw.decode(charset, "replace")
        except LookupError:
            text = raw.decode("utf-8", "replace")
        text = rewrite_html(text, prefix) if "text/html" in kind else rewrite_css(text, prefix)
        out.pop("content-type", None)
        resp = Response(text.encode("utf-8"), status_code=upstream.status_code, headers=out,
                        media_type=("text/html" if "text/html" in kind else "text/css") + "; charset=utf-8")
    else:
        async def body():
            try:
                async for chunk in upstream.aiter_raw():
                    yield chunk
            finally:
                await upstream.aclose()

        resp = StreamingResponse(body(), status_code=upstream.status_code, headers=out)
    for c in cookies:
        resp.headers.append("set-cookie", c)
    return resp
