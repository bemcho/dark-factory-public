import os
import sys
from pathlib import Path
import py_compile
import stat
import subprocess
from tempfile import TemporaryDirectory
import unittest

from df_retire_extras import inspect_extras, preserve_extras


class RetireExtrasTest(unittest.TestCase):
    def setUp(self):
        temporary = TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name) / "worktree"
        self.root.mkdir()
        self.backups = self.root.with_name("backups")
        self.backups.mkdir(mode=0o700)
        self.git("init", "-q")
        self.file(".gitignore", b"__pycache__/\n.codex/\n.claude/\ntarget/\n")
        self.file("tool.py", b"print('generated fixture')\n")
        self.git("add", ".gitignore", "tool.py")

    def git(self, *args):
        return subprocess.check_output(("git", *args), cwd=self.root, stdin=subprocess.DEVNULL)

    def file(self, relative, contents):
        path = self.root / relative
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(contents)
        return path

    def cache(self):
        return Path(py_compile.compile(str(self.root / "tool.py"), doraise=True))

    def test_detects_generated_bytecode_copies_settings_and_preserves_originals(self):
        cache = self.cache()
        source_b = self.file(".codex/config.toml", b"key = 'private fixture'\n")
        source_a = self.file(".claude/settings.local.json", b'{"value": "fixture"}\n')
        plan = inspect_extras(self.root)
        relative_cache = cache.relative_to(self.root).as_posix()
        self.assertEqual(plan.paths, (".claude/settings.local.json", ".codex/config.toml", relative_cache))
        self.assertEqual(plan.config_paths, (".claude/settings.local.json", ".codex/config.toml"))
        self.assertIn("1 Python bytecode", plan.summary)
        destination = self.backups / "attempt"
        preserve_extras(self.root, plan, destination)
        self.assertEqual(inspect_extras(self.root), plan)
        for source in (source_a, source_b):
            copy = destination / source.relative_to(self.root)
            self.assertEqual(copy.read_bytes(), source.read_bytes())
            self.assertEqual(stat.S_IMODE(copy.stat().st_mode), 0o600)
            self.assertEqual(stat.S_IMODE(copy.parent.stat().st_mode), 0o700)
        self.assertEqual(stat.S_IMODE(destination.stat().st_mode), 0o700)
        self.assertFalse((destination / relative_cache).exists())
        with self.assertRaises(ValueError):
            preserve_extras(self.root, plan, destination)

    def test_recognizes_loader_cache_for_a_tracked_extensionless_script(self):
        cache = self.cache().with_name(f"script{sys.implementation.cache_tag}.pyc")
        script = self.file("script", b"print('loader fixture')\n")
        self.git("add", "script")
        py_compile.compile(str(script), cfile=str(cache), doraise=True)
        self.assertIn(cache.relative_to(self.root).as_posix(), inspect_extras(self.root).paths)

    def test_protects_orphaned_or_unrecognized_bytecode(self):
        cache = self.cache()
        self.git("rm", "--cached", "--force", "tool.py")
        with self.assertRaisesRegex(ValueError, "no tracked source"):
            inspect_extras(self.root)
        self.git("add", "tool.py")
        cache.write_bytes(b"not bytecode")
        with self.assertRaisesRegex(ValueError, "unrecognized Python bytecode"):
            inspect_extras(self.root)

    def test_protects_unknown_ignored_files_and_cargo_targets(self):
        self.cache()
        for relative in (".codex/notes.txt", "target/debug/tool"):
            with self.subTest(relative=relative):
                file = self.file(relative, b"user data")
                with self.assertRaisesRegex(ValueError, "unsupported ignored path"):
                    inspect_extras(self.root)
                file.unlink()

    def test_rejects_symlinks_hardlinks_and_special_files(self):
        external = self.backups / "external"
        external.write_text("fixture")
        source = self.root / ".codex/config.toml"
        source.parent.mkdir()
        for create in (lambda: source.symlink_to(external), lambda: os.link(external, source)):
            create()
            with self.assertRaises(ValueError):
                inspect_extras(self.root)
            self.assertEqual(external.read_text(), "fixture")
            source.unlink()
        os.mkfifo(source)
        with self.assertRaisesRegex(ValueError, "unsafe ignored file"):
            inspect_extras(self.root, ignored=(".codex/config.toml",))
        source.unlink()
        source.parent.rmdir()
        source.parent.symlink_to(self.backups)
        with self.assertRaises(ValueError):
            inspect_extras(self.root, ignored=(".codex/config.toml",))

    def test_protects_changed_settings_and_requires_private_external_backup(self):
        source = self.file(".codex/config.toml", b"old")
        plan = inspect_extras(self.root)
        with self.assertRaisesRegex(ValueError, "outside the worktree"):
            preserve_extras(self.root, plan, self.root / "backup")
        public = self.backups / "public"
        public.mkdir()
        public.chmod(0o755)
        with self.assertRaisesRegex(ValueError, "owned and private"):
            preserve_extras(self.root, plan, public / "backup")
        source.write_bytes(b"new")
        with self.assertRaisesRegex(ValueError, "local configuration changed"):
            preserve_extras(self.root, plan, self.backups / "attempt")
        self.assertEqual(source.read_bytes(), b"new")
        self.assertFalse((self.backups / "attempt").exists())

    def test_cache_only_does_not_create_backup(self):
        cache = self.cache()
        plan = inspect_extras(self.root)
        destination = self.backups / "attempt"
        preserve_extras(self.root, plan, destination)
        self.assertTrue(cache.exists())
        self.assertFalse(destination.exists())
