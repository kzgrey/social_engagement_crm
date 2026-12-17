from __future__ import annotations

import argparse
import json
import logging
import os
import sys

from kass_contracts import load_repo_env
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
    # Suppress noisy per-request httpx logs unless DEBUG is requested
    if level > logging.DEBUG:
        logging.getLogger("httpx").setLevel(logging.WARNING)
        logging.getLogger("httpcore").setLevel(logging.WARNING)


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
        "--stage",
        default="all",
        choices=("all", "identities", "conversations", "notifications"),
        help="Pipeline stage(s) to run (default: all; use 'identities' for person resolution + name normalization only)",
    )
    parser.add_argument(
        "--identity-limit",
        type=int,
        default=None,
        help="Optional override for max identities/people (0 for all; defaults to 0 when --limit 0 or --stage identities, else 200)",
    )
    parser.add_argument(
        "--limit",
        type=int,
        default=50,
        help="Maximum un-enriched conversations/notifications to inspect or process (default: 50, 0 for all)",
    )
    parser.add_argument(
        "--notification-limit",
        type=int,
        default=None,
        help="Optional override for max notifications to inspect/process (defaults to --limit)",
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
    parser.add_argument(
        "--log-level",
        default=os.environ.get("LOG_LEVEL", "INFO"),
        choices=("DEBUG", "INFO", "WARNING", "ERROR"),
        help="Logging verbosity on stderr (default: $LOG_LEVEL or INFO)",
    )
    args = parser.parse_args(argv)
    _configure_logging(args.log_level)

    ai_cfg = OpenAIConfig.from_env()
    logger.info(
        "Enricher CLI initialized (openai_enabled=%s, model=%s, base_url=%s, timeout=%.1fs)",
        ai_cfg.enabled,
        ai_cfg.model,
        ai_cfg.base_url,
        ai_cfg.timeout_seconds,
    )

    repo = PostgresEnrichmentRepository(args.database_url)
    repo.ensure_schema()
    project_id = args.project.strip() or None
    eff_identity_limit = (
        args.identity_limit
        if args.identity_limit is not None
        else (0 if (args.limit == 0 or args.stage == "identities") else 200)
    )
    eff_people_limit = (
        args.identity_limit
        if args.identity_limit is not None
        else (0 if args.stage == "identities" else args.limit)
    )

    if args.dry_run:
        identities = (
            repo.find_identities_needing_resolution(
                project_id=project_id, force=args.force, limit=eff_identity_limit
            )
            if args.stage in ("all", "identities")
            else []
        )
        people = (
            repo.find_people_needing_name_normalization(
                project_id=project_id, force=args.force, limit=eff_people_limit
            )
            if args.stage in ("all", "identities")
            else []
        )
        conversations = (
            repo.find_conversations_needing_enrichment(
                project_id=project_id, force=args.force, limit=args.limit
            )
            if args.stage in ("all", "conversations")
            else []
        )
        notif_limit = args.limit if args.notification_limit is None else args.notification_limit
        notifications = (
            repo.find_notifications_needing_enrichment(
                project_id=project_id, force=args.force, limit=notif_limit
            )
            if args.stage in ("all", "notifications")
            else []
        )
        payload = {
            "dryRun": True,
            "stage": args.stage,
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
            "pendingPeopleNameNormalizationsCount": len(people),
            "pendingPeople": [
                {
                    "person_id": p.person_id,
                    "project_id": p.project_id,
                    "current_name": p.current_name,
                    "raw_name": p.raw_name,
                    "vanity_name": p.vanity_name,
                }
                for p in people[:25]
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
            "pendingNotificationsCount": len(notifications),
            "pendingNotifications": [
                {
                    "notification_id": n.notification_id,
                    "project_id": n.project_id,
                    "type": n.notification_type,
                    "summary": (n.summary or "")[:100],
                    "revision": n.revision,
                }
                for n in notifications
            ],
        }
        print(json.dumps(payload, indent=2))
        return 0

    service = EnricherService.from_env(repo)
    try:
        summary = service.run_backfill_scan(
            project_id=project_id,
            force=args.force,
            stage=args.stage,
            identity_limit=eff_identity_limit,
            people_limit=eff_people_limit,
            conversation_limit=args.limit,
            notification_limit=args.notification_limit,
        )
    finally:
        if service.openai_analyzer is not None:
            service.openai_analyzer.close()

    print(json.dumps(summary.to_dict(), indent=2))
    return (
        0
        if (
            summary.conversations_failed == 0
            and summary.notifications_failed == 0
            and summary.identities_failed == 0
            and summary.people_failed == 0
        )
        else 1
    )


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
