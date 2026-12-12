from __future__ import annotations

import argparse
import json
import os
import sys

from kass_contracts import load_repo_env
from kass_enricher.postgres_repository import PostgresEnrichmentRepository
from kass_enricher.service import EnricherService


def main(argv: list[str] | None = None) -> int:
    load_repo_env()
    parser = argparse.ArgumentParser(
        description=(
            "Auto-detect un-enriched canonical data in PostgreSQL and run (or preview) "
            "the Enrichment pipelines (intents, spam meta-assessment, person resolution, "
            "event correlation, and reply suggestions)."
        )
    )
    parser.add_argument(
        "--database-url",
        default=os.environ.get(
            "DATABASE_URL", "postgresql://kass:kass@127.0.0.1:5432/kass_crm"
        ),
        help="PostgreSQL connection URL (default: $DATABASE_URL or postgresql://kass:kass@127.0.0.1:5432/kass_crm)",
    )
    parser.add_argument(
        "--project",
        default="",
        help="Optional project_id filter (e.g., Default, ZackKass)",
    )
    parser.add_argument(
        "--limit",
        type=int,
        default=50,
        help="Maximum un-enriched conversations to inspect or process (default: 50, 0 for all)",
    )
    parser.add_argument(
        "--force",
        action="store_true",
        help="Re-run enrichment even on conversations already marked succeeded",
    )
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="List detected un-enriched identities/conversations without mutating PostgreSQL",
    )
    args = parser.parse_args(argv)

    repo = PostgresEnrichmentRepository(args.database_url)
    repo.ensure_schema()
    project_id = args.project.strip() or None

    if args.dry_run:
        identities = repo.find_identities_needing_resolution(
            project_id=project_id, force=args.force, limit=200
        )
        conversations = repo.find_conversations_needing_enrichment(
            project_id=project_id, force=args.force, limit=args.limit
        )
        payload = {
            "dryRun": True,
            "projectId": project_id,
            "pendingIdentitiesCount": len(identities),
            "pendingIdentities": [
                {
                    "identity_id": i.identity_id,
                    "project_id": i.project_id,
                    "display_name": i.display_name,
                    "vanity_name": i.vanity_name,
                }
                for i in identities[:25]
            ],
            "pendingConversationsCount": len(conversations),
            "pendingConversations": [
                {
                    "conversation_id": c.conversation_id,
                    "project_id": c.project_id,
                    "subject": c.subject,
                    "revision": c.revision,
                    "message_count": len(c.messages),
                }
                for c in conversations
            ],
        }
        print(json.dumps(payload, indent=2))
        return 0

    service = EnricherService.from_env(repo)
    try:
        summary = service.run_backfill_scan(
            project_id=project_id,
            force=args.force,
            conversation_limit=args.limit,
        )
    finally:
        if service.openai_analyzer is not None:
            service.openai_analyzer.close()

    print(json.dumps(summary.to_dict(), indent=2))
    return 0 if (summary.conversations_failed == 0 and summary.identities_failed == 0) else 1


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
