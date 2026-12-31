"""Filesystem, path-traversal, embedded-resource, and YAML/file I/O helpers for prompts."""

import errno
import importlib.resources
import importlib.util
import logging
import os
import stat
from importlib.resources.abc import Traversable
from pathlib import Path
from typing import IO, Any, Callable, Dict, Optional, Tuple, Union

import yaml
from jinja2 import Environment, FileSystemLoader, TemplateNotFound
from jinja2.loaders import split_template_path
from jinja2.sandbox import SandboxedEnvironment

from agentmap.exceptions.base_exceptions import PathTraversalError
from agentmap.exceptions.service_exceptions import (
    PromptFormatError,
    PromptNotFoundError,
)
from agentmap.services.prompt_resolution_helpers import build_sandbox_env
from agentmap.services.prompt_template_utils import (
    is_jinja_file,
    normalize_version,
    resolve_versioned_path,
)

SCALAR_TYPES = (str, int, float, bool)


def open_text_resource(resource: Union[Path, Traversable]) -> IO[str]:
    """Open filesystem paths and importlib resources as UTF-8 text streams."""
    if isinstance(resource, Path):
        return open(resource, "r", encoding="utf-8")
    return resource.open("r", encoding="utf-8")


def resource_exists(resource: Union[Path, Traversable]) -> bool:
    """Check existence for filesystem paths and importlib resources."""
    return resource.exists() if isinstance(resource, Path) else resource.is_file()


def ensure_within_dir(root_dir: Path, candidate: Path, resource_path: str) -> Path:
    """Raise PathTraversalError if candidate resolves outside root_dir.

    Raises PromptFormatError on symlink loops (RuntimeError from Path.resolve).
    """
    try:
        root_resolved = root_dir.resolve()
        resolved = candidate.resolve()
    except RuntimeError as exc:
        raise PromptFormatError(
            f"Symlink loop resolving prompt resource: '{resource_path}'"
        ) from exc
    if not resolved.is_relative_to(root_resolved):
        raise PathTraversalError(
            f"Path traversal not allowed for prompt resource: '{resource_path}'"
        )
    return resolved


def resolve_local_path(prompts_dir: Path, resource_path: str) -> Path:
    """Resolve a relative prompt resource path inside prompts_dir, blocking escapes."""
    return ensure_within_dir(prompts_dir, prompts_dir / resource_path, resource_path)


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


def find_resource_with_version(
    prompts_dir: Path,
    resource_path: str,
    version: Optional[Union[int, str]],
    try_embedded: Callable[[str], Optional[Union[Path, Traversable]]],
) -> Tuple[Optional[Union[Path, Traversable]], Optional[int]]:
    """Resolve local or embedded resource with .v<N> rules and traversal checks.

    Explicit absolute paths (e.g. ``file:/abs/path``) are trusted caller-supplied
    filesystem references; only relative paths are confined to ``prompts_dir``.
    """
    path = Path(resource_path)
    if path.is_absolute():
        resolved, ver = resolve_versioned_path(path, requested_version=version)
        return (resolved, ver) if resolved is not None else (None, None)

    local_path = resolve_local_path(prompts_dir, resource_path)
    resolved, ver = resolve_versioned_path(local_path, requested_version=version)
    if resolved is not None:
        confined = ensure_within_dir(prompts_dir, resolved, resource_path)
        return confined, ver

    embedded = try_embedded(resource_path)
    if embedded is not None and version is not None:
        raise PromptNotFoundError(
            f"Requested version v{normalize_version(version)} for embedded "
            f"unversioned prompt '{resource_path}'"
        )
    return embedded, None


def read_prompt_file_text(path: Union[Path, Traversable], file_path: str) -> str:
    """Read a prompt file as UTF-8, preserving whitespace for .j2 files."""
    try:
        with open_text_resource(path) as f:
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
) -> str:
    """Load a YAML file and return the validated scalar value at key_path."""
    try:
        with open_text_resource(path) as f:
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


def _verify_fd_within_dir(fd: int, root_dir: Path, resource_path: str) -> None:
    """Ensure an open file descriptor refers to a regular file inside root_dir."""
    if not stat.S_ISREG(os.fstat(fd).st_mode):
        raise PathTraversalError(
            f"Prompt resource is not a regular file: '{resource_path}'"
        )
    proc_fd = Path(f"/proc/self/fd/{fd}")
    if proc_fd.exists() and not proc_fd.resolve().is_relative_to(root_dir):
        raise PathTraversalError(
            f"Path traversal not allowed for prompt resource: '{resource_path}'"
        )


def _open_confined_text(
    resolved: Path, root_dir: Path, resource_path: str, encoding: str
) -> IO[str]:
    """Open a resolved regular file without following post-resolve symlink swaps."""
    nofollow = getattr(os, "O_NOFOLLOW", None)
    if nofollow is None:
        return open(resolved, "r", encoding=encoding)
    try:
        fd = os.open(resolved, os.O_RDONLY | nofollow)
    except OSError as exc:
        if exc.errno == errno.ELOOP:
            raise PathTraversalError(
                f"Symlink swap blocked for prompt resource: '{resource_path}'"
            ) from exc
        raise
    try:
        _verify_fd_within_dir(fd, root_dir, resource_path)
    except BaseException:
        os.close(fd)
        raise
    return os.fdopen(fd, "r", encoding=encoding)


class ConfinedFileSystemLoader(FileSystemLoader):
    """FileSystemLoader confined to its root directory against symlink escapes."""

    def _resolve_confined_path(self, template: str) -> Tuple[Path, Path]:
        if "\x00" in template:
            raise TemplateNotFound(template)
        pieces = split_template_path(template)
        if not pieces:
            raise TemplateNotFound(template)
        for base in self.searchpath:
            root_dir = Path(base).resolve()
            candidate = root_dir.joinpath(*pieces)
            resolved = ensure_within_dir(root_dir, candidate, template)
            if resolved.is_file():
                return resolved, root_dir
        raise TemplateNotFound(template)

    def resolve_canonical_key(self, template: str) -> str:
        """Return canonical POSIX relative path inside searchpath after confinement check."""
        resolved, root_dir = self._resolve_confined_path(template)
        return resolved.relative_to(root_dir).as_posix()

    def load_confined_partial(self, template: str) -> Tuple[str, str]:
        """Resolve, verify confinement, and read a partial in a single path resolution."""
        resolved, root_dir = self._resolve_confined_path(template)
        with _open_confined_text(resolved, root_dir, template, self.encoding) as f:
            contents = f.read()
        return resolved.relative_to(root_dir).as_posix(), contents

    def get_source(
        self, environment: Environment, template: str
    ) -> Tuple[str, str, Callable[[], bool]]:
        """Load source strictly from within searchpath using no-follow file opens."""
        resolved, root_dir = self._resolve_confined_path(template)
        with _open_confined_text(resolved, root_dir, template, self.encoding) as f:
            contents = f.read()
        return contents, str(resolved), lambda: False


def _fallback_canonical_key(
    env: SandboxedEnvironment, ref_name: str, filename: Optional[str]
) -> str:
    """Derive canonical relative key from loader filename when resolver is absent."""
    searchpath = getattr(env.loader, "searchpath", None)
    if not filename or not searchpath:
        return ref_name
    try:
        return (
            Path(filename)
            .resolve()
            .relative_to(Path(searchpath[0]).resolve())
            .as_posix()
        )
    except ValueError:
        return ref_name


def load_template_partial(
    env: SandboxedEnvironment, ref_name: str, current_name: str
) -> Tuple[str, str]:
    """Load a Jinja2 partial via single-stat confined loader or generic loader fallback."""
    from jinja2 import TemplateError

    assert env.loader is not None
    single_loader = getattr(env.loader, "load_confined_partial", None)
    try:
        if single_loader is not None:
            key, source = single_loader(ref_name)
            return str(key), str(source)
        dep_source, filename, _ = env.loader.get_source(env, ref_name)
        return _fallback_canonical_key(env, ref_name, filename), dep_source
    except PathTraversalError:
        raise
    except TemplateNotFound as exc:
        raise PromptNotFoundError(
            f"Referenced Jinja2 template '{ref_name}' not found (from '{current_name}')"
        ) from exc
    except (TemplateError, OSError, UnicodeDecodeError) as exc:
        raise PromptFormatError(
            f"Error loading Jinja2 template '{ref_name}': {exc}"
        ) from exc


def create_jinja_env(prompts_dir: Path) -> SandboxedEnvironment:
    """Create the sandboxed Jinja2 environment rooted at prompts_dir."""
    return build_sandbox_env(ConfinedFileSystemLoader(str(prompts_dir)))
