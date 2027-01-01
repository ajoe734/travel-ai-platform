#!/usr/bin/env python3
"""Acceptance tests for reclaiming worker scratch space.

/tmp filled three development hosts because nothing in the supervisor owned
it. The cases that matter are the ways a sweep does damage: deleting what a
live process, an active run, a registered worktree or an open card still uses,
or deleting git work that exists nowhere else.
"""
from __future__ import annotations

import errno
import getpass
import json
import os
import socket
import subprocess
import sys
import tarfile
import time
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import mock

from common import apply_worker_unit_env
from control_plane.infra import scratch_cleanup as scratch

GIT_ENV = {
    **{key: value for key, value in os.environ.items() if not key.startswith("GIT_")},
    "GIT_AUTHOR_NAME": "t", "GIT_AUTHOR_EMAIL": "t@example.invalid",
    "GIT_COMMITTER_NAME": "t", "GIT_COMMITTER_EMAIL": "t@example.invalid",
}


def git(cwd: Path, *args: str) -> str:
    return subprocess.run(
        ["git", "-C", str(cwd), *args], check=True, capture_output=True, text=True, env=GIT_ENV).stdout


class ScratchCase(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        base = Path(self._tmp.name).resolve()
        self.root = base / "scratch"
        self.repo = base / "repo"
        self.proc = base / "proc"
        self.archives = base / "archives"
        for path in (self.root, self.repo, self.proc):
            path.mkdir()
        git(self.repo, "init", "-q", "-b", "main")
        git(self.repo, "commit", "-q", "--allow-empty", "-m", "seed")
        # Entries are created now; the clock moves instead, because a ctime
        # cannot be set back and the sweep honours ctime.
        self.offset = 0.0
        real = time.time
        patcher = mock.patch.object(scratch.time, "time", lambda: real() + self.offset)
        patcher.start()
        self.addCleanup(patcher.stop)
        self.config = {
            "paths": {
                "state_file": str(self.repo / ".orchestrator/state.json"),
                "status_file": str(self.repo / "ai-status.json"),
                "activity_log": str(self.repo / "ai-activity-log.jsonl"),
            },
            # No spare space is asked for: the host running the tests may be full.
            "supervisor": {"scratch_cleanup": {
                "root": str(self.root), "archive_root": str(self.archives), "archive_min_free_gb": 0}},
        }

    def entry(self, name: str) -> Path:
        path = self.root / name
        path.mkdir(parents=True)
        (path / "file").write_text("x" * 128, encoding="utf-8")
        return path

    def clone(self, name: str) -> Path:
        path = self.root / name
        git(self.repo, "clone", "-q", str(self.repo), str(path))
        return path

    def dirty_clone(self, name: str = "dirty") -> Path:
        path = self.clone(name)
        (path / "new.txt").write_text("only copy", encoding="utf-8")
        return path

    def archived(self) -> list[Path]:
        return sorted(self.archives.iterdir()) if self.archives.exists() else []

    def sweep(self, *, hours: float = 30.0, state=None, documents=(), apply=True, failures=0, **settings):
        self.offset = hours * 3600.0
        self.config["supervisor"]["scratch_cleanup"].update(settings)
        sweep = scratch.Sweep(
            scratch.scratch_cleanup_settings(self.config),
            repo_root=self.repo, state=state or {}, documents=documents, apply=apply, proc=self.proc,
        )
        report = sweep.run()
        self.assertEqual(len(report["errors"]), failures, report["errors"])
        return report


class SweepTests(ScratchCase):
    def test_idle_entry_is_removed_and_reported(self) -> None:
        path = self.entry("round-1")
        loose = self.root / "notes.txt"
        loose.write_text("x", encoding="utf-8")
        report = self.sweep()
        self.assertFalse(path.exists() or loose.exists())
        self.assertEqual(report["removed"], 2)
        self.assertGreater(report["bytes"], 0)

    def test_recent_entry_is_kept(self) -> None:
        path = self.entry("round-1")
        self.assertEqual(self.sweep(hours=23)["kept"], {"recent": 1})
        self.assertTrue(path.exists())

    def test_old_mtimes_from_an_unpacked_archive_do_not_make_it_idle(self) -> None:
        path = self.entry("unpacked")
        for item in (path / "file", path):
            os.utime(item, (1, 1))
        self.assertEqual(self.sweep(hours=1)["kept"], {"recent": 1})

    def test_dry_run_reports_without_deleting(self) -> None:
        path = self.entry("round-1")
        report = self.sweep(apply=False)
        self.assertEqual((report["removed"], report["applied"]), (1, False))
        self.assertTrue(path.exists())

    def test_thresholds_come_from_the_config(self) -> None:
        path = self.entry("round-1")
        self.sweep(hours=30, idle_hours=48)
        self.assertTrue(path.exists())
        self.sweep(hours=30, idle_hours=24, exclude=["round-*"])
        self.assertTrue(path.exists())

    def test_excluded_names_and_special_files_are_kept(self) -> None:
        names = ("claude-1001", ".X11-unix", "tmux-1001", "repo-worktree-archive", "refresh.lock")
        paths = [self.entry(name) for name in names]
        fifo = self.root / "pipe"
        os.mkfifo(fifo)
        self.assertEqual(self.sweep(hours=999)["removed"], 0)
        self.assertTrue(all(path.exists() for path in [*paths, fifo]))

    def test_named_worker_copies_are_not_mistaken_for_the_cli_session_store(self) -> None:
        path = self.entry("claude-pax-sms-review")
        self.sweep()
        self.assertFalse(path.exists())

    def test_entries_used_by_a_process_are_kept(self) -> None:
        process = self.proc / "4242"
        (process / "fd").mkdir(parents=True)
        for name in ("by-cwd", "by fd", "by-argv", "by-env"):
            self.entry(name)
        (process / "cwd").symlink_to(self.root / "by-cwd")
        (process / "fd" / "3").symlink_to(self.root / "by fd" / "file")
        (process / "cmdline").write_bytes(b"node\0" + str(self.root / "by-argv/x.js").encode() + b"\0")
        (process / "environ").write_bytes(b"TMPDIR=" + str(self.root / "by-env").encode() + b"\0A=b\0")
        self.assertEqual(self.sweep(hours=999)["kept"], {"in_use": 4})

    def test_real_process_table_is_understood(self) -> None:
        path = self.entry("live")
        child = subprocess.Popen([sys.executable, "-c", "import sys; sys.stdin.read()"], cwd=path, stdin=subprocess.PIPE)
        self.addCleanup(child.wait)
        self.addCleanup(child.stdin.close)
        self.proc = Path("/proc")
        self.assertEqual(self.sweep(hours=999)["kept"], {"in_use": 1})

    def test_registered_worktree_is_kept_however_old(self) -> None:
        nested = self.root / "holder" / "tree"
        git(self.repo, "worktree", "add", "-q", "--detach", str(nested))
        self.assertEqual(self.sweep(hours=9999)["removed"], 0)
        self.assertTrue(nested.exists())

    def test_worktree_of_another_repository_is_kept(self) -> None:
        other = self.repo.parent / "other"
        git(self.repo, "clone", "-q", str(self.repo), str(other))
        git(other, "worktree", "add", "-q", "--detach", str(self.root / "tree"))
        self.assertEqual(self.sweep(hours=9999)["kept"], {"git_worktree": 1})

    def test_unreadable_worktree_list_stops_the_sweep(self) -> None:
        path = self.entry("round-1")
        (self.repo / ".git" / "HEAD").unlink()
        with self.assertRaises(RuntimeError):
            self.sweep()
        self.assertTrue(path.exists())

    def test_unsaved_git_work_gets_the_longer_period(self) -> None:
        clone = self.root / "clone"
        git(self.repo, "clone", "-q", str(self.repo), str(clone))
        dirty = self.root / "dirty"
        git(self.repo, "clone", "-q", str(self.repo), str(dirty))
        (dirty / "new.txt").write_text("x", encoding="utf-8")
        ahead = self.root / "ahead"
        git(self.repo, "clone", "-q", str(self.repo), str(ahead))
        git(ahead, "commit", "-q", "--allow-empty", "-m", "local only")
        self.assertEqual(self.sweep(hours=30)["kept"], {"unsaved_git": 2})
        self.assertFalse(clone.exists())
        self.assertEqual(self.sweep(hours=80)["removed"], 2)

    def test_path_mentioned_by_the_board_gets_the_longer_period(self) -> None:
        path = self.entry("evidence")
        note = json.dumps({"next": f"see {path}/file."})
        self.assertEqual(self.sweep(hours=30, documents=[note])["kept"], {"mentioned": 1})
        self.assertEqual(self.sweep(hours=80, documents=[note])["removed"], 1)

    def test_mention_is_found_whatever_punctuation_follows_it(self) -> None:
        # The board is written in Chinese: no space ends the path.
        path = self.root / "gate.patch"
        for after in ("（SHA-256 d5d0）", "。正常合併", "，另見", "、", ".", "** ", "|", "\\n", ""):
            with self.subTest(after=after):
                path.write_text("x", encoding="utf-8")
                note = f"修法在 {path}{after}"
                self.assertEqual(self.sweep(hours=30, documents=[note])["kept"], {"mentioned": 1})

    def test_mention_of_a_longer_name_does_not_count(self) -> None:
        path = self.entry("dev5")
        self.assertEqual(self.sweep(hours=30, documents=[f"see {path}-2, {path}_b and {path}6"])["removed"], 1)

    def test_mentioned_pytest_run_gets_the_longer_period(self) -> None:
        base = f"pytest-of-{getpass.getuser()}"
        runs = [self.entry(f"{base}/pytest-{number}") for number in (1, 2, 12)]
        report = self.sweep(hours=30, documents=[f"log: {runs[0]}/file"], pytest_keep_runs=1)
        self.assertEqual((report["kept"], report["removed"]), ({"mentioned": 1}, 1))
        self.assertTrue(runs[0].exists())

    def test_process_argument_with_unusual_characters_is_in_use(self) -> None:
        process = self.proc / "4242"
        process.mkdir()
        path = self.entry("run (1), copy")
        (process / "cmdline").write_bytes(b"node\0" + str(path / "x.js").encode() + b"\0")
        self.assertEqual(self.sweep(hours=999)["kept"], {"in_use": 1})

    def test_directory_of_a_live_unix_socket_is_in_use(self) -> None:
        # The descriptor of a bound socket reads "socket:[inode]", not a path.
        path = self.entry("daemon")
        server = socket.socket(socket.AF_UNIX)
        self.addCleanup(server.close)
        server.bind(str(path / "s"))
        server.listen()
        (self.proc / "net").mkdir()
        table = Path("/proc/net/unix").read_text(encoding="utf-8")
        self.assertIn(str(path / "s"), table)
        (self.proc / "net" / "unix").write_text(table, encoding="utf-8")
        self.assertEqual(self.sweep(hours=999)["kept"], {"in_use": 1})

    def test_mount_points_are_kept(self) -> None:
        # A bind mount shares the device number, and a mounted entry is its own
        # device throughout, so neither shows up in a walk.
        self.entry("bucket")
        self.entry("holder/bind mount")
        (self.proc / "self").mkdir()
        (self.proc / "self" / "mountinfo").write_text("".join(
            f"9{index} 1 8:1 / {str(target).replace(' ', chr(92) + '040')} rw - ext4 /dev/sda1 rw\n"
            for index, target in enumerate((self.root / "bucket", self.root / "holder/bind mount"))
        ), encoding="utf-8")
        self.assertEqual(self.sweep(hours=999)["kept"], {"mount": 2})

    def test_stashed_work_gets_the_longer_period(self) -> None:
        clone = self.root / "clone"
        git(self.repo, "clone", "-q", str(self.repo), str(clone))
        (clone / "new.txt").write_text("x", encoding="utf-8")
        git(clone, "stash", "-q", "--include-untracked")
        self.assertEqual(self.sweep(hours=30)["kept"], {"unsaved_git": 1})

    def test_bare_repository_is_recognised(self) -> None:
        git(self.repo, "clone", "-q", "--bare", str(self.repo), str(self.root / "bare"))
        self.assertEqual(self.sweep(hours=30)["kept"], {"unsaved_git": 1})
        git(self.root / "bare", "worktree", "add", "-q", "--detach", str(self.repo.parent / "tree"))
        self.assertEqual(self.sweep(hours=9999)["kept"], {"git_worktree": 1})

    def test_deeply_nested_worktree_is_kept(self) -> None:
        other = self.repo.parent / "other"
        git(self.repo, "clone", "-q", str(self.repo), str(other))
        nested = self.root / "a/b/c/d/e/tree"
        git(other, "worktree", "add", "-q", "--detach", str(nested))
        self.assertEqual(self.sweep(hours=9999)["kept"], {"git_worktree": 1})

    def test_symlink_is_removed_without_touching_its_target(self) -> None:
        target = self.repo.parent / "target"
        target.mkdir()
        (target / "keep").write_text("x", encoding="utf-8")
        (self.root / "link").symlink_to(target)
        self.assertEqual(self.sweep()["removed"], 1)
        self.assertTrue((target / "keep").exists())

    def test_read_only_directories_are_removed(self) -> None:
        path = self.entry("modcache")
        path.chmod(0o500)
        self.sweep()
        self.assertFalse(path.exists())

    def test_removal_does_not_change_the_mode_of_a_file_linked_elsewhere(self) -> None:
        # `git clone` and pnpm hard-link into the copy; the inode is shared.
        shared = self.repo.parent / "shared"
        shared.write_text("x", encoding="utf-8")
        shared.chmod(0o444)
        path = self.entry("copy")
        (path / "file").unlink()
        os.link(shared, path / "linked")
        path.chmod(0o500)
        self.sweep()
        self.assertFalse(path.exists())
        self.assertEqual(shared.stat().st_mode & 0o777, 0o444)

    def test_an_entry_that_cannot_be_removed_does_not_stop_the_sweep(self) -> None:
        """A container leaves files of another account: the entry's own rmdir then fails."""
        stuck, later = self.entry("stuck"), self.entry("later")
        os.utime(stuck, (1, 1))  # The sweep starts with the oldest.
        real = os.rmdir

        def rmdir(path, *args, **kwargs):
            if os.fspath(path) == str(stuck):
                raise OSError(errno.ENOTEMPTY, "Directory not empty", str(stuck))
            return real(path, *args, **kwargs)

        with mock.patch.object(os, "rmdir", rmdir):
            report = self.sweep(failures=1)
        self.assertEqual((report["removed"], report["kept"]), (1, {"failed": 1}))
        self.assertIn("not fully removed", report["errors"][0])
        self.assertEqual((stuck.exists(), later.exists()), (True, False))

    def test_newest_pytest_runs_are_kept(self) -> None:
        base = f"pytest-of-{getpass.getuser()}"
        for number in (1, 2, 9, 10, 11):
            self.entry(f"{base}/pytest-{number}")
        self.assertEqual(self.sweep(hours=30)["removed"], 2)
        left = sorted(path.name for path in (self.root / base).iterdir())
        self.assertEqual(left, ["pytest-10", "pytest-11", "pytest-9"])

    def test_run_out_of_time_is_reported(self) -> None:
        path = self.entry("round-1")
        self.assertTrue(self.sweep(max_runtime_seconds=0)["truncated"])
        self.assertTrue(path.exists())

    def test_root_that_holds_the_repository_or_home_is_refused(self) -> None:
        for root in ("/", str(self.repo.parent), str(self.repo), str(Path.home())):
            with self.subTest(root=root), self.assertRaises(RuntimeError):
                self.sweep(root=root)


class UnsavedWorkTests(ScratchCase):
    """Past every limit: unsaved git work leaves only as a proven archive."""

    def during_verification(self, action):
        """Run `action(archive file)` when the sweep opens its archive to check it."""
        real = tarfile.open

        def opened(name=None, mode="r", *args, **kwargs):
            if mode.startswith("r") and name is not None:
                action(Path(name))
            return real(name, mode, *args, **kwargs)

        return mock.patch("tarfile.open", opened)

    def assert_kept(self, path: Path, reason: str, **sweep) -> None:
        self.assertEqual(self.sweep(hours=9999, **sweep)["kept"], {reason: 1})
        self.assertEqual((path / "new.txt").read_text(encoding="utf-8"), "only copy")
        self.assertEqual(self.archived(), [])

    def test_every_kind_of_unsaved_work_can_be_restored(self) -> None:
        dirty = self.dirty_clone()
        (dirty / "staged.txt").write_text("index", encoding="utf-8")
        git(dirty, "add", "staged.txt")
        (dirty / "staged.txt").write_text("tree", encoding="utf-8")
        (dirty / "tool.sh").write_text("x", encoding="utf-8")
        (dirty / "tool.sh").chmod(0o755)
        (dirty / "dangling").symlink_to("/nowhere")
        (dirty / "中文 檔名.md").write_text("x", encoding="utf-8")
        ahead = self.clone("ahead")
        git(ahead, "commit", "-q", "--allow-empty", "-m", "local only")
        stashed = self.dirty_clone("stashed")
        git(stashed, "stash", "-q", "--include-untracked")
        detached = self.clone("detached")
        git(detached, "checkout", "-q", "--detach")
        git(detached, "commit", "-q", "--allow-empty", "-m", "on no branch")
        nested = self.root / "holder" / "deep"
        nested.parent.mkdir()
        self.dirty_clone("holder/deep/tree")
        bare = self.root / "bare"
        git(self.repo, "clone", "-q", "--bare", str(self.repo), str(bare))
        locked = self.dirty_clone("locked")
        (locked / "ro").mkdir()
        (locked / "ro" / "file").write_text("x", encoding="utf-8")
        (locked / "ro").chmod(0o500)

        def picture(path: Path) -> list[str]:
            state = [git(path, "log", "--format=%H %s", "HEAD", "--all"), git(path, "for-each-ref")]
            if path.name != "bare":
                state.append(git(path, "--no-optional-locks", "status", "--porcelain", "--untracked-files=all"))
                state.append(git(path, "diff"))
            return state

        names = ("dirty", "ahead", "stashed", "detached", "holder/deep/tree", "bare", "locked")
        before = {name: picture(self.root / name) for name in names}
        self.assertEqual(self.sweep(hours=9999)["removed"], len(names))
        self.assertEqual(list(self.root.iterdir()), [])
        self.assertEqual(len(self.archived()), len(names))
        self.assertEqual(self.archives.stat().st_mode & 0o777, 0o700)
        # As the module documents it: unpack below the scratch root.
        for archive in self.archived():
            subprocess.run(["tar", "-xpzf", str(archive), "-C", str(self.root)], check=True)
        self.assertEqual({name: picture(self.root / name) for name in names}, before)
        self.assertEqual((dirty / "tool.sh").stat().st_mode & 0o777, 0o755)
        self.assertEqual(os.readlink(dirty / "dangling"), "/nowhere")
        (locked / "ro").chmod(0o700)

    def test_removal_log_names_the_archive(self) -> None:
        self.dirty_clone()
        self.offset = 9999 * 3600.0
        logged: list[dict] = []
        scratch.Sweep(
            scratch.scratch_cleanup_settings(self.config), repo_root=self.repo, state={},
            apply=True, proc=self.proc, record=logged.append,
        ).run()
        self.assertEqual([entry.get("archive") for entry in logged], [str(path) for path in self.archived()])
        self.assertEqual(len(logged), 1)

    def test_saved_clone_is_not_archived(self) -> None:
        self.clone("clone")
        self.assertEqual(self.sweep(hours=9999)["removed"], 1)
        self.assertEqual(self.archived(), [])

    def test_dry_run_archives_nothing(self) -> None:
        path = self.dirty_clone()
        self.assertEqual(self.sweep(hours=9999, apply=False)["removed"], 1)
        self.assertTrue(path.exists())
        self.assertFalse(self.archives.exists())

    def test_kept_when_the_archive_cannot_be_written(self) -> None:
        path = self.dirty_clone()
        blocker = self.repo.parent / "blocker"
        blocker.write_text("a file, not a directory", encoding="utf-8")
        other = self.entry("round-1")
        self.assert_kept(path, "archive_failed", failures=1, archive_root=str(blocker / "archives"))
        self.assertFalse(other.exists())

    def test_kept_when_no_archive_directory_is_known(self) -> None:
        path = self.dirty_clone()
        self.assert_kept(path, "archive_failed", failures=1, archive_root=None)

    def test_kept_when_space_is_short(self) -> None:
        path = self.dirty_clone()
        with mock.patch.object(scratch.shutil, "disk_usage", return_value=mock.Mock(free=1024 ** 3)):
            self.assert_kept(path, "archive_failed", failures=1, archive_min_free_gb=1)

    def test_kept_when_a_file_cannot_be_read(self) -> None:
        path = self.dirty_clone()
        (path / "secret").write_text("x", encoding="utf-8")
        (path / "secret").chmod(0)
        if os.access(path / "secret", os.R_OK):
            self.skipTest("this user reads everything")
        self.assert_kept(path, "archive_failed", failures=1)

    def test_kept_when_the_archive_is_damaged(self) -> None:
        path = self.dirty_clone()
        with self.during_verification(lambda archive: os.truncate(archive, archive.stat().st_size // 2)):
            self.assert_kept(path, "archive_failed", failures=1)

    def test_kept_when_the_archive_unpacks_to_something_else(self) -> None:
        path = self.dirty_clone()
        for change in ("content", "missing"):
            def swap(archive: Path) -> None:
                copy = self.repo.parent / f"copy-{change}" / "dirty"
                subprocess.run(["cp", "-a", str(path), f"{copy.parent}/"], check=True)
                if change == "content":
                    (copy / "new.txt").write_text("only c0py", encoding="utf-8")
                else:
                    (copy / "new.txt").unlink()
                subprocess.run(["tar", "-czf", str(archive), "-C", str(copy.parent), "dirty"], check=True)

            with self.subTest(change=change):
                (self.repo.parent / f"copy-{change}").mkdir()
                with self.during_verification(swap):
                    self.assert_kept(path, "archive_failed", failures=1)

    def test_kept_when_it_changes_while_being_archived(self) -> None:
        path = self.dirty_clone()
        with self.during_verification(lambda _archive: (path / "late.txt").write_text("x", encoding="utf-8")):
            self.assert_kept(path, "changed")
        self.assertTrue((path / "late.txt").exists())

    def test_kept_when_a_process_enters_it_while_it_is_archived(self) -> None:
        path = self.dirty_clone()

        def enter(_archive: Path) -> None:
            (self.proc / "4242").mkdir()
            (self.proc / "4242" / "cwd").symlink_to(path)

        with self.during_verification(enter):
            self.assert_kept(path, "in_use")

    def test_saved_clone_that_gains_work_before_removal_is_kept(self) -> None:
        path = self.clone("clone")
        real = scratch.Sweep.unsaved_git

        def then_edited(git_entry: Path) -> bool:
            unsaved = real(git_entry)
            (path / "new.txt").write_text("only copy", encoding="utf-8")
            return unsaved

        with mock.patch.object(scratch.Sweep, "unsaved_git", staticmethod(then_edited)):
            self.assert_kept(path, "changed")

    def test_clone_that_borrows_objects_from_elsewhere_is_kept(self) -> None:
        # Its archive would hold commits whose parents live in the other one.
        path = self.root / "borrower"
        git(self.repo, "clone", "-q", "--shared", str(self.repo), str(path))
        (path / "new.txt").write_text("only copy", encoding="utf-8")
        self.assert_kept(path, "git_alternates")

    def test_broken_repository_inside_a_saved_one_counts_as_unsaved(self) -> None:
        # Git walks up from a repository it cannot read and answers for the
        # one around it, which is clean because it ignores the inner one.
        (self.repo / ".gitignore").write_text("inner/\n", encoding="utf-8")
        git(self.repo, "add", ".gitignore")
        git(self.repo, "commit", "-q", "-m", "ignore")
        outer = self.clone("outer")
        git(self.repo, "clone", "-q", str(self.repo), str(outer / "inner"))
        (outer / "inner" / ".git" / "HEAD").unlink()
        self.assertEqual(self.sweep(hours=30)["kept"], {"unsaved_git": 1})

    def test_untracked_files_count_even_when_git_is_told_to_hide_them(self) -> None:
        git(self.dirty_clone(), "config", "status.showUntrackedFiles", "no")
        self.assertEqual(self.sweep(hours=30)["kept"], {"unsaved_git": 1})

    def test_leftovers_of_a_killed_sweep_are_cleared(self) -> None:
        self.archives.mkdir()
        (self.archives / ".partial").mkdir()
        (self.archives / ".partial" / "half.tar.gz").write_text("x", encoding="utf-8")
        self.sweep()
        self.assertEqual(self.archived(), [])

    def test_archives_below_the_swept_directory_are_refused(self) -> None:
        # A later sweep would delete them.
        path = self.dirty_clone()
        with self.assertRaises(RuntimeError):
            self.sweep(hours=9999, archive_root=str(self.root / "archives"))
        self.assertTrue(path.exists())


class RunDirectoryTests(ScratchCase):
    def test_default_root_is_the_shared_directory_even_inside_a_worker(self) -> None:
        inside = scratch.run_scratch_dir(self.root, "claude-1")
        with mock.patch.object(scratch.tempfile, "gettempdir", return_value=str(inside)):
            settings = scratch.scratch_cleanup_settings({"supervisor": {"scratch_cleanup": {"enabled": True}}})
        self.assertEqual(settings["root"], str(self.root))

    def test_worker_env_points_at_a_private_directory(self) -> None:
        env = {"TMPDIR": "/elsewhere"}
        apply_worker_unit_env(env, self.config, "claude-1", {})
        path = Path(env["TMPDIR"])
        self.assertEqual(path.parent, self.root)
        self.assertEqual(path.stat().st_mode & 0o777, 0o700)
        self.assertEqual((env["TMP"], env["TEMP"]), (str(path), str(path)))
        self.assertLessEqual(len(path.name), 15)

    def test_env_is_untouched_when_disabled_or_unavailable(self) -> None:
        for change in ({"enabled": False}, {"enabled": True, "run_dirs": False},
                       {"run_dirs": True, "root": str(self.root / "missing")}):
            self.config["supervisor"]["scratch_cleanup"].update(change)
            env: dict[str, str] = {}
            self.assertIsNone(scratch.apply_run_scratch_env(env, self.config, "claude-1"))
            self.assertEqual(env, {})

    def test_a_planted_symlink_is_not_used(self) -> None:
        scratch.run_scratch_dir(self.root, "claude-1").symlink_to(self.repo)
        env: dict[str, str] = {}
        self.assertIsNone(scratch.apply_run_scratch_env(env, self.config, "claude-1"))
        self.assertEqual(env, {})

    def test_directory_outlives_the_run_only_by_the_grace_period(self) -> None:
        path = scratch.apply_run_scratch_env({}, self.config, "claude-1")
        running = {"workers": {"claude-1": {"status": "running"}}}
        ended = {"workers": {"claude-1": {"status": "completed"}}}
        self.assertEqual(self.sweep(hours=999, state=running)["kept"], {"active_run": 1})
        self.assertEqual(self.sweep(hours=5, state=ended)["kept"], {"recent": 1})
        self.assertEqual(self.sweep(hours=7, state=ended)["removed"], 1)
        self.assertFalse(path.exists())


class SupervisorTests(ScratchCase):
    def setUp(self) -> None:
        super().setUp()
        (self.repo / ".orchestrator").mkdir()
        (self.repo / ".orchestrator/state.json").write_text("{}", encoding="utf-8")
        (self.repo / "ai-status.json").write_text("{}", encoding="utf-8")

    def test_reference_decisions(self) -> None:
        """SCRATCH_BENCH=1 使用 3 MB 合成看板，計時包含建立索引與刪除前複查。"""
        large = os.getenv("SCRATCH_BENCH") == "1"
        paths = {name: self.entry(name) for name in (
            "open", "alias", "closed", "lease", "busy", "unused", "open-2",
        )}
        paths["dirty"] = self.dirty_clone()
        (self.repo / "link").symlink_to(paths["alias"])
        (self.proc / "1234").mkdir()
        (self.proc / "1234/cwd").symlink_to(paths["busy"])
        board = {"tasks": [
            {"id": "A", "status": "review", "artifacts": [
                f"附件在 {paths['open']}/file。", "link/file",
            ]},
            {"id": "B", "status": "done", "next": str(paths["closed"])},
        ]}
        board["tasks"].extend(
            {"id": f"T-{i}", "status": "review" if i % 10 == 0 else "done",
             "artifacts": [f"docs/group-{i}/evidence"], "summary": "offline test. " * 94}
            for i in range(2000 if large else 10)
        )
        state = {"leases": {str(paths["lease"]): {}}}
        status_text = json.dumps(board, indent=2)
        if large:
            self.assertLessEqual(len(status_text), 3_000_000)
            status_text = status_text.ljust(3_000_000)
        state_text = json.dumps(state)
        status_file = self.repo / "ai-status.json"
        state_file = self.repo / ".orchestrator/state.json"
        status_file.write_text(status_text)
        state_file.write_text(state_text)
        self.offset = 30 * 3600.0
        start = time.perf_counter()
        sweep = scratch.Sweep(
            scratch.scratch_cleanup_settings(self.config), repo_root=self.repo, state=state,
            state_file=state_file, status_file=status_file, documents=(state_text, status_text),
            open_documents=scratch.open_task_texts(board), apply=True, proc=self.proc,
        )
        report = sweep.run()
        elapsed = time.perf_counter() - start
        results = {name: path.exists() for name, path in paths.items()}
        if large:
            print(status_file.stat().st_size, len(paths), elapsed, elapsed / len(paths), results, report)
        self.assertEqual(report["errors"], [])
        self.assertEqual(report["kept"], {
            "open_task": 2, "mentioned": 1, "active_run": 1, "in_use": 1, "unsaved_git": 1,
        })
        self.assertEqual(results, {name: name not in {"unused", "open-2"} for name in paths})
        self.assertEqual({e["name"] for e in sweep.entries}, {"unused", "open-2"})

    def test_cli_resumes_after_timeout_and_revisits_kept_entries(self) -> None:
        # 每次跑一個完整項目後才耗盡時間，跨程序驗證續掃及繞回。
        first, second, last = (self.entry(name) for name in ("old", "middle", "last"))
        for index, path in enumerate((first, second, last), 1):
            os.utime(path, (index, index))
        board = {"tasks": [{"id": "A", "status": "review", "next": str(first)}]}
        (self.repo / "ai-status.json").write_text(json.dumps(board))
        settings = scratch.scratch_cleanup_settings(self.config)
        settings.update(idle_hours=0, protected_idle_hours=0)
        code = """
import runpy, sys
from control_plane.infra import scratch_cleanup as sc
consider = sc.Sweep.consider
def one(self, path, name, idle_hours):
    print(name)
    consider(self, path, name, idle_hours)
    self.deadline = 0
sc.Sweep.consider = one
sys.argv = [str(sc.LAUNCHER), *sys.argv[1:]]
runpy.run_path(sys.argv[0], run_name="__main__")
"""
        def run(*flags):
            result = subprocess.run(
                [sys.executable, "-c", code, "--settings", json.dumps(settings),
                 "--repo-root", str(self.repo), "--state-file", str(self.repo / ".orchestrator/state.json"),
                 "--status-file", str(self.repo / "ai-status.json"),
                 "--report-dir", str(self.repo / ".orchestrator/scratch-cleanup"), *flags],
                cwd=scratch.LAUNCHER.parents[1], capture_output=True, text=True, timeout=60,
            )
            self.assertEqual(result.returncode, 0, result.stderr)
            name, report = result.stdout.splitlines()
            self.assertEqual(json.loads(report)["errors"], [])
            return name

        self.assertEqual(run("--apply"), "old")
        run()  # 預覽不能消耗進度。
        self.assertEqual(run("--apply"), "middle")
        self.assertFalse(second.exists())
        self.assertEqual(run("--apply"), "last")
        self.assertFalse(last.exists())
        self.assertTrue(first.exists())
        (self.repo / "ai-status.json").write_text("{}")
        self.assertEqual(run("--apply"), "old")
        self.assertFalse(first.exists())

    def test_unchanged_inputs_are_parsed_once_but_retargeted_alias_is_live(self) -> None:
        target = self.entry("target")
        os.utime(target, (1, 1))
        for name in ("unused-1", "unused-2"):
            self.entry(name)
        link = self.repo / "evidence"
        link.symlink_to(self.repo)
        board = self.repo / "ai-status.json"
        board.write_text(json.dumps({"tasks": [{"id": "live", "next": "evidence/file"}]}))
        state = self.repo / ".orchestrator/state.json"
        self.offset = 30 * 3600.0
        with mock.patch.object(scratch.json, "loads", wraps=json.loads) as loads, \
                mock.patch.object(scratch, "_reference_tokens", wraps=scratch._reference_tokens) as tokenize:
            sweep = scratch.Sweep(
                scratch.scratch_cleanup_settings(self.config), repo_root=self.repo,
                status_file=board, state_file=state, proc=self.proc, apply=True,
            )
            process_texts = sweep._process_texts
            def scan():
                if scan_count.call_count == 2:
                    link.unlink()
                    link.symlink_to(target)
                return process_texts()

            with mock.patch.object(sweep, "_process_texts", side_effect=scan) as scan_count:
                report = sweep.run()
            self.assertEqual(loads.call_count, 2)
            groups = [call.args[0] for call in tokenize.call_args_list]
            self.assertEqual(len(groups), len(set(groups)))
        self.assertTrue(target.exists())
        self.assertEqual(report["kept"], {"open_task": 1})
        self.assertEqual(report["removed"], 2)
        self.assertEqual(report["errors"], [])

    def test_cursor_resumes_inside_pytest_base_and_ignores_untrusted_paths(self) -> None:
        base = f"pytest-of-{getpass.getuser()}"
        oldest, kept, latest = [self.entry(f"{base}/pytest-{n}") for n in (1, 2, 3)]
        cursor = self.repo / "cursor.json"
        outside = self.repo / "outside"
        outside.mkdir()
        cursor.write_text(json.dumps({"root": str(self.root), "next": str(outside), "mtime_ns": 0}))
        settings = scratch.scratch_cleanup_settings(self.config)
        settings["pytest_keep_runs"] = 1
        self.offset = 30 * 3600.0
        for expected in (kept, oldest):
            sweep = scratch.Sweep(settings, repo_root=self.repo, state={}, proc=self.proc, apply=True,
                                  cursor_file=cursor, open_documents=(str(kept),))
            consider = sweep.consider
            def expire(path, *args):
                self.assertEqual(path, expected)
                consider(path, *args)
                sweep.deadline = 0

            with mock.patch.object(sweep, "consider", side_effect=expire):
                self.assertTrue(sweep.run()["truncated"])
        self.assertFalse(oldest.exists())
        self.assertTrue(kept.exists() and latest.exists() and outside.exists())

    def test_unconfigured_supervisor_never_sweeps(self) -> None:
        state: dict = {}
        with mock.patch.object(scratch.subprocess, "Popen") as popen:
            self.assertFalse(scratch.maintain_scratch_cleanup({"supervisor": {}}, state))
        popen.assert_not_called()
        self.assertEqual(state, {})

    def test_sweep_is_started_once_per_interval(self) -> None:
        state: dict = {}
        with mock.patch.object(scratch.subprocess, "Popen") as popen:
            self.assertTrue(scratch.maintain_scratch_cleanup(self.config, state))
            self.assertFalse(scratch.maintain_scratch_cleanup(self.config, state))
            self.assertEqual(popen.call_count, 1)
            state["disk_guard"]["scratch_cleanup"]["last_started_at"] = "2026-01-01T00:00:00Z"
            self.assertTrue(scratch.maintain_scratch_cleanup(self.config, state))
        self.assertEqual(popen.call_count, 2)

    def test_launch_failure_is_recorded_and_not_retried_every_tick(self) -> None:
        state: dict = {}
        with mock.patch.object(scratch.subprocess, "Popen", side_effect=OSError("no fork")) as popen:
            scratch.maintain_scratch_cleanup(self.config, state)
            scratch.maintain_scratch_cleanup(self.config, state)
        self.assertEqual(popen.call_count, 1)
        self.assertIn("no fork", state["disk_guard"]["scratch_cleanup"]["last_error"])

    def test_example_config_does_not_sweep(self) -> None:
        # Tests start a supervisor from it, and its root is the host's /tmp.
        example = Path(scratch.__file__).parents[2] / "config" / "config.example.json"
        self.config["supervisor"] = json.loads(example.read_text(encoding="utf-8"))["supervisor"]
        self.assertIn("scratch_cleanup", self.config["supervisor"])
        env: dict[str, str] = {}
        with mock.patch.object(scratch.subprocess, "Popen") as popen, \
                mock.patch.object(scratch.Path, "mkdir"):
            self.assertFalse(scratch.maintain_scratch_cleanup(self.config, {}))
            scratch.apply_run_scratch_env(env, self.config, "claude-1")
        popen.assert_not_called()
        self.assertEqual(env, {})

    def launch(self, board: dict, **settings) -> subprocess.CompletedProcess:
        """The real child process. Zero hours: every entry is past every limit."""
        (self.repo / "ai-status.json").write_text(json.dumps(board, ensure_ascii=False), encoding="utf-8")
        self.config["supervisor"]["scratch_cleanup"].update(
            idle_hours=0, protected_idle_hours=0, pytest_idle_hours=0, run_dir_idle_hours=0, **settings)
        return subprocess.run(
            [sys.executable, str(scratch.LAUNCHER),
             "--settings", json.dumps(scratch.scratch_cleanup_settings(self.config)),
             "--repo-root", str(self.repo), "--state-file", str(self.repo / ".orchestrator/state.json"),
             "--status-file", str(self.repo / "ai-status.json"),
             "--report-dir", str(self.repo / ".orchestrator/scratch-cleanup"), "--apply"],
            capture_output=True, text=True, timeout=60,
        )

    def test_path_named_by_an_open_card_is_kept_past_every_limit(self) -> None:
        pytest_run = f"pytest-of-{getpass.getuser()}/pytest-1"
        open_names = ("in-next", "in-list", "in-handoff", "in-blocker", "證據（一）", 'quo"ted', "orch-0123456789",
                      "status-review", "status-acceptance", "status-blocked", "status-backlog", "status-none",
                      pytest_run)
        closed_names = ("closed", "closed-handoff", "unnamed")
        for name in (*open_names, *closed_names, f"{Path(pytest_run).parent}/pytest-2"):
            self.entry(name)
        board = {
            "tasks": [
                {"id": "A", "status": "in_progress", "next": f"見 {self.root}/in-next/file。",
                 "candidate": {"evidence": [f"{self.root}/in-list"]},
                 "note": f"{self.root}/證據（一）；{self.root}/quo\"ted、{self.root}/orch-0123456789/x {self.root}/{pytest_run}/log"},
                *({"id": status, "status": status, "next": f"{self.root}/status-{status}"}
                  for status in ("review", "acceptance", "blocked", "backlog")),
                {"id": "none", "next": f"{self.root}/status-none"},
                {"id": "B", "status": "done", "next": f"{self.root}/closed"},
            ],
            "handoffs": [{"task_id": "A", "status": "done", "message": f"{self.root}/in-handoff"},
                         {"task_id": "B", "status": "done", "message": f"{self.root}/closed-handoff"}],
            "blockers": [{"task_id": "A", "status": "resolved", "message": f"{self.root}/in-blocker"}],
        }
        result = self.launch(board, pytest_keep_runs=1)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual([name for name in open_names if not (self.root / name).exists()], [])
        self.assertEqual([name for name in closed_names if (self.root / name).exists()], [])

    def test_unreadable_board_stops_the_sweep(self) -> None:
        path = self.entry("round-1")
        for board in ({"tasks": {"A": {}}}, []):
            with self.subTest(board=board):
                self.assertEqual(self.launch(board).returncode, 1)
                self.assertTrue(path.exists())

    def test_child_process_archives_unsaved_work_beside_its_reports(self) -> None:
        self.dirty_clone()
        del self.config["supervisor"]["scratch_cleanup"]["archive_root"]
        result = self.launch({})
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertFalse((self.root / "dirty").exists())
        archives = list((self.repo / ".orchestrator/scratch-cleanup/archive").glob("*.tar.gz"))
        self.assertEqual(len(archives), 1)
        with tarfile.open(archives[0]) as tar:
            self.assertEqual(tar.extractfile("dirty/new.txt").read(), b"only copy")

    def test_disabled_policy_is_not_applied_by_hand(self) -> None:
        path = self.entry("round-1")
        self.assertEqual(self.launch({}, enabled=False).returncode, 2)
        self.assertTrue(path.exists())

    def test_child_process_sweeps_and_the_next_tick_collects_its_report(self) -> None:
        old = self.entry("round-1")
        self.config["supervisor"]["scratch_cleanup"].update(idle_hours=0, protected_idle_hours=0)
        started: list[subprocess.Popen] = []
        real = subprocess.Popen

        def launch(*args, **kwargs):
            started.append(real(*args, **kwargs))
            return started[-1]

        state: dict = {}
        with mock.patch.object(scratch.subprocess, "Popen", side_effect=launch):
            scratch.maintain_scratch_cleanup(self.config, state)
        report_dir = self.repo / ".orchestrator/scratch-cleanup"
        self.assertEqual(started[0].wait(timeout=60), 0, (report_dir / "stderr.log").read_text())
        self.assertFalse(old.exists())
        self.assertTrue(scratch.maintain_scratch_cleanup(self.config, state))
        self.assertEqual(state["disk_guard"]["scratch_cleanup"]["last_report"]["removed"], 1)
        self.assertFalse(scratch.maintain_scratch_cleanup(self.config, state))
        self.assertIn("scratch_cleanup", (self.repo / "ai-activity-log.jsonl").read_text())
        self.assertIn("round-1", next(report_dir.glob("[0-9]*.jsonl")).read_text())

    def test_removals_are_recorded_when_the_sweep_dies_half_way(self) -> None:
        # Two entries go, then the worktree list becomes unreadable.
        gone = [self.entry(name) for name in ("round-1", "round-2")]
        self.entry("round-3")
        for index, name in enumerate(("round-1", "round-2", "round-3")):
            os.utime(self.root / name, (index + 1, index + 1))
        self.config["supervisor"]["scratch_cleanup"].update(idle_hours=0, protected_idle_hours=0)
        report_dir = self.repo / ".orchestrator/scratch-cleanup"
        code = (
            "import runpy, sys\n"
            "from control_plane.infra import scratch_cleanup as s\n"
            "consider, calls = s.Sweep.consider, []\n"
            "def dying(self, *args):\n"
            "    calls.append(args)\n"
            "    if len(calls) == 3:\n"
            "        raise RuntimeError('cannot list worktrees')\n"
            "    return consider(self, *args)\n"
            "s.Sweep.consider = dying\n"
            "sys.argv = sys.argv[1:]\n"
            "runpy.run_path(sys.argv[0], run_name='__main__')\n"
        )
        result = subprocess.run(
            [sys.executable, "-c", code, str(scratch.LAUNCHER),
             "--settings", json.dumps(scratch.scratch_cleanup_settings(self.config)),
             "--repo-root", str(self.repo), "--state-file", str(self.repo / ".orchestrator/state.json"),
             "--status-file", str(self.repo / "ai-status.json"), "--report-dir", str(report_dir), "--apply"],
            cwd=Path(scratch.__file__).parents[2], capture_output=True, text=True, timeout=60,
        )
        self.assertEqual(result.returncode, 1, result.stderr)
        self.assertFalse(any(path.exists() for path in gone))
        report = json.loads((report_dir / "last-report.json").read_text())
        self.assertEqual(report["removed"], 2)
        self.assertIn("cannot list worktrees", report["errors"][0])
        logged = next(report_dir.glob("[0-9]*.jsonl")).read_text().splitlines()
        self.assertEqual([json.loads(line)["name"] for line in logged], ["round-1", "round-2"])


class PytestFixtureAndArchiveSpaceTests(ScratchCase):
    def setUp(self) -> None:
        super().setUp()
        (self.repo / ".orchestrator").mkdir()
        (self.repo / ".orchestrator/state.json").write_text("{}", encoding="utf-8")
        (self.repo / "ai-status.json").write_text("{}", encoding="utf-8")

    def _init_fixture_repo(self, path: Path, *, commit: bool = True, untracked: bool = False) -> Path:
        path.mkdir(parents=True, exist_ok=True)
        git(path, "init", "-q", "-b", "main")
        if commit:
            (path / "seed.txt").write_text("fixture", encoding="utf-8")
            git(path, "add", "seed.txt")
            git(path, "commit", "-q", "-m", "fixture seed")
        if untracked:
            (path / "local.txt").write_text("temp output", encoding="utf-8")
        return path

    def _ended_run(self, run_id: str = "claude-ended") -> tuple[Path, dict]:
        path = scratch.apply_run_scratch_env({}, self.config, run_id)
        assert path is not None
        return path, {"workers": {run_id: {"status": "completed"}}}

    def _make_pytest_case_dir(
        self,
        base_dir: Path,
        case_prefix: str,
        *,
        case_num: int = 0,
        pytest_num: int = 0,
        latest_pytest_num: int | None = None,
        latest_case_num: int | None = None,
    ) -> Path:
        """Create a directory tree matching pytest's `TempPathFactory` layout."""
        pytest_of = base_dir / f"pytest-of-{getpass.getuser()}"
        run_dir = pytest_of / f"pytest-{pytest_num}"
        case_dir = run_dir / f"{case_prefix}{case_num}"
        case_dir.mkdir(parents=True, exist_ok=True)
        run_latest = pytest_num if latest_pytest_num is None else latest_pytest_num
        run_latest_dir = pytest_of / f"pytest-{run_latest}"
        run_latest_dir.mkdir(parents=True, exist_ok=True)
        run_link = pytest_of / "pytest-current"
        if run_link.is_symlink() or run_link.exists():
            run_link.unlink()
        run_link.symlink_to(run_latest_dir)
        case_latest = case_num if latest_case_num is None else latest_case_num
        case_latest_dir = run_dir / f"{case_prefix}{case_latest}"
        case_latest_dir.mkdir(parents=True, exist_ok=True)
        case_link = run_dir / f"{case_prefix}current"
        if case_link.is_symlink() or case_link.exists():
            case_link.unlink()
        case_link.symlink_to(case_latest_dir)
        return case_dir

    def test_ended_run_dir_with_pytest_self_created_repo_is_removed_after_short_retention(self) -> None:
        run_dir, state = self._ended_run()
        case_dir = self._make_pytest_case_dir(run_dir, "test_unreadable_candidate_neve", case_num=4)
        self._init_fixture_repo(case_dir / "repo")
        scratch.write_pytest_fixture_git_provenance(case_dir.parent)
        sibling = run_dir / "claude-123"
        sibling.mkdir()
        (sibling / "notes.txt").write_text("x", encoding="utf-8")

        self.assertEqual(self.sweep(hours=5, state=state)["kept"], {"recent": 1})
        self.assertTrue(run_dir.exists())

        report = self.sweep(hours=7, state=state)
        self.assertEqual((report["removed"], report["archived"]), (1, 0))
        self.assertFalse(run_dir.exists())
        self.assertEqual(self.archived(), [])

    def test_real_pytest_subprocess_fixture_repo_is_removed_after_short_retention(self) -> None:
        import shutil

        run_dir, state = self._ended_run("real-pytest-worker")
        repo_conftest = Path(__file__).resolve().parents[2] / "tests" / "conftest.py"
        suite_dir = self.repo.parent / "isolated_suite" / "tests"
        suite_dir.mkdir(parents=True, exist_ok=True)
        shutil.copy2(repo_conftest, suite_dir / "conftest.py")
        test_file = suite_dir / "test_fixture_gen.py"
        test_file.write_text(
            "import subprocess\n"
            "def test_unreadable_candidate_never_falls_back_to_tool_tree(tmp_path):\n"
            "    repo = tmp_path / 'repo'\n"
            "    repo.mkdir()\n"
            "    env = {'GIT_AUTHOR_NAME': 't', 'GIT_AUTHOR_EMAIL': 't@example.invalid',\n"
            "           'GIT_COMMITTER_NAME': 't', 'GIT_COMMITTER_EMAIL': 't@example.invalid'}\n"
            "    subprocess.run(['git', '-C', str(repo), 'init', '-q', '-b', 'main'], check=True, env=env)\n"
            "    (repo / 'seed.txt').write_text('fixture', encoding='utf-8')\n"
            "    subprocess.run(['git', '-C', str(repo), 'add', 'seed.txt'], check=True, env=env)\n"
            "    subprocess.run(['git', '-C', str(repo), 'commit', '-q', '-m', 'seed'], check=True, env=env)\n",
            encoding="utf-8",
        )
        env = {**os.environ, "TMPDIR": str(run_dir), "TMP": str(run_dir), "TEMP": str(run_dir)}
        env.pop("PYTEST_DEBUG_TEMPROOT", None)
        proc = subprocess.run(
            [sys.executable, "-m", "pytest", "-q", str(test_file)],
            env=env, capture_output=True, text=True, timeout=60,
        )
        self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
        report = self.sweep(hours=7, state=state)
        self.assertEqual((report["removed"], report["archived"]), (1, 0), report)
        self.assertFalse(run_dir.exists())
        self.assertEqual(self.archived(), [])

    def test_interrupted_and_shared_fixture_proofs_survive(self) -> None:
        import shutil

        suite = self.repo.parent / "suite/tests"
        suite.mkdir(parents=True)
        shutil.copy2(Path(__file__).resolve().parents[2] / "tests/conftest.py", suite / "conftest.py")
        test_file = suite / "test_gen.py"
        test_file.write_text("""
import os, pytest, subprocess

@pytest.fixture(scope="module")
def shared(tmp_path_factory):
    return tmp_path_factory.mktemp("hidden") / "nested"

def test_create(tmp_path, shared, tmp_path_factory):
    for path in (tmp_path / "repo", shared, tmp_path_factory.mktemp("candidate")):
        subprocess.run(["git", "init", "-q", str(path)], check=True)
        (path / "data").write_text("fixture")
        subprocess.run(["git", "-C", str(path), "add", "data"], check=True)

def test_later(shared):
    if os.environ["MODE"] == "interrupt":
        os._exit(17)
    if os.environ["MODE"] == "changed":
        (shared / "data").write_text("only copy")
""")
        for mode in ("interrupt", "normal", "changed"):
            with self.subTest(mode=mode):
                run, state = self._ended_run(mode)
                env = {**GIT_ENV, "TMPDIR": str(run), "MODE": mode}
                env.pop("PYTEST_DEBUG_TEMPROOT", None)
                result = subprocess.run(
                    [sys.executable, "-m", "pytest", "-q", "-p", "no:cacheprovider", str(test_file)],
                    capture_output=True, text=True, env=env, timeout=60,
                )
                self.assertEqual(result.returncode, 17 if mode == "interrupt" else 0, result.stdout + result.stderr)
                base = run / f"pytest-of-{getpass.getuser()}/pytest-0"
                self.assertEqual((base / ".lock").exists(), mode == "interrupt")
                manifest = base / scratch.PYTEST_PROVENANCE_FILENAME
                self.assertTrue(manifest.is_file(), mode)
                self.assertEqual(set(json.loads(manifest.read_text())["repos"]),
                                 {"test_create0/repo", "hidden0/nested", "candidate0"})
                report = self.sweep(hours=7, state=state, protected_idle_hours=720)
                self.assertEqual(report["archived"], 0)
                if mode == "changed":
                    self.assertEqual((base / "hidden0/nested/data").read_text(), "only copy")
                    self.assertEqual(report["kept"], {"unsaved_git": 1})
                else:
                    self.assertFalse(run.exists(), report)

    def test_mixed_worker_reclaims_only_proven_pytest_run(self) -> None:
        run, state = self._ended_run()
        good = self._make_pytest_case_dir(run, "test_ok", pytest_num=1)
        self._init_fixture_repo(good / "repo")
        self.assertIsNotNone(scratch.write_pytest_fixture_git_provenance(good.parent))
        other = self._make_pytest_case_dir(run, "test_other", pytest_num=2)
        draft = self._init_fixture_repo(other / "manual", untracked=True) / "local.txt"
        for apply in (False, True):
            report = self.sweep(hours=7, state=state, protected_idle_hours=720, apply=apply)
            self.assertEqual((report["removed"], report["archived"]), (1, 0), report)
            self.assertEqual(good.parent.exists(), not apply)
            self.assertEqual(draft.read_text(), "temp output")
        self.assertTrue((other.parent.parent / "pytest-current").samefile(other.parent))
        self.assertEqual(self.sweep(hours=719, state=state)["kept"], {"unsaved_git": 1})
        self.assertEqual(draft.read_text(), "temp output")
        self.assertEqual(self.sweep(hours=721, state=state)["archived"], 1)
        with tarfile.open(self.archived()[0]) as archive:
            self.assertEqual(archive.extractfile(str(draft.relative_to(self.root))).read(), b"temp output")

    def test_pytest_current_remains_valid_until_older_runs_are_verified(self) -> None:
        run, state = self._ended_run("two-digit")
        other = self._make_pytest_case_dir(run, "test_other", pytest_num=8)
        draft = self._init_fixture_repo(other / "private", untracked=True) / "local.txt"
        proven = []
        for number in (9, 10):
            case = self._make_pytest_case_dir(run, "test_case", pytest_num=number)
            self._init_fixture_repo(case / "repo")
            self.assertIsNotNone(scratch.write_pytest_fixture_git_provenance(case.parent))
            proven.append(case.parent)
        for apply in (False, True):
            report = self.sweep(hours=7, state=state, protected_idle_hours=720, apply=apply)
            self.assertEqual((report["removed"], report["archived"]), (2, 0), report)
            self.assertEqual([path.exists() for path in proven], [not apply, not apply])
            self.assertEqual(draft.read_text(), "temp output")

    def test_mixed_worker_rechecks_parent_claim_and_live_pytest_lock(self) -> None:
        run, state = self._ended_run("mixed-guard")
        good = self._make_pytest_case_dir(run, "test_ok", pytest_num=1)
        self._init_fixture_repo(good / "repo")
        self.assertIsNotNone(scratch.write_pytest_fixture_git_provenance(good.parent))
        self._init_fixture_repo(run / "private", untracked=True)
        lock = good.parent / ".lock"
        lock.write_text(str(os.getpid()))
        self.assertEqual(self.sweep(hours=7, state=state)["removed"], 0)
        self.assertTrue(good.exists())
        lock.unlink()
        state_file = self.repo / ".orchestrator/state.json"
        state_file.write_text(json.dumps(state))
        sweep = scratch.Sweep(
            scratch.scratch_cleanup_settings(self.config), repo_root=self.repo, state=state,
            state_file=state_file, apply=True, proc=self.proc,
        )
        process_texts = sweep._process_texts
        def activate():
            if scan.call_count == 2:
                state_file.write_text(json.dumps({"workers": {"mixed-guard": {"status": "running"}}}))
            return process_texts()

        with mock.patch.object(sweep, "_process_texts", side_effect=activate) as scan:
            report = sweep.run()
        self.assertEqual(report["removed"], 0, report)
        self.assertEqual(report["kept"]["active_run"], 1)
        self.assertTrue(good.exists())
        self.assertEqual(report["errors"], [])

    def test_top_level_pytest_run_with_self_created_repo_is_removed_after_pytest_idle_hours(self) -> None:
        pytest_base = f"pytest-of-{getpass.getuser()}"
        # Create pytest-1 and its repo before later runs repoint pytest-current to pytest-4.
        case_dir = self._make_pytest_case_dir(
            self.root, "test_case", case_num=0, pytest_num=1, latest_pytest_num=1
        )
        old_run = case_dir.parent
        self._init_fixture_repo(case_dir / "repo")
        scratch.write_pytest_fixture_git_provenance(old_run)
        for number in (2, 3):
            self.entry(f"{pytest_base}/pytest-{number}")
        latest_run = self.root / pytest_base / "pytest-4"
        latest_run.mkdir(parents=True, exist_ok=True)
        (latest_run / "file").write_text("x" * 128, encoding="utf-8")
        run_link = self.root / pytest_base / "pytest-current"
        run_link.unlink()
        run_link.symlink_to(latest_run)

        report = self.sweep(hours=30)
        self.assertEqual((report["removed"], report["archived"]), (1, 0))
        self.assertFalse(old_run.exists())
        self.assertEqual(self.archived(), [])

    def test_shallow_clone_of_project_repo_is_kept_as_unsaved_git(self) -> None:
        # Ensure project repo has two commits so --depth=1 creates a different shallow root.
        (self.repo / "c1.txt").write_text("one\n", encoding="utf-8")
        git(self.repo, "add", "c1.txt")
        git(self.repo, "commit", "-q", "-m", "commit 1")
        (self.repo / "c2.txt").write_text("two\n", encoding="utf-8")
        git(self.repo, "add", "c2.txt")
        git(self.repo, "commit", "-q", "-m", "commit 2")

        run_dir, state = self._ended_run("shallow-clone-worker")
        case_dir = self._make_pytest_case_dir(run_dir, "test_unreadable_candidate_neve", case_num=4)
        dest = case_dir / "repo"
        git(case_dir, "clone", "-q", "--depth=1", f"file://{self.repo}", str(dest))
        git(dest, "remote", "remove", "origin")
        (dest / "untracked.txt").write_text("local work", encoding="utf-8")
        scratch.write_pytest_fixture_git_provenance(case_dir.parent)

        for apply_flag in (False, True):
            with self.subTest(apply=apply_flag):
                self.offset = 7 * 3600.0
                sweep = scratch.Sweep(
                    scratch.scratch_cleanup_settings(self.config),
                    repo_root=self.repo, state=state, apply=apply_flag, proc=self.proc,
                )
                report = sweep.run()
                self.assertEqual(report["removed"], 0, report)
                self.assertEqual(report["kept"], {"unsaved_git": 1}, report)
                self.assertFalse(any("pytest_fixture_git" in item for item in sweep.entries), sweep.entries)
                self.assertTrue(dest.exists())
        scratch.Sweep._remove(run_dir)

        # Grafts and refs/replace inside candidate must also fail closed.
        for label, mutate in (
            ("grafts", lambda r: ((r / ".git" / "info").mkdir(exist_ok=True),
                                  (r / ".git" / "info" / "grafts").write_text("", encoding="utf-8"))),
            ("replace_ref", lambda r: git(
                r, "update-ref",
                f"refs/replace/{git(r, 'rev-parse', 'HEAD').strip()}",
                git(r, "rev-parse", "HEAD").strip(),
            )),
        ):
            with self.subTest(case=label):
                rd, st = self._ended_run(f"run-{label}")
                cd = self._make_pytest_case_dir(rd, "test_case", case_num=0)
                repo = self._init_fixture_repo(cd / "repo")
                mutate(repo)
                scratch.write_pytest_fixture_git_provenance(cd.parent)
                report = self.sweep(hours=7, state=st)
                self.assertEqual(report["removed"], 0, report)
                self.assertEqual(report["kept"], {"unsaved_git": 1}, report)
                scratch.Sweep._remove(rd)

        # Shallow canonical project repo itself must fail closed.
        shallow_project = self.repo.parent / "shallow-project"
        git(self.repo, "clone", "-q", "--depth=1", f"file://{self.repo}", str(shallow_project))
        rd, st = self._ended_run("shallow-project-worker")
        cd = self._make_pytest_case_dir(rd, "test_case", case_num=0)
        self._init_fixture_repo(cd / "repo")
        scratch.write_pytest_fixture_git_provenance(cd.parent)
        self.offset = 7 * 3600.0
        sweep = scratch.Sweep(
            scratch.scratch_cleanup_settings(self.config),
            repo_root=shallow_project, state=st, apply=False, proc=self.proc,
        )
        report = sweep.run()
        self.assertEqual(report["removed"], 0, report)
        self.assertEqual(report["kept"], {"unsaved_git": 1}, report)

    def test_manual_repo_moved_into_pytest_dir_without_provenance_is_kept(self) -> None:
        pytest_base = f"pytest-of-{getpass.getuser()}"
        for label, setup in (
            ("manual_no_symlinks", lambda rd: (rd / pytest_base / "pytest-0").mkdir(parents=True, exist_ok=True) or (rd / pytest_base / "pytest-0")),
            ("manual_with_run_symlink_only", lambda rd: (
                self._make_pytest_case_dir(rd, "test_other", case_num=0).parent
            )),
        ):
            with self.subTest(case=label):
                external = self.repo.parent / f"external-{label}"
                self._init_fixture_repo(external)
                run_dir, state = self._ended_run(f"worker-{label}")
                pr = setup(run_dir)
                target = pr / "manual-backup"
                external.rename(target)
                self.offset = 7 * 3600.0
                sweep = scratch.Sweep(
                    scratch.scratch_cleanup_settings(self.config),
                    repo_root=self.repo, state=state, apply=False, proc=self.proc,
                )
                report = sweep.run()
                self.assertEqual(report["removed"], 0, report)
                self.assertEqual(report["kept"], {"unsaved_git": 1}, report)
                self.assertFalse(any("pytest_fixture_git" in item for item in sweep.entries), sweep.entries)
                self.assertTrue(target.exists())
                # Past protected_idle_hours, it follows the normal archive-and-remove flow.
                archived_report = self.sweep(hours=100, state=state, apply=True)
                self.assertEqual((archived_report["removed"], archived_report["archived"]), (1, 1), archived_report)
                self.assertFalse(target.exists())

        # Missing <prefix>current symlink or missing pytest-current symlink keeps unsaved_git.
        for label, drop_link in (
            ("missing_case_current", lambda pr: (pr / "test_casecurrent").unlink()),
            ("missing_pytest_current", lambda pr: (pr.parent / "pytest-current").unlink()),
            ("external_case_current", lambda pr: (
                (pr / "test_casecurrent").unlink(),
                (pr / "test_casecurrent").symlink_to(self.repo),
            )),
        ):
            with self.subTest(case=label):
                rd, st = self._ended_run(f"worker-{label}")
                cd = self._make_pytest_case_dir(rd, "test_case", case_num=0)
                self._init_fixture_repo(cd / "repo")
                drop_link(cd.parent)
                report = self.sweep(hours=7, state=st, apply=False)
                self.assertEqual(report["removed"], 0, report)
                self.assertEqual(report["kept"], {"unsaved_git": 1}, report)
                scratch.Sweep._remove(rd)

    def test_pytest_fixture_protection_kept_when_linked_to_project_or_worktree_or_unprovable(self) -> None:
        pytest_base = f"pytest-of-{getpass.getuser()}"

        def check_kept(label: str, builder, *, hours: float = 30.0, expected_reason: str = "unsaved_git") -> None:
            with self.subTest(case=label):
                run_dir, state = self._ended_run(f"run-{label}")
                case_dir = self._make_pytest_case_dir(run_dir, f"test_{label.replace('-', '_')}_", case_num=0)
                run_dir_root = case_dir.parent
                builder(run_dir, run_dir_root, case_dir)
                if label in {"remote_project", "remote_project_worktree", "shared_root_commit", "external_worktree"}:
                    scratch.write_pytest_fixture_git_provenance(run_dir_root)
                report = self.sweep(hours=hours, state=state, pytest_keep_runs=0)
                self.assertEqual(report["removed"], 0, f"{label}: {report}")
                self.assertIn(expected_reason, report["kept"], f"{label}: {report}")
                self.assertTrue(run_dir.exists())
                # Remove this subtest's dir so sibling subtests measure independently.
                scratch.Sweep._remove(run_dir)

        # (a) remote pointing to project repo
        def remote_to_project(_run_dir: Path, _pr: Path, cd: Path) -> None:
            repo = self._init_fixture_repo(cd / "repo")
            git(repo, "remote", "add", "origin", str(self.repo))

        check_kept("remote_project", remote_to_project)

        # (b) remote pointing to a worktree of project repo
        project_wt = self.repo.parent / "project-wt"
        git(self.repo, "worktree", "add", "-q", "--detach", str(project_wt))

        def remote_to_project_wt(_run_dir: Path, _pr: Path, cd: Path) -> None:
            repo = self._init_fixture_repo(cd / "repo")
            git(repo, "remote", "add", "origin", str(project_wt))

        check_kept("remote_project_worktree", remote_to_project_wt)

        # (c) clone of project repo with origin remote removed (shares root commit)
        def clone_without_remote(_run_dir: Path, _pr: Path, cd: Path) -> None:
            repo = cd / "repo"
            git(self.repo, "clone", "-q", str(self.repo), str(repo))
            git(repo, "remote", "remove", "origin")
            (repo / "dirty.txt").write_text("x", encoding="utf-8")

        check_kept("shared_root_commit", clone_without_remote)

        # (d) registered worktree of project repo inside pytest dir
        with self.subTest(case="project_registered_worktree"):
            run_dir, state = self._ended_run("run-project-wt")
            cd = self._make_pytest_case_dir(run_dir, "test_d", case_num=0)
            wt = cd / "wt"
            git(self.repo, "worktree", "add", "-q", "--detach", str(wt))
            report = self.sweep(hours=9999, state=state)
            self.assertEqual(report["removed"], 0)
            self.assertTrue(report["kept"].get("in_use") or report["kept"].get("git_worktree"), report)
            self.assertTrue(wt.exists())
            git(self.repo, "worktree", "remove", "--force", str(wt))
            scratch.Sweep._remove(run_dir)

        # (e) worktree of another repository inside pytest dir
        other_repo = self.repo.parent / "other-external"
        git(self.repo, "clone", "-q", str(self.repo), str(other_repo))

        def external_wt(_run_dir: Path, _pr: Path, cd: Path) -> None:
            wt = cd / "wt"
            git(other_repo, "worktree", "add", "-q", "--detach", str(wt))

        check_kept("external_worktree", external_wt, hours=9999, expected_reason="git_worktree")

        # (f) --shared clone from project repo (objects/info/alternates)
        def shared_clone(_run_dir: Path, _pr: Path, cd: Path) -> None:
            repo = cd / "repo"
            git(self.repo, "clone", "-q", "--shared", str(self.repo), str(repo))
            (repo / "dirty.txt").write_text("x", encoding="utf-8")

        check_kept("shared_clone_short", shared_clone, hours=30, expected_reason="unsaved_git")
        check_kept("shared_clone_long", shared_clone, hours=9999, expected_reason="git_alternates")

        # (g) non-pytest git repo inside ended orch-*
        def non_pytest_repo(run_dir: Path, _pr: Path, _cd: Path) -> None:
            self._init_fixture_repo(run_dir / "tmp.abc" / "repo")

        check_kept("non_pytest_repo", non_pytest_repo)

        # (h) corrupt .git (missing HEAD) inside pytest dir
        def corrupt_git(_run_dir: Path, _pr: Path, cd: Path) -> None:
            repo = self._init_fixture_repo(cd / "broken")
            (repo / ".git" / "HEAD").unlink()

        check_kept("corrupt_git", corrupt_git)

        # (i) bare repo inside pytest dir
        def bare_repo(_run_dir: Path, _pr: Path, cd: Path) -> None:
            bare = cd / "bare"
            bare.mkdir(parents=True, exist_ok=True)
            git(bare, "init", "-q", "--bare")

        check_kept("bare_repo", bare_repo)

        # (j) symlinked .git or symlinked parent directory
        external_git_repo = self._init_fixture_repo(self.repo.parent / "ext-git-target")

        def symlinked_dot_git(_run_dir: Path, _pr: Path, cd: Path) -> None:
            repo = cd / "repo"
            repo.mkdir(parents=True, exist_ok=True)
            (repo / ".git").symlink_to(external_git_repo / ".git")

        def symlinked_parent(_run_dir: Path, pr: Path) -> None:
            link = pr / "test_j2"
            link.symlink_to(external_git_repo.parent)

        check_kept("symlinked_dot_git", symlinked_dot_git)
        # Note: Sweep.inspect does not follow symlinked directories, so symlinked_parent
        # is never entered as a git repo (and _remove unlinks only the symlink).
        # Verify the real external repo is untouched and symlink_to inside repo is kept
        # when paired with a real .git inside the symlinked parent's sibling.
        with self.subTest(case="symlinked_parent_external_target_untouched"):
            run_dir, state = self._ended_run("run-symlinked-parent")
            pr = run_dir / pytest_base / "pytest-0"
            pr.mkdir(parents=True, exist_ok=True)
            symlinked_parent(run_dir, pr)
            self.sweep(hours=30, state=state, pytest_keep_runs=0)
            self.assertTrue((external_git_repo / ".git").exists())
            self.assertTrue((external_git_repo / "seed.txt").exists())
            if run_dir.exists():
                scratch.Sweep._remove(run_dir)

    def test_pytest_fixture_repo_kept_when_active_run_or_in_use_or_open_task(self) -> None:
        pytest_base = f"pytest-of-{getpass.getuser()}"

        # active_run
        run_dir = scratch.apply_run_scratch_env({}, self.config, "active-worker")
        assert run_dir is not None
        self._init_fixture_repo(run_dir / pytest_base / "pytest-0" / "test_a" / "repo")
        scratch.write_pytest_fixture_git_provenance(run_dir / pytest_base / "pytest-0")
        report = self.sweep(hours=999, state={"workers": {"active-worker": {"status": "running"}}})
        self.assertEqual(report["kept"], {"active_run": 1})
        self.assertTrue(run_dir.exists())
        scratch.Sweep._remove(run_dir)

        # in_use
        run_dir, state = self._ended_run("inuse-worker")
        repo_path = self._init_fixture_repo(run_dir / pytest_base / "pytest-0" / "test_a" / "repo")
        scratch.write_pytest_fixture_git_provenance(run_dir / pytest_base / "pytest-0")
        process = self.proc / "4242"
        process.mkdir()
        (process / "cwd").symlink_to(repo_path)
        report = self.sweep(hours=999, state=state)
        self.assertEqual(report["kept"], {"in_use": 1})
        self.assertTrue(run_dir.exists())
        (process / "cwd").unlink()
        process.rmdir()
        scratch.Sweep._remove(run_dir)

        # open_task
        run_dir, state = self._ended_run("opentask-worker")
        repo_path = self._init_fixture_repo(run_dir / pytest_base / "pytest-0" / "test_a" / "repo")
        scratch.write_pytest_fixture_git_provenance(run_dir / pytest_base / "pytest-0")
        self.offset = 9999 * 3600.0
        sweep = scratch.Sweep(
            scratch.scratch_cleanup_settings(self.config),
            repo_root=self.repo,
            state=state,
            open_documents=(f"log at {repo_path}",),
            apply=True,
            proc=self.proc,
        )
        report = sweep.run()
        self.assertEqual(report["kept"], {"open_task": 1})
        self.assertTrue(run_dir.exists())

    def test_insufficient_archive_space_is_explicitly_reported(self) -> None:
        path = self.dirty_clone()

        # apply=True
        with mock.patch.object(scratch.shutil, "disk_usage", return_value=mock.Mock(free=1024 ** 3)):
            report = self.sweep(hours=9999, apply=True, failures=1, archive_min_free_gb=5)
        self.assertEqual(report["kept"], {"archive_failed": 1})
        self.assertEqual(report["archive_space_shortage_count"], 1)
        shortage = report["archive_space_shortages"][0]
        self.assertEqual(shortage["name"], "dirty")
        self.assertIn("needed_bytes", shortage)
        self.assertIn("free_bytes", shortage)
        self.assertIn("message", shortage)
        self.assertIn("GB free", report["errors"][0])
        self.assertTrue(path.exists())

        # apply=False (dry-run) must NOT falsely count entry as removed or create archives dir
        with mock.patch.object(scratch.shutil, "disk_usage", return_value=mock.Mock(free=1024 ** 3)):
            dry_report = self.sweep(hours=9999, apply=False, failures=1, archive_min_free_gb=5)
        self.assertEqual(dry_report["removed"], 0)
        self.assertEqual(dry_report["kept"], {"archive_failed": 1})
        self.assertEqual(dry_report["archive_space_shortage_count"], 1)
        self.assertFalse(self.archives.exists())

        # Supervisor _collect_report logs shortage explicitly
        report_dir = self.repo / ".orchestrator/scratch-cleanup"
        report_dir.mkdir(parents=True, exist_ok=True)
        (report_dir / "last-report.json").write_text(json.dumps(report), encoding="utf-8")
        record: dict = {}
        self.assertTrue(scratch._collect_report(self.config, record))
        self.assertEqual(record["last_archive_space_shortages"], report["archive_space_shortages"])
        activity = (self.repo / "ai-activity-log.jsonl").read_text(encoding="utf-8")
        self.assertIn("insufficient space to archive", activity)
        self.assertIn("archive_space_shortages", activity)

        # CLI dry-run prints shortage in JSON report and warning on stderr
        self.config["supervisor"]["scratch_cleanup"].update(
            idle_hours=0, protected_idle_hours=0, archive_min_free_gb=999999
        )
        proc = subprocess.run(
            [
                sys.executable,
                str(scratch.LAUNCHER),
                "--settings", json.dumps(scratch.scratch_cleanup_settings(self.config)),
                "--repo-root", str(self.repo),
                "--state-file", str(self.repo / ".orchestrator/state.json"),
                "--status-file", str(self.repo / "ai-status.json"),
            ],
            capture_output=True, text=True, timeout=60,
        )
        self.assertEqual(proc.returncode, 0, proc.stderr)
        last_line = json.loads(proc.stdout.strip().splitlines()[-1])
        self.assertEqual(last_line["removed"], 0)
        self.assertEqual(last_line["archive_space_shortage_count"], 1)
        self.assertIn("insufficient space to archive", proc.stderr.lower())

    def test_dry_run_and_apply_share_logical_archive_space_estimate_for_sparse_file(self) -> None:
        path = self.dirty_clone()
        sparse = path / "sparse.bin"
        with sparse.open("wb") as handle:
            handle.truncate(16 * 1024 * 1024)

        with mock.patch.object(scratch.shutil, "disk_usage", return_value=mock.Mock(free=8 * 1024 * 1024)):
            dry_report = self.sweep(hours=100, apply=False, failures=1, archive_min_free_gb=0)
            self.assertEqual(dry_report["removed"], 0, dry_report)
            self.assertEqual(dry_report["kept"], {"archive_failed": 1}, dry_report)
            self.assertEqual(dry_report["archive_space_shortage_count"], 1, dry_report)
            self.assertTrue(path.exists())
            self.assertFalse(self.archives.exists())

            apply_report = self.sweep(hours=100, apply=True, failures=1, archive_min_free_gb=0)
            self.assertEqual(apply_report["removed"], 0, apply_report)
            self.assertEqual(apply_report["kept"], {"archive_failed": 1}, apply_report)
            self.assertEqual(apply_report["archive_space_shortage_count"], 1, apply_report)
            self.assertTrue(path.exists())
            self.assertFalse(self.archives.exists())

    def test_mixed_real_pytest_dir_with_manual_repo_is_kept_and_archived_past_retention(self) -> None:
        # Prepare an external manual repo BEFORE pytest runs.
        external = self.repo.parent / "manual-external"
        external.mkdir(parents=True)
        git(external, "init", "-q", "-b", "main")
        (external / "draft.md").write_text("draft content\n", encoding="utf-8")
        git(external, "add", "draft.md")
        git(external, "commit", "-q", "-m", "draft commit")
        (external / "notes.txt").write_text("important untracked notes\n", encoding="utf-8")

        repo_root = Path(__file__).resolve().parents[2]
        pytest_args = [
            sys.executable, "-m", "pytest", "-q", "-p", "no:cacheprovider",
            str(repo_root / "tests" / "voice_evidence_test.py") + "::test_unreadable_candidate_never_falls_back_to_tool_tree",
        ]

        # Positive control: pure 7 pytest-created repos are cleaned at +7h.
        pure_run, pure_state = self._ended_run("pure-voice-evidence")
        pure_env = {**os.environ, "TMPDIR": str(pure_run), "TMP": str(pure_run), "TEMP": str(pure_run)}
        pure_env.pop("PYTEST_DEBUG_TEMPROOT", None)
        proc = subprocess.run(pytest_args, env=pure_env, cwd=str(repo_root), capture_output=True, text=True, timeout=60)
        self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
        self.assertIn("7 passed", proc.stdout)

        self.offset = 7 * 3600.0
        pure_preview = scratch.Sweep(
            scratch.scratch_cleanup_settings(self.config),
            repo_root=self.repo, state=pure_state, apply=False, proc=self.proc,
        )
        pure_preview_report = pure_preview.run()
        self.assertEqual((pure_preview_report["removed"], pure_preview_report["archived"]), (1, 0), pure_preview_report)
        self.assertEqual(pure_preview.entries[0].get("pytest_fixture_git"), 7, pure_preview.entries)
        pure_apply = scratch.Sweep(
            scratch.scratch_cleanup_settings(self.config),
            repo_root=self.repo, state=pure_state, apply=True, proc=self.proc,
        )
        pure_apply_report = pure_apply.run()
        self.assertEqual((pure_apply_report["removed"], pure_apply_report["archived"]), (1, 0), pure_apply_report)
        self.assertFalse(pure_run.exists())

        # Negative mixed case: move the external repo into both neve4 and neve6 after pytest exits.
        for case_suffix in ("4", "6"):
            with self.subTest(case_dir=f"neve{case_suffix}"):
                ext_copy = self.repo.parent / f"manual-external-{case_suffix}"
                ext_copy.mkdir(parents=True)
                git(ext_copy, "init", "-q", "-b", "main")
                (ext_copy / "draft.md").write_text("draft content\n", encoding="utf-8")
                git(ext_copy, "add", "draft.md")
                git(ext_copy, "commit", "-q", "-m", "draft commit")
                (ext_copy / "notes.txt").write_text("important untracked notes\n", encoding="utf-8")

                mixed_run, mixed_state = self._ended_run(f"mixed-voice-evidence-{case_suffix}")
                mixed_env = {**os.environ, "TMPDIR": str(mixed_run), "TMP": str(mixed_run), "TEMP": str(mixed_run)}
                mixed_env.pop("PYTEST_DEBUG_TEMPROOT", None)
                proc = subprocess.run(pytest_args, env=mixed_env, cwd=str(repo_root), capture_output=True, text=True, timeout=60)
                self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
                self.assertIn("7 passed", proc.stdout)

                pytest_of = mixed_run / f"pytest-of-{getpass.getuser()}"
                target = pytest_of / "pytest-0" / f"test_unreadable_candidate_neve{case_suffix}" / "manual-backup"
                ext_copy.rename(target)

                for apply_flag in (False, True):
                    with self.subTest(apply=apply_flag):
                        self.offset = 7 * 3600.0
                        sweep = scratch.Sweep(
                            scratch.scratch_cleanup_settings(self.config),
                            repo_root=self.repo, state=mixed_state, apply=apply_flag, proc=self.proc,
                        )
                        report = sweep.run()
                        self.assertEqual((report["removed"], report["archived"]), (0, 0), report)
                        self.assertEqual(report["kept"], {"unsaved_git": 1}, report)
                        self.assertFalse(any("pytest_fixture_git" in item for item in sweep.entries), sweep.entries)
                        self.assertTrue((target / "notes.txt").exists())
                        self.assertEqual((target / "notes.txt").read_text(encoding="utf-8"), "important untracked notes\n")
                        self.assertTrue((target / "draft.md").exists())

                # Past protected_idle_hours, the whole entry is archived and notes.txt is preserved.
                archive_report = self.sweep(hours=100, state=mixed_state, apply=True)
                self.assertEqual((archive_report["removed"], archive_report["archived"]), (1, 1), archive_report)
                self.assertFalse(mixed_run.exists())
                archives = self.archived()
                self.assertTrue(archives)
                rel_notes = f"{mixed_run.name}/pytest-of-{getpass.getuser()}/pytest-0/test_unreadable_candidate_neve{case_suffix}/manual-backup/notes.txt"
                rel_draft = f"{mixed_run.name}/pytest-of-{getpass.getuser()}/pytest-0/test_unreadable_candidate_neve{case_suffix}/manual-backup/draft.md"
                found = False
                for arc in archives:
                    with tarfile.open(arc, "r:gz") as tar:
                        names = set(tar.getnames())
                        if rel_notes in names and rel_draft in names:
                            self.assertEqual(tar.extractfile(rel_notes).read(), b"important untracked notes\n")
                            found = True
                            break
                self.assertTrue(found, f"missing archived manual repo files in {archives}")

    def test_project_linked_insteadof_symlink_objects_and_reflog_repos_are_kept(self) -> None:
        # Ensure project repo has a real commit for orphan/reflog case.
        (self.repo / "project.txt").write_text("project seed\n", encoding="utf-8")
        git(self.repo, "add", "project.txt")
        git(self.repo, "commit", "-q", "-m", "project commit")
        project_abs = str(self.repo.resolve())

        def build_insteadof(_cd: Path, repo: Path) -> None:
            self._init_fixture_repo(repo)
            git(repo, "remote", "add", "origin", "localproject")
            git(repo, "config", f"url.{project_abs}.insteadOf", "localproject")

        def build_push_insteadof(_cd: Path, repo: Path) -> None:
            self._init_fixture_repo(repo)
            git(repo, "remote", "add", "origin", "localproject")
            git(repo, "config", f"url.{project_abs}.pushInsteadOf", "localproject")

        def build_symlink_objects(_cd: Path, repo: Path) -> None:
            self._init_fixture_repo(repo, commit=True, untracked=False)
            scratch.Sweep._remove(repo / ".git" / "objects")
            (repo / ".git" / "objects").symlink_to(self.repo / ".git" / "objects")

        def build_orphan_with_reflog(cd: Path, repo: Path) -> None:
            git(cd, "clone", "-q", str(self.repo), str(repo))
            git(repo, "remote", "remove", "origin")
            git(repo, "checkout", "-q", "--orphan", "new")
            git(repo, "rm", "-rfq", ".")
            (repo / "unrelated.txt").write_text("orphan\n", encoding="utf-8")
            git(repo, "add", "unrelated.txt")
            git(repo, "commit", "-q", "-m", "orphan commit")
            git(repo, "branch", "-D", "main")

        for label, builder in (
            ("insteadof", build_insteadof),
            ("push_insteadof", build_push_insteadof),
            ("symlink_objects", build_symlink_objects),
            ("orphan_reflog", build_orphan_with_reflog),
        ):
            with self.subTest(case=label):
                run_dir, state = self._ended_run(f"linked-{label}")
                case_dir = self._make_pytest_case_dir(run_dir, f"test_{label}_", case_num=0)
                repo = case_dir / "repo"
                builder(case_dir, repo)
                if label in {"insteadof", "push_insteadof", "orphan_reflog"}:
                    scratch.write_pytest_fixture_git_provenance(case_dir.parent)
                for apply_flag in (False, True):
                    with self.subTest(apply=apply_flag):
                        self.offset = 7 * 3600.0
                        sweep = scratch.Sweep(
                            scratch.scratch_cleanup_settings(self.config),
                            repo_root=self.repo, state=state, apply=apply_flag, proc=self.proc,
                        )
                        report = sweep.run()
                        self.assertEqual(report["removed"], 0, f"{label} apply={apply_flag}: {report}")
                        self.assertEqual(report["kept"], {"unsaved_git": 1}, f"{label} apply={apply_flag}: {report}")
                        self.assertFalse(any("pytest_fixture_git" in item for item in sweep.entries), sweep.entries)
                        self.assertTrue((repo / ("unrelated.txt" if label == "orphan_reflog" else "seed.txt")).exists())
                scratch.Sweep._remove(run_dir)

    def test_fixture_becoming_in_use_during_sweep_is_rechecked_and_kept(self) -> None:
        for apply_flag in (False, True):
            with self.subTest(apply=apply_flag):
                old_dir = self.entry(f"old-first-{int(apply_flag)}")
                os.utime(old_dir, (1, 1))
                run_dir, state = self._ended_run(f"fixture-in-use-{int(apply_flag)}")
                case_dir = self._make_pytest_case_dir(run_dir, "test_live", case_num=0)
                fixture_repo = self._init_fixture_repo(case_dir / "repo")
                scratch.write_pytest_fixture_git_provenance(case_dir.parent)
                child_holder: list[subprocess.Popen] = []
                proc_dir = self.repo.parent / f"proc-live-{int(apply_flag)}"
                proc_dir.mkdir(exist_ok=True)
                self.offset = 30 * 3600.0

                def on_record(event: dict) -> None:
                    if not child_holder and event.get("name") == old_dir.name:
                        child = subprocess.Popen(
                            [sys.executable, "-c", "import time; time.sleep(60)"],
                            cwd=str(fixture_repo),
                        )
                        child_holder.append(child)
                        pid_entry = proc_dir / str(child.pid)
                        pid_entry.mkdir(exist_ok=True)
                        (pid_entry / "cwd").symlink_to(fixture_repo)

                try:
                    sweep = scratch.Sweep(
                        scratch.scratch_cleanup_settings(self.config),
                        repo_root=self.repo, state=state, apply=apply_flag, proc=proc_dir, record=on_record,
                    )
                    report = sweep.run()
                    self.assertEqual(report["removed"], 1, report)
                    self.assertEqual(report["kept"], {"in_use": 1}, report)
                    self.assertTrue(fixture_repo.exists())
                    if apply_flag:
                        self.assertFalse(old_dir.exists())
                finally:
                    for child in child_holder:
                        child.terminate()
                        child.wait(timeout=10)
                    scratch.Sweep._remove(proc_dir)
                    scratch.Sweep._remove(run_dir)
                    if old_dir.exists():
                        scratch.Sweep._remove(old_dir)

    def test_post_exit_manual_repo_and_added_files_inside_pytest_case_are_kept(self) -> None:
        repo_root = Path(__file__).resolve().parents[2]
        pytest_args = [
            sys.executable, "-m", "pytest", "-q", "-p", "no:cacheprovider",
            str(repo_root / "tests" / "voice_evidence_test.py") + "::test_unreadable_candidate_never_falls_back_to_tool_tree",
        ]

        # Positive control: pure 7 pytest-created repos are cleaned at +7h.
        pure_run, pure_state = self._ended_run("pure-voice-evidence-a")
        pure_env = {**os.environ, "TMPDIR": str(pure_run), "TMP": str(pure_run), "TEMP": str(pure_run)}
        pure_env.pop("PYTEST_DEBUG_TEMPROOT", None)
        proc = subprocess.run(pytest_args, env=pure_env, cwd=str(repo_root), capture_output=True, text=True, timeout=60)
        self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
        self.assertIn("7 passed", proc.stdout)
        self.offset = 7 * 3600.0
        pure_preview = scratch.Sweep(
            scratch.scratch_cleanup_settings(self.config),
            repo_root=self.repo, state=pure_state, apply=False, proc=self.proc,
        )
        pure_report = pure_preview.run()
        self.assertEqual((pure_report["removed"], pure_report["archived"]), (1, 0), pure_report)
        self.assertEqual(pure_preview.entries[0].get("pytest_fixture_git"), 7, pure_preview.entries)
        scratch.Sweep._remove(pure_run)

        # Case 1: manual-backup created directly inside pytest-0/test_unreadable_candidate_neve6 after pytest exits.
        manual_run, manual_state = self._ended_run("manual-in-case-a")
        manual_env = {**os.environ, "TMPDIR": str(manual_run), "TMP": str(manual_run), "TEMP": str(manual_run)}
        manual_env.pop("PYTEST_DEBUG_TEMPROOT", None)
        proc = subprocess.run(pytest_args, env=manual_env, cwd=str(repo_root), capture_output=True, text=True, timeout=60)
        self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
        pytest_of = manual_run / f"pytest-of-{getpass.getuser()}"
        manual_repo = pytest_of / "pytest-0" / "test_unreadable_candidate_neve6" / "manual-backup"
        manual_repo.mkdir(parents=True)
        git(manual_repo, "init", "-q", "-b", "main")
        (manual_repo / "draft.md").write_text("manual draft\n", encoding="utf-8")
        git(manual_repo, "add", "draft.md")
        git(manual_repo, "commit", "-q", "-m", "manual draft")
        (manual_repo / "notes.txt").write_text("manual untracked\n", encoding="utf-8")
        for apply_flag in (False, True):
            with self.subTest(case="manual_backup_dirty", apply=apply_flag):
                self.offset = 7 * 3600.0
                sw = scratch.Sweep(
                    scratch.scratch_cleanup_settings(self.config),
                    repo_root=self.repo, state=manual_state, apply=apply_flag, proc=self.proc,
                )
                rep = sw.run()
                self.assertEqual((rep["removed"], rep["archived"]), (0, 0), rep)
                self.assertEqual(rep["kept"], {"unsaved_git": 1}, rep)
                self.assertFalse(any("pytest_fixture_git" in item for item in sw.entries), sw.entries)
                self.assertTrue((manual_repo / "draft.md").exists())
                self.assertTrue((manual_repo / "notes.txt").exists())
        archive_rep = self.sweep(hours=100, state=manual_state, apply=True)
        self.assertEqual((archive_rep["removed"], archive_rep["archived"]), (1, 1), archive_rep)
        rel_draft = f"{manual_run.name}/pytest-of-{getpass.getuser()}/pytest-0/test_unreadable_candidate_neve6/manual-backup/draft.md"
        rel_notes = f"{manual_run.name}/pytest-of-{getpass.getuser()}/pytest-0/test_unreadable_candidate_neve6/manual-backup/notes.txt"
        self.assertTrue(
            any(
                {rel_draft, rel_notes} <= set(tar.getnames())
                for arc in self.archived()
                for tar in [tarfile.open(arc, "r:gz")]
            ),
            f"missing manual-backup files in {self.archived()}",
        )

        # Case 2: clean manual-backup with non-synthetic real user email inside pytest case dir.
        email_run, email_state = self._ended_run("manual-real-email-a")
        email_env = {**os.environ, "TMPDIR": str(email_run), "TMP": str(email_run), "TEMP": str(email_run)}
        email_env.pop("PYTEST_DEBUG_TEMPROOT", None)
        proc = subprocess.run(pytest_args, env=email_env, cwd=str(repo_root), capture_output=True, text=True, timeout=60)
        self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
        real_email_repo = (
            email_run / f"pytest-of-{getpass.getuser()}" / "pytest-0"
            / "test_unreadable_candidate_neve6" / "manual-real"
        )
        real_email_repo.mkdir(parents=True)
        real_env = {
            **GIT_ENV,
            "GIT_AUTHOR_NAME": "Real Owner",
            "GIT_AUTHOR_EMAIL": "owner@gmail.com",
            "GIT_COMMITTER_NAME": "Real Owner",
            "GIT_COMMITTER_EMAIL": "owner@gmail.com",
        }
        subprocess.run(["git", "-C", str(real_email_repo), "init", "-q", "-b", "main"], check=True, env=real_env)
        (real_email_repo / "draft.md").write_text("clean manual\n", encoding="utf-8")
        subprocess.run(["git", "-C", str(real_email_repo), "add", "draft.md"], check=True, env=real_env)
        subprocess.run(["git", "-C", str(real_email_repo), "commit", "-q", "-m", "manual"], check=True, env=real_env)
        self.offset = 7 * 3600.0
        email_sw = scratch.Sweep(
            scratch.scratch_cleanup_settings(self.config),
            repo_root=self.repo, state=email_state, apply=False, proc=self.proc,
        )
        email_rep = email_sw.run()
        self.assertEqual((email_rep["removed"], email_rep["archived"]), (0, 0), email_rep)
        self.assertEqual(email_rep["kept"], {"unsaved_git": 1}, email_rep)
        scratch.Sweep._remove(email_run)

        # Case 3: post-exit additions directly inside original neve6/repo and neve4/repo/db/migrations.
        added_run, added_state = self._ended_run("added-files-a")
        added_env = {**os.environ, "TMPDIR": str(added_run), "TMP": str(added_run), "TEMP": str(added_run)}
        added_env.pop("PYTEST_DEBUG_TEMPROOT", None)
        proc = subprocess.run(pytest_args, env=added_env, cwd=str(repo_root), capture_output=True, text=True, timeout=60)
        self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
        added_pof = added_run / f"pytest-of-{getpass.getuser()}" / "pytest-0"
        notes_file = added_pof / "test_unreadable_candidate_neve6" / "repo" / "notes.txt"
        sql_file = added_pof / "test_unreadable_candidate_neve4" / "repo" / "db" / "migrations" / "only-here.sql"
        notes_file.write_text("added after pytest\n", encoding="utf-8")
        sql_file.parent.mkdir(parents=True, exist_ok=True)
        sql_file.write_text("-- only here\n", encoding="utf-8")
        for apply_flag in (False, True):
            with self.subTest(case="added_files", apply=apply_flag):
                self.offset = 7 * 3600.0
                sw = scratch.Sweep(
                    scratch.scratch_cleanup_settings(self.config),
                    repo_root=self.repo, state=added_state, apply=apply_flag, proc=self.proc,
                )
                rep = sw.run()
                self.assertEqual((rep["removed"], rep["archived"]), (0, 0), rep)
                self.assertEqual(rep["kept"], {"unsaved_git": 1}, rep)
                self.assertFalse(any("pytest_fixture_git" in item for item in sw.entries), sw.entries)
                self.assertTrue(notes_file.exists())
                self.assertTrue(sql_file.exists())
        archive_added = self.sweep(hours=100, state=added_state, apply=True)
        self.assertEqual((archive_added["removed"], archive_added["archived"]), (1, 1), archive_added)
        rel_n = f"{added_run.name}/pytest-of-{getpass.getuser()}/pytest-0/test_unreadable_candidate_neve6/repo/notes.txt"
        rel_s = f"{added_run.name}/pytest-of-{getpass.getuser()}/pytest-0/test_unreadable_candidate_neve4/repo/db/migrations/only-here.sql"
        found_added = False
        for arc in self.archived():
            with tarfile.open(arc, "r:gz") as tar:
                if {rel_n, rel_s} <= set(tar.getnames()):
                    found_added = True
                    break
        self.assertTrue(found_added, f"missing post-exit added files in {self.archived()}")

        # Case 4: clean synthetic repo created after recorded worker end timestamp.
        late_run, late_state = self._ended_run("late-after-end-a")
        late_state["workers"]["late-after-end-a"]["last_event_at"] = "2020-01-01T00:00:00Z"
        late_case = self._make_pytest_case_dir(late_run, "test_late_case", case_num=0)
        self._init_fixture_repo(late_case / "repo", commit=True, untracked=False)
        self.offset = 7 * 3600.0
        late_sw = scratch.Sweep(
            scratch.scratch_cleanup_settings(self.config),
            repo_root=self.repo, state=late_state, apply=False, proc=self.proc,
        )
        late_rep = late_sw.run()
        self.assertEqual((late_rep["removed"], late_rep["archived"]), (0, 0), late_rep)
        self.assertEqual(late_rep["kept"], {"unsaved_git": 1}, late_rep)
        scratch.Sweep._remove(late_run)

    def test_remote_with_trailing_space_symlink_to_project_is_kept(self) -> None:
        run_dir, state = self._ended_run("trailing-space-remote-c")
        case_dir = self._make_pytest_case_dir(run_dir, "test_space_remote", case_num=0)
        repo = self._init_fixture_repo(case_dir / "repo", commit=True, untracked=False)
        link = case_dir / "project "
        link.symlink_to(self.repo)
        git(repo, "remote", "add", "origin", "../project ")
        project_head = git(self.repo, "rev-parse", "HEAD").strip()
        remote_head = git(repo, "ls-remote", "origin", "HEAD").split()[0]
        self.assertEqual(remote_head, project_head)
        scratch.write_pytest_fixture_git_provenance(case_dir.parent)

        for apply_flag in (False, True):
            with self.subTest(apply=apply_flag):
                self.offset = 7 * 3600.0
                sw = scratch.Sweep(
                    scratch.scratch_cleanup_settings(self.config),
                    repo_root=self.repo, state=state, apply=apply_flag, proc=self.proc,
                )
                rep = sw.run()
                self.assertEqual((rep["removed"], rep["archived"]), (0, 0), rep)
                self.assertEqual(rep["kept"], {"unsaved_git": 1}, rep)
                self.assertFalse(any("pytest_fixture_git" in item for item in sw.entries), sw.entries)
                self.assertTrue((repo / "seed.txt").exists())
        scratch.Sweep._remove(run_dir)

    def test_a1_post_pytest_commit_survives_before_and_after_worker_end_and_prune(self) -> None:
        from datetime import datetime, timezone
        from control_plane.infra.runtime_repo import prune_worker_records

        repo_root = Path(__file__).resolve().parents[2]
        pytest_args = [
            sys.executable, "-m", "pytest", "-q", "-p", "no:cacheprovider",
            str(repo_root / "tests" / "full_v1" / "acceptance" / "test_candidate_refresh_collect.py")
            + "::test_collect_builds_72_row_receipts_and_keeps_external_pending_strict",
        ]

        # Positive control: unmodified 72-row pytest run is cleaned at +7h.
        pos_run, pos_state = self._ended_run("a1-positive-72")
        pos_env = {**os.environ, "TMPDIR": str(pos_run), "TMP": str(pos_run), "TEMP": str(pos_run)}
        pos_env.pop("PYTEST_DEBUG_TEMPROOT", None)
        proc = subprocess.run(pytest_args, env=pos_env, cwd=str(repo_root), capture_output=True, text=True, timeout=120)
        self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
        self.assertIn("1 passed", proc.stdout)
        self.offset = 7 * 3600.0
        pos_preview = scratch.Sweep(
            scratch.scratch_cleanup_settings(self.config),
            repo_root=self.repo, state=pos_state, apply=False, proc=self.proc,
        )
        pos_preview_rep = pos_preview.run()
        self.assertEqual((pos_preview_rep["removed"], pos_preview_rep["archived"]), (1, 0), pos_preview_rep)
        self.assertEqual(pos_preview.entries[0].get("pytest_fixture_git"), 1, pos_preview.entries)
        pos_apply = scratch.Sweep(
            scratch.scratch_cleanup_settings(self.config),
            repo_root=self.repo, state=pos_state, apply=True, proc=self.proc,
        )
        pos_apply_rep = pos_apply.run()
        self.assertEqual((pos_apply_rep["removed"], pos_apply_rep["archived"]), (1, 0), pos_apply_rep)
        self.assertFalse(pos_run.exists())

        # Sub-case 1: manual commit using repo's test@example.invalid BEFORE finished_at is recorded.
        run1, state1 = self._ended_run("a1-commit-before-end")
        env1 = {**os.environ, "TMPDIR": str(run1), "TMP": str(run1), "TEMP": str(run1)}
        env1.pop("PYTEST_DEBUG_TEMPROOT", None)
        proc = subprocess.run(pytest_args, env=env1, cwd=str(repo_root), capture_output=True, text=True, timeout=120)
        self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
        pytest_of1 = run1 / f"pytest-of-{getpass.getuser()}" / "pytest-0"
        repo1 = next(pytest_of1.glob("*/repo"))
        (repo1 / "only-copy.md").write_text("manual outcome before finished_at\n", encoding="utf-8")
        subprocess.run(["git", "-C", str(repo1), "add", "only-copy.md"], check=True)
        subprocess.run(["git", "-C", str(repo1), "commit", "-q", "-m", "manual"], check=True)
        state1["workers"]["a1-commit-before-end"]["finished_at"] = (
            datetime.now(timezone.utc).replace(microsecond=0).isoformat().replace("+00:00", "Z")
        )
        for apply_flag in (False, True):
            with self.subTest(case="before_finished_at", apply=apply_flag):
                self.offset = 7 * 3600.0
                sw = scratch.Sweep(
                    scratch.scratch_cleanup_settings(self.config),
                    repo_root=self.repo, state=state1, apply=apply_flag, proc=self.proc,
                )
                rep = sw.run()
                self.assertEqual((rep["removed"], rep["archived"]), (0, 0), rep)
                self.assertEqual(rep["kept"], {"unsaved_git": 1}, rep)
                self.assertFalse(any("pytest_fixture_git" in item for item in sw.entries), sw.entries)
                self.assertTrue((repo1 / "only-copy.md").exists())
        arc_rep = self.sweep(hours=100, state=state1, apply=True)
        self.assertEqual((arc_rep["removed"], arc_rep["archived"]), (1, 1), arc_rep)
        rel1 = f"{run1.name}/pytest-of-{getpass.getuser()}/pytest-0/{repo1.parent.name}/repo/only-copy.md"
        self.assertTrue(
            any(
                rel1 in set(tar.getnames())
                for arc in self.archived()
                for tar in [tarfile.open(arc, "r:gz")]
            ),
            f"missing {rel1} in {self.archived()}",
        )

        # Sub-case 2: completed_at recorded, wait 1.2s, manual commit, prune_worker_records clears worker.
        run2, state2 = self._ended_run("a1-commit-after-prune")
        env2 = {**os.environ, "TMPDIR": str(run2), "TMP": str(run2), "TEMP": str(run2)}
        env2.pop("PYTEST_DEBUG_TEMPROOT", None)
        proc = subprocess.run(pytest_args, env=env2, cwd=str(repo_root), capture_output=True, text=True, timeout=120)
        self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
        pytest_of2 = run2 / f"pytest-of-{getpass.getuser()}" / "pytest-0"
        repo2 = next(pytest_of2.glob("*/repo"))
        state2["workers"]["a1-commit-after-prune"]["completed_at"] = (
            datetime.now(timezone.utc).replace(microsecond=0).isoformat().replace("+00:00", "Z")
        )
        time.sleep(1.2)
        (repo2 / "only-copy.md").write_text("manual outcome after completed_at\n", encoding="utf-8")
        subprocess.run(["git", "-C", str(repo2), "add", "only-copy.md"], check=True)
        subprocess.run(["git", "-C", str(repo2), "commit", "-q", "-m", "manual"], check=True)
        prune_worker_records(state2)
        self.assertEqual(state2["workers"], {})
        for apply_flag in (False, True):
            with self.subTest(case="after_prune", apply=apply_flag):
                self.offset = 7 * 3600.0
                sw = scratch.Sweep(
                    scratch.scratch_cleanup_settings(self.config),
                    repo_root=self.repo, state=state2, apply=apply_flag, proc=self.proc,
                )
                rep = sw.run()
                self.assertEqual((rep["removed"], rep["archived"]), (0, 0), rep)
                self.assertEqual(rep["kept"], {"unsaved_git": 1}, rep)
                self.assertFalse(any("pytest_fixture_git" in item for item in sw.entries), sw.entries)
                self.assertTrue((repo2 / "only-copy.md").exists())
        scratch.Sweep._remove(run2)

        # Negative control: clean synthetic repo with test@example.invalid without attestation is kept.
        run3, state3 = self._ended_run("a1-unattested-clean")
        case3 = self._make_pytest_case_dir(run3, "test_unattested_clean", case_num=0)
        self._init_fixture_repo(case3 / "repo", commit=True, untracked=False)
        self.offset = 7 * 3600.0
        sw3 = scratch.Sweep(
            scratch.scratch_cleanup_settings(self.config),
            repo_root=self.repo, state=state3, apply=False, proc=self.proc,
        )
        rep3 = sw3.run()
        self.assertEqual((rep3["removed"], rep3["archived"]), (0, 0), rep3)
        self.assertEqual(rep3["kept"], {"unsaved_git": 1}, rep3)
        scratch.Sweep._remove(run3)

    def test_a2_mixed_voice_evidence_batch_with_staged_dirty_repo_is_reclaimed_when_attested(self) -> None:
        repo_root = Path(__file__).resolve().parents[2]
        pytest_args = [
            sys.executable, "-m", "pytest", "-q", "-p", "no:cacheprovider",
            str(repo_root / "tests" / "voice_evidence_test.py"),
            "-k", "test_unreadable_candidate_never_falls_back_to_tool_tree or test_report_separates_candidate_and_tool_versions",
        ]
        run_dir, state = self._ended_run("a2-voice-batch")
        env = {**os.environ, "TMPDIR": str(run_dir), "TMP": str(run_dir), "TEMP": str(run_dir)}
        env.pop("PYTEST_DEBUG_TEMPROOT", None)
        proc = subprocess.run(pytest_args, env=env, cwd=str(repo_root), capture_output=True, text=True, timeout=120)
        self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
        self.assertIn("8 passed", proc.stdout)

        pytest_0 = run_dir / f"pytest-of-{getpass.getuser()}" / "pytest-0"
        prov_path = pytest_0 / ".pytest-fixture-git-provenance.json"
        self.assertTrue(prov_path.is_file(), f"missing provenance manifest at {prov_path}")
        prov_text = prov_path.read_text(encoding="utf-8")
        prov = json.loads(prov_text)
        self.assertEqual(len(prov.get("repos") or {}), 8, prov)
        self.assertNotIn("engine-pin", prov_text)

        self.offset = 7 * 3600.0
        preview = scratch.Sweep(
            scratch.scratch_cleanup_settings(self.config),
            repo_root=self.repo, state=state, apply=False, proc=self.proc,
        )
        preview_rep = preview.run()
        self.assertEqual((preview_rep["removed"], preview_rep["archived"]), (1, 0), preview_rep)
        self.assertEqual(preview.entries[0].get("pytest_fixture_git"), 8, preview.entries)
        apply_sw = scratch.Sweep(
            scratch.scratch_cleanup_settings(self.config),
            repo_root=self.repo, state=state, apply=True, proc=self.proc,
        )
        apply_rep = apply_sw.run()
        self.assertEqual((apply_rep["removed"], apply_rep["archived"]), (1, 0), apply_rep)
        self.assertFalse(run_dir.exists())

        # Negative control: post-exit mutation inside the intentionally staged repo keeps whole batch.
        mut_run, mut_state = self._ended_run("a2-voice-batch-mutated")
        mut_env = {**os.environ, "TMPDIR": str(mut_run), "TMP": str(mut_run), "TEMP": str(mut_run)}
        mut_env.pop("PYTEST_DEBUG_TEMPROOT", None)
        proc = subprocess.run(pytest_args, env=mut_env, cwd=str(repo_root), capture_output=True, text=True, timeout=120)
        self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
        staged_repo = next(
            (mut_run / f"pytest-of-{getpass.getuser()}" / "pytest-0").glob("test_report_separates_candidat*/repo")
        )
        (staged_repo / "late-draft.txt").write_text("unsaved after pytest\n", encoding="utf-8")
        for apply_flag in (False, True):
            with self.subTest(apply=apply_flag):
                self.offset = 7 * 3600.0
                sw = scratch.Sweep(
                    scratch.scratch_cleanup_settings(self.config),
                    repo_root=self.repo, state=mut_state, apply=apply_flag, proc=self.proc,
                )
                rep = sw.run()
                self.assertEqual((rep["removed"], rep["archived"]), (0, 0), rep)
                self.assertEqual(rep["kept"], {"unsaved_git": 1}, rep)
                self.assertTrue((staged_repo / "late-draft.txt").exists())
        scratch.Sweep._remove(mut_run)

    def test_d2_cli_revalidates_board_state_and_leases_before_second_entry_removal(self) -> None:
        scenarios = ("new_open_task_card", "new_active_worker_state", "unreadable_board_mid_sweep")
        for scenario in scenarios:
            with self.subTest(scenario=scenario):
                work = self.repo.parent / f"d2-{scenario}"
                work.mkdir(parents=True, exist_ok=True)
                sc_root = work / "scratch"
                sc_root.mkdir()
                sc_archives = work / "archives"
                sc_report = work / "report"
                sc_state = work / "state.json"
                sc_status = work / "status.json"

                first = sc_root / "old-first"
                first.mkdir()
                (first / "tmp.txt").write_text("old", encoding="utf-8")
                os.utime(first, (1, 1))

                run_id = f"d2-worker-{scenario}"
                fixture_run = scratch.run_scratch_dir(sc_root, run_id)
                case_dir = self._make_pytest_case_dir(fixture_run, "test_d2_case", case_num=0)
                fixture_repo = self._init_fixture_repo(case_dir / "repo", commit=True, untracked=False)
                if hasattr(scratch, "write_pytest_fixture_git_provenance"):
                    scratch.write_pytest_fixture_git_provenance(case_dir.parent)

                sc_state.write_text(
                    json.dumps({"workers": {run_id: {"status": "completed"}}}),
                    encoding="utf-8",
                )
                sc_status.write_text(json.dumps({"tasks": []}), encoding="utf-8")
                settings = scratch.scratch_cleanup_settings({
                    "supervisor": {
                        "scratch_cleanup": {
                            "root": str(sc_root),
                            "archive_root": str(sc_archives),
                            "archive_min_free_gb": 0,
                        }
                    }
                })
                hook_code = (
                    "import json, pathlib, runpy, sys, time\n"
                    "sys.path.insert(0, str(pathlib.Path(sys.argv[1]).resolve().parents[1]))\n"
                    "from control_plane.infra import scratch_cleanup as sc\n"
                    "scenario = sys.argv[2]\n"
                    "status_file = pathlib.Path(sys.argv[3])\n"
                    "state_file = pathlib.Path(sys.argv[4])\n"
                    "target_ref = sys.argv[5]\n"
                    "run_id = sys.argv[6]\n"
                    "real_time = time.time\n"
                    "sc.time.time = lambda: real_time() + 30 * 3600.0\n"
                    "real_append = sc.append_sweep_log\n"
                    "fired = [False]\n"
                    "def wrapped_append(report_dir, entry):\n"
                    "    real_append(report_dir, entry)\n"
                    "    if not fired[0] and entry.get('name') == 'old-first':\n"
                    "        fired[0] = True\n"
                    "        if scenario == 'new_open_task_card':\n"
                    "            status_file.write_text(json.dumps({'tasks': [{'id': 'D2-NEW', 'status': 'in_progress', 'next': f'Keep {target_ref}'}]}), encoding='utf-8')\n"
                    "        elif scenario == 'new_active_worker_state':\n"
                    "            state_file.write_text(json.dumps({'workers': {run_id: {'status': 'running'}}}), encoding='utf-8')\n"
                    "        elif scenario == 'unreadable_board_mid_sweep':\n"
                    "            status_file.write_text('{corrupted', encoding='utf-8')\n"
                    "sc.append_sweep_log = wrapped_append\n"
                    "sys.argv = [sys.argv[1], *sys.argv[7:]]\n"
                    "runpy.run_path(sys.argv[0], run_name='__main__')\n"
                )
                result = subprocess.run(
                    [
                        sys.executable, "-c", hook_code,
                        str(scratch.LAUNCHER), scenario, str(sc_status), str(sc_state),
                        str(fixture_repo / "seed.txt"), run_id,
                        "--settings", json.dumps(settings),
                        "--repo-root", str(self.repo),
                        "--state-file", str(sc_state),
                        "--status-file", str(sc_status),
                        "--report-dir", str(sc_report),
                        "--apply",
                    ],
                    cwd=Path(scratch.__file__).parents[2],
                    capture_output=True, text=True, timeout=60,
                )
                self.assertEqual(result.returncode, 0, result.stderr + result.stdout)
                report = json.loads((sc_report / "last-report.json").read_text(encoding="utf-8"))
                self.assertEqual((report["removed"], report["archived"]), (1, 0), report)
                self.assertFalse(first.exists())
                self.assertTrue((fixture_repo / "seed.txt").exists(), f"{scenario}: {report}")
                if scenario == "new_open_task_card":
                    self.assertEqual(report["kept"].get("open_task"), 1, report)
                elif scenario == "new_active_worker_state":
                    self.assertEqual(report["kept"].get("active_run"), 1, report)
                elif scenario == "unreadable_board_mid_sweep":
                    self.assertTrue(report["kept"].get("open_task_unreadable"), report)

    def test_a_mid_session_manual_repo_and_commit_after_case_finish_are_kept(self) -> None:
        repo_root = Path(__file__).resolve().parents[2]
        pytest_target = (
            str(repo_root / "tests" / "voice_evidence_test.py")
            + "::test_unreadable_candidate_never_falls_back_to_tool_tree"
        )
        pytest_of_name = f"pytest-of-{getpass.getuser()}"

        for mode in ("move_manual_repo", "commit_only_copy"):
            with self.subTest(mode=mode):
                run_dir, state = self._ended_run(f"round5-a-{mode}")
                ext_manual = self.repo.parent / f"manual-ext-{mode}"
                if mode == "move_manual_repo":
                    ext_manual.mkdir(parents=True, exist_ok=True)
                    git(ext_manual, "init", "-q", "-b", "main")
                    (ext_manual / "draft.md").write_text("manual draft\n", encoding="utf-8")
                    git(ext_manual, "add", "draft.md")
                    git(ext_manual, "commit", "-q", "-m", "manual commit")
                    (ext_manual / "local.txt").write_text("manual local copy\n", encoding="utf-8")

                runner_code = (
                    "import pathlib, pytest, subprocess, sys\n"
                    "run_dir = pathlib.Path(sys.argv[1])\n"
                    "pytest_of = sys.argv[2]\n"
                    "mode = sys.argv[3]\n"
                    "ext_manual = pathlib.Path(sys.argv[4])\n"
                    "target = sys.argv[5]\n"
                    "fired = [False]\n"
                    "class _PauseAfterFirstTest:\n"
                    "    @staticmethod\n"
                    "    def pytest_runtest_logfinish(nodeid, location):\n"
                    "        if fired[0] or 'test_unreadable_candidate_never_falls_back_to_tool_tree' not in nodeid:\n"
                    "            return\n"
                    "        fired[0] = True\n"
                    "        case_dir = run_dir / pytest_of / 'pytest-0' / 'test_unreadable_candidate_neve0'\n"
                    "        assert case_dir.is_dir(), f'missing case dir {case_dir}'\n"
                    "        if mode == 'move_manual_repo':\n"
                    "            ext_manual.rename(case_dir / 'manual-backup')\n"
                    "        else:\n"
                    "            orig_repo = case_dir / 'repo'\n"
                    "            assert orig_repo.is_dir(), f'missing repo dir {orig_repo}'\n"
                    "            (orig_repo / 'only-copy.md').write_text('manual post-case commit\\n', encoding='utf-8')\n"
                    "            subprocess.run(['git', '-C', str(orig_repo), 'add', 'only-copy.md'], check=True)\n"
                    "            subprocess.run(['git', '-C', str(orig_repo), 'commit', '-q', '-m', 'post-case manual commit'], check=True)\n"
                    "rc = pytest.main(['-q', '-s', '-p', 'no:cacheprovider', target], plugins=[_PauseAfterFirstTest()])\n"
                    "assert rc == 0 and fired[0], (rc, fired)\n"
                )
                env = {**os.environ, "TMPDIR": str(run_dir), "TMP": str(run_dir), "TEMP": str(run_dir)}
                env.pop("PYTEST_DEBUG_TEMPROOT", None)
                proc = subprocess.run(
                    [sys.executable, "-c", runner_code, str(run_dir), pytest_of_name, mode, str(ext_manual), pytest_target],
                    env=env,
                    cwd=str(repo_root),
                    capture_output=True,
                    text=True,
                    timeout=60,
                )
                self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
                self.assertIn("7 passed", proc.stdout, proc.stdout + proc.stderr)
                case_dir = run_dir / pytest_of_name / "pytest-0" / "test_unreadable_candidate_neve0"
                target_file = (
                    case_dir / "manual-backup" / "local.txt"
                    if mode == "move_manual_repo"
                    else case_dir / "repo" / "only-copy.md"
                )
                expected_content = (
                    "manual local copy\n" if mode == "move_manual_repo" else "manual post-case commit\n"
                )
                self.assertTrue(target_file.exists())

                for apply_flag in (False, True):
                    with self.subTest(apply=apply_flag):
                        self.offset = 7 * 3600.0
                        sweep = scratch.Sweep(
                            scratch.scratch_cleanup_settings(self.config),
                            repo_root=self.repo, state=state, apply=apply_flag, proc=self.proc,
                        )
                        report = sweep.run()
                        self.assertEqual((report["removed"], report["archived"]), (0, 0), report)
                        self.assertEqual(report["kept"], {"unsaved_git": 1}, report)
                        self.assertFalse(any("pytest_fixture_git" in item for item in sweep.entries), sweep.entries)
                        self.assertTrue(target_file.exists())
                        self.assertEqual(target_file.read_text(encoding="utf-8"), expected_content)

                # Past protected_idle_hours, normal archive-and-remove preserves the post-case manual file.
                archived_report = self.sweep(hours=100, state=state, apply=True)
                self.assertEqual((archived_report["removed"], archived_report["archived"]), (1, 1), archived_report)
                self.assertFalse(run_dir.exists())
                rel_member = str(target_file.relative_to(self.root))
                found = False
                for arc in self.archived():
                    with tarfile.open(arc, "r:gz") as tar:
                        if rel_member in set(tar.getnames()):
                            self.assertEqual(tar.extractfile(rel_member).read(), expected_content.encode("utf-8"))
                            found = True
                            break
                self.assertTrue(found, f"missing archived {rel_member} in {self.archived()}")

    def test_a_external_repo_moved_during_call_or_init_outside_test_is_kept(self) -> None:
        repo_root = Path(__file__).resolve().parents[2]
        pytest_target = (
            str(repo_root / "tests" / "voice_evidence_test.py")
            + "::test_unreadable_candidate_never_falls_back_to_tool_tree"
        )
        pytest_of_name = f"pytest-of-{getpass.getuser()}"

        for mode in ("rename_during_call", "external_init_during_call"):
            with self.subTest(mode=mode):
                run_dir, state = self._ended_run(f"round6-a-{mode}")
                ext_manual = self.repo.parent / f"manual-ext-r6-{mode}"
                if mode == "rename_during_call":
                    ext_manual.mkdir(parents=True, exist_ok=True)
                    git(ext_manual, "init", "-q", "-b", "main")
                    (ext_manual / "draft.md").write_text("manual draft\n", encoding="utf-8")
                    git(ext_manual, "add", "draft.md")
                    git(ext_manual, "commit", "-q", "-m", "manual commit")
                    (ext_manual / "local.txt").write_text("manual local copy\n", encoding="utf-8")

                runner_code = (
                    "import pathlib, pytest, subprocess, sys\n"
                    "run_dir = pathlib.Path(sys.argv[1])\n"
                    "pytest_of = sys.argv[2]\n"
                    "mode = sys.argv[3]\n"
                    "ext_manual = pathlib.Path(sys.argv[4])\n"
                    "target = sys.argv[5]\n"
                    "fired = [False]\n"
                    "class _PauseDuringCall:\n"
                    "    @staticmethod\n"
                    "    def pytest_runtest_logreport(report):\n"
                    "        if fired[0] or report.when != 'call':\n"
                    "            return\n"
                    "        fired[0] = True\n"
                    "        case_dir = run_dir / pytest_of / 'pytest-0' / 'test_unreadable_candidate_neve0'\n"
                    "        assert case_dir.is_dir(), f'missing case dir {case_dir}'\n"
                    "        dest = case_dir / 'manual-backup'\n"
                    "        if mode == 'rename_during_call':\n"
                    "            ext_manual.rename(dest)\n"
                    "        else:\n"
                    "            dest.mkdir(parents=True, exist_ok=True)\n"
                    "            subprocess.run(['git', '-C', str(dest), 'init', '-q', '-b', 'main'], check=True)\n"
                    "            (dest / 'draft.md').write_text('manual draft\\n', encoding='utf-8')\n"
                    "            subprocess.run(['git', '-C', str(dest), 'add', 'draft.md'], check=True)\n"
                    "            subprocess.run(\n"
                    "                ['git', '-C', str(dest), '-c', 'user.name=m', '-c', 'user.email=m@example.invalid',\n"
                    "                 'commit', '-q', '-m', 'manual'],\n"
                    "                check=True,\n"
                    "            )\n"
                    "            (dest / 'local.txt').write_text('manual local copy\\n', encoding='utf-8')\n"
                    "rc = pytest.main(['-q', '-s', '-p', 'no:cacheprovider', target], plugins=[_PauseDuringCall()])\n"
                    "assert rc == 0 and fired[0], (rc, fired)\n"
                )
                env = {**os.environ, "TMPDIR": str(run_dir), "TMP": str(run_dir), "TEMP": str(run_dir)}
                env.pop("PYTEST_DEBUG_TEMPROOT", None)
                proc = subprocess.run(
                    [sys.executable, "-c", runner_code, str(run_dir), pytest_of_name, mode, str(ext_manual), pytest_target],
                    env=env,
                    cwd=str(repo_root),
                    capture_output=True,
                    text=True,
                    timeout=60,
                )
                self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
                self.assertIn("7 passed", proc.stdout, proc.stdout + proc.stderr)
                target_file = (
                    run_dir / pytest_of_name / "pytest-0" / "test_unreadable_candidate_neve0" / "manual-backup" / "local.txt"
                )
                self.assertTrue(target_file.exists())

                for apply_flag in (False, True):
                    with self.subTest(mode=mode, apply=apply_flag):
                        self.offset = 7 * 3600.0
                        sweep = scratch.Sweep(
                            scratch.scratch_cleanup_settings(self.config),
                            repo_root=self.repo, state=state, apply=apply_flag, proc=self.proc,
                        )
                        report = sweep.run()
                        self.assertEqual((report["removed"], report["archived"]), (0, 0), report)
                        self.assertEqual(report["kept"], {"unsaved_git": 1}, report)
                        self.assertFalse(any("pytest_fixture_git" in item for item in sweep.entries), sweep.entries)
                        self.assertTrue(target_file.exists())
                        self.assertEqual(target_file.read_text(encoding="utf-8"), "manual local copy\n")

                archived_report = self.sweep(hours=100, state=state, apply=True)
                self.assertEqual((archived_report["removed"], archived_report["archived"]), (1, 1), archived_report)
                rel_member = str(target_file.relative_to(self.root))
                found = False
                for arc in self.archived():
                    with tarfile.open(arc, "r:gz") as tar:
                        if rel_member in set(tar.getnames()):
                            self.assertEqual(tar.extractfile(rel_member).read(), b"manual local copy\n")
                            found = True
                            break
                self.assertTrue(found, f"missing archived {rel_member} in {self.archived()}")

    def test_p_unreadable_proc_preserves_fixture_and_reports_error(self) -> None:
        run_dir, state = self._ended_run("round6-p-proc-unreadable")
        case_dir = self._make_pytest_case_dir(run_dir, "test_unreadable_candidate_neve", case_num=0)
        repo = case_dir / "repo"
        self._init_fixture_repo(repo)
        scratch.write_pytest_fixture_git_provenance(case_dir.parent)

        iso_proc = self.repo.parent / "iso-proc-p"
        iso_proc.mkdir(parents=True, exist_ok=True)
        self.addCleanup(lambda: iso_proc.chmod(0o700))

        child = subprocess.Popen(
            [sys.executable, "-c", "import sys; sys.stdin.read()"],
            cwd=str(repo),
            stdin=subprocess.PIPE,
        )
        try:
            pid_link = iso_proc / str(child.pid)
            pid_link.symlink_to(f"/proc/{child.pid}")
            self.offset = 7 * 3600.0

            # Readable isolated /proc detects the live child.
            readable_sweep = scratch.Sweep(
                scratch.scratch_cleanup_settings(self.config),
                repo_root=self.repo, state=state, apply=False, proc=iso_proc,
            )
            readable_report = readable_sweep.run()
            self.assertEqual((readable_report["removed"], readable_report["archived"]), (0, 0), readable_report)
            self.assertEqual(readable_report["kept"], {"in_use": 1}, readable_report)
            self.assertEqual(readable_report["errors"], [], readable_report)

            # Unreadable isolated /proc MUST fail closed and report an error (both dry-run and apply).
            iso_proc.chmod(0o000)
            for apply_flag in (False, True):
                with self.subTest(apply=apply_flag):
                    sw = scratch.Sweep(
                        scratch.scratch_cleanup_settings(self.config),
                        repo_root=self.repo, state=state, apply=apply_flag, proc=iso_proc,
                    )
                    rep = sw.run()
                    self.assertEqual((rep["removed"], rep["archived"]), (0, 0), rep)
                    self.assertTrue(rep["errors"], f"expected proc query error: {rep}")
                    self.assertEqual(rep["kept"], {"proc_unreadable": 1}, rep)
                    self.assertTrue(repo.exists())
                    child_cwd = os.readlink(f"/proc/{child.pid}/cwd")
                    self.assertNotIn("(deleted)", child_cwd)
        finally:
            iso_proc.chmod(0o700)
            if child.stdin is not None:
                child.stdin.close()
            child.terminate()
            child.wait(timeout=5)

        # After restoring proc and terminating child, +7h apply removes the attested fixture cleanly.
        after_sweep = scratch.Sweep(
            scratch.scratch_cleanup_settings(self.config),
            repo_root=self.repo, state=state, apply=True, proc=iso_proc,
        )
        after_report = after_sweep.run()
        self.assertEqual((after_report["removed"], after_report["archived"]), (1, 0), after_report)
        self.assertEqual(after_report["errors"], [], after_report)
        self.assertFalse(run_dir.exists())

    def test_a_trylast_hookwrapper_external_repo_swap_is_not_attested(self) -> None:
        repo_root = Path(__file__).resolve().parents[2]
        pytest_target = (
            str(repo_root / "tests" / "voice_evidence_test.py")
            + "::test_unreadable_candidate_never_falls_back_to_tool_tree"
        )
        pytest_of_name = f"pytest-of-{getpass.getuser()}"
        run_dir, state = self._ended_run("round7-a-trylast-swap")
        ext_manual = self.repo.parent / "manual-ext-r7-swap"
        moved_aside = self.repo.parent / "moved-orig-r7-swap"

        runner_code = (
            "import os, pathlib, pytest, subprocess, sys\n"
            "run_dir = pathlib.Path(sys.argv[1])\n"
            "pytest_of = sys.argv[2]\n"
            "ext_manual = pathlib.Path(sys.argv[3])\n"
            "moved_aside = pathlib.Path(sys.argv[4])\n"
            "target = sys.argv[5]\n"
            "state = {'fired': False, 'old_ino': None, 'new_ino': None}\n"
            "class _SwapOnCallExit:\n"
            "    @pytest.hookimpl(hookwrapper=True, trylast=True)\n"
            "    def pytest_runtest_call(self, item):\n"
            "        yield\n"
            "        if state['fired']:\n"
            "            return\n"
            "        state['fired'] = True\n"
            "        case_dir = run_dir / pytest_of / 'pytest-0' / 'test_unreadable_candidate_neve0'\n"
            "        orig_repo = case_dir / 'repo'\n"
            "        assert orig_repo.is_dir(), f'missing orig repo {orig_repo}'\n"
            "        state['old_ino'] = orig_repo.lstat().st_ino\n"
            "        ext_manual.mkdir(parents=True, exist_ok=True)\n"
            "        subprocess.run(['git', '-C', str(ext_manual), 'init', '-q', '-b', 'main'], check=True)\n"
            "        (ext_manual / 'draft.md').write_text('external draft\\n', encoding='utf-8')\n"
            "        subprocess.run(['git', '-C', str(ext_manual), 'add', 'draft.md'], check=True)\n"
            "        subprocess.run(\n"
            "            ['git', '-C', str(ext_manual), '-c', 'user.name=ext', '-c', 'user.email=ext@example.invalid',\n"
            "             'commit', '-q', '-m', 'external commit'],\n"
            "            check=True,\n"
            "        )\n"
            "        (ext_manual / 'local.txt').write_text('external sole copy\\n', encoding='utf-8')\n"
            "        orig_repo.rename(moved_aside)\n"
            "        ext_manual.rename(orig_repo)\n"
            "        state['new_ino'] = orig_repo.lstat().st_ino\n"
            "rc = pytest.main(['-q', '-s', '-p', 'no:cacheprovider', target], plugins=[_SwapOnCallExit()])\n"
            "assert rc == 0 and state['fired'], (rc, state)\n"
            "assert state['old_ino'] != state['new_ino'], state\n"
            "print(f'SWAP_INOS old={state[\"old_ino\"]} new={state[\"new_ino\"]}')\n"
        )
        env = {**os.environ, "TMPDIR": str(run_dir), "TMP": str(run_dir), "TEMP": str(run_dir)}
        env.pop("PYTEST_DEBUG_TEMPROOT", None)
        proc = subprocess.run(
            [sys.executable, "-c", runner_code, str(run_dir), pytest_of_name, str(ext_manual), str(moved_aside), pytest_target],
            env=env,
            cwd=str(repo_root),
            capture_output=True,
            text=True,
            timeout=120,
        )
        self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
        self.assertIn("7 passed", proc.stdout, proc.stdout + proc.stderr)
        self.assertIn("SWAP_INOS", proc.stdout, proc.stdout + proc.stderr)
        target_file = run_dir / pytest_of_name / "pytest-0" / "test_unreadable_candidate_neve0" / "repo" / "local.txt"
        self.assertTrue(target_file.exists())

        for apply_flag in (False, True):
            with self.subTest(apply=apply_flag):
                self.offset = 7 * 3600.0
                sweep = scratch.Sweep(
                    scratch.scratch_cleanup_settings(self.config),
                    repo_root=self.repo, state=state, apply=apply_flag, proc=self.proc,
                )
                report = sweep.run()
                self.assertEqual((report["removed"], report["archived"]), (0, 0), report)
                self.assertEqual(report["kept"], {"unsaved_git": 1}, report)
                self.assertFalse(any("pytest_fixture_git" in item for item in sweep.entries), sweep.entries)
                self.assertTrue(target_file.exists())
                self.assertEqual(target_file.read_text(encoding="utf-8"), "external sole copy\n")

        # Past protected_idle_hours, normal archive-and-remove preserves local.txt.
        archived_report = self.sweep(hours=100, state=state, apply=True)
        self.assertEqual((archived_report["removed"], archived_report["archived"]), (1, 1), archived_report)
        rel_member = str(target_file.relative_to(self.root))
        found = False
        for arc in self.archived():
            with tarfile.open(arc, "r:gz") as tar:
                if rel_member in set(tar.getnames()):
                    self.assertEqual(tar.extractfile(rel_member).read(), b"external sole copy\n")
                    found = True
                    break
        self.assertTrue(found, f"missing archived {rel_member} in {self.archived()}")

    def test_a_legacy_v1_proof_without_case_created_ns_is_rejected(self) -> None:
        run_dir, state = self._ended_run("round7-a-legacy-v1")
        case_dir = self._make_pytest_case_dir(run_dir, "test_unreadable_candidate_neve", case_num=0)
        pytest_0 = case_dir.parent
        repo = case_dir / "repo"
        self._init_fixture_repo(repo)
        (repo / "local.txt").write_text("older external repo\n", encoding="utf-8")

        # Make the repo timestamps older than the case dir (simulating pre-existing external repo).
        older = time.time() - 7200.0
        for p in [repo, repo / ".git", *list((repo / ".git").rglob("*"))]:
            try:
                os.utime(p, (older, older), follow_symlinks=False)
            except OSError:
                pass

        basetemp_st = pytest_0.lstat()
        proof = scratch.compute_pytest_git_repo_proof(repo, repo / ".git")
        self.assertIsNotNone(proof)
        rel_key = repo.relative_to(pytest_0).as_posix()

        manifests = {
            "v1_without_case_created_ns": {
                "version": 1,
                "uid": os.getuid(),
                "basetemp_dev": basetemp_st.st_dev,
                "basetemp_ino": basetemp_st.st_ino,
                "recorded_at_ns": time.time_ns(),
                "repos": {rel_key: dict(proof)},
            },
            "v2_missing_case_created_ns": {
                "version": 2,
                "uid": os.getuid(),
                "basetemp_dev": basetemp_st.st_dev,
                "basetemp_ino": basetemp_st.st_ino,
                "recorded_at_ns": time.time_ns(),
                "repos": {
                    rel_key: {
                        **proof,
                        "init_checkout_dev": proof["checkout_dev"],
                        "init_checkout_ino": proof["checkout_ino"],
                        "init_git_dir_dev": proof["git_dir_dev"],
                        "init_git_dir_ino": proof["git_dir_ino"],
                        "init_recorded_ns": time.time_ns(),
                    }
                },
            },
            "v2_mismatched_init_ino": {
                "version": 2,
                "uid": os.getuid(),
                "basetemp_dev": basetemp_st.st_dev,
                "basetemp_ino": basetemp_st.st_ino,
                "recorded_at_ns": time.time_ns(),
                "repos": {
                    rel_key: {
                        **proof,
                        "case_created_ns": int(older * 1e9) - 1000,
                        "init_checkout_dev": proof["checkout_dev"],
                        "init_checkout_ino": proof["checkout_ino"] + 1,
                        "init_git_dir_dev": proof["git_dir_dev"],
                        "init_git_dir_ino": proof["git_dir_ino"],
                        "init_recorded_ns": time.time_ns(),
                    }
                },
            },
        }
        prov_path = pytest_0 / scratch.PYTEST_PROVENANCE_FILENAME
        for label, manifest in manifests.items():
            prov_path.write_text(json.dumps(manifest), encoding="utf-8")
            for apply_flag in (False, True):
                with self.subTest(manifest=label, apply=apply_flag):
                    self.offset = 7 * 3600.0
                    sweep = scratch.Sweep(
                        scratch.scratch_cleanup_settings(self.config),
                        repo_root=self.repo, state=state, apply=apply_flag, proc=self.proc,
                    )
                    report = sweep.run()
                    self.assertEqual((report["removed"], report["archived"]), (0, 0), report)
                    self.assertEqual(report["kept"], {"unsaved_git": 1}, report)
                    self.assertTrue((repo / "local.txt").exists())

    def test_p_chmod_000_single_pid_dir_preserves_real_pytest_repos_and_reports_error(self) -> None:
        repo_root = Path(__file__).resolve().parents[2]
        pytest_target = (
            str(repo_root / "tests" / "voice_evidence_test.py")
            + "::test_unreadable_candidate_never_falls_back_to_tool_tree"
        )
        run_dir, state = self._ended_run("round7-p-single-pid")
        env = {**os.environ, "TMPDIR": str(run_dir), "TMP": str(run_dir), "TEMP": str(run_dir)}
        env.pop("PYTEST_DEBUG_TEMPROOT", None)
        proc = subprocess.run(
            [sys.executable, "-m", "pytest", "-q", "-p", "no:cacheprovider", pytest_target],
            env=env,
            cwd=str(repo_root),
            capture_output=True,
            text=True,
            timeout=120,
        )
        self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
        self.assertIn("7 passed", proc.stdout, proc.stdout + proc.stderr)
        first_repo = (
            run_dir / f"pytest-of-{getpass.getuser()}" / "pytest-0" / "test_unreadable_candidate_neve0" / "repo"
        )
        self.assertTrue(first_repo.is_dir(), first_repo)

        iso_proc = self.repo.parent / "iso-proc-p-single"
        iso_proc.mkdir(parents=True, exist_ok=True)
        child = subprocess.Popen(
            [sys.executable, "-c", "import sys; sys.stdin.read()"],
            cwd=str(first_repo),
            stdin=subprocess.PIPE,
        )
        pid_dir = iso_proc / str(child.pid)
        pid_fd_dir = pid_dir / "fd"
        self.addCleanup(lambda: pid_dir.exists() and pid_dir.chmod(0o700))
        try:
            pid_fd_dir.mkdir(parents=True, exist_ok=True)
            (pid_dir / "cwd").symlink_to(first_repo)
            (pid_dir / "exe").symlink_to(f"/proc/{child.pid}/exe")
            (pid_fd_dir / "0").symlink_to(f"/proc/{child.pid}/fd/0")
            self.offset = 7 * 3600.0

            # Readable single PID dir detects live child via cwd symlink.
            readable = scratch.Sweep(
                scratch.scratch_cleanup_settings(self.config),
                repo_root=self.repo, state=state, apply=False, proc=iso_proc,
            )
            readable_rep = readable.run()
            self.assertEqual((readable_rep["removed"], readable_rep["archived"]), (0, 0), readable_rep)
            self.assertEqual(readable_rep["kept"], {"in_use": 1}, readable_rep)
            self.assertEqual(readable_rep["errors"], [], readable_rep)

            # chmod 000 ONLY the live child's PID dir (iso_proc root stays 0700 listable).
            pid_dir.chmod(0o000)
            for apply_flag in (False, True):
                with self.subTest(apply=apply_flag):
                    sw = scratch.Sweep(
                        scratch.scratch_cleanup_settings(self.config),
                        repo_root=self.repo, state=state, apply=apply_flag, proc=iso_proc,
                    )
                    rep = sw.run()
                    self.assertEqual((rep["removed"], rep["archived"]), (0, 0), rep)
                    self.assertTrue(rep["errors"], f"expected single-PID query error: {rep}")
                    self.assertEqual(rep["kept"], {"proc_unreadable": 1}, rep)
                    self.assertTrue(first_repo.exists())
                    self.assertNotIn("(deleted)", os.readlink(f"/proc/{child.pid}/cwd"))
        finally:
            pid_dir.chmod(0o700)
            if child.stdin is not None:
                child.stdin.close()
            child.terminate()
            child.wait(timeout=5)

        # Positive control: once the child exits, even a leftover PID dir does not block cleanup.
        pid_dir.chmod(0o000)
        try:
            after_sw = scratch.Sweep(
                scratch.scratch_cleanup_settings(self.config),
                repo_root=self.repo, state=state, apply=True, proc=iso_proc,
            )
            after_rep = after_sw.run()
            self.assertEqual((after_rep["removed"], after_rep["archived"]), (1, 0), after_rep)
            self.assertEqual(after_rep["errors"], [], after_rep)
            self.assertFalse(run_dir.exists())
        finally:
            pid_dir.chmod(0o700)

    def test_a_async_popen_waitid_git_swap_and_new_path_swap_are_not_attested(self) -> None:
        repo_root = Path(__file__).resolve().parents[2]
        pytest_target = (
            str(repo_root / "tests" / "voice_evidence_test.py")
            + "::test_unreadable_candidate_never_falls_back_to_tool_tree"
        )
        pytest_of_name = f"pytest-of-{getpass.getuser()}"

        for scenario in ("existing_dir_git_swap", "new_path_whole_swap"):
            with self.subTest(scenario=scenario):
                run_dir, state = self._ended_run(f"round8-a-{scenario}")
                ext_manual = self.repo.parent / f"manual-ext-r8-{scenario}"
                moved_aside = self.repo.parent / f"moved-orig-r8-{scenario}"
                runner_code = (
                    "import os, pathlib, pytest, shutil, subprocess, sys\n"
                    "run_dir = pathlib.Path(sys.argv[1])\n"
                    "pytest_of = sys.argv[2]\n"
                    "ext_manual = pathlib.Path(sys.argv[3])\n"
                    "moved_aside = pathlib.Path(sys.argv[4])\n"
                    "target = sys.argv[5]\n"
                    "scenario = sys.argv[6]\n"
                    "state = {'fired': False, 'target': None, 'old_git_ino': None, 'new_git_ino': None}\n"
                    "class _SwapBeforeYield:\n"
                    "    @pytest.hookimpl(hookwrapper=True, trylast=True)\n"
                    "    def pytest_runtest_call(self, item):\n"
                    "        if not state['fired']:\n"
                    "            state['fired'] = True\n"
                    "            tmp_path = item.funcargs['tmp_path']\n"
                    "            repo = tmp_path / ('async-repo' if scenario == 'existing_dir_git_swap' else 'new-async-repo')\n"
                    "            state['target'] = str(repo)\n"
                    "            if scenario == 'existing_dir_git_swap':\n"
                    "                repo.mkdir(parents=True, exist_ok=True)\n"
                    "                p = subprocess.Popen(['git', '-C', str(repo), 'init', '-q'], stdout=subprocess.PIPE, stderr=subprocess.PIPE)\n"
                    "            else:\n"
                    "                p = subprocess.Popen(['git', 'init', '-q', str(repo)], stdout=subprocess.PIPE, stderr=subprocess.PIPE)\n"
                    "            info = os.waitid(os.P_PID, p.pid, os.WEXITED | os.WNOWAIT)\n"
                    "            assert info is not None and info.si_status == 0, info\n"
                    "            state['old_git_ino'] = (repo / '.git').lstat().st_ino\n"
                    "            ext_manual.mkdir(parents=True, exist_ok=True)\n"
                    "            subprocess.run(['git', '-C', str(ext_manual), 'init', '-q', '-b', 'main'], check=True)\n"
                    "            (ext_manual / 'draft.md').write_text('external draft\\n', encoding='utf-8')\n"
                    "            subprocess.run(['git', '-C', str(ext_manual), 'add', 'draft.md'], check=True)\n"
                    "            subprocess.run(\n"
                    "                ['git', '-C', str(ext_manual), '-c', 'user.name=ext', '-c', 'user.email=ext@example.invalid',\n"
                    "                 'commit', '-q', '-m', 'external commit'],\n"
                    "                check=True,\n"
                    "            )\n"
                    "            (ext_manual / 'local.txt').write_text('external sole copy\\n', encoding='utf-8')\n"
                    "            if scenario == 'existing_dir_git_swap':\n"
                    "                (repo / '.git').rename(moved_aside)\n"
                    "                for item_p in list(ext_manual.iterdir()):\n"
                    "                    shutil.move(str(item_p), str(repo / item_p.name))\n"
                    "            else:\n"
                    "                repo.rename(moved_aside)\n"
                    "                ext_manual.rename(repo)\n"
                    "            state['new_git_ino'] = (repo / '.git').lstat().st_ino\n"
                    "            rc_wait = p.wait()\n"
                    "            assert rc_wait == 0, rc_wait\n"
                    "        yield\n"
                    "rc = pytest.main(['-q', '-s', '-p', 'no:cacheprovider', target], plugins=[_SwapBeforeYield()])\n"
                    "assert rc == 0 and state['fired'], (rc, state)\n"
                    "assert state['old_git_ino'] != state['new_git_ino'], state\n"
                    "print(f'ASYNC_SWAP {state[\"target\"]} {state[\"old_git_ino\"]} {state[\"new_git_ino\"]}')\n"
                )
                env = {**os.environ, "TMPDIR": str(run_dir), "TMP": str(run_dir), "TEMP": str(run_dir)}
                env.pop("PYTEST_DEBUG_TEMPROOT", None)
                proc = subprocess.run(
                    [sys.executable, "-c", runner_code, str(run_dir), pytest_of_name, str(ext_manual), str(moved_aside), pytest_target, scenario],
                    env=env,
                    cwd=str(repo_root),
                    capture_output=True,
                    text=True,
                    timeout=120,
                )
                self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
                self.assertIn("7 passed", proc.stdout, proc.stdout + proc.stderr)
                self.assertIn("ASYNC_SWAP", proc.stdout, proc.stdout + proc.stderr)
                repo_name = "async-repo" if scenario == "existing_dir_git_swap" else "new-async-repo"
                target_file = run_dir / pytest_of_name / "pytest-0" / "test_unreadable_candidate_neve0" / repo_name / "local.txt"
                self.assertTrue(target_file.exists(), target_file)

                for apply_flag in (False, True):
                    self.offset = 7 * 3600.0
                    sw = scratch.Sweep(
                        scratch.scratch_cleanup_settings(self.config),
                        repo_root=self.repo, state=state, apply=apply_flag, proc=self.proc,
                    )
                    rep = sw.run()
                    self.assertEqual((rep["removed"], rep["archived"]), (0, 0), (scenario, apply_flag, rep))
                    self.assertEqual(rep["kept"], {"unsaved_git": 1}, (scenario, apply_flag, rep))
                    self.assertFalse(any("pytest_fixture_git" in item for item in sw.entries), sw.entries)
                    self.assertTrue(target_file.exists())
                    self.assertEqual(target_file.read_text(encoding="utf-8"), "external sole copy\n")

                archived_rep = self.sweep(hours=100, state=state, apply=True)
                self.assertEqual((archived_rep["removed"], archived_rep["archived"]), (1, 1), archived_rep)
                rel_member = str(target_file.relative_to(self.root))
                found = False
                for arc in self.archived():
                    with tarfile.open(arc, "r:gz") as tar:
                        if rel_member in set(tar.getnames()):
                            self.assertEqual(tar.extractfile(rel_member).read(), b"external sole copy\n")
                            found = True
                            break
                self.assertTrue(found, f"missing archived {rel_member}")

        # Positive control: synchronous subprocess.run git init on a brand-new path IS attested.
        pos_run_dir, pos_state = self._ended_run("round8-a-sync-new-pos")
        pos_code = (
            "import pathlib, pytest, subprocess, sys\n"
            "target = sys.argv[1]\n"
            "state = {'fired': False}\n"
            "class _SyncNewRepo:\n"
            "    @pytest.hookimpl(hookwrapper=True, trylast=True)\n"
            "    def pytest_runtest_call(self, item):\n"
            "        if not state['fired']:\n"
            "            state['fired'] = True\n"
            "            new_repo = item.funcargs['tmp_path'] / 'sync-new-repo'\n"
            "            subprocess.run(['git', 'init', '-q', str(new_repo)], check=True)\n"
            "        yield\n"
            "rc = pytest.main(['-q', '-s', '-p', 'no:cacheprovider', target], plugins=[_SyncNewRepo()])\n"
            "assert rc == 0 and state['fired'], (rc, state)\n"
        )
        pos_env = {**os.environ, "TMPDIR": str(pos_run_dir), "TMP": str(pos_run_dir), "TEMP": str(pos_run_dir)}
        pos_env.pop("PYTEST_DEBUG_TEMPROOT", None)
        pos_proc = subprocess.run(
            [sys.executable, "-c", pos_code, pytest_target],
            env=pos_env, cwd=str(repo_root), capture_output=True, text=True, timeout=120,
        )
        self.assertEqual(pos_proc.returncode, 0, pos_proc.stdout + pos_proc.stderr)
        self.assertIn("7 passed", pos_proc.stdout, pos_proc.stdout + pos_proc.stderr)
        self.offset = 7 * 3600.0
        pos_sw = scratch.Sweep(
            scratch.scratch_cleanup_settings(self.config),
            repo_root=self.repo, state=pos_state, apply=True, proc=self.proc,
        )
        pos_rep = pos_sw.run()
        self.assertEqual((pos_rep["removed"], pos_rep["archived"]), (1, 0), pos_rep)
        self.assertEqual(pos_rep["errors"], [], pos_rep)
        self.assertEqual(pos_sw.entries[0].get("pytest_fixture_git"), 8, pos_sw.entries)
        self.assertFalse(pos_run_dir.exists())

    def test_a2_post_exit_git_hook_addition_invalidates_attestation(self) -> None:
        import stat

        repo_root = Path(__file__).resolve().parents[2]
        pytest_target = (
            str(repo_root / "tests" / "voice_evidence_test.py")
            + "::test_unreadable_candidate_never_falls_back_to_tool_tree"
        )
        pytest_of_name = f"pytest-of-{getpass.getuser()}"
        run_dir, state = self._ended_run("round8-a2-post-exit-hook")
        env = {**os.environ, "TMPDIR": str(run_dir), "TMP": str(run_dir), "TEMP": str(run_dir)}
        env.pop("PYTEST_DEBUG_TEMPROOT", None)
        proc = subprocess.run(
            [sys.executable, "-B", "-m", "pytest", "-q", "-p", "no:cacheprovider", pytest_target],
            env=env, cwd=str(repo_root), capture_output=True, text=True, timeout=120,
        )
        self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
        self.assertIn("7 passed", proc.stdout, proc.stdout + proc.stderr)

        hook_path = run_dir / pytest_of_name / "pytest-0" / "test_unreadable_candidate_neve0" / "repo" / ".git" / "hooks" / "pre-commit"
        hook_path.parent.mkdir(parents=True, exist_ok=True)
        hook_path.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
        hook_path.chmod(0o755)

        for apply_flag in (False, True):
            with self.subTest(apply=apply_flag):
                self.offset = 7 * 3600.0
                sw = scratch.Sweep(
                    scratch.scratch_cleanup_settings(self.config),
                    repo_root=self.repo, state=state, apply=apply_flag, proc=self.proc,
                )
                rep = sw.run()
                self.assertEqual((rep["removed"], rep["archived"]), (0, 0), rep)
                self.assertEqual(rep["kept"], {"unsaved_git": 1}, rep)
                self.assertTrue(hook_path.exists())
                self.assertEqual(stat.S_IMODE(hook_path.lstat().st_mode), 0o755)

        archived_rep = self.sweep(hours=100, state=state, apply=True)
        self.assertEqual((archived_rep["removed"], archived_rep["archived"]), (1, 1), archived_rep)
        rel_member = str(hook_path.relative_to(self.root))
        found = False
        for arc in self.archived():
            with tarfile.open(arc, "r:gz") as tar:
                if rel_member in set(tar.getnames()):
                    self.assertEqual(tar.extractfile(rel_member).read(), b"#!/bin/sh\nexit 0\n")
                    found = True
                    break
        self.assertTrue(found, f"missing archived {rel_member}")

    def test_p_bound_unix_socket_unreadable_net_and_relative_bind_are_kept(self) -> None:
        run_dir, state = self._ended_run("round8-p-unix-socket")
        case_dir = self._make_pytest_case_dir(run_dir, "test_socket_case", case_num=0)
        repo = case_dir / "repo"
        self._init_fixture_repo(repo)
        scratch.write_pytest_fixture_git_provenance(case_dir.parent)

        iso_proc = self.repo.parent / "iso-proc-round8-p"
        net_dir = iso_proc / "net"
        net_dir.mkdir(parents=True, exist_ok=True)
        (iso_proc / str(os.getpid())).symlink_to(f"/proc/{os.getpid()}")
        self.addCleanup(lambda: net_dir.exists() and net_dir.chmod(0o700))

        def refresh_net() -> str:
            table = Path("/proc/net/unix").read_text(encoding="utf-8")
            (net_dir / "unix").write_text(table, encoding="utf-8")
            return table

        sock_abs = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        sock_rel: socket.socket | None = None
        orig_cwd = os.getcwd()
        try:
            abs_path = run_dir / "s"
            sock_abs.bind(str(abs_path))
            sock_abs.listen(1)
            table_abs = refresh_net()
            self.assertIn(str(abs_path), table_abs)

            # Readable net/unix protects the bound socket.
            self.offset = 7 * 3600.0
            sw_ok = scratch.Sweep(
                scratch.scratch_cleanup_settings(self.config),
                repo_root=self.repo, state=state, apply=False, proc=iso_proc,
            )
            rep_ok = sw_ok.run()
            self.assertEqual((rep_ok["removed"], rep_ok["kept"]), (0, {"in_use": 1}), rep_ok)

            # Unreadable net dir must fail closed and report an error.
            net_dir.chmod(0o000)
            for apply_flag in (False, True):
                with self.subTest(mode="unreadable_net", apply=apply_flag):
                    sw_err = scratch.Sweep(
                        scratch.scratch_cleanup_settings(self.config),
                        repo_root=self.repo, state=state, apply=apply_flag, proc=iso_proc,
                    )
                    rep_err = sw_err.run()
                    self.assertEqual((rep_err["removed"], rep_err["archived"]), (0, 0), rep_err)
                    self.assertEqual(rep_err["kept"], {"proc_unreadable": 1}, rep_err)
                    self.assertTrue(rep_err["errors"], rep_err)
                    self.assertTrue(abs_path.exists())
            net_dir.chmod(0o700)

            # Close abs socket, bind a relative-name socket inside run_dir then return to orig_cwd.
            sock_abs.close()
            sock_rel = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
            try:
                os.chdir(run_dir)
                sock_rel.bind("rel_s")
                sock_rel.listen(1)
            finally:
                os.chdir(orig_cwd)
            rel_path = run_dir / "rel_s"
            table_rel = refresh_net()
            self.assertIn("rel_s", table_rel)
            self.assertNotIn(str(rel_path), table_rel)

            for apply_flag in (False, True):
                with self.subTest(mode="relative_bind", apply=apply_flag):
                    sw_rel = scratch.Sweep(
                        scratch.scratch_cleanup_settings(self.config),
                        repo_root=self.repo, state=state, apply=apply_flag, proc=iso_proc,
                    )
                    rep_rel = sw_rel.run()
                    self.assertEqual((rep_rel["removed"], rep_rel["archived"]), (0, 0), rep_rel)
                    self.assertEqual(rep_rel["kept"], {"in_use": 1}, rep_rel)
                    self.assertEqual(rep_rel["errors"], [], rep_rel)
                    self.assertTrue(rel_path.exists())
        finally:
            os.chdir(orig_cwd)
            net_dir.chmod(0o700)
            sock_abs.close()
            if sock_rel is not None:
                sock_rel.close()

        # Positive control: once sockets are closed, the attested repo can be cleaned.
        refresh_net()
        sw_after = scratch.Sweep(
            scratch.scratch_cleanup_settings(self.config),
            repo_root=self.repo, state=state, apply=True, proc=iso_proc,
        )
        rep_after = sw_after.run()
        self.assertEqual((rep_after["removed"], rep_after["archived"]), (1, 0), rep_after)
        self.assertEqual(rep_after["errors"], [], rep_after)
        self.assertFalse(run_dir.exists())

    def test_p_renamed_and_at_prefixed_bound_unix_sockets_are_kept(self) -> None:
        scenarios = ("renamed_from_outside", "relative_at_prefixed_bind")
        for scenario in scenarios:
            with self.subTest(scenario=scenario):
                run_dir, state = self._ended_run(f"round9-p-{scenario}")
                case_dir = self._make_pytest_case_dir(run_dir, "test_socket_r9", case_num=0)
                repo = case_dir / "repo"
                self._init_fixture_repo(repo)
                scratch.write_pytest_fixture_git_provenance(case_dir.parent)

                iso_proc = self.repo.parent / f"iso-proc-r9-p-{scenario}"
                net_dir = iso_proc / "net"
                net_dir.mkdir(parents=True, exist_ok=True)
                (iso_proc / str(os.getpid())).symlink_to(f"/proc/{os.getpid()}")

                def refresh_net() -> str:
                    table = Path("/proc/net/unix").read_text(encoding="utf-8")
                    (net_dir / "unix").write_text(table, encoding="utf-8")
                    return table

                listener = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
                orig_cwd = os.getcwd()
                try:
                    if scenario == "renamed_from_outside":
                        ext_sock = self.repo.parent / f"ext-sock-orig-{os.getpid()}"
                        ext_sock.unlink(missing_ok=True)
                        listener.bind(str(ext_sock))
                        listener.listen(1)
                        sock_path = run_dir / "s"
                        ext_sock.rename(sock_path)
                    else:
                        sock_path = run_dir / "@sock"
                        try:
                            os.chdir(run_dir)
                            listener.bind("@sock")
                            listener.listen(1)
                        finally:
                            os.chdir(orig_cwd)

                    # Verify listener is actively reachable at its path inside run_dir.
                    client = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
                    try:
                        client.connect(str(sock_path))
                        accepted, _ = listener.accept()
                        accepted.close()
                    finally:
                        client.close()

                    refresh_net()
                    self.offset = 7 * 3600.0
                    for apply_flag in (False, True):
                        sw = scratch.Sweep(
                            scratch.scratch_cleanup_settings(self.config),
                            repo_root=self.repo, state=state, apply=apply_flag, proc=iso_proc,
                        )
                        rep = sw.run()
                        self.assertEqual((rep["removed"], rep["archived"]), (0, 0), (scenario, apply_flag, rep))
                        self.assertEqual(rep["kept"], {"in_use": 1}, (scenario, apply_flag, rep))
                        self.assertEqual(rep["errors"], [], (scenario, apply_flag, rep))
                        self.assertTrue(sock_path.exists(), (scenario, apply_flag, sock_path))
                finally:
                    os.chdir(orig_cwd)
                    listener.close()

                # Positive control: after closing the listener, the attested repo can be cleaned.
                refresh_net()
                sw_after = scratch.Sweep(
                    scratch.scratch_cleanup_settings(self.config),
                    repo_root=self.repo, state=state, apply=True, proc=iso_proc,
                )
                rep_after = sw_after.run()
                self.assertEqual((rep_after["removed"], rep_after["archived"]), (1, 0), (scenario, rep_after))
                self.assertEqual(rep_after["errors"], [], (scenario, rep_after))
                self.assertFalse(run_dir.exists(), (scenario, run_dir))

    def test_d_single_entry_rechecks_board_and_state_after_process_scan_before_removal(self) -> None:
        scenarios = ("mid_scan_new_open_task", "mid_scan_worker_running", "unreferenced_control")
        for scenario in scenarios:
            with self.subTest(scenario=scenario):
                work = self.repo.parent / f"r9-d-{scenario}"
                work.mkdir(parents=True, exist_ok=True)
                sc_root = work / "scratch"
                sc_root.mkdir()
                sc_archives = work / "archives"
                sc_state = work / "state.json"
                sc_status = work / "status.json"

                run_id = f"r9-d-worker-{scenario}"
                run_dir = scratch.run_scratch_dir(sc_root, run_id)
                case_dir = self._make_pytest_case_dir(run_dir, "test_d_r9", case_num=0)
                repo = self._init_fixture_repo(case_dir / "repo", commit=True, untracked=False)
                seed = repo / "seed.txt"
                self.assertTrue(seed.exists())
                scratch.write_pytest_fixture_git_provenance(case_dir.parent)

                sc_state.write_text(
                    json.dumps({"workers": {run_id: {"status": "completed"}}}),
                    encoding="utf-8",
                )
                sc_status.write_text(json.dumps({"tasks": []}), encoding="utf-8")

                settings = scratch.scratch_cleanup_settings({
                    "supervisor": {
                        "scratch_cleanup": {
                            "root": str(sc_root),
                            "archive_root": str(sc_archives),
                            "archive_min_free_gb": 0,
                        }
                    }
                })
                self.offset = 7 * 3600.0
                sw = scratch.Sweep(
                    settings,
                    repo_root=self.repo,
                    state={"workers": {run_id: {"status": "completed"}}},
                    state_file=sc_state,
                    status_file=sc_status,
                    apply=True,
                    proc=self.proc,
                )
                orig_process_texts = sw._process_texts
                calls = {"n": 0}

                def atomic_replace(target: Path, payload: dict[str, object]) -> None:
                    tmp = target.with_suffix(".tmp")
                    tmp.write_text(json.dumps(payload), encoding="utf-8")
                    os.replace(tmp, target)

                def wrapped_process_texts():
                    calls["n"] += 1
                    if calls["n"] == 2:
                        if scenario == "mid_scan_new_open_task":
                            atomic_replace(
                                sc_status,
                                {
                                    "tasks": [
                                        {
                                            "id": "TASK-R9-D",
                                            "status": "in_progress",
                                            "artifacts": [str(seed)],
                                        }
                                    ]
                                },
                            )
                        elif scenario == "mid_scan_worker_running":
                            atomic_replace(
                                sc_state,
                                {"workers": {run_id: {"status": "running"}}},
                            )
                    return orig_process_texts()

                sw._process_texts = wrapped_process_texts  # type: ignore[method-assign]
                rep = sw.run()
                self.assertGreaterEqual(calls["n"], 2, (scenario, calls, rep))
                if scenario == "unreferenced_control":
                    self.assertEqual((rep["removed"], rep["archived"]), (1, 0), (scenario, rep))
                    self.assertEqual(rep["errors"], [], (scenario, rep))
                    self.assertFalse(seed.exists())
                elif scenario == "mid_scan_new_open_task":
                    self.assertEqual((rep["removed"], rep["archived"]), (0, 0), (scenario, rep))
                    self.assertEqual(rep["kept"], {"open_task": 1}, (scenario, rep))
                    self.assertEqual(rep["errors"], [], (scenario, rep))
                    self.assertTrue(seed.exists())
                else:
                    self.assertEqual((rep["removed"], rep["archived"]), (0, 0), (scenario, rep))
                    self.assertEqual(rep["kept"], {"active_run": 1}, (scenario, rep))
                    self.assertEqual(rep["errors"], [], (scenario, rep))
                    self.assertTrue(seed.exists())

    def test_a_subprocess_run_and_call_honor_env_cwd_and_native_git_init_semantics(self) -> None:
        repo_root = Path(__file__).resolve().parents[2]
        pytest_target = (
            str(repo_root / "tests" / "voice_evidence_test.py")
            + "::test_unreadable_candidate_never_falls_back_to_tool_tree"
        )
        pytest_of_name = f"pytest-of-{getpass.getuser()}"

        for api_name in ("run", "call"):
            for scenario in ("explicit_env_template", "inherited_env_template", "missing_c_dir", "valid_cwd_and_new"):
                with self.subTest(api=api_name, scenario=scenario):
                    run_dir, state = self._ended_run(f"r9-a-{api_name}-{scenario}")
                    ext_tpl = self.repo.parent / f"r9-tpl-{api_name}-{scenario}"
                    hooks_dir = ext_tpl / "hooks"
                    hooks_dir.mkdir(parents=True, exist_ok=True)
                    special_hook = hooks_dir / "special"
                    special_hook.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
                    special_hook.chmod(0o755)

                    runner_code = (
                        "import os, pathlib, pytest, subprocess, sys\n"
                        "target = sys.argv[1]\n"
                        "api_name = sys.argv[2]\n"
                        "scenario = sys.argv[3]\n"
                        "ext_tpl = sys.argv[4]\n"
                        "state = {'fired': False, 'rc': None, 'missing': None, 'hook_copied': None}\n"
                        "def invoke(cmd, **kw):\n"
                        "    if api_name == 'run':\n"
                        "        return subprocess.run(cmd, **kw).returncode\n"
                        "    return subprocess.call(cmd, **kw)\n"
                        "class _InitHook:\n"
                        "    @pytest.hookimpl(hookwrapper=True, trylast=True)\n"
                        "    def pytest_runtest_call(self, item):\n"
                        "        if not state['fired']:\n"
                        "            state['fired'] = True\n"
                        "            tp = item.funcargs['tmp_path']\n"
                        "            if scenario == 'explicit_env_template':\n"
                        "                repo = tp / 'tpl-repo'\n"
                        "                repo.mkdir(parents=True, exist_ok=True)\n"
                        "                env = {**os.environ, 'GIT_TEMPLATE_DIR': ext_tpl}\n"
                        "                rc = invoke(['git', '-C', str(repo), 'init', '-q'], env=env)\n"
                        "                state['rc'] = rc\n"
                        "                state['hook_copied'] = (repo / '.git' / 'hooks' / 'special').exists()\n"
                        "                (repo / 'local.txt').write_text('sole template copy\\n', encoding='utf-8')\n"
                        "            elif scenario == 'inherited_env_template':\n"
                        "                repo = tp / 'inh-repo'\n"
                        "                repo.mkdir(parents=True, exist_ok=True)\n"
                        "                old_tpl = os.environ.get('GIT_TEMPLATE_DIR')\n"
                        "                os.environ['GIT_TEMPLATE_DIR'] = ext_tpl\n"
                        "                try:\n"
                        "                    rc = invoke(['git', '-C', str(repo), 'init', '-q'])\n"
                        "                finally:\n"
                        "                    if old_tpl is None:\n"
                        "                        os.environ.pop('GIT_TEMPLATE_DIR', None)\n"
                        "                    else:\n"
                        "                        os.environ['GIT_TEMPLATE_DIR'] = old_tpl\n"
                        "                state['rc'] = rc\n"
                        "                state['hook_copied'] = (repo / '.git' / 'hooks' / 'special').exists()\n"
                        "                (repo / 'local.txt').write_text('sole inherited copy\\n', encoding='utf-8')\n"
                        "            elif scenario == 'missing_c_dir':\n"
                        "                missing = tp / 'does-not-exist'\n"
                        "                state['missing'] = str(missing)\n"
                        "                rc = invoke(['git', '-C', str(missing), 'init', '-q'])\n"
                        "                state['rc'] = rc\n"
                        "                assert not missing.exists(), f'created missing dir: {missing}'\n"
                        "            else:\n"
                        "                cwd_repo = tp / 'cwd-repo'\n"
                        "                cwd_repo.mkdir(parents=True, exist_ok=True)\n"
                        "                rc1 = invoke(['git', 'init', '-q'], cwd=str(cwd_repo))\n"
                        "                new_repo = tp / 'new-repo'\n"
                        "                rc2 = invoke(['git', 'init', '-q', str(new_repo)])\n"
                        "                state['rc'] = (rc1, rc2)\n"
                        "        yield\n"
                        "pytest_rc = pytest.main(['-q', '-s', '-p', 'no:cacheprovider', target], plugins=[_InitHook()])\n"
                        "assert pytest_rc == 0 and state['fired'], (pytest_rc, state)\n"
                        "print('R9A_STATE', repr(state))\n"
                    )
                    env = {**os.environ, "TMPDIR": str(run_dir), "TMP": str(run_dir), "TEMP": str(run_dir)}
                    env.pop("PYTEST_DEBUG_TEMPROOT", None)
                    env.pop("GIT_TEMPLATE_DIR", None)
                    proc = subprocess.run(
                        [sys.executable, "-c", runner_code, pytest_target, api_name, scenario, str(ext_tpl)],
                        env=env, cwd=str(repo_root), capture_output=True, text=True, timeout=120,
                    )
                    self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
                    self.assertIn("7 passed", proc.stdout, proc.stdout + proc.stderr)
                    self.assertIn("R9A_STATE", proc.stdout, proc.stdout + proc.stderr)

                    if scenario == "missing_c_dir":
                        self.assertIn("'rc': 128", proc.stdout, proc.stdout + proc.stderr)
                        missing_path = run_dir / pytest_of_name / "pytest-0" / "test_unreadable_candidate_neve0" / "does-not-exist"
                        self.assertFalse(missing_path.exists())
                        scratch.Sweep._remove(run_dir)
                        continue

                    if scenario in ("explicit_env_template", "inherited_env_template"):
                        self.assertIn("'hook_copied': True", proc.stdout, proc.stdout + proc.stderr)
                        repo_name = "tpl-repo" if scenario == "explicit_env_template" else "inh-repo"
                        local_file = run_dir / pytest_of_name / "pytest-0" / "test_unreadable_candidate_neve0" / repo_name / "local.txt"
                        self.assertTrue(local_file.exists(), local_file)
                        self.offset = 7 * 3600.0
                        sw = scratch.Sweep(
                            scratch.scratch_cleanup_settings(self.config),
                            repo_root=self.repo, state=state, apply=True, proc=self.proc,
                        )
                        rep = sw.run()
                        self.assertEqual((rep["removed"], rep["archived"]), (0, 0), (api_name, scenario, rep))
                        self.assertEqual(rep["kept"], {"unsaved_git": 1}, (api_name, scenario, rep))
                        self.assertTrue(local_file.exists())
                        scratch.Sweep._remove(run_dir)
                    else:
                        self.assertIn("'rc': (0, 0)", proc.stdout, proc.stdout + proc.stderr)
                        self.offset = 7 * 3600.0
                        sw = scratch.Sweep(
                            scratch.scratch_cleanup_settings(self.config),
                            repo_root=self.repo, state=state, apply=True, proc=self.proc,
                        )
                        rep = sw.run()
                        self.assertEqual((rep["removed"], rep["archived"]), (1, 0), (api_name, scenario, rep))
                        self.assertEqual(rep["errors"], [], (api_name, scenario, rep))
                        self.assertEqual(sw.entries[0].get("pytest_fixture_git"), 9, sw.entries)
                        self.assertFalse(run_dir.exists())

    def test_p_netlink_unavailable_keeps_renamed_reused_and_at_renamed_sockets(self) -> None:
        scenarios = ("renamed_old_name_reused", "relative_at_renamed")
        for scenario in scenarios:
            with self.subTest(scenario=scenario):
                run_dir, state = self._ended_run(f"r10-p-{scenario}")
                case_dir = self._make_pytest_case_dir(run_dir, "test_socket_r10", case_num=0)
                repo = case_dir / "repo"
                self._init_fixture_repo(repo)
                scratch.write_pytest_fixture_git_provenance(case_dir.parent)

                iso_proc = self.repo.parent / f"iso-proc-r10-p-{scenario}"
                net_dir = iso_proc / "net"
                net_dir.mkdir(parents=True, exist_ok=True)
                (iso_proc / str(os.getpid())).symlink_to(f"/proc/{os.getpid()}")

                def refresh_net() -> str:
                    table = Path("/proc/net/unix").read_text(encoding="utf-8")
                    (net_dir / "unix").write_text(table, encoding="utf-8")
                    return table

                listener1 = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
                listener2: socket.socket | None = None
                orig_cwd = os.getcwd()
                sock_path = run_dir / "s"
                try:
                    try:
                        if scenario == "renamed_old_name_reused":
                            ext_sock = self.repo.parent / f"r10-ext-{os.getpid()}"
                            ext_sock.unlink(missing_ok=True)
                            listener1.bind(str(ext_sock))
                            listener1.listen(1)
                            ext_sock.rename(sock_path)
                            # Reuse the exact bind-time pathname with a second active listener.
                            listener2 = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
                            listener2.bind(str(ext_sock))
                            listener2.listen(1)
                        else:
                            try:
                                os.chdir(run_dir)
                                listener1.bind("@sock")
                                listener1.listen(1)
                                os.rename("@sock", "s")
                            finally:
                                os.chdir(orig_cwd)

                        # Confirm listener1 is still live and reachable via run_dir/s.
                        client = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
                        try:
                            os.chdir(run_dir)
                            client.connect("s")
                            accepted, _ = listener1.accept()
                            accepted.close()
                        finally:
                            os.chdir(orig_cwd)
                            client.close()

                        refresh_net()
                        self.offset = 7 * 3600.0

                        # When NETLINK_SOCK_DIAG is unavailable, fail closed (keep as in_use).
                        with mock.patch.object(scratch, "_bound_unix_vfs_ids", return_value=None):
                            for apply_flag in (False, True):
                                sw = scratch.Sweep(
                                    scratch.scratch_cleanup_settings(self.config),
                                    repo_root=self.repo, state=state, apply=apply_flag, proc=iso_proc,
                                )
                                rep = sw.run()
                                self.assertEqual((rep["removed"], rep["archived"]), (0, 0), (scenario, apply_flag, rep))
                                self.assertEqual(rep["kept"], {"in_use": 1}, (scenario, apply_flag, rep))
                                self.assertEqual(rep["errors"], [], (scenario, apply_flag, rep))
                                self.assertTrue(sock_path.exists(), (scenario, apply_flag, sock_path))

                        # With normal netlink, both scenarios are also kept as in_use.
                        sw_nl = scratch.Sweep(
                            scratch.scratch_cleanup_settings(self.config),
                            repo_root=self.repo, state=state, apply=False, proc=iso_proc,
                        )
                        rep_nl = sw_nl.run()
                        self.assertEqual((rep_nl["removed"], rep_nl["archived"]), (0, 0), (scenario, rep_nl))
                        self.assertEqual(rep_nl["kept"], {"in_use": 1}, (scenario, rep_nl))
                        self.assertEqual(rep_nl["errors"], [], (scenario, rep_nl))
                    finally:
                        os.chdir(orig_cwd)
                        listener1.close()
                        if listener2 is not None:
                            listener2.close()

                    # Positive control: after closing listeners, the attested repo can be cleaned.
                    refresh_net()
                    sw_after = scratch.Sweep(
                        scratch.scratch_cleanup_settings(self.config),
                        repo_root=self.repo, state=state, apply=True, proc=iso_proc,
                    )
                    rep_after = sw_after.run()
                    self.assertEqual((rep_after["removed"], rep_after["archived"]), (1, 0), (scenario, rep_after))
                    self.assertEqual(rep_after["errors"], [], (scenario, rep_after))
                    self.assertFalse(run_dir.exists(), (scenario, run_dir))
                finally:
                    if run_dir.exists():
                        scratch.Sweep._remove(run_dir)

    def test_a_external_template_config_abbrev_and_child_umask_semantics(self) -> None:
        repo_root = Path(__file__).resolve().parents[2]
        pytest_target = (
            str(repo_root / "tests" / "voice_evidence_test.py")
            + "::test_unreadable_candidate_never_falls_back_to_tool_tree"
        )
        pytest_of_name = f"pytest-of-{getpass.getuser()}"

        with self.subTest(scenario="external_template_variants"):
            run_dir, state = self._ended_run("r10-a-template-variants")
            ext_tpl = self.repo.parent / "r10-ext-tpl"
            hooks_dir = ext_tpl / "hooks"
            hooks_dir.mkdir(parents=True, exist_ok=True)
            special_hook = hooks_dir / "special"
            special_hook.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
            special_hook.chmod(0o755)
            global_cfg = self.repo.parent / "r10-global.gitconfig"
            global_cfg.write_text(f"[init]\n\ttemplateDir = {ext_tpl}\n", encoding="utf-8")

            runner_code = (
                "import os, pathlib, pytest, subprocess, sys\n"
                "target, ext_tpl, global_cfg = sys.argv[1:4]\n"
                "state = {'fired': False, 'copied': {}, 'rcs': {}}\n"
                "class _InitHook:\n"
                "    @pytest.hookimpl(hookwrapper=True, trylast=True)\n"
                "    def pytest_runtest_call(self, item):\n"
                "        if not state['fired']:\n"
                "            state['fired'] = True\n"
                "            tp = item.funcargs['tmp_path']\n"
                "            r1 = tp / 'cfg-global-repo'\n"
                "            r2 = tp / 'config-env-repo'\n"
                "            r3 = tp / 'abbrev-templ-repo'\n"
                "            for r in (r1, r2, r3):\n"
                "                r.mkdir(parents=True, exist_ok=True)\n"
                "            env1 = {**os.environ, 'GIT_CONFIG_GLOBAL': global_cfg}\n"
                "            rc1 = subprocess.run(['git', '-C', str(r1), 'init', '-q'], env=env1, check=False).returncode\n"
                "            env2 = {**os.environ, 'TPL': ext_tpl}\n"
                "            rc2 = subprocess.run(['git', '--config-env=init.templateDir=TPL', '-C', str(r2), 'init', '-q'], env=env2, check=False).returncode\n"
                "            rc3 = subprocess.run(['git', '-C', str(r3), 'init', '-q', f'--templ={ext_tpl}'], check=False).returncode\n"
                "            state['rcs'] = {'global': rc1, 'config_env': rc2, 'abbrev': rc3}\n"
                "            for name, r in (('global', r1), ('config_env', r2), ('abbrev', r3)):\n"
                "                state['copied'][name] = (r / '.git' / 'hooks' / 'special').exists()\n"
                "                (r / 'local.txt').write_text(f'sole {name}\\n', encoding='utf-8')\n"
                "        yield\n"
                "pytest_rc = pytest.main(['-q', '-s', '-p', 'no:cacheprovider', target], plugins=[_InitHook()])\n"
                "assert pytest_rc == 0 and state['fired'], (pytest_rc, state)\n"
                "assert state['rcs'] == {'global': 0, 'config_env': 0, 'abbrev': 0}, state\n"
                "assert all(state['copied'].values()), state\n"
                "print('R10A_TPL_OK', repr(state))\n"
            )
            env = {**os.environ, "TMPDIR": str(run_dir), "TMP": str(run_dir), "TEMP": str(run_dir)}
            for k in ("PYTEST_DEBUG_TEMPROOT", "GIT_TEMPLATE_DIR", "GIT_CONFIG_GLOBAL"):
                env.pop(k, None)
            proc = subprocess.run(
                [sys.executable, "-c", runner_code, pytest_target, str(ext_tpl), str(global_cfg)],
                env=env, cwd=str(repo_root), capture_output=True, text=True, timeout=120,
            )
            self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
            self.assertIn("7 passed", proc.stdout, proc.stdout + proc.stderr)
            self.assertIn("R10A_TPL_OK", proc.stdout, proc.stdout + proc.stderr)

            basetemp = run_dir / pytest_of_name / "pytest-0"
            case_dir = basetemp / "test_unreadable_candidate_neve0"
            manifest = json.loads((basetemp / scratch.PYTEST_PROVENANCE_FILENAME).read_text(encoding="utf-8"))
            self.assertEqual(len(manifest["repos"]), 7, sorted(manifest["repos"]))
            for repo_name in ("cfg-global-repo", "config-env-repo", "abbrev-templ-repo"):
                self.assertTrue((case_dir / repo_name / "local.txt").exists(), repo_name)
                self.assertTrue((case_dir / repo_name / ".git" / "hooks" / "special").exists(), repo_name)

            self.offset = 7 * 3600.0
            for apply_flag in (False, True):
                sw = scratch.Sweep(
                    scratch.scratch_cleanup_settings(self.config),
                    repo_root=self.repo, state=state, apply=apply_flag, proc=self.proc,
                )
                rep = sw.run()
                self.assertEqual((rep["removed"], rep["archived"]), (0, 0), (apply_flag, rep))
                self.assertEqual(rep["kept"], {"unsaved_git": 1}, (apply_flag, rep))
                for repo_name in ("cfg-global-repo", "config-env-repo", "abbrev-templ-repo"):
                    self.assertTrue((case_dir / repo_name / "local.txt").exists(), (apply_flag, repo_name))
            scratch.Sweep._remove(run_dir)

        with self.subTest(scenario="child_umask_preserved"):
            run_dir, state = self._ended_run("r10-a-child-umask")
            runner_code = (
                "import json, os, pathlib, pytest, stat, subprocess, sys\n"
                "target = sys.argv[1]\n"
                "state = {'fired': False, 'modes': {}}\n"
                "class _UmaskHook:\n"
                "    @pytest.hookimpl(hookwrapper=True, trylast=True)\n"
                "    def pytest_runtest_call(self, item):\n"
                "        if not state['fired']:\n"
                "            state['fired'] = True\n"
                "            tp = item.funcargs['tmp_path']\n"
                "            old_umask = os.umask(0o022)\n"
                "            try:\n"
                "                p_run = tp / 'u-run'\n"
                "                p_call = tp / 'u-call'\n"
                "                p_popen = tp / 'u-popen'\n"
                "                rc1 = subprocess.run(['git', 'init', '-q', str(p_run)], umask=0o077, check=False).returncode\n"
                "                rc2 = subprocess.call(['git', 'init', '-q', str(p_call)], umask=0o077)\n"
                "                proc = subprocess.Popen(['git', 'init', '-q', str(p_popen)], umask=0o077)\n"
                "                rc3 = proc.wait()\n"
                "                assert (rc1, rc2, rc3) == (0, 0, 0), (rc1, rc2, rc3)\n"
                "                for name, p in (('run', p_run), ('call', p_call), ('popen', p_popen)):\n"
                "                    state['modes'][name] = {\n"
                "                        'checkout': oct(stat.S_IMODE(p.lstat().st_mode)),\n"
                "                        'git': oct(stat.S_IMODE((p / '.git').lstat().st_mode)),\n"
                "                    }\n"
                "            finally:\n"
                "                os.umask(old_umask)\n"
                "        yield\n"
                "pytest_rc = pytest.main(['-q', '-s', '-p', 'no:cacheprovider', target], plugins=[_UmaskHook()])\n"
                "assert pytest_rc == 0 and state['fired'], (pytest_rc, state)\n"
                "print('R10A_UMASK ' + json.dumps(state['modes'], sort_keys=True))\n"
            )
            env = {**os.environ, "TMPDIR": str(run_dir), "TMP": str(run_dir), "TEMP": str(run_dir)}
            env.pop("PYTEST_DEBUG_TEMPROOT", None)
            proc = subprocess.run(
                [sys.executable, "-c", runner_code, pytest_target],
                env=env, cwd=str(repo_root), capture_output=True, text=True, timeout=120,
            )
            self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
            self.assertIn("7 passed", proc.stdout, proc.stdout + proc.stderr)
            mode_line = [ln for ln in proc.stdout.splitlines() if ln.startswith("R10A_UMASK ")]
            self.assertEqual(len(mode_line), 1, proc.stdout + proc.stderr)
            modes = json.loads(mode_line[0][len("R10A_UMASK "):])
            self.assertEqual(
                modes["run"], modes["popen"], f"subprocess.run altered umask semantics: {modes}"
            )
            self.assertEqual(
                modes["call"], modes["popen"], f"subprocess.call altered umask semantics: {modes}"
            )
            self.assertEqual(modes["popen"], {"checkout": "0o700", "git": "0o700"}, modes)

            basetemp = run_dir / pytest_of_name / "pytest-0"
            manifest = json.loads((basetemp / scratch.PYTEST_PROVENANCE_FILENAME).read_text(encoding="utf-8"))
            self.assertEqual(len(manifest["repos"]), 7, sorted(manifest["repos"]))
            scratch.Sweep._remove(run_dir)

    def test_p_loaded_shared_library_in_maps_keeps_in_use_and_query_failure_protects(self) -> None:
        import _ctypes
        import shutil
        from control_plane.infra import worktree_maintenance

        repo_root = Path(__file__).resolve().parents[2]
        pytest_target = (
            str(repo_root / "tests" / "voice_evidence_test.py")
            + "::test_unreadable_candidate_never_falls_back_to_tool_tree"
        )
        pytest_of_name = f"pytest-of-{getpass.getuser()}"

        def build_iso_proc(base_proc: Path, pid: int | None) -> None:
            if base_proc.exists():
                for child in base_proc.iterdir():
                    if child.is_symlink() or child.is_file():
                        child.unlink()
                    else:
                        shutil.rmtree(child)
            base_proc.mkdir(parents=True, exist_ok=True)
            (base_proc / "net").symlink_to("/proc/net")
            if pid is not None:
                (base_proc / str(pid)).symlink_to(f"/proc/{pid}")

        with self.subTest(scenario="mapped_so_in_use_then_released"):
            run_dir, state = self._ended_run("r11-p-mapped-so")
            so_src = _ctypes.__file__
            assert so_src is not None
            runner_code = (
                "import pathlib, pytest, shutil, subprocess, sys\n"
                "target, so_src = sys.argv[1:3]\n"
                "state = {'fired': False}\n"
                "class _LibHook:\n"
                "    @pytest.hookimpl(hookwrapper=True, trylast=True)\n"
                "    def pytest_runtest_call(self, item):\n"
                "        if not state['fired']:\n"
                "            state['fired'] = True\n"
                "            tp = item.funcargs['tmp_path']\n"
                "            mylib = tp / 'mylib'\n"
                "            mylib.mkdir(parents=True, exist_ok=True)\n"
                "            rc = subprocess.run(['git', 'init', '-q', str(mylib)], check=False).returncode\n"
                "            assert rc == 0, rc\n"
                "            shutil.copy2(so_src, mylib / 'libfixture.so')\n"
                "        yield\n"
                "pytest_rc = pytest.main(['-q', '-s', '-p', 'no:cacheprovider', target], plugins=[_LibHook()])\n"
                "assert pytest_rc == 0 and state['fired'], (pytest_rc, state)\n"
            )
            env = {**os.environ, "TMPDIR": str(run_dir), "TMP": str(run_dir), "TEMP": str(run_dir)}
            env.pop("PYTEST_DEBUG_TEMPROOT", None)
            run_res = subprocess.run(
                [sys.executable, "-c", runner_code, pytest_target, so_src],
                env=env, cwd=str(repo_root), capture_output=True, text=True, timeout=120,
            )
            self.assertEqual(run_res.returncode, 0, run_res.stdout + run_res.stderr)
            self.assertIn("7 passed", run_res.stdout, run_res.stdout + run_res.stderr)

            basetemp = run_dir / pytest_of_name / "pytest-0"
            case_dir = basetemp / "test_unreadable_candidate_neve0"
            so_path = case_dir / "mylib" / "libfixture.so"
            manifest = json.loads((basetemp / scratch.PYTEST_PROVENANCE_FILENAME).read_text(encoding="utf-8"))
            self.assertEqual(manifest.get("version"), 2, manifest)
            self.assertEqual(len(manifest["repos"]), 8, sorted(manifest["repos"]))

            child_code = (
                "import ctypes, sys\n"
                "so = sys.stdin.readline().strip()\n"
                "lib = ctypes.CDLL(so)\n"
                "sys.stdout.write('LOADED\\n')\n"
                "sys.stdout.flush()\n"
                "sys.stdin.read()\n"
            )
            child = subprocess.Popen(
                [sys.executable, "-c", child_code],
                stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
            )
            iso_proc = self.repo.parent / "r11-p-iso-proc"
            try:
                assert child.stdin is not None and child.stdout is not None
                child.stdin.write(f"{so_path}\n")
                child.stdin.flush()
                self.assertEqual(child.stdout.readline().strip(), "LOADED")
                maps_text = Path(f"/proc/{child.pid}/maps").read_text(encoding="utf-8", errors="replace")
                self.assertIn(str(so_path), maps_text)
                fd_targets = []
                for fd_entry in Path(f"/proc/{child.pid}/fd").iterdir():
                    try:
                        fd_targets.append(os.readlink(fd_entry))
                    except OSError:
                        pass
                self.assertFalse(any(str(so_path) in t for t in fd_targets), fd_targets)

                build_iso_proc(iso_proc, child.pid)
                self.offset = 7 * 3600.0
                for apply_flag in (False, True):
                    sw = scratch.Sweep(
                        scratch.scratch_cleanup_settings(self.config),
                        repo_root=self.repo, state=state, apply=apply_flag, proc=iso_proc,
                    )
                    rep = sw.run()
                    self.assertEqual((rep["removed"], rep["archived"]), (0, 0), (apply_flag, rep))
                    self.assertEqual(rep["kept"], {"in_use": 1}, (apply_flag, rep))
                    self.assertEqual(rep["errors"], [], (apply_flag, rep))
                    self.assertIsNone(child.poll(), "child exited unexpectedly")
                    maps_after = Path(f"/proc/{child.pid}/maps").read_text(encoding="utf-8", errors="replace")
                    self.assertIn(str(so_path), maps_after)
                    self.assertNotIn("(deleted)", maps_after)
                    self.assertTrue(so_path.exists(), apply_flag)
            finally:
                if child.stdin is not None and not child.stdin.closed:
                    child.stdin.close()
                try:
                    child.wait(timeout=10)
                except subprocess.TimeoutExpired:
                    child.kill()
                    child.wait(timeout=10)
                if child.stdout is not None:
                    child.stdout.close()
                if child.stderr is not None:
                    child.stderr.close()

            # Positive control: once the child exits and unmaps libfixture.so, cleanup succeeds.
            build_iso_proc(iso_proc, None)
            sw_after = scratch.Sweep(
                scratch.scratch_cleanup_settings(self.config),
                repo_root=self.repo, state=state, apply=True, proc=iso_proc,
            )
            rep_after = sw_after.run()
            self.assertEqual((rep_after["removed"], rep_after["archived"]), (1, 0), rep_after)
            self.assertEqual(rep_after["errors"], [], rep_after)
            self.assertFalse(run_dir.exists(), run_dir)

        with self.subTest(scenario="maps_unreadable_fails_closed"):
            run_dir, state = self._ended_run("r11-p-maps-unreadable")
            self._make_pytest_case_dir(run_dir, "test_maps_err", case_num=0)
            sleeper = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(30)"])
            fake_proc = self.repo.parent / "r11-p-fake-proc"
            maps_file = fake_proc / str(sleeper.pid) / "maps"
            try:
                pid_dir = fake_proc / str(sleeper.pid)
                (pid_dir / "fd").mkdir(parents=True, exist_ok=True)
                (fake_proc / "net").symlink_to("/proc/net")
                (pid_dir / "cmdline").write_bytes(b"python3\0")
                (pid_dir / "environ").write_bytes(b"")
                (pid_dir / "cwd").symlink_to("/tmp")
                (pid_dir / "exe").symlink_to(sys.executable)
                maps_file.write_text("", encoding="utf-8")
                os.chmod(maps_file, 0o000)

                self.offset = 7 * 3600.0
                for apply_flag in (False, True):
                    sw = scratch.Sweep(
                        scratch.scratch_cleanup_settings(self.config),
                        repo_root=self.repo, state=state, apply=apply_flag, proc=fake_proc,
                    )
                    rep = sw.run()
                    self.assertEqual((rep["removed"], rep["archived"]), (0, 0), (apply_flag, rep))
                    self.assertEqual(rep["kept"], {"proc_unreadable": 1}, (apply_flag, rep))
                    self.assertTrue(
                        any("maps" in err and "process query failed" in err for err in rep["errors"]),
                        (apply_flag, rep),
                    )
                    self.assertTrue(run_dir.exists(), apply_flag)
            finally:
                if maps_file.exists():
                    os.chmod(maps_file, 0o600)
                sleeper.terminate()
                sleeper.wait(timeout=10)
                if run_dir.exists():
                    scratch.Sweep._remove(run_dir)
                if fake_proc.exists():
                    shutil.rmtree(fake_proc, ignore_errors=True)

        with self.subTest(scenario="worktree_maintenance_protects_mapped_so"):
            wt_base = self.repo.parent / "r11-p-wm-wt"
            wt_base.mkdir(parents=True, exist_ok=True)
            wt_repo = wt_base / "repo"
            wt_repo.mkdir(parents=True, exist_ok=True)
            git(wt_repo, "init", "-q", "-b", "dev")
            (wt_repo / "README.md").write_text("seed\n", encoding="utf-8")
            git(wt_repo, "add", "README.md")
            git(wt_repo, "commit", "-q", "-m", "init")
            wt = wt_base / "wt"
            git(wt_repo, "worktree", "add", "-q", "--detach", str(wt), "dev")
            so_src = _ctypes.__file__
            assert so_src is not None
            wt_so = wt / "libfixture.so"
            shutil.copy2(so_src, wt_so)
            old = time.time() - 4 * 86400
            os.utime(wt, (old, old))
            status_path = wt_repo / "ai-status.json"
            status_path.write_text('{"tasks":[]}\n', encoding="utf-8")
            wm_cfg = {
                "paths": {
                    "status_file": str(status_path),
                    "activity_log": str(wt_repo / "ai-activity-log.jsonl"),
                    "state_file": str(wt_repo / ".orchestrator/state.json"),
                },
                "branch_strategy": {"worker_worktrees": {"enabled": True, "root": ".artifacts/worktrees/auto"}},
            }
            wm_settings = {
                "worktree_retention_days": 3,
                "max_worktrees_removed_per_tick": 20,
                "archive_root": str(wt_base / "archive"),
            }
            child_code = (
                "import ctypes, sys\n"
                "so = sys.stdin.readline().strip()\n"
                "lib = ctypes.CDLL(so)\n"
                "sys.stdout.write('LOADED\\n')\n"
                "sys.stdout.flush()\n"
                "sys.stdin.read()\n"
            )
            child = subprocess.Popen(
                [sys.executable, "-c", child_code],
                stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
            )
            iso_proc = wt_base / "iso-proc"
            try:
                assert child.stdin is not None and child.stdout is not None
                child.stdin.write(f"{wt_so}\n")
                child.stdin.flush()
                self.assertEqual(child.stdout.readline().strip(), "LOADED")
                build_iso_proc(iso_proc, child.pid)
                res = worktree_maintenance.prune_stale_worker_worktrees(
                    wm_cfg, {"workers": {}}, wm_settings, proc=iso_proc
                )
                self.assertEqual((res["removed"], res["archived"]), (0, 0), res)
                self.assertTrue(wt_so.exists(), res)
            finally:
                if child.stdin is not None and not child.stdin.closed:
                    child.stdin.close()
                try:
                    child.wait(timeout=10)
                except subprocess.TimeoutExpired:
                    child.kill()
                    child.wait(timeout=10)
                if child.stdout is not None:
                    child.stdout.close()
                if child.stderr is not None:
                    child.stderr.close()

            build_iso_proc(iso_proc, None)
            res_after = worktree_maintenance.prune_stale_worker_worktrees(
                wm_cfg, {"workers": {}}, wm_settings, proc=iso_proc
            )
            self.assertEqual((res_after["removed"], res_after["archived"]), (1, 1), res_after)
            self.assertFalse(wt.exists(), res_after)

    def test_a_relative_git_config_global_cwd_and_dash_c_not_attested(self) -> None:
        repo_root = Path(__file__).resolve().parents[2]
        pytest_target = (
            str(repo_root / "tests" / "voice_evidence_test.py")
            + "::test_unreadable_candidate_never_falls_back_to_tool_tree"
        )
        pytest_of_name = f"pytest-of-{getpass.getuser()}"

        with self.subTest(scenario="relative_git_config_global_cwd_and_dash_c"):
            run_dir, state = self._ended_run("r11-a-rel-gitconfig")
            ext_tpl = self.repo.parent / "r11-ext-tpl"
            hooks_dir = ext_tpl / "hooks"
            hooks_dir.mkdir(parents=True, exist_ok=True)
            special_hook = hooks_dir / "special"
            special_hook.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
            special_hook.chmod(0o755)
            global_cfg = self.repo.parent / "r11-global.gitconfig"
            global_cfg.write_text(f"[init]\n\ttemplateDir = {ext_tpl}\n", encoding="utf-8")

            runner_code = (
                "import os, pathlib, pytest, subprocess, sys\n"
                "target, global_cfg = sys.argv[1:3]\n"
                "state = {'fired': False, 'copied': {}, 'rcs': {}}\n"
                "class _RelCfgHook:\n"
                "    @pytest.hookimpl(hookwrapper=True, trylast=True)\n"
                "    def pytest_runtest_call(self, item):\n"
                "        if not state['fired']:\n"
                "            state['fired'] = True\n"
                "            tp = item.funcargs['tmp_path']\n"
                "            r_cwd = tp / 'rel-cwd-repo'\n"
                "            r_dash_c = tp / 'rel-dash-c-repo'\n"
                "            for r in (r_cwd, r_dash_c):\n"
                "                r.mkdir(parents=True, exist_ok=True)\n"
                "            env1 = {**os.environ, 'GIT_CONFIG_GLOBAL': os.path.relpath(global_cfg, r_cwd)}\n"
                "            rc1 = subprocess.run(['git', 'init', '-q'], cwd=r_cwd, env=env1, check=False).returncode\n"
                "            env2 = {**os.environ, 'GIT_CONFIG_GLOBAL': os.path.relpath(global_cfg, r_dash_c)}\n"
                "            rc2 = subprocess.run(['git', '-C', str(r_dash_c), 'init', '-q'], env=env2, check=False).returncode\n"
                "            state['rcs'] = {'cwd': rc1, 'dash_c': rc2}\n"
                "            for name, r in (('cwd', r_cwd), ('dash_c', r_dash_c)):\n"
                "                state['copied'][name] = (r / '.git' / 'hooks' / 'special').exists()\n"
                "                (r / 'local.txt').write_text(f'sole {name}\\n', encoding='utf-8')\n"
                "        yield\n"
                "pytest_rc = pytest.main(['-q', '-s', '-p', 'no:cacheprovider', target], plugins=[_RelCfgHook()])\n"
                "assert pytest_rc == 0 and state['fired'], (pytest_rc, state)\n"
                "assert state['rcs'] == {'cwd': 0, 'dash_c': 0}, state\n"
                "assert all(state['copied'].values()), state\n"
                "print('R11A_REL_OK', repr(state))\n"
            )
            env = {**os.environ, "TMPDIR": str(run_dir), "TMP": str(run_dir), "TEMP": str(run_dir)}
            for k in ("PYTEST_DEBUG_TEMPROOT", "GIT_TEMPLATE_DIR", "GIT_CONFIG_GLOBAL"):
                env.pop(k, None)
            proc = subprocess.run(
                [sys.executable, "-c", runner_code, pytest_target, str(global_cfg)],
                env=env, cwd=str(repo_root), capture_output=True, text=True, timeout=120,
            )
            self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
            self.assertIn("7 passed", proc.stdout, proc.stdout + proc.stderr)
            self.assertIn("R11A_REL_OK", proc.stdout, proc.stdout + proc.stderr)

            basetemp = run_dir / pytest_of_name / "pytest-0"
            case_dir = basetemp / "test_unreadable_candidate_neve0"
            manifest = json.loads((basetemp / scratch.PYTEST_PROVENANCE_FILENAME).read_text(encoding="utf-8"))
            self.assertEqual(len(manifest["repos"]), 7, sorted(manifest["repos"]))
            for repo_name in ("rel-cwd-repo", "rel-dash-c-repo"):
                self.assertTrue((case_dir / repo_name / "local.txt").exists(), repo_name)
                self.assertTrue((case_dir / repo_name / ".git" / "hooks" / "special").exists(), repo_name)

            self.offset = 7 * 3600.0
            for apply_flag in (False, True):
                sw = scratch.Sweep(
                    scratch.scratch_cleanup_settings(self.config),
                    repo_root=self.repo, state=state, apply=apply_flag, proc=self.proc,
                )
                rep = sw.run()
                self.assertEqual((rep["removed"], rep["archived"]), (0, 0), (apply_flag, rep))
                self.assertEqual(rep["kept"], {"unsaved_git": 1}, (apply_flag, rep))
                for repo_name in ("rel-cwd-repo", "rel-dash-c-repo"):
                    self.assertTrue((case_dir / repo_name / "local.txt").exists(), (apply_flag, repo_name))
            scratch.Sweep._remove(run_dir)

        with self.subTest(scenario="relative_unsafe_config_does_not_precreate_target_dir"):
            run_dir, _state = self._ended_run("r11-a-rel-no-precreate")
            global_cfg = self.repo.parent / "r11-global-precreate.gitconfig"
            # Malformed relative config makes native `git init` exit nonzero;
            # conftest must not pre-create the missing target dir or `.git`.
            global_cfg.write_text("[init\n\ttemplateDir = /nonexistent-template\n", encoding="utf-8")
            runner_code = (
                "import os, pathlib, pytest, subprocess, sys\n"
                "target, global_cfg = sys.argv[1:3]\n"
                "state = {'fired': False, 'existed_during': None, 'rc': None}\n"
                "class _NoPrecreateHook:\n"
                "    @pytest.hookimpl(hookwrapper=True, trylast=True)\n"
                "    def pytest_runtest_call(self, item):\n"
                "        if not state['fired']:\n"
                "            state['fired'] = True\n"
                "            tp = item.funcargs['tmp_path']\n"
                "            missing_target = tp / 'should-not-precreate'\n"
                "            env = {**os.environ, 'GIT_CONFIG_GLOBAL': os.path.relpath(global_cfg, tp)}\n"
                "            rc = subprocess.run(['git', 'init', '-q', str(missing_target)], cwd=tp, env=env, check=False).returncode\n"
                "            state['rc'] = rc\n"
                "            state['exists_after'] = missing_target.exists()\n"
                "            state['git_exists_after'] = (missing_target / '.git').exists()\n"
                "        yield\n"
                "pytest_rc = pytest.main(['-q', '-s', '-p', 'no:cacheprovider', target], plugins=[_NoPrecreateHook()])\n"
                "assert pytest_rc == 0 and state['fired'], (pytest_rc, state)\n"
                "assert state['rc'] != 0 and not state['exists_after'] and not state['git_exists_after'], state\n"
                "print('R11A_NOPRE_OK', repr(state))\n"
            )
            env = {**os.environ, "TMPDIR": str(run_dir), "TMP": str(run_dir), "TEMP": str(run_dir)}
            for k in ("PYTEST_DEBUG_TEMPROOT", "GIT_TEMPLATE_DIR", "GIT_CONFIG_GLOBAL"):
                env.pop(k, None)
            proc = subprocess.run(
                [sys.executable, "-c", runner_code, pytest_target, str(global_cfg)],
                env=env, cwd=str(repo_root), capture_output=True, text=True, timeout=120,
            )
            self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
            self.assertIn("7 passed", proc.stdout, proc.stdout + proc.stderr)
            self.assertIn("R11A_NOPRE_OK", proc.stdout, proc.stdout + proc.stderr)
            basetemp = run_dir / pytest_of_name / "pytest-0"
            manifest = json.loads((basetemp / scratch.PYTEST_PROVENANCE_FILENAME).read_text(encoding="utf-8"))
            self.assertEqual(len(manifest["repos"]), 7, sorted(manifest["repos"]))
            scratch.Sweep._remove(run_dir)

    def test_d_open_task_symlink_and_relative_aliases_protect_pytest_scratch_entry(self) -> None:
        repo_root = Path(__file__).resolve().parents[2]
        pytest_target = (
            str(repo_root / "tests" / "voice_evidence_test.py")
            + "::test_unreadable_candidate_never_falls_back_to_tool_tree"
        )
        pytest_of_name = f"pytest-of-{getpass.getuser()}"

        def build_run_with_extra_repo(label: str, *, with_extra: bool) -> tuple[Path, Path | None]:
            run_dir, _state = self._ended_run(label)
            if with_extra:
                runner_code = (
                    "import json, pytest, subprocess, sys\n"
                    "target = sys.argv[1]\n"
                    "st = {'fired': False, 'res_dir': None}\n"
                    "class _ExtraRepoHook:\n"
                    "    @pytest.hookimpl(hookwrapper=True, trylast=True)\n"
                    "    def pytest_runtest_call(self, item):\n"
                    "        if not st['fired']:\n"
                    "            st['fired'] = True\n"
                    "            tp = item.funcargs['tmp_path']\n"
                    "            res = tp / 'results'\n"
                    "            subprocess.run(['git', 'init', '-q', str(res)], check=True)\n"
                    "            (res / 'only-copy.txt').write_text('unique evidence\\n', encoding='utf-8')\n"
                    "            st['res_dir'] = str(res)\n"
                    "        yield\n"
                    "rc = pytest.main(['-q', '-s', '-p', 'no:cacheprovider', target], plugins=[_ExtraRepoHook()])\n"
                    "assert rc == 0 and st['fired'] and st['res_dir'], (rc, st)\n"
                    "print('R12D_RES:' + json.dumps(st))\n"
                )
            else:
                runner_code = (
                    "import pytest, sys\n"
                    "rc = pytest.main(['-q', '-p', 'no:cacheprovider', sys.argv[1]])\n"
                    "assert rc == 0, rc\n"
                )
            env = {**os.environ, "TMPDIR": str(run_dir), "TMP": str(run_dir), "TEMP": str(run_dir)}
            for k in ("PYTEST_DEBUG_TEMPROOT", "GIT_TEMPLATE_DIR", "GIT_CONFIG_GLOBAL"):
                env.pop(k, None)
            proc = subprocess.run(
                [sys.executable, "-c", runner_code, pytest_target],
                env=env, cwd=str(repo_root), capture_output=True, text=True, timeout=120,
            )
            self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
            self.assertIn("7 passed", proc.stdout, proc.stdout + proc.stderr)
            if not with_extra:
                return run_dir, None
            line = [ln for ln in proc.stdout.splitlines() if ln.startswith("R12D_RES:")][-1]
            return run_dir, Path(json.loads(line.split("R12D_RES:", 1)[1])["res_dir"])

        run_dir, results_dir = build_run_with_extra_repo("r12-d-alias-target", with_extra=True)
        assert results_dir is not None
        basetemp = run_dir / pytest_of_name / "pytest-0"
        manifest = json.loads((basetemp / scratch.PYTEST_PROVENANCE_FILENAME).read_text(encoding="utf-8"))
        self.assertEqual(len(manifest["repos"]), 8, sorted(manifest["repos"]))

        evidence_link = self.repo / "evidence"
        if evidence_link.is_symlink() or evidence_link.exists():
            evidence_link.unlink()
        evidence_link.symlink_to(results_dir)
        self.assertTrue(os.path.samefile(evidence_link / "only-copy.txt", results_dir / "only-copy.txt"))

        rel_real = os.path.relpath(results_dir / "only-copy.txt", self.repo)
        status_path = self.repo / "ai-status.json"
        state_path = self.repo / ".orchestrator" / "state.json"
        state_path.parent.mkdir(parents=True, exist_ok=True)
        state_path.write_text('{"workers":{}}\n', encoding="utf-8")

        cases = (
            ("real_abs", str(results_dir / "only-copy.txt"), False),
            ("sym_abs", str(evidence_link / "only-copy.txt"), True),
            ("sym_rel", "evidence/only-copy.txt", True),
            ("real_rel", rel_real, True),
        )
        try:
            self.offset = 7 * 3600.0
            for label, artifact, run_apply in cases:
                with self.subTest(alias_case=label):
                    sibling_dir, _ = build_run_with_extra_repo(f"r12-d-sib-{label}", with_extra=False)
                    board = {
                        "tasks": [
                            {"id": f"TASK-D-{label}", "status": "in_progress", "artifacts": [artifact]},
                        ]
                    }
                    status_text = json.dumps(board)
                    status_path.write_text(status_text, encoding="utf-8")
                    flags = (False, True) if run_apply else (False,)
                    for apply_flag in flags:
                        sw = scratch.Sweep(
                            scratch.scratch_cleanup_settings(self.config),
                            repo_root=self.repo,
                            state={"workers": {}},
                            state_file=state_path,
                            status_file=status_path,
                            documents=(status_text,),
                            open_documents=scratch.open_task_texts(board),
                            apply=apply_flag,
                            proc=self.proc,
                        )
                        rep = sw.run()
                        # Unrelated sibling ended run must still be eligible/removed; target kept.
                        self.assertEqual(rep["kept"].get("open_task"), 1, (label, apply_flag, rep))
                        self.assertEqual(rep["removed"], 1, (label, apply_flag, rep))
                        self.assertEqual(rep["archived"], 0, (label, apply_flag, rep))
                        self.assertTrue((results_dir / "only-copy.txt").exists(), (label, apply_flag, rep))
                        if apply_flag:
                            self.assertFalse(sibling_dir.exists(), (label, rep))
                            sibling_dir, _ = build_run_with_extra_repo(f"r12-d-sib-{label}-b", with_extra=False)
                    if sibling_dir.exists():
                        scratch.Sweep._remove(sibling_dir)

            # Positive control: when the task is done and past protected_idle_hours, entry can be removed.
            with self.subTest(alias_case="done_task_control"):
                done_board = {
                    "tasks": [
                        {"id": "TASK-D-DONE", "status": "done", "artifacts": [str(evidence_link / "only-copy.txt")]},
                    ]
                }
                done_text = json.dumps(done_board)
                status_path.write_text(done_text, encoding="utf-8")
                self.offset = 80 * 3600.0
                sw_done = scratch.Sweep(
                    scratch.scratch_cleanup_settings(self.config),
                    repo_root=self.repo,
                    state={"workers": {}},
                    state_file=state_path,
                    status_file=status_path,
                    documents=(done_text,),
                    open_documents=scratch.open_task_texts(done_board),
                    apply=False,
                    proc=self.proc,
                )
                rep_done = sw_done.run()
                self.assertEqual((rep_done["removed"], rep_done["archived"]), (1, 0), rep_done)
        finally:
            if evidence_link.is_symlink():
                evidence_link.unlink()
            if run_dir.exists():
                scratch.Sweep._remove(run_dir)

    def test_a_relative_git_config_global_positional_target_existing_and_nonexistent_not_attested(self) -> None:
        repo_root = Path(__file__).resolve().parents[2]
        pytest_target = (
            str(repo_root / "tests" / "voice_evidence_test.py")
            + "::test_unreadable_candidate_never_falls_back_to_tool_tree"
        )
        pytest_of_name = f"pytest-of-{getpass.getuser()}"

        for scenario in ("nonexistent_targets", "existing_targets"):
            with self.subTest(scenario=scenario):
                run_dir, state = self._ended_run(f"r12-a-pos-{scenario}")
                ext_tpl = self.repo.parent / f"r12-ext-tpl-{scenario}"
                hooks_dir = ext_tpl / "hooks"
                hooks_dir.mkdir(parents=True, exist_ok=True)
                special_hook = hooks_dir / "special"
                special_hook.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
                special_hook.chmod(0o755)
                global_cfg = self.repo.parent / f"r12-global-{scenario}.gitconfig"
                global_cfg.write_text(f"[init]\n\ttemplateDir = {ext_tpl}\n", encoding="utf-8")

                precreate = scenario == "existing_targets"
                runner_code = (
                    "import json, os, pytest, subprocess, sys\n"
                    "target, global_cfg, precreate_s = sys.argv[1:4]\n"
                    "precreate = precreate_s == '1'\n"
                    "st = {'fired': False, 'copied': {}, 'rcs': {}}\n"
                    "class _PosRelCfgHook:\n"
                    "    @pytest.hookimpl(hookwrapper=True, trylast=True)\n"
                    "    def pytest_runtest_call(self, item):\n"
                    "        if not st['fired']:\n"
                    "            st['fired'] = True\n"
                    "            tp = item.funcargs['tmp_path']\n"
                    "            for nm, cmd in (\n"
                    "                ('r', ['git', 'init', '-q', 'r']),\n"
                    "                ('s', ['git', '-C', str(tp), 'init', '-q', 's']),\n"
                    "            ):\n"
                    "                d = tp / nm\n"
                    "                if precreate:\n"
                    "                    d.mkdir(parents=True, exist_ok=True)\n"
                    "                env = {**os.environ, 'GIT_CONFIG_GLOBAL': os.path.relpath(global_cfg, d)}\n"
                    "                rc = subprocess.run(cmd, cwd=tp, env=env, check=False).returncode\n"
                    "                st['rcs'][nm] = rc\n"
                    "                st['copied'][nm] = (d / '.git' / 'hooks' / 'special').exists()\n"
                    "                (d / 'local.txt').write_text(f'sole {nm}\\n', encoding='utf-8')\n"
                    "        yield\n"
                    "pytest_rc = pytest.main(['-q', '-s', '-p', 'no:cacheprovider', target], plugins=[_PosRelCfgHook()])\n"
                    "assert pytest_rc == 0 and st['fired'], (pytest_rc, st)\n"
                    "print('R12A_POS:' + json.dumps(st))\n"
                )
                env = {**os.environ, "TMPDIR": str(run_dir), "TMP": str(run_dir), "TEMP": str(run_dir)}
                for k in ("PYTEST_DEBUG_TEMPROOT", "GIT_TEMPLATE_DIR", "GIT_CONFIG_GLOBAL"):
                    env.pop(k, None)
                proc = subprocess.run(
                    [sys.executable, "-c", runner_code, pytest_target, str(global_cfg), "1" if precreate else "0"],
                    env=env, cwd=str(repo_root), capture_output=True, text=True, timeout=120,
                )
                self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
                self.assertIn("7 passed", proc.stdout, proc.stdout + proc.stderr)
                line = [ln for ln in proc.stdout.splitlines() if ln.startswith("R12A_POS:")][-1]
                st = json.loads(line.split("R12A_POS:", 1)[1])
                self.assertEqual(st["rcs"], {"r": 0, "s": 0}, st)
                # Verify native `git init` behavior is preserved:
                # - existing target dir chdirs into target before reading config -> copies hook
                # - nonexistent target dir reads config relative to tp (parent) -> does not copy hook
                expected_copied = {"r": precreate, "s": precreate}
                self.assertEqual(st["copied"], expected_copied, st)

                basetemp = run_dir / pytest_of_name / "pytest-0"
                case_dir = basetemp / "test_unreadable_candidate_neve0"
                manifest = json.loads((basetemp / scratch.PYTEST_PROVENANCE_FILENAME).read_text(encoding="utf-8"))
                self.assertEqual(len(manifest["repos"]), 7, sorted(manifest["repos"]))
                for repo_name in ("r", "s"):
                    self.assertTrue((case_dir / repo_name / "local.txt").exists(), repo_name)

                self.offset = 7 * 3600.0
                for apply_flag in (False, True):
                    sw = scratch.Sweep(
                        scratch.scratch_cleanup_settings(self.config),
                        repo_root=self.repo, state=state, apply=apply_flag, proc=self.proc,
                    )
                    rep = sw.run()
                    self.assertEqual((rep["removed"], rep["archived"]), (0, 0), (scenario, apply_flag, rep))
                    self.assertEqual(rep["kept"], {"unsaved_git": 1}, (scenario, apply_flag, rep))
                    for repo_name in ("r", "s"):
                        self.assertTrue((case_dir / repo_name / "local.txt").exists(), (scenario, apply_flag, repo_name))
                scratch.Sweep._remove(run_dir)

        with self.subTest(scenario="nonexistent_positional_malformed_relative_cfg_not_precreated"):
            run_dir, _state = self._ended_run("r12-a-pos-nopre")
            global_cfg = self.repo.parent / "r12-global-malformed.gitconfig"
            global_cfg.write_text("[init\n\ttemplateDir = /nonexistent-template\n", encoding="utf-8")
            runner_code = (
                "import json, os, pytest, subprocess, sys\n"
                "target, global_cfg = sys.argv[1:3]\n"
                "st = {'fired': False}\n"
                "class _NoPreHook:\n"
                "    @pytest.hookimpl(hookwrapper=True, trylast=True)\n"
                "    def pytest_runtest_call(self, item):\n"
                "        if not st['fired']:\n"
                "            st['fired'] = True\n"
                "            tp = item.funcargs['tmp_path']\n"
                "            missing = tp / 'never-precreate'\n"
                "            env = {**os.environ, 'GIT_CONFIG_GLOBAL': os.path.relpath(global_cfg, tp)}\n"
                "            rc = subprocess.run(['git', 'init', '-q', 'never-precreate'], cwd=tp, env=env, check=False).returncode\n"
                "            st['rc'] = rc\n"
                "            st['exists'] = missing.exists()\n"
                "            st['git_exists'] = (missing / '.git').exists()\n"
                "        yield\n"
                "pytest_rc = pytest.main(['-q', '-s', '-p', 'no:cacheprovider', target], plugins=[_NoPreHook()])\n"
                "assert pytest_rc == 0 and st['fired'], (pytest_rc, st)\n"
                "print('R12A_NOPRE:' + json.dumps(st))\n"
            )
            env = {**os.environ, "TMPDIR": str(run_dir), "TMP": str(run_dir), "TEMP": str(run_dir)}
            for k in ("PYTEST_DEBUG_TEMPROOT", "GIT_TEMPLATE_DIR", "GIT_CONFIG_GLOBAL"):
                env.pop(k, None)
            proc = subprocess.run(
                [sys.executable, "-c", runner_code, pytest_target, str(global_cfg)],
                env=env, cwd=str(repo_root), capture_output=True, text=True, timeout=120,
            )
            self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
            self.assertIn("7 passed", proc.stdout, proc.stdout + proc.stderr)
            line = [ln for ln in proc.stdout.splitlines() if ln.startswith("R12A_NOPRE:")][-1]
            st = json.loads(line.split("R12A_NOPRE:", 1)[1])
            self.assertNotEqual(st["rc"], 0, st)
            self.assertFalse(st["exists"], st)
            self.assertFalse(st["git_exists"], st)
            basetemp = run_dir / pytest_of_name / "pytest-0"
            manifest = json.loads((basetemp / scratch.PYTEST_PROVENANCE_FILENAME).read_text(encoding="utf-8"))
            self.assertEqual(len(manifest["repos"]), 7, sorted(manifest["repos"]))
            scratch.Sweep._remove(run_dir)


if __name__ == "__main__":
    unittest.main()
