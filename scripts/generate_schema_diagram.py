#!/usr/bin/env python3
"""Parse PostgreSQL DDL files and render a schema ER diagram PNG via Graphviz."""

from __future__ import annotations

import argparse
from dataclasses import dataclass, field
from html import escape
from pathlib import Path
import re
import shutil
import subprocess
import sys


REPO_ROOT = Path(__file__).resolve().parent.parent
DEFAULT_INPUT = REPO_ROOT / "infra" / "db"
DEFAULT_OUTPUT = REPO_ROOT / "documentation" / "schema-diagram.png"

SCHEMA_PALETTE: dict[str, tuple[str, str, str]] = {
    # schema -> (cluster_bg, header_bg, border_color)
    "collector": ("#FFFBEB", "#D97706", "#F59E0B"),
    "ingestor": ("#ECFEFF", "#0E7490", "#06B6D4"),
    "canonical": ("#EFF6FF", "#1D4ED8", "#3B82F6"),
    "enrichment": ("#F5F3FF", "#6D28D9", "#8B5CF6"),
    "publishing": ("#ECFDF5", "#047857", "#10B981"),
    "public": ("#F8FAFC", "#334155", "#64748B"),
}


@dataclass
class ColumnDef:
    name: str
    data_type: str
    nullable: bool = True
    is_pk: bool = False
    fk_target: tuple[str, str] | None = None  # (target_table_fqn, target_col)


@dataclass
class TableDef:
    schema: str
    name: str
    columns: list[ColumnDef] = field(default_factory=list)

    @property
    def fqn(self) -> str:
        return f"{self.schema}.{self.name}"


def strip_sql_comments(sql: str) -> str:
    sql = re.sub(r"/\*.*?\*/", "", sql, flags=re.DOTALL)
    sql = re.sub(r"--[^\n]*", "", sql)
    return sql


def split_top_level_commas(body: str) -> list[str]:
    parts: list[str] = []
    current: list[str] = []
    depth = 0
    in_single_quote = False

    for ch in body:
        if ch == "'" and not in_single_quote:
            in_single_quote = True
        elif ch == "'" and in_single_quote:
            in_single_quote = False
        elif not in_single_quote:
            if ch == "(":
                depth += 1
            elif ch == ")":
                depth = max(0, depth - 1)
            elif ch == "," and depth == 0:
                item = "".join(current).strip()
                if item:
                    parts.append(item)
                current = []
                continue
        current.append(ch)

    tail = "".join(current).strip()
    if tail:
        parts.append(tail)
    return parts


def find_matching_paren(text: str, open_idx: int) -> int:
    depth = 0
    in_single_quote = False
    for idx in range(open_idx, len(text)):
        ch = text[idx]
        if ch == "'":
            in_single_quote = not in_single_quote
        elif not in_single_quote:
            if ch == "(":
                depth += 1
            elif ch == ")":
                depth -= 1
                if depth == 0:
                    return idx
    raise ValueError("Unmatched '(' in CREATE TABLE statement")


def parse_sql_files(sql_paths: list[Path]) -> dict[str, TableDef]:
    tables: dict[str, TableDef] = {}
    create_re = re.compile(
        r"CREATE\s+TABLE\s+(?:IF\s+NOT\s+EXISTS\s+)?(?:([A-Za-z_][A-Za-z0-9_]*)\.)?([A-Za-z_][A-Za-z0-9_]*)\s*\(",
        re.IGNORECASE,
    )

    for sql_path in sql_paths:
        content = strip_sql_comments(sql_path.read_text(encoding="utf-8"))
        pos = 0
        while True:
            match = create_re.search(content, pos)
            if not match:
                break

            schema = (match.group(1) or "public").lower()
            table_name = match.group(2).lower()
            open_paren = match.end() - 1
            close_paren = find_matching_paren(content, open_paren)
            body = content[open_paren + 1 : close_paren]
            pos = close_paren + 1

            table = tables.setdefault(f"{schema}.{table_name}", TableDef(schema, table_name))
            pk_cols: set[str] = set()
            fk_map: dict[str, tuple[str, str]] = {}

            for item in split_top_level_commas(body):
                normalized = " ".join(item.split())

                pk_match = re.match(
                    r"^(?:CONSTRAINT\s+\S+\s+)?PRIMARY\s+KEY\s*\(([^)]+)\)",
                    normalized,
                    re.IGNORECASE,
                )
                if pk_match:
                    for col in pk_match.group(1).split(","):
                        pk_cols.add(col.strip().strip('"').lower())
                    continue

                fk_match = re.match(
                    r"^(?:CONSTRAINT\s+\S+\s+)?FOREIGN\s+KEY\s*\(([^)]+)\)\s+REFERENCES\s+(?:([A-Za-z_][A-Za-z0-9_]*)\.)?([A-Za-z_][A-Za-z0-9_]*)\s*\(([^)]+)\)",
                    normalized,
                    re.IGNORECASE,
                )
                if fk_match:
                    src_col = fk_match.group(1).strip().strip('"').lower()
                    ref_schema = (fk_match.group(2) or "public").lower()
                    ref_table = fk_match.group(3).lower()
                    ref_col = fk_match.group(4).strip().strip('"').lower()
                    fk_map[src_col] = (f"{ref_schema}.{ref_table}", ref_col)
                    continue

                if re.match(r"^(?:CONSTRAINT|UNIQUE|CHECK|EXCLUDE)\b", normalized, re.IGNORECASE):
                    continue

                col_match = re.match(r'^"?([A-Za-z_][A-Za-z0-9_]*)"?\s+(.*)$', normalized)
                if not col_match:
                    continue

                col_name = col_match.group(1).lower()
                rest = col_match.group(2)

                ref_match = re.search(
                    r"\bREFERENCES\s+(?:([A-Za-z_][A-Za-z0-9_]*)\.)?([A-Za-z_][A-Za-z0-9_]*)\s*\(([^)]+)\)",
                    rest,
                    re.IGNORECASE,
                )
                fk_target: tuple[str, str] | None = None
                if ref_match:
                    ref_schema = (ref_match.group(1) or "public").lower()
                    ref_table = ref_match.group(2).lower()
                    ref_col = ref_match.group(3).strip().strip('"').lower()
                    fk_target = (f"{ref_schema}.{ref_table}", ref_col)

                is_pk = bool(re.search(r"\bPRIMARY\s+KEY\b", rest, re.IGNORECASE))
                is_not_null = is_pk or bool(re.search(r"\bNOT\s+NULL\b", rest, re.IGNORECASE))

                type_part = re.split(
                    r"\b(?:NOT\s+NULL|NULL|PRIMARY\s+KEY|REFERENCES|DEFAULT|UNIQUE|CHECK)\b",
                    rest,
                    maxsplit=1,
                    flags=re.IGNORECASE,
                )[0].strip()

                table.columns.append(
                    ColumnDef(
                        name=col_name,
                        data_type=type_part or "TEXT",
                        nullable=not is_not_null,
                        is_pk=is_pk,
                        fk_target=fk_target,
                    )
                )

            for col in table.columns:
                if col.name in pk_cols:
                    col.is_pk = True
                    col.nullable = False
                if col.name in fk_map and col.fk_target is None:
                    col.fk_target = fk_map[col.name]

    return tables


def node_id(fqn: str) -> str:
    return f"tbl_{fqn.replace('.', '_')}"


def build_dot(tables: dict[str, TableDef]) -> str:
    by_schema: dict[str, list[TableDef]] = {}
    for table in tables.values():
        by_schema.setdefault(table.schema, []).append(table)

    lines: list[str] = [
        "digraph schema_erd {",
        '  graph [rankdir=LR, splines=true, pad="0.4", nodesep="0.45", ranksep="1.0", dpi=180, fontname="Helvetica", bgcolor="white", label="Kass Project — PostgreSQL Schema Diagram (* = NOT NULL)", labelloc="t", fontsize=18];',
        '  node [shape=plaintext, fontname="Helvetica"];',
        '  edge [fontname="Helvetica", fontsize=9, color="#475569", arrowsize=0.8];',
    ]

    for schema, schema_tables in by_schema.items():
        bg, header_bg, border = SCHEMA_PALETTE.get(schema, SCHEMA_PALETTE["public"])
        lines.append(f'  subgraph cluster_{schema} {{')
        lines.append(f'    label="schema: {escape(schema)}";')
        lines.append(f'    style="rounded,filled";')
        lines.append(f'    color="{border}";')
        lines.append(f'    fillcolor="{bg}";')
        lines.append('    fontsize=13;')
        lines.append('    margin=16;')

        for table in schema_tables:
            nid = node_id(table.fqn)
            row_lines = [
                f'<TABLE BORDER="1" CELLBORDER="0" CELLSPACING="0" CELLPADDING="6" COLOR="{border}" BGCOLOR="white">',
                f'  <TR><TD COLSPAN="3" BGCOLOR="{header_bg}" ALIGN="LEFT"><FONT COLOR="white"><B>{escape(table.fqn)}</B></FONT></TD></TR>',
            ]
            for col in table.columns:
                badges: list[str] = []
                if col.is_pk:
                    badges.append("PK")
                if col.fk_target is not None:
                    badges.append("FK")
                badge_text = ",".join(badges)
                badge_cell = (
                    f'<FONT COLOR="#B45309"><B>{badge_text}</B></FONT>'
                    if badge_text
                    else ""
                )
                null_marker = "" if col.nullable else " *"
                port = escape(col.name)
                row_lines.append(
                    f'  <TR>'
                    f'<TD ALIGN="LEFT" WIDTH="38" PORT="{port}">{badge_cell}</TD>'
                    f'<TD ALIGN="LEFT"><B>{escape(col.name)}</B></TD>'
                    f'<TD ALIGN="RIGHT" PORT="{port}_r"><FONT COLOR="#475569">{escape(col.data_type)}{null_marker}</FONT></TD>'
                    f'</TR>'
                )
            row_lines.append("</TABLE>")
            label_html = "\n      ".join(row_lines)
            lines.append(f"    {nid} [label=<\n      {label_html}\n    >];")

        lines.append("  }")

    # Foreign-key edges
    for table in tables.values():
        src_nid = node_id(table.fqn)
        for col in table.columns:
            if col.fk_target is None:
                continue
            target_fqn, target_col = col.fk_target
            if target_fqn not in tables:
                continue
            dst_nid = node_id(target_fqn)
            lines.append(
                f'  {src_nid}:"{col.name}_r":e -> {dst_nid}:"{target_col}":w '
                f'[label="{escape(col.name)} → {escape(target_col)}"];'
            )

    lines.append("}")
    return "\n".join(lines)


def collect_sql_paths(input_path: Path) -> list[Path]:
    if input_path.is_file():
        return [input_path]
    if input_path.is_dir():
        files = sorted(input_path.glob("*.sql"))
        if not files:
            raise FileNotFoundError(f"No .sql files found in {input_path}")
        return files
    raise FileNotFoundError(f"Input path does not exist: {input_path}")


def main() -> int:
    parser = argparse.ArgumentParser(
        description="Generate a PNG schema ER diagram from PostgreSQL .sql DDL files."
    )
    parser.add_argument(
        "--input",
        type=Path,
        default=DEFAULT_INPUT,
        help=f"SQL file or directory of .sql files (default: {DEFAULT_INPUT})",
    )
    parser.add_argument(
        "--output",
        type=Path,
        default=DEFAULT_OUTPUT,
        help=f"Output PNG path (default: {DEFAULT_OUTPUT})",
    )
    parser.add_argument(
        "--dot-out",
        type=Path,
        default=None,
        help="Optional path to also write the intermediate Graphviz .dot file",
    )
    args = parser.parse_args()

    dot_bin = shutil.which("dot")
    if dot_bin is None:
        print(
            "Error: Graphviz 'dot' executable not found on PATH.\n"
            "Install Graphviz first:\n"
            "  macOS   : brew install graphviz\n"
            "  Windows : winget install Graphviz.Graphviz\n"
            "  Ubuntu  : sudo apt-get install graphviz",
            file=sys.stderr,
        )
        return 1

    sql_paths = collect_sql_paths(args.input)
    tables = parse_sql_files(sql_paths)
    if not tables:
        print(f"Error: No CREATE TABLE statements found in {args.input}", file=sys.stderr)
        return 1

    dot_source = build_dot(tables)

    if args.dot_out is not None:
        args.dot_out.parent.mkdir(parents=True, exist_ok=True)
        args.dot_out.write_text(dot_source, encoding="utf-8")

    args.output.parent.mkdir(parents=True, exist_ok=True)
    proc = subprocess.run(
        [dot_bin, "-Tpng", "-o", str(args.output)],
        input=dot_source,
        text=True,
        capture_output=True,
        check=False,
    )
    if proc.returncode != 0:
        print(f"Error running dot:\n{proc.stderr}", file=sys.stderr)
        return proc.returncode

    print(
        f"Generated {args.output} ({len(tables)} tables from {len(sql_paths)} SQL file(s))."
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
