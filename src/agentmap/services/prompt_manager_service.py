"""Fail-loud prompt resolution, sandboxed Jinja2 rendering, versioning, and digests."""

import dataclasses
import logging
from functools import partial
from importlib.resources.abc import Traversable
from pathlib import Path
from typing import Any, Dict, Optional, Tuple, Union

from jinja2.sandbox import SandboxedEnvironment

from agentmap.exceptions.service_exceptions import PromptFormatError
from agentmap.models.prompt_models import PromptInfo
from agentmap.services.config.app_config_service import AppConfigService
from agentmap.services.logging_service import LoggingService
from agentmap.services.prompt_confinement import (
    create_jinja_env,
    load_template_partial,
)
from agentmap.services.prompt_resolution_helpers import (
    KNOWN_PREFIXES,
    build_prompt_snapshot,
    execute_formatted_prompt_fallback,
    format_legacy_template,
    is_prompt_reference,
    parse_prompt_ref,
    reject_version_pin,
    render_inline_jinja,
    render_with_snapshot,
    resolve_raw_prompt_source,
    resolve_template_format,
)
from agentmap.services.prompt_resource_loader import (
    ConfinementResult,
    build_prompt_service_info,
    check_prompt_cache,
    find_resource_with_confinement,
    load_registry_data,
    resolve_file_prompt_entry,
    resolve_registry_prompt_entry,
    resolve_yaml_prompt_entry,
    try_get_embedded_resource,
)
from agentmap.services.prompt_template_utils import (
    collect_template_dependencies,
    normalize_version,
)

_VersionArg = Optional[Union[int, str]]
_ResourceResult = Tuple[Optional[Union[Path, Traversable]], Optional[int]]


class PromptManagerService:
    """Service for prompt template loading, resolution, versioning, and formatting."""

    def __init__(
        self, app_config_service: AppConfigService, logging_service: LoggingService
    ):
        """Initialize service with dependency injection."""
        self.config = app_config_service
        self.logger = logging_service.get_class_logger(self)
        global _prompt_manager
        _prompt_manager = self

        cfg = self.config.get_prompts_config()
        self.prompts_config = cfg
        self.prompts_dir = Path(cfg.get("directory", "agentmap_data/prompts"))
        self.registry_path = Path(
            cfg.get("registry_file", "agentmap_data/prompts/registry.yaml")
        )
        self.enable_cache = cfg.get("enable_cache", True)
        self.template_location = "agentmap.templates.system"
        self._cache: Dict[Tuple[str, Optional[int]], str] = {}
        self._cache_targets: Dict[Tuple[str, Optional[int]], str] = {}
        self._jinja_env: Optional[SandboxedEnvironment] = None
        self._jinja_env_dir: Optional[Path] = None
        self._registry = self._load_registry()
        self.prompts_dir.mkdir(parents=True, exist_ok=True)
        self.logger.info("[PromptManagerService] Initialized")

    def _get_jinja_env(self) -> SandboxedEnvironment:
        if self._jinja_env is None or self._jinja_env_dir != self.prompts_dir:
            self._jinja_env = create_jinja_env(self.prompts_dir)
            self._jinja_env_dir = self.prompts_dir
        return self._jinja_env

    def _load_registry(self) -> Dict[str, Any]:
        return load_registry_data(self.registry_path, self._find_resource, self.logger)

    def _find_resource(self, resource_path: str) -> Optional[Union[Path, Traversable]]:
        return self._find_resource_with_version(resource_path, version=None)[0]

    def _find_resource_with_confinement(
        self, resource_path: str, version: _VersionArg = None
    ) -> ConfinementResult:
        return find_resource_with_confinement(
            self.prompts_dir, resource_path, version, self._try_get_resource
        )

    def _find_resource_with_version(
        self, resource_path: str, version: _VersionArg = None
    ) -> _ResourceResult:
        res, ver, _ = self._find_resource_with_confinement(resource_path, version)
        return res, ver

    def _try_get_resource(
        self, resource_path: str
    ) -> Optional[Union[Path, Traversable]]:
        return try_get_embedded_resource(
            self.template_location, resource_path, self.logger
        )

    def resolve_prompt(self, prompt_ref: str, *, version: _VersionArg = None) -> str:
        """Resolve a prompt reference to raw text; revalidates file/yaml target versions."""
        if not isinstance(prompt_ref, str):
            reject_version_pin(version, "inline prompt text")  # type: ignore[unreachable]
            return prompt_ref
        if not prompt_ref or not is_prompt_reference(prompt_ref):
            reject_version_pin(version, "inline prompt text")
            return prompt_ref
        parsed = parse_prompt_ref(prompt_ref)
        cache_key = (
            prompt_ref,
            normalize_version(version) if version is not None else None,
        )
        cached = check_prompt_cache(
            self.enable_cache,
            self._cache,
            self._cache_targets,
            parsed.kind,
            parsed.path,
            cache_key,
            version,
            self._find_resource_with_version,
        )
        if cached is not None:
            return cached
        result, target, _, _ = resolve_raw_prompt_source(
            parsed,
            version,
            self.prompts_dir,
            self._resolve_registry_prompt,
            self._resolve_file_prompt,
            self._resolve_yaml_prompt,
        )
        if self.enable_cache:
            self._cache[cache_key] = result
            if target is not None:
                self._cache_targets[cache_key] = target
        return result

    def _resolve_registry_prompt(self, prompt_name: str) -> str:
        return resolve_registry_prompt_entry(prompt_name, self._registry, self.logger)

    def _resolve_file_prompt(
        self, file_path: str, version: _VersionArg = None
    ) -> Tuple[str, Union[Path, Traversable], Optional[int]]:
        return resolve_file_prompt_entry(
            file_path, version, self._find_resource_with_confinement, self.logger
        )

    def _resolve_yaml_prompt(
        self, file_path: str, key_path: str, version: _VersionArg = None
    ) -> Tuple[str, Union[Path, Traversable], Optional[int]]:
        return resolve_yaml_prompt_entry(
            file_path,
            key_path,
            version,
            self._find_resource_with_confinement,
            self.logger,
        )

    def _resolve_prompt_snapshot(
        self,
        prompt_ref: str,
        *,
        version: _VersionArg = None,
        template_format: Optional[str] = None,
    ) -> Tuple[PromptInfo, Dict[str, str]]:
        if not prompt_ref or not isinstance(prompt_ref, str):
            raise PromptFormatError("Prompt reference must be a non-empty string")
        parsed = parse_prompt_ref(prompt_ref)
        eff_format = resolve_template_format(parsed, template_format)
        content, src, ver, root_key = resolve_raw_prompt_source(
            parsed,
            version,
            self.prompts_dir,
            self._resolve_registry_prompt,
            self._resolve_file_prompt,
            self._resolve_yaml_prompt,
        )
        return build_prompt_snapshot(
            prompt_ref=prompt_ref,
            parsed=parsed,
            eff_format=eff_format,
            content=content,
            src=src,
            ver=ver,
            root_key=root_key,
            prompts_dir=self.prompts_dir,
            get_jinja_env=self._get_jinja_env,
            collect_deps=partial(
                collect_template_dependencies, load_partial=load_template_partial
            ),
        )

    def resolve_prompt_info(
        self,
        prompt_ref: str,
        *,
        version: _VersionArg = None,
        template_format: Optional[str] = None,
    ) -> PromptInfo:
        """Resolve prompt content, version metadata, dependencies, and SHA-256 digest."""
        return self._resolve_prompt_snapshot(
            prompt_ref, version=version, template_format=template_format
        )[0]

    def get_prompt(
        self,
        prompt_ref: str,
        values: Optional[Dict[str, Any]] = None,
        *,
        version: _VersionArg = None,
        template_format: Optional[str] = None,
    ) -> PromptInfo:
        """Resolve prompt with version/digest metadata and optionally render values."""
        info, loader_sources = self._resolve_prompt_snapshot(
            prompt_ref, version=version, template_format=template_format
        )
        if values is None:
            return info
        return dataclasses.replace(
            info,
            content=render_with_snapshot(info, loader_sources, values, self.logger),
        )

    def format_prompt(
        self,
        prompt_ref_or_text: str,
        values: Dict[str, Any],
        *,
        version: _VersionArg = None,
        template_format: Optional[str] = None,
    ) -> str:
        """Resolve and format a prompt using sandboxed Jinja2 or legacy {var}."""
        if not isinstance(prompt_ref_or_text, str):
            raise PromptFormatError("Prompt reference or text must be a string")
        parsed = parse_prompt_ref(prompt_ref_or_text)
        eff_format = resolve_template_format(parsed, template_format)
        if parsed.kind == "inline":
            reject_version_pin(version, "inline prompt text")
            if eff_format == "jinja2":
                deps_fn = partial(
                    collect_template_dependencies, load_partial=load_template_partial
                )
                return render_inline_jinja(
                    self._get_jinja_env(), prompt_ref_or_text, values, deps_fn
                )
            return format_legacy_template(prompt_ref_or_text, values, self.logger)
        if eff_format == "jinja2":
            info, loader_sources = self._resolve_prompt_snapshot(
                prompt_ref_or_text, version=version, template_format="jinja2"
            )
            return render_with_snapshot(info, loader_sources, values, self.logger)
        return format_legacy_template(
            self.resolve_prompt(prompt_ref_or_text, version=version),
            values,
            self.logger,
        )

    def get_registry(self) -> Dict[str, Any]:
        return self._registry.copy()

    def clear_cache(self) -> None:
        self._cache.clear()
        self._cache_targets.clear()
        self.logger.debug("Cleared prompt cache")

    def get_service_info(self) -> Dict[str, Any]:
        return build_prompt_service_info(
            self.config is not None,
            self.prompts_dir,
            self.registry_path,
            self.enable_cache,
            len(self._cache),
            len(self._registry),
            KNOWN_PREFIXES,
        )


_prompt_manager: Optional[PromptManagerService] = None


def get_prompt_manager(
    config_path: Optional[Union[str, Path]] = None,
) -> PromptManagerService:
    """Get global PromptManagerService instance."""
    global _prompt_manager
    if _prompt_manager is None:
        from agentmap.runtime.runtime_manager import RuntimeManager

        if not RuntimeManager.is_initialized():
            RuntimeManager.initialize(
                config_file=str(config_path) if config_path else None
            )
        _prompt_manager = RuntimeManager.get_container().prompt_manager_service()
    if _prompt_manager is None:
        raise RuntimeError("Prompt manager service was not initialized")
    return _prompt_manager


def resolve_prompt(prompt_ref: str) -> str:
    """Convenience function to resolve prompt reference."""
    if not prompt_ref or not isinstance(prompt_ref, str):
        return prompt_ref
    return (
        get_prompt_manager().resolve_prompt(prompt_ref)
        if is_prompt_reference(prompt_ref)
        else prompt_ref
    )


def format_prompt(prompt_ref_or_text: str, values: Dict[str, Any]) -> str:
    """Convenience function to format prompt with values."""
    return get_prompt_manager().format_prompt(prompt_ref_or_text, values)


def get_formatted_prompt(
    primary_prompt: Optional[str],
    template_file: str,
    default_template: str,
    values: Dict[str, Any],
    logger: logging.Logger,
    context_name: str = "Agent",
) -> str:
    """Get formatted prompt via fallback chain, raising PromptResolutionError if all fail."""
    return execute_formatted_prompt_fallback(
        get_prompt_manager(),
        primary_prompt,
        template_file,
        default_template,
        values,
        logger,
        context_name,
    )
