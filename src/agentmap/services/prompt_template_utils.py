"""
Template rendering, versioning, and transitive digest helpers for PromptManagerService.
"""

import re
from collections import deque
from pathlib import Path
from typing import Any, Dict, Optional, Tuple, Union

from jinja2 import (
    StrictUndefined,
    TemplateError,
    TemplateNotFound,
    meta,
)
from jinja2.sandbox import SandboxedEnvironment

from agentmap.exceptions.base_exceptions import PathTraversalError
from agentmap.exceptions.service_exceptions import (
    PromptFormatError,
    PromptNotFoundError,
    PromptVersionError,
)

_EXPLICIT_VERSION_RE = re.compile(r"^(?P<base>.+)\.v(?P<ver>\d+)$")
_VERSION_SUFFIX_RE = re.compile(r"^\.v\d+$")
_VERSION_STRING_RE = re.compile(r"^v?(\d+)$")
_JINJA_YAML_SUFFIXES = (".j2.yaml", ".j2.yml")


def is_jinja_file(path_str: str) -> bool:
    """Return True if the file path targets a Jinja2 (.j2) template."""
    return path_str.lower().endswith(".j2")


def is_jinja_yaml_file(path_str: str) -> bool:
    """Return True if the file path targets a Jinja2 YAML prompt catalog."""
    return path_str.lower().endswith(_JINJA_YAML_SUFFIXES)


def normalize_version(version: Union[int, str]) -> int:
    """Validate and normalize a version selector to a non-negative integer."""
    if isinstance(version, bool):
        raise PromptVersionError(
            f"Invalid prompt version '{version}': must be int >= 0"
        )
    if isinstance(version, int):
        if version < 0:
            raise PromptVersionError(
                f"Invalid prompt version '{version}': must be >= 0"
            )
        return version
    if isinstance(version, str):
        match = _VERSION_STRING_RE.match(version.strip())
        if match:
            return int(match.group(1))
    raise PromptVersionError(
        f"Invalid prompt version '{version}': expected non-negative int or 'v<N>'"
    )


def split_template_filename(filename: str) -> Tuple[str, str]:
    """Split a template filename into (stem, extension), preserving compound suffixes.

    A penultimate '.v<N>' token (e.g. 'foo.v2.j2') is kept in the stem rather than
    grouped into the extension.
    """
    suffixes = Path(filename).suffixes
    if not suffixes:
        return filename, ""
    if len(suffixes) >= 2 and not _VERSION_SUFFIX_RE.match(suffixes[-2]):
        last_two = "".join(s.lower() for s in suffixes[-2:])
        if suffixes[-1].lower() == ".j2" or last_two in _JINJA_YAML_SUFFIXES:
            ext = "".join(suffixes[-2:])
            return filename[: len(filename) - len(ext)], ext
    ext = suffixes[-1]
    return filename[: len(filename) - len(ext)], ext


def extract_version_for_target(
    requested_path: str, resolved_name: str
) -> Optional[int]:
    """Infer integer .v<N> version if resolved_name is a versioned sibling of requested_path."""
    req_stem, req_ext = split_template_filename(Path(requested_path).name)
    explicit = _EXPLICIT_VERSION_RE.match(req_stem)
    if explicit:
        return int(explicit.group("ver"))
    pattern = re.compile(rf"^{re.escape(req_stem)}\.v(\d+){re.escape(req_ext)}$")
    match = pattern.match(resolved_name)
    return int(match.group(1)) if match else None


def _resolve_explicit_version(
    target: Path, stem: str, normalized: Optional[int]
) -> Optional[Tuple[Optional[Path], Optional[int]]]:
    """Handle explicitly versioned filenames like 'foo.v2.j2' or 'foo.v2.md.j2'."""
    explicit = _EXPLICIT_VERSION_RE.match(stem)
    if not explicit:
        return None
    explicit_ver = int(explicit.group("ver"))
    if normalized is not None and normalized != explicit_ver:
        raise PromptVersionError(
            f"Requested version v{normalized} conflicts with explicit "
            f"versioned prompt '{target.name}' (v{explicit_ver})"
        )
    return (target, explicit_ver) if target.is_file() else (None, None)


def _select_versioned_or_unversioned(
    target: Path,
    has_unversioned: bool,
    versioned: Dict[int, Path],
    normalized: Optional[int],
) -> Tuple[Optional[Path], Optional[int]]:
    """Select newest or pinned version and fail loud on ambiguity or missing pin."""
    if has_unversioned and versioned:
        found = ", ".join(p.name for _, p in sorted(versioned.items()))
        raise PromptVersionError(
            f"Ambiguous prompt '{target.name}': unversioned file coexists with "
            f"versioned files ({found})"
        )
    if versioned:
        if normalized is None:
            newest = max(versioned)
            return versioned[newest], newest
        if normalized in versioned:
            return versioned[normalized], normalized
        available = ", ".join(f"v{v}" for v in sorted(versioned))
        raise PromptNotFoundError(
            f"Prompt version v{normalized} not found for '{target.name}'. "
            f"Available versions: {available}"
        )
    if has_unversioned:
        if normalized is not None:
            raise PromptNotFoundError(
                f"Requested version v{normalized} for unversioned prompt '{target.name}'"
            )
        return target, None
    return None, None


def resolve_versioned_path(
    target: Path, requested_version: Optional[Union[int, str]] = None
) -> Tuple[Optional[Path], Optional[int]]:
    """Resolve an exact or .v<N>-versioned prompt file with fail-loud ambiguity checks."""
    normalized = (
        normalize_version(requested_version) if requested_version is not None else None
    )
    stem, ext = split_template_filename(target.name)
    explicit_result = _resolve_explicit_version(target, stem, normalized)
    if explicit_result is not None:
        return explicit_result

    has_unversioned = target.is_file()
    versioned = _scan_versioned_siblings(target.parent, stem, ext, target.name)
    return _select_versioned_or_unversioned(
        target, has_unversioned, versioned, normalized
    )


def _scan_versioned_siblings(
    directory: Path, stem: str, ext: str, display_name: str
) -> Dict[int, Path]:
    """Scan directory for <stem>.v<N><ext> files and fail on duplicate integer versions."""
    versioned: Dict[int, Path] = {}
    if not directory.is_dir():
        return versioned

    pattern = re.compile(rf"^{re.escape(stem)}\.v(\d+){re.escape(ext)}$")
    matches = []
    for entry in directory.iterdir():
        match = pattern.match(entry.name)
        if match and entry.is_file():
            matches.append((int(match.group(1)), entry.name, entry))

    for ver, _, entry in sorted(matches, key=lambda item: (item[0], item[1])):
        if ver in versioned:
            raise PromptVersionError(
                f"Duplicate prompt version v{ver} for '{display_name}': "
                f"'{versioned[ver].name}' and '{entry.name}'"
            )
        versioned[ver] = entry
    return versioned


def _resolve_canonical_dep_key(
    env: SandboxedEnvironment, ref_name: str, current_name: str
) -> Optional[str]:
    """Resolve canonical relative key without reading file content when supported."""
    resolver = getattr(env.loader, "resolve_canonical_key", None)
    if resolver is None:
        return None
    try:
        key: str = resolver(ref_name)
        return key
    except TemplateNotFound as exc:
        raise PromptNotFoundError(
            f"Referenced Jinja2 template '{ref_name}' not found "
            f"(from '{current_name}')"
        ) from exc


def _fallback_canonical_key(
    env: SandboxedEnvironment, ref_name: str, filename: Optional[str]
) -> str:
    """Derive a canonical relative key from loader filename when resolver is absent."""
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


def _load_template_source(
    env: SandboxedEnvironment, ref_name: str, current_name: str
) -> Tuple[str, Optional[str]]:
    """Load a referenced partial from env.loader, translating errors to prompt exceptions."""
    assert env.loader is not None
    try:
        dep_source, filename, _ = env.loader.get_source(env, ref_name)
        return dep_source, filename
    except PathTraversalError:
        raise
    except TemplateNotFound as exc:
        raise PromptNotFoundError(
            f"Referenced Jinja2 template '{ref_name}' not found "
            f"(from '{current_name}')"
        ) from exc
    except (TemplateError, OSError, UnicodeDecodeError) as exc:
        raise PromptFormatError(
            f"Error loading Jinja2 template '{ref_name}': {exc}"
        ) from exc


def _record_dependency(
    env: SandboxedEnvironment,
    ref_name: str,
    current_name: str,
    root_source: str,
    origin_name: Optional[str],
    canonical_deps: Dict[str, str],
    loader_sources: Dict[str, str],
) -> Optional[Tuple[str, str]]:
    """Resolve and record one partial dependency; return queue entry if newly discovered."""
    if ref_name in loader_sources:
        return None
    canonical_key = _resolve_canonical_dep_key(env, ref_name, current_name)
    if canonical_key is not None:
        if canonical_key == origin_name:
            loader_sources[ref_name] = root_source
            return None
        if canonical_key in canonical_deps:
            loader_sources[ref_name] = canonical_deps[canonical_key]
            return None
    dep_source, filename = _load_template_source(env, ref_name, current_name)
    final_key = _fallback_canonical_key(env, ref_name, filename)
    if final_key == origin_name:
        loader_sources[ref_name] = root_source
        return None
    loader_sources[ref_name] = dep_source
    if final_key in canonical_deps:
        return None
    canonical_deps[final_key] = dep_source
    return (ref_name, dep_source)


def collect_template_dependencies(
    env: SandboxedEnvironment,
    source: str,
    *,
    prompt_ref: str,
    origin_name: Optional[str] = None,
) -> Tuple[Dict[str, str], Dict[str, str]]:
    """Collect canonical partial digests and exact Jinja loader sources.

    Deduplication tracks canonical relative paths inside ``prompts_dir`` while
    ``loader_sources`` preserves exact AST reference strings. Dynamic
    include/extends expressions fail loud with ``PromptFormatError``.
    """
    if env.loader is None:
        raise PromptFormatError(f"Jinja2 loader unavailable for '{prompt_ref}'")

    canonical_deps: Dict[str, str] = {}
    loader_sources: Dict[str, str] = {}
    queue: deque[Tuple[str, str]] = deque([(prompt_ref, source)])

    while queue:
        current_name, current_source = queue.popleft()
        try:
            ast = env.parse(current_source)
        except TemplateError as exc:
            raise PromptFormatError(
                f"Syntax error in Jinja2 template '{current_name}': {exc}"
            ) from exc

        for ref_name in meta.find_referenced_templates(ast):
            if ref_name is None:
                raise PromptFormatError(
                    f"Dynamic include/extends in '{current_name}' is not supported "
                    "for deterministic transitive hashing"
                )
            next_entry = _record_dependency(
                env,
                ref_name,
                current_name,
                source,
                origin_name,
                canonical_deps,
                loader_sources,
            )
            if next_entry is not None:
                queue.append(next_entry)

    return canonical_deps, loader_sources
