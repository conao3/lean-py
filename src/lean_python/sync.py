"""``lean-py sync``: check the Lean blocks of a package and generate their Python modules."""

import ast
import importlib
import json
import os
import pathlib
import re
import shutil
import subprocess
import sys
import tempfile

from lean_python import embed, models

LAKEFILE = """name = "lean-python-workspace"
defaultTargets = ["LeanPythonEmbed"]

[[lean_lib]]
name = "LeanPythonEmbed"

[[lean_lib]]
name = "LeanPythonModels"
"""

_LAKE_ERROR = re.compile(r"^(error|warning): (?:\./)*(LeanPython(?:Embed|Models)/[^:]+\.lean):(\d+):(\d+): (.*)$")


class SyncError(Exception):
    def __init__(self, msg, code=254):
        super().__init__(msg)
        self.code = code


def project_root(pkg_dir):
    p = pkg_dir.resolve()
    for d in [p, *p.parents]:
        if (d / "pyproject.toml").exists():
            return d
    return p.parent


def record_blocks(pkg_dir):
    """Imports every module of the package and returns the blocks their `lean(...)` calls define."""
    pkg_dir = pkg_dir.resolve()
    pkg = pkg_dir.name
    sys.path.insert(0, str(pkg_dir.parent))
    embed._recording = []
    errors = []
    try:
        for path in sorted(pkg_dir.rglob("*.py")):
            rel = path.relative_to(pkg_dir)
            if rel.parts[0] == "_lean" or "__pycache__" in rel.parts or rel.name == "__main__.py":
                continue
            parts = [pkg, *rel.with_suffix("").parts]
            if parts[-1] == "__init__":
                parts = parts[:-1]
            name = ".".join(parts)
            try:
                importlib.import_module(name)
            except Exception as e:  # noqa: BLE001
                errors.append(f"{name}: {type(e).__name__}: {e}")
        return list(embed._recording), errors
    finally:
        embed._recording = None


def resolve_use(block, use, by_name):
    q = use if ":" in use else f"{block.module}:{use}"
    b = by_name.get(q)
    if b is None:
        raise SyncError(f"{block.file}:{block.line}: lean block {block.name!r} uses unknown block {use!r}", 252)
    return b


def block_file(block, by_name):
    imports = list(block.imports)
    opens = []
    if block.models:
        for module in models.modules_source(list(block.models)):
            ns = models.dotted(models.models_namespace(module))
            imports.append(ns)
            opens.append(ns)
    for use in block.uses:
        other = resolve_use(block, use, by_name)
        ns = models.dotted(other.lean_module)
        imports.append(ns)
        opens.append(ns)
    ns = models.dotted(block.lean_module)
    head = "".join(f"import {i}\n" for i in dict.fromkeys(imports))
    head += f"\nnamespace {ns}\n"
    head += "".join(f"open {o}\n" for o in opens)
    head += "\n"
    return head, head + block.source + f"\n\nend {ns}\n"


def source_line(block):
    """The line of the Python file where the block's source string starts."""
    try:
        tree = ast.parse(pathlib.Path(block.file).read_text())
    except (OSError, SyntaxError, UnicodeError):
        return block.line
    for node in ast.walk(tree):
        if isinstance(node, ast.Call) and node.lineno <= block.line <= (node.end_lineno or node.lineno):
            args = [*node.args, *(k.value for k in node.keywords if k.arg == "source")]
            for a in args:
                if isinstance(a, ast.Constant) and a.value == block.source:
                    return a.lineno
    return block.line


def map_error(line, offsets):
    m = _LAKE_ERROR.match(line.strip())
    if not m:
        return None
    sev, path, ln, col, msg = m.groups()
    info = offsets.get(path)
    if info is None:
        return f"{path}:{ln}:{col}: {sev}: {msg}"
    block, head_lines, start = info
    k = int(ln) - head_lines
    if k < 1:
        return f"{block.file}:{block.line}: {sev}: (lean block {block.name}, Lean {ln}:{col}) {msg}"
    return f"{block.file}:{start + k - 1}: {sev}: (lean block {block.name}, Lean {k}:{col}) {msg}"


def lake_messages(output, offsets):
    """The messages of a Lake build mapped to the Python files, with their continuation lines."""
    out = []
    lines = output.splitlines()
    i = 0
    while i < len(lines):
        mapped = map_error(lines[i], offsets)
        i += 1
        if mapped is None:
            continue
        body = [mapped]
        while (
            i < len(lines)
            and lines[i].strip()
            and map_error(lines[i], offsets) is None
            and (
                lines[i].startswith(" ")
                or not re.match(r"^(✖|✔|⣿|trace:|info:|error:|warning:|Some required|- )", lines[i])
            )
        ):
            body.append(lines[i])
            i += 1
        out.append("\n".join(body))
    return out


def run_tool(cmd, *, cwd=None):
    try:
        return subprocess.run(
            cmd, cwd=cwd, capture_output=True, text=True, encoding="utf-8", errors="replace", check=False
        )
    except OSError as e:
        raise SyncError(f"could not run {cmd[0]}: {e.strerror}", 255) from None


def generated_diff(staged, current):
    expected = {p.name: p for p in staged.iterdir()}
    existing = {p.name: p for p in current.glob("*.py")}
    registry = current / "blocks.json"
    if registry.exists():
        existing[registry.name] = registry
    return [
        *[f"missing {name}" for name in sorted(expected.keys() - existing.keys())],
        *[f"unexpected {name}" for name in sorted(existing.keys() - expected.keys())],
        *[
            f"changed {name}"
            for name in sorted(expected.keys() & existing.keys())
            if not existing[name].is_file() or existing[name].read_bytes() != expected[name].read_bytes()
        ],
    ]


def install_generated(staged, current):
    if not current.exists():
        staged.rename(current)
        return
    backup = pathlib.Path(tempfile.mkdtemp(prefix=".lean-py-backup-", dir=current.parent))
    previous = backup / current.name
    try:
        current.rename(previous)
    except OSError:
        backup.rmdir()
        raise
    try:
        staged.rename(current)
    except OSError:
        try:
            previous.rename(current)
        except OSError:
            raise SyncError(f"could not replace {current}; the previous files are in {previous}", 255) from None
        backup.rmdir()
        raise
    shutil.rmtree(backup)


def sync_package(pkg_dir, cli=None, out=sys.stderr, *, check=False):
    pkg_dir = pathlib.Path(pkg_dir).resolve()
    if not (pkg_dir / "__init__.py").is_file():
        raise SyncError(f"not a Python package (missing __init__.py): {pkg_dir}", 252)
    out_dir = pkg_dir / "_lean"
    if out_dir.is_symlink() or (out_dir.exists() and not out_dir.is_dir()):
        raise SyncError(f"expected a generated directory, not a file or symlink: {out_dir}", 252)

    cli = cli or os.environ.get("LEAN_PYTHON_CLI") or shutil.which("lean-python")
    if cli is None:
        raise SyncError("the Lean CLI `lean-python` is not on PATH (set LEAN_PYTHON_CLI)", 255)
    version = run_tool([cli, "--generator-version"])
    if version.returncode != 0:
        detail = (version.stderr or version.stdout).strip()
        raise SyncError(f"could not query generator version from {cli} (exit {version.returncode}): {detail}", 255)
    gv = version.stdout.strip()
    if gv != embed.GENERATOR_VERSION:
        raise SyncError(f"{cli} generates version {gv}, this package expects {embed.GENERATOR_VERSION}", 255)

    blocks, import_errors = record_blocks(pkg_dir)
    if import_errors:
        details = "\n".join(import_errors)
        raise SyncError(f"could not import all modules of {pkg_dir.name}:\n{details}")
    by_name = {}
    by_stem = {}
    for b in blocks:
        if not isinstance(b.name, str) or not b.name or re.search(r"[./\\«»\x00-\x1f\x7f]", b.name):
            raise SyncError(f"{b.file}:{b.line}: invalid Lean block name {b.name!r}", 252)
        if b.qualname in by_name:
            raise SyncError(f"{b.file}:{b.line}: lean block {b.name!r} is defined twice in {b.module}", 252)
        if (other := by_stem.get(b.stem)) is not None:
            raise SyncError(
                f"{b.file}:{b.line}: Lean blocks {other.qualname!r} and {b.qualname!r} "
                f"generate the same module {b.stem!r}",
                252,
            )
        by_name[b.qualname] = b
        by_stem[b.stem] = b

    root = project_root(pkg_dir)
    ws = root / ".lean-python" / "workspace"
    for d in ("LeanPythonEmbed", "LeanPythonModels"):
        shutil.rmtree(ws / d, ignore_errors=True)
    ws.mkdir(parents=True, exist_ok=True)
    (ws / "lakefile.toml").write_text(LAKEFILE)

    model_modules = {}
    for b in blocks:
        if b.models:
            model_modules.update(models.modules_source(list(b.models)))
    offsets = {}
    for module, src in model_modules.items():
        p = ws / pathlib.Path(*models.models_namespace(module)).with_suffix(".lean")
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(src)
    for b in blocks:
        head, text = block_file(b, by_name)
        rel = pathlib.Path(*b.lean_module).with_suffix(".lean")
        p = ws / rel
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(text)
        offsets[str(rel)] = (b, head.count("\n"), source_line(b))
    (ws / "LeanPythonEmbed.lean").write_text(
        "".join(f"import {models.dotted(b.lean_module)}\n" for b in blocks) or "\n"
    )
    (ws / "LeanPythonModels.lean").write_text(
        "".join(f"import {models.dotted(models.models_namespace(m))}\n" for m in model_modules) or "\n"
    )

    r = run_tool(["lake", "build", "LeanPythonEmbed", "LeanPythonModels"], cwd=ws)
    failed = r.returncode != 0
    messages = lake_messages(r.stdout + r.stderr, offsets)
    for m in messages:
        if failed or ": warning:" in m.split("\n")[0]:
            print(f"lean-py: {m}", file=out)
    if failed:
        if not messages:
            print(r.stdout + r.stderr, file=out)
        raise SyncError("lake build failed", 254)

    with tempfile.TemporaryDirectory(prefix=".lean-py-", dir=pkg_dir) as staging:
        staged = pathlib.Path(staging) / "generated"
        staged.mkdir()
        generate_blocks(blocks, by_name, cli, ws, staged, out)
        if check:
            diff = generated_diff(staged, out_dir)
            if diff:
                details = "\n".join(diff)
                raise SyncError(f"generated files in {out_dir} are out of date; run `lean-py sync`:\n{details}")
        else:
            install_generated(staged, out_dir)
    result = "up to date" if check else "checked and generated"
    print(f"lean-py: {len(blocks)} blocks of {pkg_dir.name} {result}", file=out)


def generate_blocks(blocks, by_name, cli, ws, out_dir, out):
    jobs = []
    for b in blocks:
        type_modules = [
            {"namespace": ".".join(models.models_namespace(m)), "module": m, "adopt": True}
            for m in (models.modules_source(list(b.models)) if b.models else {})
        ]
        for use in b.uses:
            other = resolve_use(b, use, by_name)
            type_modules.append(
                {"namespace": ".".join(other.lean_module), "module": f"{other.top_package}._lean.{other.stem}"}
            )
        jobs.append(
            {
                "module": ".".join(b.lean_module),
                "namespace": ".".join(b.lean_module),
                "output_file": str(out_dir / f"{b.stem}.py"),
                "type_modules": type_modules,
            }
        )
    batch = ws / "batch.json"
    batch.write_text(json.dumps(jobs))
    r = run_tool(
        [
            cli,
            "module",
            "generate",
            "--batch",
            str(batch),
            "--search-path",
            str(ws / ".lake/build/lib/lean"),
            "--output",
            "json",
        ]
    )
    if r.returncode != 0:
        print(r.stderr + r.stdout, file=out)
        raise SyncError("lean-python module generate failed", r.returncode)
    try:
        summaries = json.loads(r.stdout)
        if not isinstance(summaries, list) or [s["module"] for s in summaries] != [j["module"] for j in jobs]:
            raise ValueError
    except (ValueError, KeyError, TypeError):
        raise SyncError("lean-python module generate returned an invalid batch summary", 255) from None
    for s in summaries:
        for sk in s.get("skipped", []):
            print(f"lean-py: skipped {sk['name']}: {sk['reason']}", file=out)
    for job in jobs:
        path = pathlib.Path(job["output_file"])
        if not path.is_file():
            raise SyncError(f"lean-python did not generate {path.name}", 255)
        try:
            compile(path.read_bytes(), path.name, "exec")
        except SyntaxError as e:
            raise SyncError(f"invalid generated Python: {path.name}:{e.lineno}: {e.msg}") from None
    (out_dir / "__init__.py").write_text('"""Python modules generated by `lean-py sync`. Do not edit."""\n')
    registry = {}
    for b in blocks:
        registry[b.qualname] = embed.block_key(b)
    (out_dir / "blocks.json").write_text(json.dumps(registry, indent=2, sort_keys=True) + "\n")
