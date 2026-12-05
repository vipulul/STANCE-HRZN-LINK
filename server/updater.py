"""In-container GitHub self-updater for STANCE // HRZN-LINK."""

from __future__ import annotations

import asyncio
import base64
import os
import shutil
import signal
import subprocess
import sys
import threading
import uuid
from collections import deque
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable, Optional

from fastapi import HTTPException

BOOT_ID: str = uuid.uuid4().hex[:12]
MAX_UPDATE_LOGS = 200
ShutdownFn = Callable[[], None]
LogCallback = Callable[[str, str, str], None]


def _utc_now() -> str:
    return datetime.now(timezone.utc).isoformat()


def _default_shutdown() -> None:
    """Trigger graceful SIGTERM shutdown with a forced-exit safety timer."""
    safety = threading.Timer(8.0, lambda: os._exit(0))
    safety.daemon = True
    safety.start()
    os.kill(os.getpid(), signal.SIGTERM)


def _parse_dirty_paths(porcelain_output: str) -> list[str]:
    paths: list[str] = []
    for raw_line in porcelain_output.splitlines():
        if not raw_line.strip():
            continue
        parts = raw_line.strip().split(None, 1)
        if len(parts) == 2:
            paths.append(parts[1].strip())
        else:
            paths.append(raw_line.strip())
    return paths


class UpdateManager:
    """Checks `origin` for new commits, pulls fast-forward updates, rebuilds, and restarts."""

    def __init__(
        self,
        repo_root: Path,
        on_log: Optional[LogCallback] = None,
        shutdown_fn: Optional[ShutdownFn] = None,
    ) -> None:
        self.repo_root = Path(repo_root).resolve()
        self.boot_id = BOOT_ID
        self._on_log = on_log
        self._shutdown_fn = shutdown_fn or _default_shutdown

        self._status_lock = asyncio.Lock()
        self._start_lock = asyncio.Lock()
        self._updating: bool = False
        self._phase: str = "idle"
        self._error: Optional[str] = None
        self._checked_at: Optional[str] = None
        self._logs: deque[dict[str, str]] = deque(maxlen=MAX_UPDATE_LOGS)
        self._update_task: Optional[asyncio.Task[None]] = None
        self._cached_status: dict[str, Any] = {
            "git_available": False,
            "branch": None,
            "current_commit": None,
            "current_commit_full": None,
            "current_message": None,
            "current_committed_at": None,
            "remote_commit": None,
            "remote_commit_full": None,
            "remote_message": None,
            "remote_committed_at": None,
            "update_available": False,
            "behind_count": 0,
            "ahead_count": 0,
            "incoming_commits": [],
            "changed_files": [],
            "dirty": False,
            "dirty_files": [],
        }

    def _append_log(self, step: str, message: str, level: str = "info") -> None:
        clean_msg = message.rstrip()
        if not clean_msg:
            return
        self._logs.append(
            {
                "ts": _utc_now(),
                "step": step,
                "message": clean_msg,
                "level": level,
            }
        )
        if self._on_log is not None:
            try:
                self._on_log(step, clean_msg, level)
            except Exception:
                pass

    def _git_bin(self) -> Optional[str]:
        return shutil.which("git")

    def _npm_bin(self) -> Optional[str]:
        if sys.platform == "win32":
            return shutil.which("npm.cmd") or shutil.which("npm")
        return shutil.which("npm")

    def _git_cmd(self, git_bin: str, *args: str) -> list[str]:
        cmd = [
            git_bin,
            "-c",
            f"safe.directory={self.repo_root.as_posix()}",
            "-c",
            "core.fileMode=false",
        ]
        token = (os.getenv("GITHUB_TOKEN") or os.getenv("GH_TOKEN") or "").strip()
        if token:
            b64 = base64.b64encode(f"x-access-token:{token}".encode("utf-8")).decode("ascii")
            cmd.extend(
                ["-c", f"http.https://github.com/.extraheader=AUTHORIZATION: basic {b64}"]
            )
        cmd.extend(args)
        return cmd

    async def _run_subprocess(
        self,
        args: list[str],
        cwd: Path,
        step: Optional[str] = None,
        stream_lines: bool = False,
        timeout_s: float = 300.0,
    ) -> tuple[int, str]:
        loop = asyncio.get_running_loop()

        def _worker() -> tuple[int, str]:
            env = os.environ.copy()
            env["GIT_TERMINAL_PROMPT"] = "0"
            proc = subprocess.Popen(
                args,
                cwd=str(cwd),
                stdin=subprocess.DEVNULL,
                stdout=subprocess.PIPE,
                stderr=subprocess.STDOUT,
                text=True,
                encoding="utf-8",
                errors="replace",
                env=env,
            )
            timed_out = threading.Event()

            def _on_timeout() -> None:
                timed_out.set()
                try:
                    proc.kill()
                except Exception:
                    pass

            timer = threading.Timer(timeout_s, _on_timeout)
            timer.daemon = True
            timer.start()
            collected: list[str] = []
            try:
                if proc.stdout is not None:
                    for raw_line in proc.stdout:
                        line = raw_line.rstrip("\r\n")
                        collected.append(line)
                        if stream_lines and step and line.strip():
                            loop.call_soon_threadsafe(self._append_log, step, line, "info")
                    proc.stdout.close()
                returncode = proc.wait()
            finally:
                timer.cancel()

            if timed_out.is_set():
                return 124, f"Command timed out after {int(timeout_s)}s"
            return returncode, "\n".join(collected)

        return await asyncio.to_thread(_worker)

    async def _run_git(
        self,
        git_bin: str,
        *args: str,
        step: Optional[str] = None,
        stream_lines: bool = False,
        timeout_s: float = 60.0,
    ) -> tuple[int, str]:
        return await self._run_subprocess(
            self._git_cmd(git_bin, *args),
            cwd=self.repo_root,
            step=step,
            stream_lines=stream_lines,
            timeout_s=timeout_s,
        )

    def _build_status_payload(self, extra_error: Optional[str] = None) -> dict[str, Any]:
        payload = dict(self._cached_status)
        payload.update(
            {
                "boot_id": self.boot_id,
                "checked_at": self._checked_at,
                "updating": self._updating,
                "phase": self._phase,
                "logs": list(self._logs),
                "error": extra_error if extra_error is not None else self._error,
            }
        )
        return payload

    async def _resolve_branch(self, git_bin: str) -> tuple[int, str]:
        """Resolve the current local branch name unambiguously even with duplicate refs."""
        rc_sym, out_sym = await self._run_git(git_bin, "symbolic-ref", "--quiet", "HEAD")
        if rc_sym == 0:
            ref = out_sym.strip()
            if ref.startswith("refs/heads/"):
                ref = ref.removeprefix("refs/heads/")
            elif ref.startswith("heads/"):
                ref = ref.removeprefix("heads/")
            if ref:
                return 0, ref

        rc_head, out_head = await self._run_git(git_bin, "rev-parse", "--verify", "HEAD")
        if rc_head == 0:
            return 0, "HEAD"
        return rc_sym or rc_head, out_sym.strip() or out_head.strip()

    async def _fetch_branch(
        self,
        git_bin: str,
        branch: str,
        quiet: bool = True,
        stream_lines: bool = False,
    ) -> tuple[int, str]:
        """Fetch `branch` into `refs/remotes/origin/<branch>`, unshallowing if needed."""
        refspec = f"+refs/heads/{branch}:refs/remotes/origin/{branch}"
        base_args = ["fetch", "--quiet"] if quiet else ["fetch"]
        step = "fetching" if stream_lines else None

        if (self.repo_root / ".git" / "shallow").is_file():
            rc_unshallow, out_unshallow = await self._run_git(
                git_bin,
                *base_args,
                "--unshallow",
                "origin",
                refspec,
                step=step,
                stream_lines=stream_lines,
                timeout_s=60.0,
            )
            if rc_unshallow == 0:
                return rc_unshallow, out_unshallow

        rc_fetch, out_fetch = await self._run_git(
            git_bin,
            *base_args,
            "origin",
            refspec,
            step=step,
            stream_lines=stream_lines,
            timeout_s=45.0,
        )
        if rc_fetch != 0:
            rc_fetch, out_fetch = await self._run_git(
                git_bin,
                *base_args,
                "origin",
                step=step,
                stream_lines=stream_lines,
                timeout_s=45.0,
            )
        return rc_fetch, out_fetch

    async def _inspect_git_state(self, git_bin: str, fetch: bool) -> Optional[str]:
        """Collect current HEAD, dirty state, optional fetch, and upstream diff."""
        if Path("/opt/hrzn-builtin-plugins").is_dir():
            await self._run_git(git_bin, "checkout", "--", "web/package-lock.json")
        await self._run_git(git_bin, "update-index", "-q", "--refresh")

        rc_branch, out_branch = await self._resolve_branch(git_bin)
        if rc_branch != 0:
            self._cached_status["git_available"] = False
            return out_branch.strip() or "Unable to read active Git branch"

        branch = out_branch.strip()
        _, cur_short = await self._run_git(git_bin, "rev-parse", "--short", "HEAD")
        _, cur_full = await self._run_git(git_bin, "rev-parse", "HEAD")
        _, cur_msg = await self._run_git(git_bin, "log", "-1", "--pretty=%s", "HEAD")
        _, cur_time = await self._run_git(git_bin, "log", "-1", "--pretty=%cI", "HEAD")
        rc_dirty, out_dirty = await self._run_git(
            git_bin, "status", "--porcelain", "--untracked-files=no"
        )
        dirty_files = _parse_dirty_paths(out_dirty) if rc_dirty == 0 else []

        fetch_error: Optional[str] = None
        if fetch:
            if branch and branch != "HEAD":
                rc_fetch, out_fetch = await self._fetch_branch(git_bin, branch, quiet=True)
                self._checked_at = _utc_now()
                if rc_fetch != 0:
                    fetch_error = out_fetch.strip() or "Failed to fetch updates from origin"
            else:
                self._checked_at = _utc_now()
                fetch_error = "Repository is in detached HEAD state"

        remote_commit: Optional[str] = None
        remote_commit_full: Optional[str] = None
        remote_message: Optional[str] = None
        remote_committed_at: Optional[str] = None
        behind_count = 0
        ahead_count = 0
        incoming_commits: list[dict[str, str]] = []
        changed_files: list[str] = []

        if branch and branch != "HEAD":
            upstream_ref = f"refs/remotes/origin/{branch}"
            rc_up, _ = await self._run_git(git_bin, "rev-parse", "--verify", upstream_ref)
            if rc_up == 0:
                _, rem_short = await self._run_git(git_bin, "rev-parse", "--short", upstream_ref)
                _, rem_full = await self._run_git(git_bin, "rev-parse", upstream_ref)
                _, rem_msg = await self._run_git(git_bin, "log", "-1", "--pretty=%s", upstream_ref)
                _, rem_time = await self._run_git(git_bin, "log", "-1", "--pretty=%cI", upstream_ref)
                remote_commit = rem_short.strip() or None
                remote_commit_full = rem_full.strip() or None
                remote_message = rem_msg.strip() or None
                remote_committed_at = rem_time.strip() or None

                rc_behind, out_behind = await self._run_git(
                    git_bin, "rev-list", "--count", f"HEAD..{upstream_ref}"
                )
                rc_ahead, out_ahead = await self._run_git(
                    git_bin, "rev-list", "--count", f"{upstream_ref}..HEAD"
                )
                if rc_behind == 0 and out_behind.strip().isdigit():
                    behind_count = int(out_behind.strip())
                if rc_ahead == 0 and out_ahead.strip().isdigit():
                    ahead_count = int(out_ahead.strip())

                if behind_count > 0:
                    rc_log, out_log = await self._run_git(
                        git_bin,
                        "log",
                        "--format=%h%x09%s",
                        "-n",
                        "10",
                        f"HEAD..{upstream_ref}",
                    )
                    if rc_log == 0:
                        for line in out_log.splitlines():
                            if not line.strip():
                                continue
                            parts = line.split("\t", 1)
                            incoming_commits.append(
                                {
                                    "hash": parts[0].strip(),
                                    "message": parts[1].strip() if len(parts) > 1 else "",
                                }
                            )

                    rc_diff, out_diff = await self._run_git(
                        git_bin, "diff", "--name-only", f"HEAD..{upstream_ref}"
                    )
                    if rc_diff == 0:
                        changed_files = [
                            line.strip() for line in out_diff.splitlines() if line.strip()
                        ]

        self._cached_status = {
            "git_available": True,
            "branch": branch,
            "current_commit": cur_short.strip() or None,
            "current_commit_full": cur_full.strip() or None,
            "current_message": cur_msg.strip() or None,
            "current_committed_at": cur_time.strip() or None,
            "remote_commit": remote_commit,
            "remote_commit_full": remote_commit_full,
            "remote_message": remote_message,
            "remote_committed_at": remote_committed_at,
            "update_available": behind_count > 0,
            "behind_count": behind_count,
            "ahead_count": ahead_count,
            "incoming_commits": incoming_commits,
            "changed_files": changed_files,
            "dirty": len(dirty_files) > 0,
            "dirty_files": dirty_files,
        }
        return fetch_error

    async def get_status(self, fetch: bool = True) -> dict[str, Any]:
        """Return repository update metadata and live self-update progress."""
        if self._updating:
            return self._build_status_payload()

        async with self._status_lock:
            if self._updating:
                return self._build_status_payload()

            git_bin = self._git_bin()
            if not git_bin:
                self._cached_status["git_available"] = False
                return self._build_status_payload(extra_error="Git binary not found in PATH")

            if not (self.repo_root / ".git").exists():
                self._cached_status["git_available"] = False
                return self._build_status_payload(
                    extra_error=f"No .git repository found in {self.repo_root}"
                )

            inspect_error = await self._inspect_git_state(git_bin, fetch=fetch)
            if fetch:
                self._error = inspect_error
            elif self._error is None and inspect_error is not None:
                self._error = inspect_error
            return self._build_status_payload()

    async def start_update(self) -> dict[str, Any]:
        """Validate repository state and start the background self-update pipeline."""
        async with self._start_lock:
            if self._updating:
                raise HTTPException(status_code=409, detail="An update is already in progress")

            git_bin = self._git_bin()
            if not git_bin:
                raise HTTPException(status_code=400, detail="Git binary not found in PATH")

            if not (self.repo_root / ".git").exists():
                raise HTTPException(
                    status_code=400,
                    detail=f"No .git repository found in {self.repo_root}",
                )

            rc_branch, out_branch = await self._resolve_branch(git_bin)
            branch = out_branch.strip()
            if rc_branch != 0 or not branch or branch == "HEAD":
                raise HTTPException(
                    status_code=400,
                    detail="Cannot auto-update from a detached HEAD state",
                )

            self._logs.clear()
            self._error = None
            self._updating = True
            self._phase = "fetching"
            self._append_log("fetching", f"Starting update on branch '{branch}'...")
            self._update_task = asyncio.create_task(self._run_update_pipeline(git_bin, branch))
            return self._build_status_payload()

    def _fail_update(self, step: str, message: str) -> None:
        self._append_log(step, message, level="error")
        self._error = message
        self._phase = "error"
        self._updating = False

    async def _run_update_pipeline(self, git_bin: str, branch: str) -> None:
        try:
            # 1. Fetch latest refs from origin
            rc_fetch, out_fetch = await self._fetch_branch(
                git_bin, branch, quiet=False, stream_lines=True
            )
            self._checked_at = _utc_now()
            if rc_fetch != 0:
                self._fail_update(
                    "fetching",
                    out_fetch.strip() or f"Failed to fetch origin/{branch}",
                )
                return

            rc_old, out_old = await self._run_git(git_bin, "rev-parse", "HEAD")
            old_head = out_old.strip()
            upstream_ref = f"refs/remotes/origin/{branch}"
            rc_rem, out_rem = await self._run_git(git_bin, "rev-parse", "--verify", upstream_ref)
            if rc_old != 0 or rc_rem != 0:
                self._fail_update(
                    "fetching",
                    out_rem.strip() or f"Upstream ref origin/{branch} not found",
                )
                return

            rc_behind, out_behind = await self._run_git(
                git_bin, "rev-list", "--count", f"HEAD..{upstream_ref}"
            )
            behind_count = int(out_behind.strip()) if rc_behind == 0 and out_behind.strip().isdigit() else 0
            if behind_count == 0:
                self._append_log("fetching", "Already up to date.")
                await self._inspect_git_state(git_bin, fetch=False)
                self._phase = "up_to_date"
                self._updating = False
                return

            self._append_log(
                "fetching", f"Found {behind_count} incoming commit(s) on origin/{branch}."
            )

            # 2. Fast-forward pull
            self._phase = "pulling"
            if Path("/opt/hrzn-builtin-plugins").is_dir():
                await self._run_git(git_bin, "checkout", "--", "web/package-lock.json")
            self._append_log("pulling", f"Running git pull --ff-only origin {branch}...")
            rc_pull, out_pull = await self._run_git(
                git_bin,
                "pull",
                "--ff-only",
                "origin",
                f"refs/heads/{branch}",
                step="pulling",
                stream_lines=True,
            )
            if rc_pull != 0:
                detail = out_pull.strip().splitlines()[-1] if out_pull.strip() else "non-fast-forward or conflict"
                self._fail_update(
                    "pulling",
                    f"git pull --ff-only failed (exit {rc_pull}): {detail}",
                )
                return

            _, out_new = await self._run_git(git_bin, "rev-parse", "HEAD")
            new_head = out_new.strip()
            changed_files: list[str] = []
            if old_head and new_head and old_head != new_head:
                rc_diff, out_diff = await self._run_git(
                    git_bin, "diff", "--name-only", f"{old_head}..{new_head}"
                )
                if rc_diff == 0:
                    changed_files = [
                        line.strip() for line in out_diff.splitlines() if line.strip()
                    ]

            await self._inspect_git_state(git_bin, fetch=False)
            self._cached_status["changed_files"] = changed_files
            self._append_log(
                "pulling",
                f"Pulled {len(changed_files)} changed file(s) -> {new_head[:7]}",
            )

            # 3. Reinstall Python dependencies if requirements.txt changed
            self._phase = "pip_install"
            req_changed = any(
                f in ("server/requirements.txt", "requirements.txt") for f in changed_files
            )
            if req_changed:
                req_rel = (
                    "server/requirements.txt"
                    if (self.repo_root / "server" / "requirements.txt").is_file()
                    else "requirements.txt"
                )
                self._append_log(
                    "pip_install",
                    f"{req_rel} changed; reinstalling Python dependencies...",
                )
                rc_pip, _ = await self._run_subprocess(
                    [sys.executable, "-m", "pip", "install", "--no-cache-dir", "-r", req_rel],
                    cwd=self.repo_root,
                    step="pip_install",
                    stream_lines=True,
                )
                if rc_pip != 0:
                    self._fail_update(
                        "pip_install",
                        f"pip install failed with exit code {rc_pip}",
                    )
                    return
                self._append_log("pip_install", "Python dependencies updated.")
            else:
                self._append_log(
                    "pip_install",
                    "server/requirements.txt unchanged; skipping pip install.",
                )

            # 4. Rebuild frontend if web/ or plugin Vue/TS files changed
            self._phase = "npm_build"
            web_dir = self.repo_root / "web"
            package_changed = any(
                f in ("web/package.json", "web/package-lock.json") for f in changed_files
            )
            web_changed = (
                any(f.startswith("web/") for f in changed_files)
                or any(
                    f.startswith("plugins/")
                    and f.endswith((".vue", ".ts", ".js", ".jsx", ".tsx", ".css"))
                    for f in changed_files
                )
                or not (web_dir / "dist" / "index.html").is_file()
            )
            needs_npm_install = package_changed or not (web_dir / "node_modules").is_dir()

            if web_dir.is_dir() and (needs_npm_install or web_changed):
                npm_bin = self._npm_bin()
                if not npm_bin:
                    self._fail_update(
                        "npm_build",
                        "npm binary not found in PATH; cannot rebuild frontend.",
                    )
                    return

                if needs_npm_install:
                    self._append_log(
                        "npm_build",
                        "Installing frontend dependencies (npm install)...",
                    )
                    rc_inst, _ = await self._run_subprocess(
                        [npm_bin, "install", "--no-package-lock", "--no-audit", "--no-fund"],
                        cwd=web_dir,
                        step="npm_build",
                        stream_lines=True,
                    )
                    if rc_inst != 0:
                        self._fail_update(
                            "npm_build",
                            f"npm install failed with exit code {rc_inst}",
                        )
                        return

                if web_changed:
                    self._append_log("npm_build", "Rebuilding web/dist (npm run build)...")
                    rc_build, _ = await self._run_subprocess(
                        [npm_bin, "run", "build"],
                        cwd=web_dir,
                        step="npm_build",
                        stream_lines=True,
                    )
                    if rc_build != 0:
                        self._fail_update(
                            "npm_build",
                            f"npm run build failed with exit code {rc_build}",
                        )
                        return
                    self._append_log("npm_build", "Frontend build succeeded.")
            else:
                self._append_log("npm_build", "web/ unchanged; skipping frontend rebuild.")

            # 5. Exit gracefully so Docker restarts into the new version
            self._phase = "restarting"
            self._append_log(
                "restarting",
                "Update complete. Shutting down gracefully so Docker restarts into the new version...",
            )
            await asyncio.sleep(1.2)
            self._shutdown_fn()
        except Exception as exc:
            self._fail_update(self._phase or "error", f"Unexpected update error: {exc}")
