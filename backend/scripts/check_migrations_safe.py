#!/usr/bin/env python3
"""Zero-downtime Django migration safety gate (zero-dependency Python AST analyzer).

Checks all apps/*/migrations/*.py files (skipping initial 0001_initial.py migrations)
for backward-incompatible or table-locking schema operations:
  - DeleteModel / RemoveField / RenameModel / RenameField (breaks rolling pods on N-1 code)
  - AddField with null=False (or omitted null) and no default= (table rewrite / NOT NULL error)
  - AlterField setting null=False on an existing column (full-table lock / existing NULLs fail)

Explicitly reviewed safe migrations can opt in per operation line with:
    # safe-migration: <reason>
"""

from __future__ import annotations

import ast
import sys
from dataclasses import dataclass
from pathlib import Path

DESTRUCTIVE_OPS = frozenset({"DeleteModel", "RemoveField", "RenameModel", "RenameField"})
OPT_IN_MARKER = "safe-migration:"


@dataclass(frozen=True)
class MigrationHazard:
    file_path: str
    line: int
    operation: str
    reason: str


def _call_name(node: ast.Call) -> str:
    if isinstance(node.func, ast.Attribute):
        return node.func.attr
    if isinstance(node.func, ast.Name):
        return node.func.id
    return ""


def _keyword_map(node: ast.Call) -> dict[str, ast.expr]:
    return {kw.arg: kw.value for kw in node.keywords if kw.arg}


def _is_const_bool(expr: ast.expr | None, expected: bool) -> bool:
    return isinstance(expr, ast.Constant) and expr.value is expected


def _line_has_opt_in(source_lines: list[str], start_line: int, end_line: int) -> bool:
    lo = max(1, start_line - 1)
    hi = min(len(source_lines), end_line)
    return any(OPT_IN_MARKER in source_lines[idx - 1] for idx in range(lo, hi + 1))


def inspect_migration_source(source: str, file_label: str) -> list[MigrationHazard]:
    """Analyze a single Django migration file source string and return detected hazards."""
    tree = ast.parse(source, filename=file_label)
    source_lines = source.splitlines()
    hazards: list[MigrationHazard] = []

    # Skip initial schema migrations (`initial = True`)
    for node in ast.walk(tree):
        if isinstance(node, ast.Assign):
            for target in node.targets:
                if (
                    isinstance(target, ast.Name)
                    and target.id == "initial"
                    and _is_const_bool(node.value, True)
                ):
                    return []

    for node in ast.walk(tree):
        if not isinstance(node, ast.Call):
            continue
        op_name = _call_name(node)
        if op_name not in DESTRUCTIVE_OPS and op_name not in {"AddField", "AlterField"}:
            continue

        start_line = getattr(node, "lineno", 1)
        end_line = getattr(node, "end_lineno", start_line)
        if _line_has_opt_in(source_lines, start_line, end_line):
            continue

        if op_name in DESTRUCTIVE_OPS:
            hazards.append(
                MigrationHazard(
                    file_path=file_label,
                    line=start_line,
                    operation=op_name,
                    reason=(
                        f"{op_name} breaks rolling N-1 containers during zero-downtime deploys. "
                        "Use expand-and-contract or annotate with '# safe-migration: <reason>'."
                    ),
                )
            )
        elif op_name == "AddField":
            kws = _keyword_map(node)
            field_call = kws.get("field")
            if isinstance(field_call, ast.Call):
                f_kws = _keyword_map(field_call)
                is_nullable = _is_const_bool(f_kws.get("null"), True)
                has_default = "default" in f_kws
                is_auto_now = _is_const_bool(f_kws.get("auto_now"), True) or _is_const_bool(
                    f_kws.get("auto_now_add"), True
                )
                field_type = _call_name(field_call)
                if field_type != "ManyToManyField" and not (is_nullable or has_default or is_auto_now):
                    hazards.append(
                        MigrationHazard(
                            file_path=file_label,
                            line=start_line,
                            operation="AddField",
                            reason=(
                                "Non-nullable AddField without default= risks locking or failing "
                                "on existing rows. Set null=True or default=..."
                            ),
                        )
                    )
        elif op_name == "AlterField":
            kws = _keyword_map(node)
            field_call = kws.get("field")
            if isinstance(field_call, ast.Call):
                f_kws = _keyword_map(field_call)
                if _is_const_bool(f_kws.get("null"), False):
                    hazards.append(
                        MigrationHazard(
                            file_path=file_label,
                            line=start_line,
                            operation="AlterField",
                            reason=(
                                "AlterField with explicit null=False can acquire an ACCESS EXCLUSIVE "
                                "lock on populated tables. Verify backfill and annotate with '# safe-migration: <reason>'."
                            ),
                        )
                    )

    return hazards


def scan_migrations_directory(apps_root: Path) -> tuple[int, list[MigrationHazard]]:
    """Scan all apps/*/migrations/*.py under apps_root and return (files_scanned, hazards)."""
    files_scanned = 0
    all_hazards: list[MigrationHazard] = []
    for mig_file in sorted(apps_root.glob("*/migrations/*.py")):
        if mig_file.name == "__init__.py":
            continue
        files_scanned += 1
        source = mig_file.read_text(encoding="utf-8")
        all_hazards.extend(inspect_migration_source(source, str(mig_file)))
    return files_scanned, all_hazards


def main(argv: list[str] | None = None) -> int:
    root = Path(argv[0]) if argv else Path(__file__).resolve().parent.parent / "apps"
    scanned, hazards = scan_migrations_directory(root)
    if hazards:
        print(f"FAIL: Found {len(hazards)} zero-downtime migration hazard(s) across {scanned} files:")
        for h in hazards:
            print(f"  - {h.file_path}:{h.line} [{h.operation}] {h.reason}")
        return 1
    print(f"OK: All {scanned} Django migration files passed zero-downtime safety checks.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
