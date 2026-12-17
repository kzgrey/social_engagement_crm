from __future__ import annotations

import json
from pathlib import Path
import tempfile
import unittest

from kass_contracts import ChangeOperation, RawCapture
from kass_ingestor import (
    CaptureDirectoryIngestor,
    IngestorService,
    InMemoryCanonicalRepository,
    PostgresCanonicalRepository,
)
from kass_ingestor.cli import inspect_capture_batch, inspect_capture_file
from kass_ingestor.normalizers import LinkedInNormalizer


SAMPLE_SCOPED_CONVERSATION_HTML = """<!DOCTYPE html>
<html data-kass-capture-scope="linkedin-conversation" data-thread-id="urn:li:msg_conversation:7788" data-source-url="https://www.linkedin.com/messaging/thread/7788/">
<head><meta charset="utf-8"><title>Jane Doe</title></head>
<body>
  <div class="msg-thread" data-urn="urn:li:msg_conversation:7788">
    <div class="msg-thread__topcard">
      <a class="msg-entity-lockup__entity-title" href="https://www.linkedin.com/in/janedoe">Jane Doe</a>
    </div>
    <ul class="msg-s-message-list">
      <li class="msg-s-message-list__event" data-event-urn="urn:li:msg_event:1001">
        <time class="msg-s-message-list__time-heading">Dec 9</time>
        <div class="msg-s-message-group__meta">
          <a class="msg-s-message-group__profile-link" href="https://www.linkedin.com/in/janedoe">
            <span class="msg-s-message-group__name">Jane Doe</span>
          </a>
          <time class="msg-s-message-group__timestamp">10:15 AM</time>
        </div>
        <p class="msg-s-event-listitem__body">Hi Zack, let's chat about <a href="https://www.linkedin.com/company/acme-corp">Acme Corp</a>!</p>
      </li>
      <li class="msg-s-message-list__event" data-event-urn="urn:li:msg_event:1002">
        <p class="msg-s-event-listitem__body">Sending calendar details shortly.</p>
      </li>
    </ul>
  </div>
</body>
</html>
"""


SAMPLE_LINKEDIN_COMO_HTML = """<!DOCTYPE html>
<html>
<head>
  <meta name="como-t" content='{"applicationUrn":"urn:li:application:web","appId":"com.linkedin.web","serviceName":"voyager-web"}'>
</head>
<body>
  <div data-testid="toasts-title">Notifications</div>
  <script>
    window.__como_rehydration__ = window.__como_rehydration__ || [];
    window.__como_rehydration__.push([
      1,
      ["$", "div", null, {
        "children": [
          ["$", "div", null, {
            "viewTrackingSpecs": {"viewName": "identity-module"},
            "viewerProfileId": "ACoAAViewer123",
            "children": [
              ["$", "a", null, {
                "viewTrackingSpecs": {"viewName": "identity-self-profile"},
                "vieweeProfileId": "ACoAAViewer123",
                "vanityName": "zackkass",
                "displayName": "Zack Kass",
                "url": "https://www.linkedin.com/in/zackkass"
              }]
            ]
          }],
          ["$", "div", null, {
            "viewTrackingSpecs": {"viewName": "navigation-notifications"},
            "children": [["$", "span", null, {"viewTrackingSpecs": {"viewName": "BADGE_NOTIFICATIONS"}, "children": "3"}]]
          }],
          ["$", "div", null, {
            "viewTrackingSpecs": {"viewName": "nav-more-events"}
          }],
          ["$", "article", null, {
            "viewTrackingSpecs": {"viewName": "feed-full-update"},
            "threadUrn": {
              "threadUrnActivityThreadUrn": {
                "activityUrn": {"activityId": "727000111222"}
              }
            },
            "rootUrn": "urn:li:ugcPost:727000111222",
            "postSlugUrl": "https://www.linkedin.com/posts/alexrivera_ai-keynote-activity-727000111222",
            "children": [
              ["$", "div", null, {
                "viewTrackingSpecs": {"viewName": "feed-actor"},
                "vieweeProfileId": "ACoAAActor456",
                "vanityName": "alexrivera",
                "url": "https://www.linkedin.com/in/alexrivera",
                "children": "Alex Rivera"
              }],
              ["$", "div", null, {
                "viewTrackingSpecs": {"viewName": "feed-actor-sub-description"},
                "children": "Keynote Organizer • 2d"
              }],
              ["$", "div", null, {
                "viewTrackingSpecs": {"viewName": "feed-commentary"},
                "textProps": {
                  "children": [
                    "Excited to host a talk with ",
                    ["$", "a", "text-attr-0", {
                      "children": "Acme Corp",
                      "action": {
                        "actionLabel": "Acme Corp",
                        "tracking": {"actionType": "viewCompany"},
                        "actions": [{"url": "https://www.linkedin.com/company/acme-corp", "entityUrn": "urn:li:company:998877"}]
                      }
                    }],
                    ["$", "br", null, {}],
                    ["$", "span", "text-attr-1", {"children": "Bold styling only"}],
                    " — see details!"
                  ]
                }
              }],
              ["$", "div", null, {
                "viewTrackingSpecs": {"viewName": "feed-article"},
                "url": "https://acme.example.com/summit",
                "children": "AI Summit 2027"
              }]
            ]
          }]
        ]
      }]
    ]);
  </script>
</body>
</html>
"""


class IngestorTestCase(unittest.TestCase):
    def _sample_capture(self, content: str = "Would love to book Zack for a keynote.") -> RawCapture:
        return RawCapture(
            capture_id="cap-1",
            platform_id="linkedin",
            platform_connection_id="conn-zack",
            resource_type="conversation",
            payload_format="normalized-dom-json",
            payload_version="1.0",
            payload={
                "conversations": [
                    {
                        "externalId": "thread-101",
                        "namespace": "linkedin:global",
                        "subject": "Keynote inquiry",
                        "messages": [
                            {
                                "externalId": "msg-501",
                                "namespace": "linkedin:thread:thread-101",
                                "authorExternalId": "member-42",
                                "authorDisplayName": "Alex Rivera",
                                "content": content,
                                "mentions": [
                                    {
                                        "externalId": "mention-1",
                                        "mentionText": "@Acme",
                                        "targetIdentityExternalId": "company-99",
                                    }
                                ],
                            }
                        ],
                    }
                ],
                "notifications": [
                    {
                        "externalId": "notif-1",
                        "recipientExternalId": "member-zack",
                        "type": "mention",
                        "relatedObjectType": "Message",
                        "relatedObjectExternalId": "msg-501",
                    }
                ],
            },
        )

    def test_idempotent_replay_and_edit_update(self) -> None:
        repo = InMemoryCanonicalRepository()
        service = IngestorService(repo)

        first = service.ingest(self._sample_capture())
        self.assertFalse(first.quarantined)
        self.assertEqual(len(first.changes), 4)  # conv + msg + mention + notification
        self.assertEqual(first.changes[0].operation, ChangeOperation.CREATE)
        self.assertEqual(len(repo.conversations), 1)
        self.assertEqual(len(repo.messages), 1)
        self.assertEqual(len(repo.mentions), 1)
        self.assertEqual(len(repo.notifications), 1)

        # Replay identical capture: no duplicate records and no new CanonicalChange
        replay = service.ingest(self._sample_capture())
        self.assertEqual(len(replay.changes), 0)
        self.assertEqual(len(repo.conversations), 1)
        self.assertEqual(len(repo.messages), 1)
        self.assertEqual(len(repo.mentions), 1)
        self.assertEqual(len(repo.notifications), 1)

        # Source message edit: updates same canonical entity and increments revision
        edited = service.ingest(self._sample_capture("Updated: keynote in Q2 2027?"))
        self.assertEqual(len(edited.changes), 1)
        self.assertEqual(edited.changes[0].operation, ChangeOperation.UPDATE)
        self.assertEqual(edited.changes[0].revision, 2)
        self.assertEqual(len(repo.messages), 1)

    def test_como_rehydration_html_extraction_and_dry_run_cli(self) -> None:
        capture = RawCapture(
            capture_id="cap-html-1",
            platform_id="linkedin",
            platform_connection_id="conn-cli",
            resource_type="html_document",
            payload_format="captured-html",
            payload_version="1.0",
            payload={"html": SAMPLE_LINKEDIN_COMO_HTML},
        )
        bundle = LinkedInNormalizer().normalize(capture)

        self.assertEqual(bundle.platform.app_id, "com.linkedin.web")
        self.assertEqual(bundle.platform.service_name, "voyager-web")
        self.assertEqual(len(bundle.connections), 1)
        self.assertEqual(bundle.connections[0].viewer_profile_id, "ACoAAViewer123")

        # Identities distinguish personal vs organization and preserve vanity names separately
        by_id = {i.external_id: i for i in bundle.identities}
        self.assertIn("ACoAAViewer123", by_id)
        self.assertIn("ACoAAActor456", by_id)
        self.assertIn("998877", by_id)
        self.assertEqual(by_id["ACoAAActor456"].identity_type, "person")
        self.assertEqual(by_id["ACoAAActor456"].vanity_name, "alexrivera")
        self.assertEqual(by_id["998877"].identity_type, "organization")

        # Only personal identities produce Person candidates (never organizations)
        person_ids = {p.identity_external_id for p in bundle.people}
        self.assertEqual(person_ids, {"ACoAAViewer123", "ACoAAActor456"})

        # Public feed post mapped cleanly with rich text order and relative timestamp
        self.assertEqual(len(bundle.conversations), 1)
        conv = bundle.conversations[0]
        self.assertEqual(conv.external_id, "727000111222")
        self.assertEqual(conv.participant_external_ids, ("ACoAAActor456",))
        msg = conv.messages[0]
        self.assertEqual(msg.external_id, "urn:li:ugcPost:727000111222")
        self.assertEqual(msg.relative_timestamp, "2d")
        self.assertIn("Excited to host a talk with Acme Corp\nBold styling only — see details!", msg.content)
        self.assertEqual(len(msg.attachments), 1)
        self.assertEqual(msg.attachments[0].title, "AI Summit 2027")

        # Only explicit linked entity mention is extracted (plain text-attr-1 styling is ignored)
        self.assertEqual(len(bundle.mentions), 1)
        self.assertEqual(bundle.mentions[0].mention_text, "Acme Corp")
        self.assertEqual(bundle.mentions[0].action_type, "viewCompany")
        self.assertEqual(bundle.mentions[0].target_identity_external_id, "998877")

        # Nav/badge notification & event chrome do NOT fabricate entities
        self.assertEqual(len(bundle.notifications), 0)
        self.assertTrue(any("Notification" in w for w in bundle.warnings))
        self.assertTrue(any("Event" in w for w in bundle.warnings))

        # Test ingesting HTML capture into InMemoryCanonicalRepository
        repo = InMemoryCanonicalRepository()
        ingest_res = IngestorService(repo).ingest(capture)
        self.assertFalse(ingest_res.quarantined)
        self.assertEqual(len(repo.conversations), 1)
        self.assertEqual(len(repo.messages), 1)
        self.assertEqual(len(repo.mentions), 1)
        self.assertEqual(len(repo.connections), 1)
        self.assertEqual(len(repo.participants), 1)

        # Test dry-run CLI inspect_capture_file with sidecar .frames.json
        with tempfile.TemporaryDirectory() as tmpdir:
            html_path = Path(tmpdir) / "0001.html"
            html_path.write_text(SAMPLE_LINKEDIN_COMO_HTML, encoding="utf-8")
            cli_bundle = inspect_capture_file(html_path)
            self.assertEqual(len(cli_bundle.conversations), 1)
            self.assertEqual(len(cli_bundle.mentions), 1)
            # Ensure JSON serializable
            encoded = json.dumps(cli_bundle.to_dict())
            self.assertIn("727000111222", encoded)

    def test_scoped_linkedin_conversation_and_batch_cli(self) -> None:
        capture = RawCapture(
            capture_id="cap-scoped-1",
            platform_id="linkedin",
            platform_connection_id="conn-ext",
            resource_type="conversation",
            payload_format="captured-html",
            payload_version="1.0",
            payload={"html": SAMPLE_SCOPED_CONVERSATION_HTML},
        )
        bundle = LinkedInNormalizer().normalize(capture)
        self.assertEqual(len(bundle.conversations), 1)
        conv = bundle.conversations[0]
        self.assertEqual(conv.external_id, "urn:li:msg_conversation:7788")
        self.assertEqual(conv.subject, "Jane Doe")
        self.assertEqual(len(conv.messages), 2)
        self.assertEqual(conv.messages[0].external_id, "urn:li:msg_event:1001")
        self.assertEqual(conv.messages[0].author_display_name, "Jane Doe")
        self.assertEqual(conv.messages[0].relative_timestamp, "Dec 9 10:15 AM")
        # Second message carries forward grouped sender and date heading
        self.assertEqual(conv.messages[1].author_display_name, "Jane Doe")
        self.assertEqual(len(bundle.mentions), 1)
        self.assertEqual(bundle.mentions[0].mention_text, "Acme Corp")

        # Verify batch directory dry-run skips _frame-*.html sidecars and reads .capture.json
        with tempfile.TemporaryDirectory() as tmpdir:
            batch_dir = Path(tmpdir)
            (batch_dir / "0001.html").write_text(SAMPLE_LINKEDIN_COMO_HTML, encoding="utf-8")
            (batch_dir / "0001_frame-42.html").write_text("<html><body>sidecar</body></html>", encoding="utf-8")
            (batch_dir / "0002.html").write_text(SAMPLE_SCOPED_CONVERSATION_HTML, encoding="utf-8")
            batch_results = inspect_capture_batch(batch_dir)
            self.assertEqual([p.name for p, _ in batch_results], ["0001.html", "0002.html"])
            self.assertEqual(len(batch_results[0][1].conversations), 1)
            self.assertEqual(len(batch_results[1][1].conversations[0].messages), 2)

    def test_msg_event_urn_decoding_and_native_acoaa_ids(self) -> None:
        html_with_urn = """<!DOCTYPE html>
<html data-kass-capture-scope="linkedin-conversation" data-thread-id="active-thread">
<head><meta charset="utf-8"><title>Justin Mescher</title></head>
<body>
  <div class="msg-thread">
    <a class="msg-entity-lockup__entity-title" href="https://www.linkedin.com/in/ACoAAAB_QRwBRT8IOfW1_jnfee2RX-bjFZoslh0">Justin Mescher</a>
    <ul class="msg-s-message-list">
      <li class="msg-s-message-list__event">
        <time class="msg-s-message-list__time-heading">MAY 21</time>
        <div class="msg-s-event-listitem" data-event-urn="urn:li:msg_message:(urn:li:fsd_profile:ACoAAAP4n-kB-sh0lV6o9PjmU22e71wlPvIz-kY,2-MTc3OTM5MjMzMDMxNmIzMjExNi0xMDAmNGRlNDEyMjQtMDMzZi00N2RiLWI4MWMtNzkyYThkNmMyYTA1XzEwMA==)">
          <div class="msg-s-message-group__meta">
            <a class="msg-s-message-group__profile-link" href="https://www.linkedin.com/in/ACoAAAB_QRwBRT8IOfW1_jnfee2RX-bjFZoslh0">
              <span class="msg-s-message-group__name">Justin Mescher</span>
            </a>
            <time class="msg-s-message-group__timestamp">12:38 PM</time>
          </div>
          <p class="msg-s-event-listitem__body">Hello!</p>
        </div>
      </li>
    </ul>
  </div>
</body>
</html>
"""
        capture = RawCapture(
            capture_id="cap-urn-1",
            platform_id="linkedin",
            platform_connection_id="conn-ext",
            resource_type="conversation",
            payload_format="captured-html",
            payload_version="1.0",
            payload={
                "html": html_with_urn,
                "conversation": {
                    "externalId": "active-thread",
                    "namespace": "linkedin:thread",
                    "subject": "Justin Mescher",
                    "participants": [
                        {
                            "externalId": "ACoAAAB_QRwBRT8IOfW1_jnfee2RX-bjFZoslh0",
                            "namespace": "linkedin:vanity",
                            "vanityName": "ACoAAAB_QRwBRT8IOfW1_jnfee2RX-bjFZoslh0",
                            "displayName": "Justin Mescher",
                            "identityType": "person",
                        }
                    ],
                    "messages": [
                        {
                            "externalId": "urn:li:msg_message:(urn:li:fsd_profile:ACoAAAP4n-kB-sh0lV6o9PjmU22e71wlPvIz-kY,2-MTc3OTM5MjMzMDMxNmIzMjExNi0xMDAmNGRlNDEyMjQtMDMzZi00N2RiLWI4MWMtNzkyYThkNmMyYTA1XzEwMA==)",
                            "namespace": "linkedin:urn",
                            "type": "direct_message",
                            "content": "Hello!",
                            "authorExternalId": "ACoAAAB_QRwBRT8IOfW1_jnfee2RX-bjFZoslh0",
                            "authorNamespace": "linkedin:vanity",
                            "authorDisplayName": "Justin Mescher",
                            "relativeTimestamp": "MAY 21 MAY 21",
                        }
                    ],
                },
            },
        )
        bundle = LinkedInNormalizer().normalize(capture)
        self.assertEqual(len(bundle.connections), 1)
        self.assertEqual(
            bundle.connections[0].viewer_profile_id,
            "ACoAAAP4n-kB-sh0lV6o9PjmU22e71wlPvIz-kY",
        )
        self.assertEqual(
            bundle.conversations[0].external_id,
            "4de41224-033f-47db-b81c-792a8d6c2a05",
        )
        justin = next(
            i for i in bundle.identities if i.external_id == "ACoAAAB_QRwBRT8IOfW1_jnfee2RX-bjFZoslh0"
        )
        self.assertEqual(justin.external_namespace, "linkedin:id")
        self.assertIsNone(justin.vanity_name)
        self.assertEqual(bundle.people[0].name, "Justin Mescher")
        msg = bundle.conversations[0].messages[0]
        self.assertEqual(msg.relative_timestamp, "MAY 21 12:38 PM")
        self.assertEqual(msg.created_at, "2026-05-21T19:38:50.316000+00:00")

    def test_malformed_or_unsupported_capture_is_quarantined(self) -> None:
        repo = InMemoryCanonicalRepository()
        service = IngestorService(repo)

        bad_platform = RawCapture(
            capture_id="cap-unknown",
            platform_id="tiktok",
            platform_connection_id="conn-1",
            resource_type="comment",
            payload_format="json",
            payload_version="1.0",
            payload={},
        )
        res = service.ingest(bad_platform)
        self.assertTrue(res.quarantined)
        self.assertEqual(len(repo.quarantined_captures), 1)

    def test_postgres_repository_and_capture_directory_ingestor_dedup_and_ledger(self) -> None:
        class _FakeDbState:
            def __init__(self) -> None:
                self.projects: dict[str, dict] = {}
                self.platforms: dict[str, dict] = {}
                self.identities: dict[str, dict] = {}
                self.connections: dict[str, dict] = {}
                self.conversations: dict[str, dict] = {}
                self.participants: set[tuple[str, str]] = set()
                self.messages: dict[str, dict] = {}
                self.mentions: dict[str, dict] = {}
                self.notifications: dict[str, dict] = {}
                self.external_refs: dict[tuple[str, str, str, str, str], dict] = {}
                self.canonical_changes: dict[str, dict] = {}
                self.capture_files: dict[str, dict] = {}
                self.quarantined: list[dict] = []

        db = _FakeDbState()

        class _FakeCursor:
            def __init__(self) -> None:
                self._one: dict | None = None
                self._many: list[dict] = []

            def execute(self, sql: str, params: tuple = ()) -> None:
                norm = " ".join(sql.split()).lower()
                self._one = None
                self._many = []

                if norm.startswith("select 1"):
                    self._one = {"ok": 1}
                elif "insert into canonical.projects" in norm:
                    proj_id, proj_name = params
                    db.projects.setdefault(proj_id, {"id": proj_id, "name": proj_name})
                elif "insert into canonical.platforms" in norm:
                    pid, name, ptype = params
                    db.platforms.setdefault(pid, {"id": pid, "name": name, "type": ptype})
                elif "from canonical.external_references" in norm and norm.startswith("select"):
                    if "external_type = 'conversation'" in norm and len(params) == 3:
                        proj_id, pid, ext_id = params
                        self._one = next(
                            (
                                r
                                for (p_i, pl_i, ex_t, _ns, ex_i), r in db.external_refs.items()
                                if p_i == proj_id and pl_i == pid and ex_t == "conversation" and ex_i == ext_id
                            ),
                            None,
                        )
                    else:
                        self._one = db.external_refs.get(params)
                elif "insert into canonical.external_references" in norm:
                    proj_id, etype, eid, pid, ex_type, ex_ns, ex_id, synced = params
                    db.external_refs[(proj_id, pid, ex_type, ex_ns, ex_id)] = {
                        "project_id": proj_id,
                        "entity_type": etype,
                        "entity_id": eid,
                        "platform_id": pid,
                        "external_type": ex_type,
                        "external_namespace": ex_ns,
                        "external_id": ex_id,
                        "last_synced_at": synced,
                    }
                elif "update canonical.external_references" in norm:
                    synced, proj_id, pid, ex_type, ex_ns, ex_id = params
                    row = db.external_refs[(proj_id, pid, ex_type, ex_ns, ex_id)]
                    row["last_synced_at"] = synced
                elif "insert into canonical.platform_identities" in norm:
                    iid, proj_id, pid, person_id, itype, uname, vname, dname, purl = params
                    db.identities[iid] = {
                        "id": iid,
                        "project_id": proj_id,
                        "platform_id": pid,
                        "person_id": person_id,
                        "identity_type": itype,
                        "username": uname,
                        "vanity_name": vname,
                        "display_name": dname,
                        "profile_url": purl,
                    }
                elif "from canonical.platform_identities where id" in norm:
                    self._one = db.identities.get(params[0])
                elif "update canonical.platform_identities" in norm:
                    dname, vname, purl, uname, itype, iid = params
                    row = db.identities[iid]
                    row.update(
                        {
                            "display_name": dname,
                            "vanity_name": vname,
                            "profile_url": purl,
                            "username": uname,
                            "identity_type": itype,
                        }
                    )
                elif "insert into canonical.platform_connections" in norm:
                    cid, proj_id, pid, acct, cred = params
                    db.connections[cid] = {
                        "id": cid,
                        "project_id": proj_id,
                        "platform_id": pid,
                        "account_identity_id": acct,
                        "credential_ref": cred,
                    }
                elif "from canonical.platform_connections where id" in norm:
                    self._one = db.connections.get(params[0])
                elif "insert into canonical.conversations" in norm:
                    cid, proj_id, pid, subj, ctype, surl, rev, cat, uat = params
                    db.conversations[cid] = {
                        "id": cid,
                        "project_id": proj_id,
                        "platform_id": pid,
                        "subject": subj,
                        "conversation_type": ctype,
                        "source_url": surl,
                        "revision": rev,
                        "created_at": cat,
                        "updated_at": uat,
                    }
                elif "from canonical.conversations where id" in norm:
                    self._one = db.conversations.get(params[0])
                elif "update canonical.conversations" in norm:
                    subj, ctype, surl, rev, uat, cid = params
                    db.conversations[cid].update(
                        {
                            "subject": subj,
                            "conversation_type": ctype,
                            "source_url": surl,
                            "revision": rev,
                            "updated_at": uat,
                        }
                    )
                elif "insert into canonical.notifications" in norm:
                    (
                        nid,
                        proj_id,
                        rec_id,
                        act_id,
                        ntype,
                        ro_type,
                        ro_id,
                        summ,
                        surl,
                        turl,
                        rel_ts,
                        rev,
                        cat,
                        uat,
                        rat,
                    ) = params
                    db.notifications[nid] = {
                        "id": nid,
                        "project_id": proj_id,
                        "recipient_identity_id": rec_id,
                        "actor_identity_id": act_id,
                        "type": ntype,
                        "related_object_type": ro_type,
                        "related_object_id": ro_id,
                        "summary": summ,
                        "source_url": surl,
                        "target_url": turl,
                        "relative_timestamp": rel_ts,
                        "revision": rev,
                        "created_at": cat,
                        "updated_at": uat,
                        "read_at": rat,
                    }
                elif "from canonical.notifications where id" in norm:
                    self._one = db.notifications.get(params[0])
                elif "update canonical.notifications set related_object_id" in norm:
                    conv_id, proj_id, keys, _ = params
                    cnt = 0
                    for row in db.notifications.values():
                        if (
                            row["project_id"] == proj_id
                            and row["related_object_type"] == "Conversation"
                            and row["related_object_id"] in keys
                            and row["related_object_id"] != conv_id
                        ):
                            row["related_object_id"] = conv_id
                            row["revision"] += 1
                            cnt += 1
                    self.rowcount = cnt
                elif "update canonical.notifications set actor_identity_id" in norm:
                    act_id, ntype, ro_type, ro_id, summ, surl, turl, rel_ts, rat, rev, uat, nid = params
                    db.notifications[nid].update(
                        {
                            "actor_identity_id": act_id,
                            "type": ntype,
                            "related_object_type": ro_type,
                            "related_object_id": ro_id,
                            "summary": summ,
                            "source_url": surl,
                            "target_url": turl,
                            "relative_timestamp": rel_ts,
                            "read_at": rat,
                            "revision": rev,
                            "updated_at": uat,
                        }
                    )
                elif "insert into canonical.conversation_participants" in norm:
                    db.participants.add((params[0], params[1]))
                elif "insert into canonical.messages" in norm:
                    mid, proj_id, cid, aid, mtype, content, pmid, rel_ts, rev, cat, uat = params
                    db.messages[mid] = {
                        "id": mid,
                        "project_id": proj_id,
                        "conversation_id": cid,
                        "author_identity_id": aid,
                        "type": mtype,
                        "content": content,
                        "parent_message_id": pmid,
                        "relative_timestamp": rel_ts,
                        "revision": rev,
                        "created_at": cat,
                        "updated_at": uat,
                    }
                elif "from canonical.messages where id" in norm:
                    self._one = db.messages.get(params[0])
                elif "update canonical.messages" in norm:
                    cid, content, mtype, aid, cat, rel_ts, rev, uat, mid = params
                    db.messages[mid].update(
                        {
                            "conversation_id": cid,
                            "content": content,
                            "type": mtype,
                            "author_identity_id": aid,
                            "created_at": cat,
                            "relative_timestamp": rel_ts,
                            "revision": rev,
                            "updated_at": uat,
                        }
                    )
                elif "insert into canonical.mentions" in norm:
                    mnid, proj_id, mid, target_id, txt, explicit, cat = params
                    db.mentions[mnid] = {
                        "id": mnid,
                        "project_id": proj_id,
                        "message_id": mid,
                        "mentioned_identity_id": target_id,
                        "mention_text": txt,
                        "is_explicit_link": explicit,
                        "created_at": cat,
                    }
                elif "from canonical.mentions where id" in norm:
                    self._one = db.mentions.get(params[0])
                elif "insert into canonical.canonical_changes" in norm:
                    chid, proj_id, etype, eid, op, rev, cap_id, occ = params
                    db.canonical_changes[chid] = {
                        "change_id": chid,
                        "project_id": proj_id,
                        "entity_type": etype,
                        "entity_id": eid,
                        "operation": op,
                        "revision": rev,
                        "capture_id": cap_id,
                        "occurred_at": occ,
                    }
                elif "select content_sha256, status from ingestor.capture_files" in norm:
                    self._one = db.capture_files.get(params[0])
                elif "insert into ingestor.capture_files" in norm:
                    (
                        fid,
                        rel,
                        proj,
                        src,
                        sha,
                        cap_id,
                        status,
                        ecounts,
                        warns,
                        err,
                        nver,
                        iat,
                        uat,
                    ) = params
                    db.capture_files[rel] = {
                        "id": fid,
                        "relative_path": rel,
                        "project_name": proj,
                        "source_name": src,
                        "content_sha256": sha,
                        "capture_id": cap_id,
                        "status": status,
                        "entity_counts": json.loads(ecounts) if isinstance(ecounts, str) else ecounts,
                        "warnings": json.loads(warns) if isinstance(warns, str) else warns,
                        "error_message": err,
                        "normalizer_version": nver,
                        "ingested_at": iat,
                        "updated_at": uat,
                    }
                elif "select count(*) as cnt from canonical.projects" in norm:
                    self._one = {"cnt": len(db.projects)}
                elif "select count(*) as cnt from canonical.conversations" in norm:
                    self._one = {"cnt": len(db.conversations)}
                elif "select count(*) as cnt from canonical.messages" in norm:
                    self._one = {"cnt": len(db.messages)}
                elif "select count(*) as cnt from canonical.platform_identities" in norm:
                    self._one = {"cnt": len(db.identities)}
                elif "select count(*) as cnt from canonical.mentions" in norm:
                    self._one = {"cnt": len(db.mentions)}
                elif "select count(*) as cnt from canonical.notifications" in norm:
                    self._one = {"cnt": len(db.notifications)}
                elif "select count(*) as cnt from canonical.external_references" in norm:
                    self._one = {"cnt": len(db.external_refs)}
                elif "select count(*) as cnt from canonical.canonical_changes" in norm:
                    self._one = {"cnt": len(db.canonical_changes)}
                elif "select count(*) as cnt from ingestor.quarantined_captures" in norm:
                    self._one = {"cnt": len(db.quarantined)}
                elif "from canonical.conversations group by project_id" in norm:
                    pcounts: dict[str, int] = {}
                    for r in db.conversations.values():
                        pcounts[r["project_id"]] = pcounts.get(r["project_id"], 0) + 1
                    self._many = [{"project_id": k, "cnt": v} for k, v in pcounts.items()]
                elif "from ingestor.capture_files group by status" in norm:
                    counts: dict[str, int] = {}
                    for r in db.capture_files.values():
                        counts[r["status"]] = counts.get(r["status"], 0) + 1
                    self._many = [{"status": k, "cnt": v} for k, v in counts.items()]
                elif "from ingestor.capture_files order by updated_at" in norm:
                    self._many = list(db.capture_files.values())

            def fetchone(self):
                return self._one

            def fetchall(self):
                return list(self._many)

            def close(self) -> None:
                pass

        class _FakeConn:
            def __init__(self) -> None:
                self.scripts: list[str] = []

            def cursor(self) -> _FakeCursor:
                return _FakeCursor()

            def execute(self, script: str) -> None:
                self.scripts.append(script)

            def commit(self) -> None:
                pass

            def rollback(self) -> None:
                pass

            def close(self) -> None:
                pass

        repo = PostgresCanonicalRepository(
            "postgresql://test",
            connect_fn=lambda _: _FakeConn(),
        )
        repo.ensure_schema()

        with tempfile.TemporaryDirectory() as tmpdir:
            root = Path(tmpdir)
            batch_dir = root / "Kevin" / "RawData" / "LinkedIn" / "2026-12-10_1400"
            batch_dir.mkdir(parents=True, exist_ok=True)
            html_file = batch_dir / "0001.html"
            html_file.write_text(SAMPLE_SCOPED_CONVERSATION_HTML, encoding="utf-8")
            (batch_dir / "0001_frame-42.html").write_text("<html><body>sidecar</body></html>", encoding="utf-8")
            meta_file = batch_dir / "0001.capture.json"
            meta_file.write_text(
                json.dumps(
                    {
                        "project": "Kevin",
                        "source": "LinkedIn",
                        "capturedAt": "2026-12-10T14:00:00Z",
                        "captureScope": "linkedin-conversation",
                        "resourceType": "conversation",
                        "conversation": {
                            "externalId": "urn:li:msg_conversation:7788",
                            "namespace": "linkedin:thread",
                            "subject": "Jane Doe",
                            "messages": [
                                {
                                    "externalId": "urn:li:msg_event:1001",
                                    "namespace": "linkedin:urn",
                                    "type": "direct_message",
                                    "content": "Hi Zack!",
                                    "authorExternalId": "janedoe",
                                    "authorNamespace": "linkedin:vanity",
                                    "authorDisplayName": "Jane Doe",
                                    "createdAt": "2026-05-21T19:38:50.316Z",
                                    "relativeTimestamp": "Dec 9 10:15 AM",
                                }
                            ],
                        },
                    }
                ),
                encoding="utf-8",
            )

            ingestor = CaptureDirectoryIngestor(repository=repo, root_dir=root, min_file_age_s=0.0)

            # Pass 1: discovers 0001.html (ignores 0001_frame-42.html) and ingests entities
            first = ingestor.scan()
            self.assertEqual(first.scanned, 1)
            self.assertEqual(first.ingested, 1)
            self.assertEqual(first.skipped, 0)
            self.assertEqual(first.failed, 0)
            self.assertEqual(len(db.conversations), 1)
            self.assertEqual(len(db.messages), 1)
            saved_msg = next(iter(db.messages.values()))
            self.assertEqual(saved_msg["relative_timestamp"], "Dec 9 10:15 AM")
            self.assertEqual(saved_msg["created_at"].isoformat(), "2026-05-21T19:38:50.316000+00:00")
            self.assertIn("Kevin/RawData/LinkedIn/2026-12-10_1400/0001.html", db.capture_files)

            # Pass 2: identical SHA-256 -> skipped cleanly via capture_files ledger
            second = ingestor.scan()
            self.assertEqual(second.scanned, 1)
            self.assertEqual(second.skipped, 1)
            self.assertEqual(second.ingested, 0)

            # Pass 3: forced reprocess with unchanged content -> ExternalReference prevents duplicates (0 changes)
            third = ingestor.scan(reprocess=True)
            self.assertEqual(third.ingested, 1)
            self.assertEqual(third.changes_emitted, 0)
            self.assertEqual(len(db.conversations), 1)
            self.assertEqual(len(db.messages), 1)

            stats = repo.get_stats()
            self.assertEqual(stats["counts"]["conversations"], 1)
            self.assertEqual(stats["captureFilesByStatus"]["ingested"], 1)
            self.assertEqual(stats["conversationsByProject"], {"Kevin": 1})

            # Pass 4: Add a second project ("ZackKass") with identical LinkedIn external IDs -> strictly segregated!
            zack_dir = root / "ZackKass" / "RawData" / "LinkedIn" / "2026-12-10_1405"
            zack_dir.mkdir(parents=True, exist_ok=True)
            (zack_dir / "0001.html").write_text(SAMPLE_SCOPED_CONVERSATION_HTML, encoding="utf-8")
            (zack_dir / "0001.capture.json").write_text(
                json.dumps(
                    {
                        "project": "ZackKass",
                        "source": "LinkedIn",
                        "captureScope": "linkedin-conversation",
                        "resourceType": "conversation",
                        "conversation": {
                            "externalId": "urn:li:msg_conversation:7788",
                            "namespace": "linkedin:thread",
                            "subject": "Zack Thread Subject",
                            "messages": [
                                {
                                    "externalId": "urn:li:msg_event:1001",
                                    "namespace": "linkedin:urn",
                                    "type": "direct_message",
                                    "content": "Hi from Zack account!",
                                    "authorExternalId": "janedoe",
                                    "authorNamespace": "linkedin:vanity",
                                    "authorDisplayName": "Jane Doe",
                                }
                            ],
                        },
                    }
                ),
                encoding="utf-8",
            )
            fourth = ingestor.scan()
            self.assertEqual(fourth.ingested, 1)
            self.assertEqual(fourth.skipped, 1)  # Kevin's 0001.html skipped
            self.assertEqual(len(db.conversations), 2)
            self.assertEqual(len(db.messages), 2)
            self.assertEqual(len(db.identities), 2)
            self.assertEqual(
                {c["project_id"]: c["subject"] for c in db.conversations.values()},
                {"Kevin": "Jane Doe", "ZackKass": "Zack Thread Subject"},
            )
            self.assertEqual(
                {m["project_id"]: m["content"] for m in db.messages.values()},
                {"Kevin": "Hi Zack!", "ZackKass": "Hi from Zack account!"},
            )
            self.assertEqual(repo.get_stats()["conversationsByProject"], {"Kevin": 1, "ZackKass": 1})

    def test_pasted_profile_url_in_message_body_does_not_corrupt_display_name(self) -> None:
        html = """<!DOCTYPE html>
<html data-kass-capture-scope="linkedin-conversation" data-thread-id="urn:li:msg_conversation:9900">
<head><title>(2) Messaging | LinkedIn</title></head>
<body>
  <div class="msg-thread">
    <h2 class="msg-entity-lockup__entity-title"><a href="https://www.linkedin.com/in/jane-doe">Jane Doe</a></h2>
    <ul class="msg-s-message-list-content">
      <li class="msg-s-message-list__event" data-event-urn="urn:li:msg_event:5001">
        <a class="msg-s-message-group__meta" href="https://www.linkedin.com/in/jane-doe">
          <span class="msg-s-message-group__name">Jane Doe</span>
        </a>
        <p class="msg-s-event-listitem__body">
          Connect with <a href="https://www.linkedin.com/in/julia-b%C3%B6sch?utm_source=share&amp;utm_medium=ios_app">https://www.linkedin.com/in/julia-b%C3%B6sch?utm_source=share&amp;utm_medium=ios_app</a>
        </p>
      </li>
    </ul>
  </div>
</body>
</html>"""
        capture = RawCapture(
            capture_id="cap-url-mention",
            platform_id="linkedin",
            platform_connection_id="conn-ext",
            resource_type="conversation",
            payload_format="captured-html",
            payload_version="1.0",
            payload={"html": html},
        )
        bundle = LinkedInNormalizer().normalize(capture)
        by_ext = {i.external_id: i for i in bundle.identities}
        self.assertIn("julia-bösch", by_ext)
        mentioned = by_ext["julia-bösch"]
        self.assertIsNone(mentioned.display_name)
        self.assertEqual(mentioned.profile_url, "https://www.linkedin.com/in/julia-bösch")
        self.assertEqual(bundle.conversations[0].participant_external_ids, ("jane-doe",))

    def test_canonicalizes_2_token_thread_ids_and_updates_message_conversation(self) -> None:
        raw_token_capture = RawCapture(
            capture_id="cap-token-conv",
            project_id="ZackKass_LinkedIn",
            platform_id="linkedin",
            platform_connection_id="ZackKass_LinkedIn",
            resource_type="conversation",
            payload_format="captured-html",
            payload_version="1.0",
            payload={
                "conversation": {
                    "externalId": "2-MDI4MTliODUtZTZjMi00MDJkLTg3NDItOWVlOWVmNWZhNmVkXzIwMA==",
                    "namespace": "linkedin:thread",
                    "subject": "Andrew Graf",
                    "participants": [
                        {
                            "externalId": "ACoAAAALtpcB4fU4JHHpWXqQtL5Zt-y-JnDSgqs",
                            "namespace": "linkedin:id",
                            "displayName": "Andrew Graf",
                        }
                    ],
                    "messages": [
                        {
                            "externalId": "urn:li:msg_message:(urn:li:fsd_profile:ACoAAAP4n-kB-sh0lV6o9PjmU22e71wlPvIz-kY,2-MTc5NjkyNDQzNzc5N2I1NzI2MS0xMDAmMDI4MTliODUtZTZjMi00MDJkLTg3NDItOWVlOWVmNWZhNmVkXzIwMA==)",
                            "namespace": "linkedin:urn",
                            "type": "direct_message",
                            "content": "One of the best presentations I've seen. Thank you.",
                            "authorExternalId": "ACoAAAALtpcB4fU4JHHpWXqQtL5Zt-y-JnDSgqs",
                            "authorNamespace": "linkedin:id",
                            "authorDisplayName": "Andrew Graf",
                        }
                    ],
                }
            },
        )
        bundle = LinkedInNormalizer().normalize(raw_token_capture)
        self.assertEqual(
            bundle.conversations[0].external_id,
            "02819b85-e6c2-402d-8742-9ee9ef5fa6ed",
        )
        self.assertEqual(bundle.conversations[0].external_namespace, "linkedin:thread")

        # Also verify upsert_message re-links conversation_id if a message previously belonged to a stale thread
        repo = InMemoryCanonicalRepository()
        old_conv, _ = repo.upsert_conversation(
            platform_id="linkedin",
            external_namespace="linkedin:thread",
            external_id="2-MDI4MTliODUtZTZjMi00MDJkLTg3NDItOWVlOWVmNWZhNmVkXzIwMA==",
            subject="Andrew Graf",
            capture_id="cap-old",
            project_id="ZackKass_LinkedIn",
        )
        msg, _ = repo.upsert_message(
            platform_id="linkedin",
            external_namespace="linkedin:urn",
            external_id="urn:li:msg_message:(urn:li:fsd_profile:ACoAAAP4n-kB-sh0lV6o9PjmU22e71wlPvIz-kY,2-MTc5NjkyNDQzNzc5N2I1NzI2MS0xMDAmMDI4MTliODUtZTZjMi00MDJkLTg3NDItOWVlOWVmNWZhNmVkXzIwMA==)",
            conversation_id=old_conv.id,
            author_identity_id=None,
            message_type="direct_message",
            content="One of the best presentations I've seen. Thank you.",
            capture_id="cap-old",
            project_id="ZackKass_LinkedIn",
        )
        self.assertEqual(msg.conversation_id, old_conv.id)

        IngestorService(repo).ingest(raw_token_capture)
        canonical_conv_ref = repo.external_refs[
            (
                "ZackKass_LinkedIn",
                "linkedin",
                "conversation",
                "linkedin:thread",
                "02819b85-e6c2-402d-8742-9ee9ef5fa6ed",
            )
        ]
        self.assertEqual(
            repo.messages[msg.id].conversation_id,
            canonical_conv_ref.entity_id,
        )

    def test_postgres_reconcile_merges_duplicate_token_and_uuid_conversations(self) -> None:
        from datetime import datetime, timezone

        t0 = datetime(2026, 12, 10, 20, 33, tzinfo=timezone.utc)
        t1 = datetime(2026, 12, 10, 22, 42, tzinfo=timezone.utc)
        state = {
            "conversations": {
                "conv-keeper-token": {
                    "id": "conv-keeper-token",
                    "project_id": "ZackKass_LinkedIn",
                    "platform_id": "linkedin",
                    "subject": "Andrew Graf",
                    "revision": 1,
                    "created_at": t0,
                    "updated_at": t0,
                },
                "conv-loser-uuid": {
                    "id": "conv-loser-uuid",
                    "project_id": "ZackKass_LinkedIn",
                    "platform_id": "linkedin",
                    "subject": "Andrew Graf",
                    "revision": 1,
                    "created_at": t1,
                    "updated_at": t1,
                },
            },
            "messages": {
                "msg-1": {
                    "id": "msg-1",
                    "conversation_id": "conv-keeper-token",
                    "content": "One of the best presentations I've seen.",
                }
            },
            "participants": {("conv-loser-uuid", "ident-1")},
            "intents": {("conv-keeper-token", "fan_mail"), ("conv-loser-uuid", "other_review")},
            "assessments": {"conv-keeper-token": False, "conv-loser-uuid": True},
            "events": set(),
            "replies": {"conv-loser-uuid": ["stale empty draft"]},
            "entity_state": {("Conversation", "conv-loser-uuid")},
            "enrichment_changes": [],
            "canonical_changes": [{"entity_type": "Conversation", "entity_id": "conv-loser-uuid"}],
            "external_refs": {
                (
                    "ZackKass_LinkedIn",
                    "linkedin",
                    "conversation",
                    "linkedin:thread",
                    "2-MDI4MTliODUtZTZjMi00MDJkLTg3NDItOWVlOWVmNWZhNmVkXzIwMA==",
                ): "conv-keeper-token",
                (
                    "ZackKass_LinkedIn",
                    "linkedin",
                    "conversation",
                    "linkedin:thread",
                    "02819b85-e6c2-402d-8742-9ee9ef5fa6ed",
                ): "conv-loser-uuid",
            },
        }

        class _ReconcileCursor:
            def __init__(self) -> None:
                self._one = None
                self._many = []

            def execute(self, sql: str, params: tuple = ()) -> None:
                norm = " ".join(sql.split()).lower()
                self._one = None
                self._many = []
                if "to_regclass" in norm:
                    self._one = {"reg": params[0]}
                elif "from canonical.external_references er join canonical.conversations c" in norm:
                    rows = []
                    for (proj, plat, etype, ns, ext_id), conv_id in state["external_refs"].items():
                        conv = state["conversations"].get(conv_id)
                        if not conv:
                            continue
                        msg_cnt = sum(
                            1 for m in state["messages"].values() if m["conversation_id"] == conv_id
                        )
                        rows.append(
                            {
                                "project_id": proj,
                                "entity_id": conv_id,
                                "external_namespace": ns,
                                "external_id": ext_id,
                                "subject": conv["subject"],
                                "created_at": conv["created_at"],
                                "revision": conv["revision"],
                                "msg_count": msg_cnt,
                            }
                        )
                    self._many = rows
                elif norm.startswith("delete from canonical.external_references"):
                    proj, ns, ext_id = params
                    state["external_refs"].pop((proj, "linkedin", "conversation", ns, ext_id), None)
                elif norm.startswith("insert into canonical.external_references"):
                    proj, eid, ext_id, _ = params
                    state["external_refs"][(proj, "linkedin", "conversation", "linkedin:thread", ext_id)] = eid
                elif norm.startswith("insert into canonical.conversation_participants"):
                    keeper_id, loser_id = params
                    for cid, pid in list(state["participants"]):
                        if cid == loser_id:
                            state["participants"].add((keeper_id, pid))
                elif norm.startswith("delete from canonical.conversation_participants"):
                    state["participants"] = {
                        pair for pair in state["participants"] if pair[0] != params[0]
                    }
                elif norm.startswith("update canonical.messages set conversation_id"):
                    keeper_id, loser_id = params
                    for m in state["messages"].values():
                        if m["conversation_id"] == loser_id:
                            m["conversation_id"] = keeper_id
                elif norm.startswith("update canonical.canonical_changes"):
                    keeper_id, loser_id = params
                    for ch in state["canonical_changes"]:
                        if ch["entity_id"] == loser_id:
                            ch["entity_id"] = keeper_id
                elif norm.startswith("delete from enrichment.conversation_intents"):
                    state["intents"] = {p for p in state["intents"] if p[0] != params[0]}
                elif norm.startswith("delete from enrichment.conversation_assessments"):
                    state["assessments"].pop(params[0], None)
                elif norm.startswith("delete from enrichment.reply_suggestions"):
                    state["replies"].pop(params[0], None)
                elif norm.startswith("delete from enrichment.entity_state"):
                    state["entity_state"].discard(("Conversation", params[0]))
                elif norm.startswith("delete from canonical.conversations"):
                    state["conversations"].pop(params[0], None)

            def fetchone(self):
                return self._one

            def fetchall(self):
                return list(self._many)

            def close(self) -> None:
                pass

        class _ReconcileConn:
            def cursor(self) -> _ReconcileCursor:
                return _ReconcileCursor()

            def commit(self) -> None:
                pass

            def rollback(self) -> None:
                pass

            def close(self) -> None:
                pass

        repo = PostgresCanonicalRepository("postgresql://test", connect_fn=lambda _: _ReconcileConn())
        summary = repo.reconcile_linkedin_conversation_threads()
        self.assertEqual(summary["groups_reconciled"], 1)
        self.assertEqual(summary["conversations_merged"], 1)
        self.assertEqual(summary["messages_moved"], 0)
        # Keeper retained all its messages + intents, absorbed loser's participants & changes
        self.assertEqual(list(state["conversations"].keys()), ["conv-keeper-token"])
        self.assertEqual(state["messages"]["msg-1"]["conversation_id"], "conv-keeper-token")
        self.assertIn(("conv-keeper-token", "ident-1"), state["participants"])
        # Empty duplicate's bogus enrichments were dropped rather than merged onto keeper
        self.assertEqual(state["intents"], {("conv-keeper-token", "fan_mail")})
        self.assertEqual(state["assessments"], {"conv-keeper-token": False})
        self.assertEqual(state["replies"], {})
        self.assertEqual(
            state["external_refs"],
            {
                (
                    "ZackKass_LinkedIn",
                    "linkedin",
                    "conversation",
                    "linkedin:thread",
                    "02819b85-e6c2-402d-8742-9ee9ef5fa6ed",
                ): "conv-keeper-token"
            },
        )

    def test_notifications_idempotency_mentions_separation_and_out_of_order_linking(self) -> None:
        repo = InMemoryCanonicalRepository()
        service = IngestorService(repo)

        # 1. Notification arrives FIRST (unread, 10 reactions, 1h ago) before post capture
        notif_cap_1 = RawCapture.from_dict(
            {
                "captureId": "cap-notif-1",
                "projectId": "ZackKass_LinkedIn",
                "platformId": "linkedin",
                "platformConnectionId": "zackkass",
                "resourceType": "notifications",
                "capturedAt": "2026-12-16T18:00:00Z",
                "payloadFormat": "captured-html",
                "payloadVersion": "1.0",
                "payload": {
                    "url": "https://www.linkedin.com/notifications/",
                    "viewer": {
                        "externalId": "ACoAAAP4n-kB-sh0lV6o9PjmU22e71wlPvIz-kY",
                        "namespace": "linkedin:id",
                        "vanityName": "zackkass",
                        "displayName": "Zack Kass",
                    },
                    "notifications": [
                        {
                            "externalId": "notif:mention:urn:li:activity:7538981316499906560:actor:ryan-kelly",
                            "notificationType": "mention",
                            "summary": "Unread notification. Ryan Kelly mentioned you in a post. 10 reactions 1h Apparently, if you post every day...",
                            "targetUrl": "https://www.linkedin.com/feed/foryou/?highlightedUpdateUrn=urn%3Ali%3Aactivity%3A7538981316499906560&highlightedUpdateType=MENTIONED_YOU_IN_THIS",
                            "relatedObjectType": "Conversation",
                            "relatedObjectExternalId": "urn:li:activity:7538981316499906560",
                            "isRead": False,
                            "relativeTimestamp": "1h",
                            "actor": {
                                "externalId": "ryan-kelly",
                                "namespace": "linkedin:vanity",
                                "identityType": "person",
                                "vanityName": "ryan-kelly",
                                "profileUrl": "https://www.linkedin.com/in/ryan-kelly",
                                "displayName": "Ryan Kelly",
                            },
                        }
                    ],
                },
            }
        )
        res1 = service.ingest(notif_cap_1)
        self.assertFalse(res1.quarantined)
        self.assertEqual(len(repo.notifications), 1)
        notif = next(iter(repo.notifications.values()))
        self.assertEqual(notif.type, "mention")
        self.assertEqual(notif.related_object_id, "urn:li:activity:7538981316499906560")
        self.assertIsNone(notif.read_at)
        self.assertIsNotNone(notif.actor_identity_id)

        # 2. Reload sweep later with changed reaction count (14 reactions -> 2h) and STILL unread:
        # Must keep single row AND emit NO spurious UPDATE!
        notif_cap_replay = RawCapture.from_dict(
            {
                "captureId": "cap-notif-2",
                "projectId": "ZackKass_LinkedIn",
                "platformId": "linkedin",
                "platformConnectionId": "zackkass",
                "resourceType": "notifications",
                "capturedAt": "2026-12-16T19:00:00Z",
                "payloadFormat": "captured-html",
                "payloadVersion": "1.0",
                "payload": {
                    "url": "https://www.linkedin.com/notifications/",
                    "viewer": notif_cap_1.payload["viewer"],
                    "notifications": [
                        {
                            "notificationType": "mention",
                            "summary": "Unread notification. Ryan Kelly mentioned you in a post. 14 reactions 2h Apparently, if you post every day...",
                            "targetUrl": "https://www.linkedin.com/feed/update/urn:li:activity:7538981316499906560/",
                            "isRead": False,
                            "relativeTimestamp": "2h",
                            "actor": notif_cap_1.payload["notifications"][0]["actor"],
                        }
                    ],
                },
            }
        )
        res2 = service.ingest(notif_cap_replay)
        self.assertEqual(len(repo.notifications), 1)
        self.assertEqual([c for c in res2.changes if c.entity_type == "Notification"], [])
        self.assertEqual(notif.revision, 1)

        # 3. Highlighted post capture arrives AFTER notification -> links notification.related_object_id
        # to canonical Conversation UUID, sets conversation_type='feed_post', creates comment parent link,
        # and keeps @mentions SEPARATE from canonical.conversation_participants!
        post_cap = RawCapture.from_dict(
            {
                "captureId": "cap-post-1",
                "projectId": "ZackKass_LinkedIn",
                "platformId": "linkedin",
                "platformConnectionId": "zackkass",
                "resourceType": "post",
                "capturedAt": "2026-12-16T19:05:00Z",
                "payloadFormat": "captured-html",
                "payloadVersion": "1.0",
                "payload": {
                    "captureScope": "linkedin-post",
                    "conversation": {
                        "externalId": "urn:li:activity:7538981316499906560",
                        "namespace": "linkedin:post",
                        "conversationType": "feed_post",
                        "subject": "Ryan Kelly: Full post",
                        "sourceUrl": "https://www.linkedin.com/feed/update/urn:li:activity:7538981316499906560/",
                        "activityUrn": "urn:li:activity:7538981316499906560",
                        "participants": [
                            {
                                "externalId": "ryan-kelly",
                                "namespace": "linkedin:vanity",
                                "identityType": "person",
                                "vanityName": "ryan-kelly",
                                "displayName": "Ryan Kelly",
                                "profileUrl": "https://www.linkedin.com/in/ryan-kelly",
                            },
                            {
                                "externalId": "claire-boston",
                                "namespace": "linkedin:vanity",
                                "identityType": "person",
                                "vanityName": "claire-boston",
                                "displayName": "Claire Boston",
                                "profileUrl": "https://www.linkedin.com/in/claire-boston",
                            },
                        ],
                        "messages": [
                            {
                                "externalId": "urn:li:activity:7538981316499906560:post",
                                "namespace": "linkedin:post",
                                "type": "feed_post",
                                "content": "Big shoutout to @Zack Kass and @The Wall Street Journal!",
                                "authorExternalId": "ryan-kelly",
                                "authorNamespace": "linkedin:vanity",
                                "authorDisplayName": "Ryan Kelly",
                                "relativeTimestamp": "2h",
                                "mentions": [
                                    {
                                        "mentionText": "Zack Kass",
                                        "targetExternalId": "zackkass",
                                        "targetNamespace": "linkedin:vanity",
                                        "identityType": "person",
                                        "displayName": "Zack Kass",
                                        "targetUrl": "https://www.linkedin.com/in/zackkass",
                                    },
                                    {
                                        "mentionText": "The Wall Street Journal",
                                        "targetExternalId": "wall-street-journal",
                                        "targetNamespace": "linkedin:vanity",
                                        "identityType": "organization",
                                        "displayName": "The Wall Street Journal",
                                        "targetUrl": "https://www.linkedin.com/company/wall-street-journal",
                                    },
                                ],
                            },
                            {
                                "externalId": "urn:li:comment:999",
                                "namespace": "linkedin:comment",
                                "type": "comment",
                                "parentExternalId": "urn:li:activity:7538981316499906560:post",
                                "content": "So true!",
                                "authorExternalId": "claire-boston",
                                "authorNamespace": "linkedin:vanity",
                                "authorDisplayName": "Claire Boston",
                                "relativeTimestamp": "30m",
                                "mentions": [],
                            },
                        ],
                    },
                },
            }
        )
        res3 = service.ingest(post_cap)
        self.assertFalse(res3.quarantined)
        self.assertEqual(len(repo.conversations), 1)
        post_conv = next(iter(repo.conversations.values()))
        self.assertEqual(post_conv.conversation_type, "feed_post")
        # Notification linked retroactively to Conversation UUID!
        self.assertEqual(notif.related_object_id, post_conv.id)
        # Comment linked to parent post message!
        comment_msg = next(m for m in repo.messages.values() if m.type == "comment")
        post_msg = next(m for m in repo.messages.values() if m.type == "feed_post")
        self.assertEqual(comment_msg.parent_message_id, post_msg.id)
        # Participants = ONLY Ryan Kelly & Claire Boston (authors); Zack Kass & WSJ are ONLY in mentions!
        participant_ext_ids = {
            repo.identities[pid].vanity_name or repo.identities[pid].id
            for (cid, pid) in repo.participants
            if cid == post_conv.id
        }
        self.assertEqual(participant_ext_ids, {"ryan-kelly", "claire-boston"})
        mention_types = {
            repo.identities[mn.mentioned_identity_id].vanity_name: repo.identities[mn.mentioned_identity_id].identity_type
            for mn in repo.mentions.values()
        }
        self.assertEqual(
            mention_types,
            {"zackkass": "person", "wall-street-journal": "organization"},
        )

        # 4. Subsequent notifications capture showing item was READ transitions read_at once without duplicating rows
        notif_cap_read = RawCapture.from_dict(
            {
                "captureId": "cap-notif-3",
                "projectId": "ZackKass_LinkedIn",
                "platformId": "linkedin",
                "platformConnectionId": "zackkass",
                "resourceType": "notifications",
                "capturedAt": "2026-12-16T19:10:00Z",
                "payloadFormat": "captured-html",
                "payloadVersion": "1.0",
                "payload": {
                    "url": "https://www.linkedin.com/notifications/",
                    "viewer": notif_cap_1.payload["viewer"],
                    "notifications": [
                        {
                            "notificationType": "mention",
                            "summary": "Ryan Kelly mentioned you in a post. 14 reactions 2h Apparently, if you post every day...",
                            "targetUrl": "https://www.linkedin.com/feed/update/urn:li:activity:7538981316499906560/",
                            "isRead": True,
                            "relativeTimestamp": "2h",
                            "actor": notif_cap_1.payload["notifications"][0]["actor"],
                        }
                    ],
                },
            }
        )
        res4 = service.ingest(notif_cap_read)
        self.assertEqual(len(repo.notifications), 1)
        self.assertIsNotNone(notif.read_at)
        self.assertEqual(notif.related_object_id, post_conv.id)
        self.assertEqual([c.operation for c in res4.changes if c.entity_type == "Notification"], [ChangeOperation.UPDATE])

        # 5. HTML-only fallback for scoped notifications & highlighted post also normalizes cleanly
        html_notif_bundle = LinkedInNormalizer().normalize(
            RawCapture.from_dict(
                {
                    "captureId": "cap-notif-html",
                    "platformId": "linkedin",
                    "platformConnectionId": "zackkass",
                    "resourceType": "notifications",
                    "payloadFormat": "captured-html",
                    "payloadVersion": "1.0",
                    "payload": {
                        "html": '<html data-kass-capture-scope="linkedin-notifications" data-kass-url="https://www.linkedin.com/notifications/"><main><a href="https://www.linkedin.com/feed/foryou/?highlightedUpdateUrn=urn%3Ali%3Aactivity%3A7538981316499906560&highlightedUpdateType=MENTIONED_YOU_IN_THIS">Ryan Kelly mentioned you</a></main></html>'
                    },
                }
            )
        )
        self.assertEqual(len(html_notif_bundle.notifications), 1)
        self.assertEqual(html_notif_bundle.notifications[0].notification_type, "mention")
        self.assertEqual(
            html_notif_bundle.notifications[0].related_object_external_id,
            "urn:li:activity:7538981316499906560",
        )

        html_post_bundle = LinkedInNormalizer().normalize(
            RawCapture.from_dict(
                {
                    "captureId": "cap-post-html",
                    "platformId": "linkedin",
                    "platformConnectionId": "zackkass",
                    "resourceType": "post",
                    "payloadFormat": "captured-html",
                    "payloadVersion": "1.0",
                    "payload": {
                        "html": '<html data-kass-capture-scope="linkedin-post" data-activity-urn="urn:li:activity:7538981316499906560"><main><p>Full highlighted post text mentioning Zack Kass</p></main></html>'
                    },
                }
            )
        )
        self.assertEqual(html_post_bundle.conversations[0].conversation_type, "feed_post")
        self.assertEqual(
            html_post_bundle.conversations[0].external_id,
            "urn:li:activity:7538981316499906560",
        )

        # HTML-only post capture still recovers post author (participant) and inline mentions separately
        html_post_with_links = LinkedInNormalizer().normalize(
            RawCapture.from_dict(
                {
                    "captureId": "cap-post-html-links",
                    "platformId": "linkedin",
                    "platformConnectionId": "zackkass",
                    "resourceType": "post",
                    "payloadFormat": "captured-html",
                    "payloadVersion": "1.0",
                    "payload": {
                        "html": (
                            '<html data-kass-capture-scope="linkedin-post" '
                            'data-activity-urn="urn:li:activity:7539000000000000001"><main>'
                            '<a href="https://www.linkedin.com/in/lucas-medeiros/">Lucas de Medeiros Henrique</a>'
                            '<p>A <a href="https://www.linkedin.com/in/cristina-junqueira/">Cristina Junqueira</a> e '
                            'o <a href="https://www.linkedin.com/in/zackkass/">Zack Kass</a> falaram disso.</p>'
                            '</main></html>'
                        )
                    },
                }
            )
        )
        conv = html_post_with_links.conversations[0]
        self.assertEqual(conv.participant_external_ids, ("lucas-medeiros",))
        self.assertEqual(conv.messages[0].author_external_id, "lucas-medeiros")
        self.assertEqual(
            [m.target_identity_external_id for m in html_post_with_links.mentions],
            ["cristina-junqueira", "zackkass"],
        )


if __name__ == "__main__":
    unittest.main()
