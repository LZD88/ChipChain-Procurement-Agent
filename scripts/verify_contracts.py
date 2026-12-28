"""Check an explicitly selected set of four worktrees. No checkouts or network calls."""
from __future__ import annotations

import argparse
import json
from pathlib import Path
import re
import sys

# The chat consumer is the assistant's own web client. The lab is a reference,
# never a network dependency of online requests.
BINDINGS = {
    "chat.sse": ("agent", "agent"),
    "orders.http": ("erp", "agent"),
    "sandbox.files": ("lab", "agent"),
    "evaluation.http": ("agent", "center"),
    "release.http": ("agent", "center"),
    "diagnostics.http": ("agent", "center"),
}
VERSION = re.compile(r"[1-9][0-9]{0,5}\.(?:0|[1-9][0-9]{0,5})\.(?:0|[1-9][0-9]{0,5})")
HTTP = re.compile(r"(GET|POST|PUT|PATCH|DELETE) /api/[A-Za-z0-9_/{\}-]+")


def _unique(pairs):
    result = {}
    for key, value in pairs:
        if key in result:
            raise ValueError(f"重复的键 {key}")
        result[key] = value
    return result


def _read(role: str, directory: Path) -> dict:
    path = directory / "contracts" / "platform.json"
    manifest = json.loads(path.read_text(encoding="utf-8-sig"), object_pairs_hook=_unique)
    if not isinstance(manifest, dict) or type(manifest.get("format")) is not int or manifest["format"] != 1:
        raise ValueError("不支持的清单格式，需要 format=1")
    if manifest.get("repository") != role:
        raise ValueError(f"目录与仓库角色不一致，期望 {role}")
    for index, direction in enumerate(("provides", "requires")):
        expected = {name for name, pair in BINDINGS.items() if pair[index] == role}
        entries = manifest.get(direction)
        if not isinstance(entries, dict) or set(entries) != expected:
            raise ValueError(f"{direction} 应声明 {sorted(expected)}")
        for name, spec in entries.items():
            if not isinstance(spec, dict) or not VERSION.fullmatch(str(spec.get("version"))):
                raise ValueError(f"{name} 需要正式协议版本 major.minor.patch")
            for field in ("operations", "guarantees"):
                items = spec.get(field)
                if (not isinstance(items, list) or not items
                        or not all(isinstance(v, str) and v.strip() == v and v for v in items)
                        or len(items) != len(set(items))):
                    raise ValueError(f"{name}.{field} 需要非空、无重复的字符串列表")
            if name != "sandbox.files" and not all(HTTP.fullmatch(op) for op in spec["operations"]):
                raise ValueError(f"{name} 需要 HTTP 方法和 /api/ 路径")
    return manifest


def verify_contracts(agent: Path, erp: Path, center: Path, lab: Path) -> list[str]:
    """Return all incompatibilities; an empty list means the declared contracts match."""
    errors, manifests = [], {}
    for role, root in {"agent": agent, "erp": erp, "center": center, "lab": lab}.items():
        try:
            manifests[role] = _read(role, root)
        except (ValueError, OSError) as exc:
            errors.append(f"{role} ({root}): {exc}")
    for name, (provider, consumer) in BINDINGS.items():
        if provider not in manifests or consumer not in manifests:
            continue
        actual = manifests[provider]["provides"][name]
        needed = manifests[consumer]["requires"][name]
        prefix = f"{name} ({provider} → {consumer})"
        offered = tuple(map(int, actual["version"].split(".")))
        minimum = tuple(map(int, needed["version"].split(".")))
        if offered[0] != minimum[0] or offered < minimum:
            errors.append(f"{prefix} 提供 {actual['version']}，要求同主版本且至少 {needed['version']}")
        for field in ("operations", "guarantees"):
            for item in sorted(set(needed[field]) - set(actual[field])):
                errors.append(f"{prefix} 缺少 {field} 中的 {item}")
    return errors


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--agent", type=Path, default=Path(__file__).resolve().parents[1])
    for role in ("erp", "center", "lab"):
        parser.add_argument("--" + role, type=Path)
    args = parser.parse_args()
    parent = args.agent.resolve().parent
    erp = parent / "ChipSupply-Teaching-Platform"
    if not erp.is_dir():
        erp = parent / "ChipSupply-Procurement-Platform"
    issues = verify_contracts(args.agent, args.erp or erp, args.center or parent / "ChipSupply-Observability",
                              args.lab or parent / "DeepAgents-Backend-Lab")
    for issue in issues:
        print(issue, file=sys.stderr)
    if issues:
        return 1
    print(f"四仓的 {len(BINDINGS)} 项契约兼容。")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
