"""Unit tests for GitMaildirController sync, exclude, rebase retry, and concurrency."""

from __future__ import annotations

import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from twisted.internet import task

from archive_of_our_inbox.backends.git_sync import GitMaildirController, redact_remote_url
from archive_of_our_inbox.backends.maildir_mailbox import MaildirMailbox


def _git(cwd: Path, *args: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        ["git", "-c", f"safe.directory={cwd}", *args],
        cwd=cwd,
        env={
            "PATH": "/usr/local/bin:/usr/bin:/bin",
            "GIT_TERMINAL_PROMPT": "0",
            "GIT_CONFIG_NOSYSTEM": "1",
            "GIT_CONFIG_GLOBAL": "/dev/null",
            "GIT_AUTHOR_NAME": "Test Peer",
            "GIT_AUTHOR_EMAIL": "peer@localhost",
            "GIT_COMMITTER_NAME": "Test Peer",
            "GIT_COMMITTER_EMAIL": "peer@localhost",
        },
        capture_output=True,
        text=True,
        check=True,
    )


class GitControllerTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.bare = self.root / "remote.git"
        self.work = self.root / "work"
        self.peer = self.root / "peer"
        self.bare.mkdir()
        _git(self.bare, "init", "--bare", "-b", "main")
        self.clock = task.Clock()

    def tearDown(self) -> None:
        self.tmp.cleanup()

    def test_ensure_repo_excludes_and_untracks_uidmap(self) -> None:
        _git(self.root, "clone", str(self.bare), str(self.work))
        (self.work / "Maildir" / "new").mkdir(parents=True)
        (self.work / "Maildir" / "new" / "seed").write_bytes(b"Subject: Seed\r\n\r\nhi\r\n")
        (self.work / ".uidmap.json").write_text('{"uidvalidity": 1, "next_uid": 2, "uids": {"seed": 1}}\n')
        _git(self.work, "add", ".")
        _git(self.work, "commit", "-m", "accidental uidmap")
        _git(self.work, "push", "-u", "origin", "main")

        ctrl = GitMaildirController(
            self.work,
            remote=str(self.bare),
            delay_seconds=30.0,
            push_retry_sleep=0.01,
            clock=self.clock,
        )
        ctrl.ensure_repo()

        exclude_text = (self.work / ".git" / "info" / "exclude").read_text(encoding="utf-8")
        self.assertIn(".uidmap.json", exclude_text)
        self.assertTrue((self.work / ".uidmap.json").exists())
        ls_files = _git(self.work, "ls-files", ".uidmap.json").stdout.strip()
        self.assertEqual(ls_files, "")

    def test_commit_and_push_and_pull_if_clean(self) -> None:
        ctrl = GitMaildirController(
            self.work,
            remote=str(self.bare),
            delay_seconds=10.0,
            push_retry_sleep=0.01,
            clock=self.clock,
        )
        ctrl.ensure_repo()
        mbox = MaildirMailbox(
            self.work / "Maildir",
            uidmap_path=self.work / ".uidmap.json",
            on_mutate=ctrl.schedule_sync,
            git_controller=ctrl,
        )
        mbox.addMessage(b"Subject: One\r\n\r\nFirst\r\n")
        self.assertTrue(ctrl.dirty)

        self.clock.advance(10.0)
        self.assertFalse(ctrl.dirty)

        # Verify commit author and that .uidmap.json was never committed.
        author = _git(self.work, "log", "-1", "--format=%an <%ae>").stdout.strip()
        self.assertEqual(author, "Archive of Our Inbox <archive-of-our-inbox@localhost>")
        committed_files = _git(self.work, "show", "--name-only", "--format=", "HEAD").stdout.splitlines()
        self.assertTrue(any(f.startswith("Maildir/") for f in committed_files))
        self.assertNotIn(".uidmap.json", committed_files)

        # Peer pushes a second message to bare remote.
        _git(self.root, "clone", str(self.bare), str(self.peer))
        (self.peer / "Maildir" / "new").mkdir(parents=True, exist_ok=True)
        (self.peer / "Maildir" / "new" / "peer_msg").write_bytes(
            b"Subject: Peer\r\n\r\nFrom peer\r\n"
        )
        _git(self.peer, "add", "Maildir")
        _git(self.peer, "commit", "-m", "peer msg")
        _git(self.peer, "push", "origin", "main")

        # pull_if_clean skips if dirty=True or working tree dirty.
        ctrl.dirty = True
        ctrl.pull_if_clean()
        self.assertFalse((self.work / "Maildir" / "new" / "peer_msg").exists())

        ctrl.dirty = False
        (self.work / "Maildir" / "new" / "untracked_local").write_bytes(b"local\r\n")
        ctrl.pull_if_clean()
        self.assertFalse((self.work / "Maildir" / "new" / "peer_msg").exists())

        (self.work / "Maildir" / "new" / "untracked_local").unlink()
        ctrl.pull_if_clean()
        self.assertTrue((self.work / "Maildir" / "new" / "peer_msg").exists())
        mbox.destroy()

    def test_push_rejection_retries_via_pull_rebase(self) -> None:
        ctrl = GitMaildirController(
            self.work,
            remote=str(self.bare),
            delay_seconds=10.0,
            push_retry_sleep=0.01,
            clock=self.clock,
        )
        ctrl.ensure_repo()

        # Peer pushes first commit so bare remote is non-empty and diverges.
        _git(self.root, "clone", str(self.bare), str(self.peer))
        (self.peer / "Maildir" / "new").mkdir(parents=True, exist_ok=True)
        (self.peer / "Maildir" / "new" / "peer_first").write_bytes(b"Subject: P\r\n\r\np\r\n")
        _git(self.peer, "add", "Maildir")
        _git(self.peer, "commit", "-m", "peer first")
        _git(self.peer, "push", "-u", "origin", "main")

        # Local adds a different file and forces pull_rebase to skip ONLY on the initial call,
        # forcing a real non-fast-forward rejection on attempt 1!
        (self.work / "Maildir" / "new" / "local_msg").write_bytes(b"Subject: L\r\n\r\nl\r\n")
        ctrl.schedule_sync("test")

        orig_pull_rebase = ctrl._pull_rebase
        call_count = 0

        def _skip_first_pull_rebase() -> None:
            nonlocal call_count
            call_count += 1
            if call_count == 1:
                return
            orig_pull_rebase()

        with mock.patch.object(ctrl, "_pull_rebase", side_effect=_skip_first_pull_rebase):
            self.clock.advance(10.0)

        self.assertGreaterEqual(call_count, 2)
        self.assertFalse(ctrl.dirty)
        self.assertTrue((self.work / "Maildir" / "new" / "peer_first").exists())
        self.assertTrue((self.work / "Maildir" / "new" / "local_msg").exists())

    def test_concurrent_schedule_sync_keeps_dirty_and_reschedules(self) -> None:
        ctrl = GitMaildirController(
            self.work,
            remote="",
            delay_seconds=15.0,
            clock=self.clock,
        )
        ctrl.ensure_repo()
        (self.work / "Maildir" / "new" / "msg1").write_bytes(b"Subject: 1\r\n\r\n1\r\n")
        ctrl.schedule_sync("first")

        orig_sync = ctrl._sync_worker

        def _sync_with_concurrent_mutation() -> None:
            orig_sync()
            ctrl.schedule_sync("mid-sync")

        with mock.patch.object(ctrl, "_sync_worker", side_effect=_sync_with_concurrent_mutation):
            self.clock.advance(15.0)

        self.assertTrue(ctrl.dirty)
        self.assertIsNotNone(ctrl.timer)
        self.assertTrue(ctrl.timer.active())

    def test_redact_remote_url_and_git_logging(self) -> None:
        self.assertEqual(
            redact_remote_url("https://alice:s3cr3t@github.com/org/repo.git"),
            "https://alice:***@github.com/org/repo.git",
        )
        self.assertEqual(
            redact_remote_url("ssh://user:pw@example.com/repo.git"),
            "ssh://user:***@example.com/repo.git",
        )
        self.assertEqual(
            redact_remote_url("git@github.com:org/repo.git"),
            "git@github.com:org/repo.git",
        )
        self.assertEqual(redact_remote_url("/tmp/bare.git"), "/tmp/bare.git")

        with self.assertLogs("archive_of_our_inbox.backends.git_sync", level="INFO") as cm:
            ctrl = GitMaildirController(
                self.work,
                remote=str(self.bare),
                delay_seconds=10.0,
                push_retry_sleep=0.01,
                clock=self.clock,
            )
            ctrl.ensure_repo()
            (self.work / "Maildir" / "new" / "m1").write_bytes(b"Subject: M1\r\n\r\n1\r\n")
            ctrl.schedule_sync("store")
            self.clock.advance(10.0)

            _git(self.root, "clone", str(self.bare), str(self.peer))
            (self.peer / "Maildir" / "new" / "peer_m2").write_bytes(b"Subject: P2\r\n\r\n2\r\n")
            _git(self.peer, "add", "Maildir")
            _git(self.peer, "commit", "-m", "peer update")
            _git(self.peer, "push", "origin", "main")
            ctrl.pull_if_clean()

        joined = "\n".join(cm.output)
        for expected in (
            "Git initialized repository",
            "Git configured remote origin=",
            "Git sync scheduled",
            "Git commit",
            "Git push:",
            "Git pull: updated",
        ):
            self.assertIn(expected, joined)

    def test_run_git_disables_auto_gc_and_maintenance(self) -> None:
        ctrl = GitMaildirController(self.work, remote="", clock=self.clock)
        self.work.mkdir(parents=True, exist_ok=True)
        fake_proc = subprocess.CompletedProcess(["git"], 0, stdout="", stderr="")
        with mock.patch("subprocess.run", return_value=fake_proc) as mocked_run:
            ctrl._run_git("status")
        cmd = mocked_run.call_args.args[0]
        self.assertIn("gc.auto=0", cmd)
        self.assertIn("gc.autoDetach=false", cmd)
        self.assertIn("maintenance.auto=false", cmd)
        self.assertIn("maintenance.autoDetach=false", cmd)


if __name__ == "__main__":
    unittest.main()
