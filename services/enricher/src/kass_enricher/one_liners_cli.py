from __future__ import annotations

import argparse
from collections import Counter
import csv
import io
import json
import logging
import os
from pathlib import Path
import sys

from kass_contracts import load_repo_env
from kass_enricher.one_liners import (
    ConversationOneLinerRecord,
    OpenAIOneLinerGenerator,
    fetch_conversations_for_one_liners,
)
from kass_enricher.openai_client import OpenAIConfig
from kass_enricher.postgres_repository import PostgresEnrichmentRepository


def sort_records(
    records: list[ConversationOneLinerRecord], sort_by: str
) -> list[ConversationOneLinerRecord]:
    if sort_by == "stale":
        return sorted(
            records,
            key=lambda r: (
                not r.stale_with_open_agenda,
                r.is_spam,
                -r.days_since_latest,
                r.recipient_name.lower(),
            ),
        )
    if sort_by == "oldest":
        return sorted(records, key=lambda r: (r.latest_message_date, r.initial_contact_date))
    return sorted(
        records,
        key=lambda r: (r.latest_message_date, r.initial_contact_date),
        reverse=True,
    )


def _render_markdown(records: list[ConversationOneLinerRecord]) -> str:
    total = len(records)
    spam_count = sum(1 for r in records if r.is_spam)
    stale_count = sum(1 for r in records if r.stale_with_open_agenda)
    intent_counts: Counter[str] = Counter()
    for r in records:
        if r.intents:
            for d in r.intents:
                label = f"{d.name} [{d.intent_id}]" if d.intent_id and d.name != d.intent_id else (d.name or d.intent_id)
                intent_counts[label] += 1
        elif r.intent_names:
            for name in r.intent_names:
                intent_counts[name] += 1
        else:
            intent_counts["Unclassified"] += 1

    lines = [
        "# LinkedIn Conversation Executive Report",
        "",
        f"- **Total conversations:** {total}",
        f"- **Actionable (non-spam):** {total - spam_count}",
        f"- **Flagged spam:** {spam_count}",
        f"- **Stale with open agenda:** {stale_count}",
        "- **By Intent:** "
        + ", ".join(f"{k}: {v}" for k, v in intent_counts.most_common()),
        "",
        "| Recipient | LinkedIn | Context | Initial | Latest | Action Owner | Action Status | Stale (Our Action) | Summary |",
        "| --- | --- | --- | --- | --- | --- | --- | --- | --- |",
    ]
    for r in records:
        link_cell = (
            f"[Profile]({r.recipient_linkedin_url})" if r.recipient_linkedin_url else "N/A"
        )
        stale_cell = (
            f"**Yes** ({r.open_agenda_note})" if r.stale_with_open_agenda else f"No ({r.open_agenda_note})"
        )
        summary_cell = r.summary.replace("|", "\\|")
        context_cell = r.context_label.replace("|", "/")
        lines.append(
            f"| {r.recipient_name.replace('|', '/')} | {link_cell} | {context_cell} | "
            f"{r.initial_contact_date} | {r.latest_message_date} | {r.action_owner} | {r.action_status} | "
            f"{stale_cell.replace('|', '/')} | {summary_cell} |"
        )
    return "\n".join(lines)


def render_records(records: list[ConversationOneLinerRecord], fmt: str) -> str:
    if fmt == "json":
        return json.dumps([r.to_dict() for r in records], indent=2)
    if fmt == "markdown":
        return _render_markdown(records)
    if fmt == "csv":
        buf = io.StringIO()
        writer = csv.writer(buf)
        writer.writerow(
            [
                "project_id",
                "conversation_id",
                "thread_external_id",
                "recipient_name",
                "recipient_linkedin_url",
                "recipient_person_id",
                "context",
                "intent_ids",
                "intents",
                "intent_descriptions",
                "intent_llm_descriptions",
                "intent_evidence",
                "events",
                "is_spam",
                "initial_contact_date",
                "initial_message_id",
                "latest_message_date",
                "latest_message_id",
                "days_since_latest",
                "last_message_from",
                "last_message_direction",
                "message_count",
                "action_owner",
                "action_status",
                "action_summary",
                "action_evidence_message_id",
                "stale_with_open_agenda",
                "open_agenda_note",
                "summary",
                "one_liner",
            ]
        )
        for r in records:
            writer.writerow(
                [
                    r.project_id,
                    r.conversation_id,
                    r.thread_external_id or "",
                    r.recipient_name,
                    r.recipient_linkedin_url or "",
                    r.recipient_person_id or "",
                    r.context_label,
                    ", ".join(r.intent_ids),
                    ", ".join(r.intent_names),
                    "; ".join(r.intent_descriptions),
                    "; ".join(r.intent_llm_descriptions),
                    "; ".join(r.intent_evidence),
                    ", ".join(r.event_names),
                    str(r.is_spam).lower(),
                    r.initial_contact_date,
                    r.initial_message_id or "",
                    r.latest_message_date,
                    r.latest_message_id or "",
                    r.days_since_latest,
                    r.last_message_from,
                    r.last_message_direction,
                    r.message_count,
                    r.action_owner,
                    r.action_status,
                    r.action_summary or "",
                    r.action_evidence_message_id or "",
                    str(r.stale_with_open_agenda).lower(),
                    r.open_agenda_note,
                    r.summary,
                    r.one_liner,
                ]
            )
        return buf.getvalue().rstrip("\r\n")
    return "\n".join(r.one_liner for r in records)


def main(argv: list[str] | None = None) -> int:
    load_repo_env()
    parser = argparse.ArgumentParser(
        description=(
            "Generate conversation one-liners and executive reports from PostgreSQL and OpenAI, "
            "including recipient, LinkedIn profile URL, schema context (enrichment.intents), "
            "initial/latest dates, and stale open-agenda status."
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
        "--project",
        default="",
        help="Optional project_id filter (e.g., ZackKass_LinkedIn)",
    )
    parser.add_argument(
        "--all-projects",
        action="store_true",
        help="Explicitly allow exporting conversations across all project_id values when multiple projects exist",
    )
    parser.add_argument(
        "--conversation-id",
        default="",
        help="Optional single conversation_id to summarize",
    )
    parser.add_argument(
        "--limit",
        type=int,
        default=0,
        help="Maximum conversations to summarize (default: 0 = all conversations)",
    )
    parser.add_argument(
        "--workers",
        type=int,
        default=8,
        help="Concurrent OpenAI requests (default: 8)",
    )
    parser.add_argument(
        "--stale-days",
        type=int,
        default=14,
        help="Inactivity threshold in days used to evaluate stale open agenda items (default: 14)",
    )
    parser.add_argument(
        "--exclude-spam",
        action="store_true",
        help="Exclude conversations flagged is_spam=TRUE in enrichment.conversation_assessments",
    )
    parser.add_argument(
        "--sort",
        choices=("latest", "stale", "oldest"),
        default="latest",
        help="Output ordering: latest (default), stale (stale open-agenda items first), or oldest",
    )
    parser.add_argument(
        "--format",
        choices=("text", "markdown", "csv", "json"),
        default="text",
        help="Output format: text (default), markdown, csv, or json",
    )
    parser.add_argument(
        "--output",
        type=Path,
        default=None,
        help="Optional file path to write output instead of stdout",
    )
    parser.add_argument(
        "--offline",
        action="store_true",
        help="Use deterministic offline fallback instead of calling OpenAI",
    )
    parser.add_argument(
        "--log-level",
        default=os.environ.get("LOG_LEVEL", "INFO"),
        choices=("DEBUG", "INFO", "WARNING", "ERROR"),
        help="Logging verbosity on stderr (default: $LOG_LEVEL or INFO)",
    )
    args = parser.parse_args(argv)

    level = getattr(logging, args.log_level.upper(), logging.INFO)
    logging.basicConfig(
        level=level,
        stream=sys.stderr,
        format="%(asctime)s %(levelname)s [%(name)s] %(message)s",
        force=True,
    )
    if level > logging.DEBUG:
        logging.getLogger("httpx").setLevel(logging.WARNING)
        logging.getLogger("httpcore").setLevel(logging.WARNING)

    cfg = OpenAIConfig.from_env()
    if not args.offline and not cfg.enabled:
        print(
            "Error: OPENAI_API_KEY is not configured. Set OPENAI_API_KEY in .env (or shell), or pass --offline.",
            file=sys.stderr,
        )
        return 1

    repo = PostgresEnrichmentRepository(args.database_url)
    repo.ensure_schema()
    project_filter = args.project.strip() or None
    conv_filter = args.conversation_id.strip() or None
    if not project_filter and not conv_filter and not args.all_projects:
        with repo._cursor() as cur:  # noqa: SLF001
            cur.execute(
                "SELECT DISTINCT project_id FROM canonical.conversations WHERE COALESCE(conversation_type, 'direct_message') = 'direct_message' ORDER BY project_id ASC"
            )
            found_projects = [r["project_id"] for r in cur.fetchall()]
        if len(found_projects) > 1:
            print(
                f"Error: Multiple projects found in database ({', '.join(found_projects)}). "
                "Pass --project <PROJECT_ID> to isolate one account, or --all-projects to include all.",
                file=sys.stderr,
            )
            return 2

    items = fetch_conversations_for_one_liners(
        repo,
        project_id=project_filter,
        conversation_id=conv_filter,
        exclude_spam=args.exclude_spam,
        limit=args.limit,
    )
    if not items:
        print("No matching conversations found.", file=sys.stderr)
        return 0

    generator = OpenAIOneLinerGenerator(cfg, stale_days=args.stale_days)
    try:
        records = generator.generate_many(
            items,
            use_openai=not args.offline,
            workers=max(1, args.workers),
        )
    finally:
        generator.close()

    sorted_records = sort_records(records, args.sort)
    rendered = render_records(sorted_records, args.format)
    if args.output is not None:
        args.output.parent.mkdir(parents=True, exist_ok=True)
        args.output.write_text(rendered + "\n", encoding="utf-8")
        print(f"Wrote {len(sorted_records)} conversation record(s) to {args.output}")
    else:
        print(rendered)
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
