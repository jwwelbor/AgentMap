"""
Template rendering, versioning, and transitive digest helpers for PromptManagerService.
"""

import errno
import re
from collections import deque
from pathlib import Path
from typing import Callable, Dict, List, Optional, Tuple, Union

from jinja2 import TemplateError, nodes
from jinja2.sandbox import SandboxedEnvironment

from agentmap.exceptions.service_exceptions import (
    PromptFormatError,
    PromptNotFoundError,
    PromptVersionError,
)

LoadPartialFn = Callable[[SandboxedEnvironment, str, str], Tuple[str, str]]
_EXPLICIT_VERSION_RE = re.compile(r"^(?P<base>.+)\.v(?P<ver>\d+)$", re.ASCII)
_VERSION_SUFFIX_RE = re.compile(r"^\.v\d+$", re.ASCII)
_VERSION_STRING_RE = re.compile(r"^v?(\d+)$", re.ASCII)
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

    pattern = re.compile(rf"^{re.escape(stem)}\.v(\d+){re.escape(ext)}$", re.ASCII)
    matches = []
    for entry in directory.iterdir():
        match = pattern.match(entry.name)
        if not match:
            continue
        try:
            entry.resolve(strict=True)
        except RuntimeError as exc:
            raise PromptFormatError(
                f"Symlink loop resolving prompt resource: '{entry.name}'"
            ) from exc
        except OSError as exc:
            if exc.errno == errno.ELOOP:
                raise PromptFormatError(
                    f"Symlink loop resolving prompt resource: '{entry.name}'"
                ) from exc
        if entry.is_file():
            matches.append((int(match.group(1)), entry.name, entry))

    for ver, _, entry in sorted(matches, key=lambda item: (item[0], item[1])):
        if ver in versioned:
            raise PromptVersionError(
                f"Duplicate prompt version v{ver} for '{display_name}': "
                f"'{versioned[ver].name}' and '{entry.name}'"
            )
        versioned[ver] = entry
    return versioned


def _extract_const_str(node: nodes.Node, current_name: str) -> str:
    """Return string constant value or raise PromptFormatError on dynamic ref."""
    if isinstance(node, nodes.Const) and isinstance(node.value, str):
        return node.value
    raise PromptFormatError(
        f"Dynamic include/extends in '{current_name}' is not supported "
        "for deterministic transitive hashing"
    )


def _iter_ast_template_refs(
    ast: nodes.Template, current_name: str
) -> List[Tuple[List[str], bool]]:
    """Extract (candidate_names, ignore_missing) tuples from static Jinja directives."""
    refs: List[Tuple[List[str], bool]] = []
    directive_types = (nodes.Include, nodes.Extends, nodes.Import, nodes.FromImport)
    for node in ast.find_all(directive_types):
        assert isinstance(node, directive_types)
        tmpl = node.template
        if isinstance(node, nodes.Include) and isinstance(
            tmpl, (nodes.List, nodes.Tuple)
        ):
            candidates = [_extract_const_str(item, current_name) for item in tmpl.items]
            refs.append((candidates, bool(node.ignore_missing)))
        else:
            name = _extract_const_str(tmpl, current_name)
            ignore = (
                bool(node.ignore_missing) if isinstance(node, nodes.Include) else False
            )
            refs.append(([name], ignore))
    return refs


def _record_dependency(
    env: SandboxedEnvironment,
    ref_name: str,
    current_name: str,
    root_source: str,
    origin_name: Optional[str],
    canonical_deps: Dict[str, str],
    loader_sources: Dict[str, str],
    load_partial: LoadPartialFn,
) -> Optional[Tuple[str, str]]:
    """Resolve and record one partial dependency; return queue entry if newly discovered."""
    if ref_name in loader_sources:
        return None
    canonical_key, dep_source = load_partial(env, ref_name, current_name)
    if canonical_key == origin_name:
        loader_sources[ref_name] = root_source
        return None
    loader_sources[ref_name] = dep_source
    if canonical_key in canonical_deps:
        return None
    canonical_deps[canonical_key] = dep_source
    return (ref_name, dep_source)


def _process_ref_group(
    env: SandboxedEnvironment,
    candidates: List[str],
    ignore_missing: bool,
    current_name: str,
    root_source: str,
    origin_name: Optional[str],
    canonical_deps: Dict[str, str],
    loader_sources: Dict[str, str],
    load_partial: LoadPartialFn,
) -> Optional[Tuple[str, str]]:
    """Try fallback candidates in order; honor ignore_missing only for missing files."""
    last_missing: Optional[PromptNotFoundError] = None
    for ref_name in candidates:
        try:
            return _record_dependency(
                env,
                ref_name,
                current_name,
                root_source,
                origin_name,
                canonical_deps,
                loader_sources,
                load_partial,
            )
        except PromptNotFoundError as exc:
            last_missing = exc
    if last_missing is not None and not ignore_missing:
        raise last_missing
    return None


def collect_template_dependencies(
    env: SandboxedEnvironment,
    source: str,
    *,
    prompt_ref: str,
    origin_name: Optional[str] = None,
    load_partial: LoadPartialFn,
) -> Tuple[Dict[str, str], Dict[str, str]]:
    """Collect canonical partial digests and exact Jinja loader sources.

    Supports static fallback lists and ``ignore missing`` on ``{% include %}``.
    Dynamic include/extends expressions fail loud with ``PromptFormatError``.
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

        for candidates, ignore_missing in _iter_ast_template_refs(ast, current_name):
            next_entry = _process_ref_group(
                env,
                candidates,
                ignore_missing,
                current_name,
                source,
                origin_name,
                canonical_deps,
                loader_sources,
                load_partial,
            )
            if next_entry is not None:
                queue.append(next_entry)

    return canonical_deps, loader_sources
