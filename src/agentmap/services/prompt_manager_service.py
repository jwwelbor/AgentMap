"""Fail-loud prompt resolution, sandboxed Jinja2 rendering, versioning, and digests."""

import dataclasses
import logging
from importlib.resources.abc import Traversable
from pathlib import Path
from typing import Any, Dict, Optional, Tuple, Union

from jinja2.sandbox import SandboxedEnvironment

from agentmap.exceptions.service_exceptions import (
    PromptFormatError,
    PromptNotFoundError,
)
from agentmap.models.prompt_models import PromptInfo
from agentmap.services.config.app_config_service import AppConfigService
from agentmap.services.logging_service import LoggingService
from agentmap.services.prompt_resolution_helpers import (
    KNOWN_PREFIXES,
    ParsedPromptRef,
    build_prompt_snapshot,
    execute_formatted_prompt_fallback,
    format_legacy_template,
    is_prompt_reference,
    parse_prompt_ref,
    parse_yaml_ref,
    reject_version_pin,
    render_inline_jinja,
    render_with_snapshot,
    resolve_raw_prompt_source,
    resolve_template_format,
)
from agentmap.services.prompt_resource_loader import (
    coerce_scalar_prompt,
    create_jinja_env,
    find_resource_with_version,
    load_registry_data,
    read_prompt_file_text,
    read_yaml_prompt_value,
    try_get_embedded_resource,
)
from agentmap.services.prompt_template_utils import (
    collect_template_dependencies,
    extract_version_for_target,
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

    def _find_resource_with_version(
        self, resource_path: str, version: _VersionArg = None
    ) -> _ResourceResult:
        return find_resource_with_version(
            self.prompts_dir, resource_path, version, self._try_get_resource
        )

    def _try_get_resource(
        self, resource_path: str
    ) -> Optional[Union[Path, Traversable]]:
        return try_get_embedded_resource(
            self.template_location, resource_path, self.logger
        )

    def _lookup_resource(self, file_path: str, version: _VersionArg) -> _ResourceResult:
        if version is None and "_find_resource" in self.__dict__:
            path = self._find_resource(file_path)
            if path is None:
                return None, None
            ver = (
                extract_version_for_target(file_path, path.name)
                if isinstance(path, Path)
                else None
            )
            return path, ver
        return self._find_resource_with_version(file_path, version=version)

    def resolve_prompt(self, prompt_ref: str, *, version: _VersionArg = None) -> str:
        """Resolve a prompt reference to raw text; cache keyed by (ref, norm_version)."""
        if not prompt_ref or not isinstance(prompt_ref, str):
            return prompt_ref
        if not is_prompt_reference(prompt_ref):
            reject_version_pin(version, "inline prompt text")
            return prompt_ref
        norm_ver = normalize_version(version) if version is not None else None
        cache_key = (prompt_ref, norm_ver)
        if self.enable_cache and cache_key in self._cache:
            return self._cache[cache_key]
        parsed = parse_prompt_ref(prompt_ref)
        if parsed.kind == "prompt":
            reject_version_pin(version, f"registry reference '{prompt_ref}'")
            result = self._resolve_registry_prompt(parsed.path)
        elif parsed.kind == "file":
            result, _, _ = self._resolve_file_prompt(parsed.path, version=version)
        else:
            result, _, _ = self._resolve_yaml_prompt(prompt_ref[5:], version=version)
        if self.enable_cache:
            self._cache[cache_key] = result
        return result

    def _resolve_registry_prompt(self, prompt_name: str) -> str:
        if not prompt_name:
            raise PromptFormatError("Invalid prompt reference: empty prompt name")
        if prompt_name not in self._registry:
            self.logger.warning(f"Prompt '{prompt_name}' not found in registry")
            raise PromptNotFoundError(f"Prompt not found in registry: '{prompt_name}'")
        return coerce_scalar_prompt(
            self._registry[prompt_name], f"registry for '{prompt_name}'"
        )

    def _resolve_file_prompt(
        self, file_path: str, version: _VersionArg = None
    ) -> Tuple[str, Union[Path, Traversable], Optional[int]]:
        if not file_path:
            raise PromptFormatError("Invalid file prompt reference: empty file path")
        path, ver = self._lookup_resource(file_path, version)
        if path is None:
            self.logger.warning(f"Prompt file not found: {file_path}")
            raise PromptNotFoundError(f"Prompt file not found: '{file_path}'")
        return read_prompt_file_text(path, file_path), path, ver

    def _resolve_yaml_prompt(
        self, yaml_ref: str, version: _VersionArg = None
    ) -> Tuple[str, Union[Path, Traversable], Optional[int]]:
        file_path, key_path = parse_yaml_ref(yaml_ref, self.logger)
        path, ver = self._lookup_resource(file_path, version)
        if path is None:
            self.logger.warning(f"YAML prompt file not found: {yaml_ref}")
            raise PromptNotFoundError(f"YAML prompt file not found: '{file_path}'")
        return read_yaml_prompt_value(path, file_path, key_path, self.logger), path, ver

    def _resolve_raw_source(
        self, parsed: ParsedPromptRef, version: _VersionArg
    ) -> Tuple[str, Optional[str], Optional[int], str]:
        return resolve_raw_prompt_source(
            parsed,
            version,
            self.prompts_dir,
            self._resolve_registry_prompt,
            self._resolve_file_prompt,
            self._resolve_yaml_prompt,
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
        content, src, ver, root_key = self._resolve_raw_source(parsed, version)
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
            collect_deps=collect_template_dependencies,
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
        parsed = parse_prompt_ref(prompt_ref_or_text)
        eff_format = resolve_template_format(parsed, template_format)
        if parsed.kind == "inline" and prompt_ref_or_text:
            reject_version_pin(version, "inline prompt text")
        if eff_format == "jinja2":
            if parsed.kind == "inline":
                return render_inline_jinja(
                    self._get_jinja_env(),
                    prompt_ref_or_text,
                    values,
                    collect_template_dependencies,
                )
            info, loader_sources = self._resolve_prompt_snapshot(
                prompt_ref_or_text, version=version, template_format="jinja2"
            )
            return render_with_snapshot(info, loader_sources, values, self.logger)
        prompt_text = (
            self.resolve_prompt(prompt_ref_or_text, version=version)
            if parsed.kind != "inline"
            else prompt_ref_or_text
        )
        return format_legacy_template(prompt_text, values, self.logger)

    def get_registry(self) -> Dict[str, Any]:
        return self._registry.copy()

    def clear_cache(self) -> None:
        self._cache.clear()
        self.logger.debug("Cleared prompt cache")

    def get_service_info(self) -> Dict[str, Any]:
        return {
            "service": "PromptManagerService",
            "config_available": self.config is not None,
            "prompts_dir": str(self.prompts_dir),
            "registry_path": str(self.registry_path),
            "cache_enabled": self.enable_cache,
            "cache_size": len(self._cache),
            "registry_size": len(self._registry),
            "supported_prefixes": list(KNOWN_PREFIXES),
        }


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
