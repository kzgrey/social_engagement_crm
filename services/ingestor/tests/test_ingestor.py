from __future__ import annotations

import json
from pathlib import Path
import tempfile
import unittest

from kass_contracts import ChangeOperation, RawCapture
from kass_ingestor import IngestorService, InMemoryCanonicalRepository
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


if __name__ == "__main__":
    unittest.main()
