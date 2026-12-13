from __future__ import annotations

import argparse
from dataclasses import replace
import json
import logging
import os
from pathlib import Path
import sys

from kass_canonical import Intent
from kass_contracts import AssignmentSource, load_repo_env
from kass_enricher.audit import (
    ConversationAuditReport,
    ConversationAuditTarget,
    OpenAIConversationAuditor,
    apply_audit_correction,
    fetch_audit_snapshots,
    load_audit_targets,
)
from kass_enricher.models import DEFAULT_INTENTS
from kass_enricher.openai_client import OpenAIConfig
from kass_enricher.postgres_repository import PostgresEnrichmentRepository
from kass_enricher.service import EnricherService


logger = logging.getLogger(__name__)


def _configure_logging(level_name: str) -> None:
    level = getattr(logging, level_name.upper(), logging.INFO)
    logging.basicConfig(
        level=level,
        stream=sys.stderr,
        format="%(asctime)s %(levelname)s [%(name)s] %(message)s",
        force=True,
    )
    if level > logging.DEBUG:
        logging.getLogger("httpx").setLevel(logging.WARNING)
        logging.getLogger("httpcore").setLevel(logging.WARNING)


def _render_text(reports: list[ConversationAuditReport], missing_ids: list[str]) -> str:
    lines: list[str] = []
    errors = sum(1 for r in reports if r.verdict == "demonstrable_error")
    preserved = sum(1 for r in reports if r.verdict == "preserved_supported")
    inconclusive = sum(1 for r in reports if r.verdict == "inconclusive")
    lines.append(
        f"Audit Summary: total={len(reports)} demonstrable_error={errors} "
        f"preserved_supported={preserved} inconclusive={inconclusive} missing={len(missing_ids)}"
    )
    if missing_ids:
        lines.append(f"Missing conversation IDs in DB: {', '.join(missing_ids)}")
    lines.append("")

    for r in reports:
        status_flags = [r.verdict.upper()]
        if r.reprocessed:
            status_flags.append("reprocessed")
        if r.applied:
            status_flags.append("applied")
        lines.append(
            f"[{','.join(status_flags)}] {r.conversation_id} ({r.project_id}) "
            f"| {r.recipient_name} ({r.recipient_profile_url or 'N/A'}) "
            f"| source={r.source_namespace or 'N/A'} types={','.join(r.message_types) or 'none'}"
        )
        if r.suspected_issue:
            lines.append(f"  Suspected: {r.suspected_issue}")
        lines.append(f"  Finding  : {r.specific_issue}")
        for f in r.findings:
            ev = f" msgs={','.join(f.evidence_message_ids)}" if f.evidence_message_ids else ""
            q = f" quotes={list(f.evidence_quotes)}" if f.evidence_quotes else ""
            lines.append(f"    - [{f.verdict}/{f.severity}] {f.category}: {f.summary}{ev}{q}")
        if r.proposed_correction.has_changes:
            lines.append(f"  Proposed : {json.dumps(r.proposed_correction.to_dict())}")
        lines.append("")
    return "\n".join(lines).rstrip()


def _render_markdown(reports: list[ConversationAuditReport], missing_ids: list[str]) -> str:
    errors = sum(1 for r in reports if r.verdict == "demonstrable_error")
    preserved = sum(1 for r in reports if r.verdict == "preserved_supported")
    inconclusive = sum(1 for r in reports if r.verdict == "inconclusive")
    lines = [
        "# Conversation Analysis Forensic Audit Report",
        "",
        f"- **Audited conversations:** {len(reports)}",
        f"- **Demonstrable errors:** {errors}",
        f"- **Preserved (supported by messages):** {preserved}",
        f"- **Inconclusive:** {inconclusive}",
    ]
    if missing_ids:
        lines.append(f"- **Missing in DB:** `{', '.join(missing_ids)}`")
    lines.extend(
        [
            "",
            "| Conversation ID | Recipient | Source | Suspected Issue | Verdict | Specific Issue | Proposed Fix |",
            "| --- | --- | --- | --- | --- | --- | --- |",
        ]
    )
    for r in reports:
        fix_str = (
            json.dumps(r.proposed_correction.to_dict()).replace("|", "/")
            if r.proposed_correction.has_changes
            else "Preserve existing"
        )
        lines.append(
            f"| `{r.conversation_id}` | {r.recipient_name.replace('|', '/')} | "
            f"`{r.source_namespace or 'N/A'}` ({','.join(r.message_types) or 'none'}) | "
            f"{(r.suspected_issue or '-').replace('|', '/')} | `{r.verdict}` | "
            f"{r.specific_issue.replace('|', '/')} | `{fix_str}` |"
        )
    return "\n".join(lines)


def render_audit_reports(
    reports: list[ConversationAuditReport],
    fmt: str,
    *,
    missing_ids: list[str] | None = None,
) -> str:
    missing = list(missing_ids or [])
    if fmt == "json":
        return json.dumps(
            {
                "missingConversationIds": missing,
                "reports": [r.to_dict() for r in reports],
            },
            indent=2,
        )
    if fmt == "markdown":
        return _render_markdown(reports, missing)
    return _render_text(reports, missing)


def main(argv: list[str] | None = None) -> int:
    load_repo_env()
    parser = argparse.ArgumentParser(
        description=(
            "Use OpenAI to verify conversation enrichments against original PostgreSQL messages, "
            "report specific demonstrable discrepancies, and optionally reprocess or apply human-locked fixes."
        )
    )
    parser.add_argument(
        "--database-url",
        default=os.environ.get(
            "DATABASE_URL", "postgresql://kass:kass@127.0.0.1:5432/kass_crm"
        ),
        help="PostgreSQL connection URL (default: $DATABASE_URL)",
    )
    parser.add_argument(
        "--conversation-id",
        action="append",
        default=[],
        help="Target conversation UUID to audit (repeatable)",
    )
    parser.add_argument(
        "--issue",
        action="append",
        default=[],
        help="Target 'conv_id=suspected issue' annotation (repeatable)",
    )
    parser.add_argument(
        "--input-file",
        type=Path,
        default=None,
        help="Optional Markdown table, CSV, JSON, or text file listing conversation IDs and suspected issues",
    )
    parser.add_argument(
        "--project",
        default="",
        help="Optional project_id filter used in --auto-detect mode",
    )
    parser.add_argument(
        "--limit",
        type=int,
        default=25,
        help="Max suspect conversations to auto-detect when no explicit targets are given (default: 25)",
    )
    parser.add_argument(
        "--reprocess",
        action="store_true",
        help="Re-run EnricherService.enrich_conversation() before auditing each target",
    )
    parser.add_argument(
        "--apply-fixes",
        action="store_true",
        help="Apply demonstrable OpenAI-verified corrections to PostgreSQL marked assignment_source='human'",
    )
    parser.add_argument(
        "--workers",
        type=int,
        default=4,
        help="Concurrent OpenAI audit requests (default: 4)",
    )
    parser.add_argument(
        "--format",
        choices=("text", "markdown", "json"),
        default="text",
        help="Output format: text (default), markdown, or json",
    )
    parser.add_argument(
        "--output",
        type=Path,
        default=None,
        help="Optional output file path instead of stdout",
    )
    parser.add_argument(
        "--offline",
        action="store_true",
        help="Run deterministic DB checks only without calling OpenAI",
    )
    parser.add_argument(
        "--log-level",
        default=os.environ.get("LOG_LEVEL", "INFO"),
        choices=("DEBUG", "INFO", "WARNING", "ERROR"),
        help="Logging verbosity on stderr (default: $LOG_LEVEL or INFO)",
    )
    args = parser.parse_args(argv)
    _configure_logging(args.log_level)

    cfg = OpenAIConfig.from_env()
    if not args.offline and not cfg.enabled:
        print(
            "Error: OPENAI_API_KEY is not configured. Set OPENAI_API_KEY in .env (or shell), or pass --offline.",
            file=sys.stderr,
        )
        return 1

    repo = PostgresEnrichmentRepository(args.database_url)
    repo.ensure_schema()

    targets = load_audit_targets(
        conversation_ids=args.conversation_id,
        issue_overrides=args.issue,
        input_file=args.input_file,
    )
    if targets:
        logger.info("Loaded %d explicit target conversation(s) for audit.", len(targets))
    else:
        logger.info("No explicit targets supplied; scanning PostgreSQL for heuristic suspects (limit=%d).", args.limit)

    snapshots, missing_ids = fetch_audit_snapshots(
        repo,
        targets=targets or None,
        project_id=args.project.strip() or None,
        auto_detect_limit=args.limit,
    )
    if not snapshots:
        print("No matching conversations found to audit.", file=sys.stderr)
        return 1 if missing_ids else 0

    reprocessed_ids: set[str] = set()
    if args.reprocess:
        logger.info("Re-processing %d target conversation(s) prior to OpenAI audit...", len(snapshots))
        enricher = EnricherService.from_env(repo)
        try:
            enabled_intents = repo.list_enabled_intents()
            for idx, snap in enumerate(snapshots, start=1):
                enricher.enrich_conversation(snap.ctx, enabled_intents=enabled_intents)
                reprocessed_ids.add(snap.ctx.conversation_id)
                logger.info(
                    "Re-processed %d/%d (%s)",
                    idx,
                    len(snapshots),
                    snap.ctx.conversation_id,
                )
        finally:
            if enricher.openai_analyzer is not None:
                enricher.openai_analyzer.close()
        refreshed_targets = [
            ConversationAuditTarget(s.ctx.conversation_id, s.suspected_issue) for s in snapshots
        ]
        snapshots, more_missing = fetch_audit_snapshots(repo, targets=refreshed_targets)
        missing_ids.extend(more_missing)

    default_intent_objs = [
        Intent(id=iid, name=iname, description=idesc, enabled=True)
        for iid, iname, idesc in DEFAULT_INTENTS
    ]
    try:
        enabled_intents = repo.list_enabled_intents() or default_intent_objs
    except Exception:
        enabled_intents = default_intent_objs

    auditor = OpenAIConversationAuditor(cfg)
    try:
        reports = auditor.audit_many(
            snapshots,
            allowed_intents=enabled_intents,
            use_openai=not args.offline,
            workers=max(1, args.workers),
        )
    finally:
        auditor.close()

    snap_by_id = {s.ctx.conversation_id: s for s in snapshots}
    final_reports: list[ConversationAuditReport] = []
    for rep in reports:
        was_reproc = rep.conversation_id in reprocessed_ids
        did_apply = False
        if args.apply_fixes:
            did_apply = apply_audit_correction(
                repo,
                snap_by_id[rep.conversation_id],
                rep,
                source=AssignmentSource.HUMAN,
            )
        final_reports.append(replace(rep, reprocessed=was_reproc, applied=did_apply))

    rendered = render_audit_reports(final_reports, args.format, missing_ids=missing_ids)
    if args.output is not None:
        args.output.parent.mkdir(parents=True, exist_ok=True)
        args.output.write_text(rendered + "\n", encoding="utf-8")
        print(f"Wrote {len(final_reports)} audit report(s) to {args.output}")
    else:
        print(rendered)
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
