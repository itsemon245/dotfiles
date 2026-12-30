from __future__ import annotations

import io
import os
import subprocess
import sys
import tempfile
import unittest
from contextlib import redirect_stdout
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from dotfiles_tools import sysclean_worktrees as worktrees, worktree_cli as wt
from dotfiles_tools.cli import ToolError


class WtTest(unittest.TestCase):
    def git(self, path: Path, *args: str) -> str:
        env = {
            **os.environ,
            "GIT_AUTHOR_NAME": "t",
            "GIT_AUTHOR_EMAIL": "t@example.test",
            "GIT_COMMITTER_NAME": "t",
            "GIT_COMMITTER_EMAIL": "t@example.test",
        }
        return subprocess.run(["git", "-C", str(path), *args], check=True, capture_output=True, text=True, env=env).stdout

    def setUp(self) -> None:
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.base = Path(os.path.realpath(temp.name))
        self.repo = self.base / "Work" / "demo"
        self.repo.mkdir(parents=True)
        self.git(self.repo, "init", "-q", "-b", "main")
        (self.repo / ".gitignore").write_text(".env\n.env.local\n")
        (self.repo / ".env.example").write_text("APP_KEY=\n")
        (self.repo / ".env").write_text("APP_KEY=secret\n")
        (self.repo / "README.md").write_text("demo\n")
        self.git(self.repo, "add", ".gitignore", ".env.example", "README.md")
        self.git(self.repo, "commit", "-qm", "init")

        env = patch.dict(os.environ, {"WT_ROOT": str(self.base / "Work" / ".worktrees")})
        env.start()
        self.addCleanup(env.stop)

    def test_new_creates_canonical_worktree_and_symlinks_env(self) -> None:
        prev = os.getcwd()
        os.chdir(self.repo)
        self.addCleanup(os.chdir, prev)
        out = io.StringIO()
        with redirect_stdout(out):
            self.assertEqual(wt.main(["new", "feat/login"]), 0)
        created = Path(out.getvalue().strip())
        self.assertEqual(created, self.base / "Work/.worktrees/demo/feat-login")
        self.assertTrue((created / ".env").is_symlink())
        self.assertEqual((created / ".env").resolve(), (self.repo / ".env").resolve())
        self.assertEqual(wt.env_mode(created), "symlink")

        # Updating main .env immediately reflects in the worktree (zero drift)
        (self.repo / ".env").write_text("APP_KEY=rotated\n")
        self.assertEqual((created / ".env").read_text(), "APP_KEY=rotated\n")

    def test_isolate_env_turns_symlink_into_local_copy(self) -> None:
        prev = os.getcwd()
        os.chdir(self.repo)
        self.addCleanup(os.chdir, prev)
        out = io.StringIO()
        with redirect_stdout(out):
            wt.main(["new", "api-test"])
        created = Path(out.getvalue().strip())

        os.chdir(created)
        with patch("builtins.print"):
            self.assertEqual(wt.main(["isolate-env"]), 0)
        self.assertFalse((created / ".env").is_symlink())
        self.assertEqual(wt.env_mode(created), "isolated")
        (created / ".env").write_text("APP_KEY=local-override\n")
        self.assertEqual((self.repo / ".env").read_text(), "APP_KEY=secret\n")

    def test_isolate_env_refuses_main_repo(self) -> None:
        prev = os.getcwd()
        os.chdir(self.repo)
        self.addCleanup(os.chdir, prev)
        with self.assertRaisesRegex(ToolError, "main repository"):
            wt.main(["isolate-env"])

    def test_suggested_clean_recognizes_merged_with_disposable_noise(self) -> None:
        safe = worktrees.Worktree(Path("/w/1"), status="safe", merged=True)
        merged_noise = worktrees.Worktree(
            Path("/w/2"),
            status="uncommitted",
            pr="MERGED",
            merged=True,
            uncommitted=["plans/review-123.md", "base-junit.xml", ".agents/launch.json"],
        )
        merged_real_dirty = worktrees.Worktree(
            Path("/w/3"),
            status="uncommitted",
            pr="MERGED",
            merged=True,
            uncommitted=["app/Models/User.php"],
        )
        busy = worktrees.Worktree(Path("/w/4"), status="in-use", in_use=True, pr="MERGED")
        self.assertTrue(wt.is_suggested_clean(safe))
        self.assertTrue(wt.is_suggested_clean(merged_noise))
        self.assertFalse(wt.is_suggested_clean(merged_real_dirty))
        self.assertFalse(wt.is_suggested_clean(busy))

    def test_list_json_and_responsive_widths(self) -> None:
        import json

        prev = os.getcwd()
        os.chdir(self.repo)
        self.addCleanup(os.chdir, prev)
        with redirect_stdout(io.StringIO()):
            wt.main(["new", "feat/responsive-test"])
        out = io.StringIO()
        with redirect_stdout(out):
            self.assertEqual(wt.main(["list", "--json"]), 0)
        rows = json.loads(out.getvalue())
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["branch"], "feat/responsive-test")
        self.assertEqual(rows[0]["env_mode"], "symlink")

        by_repo = {
            "demo": [
                {
                    "short": "claude/demo/feat-responsive-test",
                    "branch": "feat/responsive-test",
                    "age_int": 2,
                    "age": "2d",
                    "dirty": 0,
                    "unpushed": 1,
                    "env": "symlink",
                }
            ]
        }
        for width in (60, 95, 140):
            rendered = wt.render_list(by_repo, width=width, use_color=False, main_repo=None)
            self.assertTrue(rendered)
            for line in rendered:
                self.assertLessEqual(len(line), width + 2)


if __name__ == "__main__":
    unittest.main()
