"""
Integration tests for PromptManagerService wired through the real DI container.
"""

import shutil
import tempfile
import unittest
from pathlib import Path

import yaml

import agentmap.services.prompt_manager_service as pms_mod
from agentmap.di import initialize_di
from agentmap.exceptions import (
    PromptFormatError,
    PromptNotFoundError,
    PromptVersionError,
)
from agentmap.services.prompt_manager_service import PromptManagerService


class TestPromptManagerDIIntegration(unittest.TestCase):
    """End-to-end tests using the real DI container and real template files."""

    def setUp(self):
        previous_manager = pms_mod._prompt_manager
        self.addCleanup(setattr, pms_mod, "_prompt_manager", previous_manager)
        self.temp_dir = Path(tempfile.mkdtemp())
        self.prompts_dir = self.temp_dir / "prompts"
        self.prompts_dir.mkdir(parents=True)
        self.registry_path = self.prompts_dir / "registry.yaml"
        self.registry_path.write_text(
            yaml.dump({"welcome": "Welcome {user}"}), encoding="utf-8"
        )
        self.config_path = self.temp_dir / "agentmap_config.yaml"
        self.config_path.write_text(
            yaml.dump(
                {
                    "prompts": {
                        "directory": str(self.prompts_dir),
                        "registry_file": str(self.registry_path),
                        "enable_cache": True,
                    },
                    "logging": {"level": "WARNING"},
                }
            ),
            encoding="utf-8",
        )
        from agentmap.runtime.runtime_manager import RuntimeManager

        prev_init = RuntimeManager._is_initialized
        prev_container = RuntimeManager._container
        prev_cfg = RuntimeManager._runtime_config_file
        self.addCleanup(setattr, RuntimeManager, "_is_initialized", prev_init)
        self.addCleanup(setattr, RuntimeManager, "_container", prev_container)
        self.addCleanup(setattr, RuntimeManager, "_runtime_config_file", prev_cfg)
        self.container = initialize_di(str(self.config_path))
        self.service: PromptManagerService = self.container.prompt_manager_service()

    def tearDown(self):
        shutil.rmtree(self.temp_dir, ignore_errors=True)

    def test_di_wired_service_resolves_versioned_j2_with_includes(self):
        partials = self.prompts_dir / "partials"
        partials.mkdir()
        (partials / "tone.j2").write_text("Tone: direct.", encoding="utf-8")
        (self.prompts_dir / "reader.v1.md.j2").write_text(
            "Old {{ topic }}", encoding="utf-8"
        )
        (self.prompts_dir / "reader.v2.md.j2").write_text(
            "New {{ topic }}\n{% include 'partials/tone.j2' %}", encoding="utf-8"
        )

        info = self.service.get_prompt("file:reader.md.j2", {"topic": "graphs"})
        self.assertEqual(info.version, 2)
        self.assertEqual(info.content, "New graphs\nTone: direct.")
        self.assertEqual(info.dependencies, ("partials/tone.j2",))
        self.assertEqual(len(info.digest), 64)

        with self.assertRaises(PromptFormatError):
            self.service.get_prompt("file:reader.md.j2", {})

        with self.assertRaises(PromptNotFoundError):
            self.service.get_prompt("prompt:missing_key")

    def test_di_wired_service_rejects_coexisting_unversioned_and_versioned(self):
        (self.prompts_dir / "dup.md.j2").write_text("base", encoding="utf-8")
        (self.prompts_dir / "dup.v1.md.j2").write_text("v1", encoding="utf-8")
        with self.assertRaises(PromptVersionError):
            self.service.resolve_prompt_info("file:dup.md.j2")


if __name__ == "__main__":
    unittest.main()
