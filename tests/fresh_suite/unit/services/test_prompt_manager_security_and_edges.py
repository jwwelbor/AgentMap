"""Unit tests for CC-007 round 3: symlink confinement, snapshot keys, and edge cases."""

import errno
import os
import shutil
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import yaml

import agentmap.services.prompt_manager_service as pms_mod
from agentmap.exceptions import PromptFormatError, PromptNotFoundError
from agentmap.exceptions.base_exceptions import PathTraversalError
from agentmap.services.prompt_manager_service import PromptManagerService
from agentmap.services.prompt_resource_loader import find_resource_with_version
from tests.utils.mock_service_factory import MockServiceFactory


class TestPromptManagerSecurityAndEdges(unittest.TestCase):
    """Regression coverage for B6, B7, NB2, NB4, NB12, and NB14."""

    def setUp(self):
        self.addCleanup(setattr, pms_mod, "_prompt_manager", pms_mod._prompt_manager)
        self.temp_dir = Path(tempfile.mkdtemp())
        self.prompts_dir = self.temp_dir / "prompts"
        self.prompts_dir.mkdir(parents=True)
        self.registry_path = self.prompts_dir / "registry.yaml"
        self.registry_path.write_text(yaml.dump({"greeting": "hi"}), encoding="utf-8")

        self.mock_logging_service = MockServiceFactory.create_mock_logging_service()
        self.mock_app_config_service = (
            MockServiceFactory.create_mock_app_config_service()
        )
        self.mock_app_config_service.get_prompts_config.return_value = {
            "directory": str(self.prompts_dir),
            "registry_file": str(self.registry_path),
            "enable_cache": False,
        }
        self.service = PromptManagerService(
            app_config_service=self.mock_app_config_service,
            logging_service=self.mock_logging_service,
        )

    def tearDown(self):
        shutil.rmtree(self.temp_dir, ignore_errors=True)

    def test_include_and_extends_block_file_and_dir_symlink_escapes(self):
        secret = self.temp_dir / "secret.txt"
        secret.write_text("SECRET", encoding="utf-8")

        (self.prompts_dir / "escape_link.txt").symlink_to(secret)
        (self.prompts_dir / "escape_dir").symlink_to(self.temp_dir)
        (self.prompts_dir / "dangling_link.j2").symlink_to(
            self.temp_dir / "does_not_exist.j2"
        )

        cases = [
            ("inc_sym.md.j2", "{% include 'escape_link.txt' %}"),
            ("ext_sym.md.j2", "{% extends 'escape_link.txt' %}"),
            ("inc_dir_sym.md.j2", "{% include 'escape_dir/secret.txt' %}"),
            ("ext_dir_sym.md.j2", "{% extends 'escape_dir/secret.txt' %}"),
            ("inc_dangling.md.j2", "{% include 'dangling_link.j2' %}"),
        ]
        for filename, body in cases:
            with self.subTest(filename=filename):
                (self.prompts_dir / filename).write_text(body, encoding="utf-8")
                with self.assertRaises(PathTraversalError):
                    self.service.format_prompt(f"file:{filename}", {})

    def test_in_tree_symlink_partial_allowed_and_deduplicated(self):
        real_part = self.prompts_dir / "real_part.j2"
        real_part.write_text("REAL", encoding="utf-8")
        (self.prompts_dir / "in_tree_link.j2").symlink_to(real_part)
        (self.prompts_dir / "root.md.j2").write_text(
            "{% include 'in_tree_link.j2' %}-{% include 'real_part.j2' %}",
            encoding="utf-8",
        )
        info = self.service.get_prompt("file:root.md.j2", {})
        self.assertEqual(info.content, "REAL-REAL")
        self.assertEqual(info.dependencies, ("real_part.j2",))

    def test_find_resource_returns_resolved_path_for_in_tree_symlink(self):
        real_file = self.prompts_dir / "real.txt"
        real_file.write_text("ok", encoding="utf-8")
        (self.prompts_dir / "alias.txt").symlink_to(real_file)

        found, ver = find_resource_with_version(
            self.prompts_dir, "alias.txt", None, lambda _: None
        )
        self.assertEqual(found, real_file.resolve())
        self.assertIsNone(ver)

    def test_post_resolve_symlink_swap_raises_path_traversal_error(self):
        if getattr(os, "O_NOFOLLOW", None) is None:
            self.skipTest("O_NOFOLLOW unavailable on this platform")
        (self.prompts_dir / "part.j2").write_text("PART", encoding="utf-8")
        (self.prompts_dir / "root.md.j2").write_text(
            "{% include 'part.j2' %}", encoding="utf-8"
        )
        (self.prompts_dir / "cat.yaml").write_text("k: val\n", encoding="utf-8")
        with patch(
            "agentmap.services.prompt_confinement.os.open",
            side_effect=OSError(errno.ELOOP, "Too many levels of symbolic links"),
        ):
            for call in (
                lambda: self.service.format_prompt("file:root.md.j2", {}),
                lambda: self.service.resolve_prompt("file:part.j2"),
                lambda: self.service.resolve_prompt("yaml:cat.yaml#k"),
            ):
                with self.subTest(call=call):
                    with self.assertRaises(PathTraversalError):
                        call()

    def test_embedded_relative_file_and_yaml_fallback_outside_prompts_dir(self):
        embedded_dir = self.temp_dir / "embedded_pkg"
        embedded_dir.mkdir()
        emb_txt = embedded_dir / "sys_prompt.txt"
        emb_yaml = embedded_dir / "sys_prompts.yaml"
        emb_txt.write_text("embedded text", encoding="utf-8")
        emb_yaml.write_text("grp:\n  msg: embedded yaml\n", encoding="utf-8")

        def fake_embedded(name: str):
            candidate = embedded_dir / name
            return candidate if candidate.exists() else None

        with patch.object(self.service, "_try_get_resource", side_effect=fake_embedded):
            self.assertEqual(
                self.service.resolve_prompt("file:sys_prompt.txt"), "embedded text"
            )
            self.assertEqual(
                self.service.resolve_prompt("yaml:sys_prompts.yaml#grp.msg"),
                "embedded yaml",
            )

    @unittest.skipIf(os.name == "nt", "Backslash is a path separator on Windows")
    def test_posix_backslash_and_slash_partials_do_not_collide(self):
        sub_dir = self.prompts_dir / "p"
        sub_dir.mkdir()
        real_slash = sub_dir / "q"
        real_slash.write_text("REAL_P_SLASH_Q", encoding="utf-8")
        backslash_file = self.prompts_dir / "p\\q"
        backslash_file.write_text("EVIL_BACKSLASH_Q", encoding="utf-8")

        for name, body in (
            (
                "order1.md.j2",
                '{% if false %}{% include "p\\\\q" %}{% endif %}{% include "p/q" %}',
            ),
            (
                "order2.md.j2",
                '{% include "p/q" %}{% if false %}{% include "p\\\\q" %}{% endif %}',
            ),
        ):
            with self.subTest(template=name):
                real_slash.write_text("REAL_P_SLASH_Q", encoding="utf-8")
                (self.prompts_dir / name).write_text(body, encoding="utf-8")
                info1 = self.service.get_prompt(f"file:{name}", {})
                self.assertEqual(info1.content, "REAL_P_SLASH_Q")
                self.assertEqual(set(info1.dependencies), {"p/q", "p\\q"})

                real_slash.write_text("MODIFIED_REAL_P_SLASH_Q", encoding="utf-8")
                info2 = self.service.get_prompt(f"file:{name}", {})
                self.assertEqual(info2.content, "MODIFIED_REAL_P_SLASH_Q")
                self.assertNotEqual(info1.digest, info2.digest)

        (self.prompts_dir / "use_bs.md.j2").write_text(
            '{% include "p\\\\q" %}', encoding="utf-8"
        )
        self.assertEqual(
            self.service.format_prompt("file:use_bs.md.j2", {}), "EVIL_BACKSLASH_Q"
        )

    def test_dot_slash_and_plain_partial_are_deduplicated(self):
        (self.prompts_dir / "part.j2").write_text("P", encoding="utf-8")
        (self.prompts_dir / "dup_inc.md.j2").write_text(
            "{% include './part.j2' %}{% include 'part.j2' %}", encoding="utf-8"
        )
        info = self.service.get_prompt("file:dup_inc.md.j2", {})
        self.assertEqual(info.content, "PP")
        self.assertEqual(info.dependencies, ("part.j2",))

    def test_self_reference_excluded_from_dependencies(self):
        (self.prompts_dir / "self.j2").write_text(
            "{% if false %}{% include 'self.j2' %}{% endif %}SELF", encoding="utf-8"
        )
        info = self.service.get_prompt("file:self.j2", {})
        self.assertEqual(info.content, "SELF")
        self.assertEqual(info.dependencies, ())

    def test_root_sentinel_name_cannot_be_included(self):
        (self.prompts_dir / "sentinel.md.j2").write_text(
            "{% include '\x00__root__' %}", encoding="utf-8"
        )
        with self.assertRaises(PromptNotFoundError):
            self.service.format_prompt("file:sentinel.md.j2", {})

    def test_runtime_eval_errors_wrapped_as_prompt_format_error(self):
        cases = [
            ("div_zero.md.j2", "{{ 1 / 0 }}", ZeroDivisionError),
            ("type_err.md.j2", "{{ 'a' + 1 }}", TypeError),
        ]
        for filename, body, expected_cause in cases:
            with self.subTest(filename=filename):
                (self.prompts_dir / filename).write_text(body, encoding="utf-8")
                with self.assertRaises(PromptFormatError) as ctx:
                    self.service.format_prompt(f"file:{filename}", {})
                self.assertIsInstance(ctx.exception.__cause__, expected_cause)

    def test_inline_version_pin_rejected_consistently(self):
        calls = [
            lambda: self.service.resolve_prompt("hello", version=1),
            lambda: self.service.format_prompt("hello", {}, version=1),
            lambda: self.service.resolve_prompt_info("hello", version=1),
        ]
        for idx, fn in enumerate(calls):
            with self.subTest(entry=idx):
                with self.assertRaises(PromptFormatError):
                    fn()


if __name__ == "__main__":
    unittest.main()
