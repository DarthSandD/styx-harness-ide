"""Repo-map: ranked symbol outline within a token budget.

The Aider mechanism, reimplemented with the standard library: parse
definitions and references across the workspace, build a file graph
where an edge from file A to file B means A references a symbol B
defines, rank files with PageRank, then render the highest-ranked
files and their key symbols until the token budget is spent. The map
gives the model the shape of a large repo for about a thousand
tokens instead of whole files.

Python definitions come from the ast module (exact). Other languages
use conservative regexes for common declaration forms; a missed
definition only lowers a file's rank, it never invents one. No
tree-sitter dependency: the core stays stdlib-only so the npm
packaging route (Node wrapper spawning bundled Python) keeps working
with no native builds.
"""

from __future__ import annotations

import ast
import os
import re
from collections import defaultdict

SKIP_DIRS = {
    ".git", ".hg", ".svn", "node_modules", "__pycache__", ".venv",
    "venv", "dist", "build", ".tox", ".mypy_cache", ".pytest_cache",
    "target", ".next", "coverage", ".styx",
}
SOURCE_EXTENSIONS = {
    ".py", ".js", ".jsx", ".ts", ".tsx", ".java", ".c", ".h", ".cpp",
    ".cc", ".hpp", ".cs", ".go", ".rs", ".rb", ".php", ".swift", ".kt",
    ".kts", ".scala", ".sh", ".md",
}
MAX_FILE_BYTES = 400000
MAX_FILES = 5000

_IDENT_RE = re.compile(r"[A-Za-z_][A-Za-z0-9_]{2,}")
_GENERIC_DEF_RES = [
    re.compile(r"^\s*(?:export\s+)?(?:async\s+)?function\s+([A-Za-z_$][\w$]*)", re.M),
    re.compile(r"^\s*(?:export\s+)?(?:abstract\s+)?class\s+([A-Za-z_$][\w$]*)", re.M),
    re.compile(r"^\s*(?:export\s+)?(?:const|let|var)\s+([A-Za-z_$][\w$]*)\s*=\s*(?:async\s*)?\(", re.M),
    re.compile(r"^\s*(?:public|private|protected|static|final|\s)+[\w<>\[\]]+\s+([A-Za-z_]\w*)\s*\(", re.M),
    re.compile(r"^\s*func\s+(?:\([^)]*\)\s*)?([A-Za-z_]\w*)\s*\(", re.M),
    re.compile(r"^\s*(?:pub\s+)?fn\s+([A-Za-z_]\w*)\s*[<(]", re.M),
    re.compile(r"^\s*def\s+([A-Za-z_]\w*)", re.M),
    re.compile(r"^#{1,3}\s+(.+)$", re.M),
]


def estimate_tokens(text: str) -> int:
    """Cheap, stable token estimate: about 4 chars per token.

    Used for budgets and the context inspector. It is an estimate,
    labelled as one wherever it is shown; provider usage numbers
    remain the source of truth for billing.
    """
    if not text:
        return 0
    return max(1, (len(text) + 3) // 4)


def _python_definitions(text: str) -> list[tuple[str, str]]:
    """(name, signature line) for top-level and method definitions."""
    try:
        tree = ast.parse(text)
    except SyntaxError:
        return []
    definitions = []
    for node in tree.body:
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            args = ", ".join(arg.arg for arg in node.args.args)
            definitions.append((node.name, "def %s(%s)" % (node.name, args)))
        elif isinstance(node, ast.ClassDef):
            definitions.append((node.name, "class %s" % node.name))
            for child in node.body:
                if isinstance(child, (ast.FunctionDef, ast.AsyncFunctionDef)):
                    definitions.append(
                        (child.name, "  def %s(...)" % child.name))
    return definitions


def _generic_definitions(text: str, extension: str) -> list[tuple[str, str]]:
    definitions = []
    seen = set()
    for pattern in _GENERIC_DEF_RES:
        for match in pattern.finditer(text):
            name = match.group(1).strip()
            if name and name not in seen:
                seen.add(name)
                line = match.group(0).strip().splitlines()[0][:100]
                definitions.append((name, line))
    return definitions


def scan_workspace(workspace: str) -> dict:
    """Return {relative path: {definitions, references, size}}."""
    workspace = os.path.abspath(os.path.expanduser(str(workspace)))
    files: dict[str, dict] = {}
    for dirpath, dirnames, filenames in os.walk(workspace):
        dirnames[:] = sorted(d for d in dirnames
                             if d not in SKIP_DIRS and not d.startswith("."))
        for filename in sorted(filenames):
            extension = os.path.splitext(filename)[1].lower()
            if extension not in SOURCE_EXTENSIONS:
                continue
            full = os.path.join(dirpath, filename)
            try:
                if os.path.getsize(full) > MAX_FILE_BYTES:
                    continue
                with open(full, "r", encoding="utf-8",
                          errors="replace") as handle:
                    text = handle.read()
            except OSError:
                continue
            rel = os.path.relpath(full, workspace)
            if extension == ".py":
                definitions = _python_definitions(text)
            else:
                definitions = _generic_definitions(text, extension)
            defined_names = {name for name, _sig in definitions}
            references = {ident for ident in _IDENT_RE.findall(text)
                          if ident not in defined_names}
            files[rel] = {
                "definitions": definitions,
                "references": references,
                "size": len(text),
            }
            if len(files) >= MAX_FILES:
                return files
    return files


def pagerank(graph: dict[str, dict[str, float]], damping: float = 0.85,
             iterations: int = 50) -> dict[str, float]:
    """Weighted PageRank over the file reference graph."""
    nodes = sorted(graph)
    if not nodes:
        return {}
    rank = {node: 1.0 / len(nodes) for node in nodes}
    out_weight = {node: sum(graph[node].values()) for node in nodes}
    for _ in range(iterations):
        new_rank = {node: (1.0 - damping) / len(nodes) for node in nodes}
        dangling = sum(rank[node] for node in nodes if out_weight[node] == 0)
        for node in nodes:
            new_rank[node] += damping * dangling / len(nodes)
        for source in nodes:
            if out_weight[source] == 0:
                continue
            for target, weight in graph[source].items():
                new_rank[target] += damping * rank[source] * weight / out_weight[source]
        delta = sum(abs(new_rank[node] - rank[node]) for node in nodes)
        rank = new_rank
        if delta < 1e-9:
            break
    return rank


def build_graph(files: dict) -> dict[str, dict[str, float]]:
    """Edge A -> B weighted by how many of B's symbols A references."""
    definers: dict[str, set[str]] = defaultdict(set)
    for path, info in files.items():
        for name, _sig in info["definitions"]:
            definers[name].add(path)
    graph: dict[str, dict[str, float]] = {path: {} for path in files}
    for path, info in files.items():
        weights: dict[str, float] = defaultdict(float)
        for reference in info["references"]:
            targets = definers.get(reference)
            if not targets:
                continue
            # A symbol defined in many files is a weak signal; split
            # the vote so common names do not dominate the ranking.
            share = 1.0 / len(targets)
            for target in targets:
                if target != path:
                    weights[target] += share
        graph[path] = dict(weights)
    return graph


def render_repo_map(workspace: str, token_budget: int = 1024,
                    focus_paths: list[str] | None = None) -> dict:
    """Render the ranked outline within the token budget.

    Returns {text, tokens, files_total, files_shown, ranked} where
    ranked is [(path, score)] for every scanned file. Focus paths
    (files the task mentions) get a rank boost, Aider style.
    """
    files = scan_workspace(workspace)
    if not files:
        return {"text": "", "tokens": 0, "files_total": 0,
                "files_shown": 0, "ranked": []}
    graph = build_graph(files)
    scores = pagerank(graph)
    focus = {os.path.normpath(p) for p in (focus_paths or [])}
    for path in scores:
        if os.path.normpath(path) in focus:
            scores[path] *= 4.0
        # Files defining many symbols carry more map value.
        scores[path] *= 1.0 + min(len(files[path]["definitions"]), 20) / 40.0
    ranked = sorted(scores.items(), key=lambda item: (-item[1], item[0]))

    header = ("Repository map: %d source files scanned, ranked by "
              "reference graph. Definitions only; read a file before "
              "editing it." % len(files))
    lines = [header]
    used = estimate_tokens(header)
    shown = 0
    for path, _score in ranked:
        definitions = files[path]["definitions"]
        if not definitions:
            continue
        block_lines = [path]
        for _name, signature in definitions[:12]:
            block_lines.append("  " + signature)
        if len(definitions) > 12:
            block_lines.append("  ... %d more" % (len(definitions) - 12))
        block = "\n".join(block_lines)
        cost = estimate_tokens(block) + 1
        if used + cost > token_budget:
            # Try a one-line entry for this file before giving up on
            # the rest; smaller files later may still fit.
            short = "%s (%d definitions)" % (path, len(definitions))
            if used + estimate_tokens(short) + 1 <= token_budget:
                lines.append(short)
                used += estimate_tokens(short) + 1
                shown += 1
            continue
        lines.append(block)
        used += cost
        shown += 1
    text = "\n".join(lines)
    return {"text": text, "tokens": estimate_tokens(text),
            "files_total": len(files), "files_shown": shown,
            "ranked": ranked}
