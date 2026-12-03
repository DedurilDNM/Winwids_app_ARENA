"""The web clients are served by the API: the main one at /app/, the classic one at /classic/,
both with strict security headers."""

from __future__ import annotations

from fastapi.testclient import TestClient

from app.main import app


def test_web_app_served_with_security_headers() -> None:
    with TestClient(app) as client:
        res = client.get("/app/")
        assert res.status_code == 200
        assert "<title>AIDD</title>" in res.text
        csp = res.headers["content-security-policy"]
        assert "script-src 'self';" in csp  # no inline or foreign scripts
        assert "style-src 'self' 'unsafe-inline'" in csp and "font-src 'self';" in csp  # own fonts, inline styles (the mascot)
        assert res.headers["referrer-policy"] == "no-referrer"
        assert res.headers["cache-control"] == "no-cache"
        for asset in ("js/app.js", "js/api.js", "js/i18n.js", "js/mascot.js", "css/app.css", "css/mobile.css",
                      "manifest.webmanifest", "sw.js", "icon.svg", "icon-192.png", "fonts/geist-latin-wght-normal.woff2"):
            assert client.get(f"/app/{asset}").status_code == 200, asset

        old = client.get("/classic/")
        assert old.status_code == 200 and "<title>AIDD</title>" in old.text
        csp = old.headers["content-security-policy"]
        assert "script-src 'self'" in csp and "unsafe-inline" not in csp
        assert "font-src 'self' https://fonts.gstatic.com" in csp
        assert "http://127.0.0.1:6080" in csp  # noVNC iframe origin
        for asset in ("js/app.js", "js/api.js", "css/app.css", "manifest.webmanifest", "sw.js", "icon.svg"):
            assert client.get(f"/classic/{asset}").status_code == 200, asset


def test_root_redirects_browsers_but_not_api_clients() -> None:
    with TestClient(app) as client:
        res = client.get("/", headers={"accept": "text/html"}, follow_redirects=False)
        assert res.status_code == 307 and res.headers["location"] == "/app/"
        assert client.get("/", headers={"accept": "application/json"}).json()["docs"] == "/docs"
        res = client.get("/app", follow_redirects=False)
        assert res.status_code == 307 and res.headers["location"] == "/app/"
        res = client.get("/classic", follow_redirects=False)
        assert res.status_code == 307 and res.headers["location"] == "/classic/"


def test_api_routes_have_no_web_csp() -> None:
    with TestClient(app) as client:
        assert "content-security-policy" not in client.get("/health").headers


def test_code_addresses_carry_the_build_version():
    """A new build has new addresses for its code, so a cache on the way (browser, CDN)
    cannot serve old code after an update; every module imports the same versioned URLs."""
    import re

    from fastapi.testclient import TestClient

    from app.main import app

    with TestClient(app) as client:
        page = client.get("/app/").text
        v = re.search(r'src="js/app\.js\?v=([0-9a-f]{10})"', page).group(1)
        for ref in ('href="css/app.css', 'href="css/mobile.css', 'src="js/sprite.js', 'src="js/mascot.js'):
            assert f'{ref}?v={v}"' in page, ref
        view = client.get(f"/app/js/views/session.js?v={v}")
        assert view.status_code == 200 and view.headers["cache-control"] == "no-cache"
        assert f'from "../api.js?v={v}"' in view.text and f'from "../composer.js?v={v}"' in view.text
        assert not re.search(r'from "\.{1,2}/[^"?]+\.js"', view.text)
        assert "?v=" not in client.get("/app/sw.js").text
        old = client.get("/classic/").text
        w = re.search(r'src="js/app\.js\?v=([0-9a-f]{10})"', old).group(1)
        assert f'from "../api.js?v={w}"' in client.get(f"/classic/js/views/chat.js?v={w}").text


def test_the_desktop_app_download(tmp_path, monkeypatch):
    """A build of the desktop app made on the server is offered for download; nothing else is."""
    from app.config import get_settings

    monkeypatch.setattr(get_settings(), "DOWNLOADS_ROOT", tmp_path)
    with TestClient(app) as client:
        assert client.get("/api/downloads").json() == []
        assert client.get("/download/AIDD-Windows.zip").status_code == 404
        (tmp_path / "AIDD-Windows.zip").write_bytes(b"PK zip")
        (tmp_path / "AIDD-Windows.tmp.zip").write_bytes(b"half")  # a build in progress
        (tmp_path / "notes.txt").write_text("x")
        assert client.get("/api/downloads").json() == [{"name": "AIDD-Windows.zip", "size": 6, "url": "/download/AIDD-Windows.zip"}]
        res = client.get("/download/AIDD-Windows.zip")
        assert res.status_code == 200 and res.content == b"PK zip" and "attachment" in res.headers["content-disposition"]
        assert client.get("/download/notes.txt").status_code == 404
        (tmp_path / "AIDD.apk").write_bytes(b"PK apk")
        apk = client.get("/download/AIDD.apk")
        assert apk.status_code == 200 and apk.headers["content-type"] == "application/vnd.android.package-archive"
        assert [d["name"] for d in client.get("/api/downloads").json()] == ["AIDD-Windows.zip", "AIDD.apk"]
        assert client.get("/download/..%2Fapp.db").status_code == 404


def test_a_too_long_message_says_so():
    """A message over the limit gets a clear answer (attach it as a file), not «prompt is required»."""
    with TestClient(app) as client:
        token = client.post("/api/auth/login", json={"email": "admin@local", "password": "admin-test-pass"}).json()["access_token"]
        client.headers["Authorization"] = f"Bearer {token}"
        r = client.post("/api/chats", json={"prompt": "x" * 50_001})
        assert r.status_code == 413 and "attach the text as a file" in r.json()["detail"]
        assert client.post("/api/chats", json={"prompt": "  "}).status_code == 422
        assert client.post("/api/chats", content=b"not json", headers={"content-type": "application/json"}).status_code == 422
