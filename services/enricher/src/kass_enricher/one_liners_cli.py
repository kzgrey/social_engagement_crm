from __future__ import annotations

import argparse
import csv
import io
import json
import os
from pathlib import Path
import sys
from typing import Optional

from kass_contracts import load_repo_env
from kass_enricher.one_liners import (
    ConversationOneLinerRecord,
    OpenAIOneLinerGenerator,
    fetch_conversations_for_one_liners,
)
from kass_enricher.openai_client import OpenAIConfig
from kass_enricher.postgres_repository import PostgresEnrichmentRepository


def render_records(records: list[ConversationOneLinerRecord], fmt: str) -> str:
    if fmt == "json":
        return json.dumps([r.to_dict() for r in records], indent=2)
    if fmt == "csv":
        buf = io.StringIO()
        writer = csv.writer(buf)
        writer.writerow(
            [
                "project_id",
                "conversation_id",
                "recipient_name",
                "recipient_linkedin_url",
                "context",
                "is_spam",
                "initial_contact_date",
                "latest_message_date",
                "days_since_latest",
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
                    r.recipient_name,
                    r.recipient_linkedin_url or "",
                    r.context_label,
                    str(r.is_spam).lower(),
                    r.initial_contact_date,
                    r.latest_message_date,
                    r.days_since_latest,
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
            "Generate one-line executive summaries per conversation from PostgreSQL and OpenAI, "
            "including recipient, LinkedIn profile URL, schema context (enrichment.intents), "
            "initial/latest dates, and whether the conversation went stale with open agenda items."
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
        "--conversation-id",
        default="",
        help="Optional single conversation_id to summarize",
    )
    parser.add_argument(
        "--limit",
        type=int,
        default=100,
        help="Maximum conversations to summarize (default: 100)",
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
        "--format",
        choices=("text", "json", "csv"),
        default="text",
        help="Output format (default: text — one line per conversation)",
    )
    parser.add_argument(
        "--output",
        type=Path,
        default=None,
        help="Optional file path to write output instead of stdout only",
    )
    parser.add_argument(
        "--offline",
        action="store_true",
        help="Use deterministic offline fallback instead of calling OpenAI",
    )
    args = parser.parse_args(argv)

    cfg = OpenAIConfig.from_env()
    if not args.offline and not cfg.enabled:
        print(
            "Error: OPENAI_API_KEY is not configured. Set OPENAI_API_KEY in .env (or shell), or pass --offline.",
            file=sys.stderr,
        )
        return 1

    repo = PostgresEnrichmentRepository(args.database_url)
    items = fetch_conversations_for_one_liners(
        repo,
        project_id=args.project.strip() or None,
        conversation_id=args.conversation_id.strip() or None,
        exclude_spam=args.exclude_spam,
        limit=args.limit,
    )
    if not items:
        print("No matching conversations found.", file=sys.stderr)
        return 0

    generator = OpenAIOneLinerGenerator(cfg, stale_days=args.stale_days)
    records: list[ConversationOneLinerRecord] = []
    try:
        for item in items:
            records.append(
                generator.generate_one_liner(item, use_openai=not args.offline)
            )
    finally:
        generator.close()

    rendered = render_records(records, args.format)
    if args.output is not None:
        args.output.parent.mkdir(parents=True, exist_ok=True)
        args.output.write_text(rendered + "\n", encoding="utf-8")
        print(f"Wrote {len(records)} conversation one-liner(s) to {args.output}")
    else:
        print(rendered)
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
