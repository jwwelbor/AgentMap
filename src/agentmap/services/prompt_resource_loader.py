"""Filesystem, embedded-resource, and YAML/file I/O helpers for prompts."""

import importlib.resources
import importlib.util
import logging
import os
from importlib.resources.abc import Traversable
from pathlib import Path
from typing import IO, Any, Callable, Dict, Optional, Tuple, Union

import yaml

from agentmap.exceptions.service_exceptions import (
    PromptFormatError,
    PromptNotFoundError,
)
from agentmap.services.prompt_confinement import (
    ensure_within_dir,
    open_prompt_stream,
    resolve_local_path,
)
from agentmap.services.prompt_template_utils import (
    is_jinja_file,
    normalize_version,
    resolve_versioned_path,
)

SCALAR_TYPES = (str, int, float, bool)


def open_text_resource(resource: Union[Path, Traversable]) -> IO[str]:
    """Open filesystem paths and importlib resources as UTF-8 text streams."""
    return open_prompt_stream(resource, str(resource), confinement_root=None)


def resource_exists(resource: Union[Path, Traversable]) -> bool:
    """Check existence for filesystem paths and importlib resources."""
    return resource.exists() if isinstance(resource, Path) else resource.is_file()


def try_get_embedded_resource(
    template_location: str, resource_path: str, logger: logging.Logger
) -> Optional[Union[Path, Traversable]]:
    """Locate an embedded package resource via importlib.resources or find_spec."""
    parts = resource_path.split("/")
    package = (
        f"{template_location}.{'.'.join(parts[:-1])}"
        if len(parts) > 1
        else template_location
    )
    resource_name = parts[-1]
    try:
        try:
            resource = importlib.resources.files(package).joinpath(resource_name)
            return resource if resource.is_file() else None
        except (ImportError, AttributeError, ValueError):
            pass
        spec = importlib.util.find_spec(package)
        if spec and spec.origin:
            full_path = Path(os.path.dirname(spec.origin)) / resource_name
            return full_path if full_path.exists() else None
    except (ImportError, AttributeError, TypeError, ValueError, OSError) as exc:
        logger.debug(f"Error locating package resource '{resource_path}': {exc}")
    return None


ResourceObj = Union[Path, Traversable]
VersionArg = Optional[Union[int, str]]
ConfinementResult = Tuple[Optional[ResourceObj], Optional[int], Optional[Path]]
ResourceFinder = Callable[
    [str, VersionArg], Tuple[Optional[ResourceObj], Optional[int]]
]
ConfinementFinder = Callable[[str, VersionArg], ConfinementResult]


def find_resource_with_confinement(
    prompts_dir: Path,
    resource_path: str,
    version: VersionArg,
    try_embedded: Callable[[str], Optional[ResourceObj]],
) -> ConfinementResult:
    """Resolve local or embedded resource and return its confinement root.

    Returns ``prompts_dir`` as the confinement root only for relative local hits
    under ``prompts_dir``; explicit absolute paths and embedded package fallback
    resources return ``None`` as their confinement root.
    """
    if "\x00" in resource_path:
        raise PromptFormatError(
            f"Invalid prompt path containing NUL byte: '{resource_path!r}'"
        )
    path = Path(resource_path)
    if path.is_absolute():
        resolved, ver = resolve_versioned_path(path, requested_version=version)
        return (resolved, ver, None) if resolved is not None else (None, None, None)

    local_path = resolve_local_path(prompts_dir, resource_path)
    resolved, ver = resolve_versioned_path(local_path, requested_version=version)
    if resolved is not None:
        confined = ensure_within_dir(prompts_dir, resolved, resource_path)
        return confined, ver, prompts_dir

    embedded = try_embedded(resource_path)
    if embedded is not None and version is not None:
        raise PromptNotFoundError(
            f"Requested version v{normalize_version(version)} for embedded "
            f"unversioned prompt '{resource_path}'"
        )
    return embedded, None, None


def find_resource_with_version(
    prompts_dir: Path,
    resource_path: str,
    version: VersionArg,
    try_embedded: Callable[[str], Optional[ResourceObj]],
) -> Tuple[Optional[ResourceObj], Optional[int]]:
    """Resolve local or embedded resource with .v<N> rules and traversal checks."""
    resource, ver, _ = find_resource_with_confinement(
        prompts_dir, resource_path, version, try_embedded
    )
    return resource, ver


def read_prompt_file_text(
    path: Union[Path, Traversable],
    file_path: str,
    confinement_root: Optional[Path] = None,
) -> str:
    """Read a prompt file as UTF-8, preserving whitespace for .j2 files."""
    try:
        with open_prompt_stream(path, file_path, confinement_root) as f:
            raw = f.read()
    except (OSError, UnicodeDecodeError) as exc:
        raise PromptFormatError(
            f"Error reading prompt file '{file_path}': {exc}"
        ) from exc
    return raw if is_jinja_file(file_path) else raw.strip()


def coerce_scalar_prompt(value: Any, source_label: str) -> str:
    """Validate that a resolved prompt value is a scalar and return its string form."""
    if not isinstance(value, SCALAR_TYPES):
        raise PromptFormatError(
            f"Invalid prompt type in {source_label}: "
            f"expected scalar, got {type(value).__name__}"
        )
    return str(value)


def resolve_yaml_key_path(
    data: Any, file_path: str, key_path: str, logger: logging.Logger
) -> Any:
    """Traverse a dot-delimited key path within parsed YAML data."""
    value: Any = data
    for key in key_path.split("."):
        if isinstance(value, dict) and key in value:
            value = value[key]
        else:
            logger.warning(f"Key '{key}' not found in YAML prompt path: {key_path}")
            raise PromptNotFoundError(
                f"Key not found in YAML '{file_path}': '{key_path}'"
            )
    return value


def read_yaml_prompt_value(
    path: Union[Path, Traversable],
    file_path: str,
    key_path: str,
    logger: logging.Logger,
    confinement_root: Optional[Path] = None,
) -> str:
    """Load a YAML file and return the validated scalar value at key_path."""
    try:
        with open_prompt_stream(path, file_path, confinement_root) as f:
            data = yaml.safe_load(f)
    except (OSError, UnicodeDecodeError, yaml.YAMLError) as exc:
        raise PromptFormatError(
            f"Error reading YAML prompt file '{file_path}': {exc}"
        ) from exc
    value = resolve_yaml_key_path(data, file_path, key_path, logger)
    return coerce_scalar_prompt(value, f"YAML '{file_path}#{key_path}'")


def load_registry_data(
    registry_path: Path,
    find_resource: Callable[[str], Optional[Union[Path, Traversable]]],
    logger: logging.Logger,
) -> Dict[str, Any]:
    """Load prompt registry from configured path or embedded system fallback.

    Falls back to embedded ``registry.yaml`` only when ``registry_path`` does not
    exist; corrupt/unreadable configured registries return ``{}`` without masking
    with the system registry.
    """
    if registry_path.exists():
        try:
            with open(registry_path, "r", encoding="utf-8") as f:
                loaded = yaml.safe_load(f)
                return loaded if isinstance(loaded, dict) else {}
        except (OSError, UnicodeDecodeError, yaml.YAMLError) as exc:
            logger.error(f"Error loading prompt registry from {registry_path}: {exc}")
            return {}
    try:
        system_registry = find_resource("registry.yaml")
        if system_registry is not None and resource_exists(system_registry):
            with open_text_resource(system_registry) as f:
                loaded = yaml.safe_load(f)
                return loaded if isinstance(loaded, dict) else {}
    except (OSError, UnicodeDecodeError, yaml.YAMLError) as exc:
        logger.debug(
            f"Could not load system registry (this is normal if not provided): {exc}"
        )
    return {}


def resolve_registry_prompt_entry(
    prompt_name: str, registry: Dict[str, Any], logger: logging.Logger
) -> str:
    """Resolve and validate a scalar registry prompt entry."""
    if not prompt_name:
        raise PromptFormatError("Invalid prompt reference: empty prompt name")
    if prompt_name not in registry:
        logger.warning(f"Prompt '{prompt_name}' not found in registry")
        raise PromptNotFoundError(f"Prompt not found in registry: '{prompt_name}'")
    return coerce_scalar_prompt(registry[prompt_name], f"registry for '{prompt_name}'")


def resolve_file_prompt_entry(
    file_path: str,
    version: VersionArg,
    finder: ConfinementFinder,
    logger: logging.Logger,
) -> Tuple[str, ResourceObj, Optional[int]]:
    """Resolve and read a file: prompt reference using the resource's confinement root."""
    if not file_path:
        raise PromptFormatError("Invalid file prompt reference: empty file path")
    path, ver, root = finder(file_path, version)
    if path is None:
        logger.warning(f"Prompt file not found: {file_path}")
        raise PromptNotFoundError(f"Prompt file not found: '{file_path}'")
    return read_prompt_file_text(path, file_path, root), path, ver


def resolve_yaml_prompt_entry(
    file_path: str,
    key_path: str,
    version: VersionArg,
    finder: ConfinementFinder,
    logger: logging.Logger,
) -> Tuple[str, ResourceObj, Optional[int]]:
    """Resolve and read a yaml: prompt reference using the resource's confinement root."""
    path, ver, root = finder(file_path, version)
    if path is None:
        logger.warning(f"YAML prompt file not found: {file_path}#{key_path}")
        raise PromptNotFoundError(f"YAML prompt file not found: '{file_path}'")
    return (
        read_yaml_prompt_value(path, file_path, key_path, logger, root),
        path,
        ver,
    )


def check_prompt_cache(
    enable_cache: bool,
    cache: Dict[Tuple[str, Optional[int]], str],
    cache_targets: Dict[Tuple[str, Optional[int]], str],
    kind: str,
    path: str,
    cache_key: Tuple[str, Optional[int]],
    version: VersionArg,
    finder: ResourceFinder,
) -> Optional[str]:
    """Return cached prompt text if valid, revalidating file/yaml target versions."""
    if not enable_cache or cache_key not in cache:
        return None
    if kind == "prompt":
        return cache[cache_key]
    current_path, _ = finder(path, version)
    if current_path is not None and str(current_path) == cache_targets.get(cache_key):
        return cache[cache_key]
    cache.pop(cache_key, None)
    cache_targets.pop(cache_key, None)
    return None


def build_prompt_service_info(
    config_available: bool,
    prompts_dir: Path,
    registry_path: Path,
    enable_cache: bool,
    cache_size: int,
    registry_size: int,
    prefixes: Tuple[str, ...],
) -> Dict[str, Any]:
    """Build service status metadata dictionary for PromptManagerService."""
    return {
        "service": "PromptManagerService",
        "config_available": config_available,
        "prompts_dir": str(prompts_dir),
        "registry_path": str(registry_path),
        "cache_enabled": enable_cache,
        "cache_size": cache_size,
        "registry_size": registry_size,
        "supported_prefixes": list(prefixes),
    }
