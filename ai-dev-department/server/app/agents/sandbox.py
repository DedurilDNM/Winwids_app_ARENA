"""Where a «Super agent» executor works: a sandbox it leases for its part of the task.

Interface (what app/agents/super_agent.py uses), so another backend - a VM or a container per task - can
plug in later:
    id, workspace (a local folder the server reads), base (the commit it started from)
    exec(cmd, timeout) -> (exit code, output)      run a command inside it
    read(rel) / write(rel, data)                   files of the project
    preview_url(port) -> str                       where a service it runs answers (for Screenshot / curl)
    commit(message) / diff(base) / changed(base) / apply(patch)   its work as a git patch
    release()                                      stop what runs there and give it back

Sandbox VMs (app/sandbox_vm, SANDBOX_BACKEND=auto|vm): the same folder, but exec / Bash / Preview run in
a Docker container on a free sandbox VM (files are synced both ways around each command); the container
is removed on release(). No free VM: it stays local.

LocalSandbox (the default): a copy of the project in DATA_DIR/workspaces/chat-<id>.super/run-<run>/<name>
with its own git store (base commit = the state it was copied from), run in the same bwrap sandbox as
every agent here (only that folder is writable; the server's data, .env and home are hidden). Folders
that are rebuilt anyway (node_modules, .venv, build caches) are not copied.
"""

from __future__ import annotations

import asyncio
import shutil
import subprocess
from dataclasses import dataclass
from pathlib import Path

from app.agents.snapshots import IGNORE, STORE
from app.config import DATA_DIR, get_settings

NOT_COPIED = {".git", STORE, ".home", "node_modules", ".venv", "venv", "__pycache__", ".cache", ".pytest_cache",
              ".next", ".mypy_cache", ".ruff_cache", ".gradle", ".turbo"}
EXCLUDE = IGNORE + [".mypy_cache/", ".ruff_cache/", "screenshots/"]


class SandboxError(RuntimeError):
    pass


def runs_root(chat_id: int | None, run_id: int) -> Path:
    owner = f"chat-{int(chat_id)}" if chat_id else f"run-{int(run_id)}"
    return DATA_DIR / "workspaces" / f"{owner}.super" / f"run-{int(run_id)}"


def chat_root(chat_id: int) -> Path:
    return DATA_DIR / "workspaces" / f"chat-{int(chat_id)}.super"


def _git(ws: Path, *args: str, data: bytes | None = None, timeout: float = 300, check: bool = True) -> str:
    cmd = ["git", "-c", "user.name=AIDD", "-c", "user.email=aidd@localhost", "-c", "core.quotepath=off",
           "-c", "core.autocrlf=false", "-c", "commit.gpgsign=false", "-c", "core.hooksPath=/dev/null",
           "-c", "init.defaultBranch=main", *args]
    try:
        out = subprocess.run(cmd, cwd=ws, input=data, capture_output=True, timeout=timeout)
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise SandboxError(f"git {args[0]}: {type(exc).__name__}") from exc
    if check and out.returncode != 0:
        raise SandboxError(f"git {args[0]}: {(out.stderr or out.stdout).decode('utf-8', 'replace').strip()[:400]}")
    return out.stdout.decode("utf-8", "replace") if data is None or check else (
        out.stdout + out.stderr).decode("utf-8", "replace")


def _copy(source: Path, dest: Path) -> None:
    def ignore(_dir, names):
        return {n for n in names if n in NOT_COPIED}

    if dest.exists():
        shutil.rmtree(dest)
    dest.parent.mkdir(parents=True, exist_ok=True)
    if source.is_dir():
        shutil.copytree(source, dest, symlinks=True, ignore=ignore)
    else:
        dest.mkdir(parents=True)


@dataclass
class ApplyResult:
    status: str  # ok | conflict | rejected | failed | empty
    files: list[str]
    detail: str = ""


class LocalSandbox:
    """A copy of the project with its own git: see the module's docstring."""

    def __init__(self, sid: str, workspace: Path, base: str):
        self.id = sid
        self.workspace = Path(workspace)
        self.base = base

    # ---- lease / open / release

    @classmethod
    def create(cls, sid: str, dest: Path, source: Path) -> "LocalSandbox":
        """A fresh copy of `source` (a folder, or another sandbox's folder) recorded as the base commit."""
        dest = Path(dest)
        _copy(Path(source), dest)
        _git(dest, "init", "-q")
        (dest / ".git" / "info").mkdir(parents=True, exist_ok=True)
        (dest / ".git" / "info" / "exclude").write_text("\n".join(EXCLUDE) + "\n")
        _git(dest, "add", "-A")
        _git(dest, "commit", "-q", "--allow-empty", "--no-verify", "-m", "base")
        return cls(sid, dest, _git(dest, "rev-parse", "HEAD").strip())

    @classmethod
    def open(cls, sid: str, dest: Path) -> "LocalSandbox | None":
        """A sandbox left by an earlier start of the same run (the server restarted), or None."""
        dest = Path(dest)
        if not (dest / ".git" / "HEAD").exists():
            return None
        try:
            first = _git(dest, "rev-list", "--max-parents=0", "HEAD").split()
        except SandboxError:
            return None
        return cls(sid, dest, first[-1]) if first else None

    async def release(self, keep: bool | None = None) -> None:
        from app.agents import preview

        from app.sandbox_vm import remote

        await preview.stop_under(self.workspace)
        keep = keep if keep is not None else get_settings().SUPER_KEEP_COPIES
        await remote.detach(self.workspace, keep=bool(keep))
        if keep:
            return
        await asyncio.to_thread(shutil.rmtree, self.workspace, True)

    # ---- running things inside

    async def exec(self, command: str, timeout: float = 600) -> tuple[int, str]:
        from app.agents.tools import ToolContext, _bash

        ctx = ToolContext(workspace=self.workspace, sandbox=str(get_settings().AGENT_BASH_SANDBOX))
        out = await _bash(ctx, {"command": command, "timeout": timeout})
        code = 0
        if out.rstrip().endswith("]") and "[exit code " in out[-40:]:
            try:
                code = int(out.rstrip()[:-1].rsplit("[exit code ", 1)[1])
            except ValueError:
                code = 1
        elif "[timed out after" in out[-80:]:
            code = 124
        return code, out

    def read(self, rel: str) -> bytes:
        return self._path(rel).read_bytes()

    def write(self, rel: str, data: bytes) -> None:
        p = self._path(rel)
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_bytes(data)

    def preview_url(self, port: int) -> str:
        return f"http://127.0.0.1:{int(port)}/"

    def _path(self, rel: str) -> Path:
        root = self.workspace.resolve()
        p = (root / rel).resolve()
        if p != root and root not in p.parents:
            raise SandboxError(f"{rel}: outside the sandbox")
        return p

    # ---- its work as git

    def commit(self, message: str) -> str:
        _git(self.workspace, "add", "-A")
        _git(self.workspace, "commit", "-q", "--allow-empty", "--no-verify", "-m", message[:200])
        return _git(self.workspace, "rev-parse", "HEAD").strip()

    def head(self) -> str:
        return _git(self.workspace, "rev-parse", "HEAD").strip()

    def diff(self, base: str | None = None) -> bytes:
        """Everything changed since `base` (committed or not, new files too) as a binary git patch."""
        _git(self.workspace, "add", "-A")
        out = subprocess.run(["git", "-c", "core.quotepath=off", "diff", "--cached", "--binary", "--no-renames",
                              base or self.base], cwd=self.workspace, capture_output=True, timeout=300)
        if out.returncode != 0:
            raise SandboxError(f"git diff: {out.stderr.decode('utf-8', 'replace')[:300]}")
        return out.stdout

    def changed(self, base: str | None = None, end: str | None = None) -> list[tuple[str, str]]:
        """[(status A|M|D, path)] since `base`: up to `end`, or the files now."""
        if end:
            text = _git(self.workspace, "diff", "--name-status", "--no-renames", base or self.base, end)
        else:
            _git(self.workspace, "add", "-A")
            text = _git(self.workspace, "diff", "--cached", "--name-status", "--no-renames", base or self.base)
        out = []
        for line in text.splitlines():
            parts = line.split("\t")
            if len(parts) >= 2:
                out.append((parts[0][:1], parts[-1]))
        return out

    def stat(self, base: str | None = None) -> str:
        _git(self.workspace, "add", "-A")
        return _git(self.workspace, "diff", "--cached", "--stat", "--no-renames", base or self.base)[-3000:]

    def apply(self, patch: bytes) -> ApplyResult:
        """Apply another sandbox's patch (made from the same base): conflicts are left marked in the
        files (git merge markers) or, when even that is impossible, as *.rej files next to them."""
        if not patch.strip():
            return ApplyResult("empty", [])
        ok = subprocess.run(["git", "apply", "--3way", "--whitespace=nowarn", "-"], cwd=self.workspace, input=patch,
                            capture_output=True, timeout=300)
        detail = (ok.stdout + ok.stderr).decode("utf-8", "replace")[-2000:]
        conflicted = [p for p in _git(self.workspace, "diff", "--name-only", "--diff-filter=U").splitlines() if p]
        if ok.returncode == 0 and not conflicted:
            return ApplyResult("ok", [])
        if conflicted:
            return ApplyResult("conflict", conflicted, detail)
        rej = subprocess.run(["git", "apply", "--reject", "--whitespace=nowarn", "-"], cwd=self.workspace,
                             input=patch, capture_output=True, timeout=300)
        rejects = sorted(str(p.relative_to(self.workspace)) for p in self.workspace.rglob("*.rej")
                         if ".git" not in p.parts)
        detail += "\n" + (rej.stdout + rej.stderr).decode("utf-8", "replace")[-2000:]
        if rejects:
            return ApplyResult("rejected", rejects, detail)
        return ApplyResult("ok" if rej.returncode == 0 else "failed", [], detail)

    def markers(self, files: list[str] | None = None) -> list[str]:
        """Files that still hold merge conflict markers or *.rej leftovers."""
        left = []
        names = files if files is not None else [p for _, p in self.changed()]
        for rel in names:
            try:
                text = self._path(rel).read_text("utf-8", errors="replace")
            except (OSError, SandboxError):
                continue
            if "<<<<<<< " in text and ">>>>>>> " in text:
                left.append(rel)
        left += [str(p.relative_to(self.workspace)) for p in self.workspace.rglob("*.rej") if ".git" not in p.parts]
        return sorted(set(left))

    def resolved(self) -> None:
        """After conflicts were fixed by hand: clear the unmerged state of the index."""
        _git(self.workspace, "add", "-A")

    def sync_to(self, target: Path, base: str | None = None) -> list[tuple[str, str]]:
        """Copy what changed since `base` into `target` (the chat's own folder); deleted files go there too."""
        target = Path(target)
        moved = []
        for st, rel in self.changed(base):
            src, dst = self.workspace / rel, target / rel
            if st == "D":
                if dst.is_file() or dst.is_symlink():
                    dst.unlink()
                    moved.append((st, rel))
                continue
            if not (src.is_file() or src.is_symlink()):
                continue
            dst.parent.mkdir(parents=True, exist_ok=True)
            if dst.is_symlink() or dst.exists():
                if dst.is_dir() and not dst.is_symlink():
                    shutil.rmtree(dst)
                else:
                    dst.unlink()
            if src.is_symlink():
                dst.symlink_to(src.readlink())
            else:
                shutil.copy2(src, dst)
            moved.append((st, rel))
        return moved


async def lease(sid: str, dest: Path, source: Path) -> LocalSandbox:
    """A sandbox for one executor: the one left from an earlier start of the run, else a fresh copy.
    With sandbox VMs (app/sandbox_vm) its commands and services run in a container on a free VM."""
    from app.sandbox_vm import remote

    box = await asyncio.to_thread(LocalSandbox.open, sid, dest)
    if box is None:
        box = await asyncio.to_thread(LocalSandbox.create, sid, dest, source)
    await remote.attach(box.workspace)
    return box
