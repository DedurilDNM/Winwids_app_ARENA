#!/usr/bin/env python3
"""AIDD sandbox agent: runs as root on a sandbox VM (sbxNN), stdlib only.

AIDD reaches it through the VM's private Instabox port (Bearer token) and a shared secret header. Each
sandbox is a Docker container `aidd-<box>` with the project in /work (= /srv/aidd/<box> on the VM);
it is removed when the task ends. The VM itself keeps no secret but this agent's own.

Endpoints (all need `X-Aidd-Secret`):
  GET    /health                              {"ok", "version", "image", "boxes", "load", "mem_free_mb"}
  POST   /box/<id>                            create the container {"memory": "3g"}  (idempotent)
  DELETE /box/<id>                            remove it and its files
  PUT    /box/<id>/files                      tar body -> /work; header X-Delete: JSON list of paths to remove
  GET    /box/<id>/changes?since=<t>          tar of files changed after t + __aidd_index__.json (all paths)
  POST   /box/<id>/jobs                       run a command {"cmd", "timeout", "env"} -> {"job", "started"}
  GET    /box/<id>/jobs/<job>?wait=<s>        {"done", "code", "out", "timed_out"} (long poll, <= 15 s)
  POST   /box/<id>/services/<name>            start a service {"cmd", "cwd", "port"} in the background
  GET    /box/<id>/services/<name>            {"alive", "ready", "tail"}
  DELETE /box/<id>/services/<name>            stop it
  *      /box/<id>/port/<port>/<path>         HTTP proxy to the service on <port> inside the container
Instabox's proxy cuts a request that has no first byte in ~20 s, hence the jobs + long poll.
"""
import http.client
import io
import json
import os
import re
import shlex
import shutil
import socket
import subprocess
import tarfile
import threading
import time
import uuid
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, urlsplit

VERSION = "1"
PORT = int(os.environ.get("AIDD_AGENT_PORT", "7070"))
SECRET = open(os.environ.get("AIDD_SECRET_FILE", "/etc/aidd-agent/secret")).read().strip()
ROOT = os.environ.get("AIDD_ROOT", "/srv/aidd")
IMAGE = os.environ.get("AIDD_IMAGE", "aidd-sandbox:latest")
SKIP = {".git", ".aidd-snapshots", ".home", "node_modules", ".venv", "venv", "__pycache__", ".cache",
        ".pytest_cache", ".next", ".mypy_cache", ".ruff_cache", ".gradle", ".turbo"}
MAX_OUT = 400_000
FWD = 10000  # a service on <port> is reached through a relay on <port + FWD> (it may listen on 127.0.0.1 only)
ID = re.compile(r"^[a-z0-9][a-z0-9-]{0,40}$")

JOBS = {}
LOCK = threading.Lock()


def sh(argv, timeout=120, data=None):
    p = subprocess.run(argv, input=data, capture_output=True, timeout=timeout)
    return p.returncode, (p.stdout + p.stderr).decode("utf-8", "replace")


def name(box):
    return f"aidd-{box}"


def work(box):
    return os.path.join(ROOT, box)


def running(box):
    code, out = sh(["docker", "inspect", "-f", "{{.State.Running}}", name(box)], 30)
    return code == 0 and out.strip() == "true"


def box_ip(box):
    code, out = sh(["docker", "inspect", "-f", "{{range .NetworkSettings.Networks}}{{.IPAddress}}{{end}}",
                    name(box)], 30)
    return out.strip() if code == 0 else ""


def image_ready():
    return sh(["docker", "image", "inspect", IMAGE], 30)[0] == 0


def create(box, memory):
    os.makedirs(work(box), exist_ok=True)
    if running(box):
        return
    sh(["docker", "rm", "-f", name(box)], 60)
    code, out = sh(["docker", "run", "-d", "--name", name(box), "--hostname", "sandbox", "--init",
                    "-v", f"{work(box)}:/work", "-w", "/work", "--memory", memory, "--pids-limit", "4096",
                    "--label", "aidd=1", "-e", "HOME=/root", "-e", "CI=1", IMAGE, "sleep", "infinity"], 300)
    if code != 0:
        raise RuntimeError(f"docker run: {out[-500:]}")


def remove(box):
    sh(["docker", "rm", "-f", name(box)], 120)
    shutil.rmtree(work(box), ignore_errors=True)


def safe_rel(rel):
    rel = os.path.normpath(rel.lstrip("/"))
    if rel.startswith("..") or rel in ("", "."):
        raise ValueError(rel)
    return rel


def put_files(box, body, deletes):
    root = work(box)
    for rel in deletes:
        p = os.path.join(root, safe_rel(rel))
        if os.path.islink(p) or os.path.isfile(p):
            os.unlink(p)
    if body:
        with tarfile.open(fileobj=io.BytesIO(body), mode="r:*") as tf:
            for m in tf.getmembers():
                rel = safe_rel(m.name)
                dst = os.path.join(root, rel)
                if m.isdir():
                    os.makedirs(dst, exist_ok=True)
                    continue
                os.makedirs(os.path.dirname(dst), exist_ok=True)
                if os.path.islink(dst) or os.path.isfile(dst):
                    os.unlink(dst)
                elif os.path.isdir(dst):
                    shutil.rmtree(dst)
                if m.issym():
                    os.symlink(m.linkname, dst)
                elif m.isfile():
                    with tf.extractfile(m) as src, open(dst, "wb") as out:
                        shutil.copyfileobj(src, out)
                    os.chmod(dst, m.mode & 0o777 or 0o644)
                    os.utime(dst, (m.mtime, m.mtime))


def changes(box, since):
    root = work(box)
    buf = io.BytesIO()
    files = []
    with tarfile.open(fileobj=buf, mode="w:gz", compresslevel=3) as tf:
        for d, dirs, names in os.walk(root):
            dirs[:] = [x for x in dirs if x not in SKIP and not os.path.islink(os.path.join(d, x))]
            for n in names:
                p = os.path.join(d, n)
                rel = os.path.relpath(p, root)
                try:
                    st = os.lstat(p)
                except OSError:
                    continue
                if not (os.path.isfile(p) or os.path.islink(p)):
                    continue
                files.append(rel)
                if max(st.st_mtime, st.st_ctime) > since and st.st_size < 200_000_000:
                    tf.add(p, arcname=rel, recursive=False)
        idx = json.dumps({"files": files, "now": time.time()}).encode()
        info = tarfile.TarInfo("__aidd_index__.json")
        info.size = len(idx)
        tf.addfile(info, io.BytesIO(idx))
    return buf.getvalue()


def env_args(env):
    out = []
    for k, v in (env or {}).items():
        if re.match(r"^[A-Za-z_][A-Za-z0-9_]*$", str(k)):
            out += ["-e", f"{k}={v}"]
    return out


def start_job(box, cmd, timeout, env):
    job = uuid.uuid4().hex[:12]
    rec = {"done": False, "code": None, "out": b"", "timed_out": False, "t": time.time()}
    argv = ["docker", "exec", "-i", "-w", "/work", *env_args(env), name(box),
            "timeout", "-k", "5", str(int(timeout)), "bash", "-lc", cmd]

    def run():
        try:
            p = subprocess.Popen(argv, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.STDOUT)
            chunks, size = [], 0
            for chunk in iter(lambda: p.stdout.read(8192), b""):
                if size < MAX_OUT:
                    chunks.append(chunk)
                size += len(chunk)
            p.wait()
            out = b"".join(chunks)
            if size > MAX_OUT:
                out = out[:MAX_OUT] + f"\n… ({size - MAX_OUT} more bytes cut)".encode()
            rec.update(code=p.returncode, out=out, timed_out=p.returncode in (124, 137))
        except Exception as exc:  # docker went away
            rec.update(code=125, out=f"agent: {exc}".encode())
        rec["done"] = True

    with LOCK:
        for k in [k for k, v in JOBS.items() if v["done"] and time.time() - v["t"] > 3600]:
            JOBS.pop(k, None)
        JOBS[job] = rec
    threading.Thread(target=run, daemon=True).start()
    return job


# a TCP relay inside the container: <port + FWD> on all interfaces -> 127.0.0.1:<port> (services often
# listen on 127.0.0.1 only, which the VM cannot reach)
RELAY = """
import asyncio, sys
async def pipe(r, w):
    try:
        while (d := await r.read(65536)):
            w.write(d); await w.drain()
    except Exception: pass
    finally: w.close()
async def conn(r, w):
    try: r2, w2 = await asyncio.open_connection('127.0.0.1', int(sys.argv[2]))
    except OSError: w.close(); return
    await asyncio.gather(pipe(r, w2), pipe(r2, w))
async def main():
    s = await asyncio.start_server(conn, '0.0.0.0', int(sys.argv[1]))
    await s.serve_forever()
asyncio.run(main())
"""


def svc_paths(name_):
    return f"/tmp/aidd-svc-{name_}.pid", f"/tmp/aidd-svc-{name_}.log"


def svc_start(box, sname, cmd, cwd, port, env):
    svc_stop(box, sname)
    pid, log = svc_paths(sname)
    cwd = safe_rel(cwd) if cwd not in ("", ".") else "."
    inner = (f"cd /work/{shlex.quote(cwd)} && export PORT={port} HOST=127.0.0.1 BIND=127.0.0.1:{port} PYTHONUNBUFFERED=1 "
             f"BROWSER=none; exec bash -lc {shlex.quote(cmd)}")
    script = (f"setsid bash -c {shlex.quote(inner)} > {log} 2>&1 < /dev/null & echo $! > {pid}; "
              f"setsid python3 -c {shlex.quote(RELAY)} {port + FWD} {port} > /dev/null 2>&1 < /dev/null & "
              f"echo $! >> {pid}")
    code, out = sh(["docker", "exec", *env_args(env), name(box), "bash", "-c", script], 60)
    if code != 0:
        raise RuntimeError(out[-500:])


def svc_status(box, sname, port):
    pid, log = svc_paths(sname)
    code, out = sh(["docker", "exec", name(box), "bash", "-c",
                    f"p=$(head -1 {pid} 2>/dev/null); [ -n \"$p\" ] && kill -0 $p 2>/dev/null && echo ALIVE; "
                    f"tail -n 40 {log} 2>/dev/null"], 30)
    alive = out.startswith("ALIVE")
    tail = out[6:] if alive else out
    ready = False
    if alive and port:
        ip = box_ip(box)
        try:
            c = http.client.HTTPConnection(ip, int(port) + FWD, timeout=3)
            c.request("GET", "/", headers={"Host": f"127.0.0.1:{port}"})
            c.getresponse().read(1)
            ready = True
        except Exception:
            ready = False
    return {"alive": alive, "ready": ready, "tail": tail[-6000:]}


def svc_stop(box, sname):
    pid, _ = svc_paths(sname)
    sh(["docker", "exec", name(box), "bash", "-c",
        f"for p in $(cat {pid} 2>/dev/null); do kill -TERM -$p 2>/dev/null || kill -TERM $p 2>/dev/null; done; "
        f"sleep 1; for p in $(cat {pid} 2>/dev/null); do kill -KILL -$p 2>/dev/null; done; rm -f {pid}"], 30)


HOP = {"connection", "keep-alive", "proxy-authenticate", "proxy-authorization", "te", "trailers",
       "transfer-encoding", "upgrade", "host", "authorization", "x-aidd-secret", "content-length"}


class H(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def log_message(self, *a):
        pass

    def reply(self, code, obj=None, body=None, ctype="application/json"):
        data = body if body is not None else json.dumps(obj or {}).encode()
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def body(self):
        n = int(self.headers.get("Content-Length") or 0)
        return self.rfile.read(n) if n else b""

    def handle_any(self):
        if self.headers.get("X-Aidd-Secret", "") != SECRET:
            return self.reply(403, {"error": "forbidden"})
        u = urlsplit(self.path)
        q = parse_qs(u.query)
        parts = [p for p in u.path.split("/") if p]
        m = self.command
        try:
            if parts == ["health"]:
                with open("/proc/meminfo") as f:
                    free = int(re.search(r"MemAvailable:\s+(\d+)", f.read()).group(1)) // 1024
                code, out = sh(["docker", "ps", "-a", "--filter", "label=aidd=1", "--format", "{{.Names}}"], 30)
                boxes = [n[5:] for n in out.split() if n.startswith("aidd-")] if code == 0 else []
                return self.reply(200, {"ok": True, "version": VERSION, "image": image_ready(), "boxes": boxes,
                                        "load": os.getloadavg()[0], "mem_free_mb": free})
            if len(parts) < 2 or parts[0] != "box" or not ID.match(parts[1]):
                return self.reply(404, {"error": "not found"})
            box, rest = parts[1], parts[2:]
            if not rest and m == "POST":
                a = json.loads(self.body() or b"{}")
                create(box, str(a.get("memory") or "3g"))
                return self.reply(200, {"ok": True})
            if not rest and m == "DELETE":
                remove(box)
                return self.reply(200, {"ok": True})
            if rest == ["files"] and m == "PUT":
                body = self.body()
                put_files(box, body, json.loads(self.headers.get("X-Delete") or "[]"))
                return self.reply(200, {"ok": True})
            if rest == ["changes"] and m == "GET":
                return self.reply(200, body=changes(box, float((q.get("since") or ["0"])[0])),
                                  ctype="application/gzip")
            if rest == ["jobs"] and m == "POST":
                a = json.loads(self.body() or b"{}")
                started = time.time()
                job = start_job(box, str(a["cmd"]), float(a.get("timeout") or 600), a.get("env"))
                return self.reply(200, {"job": job, "started": started})
            if len(rest) == 2 and rest[0] == "jobs" and m == "GET":
                rec = JOBS.get(rest[1])
                if rec is None:
                    return self.reply(404, {"error": "no such job"})
                end = time.time() + min(15.0, float((q.get("wait") or ["0"])[0]))
                while not rec["done"] and time.time() < end:
                    time.sleep(0.2)
                return self.reply(200, {"done": rec["done"], "code": rec["code"], "timed_out": rec["timed_out"],
                                        "out": rec["out"].decode("utf-8", "replace") if rec["done"] else ""})
            if len(rest) == 2 and rest[0] == "services" and ID.match(rest[1]):
                if m == "POST":
                    a = json.loads(self.body() or b"{}")
                    svc_start(box, rest[1], str(a["cmd"]), str(a.get("cwd") or "."), int(a["port"]), a.get("env"))
                    return self.reply(200, {"ok": True})
                if m == "GET":
                    return self.reply(200, svc_status(box, rest[1], (q.get("port") or [""])[0]))
                if m == "DELETE":
                    svc_stop(box, rest[1])
                    return self.reply(200, {"ok": True})
            if len(rest) >= 2 and rest[0] == "port" and rest[1].isdigit():
                return self.proxy(box, int(rest[1]), "/" + "/".join(rest[2:]) + (f"?{u.query}" if u.query else ""))
            return self.reply(404, {"error": "not found"})
        except Exception as exc:
            return self.reply(500, {"error": f"{type(exc).__name__}: {exc}"[:2000]})

    def proxy(self, box, port, path):
        ip = box_ip(box)
        if not ip:
            return self.reply(502, {"error": "the sandbox is not running"})
        body = self.body()
        headers = {k: v for k, v in self.headers.items() if k.lower() not in HOP}
        headers["Host"] = f"127.0.0.1:{port}"
        c = http.client.HTTPConnection(ip, port + FWD, timeout=120)
        try:
            c.request(self.command, path, body=body or None, headers=headers)
            r = c.getresponse()
        except Exception as exc:
            return self.reply(502, {"error": f"the service does not answer: {exc}"})
        self.send_response(r.status)
        for k, v in r.getheaders():
            if k.lower() not in HOP:
                self.send_header(k, v)
        if self.command == "HEAD":
            self.send_header("Content-Length", "0")
            self.end_headers()
            c.close()
            return
        self.send_header("Transfer-Encoding", "chunked")
        self.end_headers()
        try:
            while True:
                chunk = r.read1(65536) if hasattr(r, "read1") else r.read(65536)
                if not chunk:
                    break
                self.wfile.write(b"%x\r\n%s\r\n" % (len(chunk), chunk))
            self.wfile.write(b"0\r\n\r\n")
        finally:
            c.close()

    do_GET = do_POST = do_PUT = do_DELETE = do_PATCH = do_HEAD = do_OPTIONS = handle_any


if __name__ == "__main__":
    os.makedirs(ROOT, exist_ok=True)
    ThreadingHTTPServer.daemon_threads = True
    ThreadingHTTPServer(("0.0.0.0", PORT), H).serve_forever()
