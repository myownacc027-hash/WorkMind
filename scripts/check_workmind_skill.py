"""Offline guard for WorkMind retrieval skill. Never imports the app or opens a DB."""
from __future__ import annotations

import argparse
import ast
import hashlib
import json
import re
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
SKILL = Path("skills/workmind-retrieval")
LOCK = Path("skills/workmind-retrieval.contract.json")
SERVER = Path("apps/mcp_server/server.py")
CONTRACT = SKILL / "references/mcp-contract.md"
SOURCE_DIRS = ("apps/mcp_server", "packages/search", "packages/knowledge")
SOURCE_FILES = (
    "packages/common/config.py", "packages/database/models.py",
    "packages/database/session.py", "packages/security/redaction.py",
    "packages/storage.py", "packages/processing/embeddings.py", "pyproject.toml",
)


def require(condition, message):
    if not condition:
        raise ValueError(message)


def blob_id(path: Path) -> str:
    data = path.read_bytes().replace(b"\r\n", b"\n")
    # Git blob ID of normalized source text; stable across CRLF/LF checkouts.
    return hashlib.sha1(f"blob {len(data)}\0".encode("ascii") + data).hexdigest()


def tool_signatures(root: Path) -> dict:
    result = {}
    tree = ast.parse((root / SERVER).read_text(encoding="utf-8"))
    for node in tree.body:
        if not isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            continue
        decorators = [d for d in node.decorator_list
                      if isinstance(d, ast.Call) and isinstance(d.func, ast.Attribute)
                      and d.func.attr == "tool" and isinstance(d.func.value, ast.Name)
                      and d.func.value.id == "mcp"]
        if not decorators:
            continue
        require(len(decorators) == 1 and not decorators[0].args and not decorators[0].keywords,
                f"Unsupported MCP registration for {node.name}; review guard")
        require(node.name not in result, f"Duplicate MCP tool {node.name}")
        args = node.args
        require(not (args.posonlyargs or args.vararg or args.kwarg),
                f"Unsupported signature shape for {node.name}; review guard")
        parameters = {}
        defaults = [None] * (len(args.args) - len(args.defaults)) + args.defaults
        for param, default in zip(args.args + args.kwonlyargs, defaults + args.kw_defaults, strict=True):
            value = {"required": default is None}
            if default is not None:
                value["default"] = ast.literal_eval(default)
            parameters[param.arg] = value
        result[node.name] = parameters
    require(bool(result), "No registered MCP tools found; review registration")
    return result


def documented_signatures(root: Path) -> dict:
    result = {}
    for line in (root / CONTRACT).read_text(encoding="utf-8").splitlines():
        match = re.match(r"^\|\s*`([a-z][a-z0-9_]*)`\s*\|\s*(.*?)\s*\|", line)
        if not match:
            continue
        name, fields = match.groups()
        require(name not in result, f"Duplicate documented tool {name}")
        params = {}
        for item in re.findall(r"`([^`]+)`", fields):
            arg, sep, default = item.partition("=")
            require(re.fullmatch(r"[a-z][a-z0-9_]*", arg) is not None and arg not in params,
                    f"Invalid documented argument {name}.{arg}")
            params[arg] = {"required": not sep}
            if sep:
                params[arg]["default"] = json.loads(default)
        result[name] = params
    return result


def snapshot(root: Path) -> dict:
    tools = tool_signatures(root)
    documented = documented_signatures(root)
    require(tools.keys() == documented.keys(),
            f"MCP tool inventory differs: missing={sorted(tools.keys()-documented.keys())}, "
            f"obsolete={sorted(documented.keys()-tools.keys())}")
    for name in tools:
        require(tools[name] == documented[name], f"MCP argument/default mismatch: {name}")
    source_paths = {Path(p) for p in SOURCE_FILES}
    for directory in SOURCE_DIRS:
        require((root / directory).is_dir(), f"Missing source directory {directory}")
        source_paths.update(p.relative_to(root) for p in (root / directory).rglob("*.py"))
    skill_paths = {p.relative_to(root) for p in (root / SKILL).rglob("*") if p.is_file()}
    require({SKILL / "SKILL.md", SKILL / "agents/openai.yaml", CONTRACT,
             SKILL / "references/workflows.md"} <= skill_paths, "Incomplete skill bundle")
    paths = sorted(source_paths | skill_paths, key=lambda p: p.as_posix())
    return {"format_version": 1, "tools": tools,
            "files": {path.as_posix(): blob_id(root / path) for path in paths}}


def refresh(root: Path, reason: str) -> None:
    require(bool(reason.strip()), "Explicit review reason required")
    lock = {**snapshot(root), "review": reason.strip()}
    (root / LOCK).write_text(json.dumps(lock, ensure_ascii=False, indent=2, sort_keys=True) + "\n",
                             encoding="utf-8", newline="\n")


def verify(root: Path) -> int:
    old = json.loads((root / LOCK).read_text(encoding="utf-8"))
    current = snapshot(root)
    require(isinstance(old.get("review"), str) and bool(old["review"].strip()),
            "Missing explicit skill review")
    changed = sorted(key for key in old.get("files", {}).keys() | current["files"].keys()
                     if old.get("files", {}).get(key) != current["files"].get(key))
    require({k: v for k, v in old.items() if k != "review"} == current,
            "WorkMind skill contract needs review. Changed files: " + ", ".join(changed) +
            ". Review the skill and actual MCP behavior; update references/workflows as needed, "
            "then run --refresh --reason with the review rationale. Never auto-refresh in CI.")
    return len(current["tools"])


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--refresh", action="store_true", help="Record a completed manual review")
    parser.add_argument("--reason", default="", help="Explain changes or why skill behavior is unchanged")
    args = parser.parse_args()
    if args.refresh:
        refresh(ROOT, args.reason)
    else:
        require(not args.reason, "--reason requires --refresh")
    print(f"WorkMind retrieval skill contract: PASS ({verify(ROOT)} tools)")


if __name__ == "__main__":
    main()
