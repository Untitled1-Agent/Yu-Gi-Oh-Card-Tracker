"""Narrow, dependency-free repository architecture checks."""
import ast
import importlib.util
import os
import subprocess
from pathlib import Path, PurePosixPath

MUTATORS = {"append", "extend", "insert", "remove", "pop", "clear", "sort", "reverse", "__setitem__", "__delitem__", "__iadd__", "__imul__"}
BLOCKED_DIRS = {"plan", "plans", "planning", "archive", "archives", "archived"}


def forbidden_paths(paths):
    return [p for p in paths if any(part.lower().lstrip(".") in BLOCKED_DIRS
                                    for part in PurePosixPath(p).parts[:-1])]


def import_targets(node, package):
    if isinstance(node, ast.Import):
        return [alias.name for alias in node.names]
    if isinstance(node, ast.ImportFrom):
        module = node.module or ""
        if node.level:
            try:
                module = importlib.util.resolve_name("." * node.level + module, package)
            except ImportError:
                return []
        return [f"{module}.{alias.name}" for alias in node.names]
    return []


def under(name, prefix):
    return name == prefix or name.startswith(prefix + ".")


def cards_target(node):
    if isinstance(node, ast.Attribute):
        return node.attr == "cards"
    if isinstance(node, ast.Subscript):
        return cards_target(node.value)
    if isinstance(node, (ast.List, ast.Tuple)):
        return any(cards_target(item) for item in node.elts)
    if isinstance(node, ast.Starred):
        return cards_target(node.value)
    return False


def check_source(path, source):
    tree = ast.parse(source, filename=path)
    package = ".".join(PurePosixPath(path).parts[:-1])
    core = path.startswith("src/core/")
    scanner = path.startswith("src/services/scanner/")
    ui = path.startswith("src/ui/")
    violations = []
    persistence_names = {"persistence"}
    for node in ast.walk(tree):
        if isinstance(node, ast.ImportFrom) and node.module == "src.core.persistence":
            persistence_names.update(alias.asname or alias.name for alias in node.names
                                     if alias.name == "persistence")

    def fail(node, rule, detail):
        violations.append(f"{path}:{node.lineno}: {rule}: {detail}")

    for node in ast.walk(tree):
        for name in import_targets(node, package):
            if core and any(under(name, prefix) for prefix in ("nicegui", "src.ui")):
                fail(node, "CORE001", "core must not import NiceGUI or src.ui")
            if scanner and any(under(name, prefix) for prefix in ("nicegui.ui", "src.ui")):
                fail(node, "SCAN001", "scanner workers must not import UI objects; emit events")

        if not ui:
            continue
        targets = []
        if isinstance(node, ast.Assign):
            targets = node.targets
        elif isinstance(node, (ast.AnnAssign, ast.AugAssign)):
            targets = [node.target]
        elif isinstance(node, ast.Delete):
            targets = node.targets
        if any(cards_target(target) for target in targets):
            fail(node, "INV001", "mutate inventory through CollectionEditor")
        if isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute):
            func = node.func
            if func.attr in MUTATORS and cards_target(func.value):
                fail(node, "INV001", "mutate inventory through CollectionEditor")
            if (isinstance(func.value, ast.Name) and func.value.id in persistence_names
                    and func.attr in {"load_collection", "save_collection"}):
                fail(node, "IO001", "pass persistence method to await run.io_bound")
    return sorted(set(violations))


def tracked_paths(root):
    if (root / ".git").exists():
        result = subprocess.check_output(["git", "ls-files", "-z"], cwd=root)
        return [p.decode("utf-8", "surrogateescape") for p in result.split(b"\0") if p]
    # Clean snapshot: walk source files without creating Git history or an index.
    generated_root_dirs = {"data", "debug", "logs", "dist", "build", "venv", ".venv", "node_modules"}
    generated_dirs = {"__pycache__", ".pytest_cache", ".mypy_cache", ".ruff_cache", ".git"}
    paths = []
    for current, dirs, names in os.walk(root):
        directory = Path(current)
        excluded = generated_dirs | (generated_root_dirs if directory == root else set())
        dirs[:] = [d for d in dirs if d not in excluded]
        paths.extend((directory / name).relative_to(root).as_posix() for name in names)
    return sorted(paths)


def main():
    root = Path(__file__).resolve().parents[1]
    paths = tracked_paths(root)
    failures = [f"{p}: DOC001: tracked plan/archive directory" for p in forbidden_paths(paths)]
    for p in paths:
        if p.endswith(".py") and p.startswith(("src/core/", "src/ui/", "src/services/scanner/")):
            failures.extend(check_source(p, (root / p).read_text(encoding="utf-8")))
    if failures:
        print("\n".join(failures))
        return 1
    print("Repository policy: CORE001 SCAN001 INV001 IO001 DOC001 passed")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
