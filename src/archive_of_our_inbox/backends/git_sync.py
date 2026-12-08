"""Git repository synchronization controller for Maildir-backed subscriptions."""

from __future__ import annotations

import datetime
import logging
import os
import subprocess
import time
from collections.abc import Callable
from pathlib import Path
from typing import Any

from twisted.internet import defer, reactor, threads

logger = logging.getLogger(__name__)
_ORIG_DEFER_TO_THREAD = threads.deferToThread


class GitMaildirController:
    """Manages pull-on-SELECT and debounced commit/push for a Git-backed Maildir."""

    def __init__(
        self,
        repo_path: Path,
        *,
        maildir_path: Path | None = None,
        uidmap_path: Path | None = None,
        delay_seconds: float = 3600.0,
        retry_delay: float = 60.0,
        branch: str = "main",
        remote: str = "",
        author_name: str = "Archive of Our Inbox",
        author_email: str = "archive-of-our-inbox@localhost",
        ssh_command: str | None = None,
        push_retry_sleep: float = 2.0,
        clock: Any = None,
    ) -> None:
        self.repo_path = Path(repo_path)
        self.maildir_path = (
            Path(maildir_path)
            if maildir_path is not None
            else self.repo_path / "Maildir"
        )
        self.uidmap_path = (
            Path(uidmap_path)
            if uidmap_path is not None
            else self.repo_path / ".uidmap.json"
        )
        self.maildir_rel = self._repo_rel(self.maildir_path, fallback="Maildir")
        self.uidmap_rel = self._repo_rel_optional(self.uidmap_path)

        self.delay_seconds = float(delay_seconds)
        self.retry_delay = float(retry_delay)
        self.branch = branch
        self.remote = remote.strip()
        self.author_name = author_name
        self.author_email = author_email
        self.ssh_command = ssh_command
        self.push_retry_sleep = float(push_retry_sleep)
        self.clock = clock if clock is not None else reactor

        self.lock = defer.DeferredLock()
        self.timer: Any = None
        self.dirty: bool = False
        self.generation: int = 0

    def _repo_rel(self, target: Path, *, fallback: str) -> str:
        try:
            rel = target.resolve().relative_to(self.repo_path.resolve())
            return rel.as_posix()
        except ValueError:
            try:
                rel = os.path.relpath(target, self.repo_path)
                if not rel.startswith(".."):
                    return Path(rel).as_posix()
            except ValueError:
                pass
            return fallback

    def _repo_rel_optional(self, target: Path) -> str | None:
        try:
            rel = target.resolve().relative_to(self.repo_path.resolve())
            return rel.as_posix()
        except ValueError:
            try:
                rel = os.path.relpath(target, self.repo_path)
                if not rel.startswith(".."):
                    return Path(rel).as_posix()
            except ValueError:
                pass
            return None

    def _git_env(self, *, for_commit: bool = False) -> dict[str, str]:
        env = os.environ.copy()
        env["GIT_TERMINAL_PROMPT"] = "0"
        env["GIT_CONFIG_NOSYSTEM"] = "1"
        if "GIT_CONFIG_GLOBAL" not in env or not env["GIT_CONFIG_GLOBAL"]:
            default_cfg = Path("/etc/archive-of-our-inbox/gitconfig")
            env["GIT_CONFIG_GLOBAL"] = (
                str(default_cfg) if default_cfg.exists() else os.devnull
            )

        ssh_cmd = self.ssh_command
        if ssh_cmd is None and not env.get("GIT_SSH_COMMAND"):
            if Path("/secrets/deploy_key").exists():
                ssh_cmd = (
                    "ssh -i /secrets/deploy_key -o IdentitiesOnly=yes "
                    "-o UserKnownHostsFile=/secrets/known_hosts "
                    "-o StrictHostKeyChecking=yes"
                )
        if ssh_cmd:
            env["GIT_SSH_COMMAND"] = ssh_cmd

        if for_commit:
            env["GIT_AUTHOR_NAME"] = self.author_name
            env["GIT_AUTHOR_EMAIL"] = self.author_email
            env["GIT_COMMITTER_NAME"] = self.author_name
            env["GIT_COMMITTER_EMAIL"] = self.author_email
        return env

    def _run_git(
        self,
        *args: str,
        check: bool = True,
        for_commit: bool = False,
    ) -> subprocess.CompletedProcess[str]:
        cmd = ["git", "-c", f"safe.directory={self.repo_path}"]
        if for_commit:
            cmd.extend(
                [
                    "-c",
                    f"user.name={self.author_name}",
                    "-c",
                    f"user.email={self.author_email}",
                ]
            )
        cmd.extend(args)
        proc = subprocess.run(
            cmd,
            cwd=self.repo_path,
            env=self._git_env(for_commit=for_commit),
            capture_output=True,
            text=True,
            check=False,
        )
        if check and proc.returncode != 0:
            detail = proc.stderr.strip() or proc.stdout.strip() or f"exit {proc.returncode}"
            raise RuntimeError(f"git {' '.join(args)} failed: {detail}")
        return proc

    def _run_blocking(
        self, fn: Callable[..., Any], *args: Any, **kwargs: Any
    ) -> defer.Deferred[Any]:
        if (
            threads.deferToThread is not _ORIG_DEFER_TO_THREAD
            or getattr(reactor, "running", False)
        ):
            return threads.deferToThread(fn, *args, **kwargs)
        return defer.execute(fn, *args, **kwargs)

    def ensure_uidmap_excluded(self) -> None:
        if not (self.repo_path / ".git").exists() or self.uidmap_rel is None:
            return
        exclude_file = self.repo_path / ".git" / "info" / "exclude"
        exclude_file.parent.mkdir(parents=True, exist_ok=True)
        existing_lines: list[str] = []
        if exclude_file.exists():
            existing_lines = exclude_file.read_text(encoding="utf-8").splitlines()

        required = [self.uidmap_rel, f"{self.uidmap_rel}.tmp*"]
        updated = list(existing_lines)
        for pattern in required:
            if pattern not in updated:
                updated.append(pattern)

        if updated != existing_lines or not exclude_file.exists():
            exclude_file.write_text("\n".join(updated) + "\n", encoding="utf-8")

        self._run_git(
            "rm",
            "--cached",
            "--ignore-unmatch",
            "--",
            self.uidmap_rel,
            check=False,
        )

    def ensure_repo(self) -> None:
        self.repo_path.mkdir(parents=True, exist_ok=True)
        for sub in ("cur", "new", "tmp"):
            (self.maildir_path / sub).mkdir(parents=True, exist_ok=True)

        if not (self.repo_path / ".git").exists():
            self._run_git("init", "-b", self.branch)

        if self.remote:
            cur_remote = self._run_git("remote", "get-url", "origin", check=False)
            if cur_remote.returncode != 0:
                self._run_git("remote", "add", "origin", self.remote)
            elif cur_remote.stdout.strip() != self.remote:
                self._run_git("remote", "set-url", "origin", self.remote)

        self.ensure_uidmap_excluded()
        if self.remote and self._clean():
            self._pull_worker()

    def _clean(self) -> bool:
        proc = self._run_git("status", "--porcelain", "--", self.maildir_rel)
        return proc.stdout.strip() == ""

    def _has_head(self) -> bool:
        return self._run_git("rev-parse", "--verify", "HEAD", check=False).returncode == 0

    def _has_remote_branch(self) -> bool:
        return (
            self._run_git(
                "show-ref",
                "--verify",
                "--quiet",
                f"refs/remotes/origin/{self.branch}",
                check=False,
            ).returncode
            == 0
        )

    def _pull_rebase(self) -> None:
        self._run_git("fetch", "--prune", "origin")
        if not self._has_remote_branch():
            return
        if not self._has_head():
            self._run_git("pull", "--ff-only", "origin", self.branch)
            return
        is_anc = self._run_git(
            "merge-base",
            "--is-ancestor",
            f"origin/{self.branch}",
            "HEAD",
            check=False,
        )
        if is_anc.returncode == 0:
            return
        proc = self._run_git(
            "pull",
            "--rebase",
            "--autostash",
            "origin",
            self.branch,
            check=False,
            for_commit=True,
        )
        if proc.returncode != 0:
            git_dir = self.repo_path / ".git"
            if (git_dir / "rebase-merge").exists() or (git_dir / "rebase-apply").exists():
                self._run_git("rebase", "--abort", check=False)
            detail = proc.stderr.strip() or proc.stdout.strip() or f"exit {proc.returncode}"
            raise RuntimeError(f"git pull --rebase failed: {detail}")

    def _stage_and_commit(self) -> None:
        self._run_git("add", "-A", "--", self.maildir_rel)
        diff = self._run_git("diff", "--cached", "--quiet", check=False)
        if diff.returncode != 0:
            stamp = datetime.datetime.now(datetime.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
            self._run_git("commit", "-m", f"maildir: sync {stamp}", for_commit=True)

    def _ahead_count(self) -> int:
        if not self._has_remote_branch():
            return 1 if self._has_head() else 0
        proc = self._run_git(
            "rev-list", "--count", f"refs/remotes/origin/{self.branch}..HEAD"
        )
        return int(proc.stdout.strip() or "0")

    def _sync_worker(self) -> None:
        self.ensure_uidmap_excluded()
        self._stage_and_commit()
        if not self.remote or not self._has_head():
            return

        self._pull_rebase()
        self._stage_and_commit()
        if self._ahead_count() == 0:
            return

        for attempt in range(1, 5):
            push = self._run_git(
                "push",
                "-u",
                "origin",
                f"HEAD:refs/heads/{self.branch}",
                check=False,
            )
            if push.returncode == 0:
                return
            if attempt == 4:
                detail = push.stderr.strip() or push.stdout.strip() or f"exit {push.returncode}"
                raise RuntimeError(f"git push failed after 4 attempts: {detail}")
            time.sleep(self.push_retry_sleep * attempt)
            self._pull_rebase()
            self._stage_and_commit()
            if self._ahead_count() == 0:
                return

    def _pull_worker(self) -> None:
        if not self.remote:
            return
        if not self._clean():
            logger.debug("Skipping pull_if_clean because Maildir working tree is dirty")
            return
        self._pull_rebase()

    def _cancel_timer(self) -> None:
        if self.timer is not None and self.timer.active():
            self.timer.cancel()
        self.timer = None

    def _arm_timer(self, delay: float) -> None:
        self._cancel_timer()
        self.timer = self.clock.callLater(delay, self.commit_and_push)

    def schedule_sync(self, reason: str = "mutate") -> None:
        logger.debug("Scheduling git sync (%s) in %.1fs", reason, self.delay_seconds)
        self.dirty = True
        self.generation += 1
        self._arm_timer(self.delay_seconds)

    def commit_and_push(
        self, *, reschedule_on_error: bool = True
    ) -> defer.Deferred[None]:
        self._cancel_timer()
        if not self.dirty:
            return defer.succeed(None)

        def _locked_sync() -> defer.Deferred[None]:
            if not self.dirty:
                return defer.succeed(None)
            gen = self.generation
            d = self._run_blocking(self._sync_worker)

            def _on_ok(_res: Any) -> None:
                if self.generation == gen:
                    self.dirty = False
                else:
                    self.dirty = True
                    self._arm_timer(self.delay_seconds)

            def _on_err(failure: Any) -> Any:
                if reschedule_on_error:
                    logger.error("Git sync failed; retrying in %.1fs: %s", self.retry_delay, failure.getErrorMessage())
                    self._arm_timer(self.retry_delay)
                    return None
                return failure

            d.addCallbacks(_on_ok, _on_err)
            return d

        return self.lock.run(_locked_sync)

    def pull_if_clean(self) -> defer.Deferred[None]:
        if not self.remote or self.dirty:
            return defer.succeed(None)

        def _locked_pull() -> defer.Deferred[None]:
            if not self.remote or self.dirty:
                return defer.succeed(None)
            return self._run_blocking(self._pull_worker)

        return self.lock.run(_locked_pull)

    def flush(self) -> defer.Deferred[None]:
        self._cancel_timer()

        def _loop(remaining: int) -> defer.Deferred[None]:
            if not self.dirty or remaining <= 0:
                return defer.succeed(None)
            d = self.commit_and_push(reschedule_on_error=False)
            d.addCallback(lambda _res: _loop(remaining - 1))
            return d

        return _loop(2)
