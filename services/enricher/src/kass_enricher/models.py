from __future__ import annotations

from dataclasses import asdict, dataclass, field
from datetime import datetime, timezone
from typing import Any, Optional

from kass_contracts import AssignmentSource


CONVERSATION_ENRICHMENT_PIPELINE = "conversation_enrichment"
NOTIFICATION_ENRICHMENT_PIPELINE = "notification_enrichment"
PERSON_RESOLUTION_PIPELINE = "person_resolution"
PERSON_NAME_NORMALIZATION_PIPELINE = "person_name_normalization"


def is_other_review_intent(intent_id: Optional[str]) -> bool:
    """Return True when `intent_id` represents any `other_review` triage bucket."""
    if not intent_id:
        return False
    return intent_id == "other_review" or intent_id.startswith("other_review.")


DEFAULT_INTENTS: tuple[tuple[str, str, str], ...] = (
    # Existing top-level codes (preserved)
    (
        "speaking_request",
        "Speaking request",
        "Inquiries about keynotes, panels, conferences, or speaking appearances.",
    ),
    (
        "fan_mail",
        "Fan mail",
        "Appreciation, praise, or reader/listener feedback without a commercial ask.",
    ),
    (
        "advisory_request",
        "Advisory request",
        "Requests for strategic advice, advisor/board roles, or mentoring.",
    ),
    (
        "testimonial",
        "Testimonial",
        "Positive endorsement or quote about a talk, book, or collaboration.",
    ),
    (
        "business_opportunity",
        "Business opportunity",
        "Commercial partnerships, investments, consulting, or revenue proposals.",
    ),
    (
        "post_event_engagement",
        "Post-event engagement",
        "Follow-ups referencing a recent event, conference, or talk.",
    ),
    (
        "media_request",
        "Media or interview request",
        "Podcasts, press, interviews, articles, or video features.",
    ),
    (
        "general_networking",
        "General networking",
        "Warm introductions, catch-ups, or general relationship building.",
    ),
    (
        "other_review",
        "Other or requires review",
        "Ambiguous or multi-topic outreach needing staff triage.",
    ),
    # Extended granular taxonomy
    ("speaking_request.keynote", "Keynote address", "Invites the speaker to deliver a featured address."),
    ("speaking_request.panel", "Panel appearance", "Invites the speaker to join a panel as a participant."),
    ("speaking_request.fireside_chat", "Fireside chat", "Requests an onstage conversation with an interviewer."),
    ("speaking_request.moderation", "Event moderation", "Asks the speaker to lead a panel or discussion."),
    ("speaking_request.webinar", "Webinar appearance", "Invites the speaker to present at an online seminar."),
    ("speaking_request.guest_lecture", "Guest lecture", "Requests a lecture for a class or academic program."),
    ("speaking_request.commencement", "Commencement address", "Invites the speaker to address a graduating class."),
    ("speaking_request.conference", "Conference appearance", "Requests a conference talk without specifying the format."),
    ("speaking_request.private_event", "Private event talk", "Requests a talk for a private or internal audience."),
    ("fan_mail.appreciation", "General appreciation", "Expresses thanks or admiration without a specific request."),
    ("fan_mail.personal_impact", "Personal impact", "Describes how the work changed a decision or an outcome."),
    ("fan_mail.inspiration", "Inspiration", "Shares how the work inspired an idea or ambition."),
    ("fan_mail.congratulations", "Congratulations", "Celebrates an achievement, award, or milestone."),
    ("fan_mail.reader_feedback", "Reader response", "Shares a personal reaction to a book, article, or newsletter."),
    ("fan_mail.listener_feedback", "Listener response", "Shares a personal reaction to a talk, podcast, or interview."),
    ("advisory_request.board_seat", "Board appointment", "Offers a seat on a governing board."),
    ("advisory_request.advisory_board", "Advisory board invitation", "Invites the recipient to join an advisory board."),
    ("advisory_request.strategic_advisor", "Strategic advisory role", "Proposes an ongoing role advising an organization."),
    ("advisory_request.mentorship", "Mentorship request", "Seeks recurring personal or professional guidance."),
    ("advisory_request.informal_advice", "Informal advice", "Asks for guidance on a specific decision or situation."),
    ("advisory_request.government_advisory", "Government advisory role", "Seeks advice for a public agency or policy initiative."),
    ("testimonial.speaking_testimonial", "Speaking testimonial", "Offers an endorsement of a talk or speaking performance."),
    ("testimonial.consulting_testimonial", "Consulting testimonial", "Endorses the quality or results of consulting work."),
    ("testimonial.book_review", "Book endorsement", "Shares a favorable review or recommendation of a book."),
    ("testimonial.professional_endorsement", "Professional endorsement", "Recommends the recipient based on working together."),
    ("testimonial.success_story", "Success story", "Reports results achieved by applying the recipient's ideas."),
    ("business_opportunity.partnership", "Business partnership", "Proposes commercial collaboration between organizations."),
    ("business_opportunity.joint_venture", "Joint venture", "Proposes jointly creating and operating a new venture."),
    ("business_opportunity.investment_proposal", "Funding offer", "Offers to invest in the recipient's venture."),
    ("business_opportunity.investment_invitation", "Investment invitation", "Invites the recipient to invest in another venture."),
    ("business_opportunity.sponsorship", "Sponsorship proposal", "Proposes funding in exchange for visibility or association."),
    ("business_opportunity.brand_ambassadorship", "Brand ambassador role", "Proposes an ongoing role representing a brand."),
    ("business_opportunity.revenue_sharing", "Revenue sharing", "Proposes splitting proceeds from a commercial activity."),
    ("post_event_engagement.attendee_followup", "Attendee follow-up", "Continues a conversation an attendee began at an event."),
    ("post_event_engagement.organizer_followup", "Organizer follow-up", "Follows up as the host after a completed appearance."),
    ("post_event_engagement.thank_you", "Event thank-you", "Thanks the recipient for participating in an event."),
    ("post_event_engagement.event_feedback", "Event feedback", "Shares reactions to a session, audience, or event experience."),
    ("post_event_engagement.reconnection", "Post-event reconnection", "Seeks to reconnect after meeting at an event."),
    ("media_request.podcast", "Podcast interview", "Invites the recipient to appear on a podcast."),
    ("media_request.television", "Television interview", "Requests an appearance on a television program."),
    ("media_request.radio", "Radio interview", "Requests an interview for a radio broadcast."),
    ("media_request.print_interview", "Print interview", "Requests an interview for a written publication."),
    ("media_request.video_interview", "Video interview", "Requests a filmed interview for a video channel or series."),
    ("media_request.documentary", "Documentary appearance", "Requests participation in a documentary production."),
    ("media_request.expert_commentary", "Expert commentary", "Seeks an expert quote or analysis for a story."),
    ("media_request.press_inquiry", "Press inquiry", "Requests a response or statement on behalf of a news outlet."),
    ("media_request.fact_check", "Media fact-check", "Asks to verify facts or quotes before publication."),
    ("general_networking.connection_request", "Connection request", "Asks to connect or exchange contact details."),
    ("general_networking.warm_introduction", "Warm introduction", "Introduces the recipient to someone through a mutual contact."),
    ("general_networking.reconnection", "Reconnection", "Reopens contact after a period without communication."),
    ("general_networking.coffee_meeting", "Informal meeting", "Suggests coffee or a casual call without a defined agenda."),
    ("general_networking.relationship_building", "Relationship building", "Seeks to build a professional relationship over time."),
    ("general_networking.peer_outreach", "Peer outreach", "Initiates an exchange with a professional peer."),
    ("consulting_request.strategy_session", "Strategy session", "Requests a working session on a business decision."),
    ("consulting_request.executive_briefing", "Executive briefing", "Seeks a tailored briefing for senior leadership."),
    ("consulting_request.workshop", "Consulting workshop", "Requests a facilitated session to solve a specific problem."),
    ("consulting_request.organizational_assessment", "Organizational assessment", "Requests an evaluation of capabilities or readiness."),
    ("consulting_request.project_engagement", "Consulting project", "Proposes a defined scope of work with deliverables."),
    ("consulting_request.retainer", "Consulting retainer", "Seeks recurring access to consulting services for a fee."),
    ("consulting_request.corporate_training", "Corporate training", "Requests a program to teach employees specific skills."),
    ("endorsement_request.book_blurb", "Book blurb", "Asks for a promotional quote for a book."),
    ("endorsement_request.product_endorsement", "Product endorsement", "Asks for a public recommendation of a product or service."),
    ("endorsement_request.professional_reference", "Professional reference", "Asks the recipient to serve as a professional reference."),
    ("endorsement_request.linkedin_recommendation", "LinkedIn recommendation", "Requests a written recommendation on LinkedIn."),
    ("endorsement_request.public_statement", "Public statement of support", "Seeks public support for a position, person, or initiative."),
    ("endorsement_request.social_amplification", "Social media promotion", "Asks the recipient to share or promote an existing post."),
    ("endorsement_request.reader_book_review", "Reader book review", "Asks the recipient or readers to post a book review or rating on Amazon, Goodreads, or a retail platform."),
    ("introduction_request.investor_introduction", "Investor introduction", "Requests an introduction to a potential investor."),
    ("introduction_request.executive_introduction", "Executive introduction", "Requests access to a business leader or decision-maker."),
    ("introduction_request.media_introduction", "Media introduction", "Requests an introduction to a journalist, producer, or host."),
    ("introduction_request.speaker_referral", "Speaker referral", "Asks for a recommendation or introduction to another speaker."),
    ("introduction_request.professional_referral", "Professional referral", "Seeks a referral to a professional or service provider."),
    ("information_request.subject_matter_question", "Subject matter question", "Asks for a factual explanation within the recipient's field."),
    ("information_request.opinion_request", "Opinion request", "Seeks the recipient's view on a topic or development."),
    ("information_request.prediction_request", "Prediction request", "Asks how a trend or situation is likely to develop."),
    ("information_request.recommendation_request", "Recommendation request", "Asks which tool, approach, or option the recipient prefers."),
    ("information_request.clarification", "Clarification request", "Asks what the recipient meant by a previous statement."),
    ("information_request.technical_question", "Technical question", "Asks how a specific technical method or system works."),
    ("resource_request.presentation_slides", "Presentation slides", "Requests a copy of a presentation or slide deck."),
    ("resource_request.event_recording", "Event recording", "Requests access to a recording of a session or appearance."),
    ("resource_request.research_paper", "Research paper", "Asks for a study, citation, or supporting evidence."),
    ("resource_request.reading_list", "Reading list", "Requests suggested books, articles, or other reading."),
    ("resource_request.article_link", "Article link", "Requests a link to a particular article or post."),
    ("resource_request.speaker_bio", "Speaker biography", "Requests an official biography or introduction."),
    ("resource_request.headshot", "Headshot", "Requests a portrait or publicity photograph."),
    ("event_invitation.conference_attendance", "Conference attendance", "Invites the recipient to attend a conference as a guest."),
    ("event_invitation.private_dinner", "Private dinner", "Invites the recipient to a hosted dinner."),
    ("event_invitation.roundtable", "Roundtable invitation", "Invites the recipient to a group discussion as a peer."),
    ("event_invitation.networking_event", "Networking event", "Invites the recipient to a professional social gathering."),
    ("event_invitation.award_ceremony", "Award ceremony", "Invites the recipient to attend or receive an award."),
    ("event_invitation.vip_invitation", "VIP invitation", "Offers special guest access or hospitality at an event."),
    ("publishing_request.guest_article", "Guest article", "Invites the recipient to write an article for a publication."),
    ("publishing_request.op_ed", "Opinion piece", "Requests a signed opinion piece on a specific issue."),
    ("publishing_request.foreword", "Book foreword", "Asks the recipient to write an introduction to a book."),
    ("publishing_request.book_deal", "Book deal", "Proposes a publishing agreement for a book."),
    ("publishing_request.coauthorship", "Coauthorship", "Proposes writing a work together and sharing author credit."),
    ("publishing_request.newsletter_contribution", "Newsletter contribution", "Requests original material for a newsletter."),
    ("research_request.academic_study", "Academic study", "Invites participation in a university research study."),
    ("research_request.industry_research", "Industry research", "Seeks input for a market study or industry report."),
    ("research_request.survey", "Survey participation", "Requests responses to a structured questionnaire."),
    ("research_request.expert_network", "Expert network consultation", "Seeks a research call arranged through an expert network."),
    ("research_request.research_collaboration", "Research collaboration", "Proposes jointly designing or conducting research."),
    ("rights_request.quote_permission", "Quotation permission", "Asks to reproduce an existing quote or excerpt."),
    ("rights_request.recording_permission", "Recording permission", "Asks to record a talk, interview, or appearance."),
    ("rights_request.content_republication", "Republication permission", "Asks to republish an article, recording, or clip."),
    ("rights_request.translation_rights", "Translation rights", "Seeks permission to translate and distribute a work."),
    ("rights_request.name_and_likeness", "Name and likeness rights", "Asks to use the recipient's name, image, or likeness."),
    ("rights_request.commercial_licensing", "Commercial licensing", "Seeks a license to use material in a commercial offering."),
    ("book_request.bulk_purchase", "Bulk book purchase", "Inquires about ordering multiple copies or volume pricing."),
    ("book_request.signed_copy", "Signed copy", "Requests an autographed or personalized book."),
    ("book_request.book_signing", "Book signing", "Invites the author to attend a signing."),
    ("book_request.distribution", "Book distribution", "Asks about stocking, sourcing, or distributing a book."),
    ("book_request.review_copy", "Review copy", "Requests a copy for review or editorial coverage."),
    ("book_request.book_club", "Book club participation", "Requests author participation in a book club discussion."),
    ("philanthropy_request.donation", "Donation request", "Asks for a contribution of money, goods, or services."),
    ("philanthropy_request.fundraising", "Fundraising request", "Seeks help raising funds from others for a cause."),
    ("philanthropy_request.charity_appearance", "Charity appearance", "Requests participation in a charitable event."),
    ("philanthropy_request.pro_bono_engagement", "Pro bono engagement", "Requests professional work at no charge for a cause."),
    ("philanthropy_request.cause_support", "Cause advocacy", "Asks the recipient to advocate for a charitable cause."),
    ("career_request.employment", "Job inquiry", "Seeks a job with the recipient or their organization."),
    ("career_request.internship", "Internship inquiry", "Seeks an internship or student placement."),
    ("career_request.job_referral", "Job referral", "Requests a referral for an employment opportunity."),
    ("career_request.recruitment", "Recruiting outreach", "Invites the recipient to consider a job or executive role."),
    ("career_request.resume_review", "Resume review", "Asks for feedback on a resume or professional profile."),
    ("vendor_pitch.software_sales", "Software sales pitch", "Offers software, a subscription, or a technology platform."),
    ("vendor_pitch.marketing_services", "Marketing services pitch", "Offers advertising, branding, or marketing services."),
    ("vendor_pitch.lead_generation", "Lead generation pitch", "Offers prospects, sales appointments, or outbound campaigns."),
    ("vendor_pitch.agency_services", "Agency services pitch", "Offers outsourced work through a service agency."),
    ("vendor_pitch.financial_services", "Financial services pitch", "Offers banking, insurance, investment, or wealth services."),
    ("vendor_pitch.product_demo", "Product demo invitation", "Asks the recipient to attend a product demonstration."),
    ("representation_request.speaker_bureau", "Speaker bureau", "Offers to represent the speaker for paid appearances."),
    ("representation_request.talent_agent", "Talent representation", "Offers to negotiate appearances or entertainment deals."),
    ("representation_request.literary_agent", "Literary representation", "Offers to represent the author in publishing negotiations."),
    ("representation_request.public_relations", "Public relations", "Offers to manage press relations or public communications."),
    ("representation_request.management_services", "Personal management", "Offers to manage the recipient's professional activities."),
    ("engagement_coordination.availability", "Availability inquiry", "Checks dates for a proposed engagement."),
    ("engagement_coordination.scheduling", "Scheduling", "Arranges the date and time of an engagement."),
    ("engagement_coordination.fee_negotiation", "Fees and negotiation", "Requests a fee quote or proposes changes to compensation."),
    ("engagement_coordination.travel", "Travel arrangements", "Coordinates flights, transport, or travel itineraries."),
    ("engagement_coordination.accommodations", "Lodging arrangements", "Coordinates hotels or other overnight arrangements."),
    ("engagement_coordination.agenda", "Agenda planning", "Coordinates session timing, sequence, or discussion topics."),
    ("engagement_coordination.technical_requirements", "Technical requirements", "Coordinates staging, audiovisual needs, or platform access."),
    ("engagement_coordination.preparation", "Engagement preparation", "Arranges a briefing, rehearsal, or preparation call."),
    ("engagement_coordination.rescheduling", "Rescheduling", "Requests a change to a previously agreed date or time."),
    ("engagement_coordination.cancellation", "Cancellation", "Cancels an engagement or asks to withdraw."),
    ("commercial_admin.contract", "Contract administration", "Requests a contract, revisions, approval, or signature."),
    ("commercial_admin.nda", "Confidentiality agreement", "Requests review or execution of a nondisclosure agreement."),
    ("commercial_admin.procurement", "Procurement", "Coordinates purchase orders or purchasing approvals."),
    ("commercial_admin.vendor_onboarding", "Vendor onboarding", "Requests registration in a client's supplier system."),
    ("commercial_admin.invoice", "Invoicing", "Requests, submits, or corrects an invoice."),
    ("commercial_admin.payment_status", "Payment status", "Checks or confirms whether a payment has been made."),
    ("commercial_admin.tax_documentation", "Tax documentation", "Requests or supplies tax forms or related records."),
    ("content_feedback.agreement", "Substantive agreement", "Supports a specific claim and explains why."),
    ("content_feedback.disagreement", "Substantive disagreement", "Challenges a claim or conclusion in published material."),
    ("content_feedback.constructive_criticism", "Constructive criticism", "Suggests improvements to the content or presentation."),
    ("content_feedback.counterargument", "Counterargument", "Presents evidence or reasoning against a specific argument."),
    ("content_feedback.additional_perspective", "Additional perspective", "Contributes relevant context, examples, or experience."),
    ("correction_request.factual_error", "Factual correction", "Requests a change to an inaccurate factual statement."),
    ("correction_request.misquotation", "Quotation correction", "Reports that someone's words were quoted incorrectly."),
    ("correction_request.misattribution", "Attribution correction", "Reports that material was credited to the wrong source."),
    ("correction_request.content_removal", "Content removal", "Asks for material to be deleted or taken down."),
    ("correction_request.retraction", "Retraction", "Asks for a published claim to be formally withdrawn."),
    ("personal_correspondence.check_in", "Personal check-in", "Reaches out privately to ask how the recipient is doing."),
    ("personal_correspondence.personal_update", "Personal update", "Shares personal or family news outside a work context."),
    ("personal_correspondence.social_plans", "Personal plans", "Arranges time together with friends or family."),
    ("reputation_alert.impersonation", "Impersonation report", "Reports an account or person posing as the recipient."),
    ("reputation_alert.misinformation", "Misinformation report", "Flags false claims circulating about the recipient."),
    ("reputation_alert.unauthorized_endorsement", "Unauthorized endorsement", "Reports a false claim that the recipient endorses something."),
    ("reputation_alert.fraud_report", "Fraud report", "Reports a suspected scam involving the recipient's identity."),
    ("reputation_alert.negative_publicity", "Negative publicity", "Flags adverse coverage or public criticism for attention."),
    ("other_review.ambiguous", "Unclear intent", "The sender's purpose cannot be determined from the message."),
    ("other_review.multi_topic", "Multiple competing intents", "Several requests are clear but no primary one stands out."),
    ("other_review.unclassified", "Unclassified intent", "The sender's purpose is clear but no listed intent fits."),
    (
        "social_engagement.post_mention",
        "Post mention",
        "Tags or @mentions the recipient inside a LinkedIn post without an explicit commercial or scheduling ask.",
    ),
    (
        "social_engagement.comment_mention",
        "Comment mention",
        "Tags or @mentions the recipient inside a comment or reply thread.",
    ),
    (
        "social_engagement.content_share",
        "Content share or repost",
        "Shares, quotes, or amplifies the recipient's book, talk, article, or work in a public post.",
    ),
)


@dataclass(frozen=True)
class ConversationParticipantRecord:
    identity_id: str
    person_id: Optional[str] = None
    display_name: Optional[str] = None
    vanity_name: Optional[str] = None
    profile_url: Optional[str] = None
    identity_type: str = "person"


@dataclass(frozen=True)
class ConversationMessageRecord:
    id: str
    content: str
    author_identity_id: Optional[str] = None
    author_display_name: Optional[str] = None
    author_vanity_name: Optional[str] = None
    author_profile_url: Optional[str] = None
    author_identity_type: str = "person"
    relative_timestamp: Optional[str] = None
    created_at: Optional[datetime] = None
    updated_at: Optional[datetime] = None


@dataclass
class ConversationContext:
    conversation_id: str
    project_id: str
    platform_id: str
    subject: Optional[str]
    revision: int
    updated_at: datetime
    participants: list[ConversationParticipantRecord] = field(default_factory=list)
    messages: list[ConversationMessageRecord] = field(default_factory=list)
    owner_identity_ids: frozenset[str] = field(default_factory=frozenset)

    @property
    def latest_source_updated_at(self) -> datetime:
        latest = self.updated_at
        for msg in self.messages:
            if msg.updated_at and msg.updated_at > latest:
                latest = msg.updated_at
        return latest

    def format_transcript(self, max_chars: int = 12000) -> str:
        lines: list[str] = []
        if self.subject:
            lines.append(f"Subject: {self.subject}")
        if self.participants:
            names = [
                p.display_name or p.vanity_name or p.identity_id
                for p in self.participants
            ]
            lines.append(f"Participants: {', '.join(names)}")
        for msg in self.messages:
            author = (
                msg.author_display_name
                or msg.author_vanity_name
                or msg.author_identity_id
                or "Unknown"
            )
            ts = f" [{msg.relative_timestamp}]" if msg.relative_timestamp else ""
            lines.append(f"{author}{ts}: {msg.content}")
        text = "\n".join(lines).strip()
        if len(text) > max_chars:
            return text[-max_chars:]
        return text


@dataclass
class NotificationContext:
    notification_id: str
    project_id: str
    platform_id: str
    recipient_identity_id: str
    notification_type: str
    revision: int
    updated_at: datetime
    created_at: datetime
    actor_identity_id: Optional[str] = None
    actor_display_name: Optional[str] = None
    actor_vanity_name: Optional[str] = None
    actor_profile_url: Optional[str] = None
    summary: Optional[str] = None
    target_url: Optional[str] = None
    related_object_type: Optional[str] = None
    related_object_id: Optional[str] = None
    related_conversation_subject: Optional[str] = None
    related_post_content: Optional[str] = None
    related_conversation_updated_at: Optional[datetime] = None
    mentioned_names: tuple[str, ...] = ()
    read_at: Optional[datetime] = None

    @property
    def latest_source_updated_at(self) -> datetime:
        latest = self.updated_at
        if self.related_conversation_updated_at and self.related_conversation_updated_at > latest:
            latest = self.related_conversation_updated_at
        return latest

    def format_context(self, max_chars: int = 12000) -> str:
        lines: list[str] = [f"Notification Type: {self.notification_type}"]
        actor = self.actor_display_name or self.actor_vanity_name or self.actor_identity_id
        if actor:
            lines.append(f"Actor: {actor}")
        if self.summary:
            lines.append(f"Notification Summary: {self.summary}")
        if self.target_url:
            lines.append(f"Target URL: {self.target_url}")
        if self.mentioned_names:
            lines.append(f"Explicitly Mentioned Entities: {', '.join(self.mentioned_names)}")
        if self.related_post_content:
            lines.append(f"Linked Post / Thread Content:\n{self.related_post_content}")
        elif self.related_conversation_subject:
            lines.append(f"Linked Subject: {self.related_conversation_subject}")
        text = "\n".join(lines).strip()
        if len(text) > max_chars:
            return text[-max_chars:]
        return text


@dataclass(frozen=True)
class UnresolvedIdentity:
    identity_id: str
    project_id: str
    platform_id: str
    person_id: Optional[str] = None
    identity_type: str = "person"
    username: Optional[str] = None
    vanity_name: Optional[str] = None
    display_name: Optional[str] = None
    profile_url: Optional[str] = None
    external_ids: tuple[str, ...] = ()


@dataclass(frozen=True)
class IntentMatch:
    intent_id: str
    confidence: Optional[float] = None
    evidence: Optional[str] = None
    llm_description: Optional[str] = None


@dataclass(frozen=True)
class SpamAssessmentResult:
    is_spam: bool
    confidence: Optional[float] = None
    reason: Optional[str] = None


VALID_ACTION_OWNERS = ("owner", "correspondent", "staff", "external", "none")
VALID_ACTION_STATUSES = (
    "awaiting_our_reply",
    "awaiting_their_reply",
    "scheduled",
    "completed",
    "no_action",
)


@dataclass(frozen=True)
class ActionAssessmentResult:
    action_owner: str = "none"
    action_status: str = "no_action"
    action_summary: Optional[str] = None
    action_evidence_message_id: Optional[str] = None
    action_due_at: Optional[datetime] = None
    last_message_direction: str = "unknown"
    confidence: Optional[float] = None


@dataclass(frozen=True)
class IntentClassificationResult:
    intents: list[IntentMatch]
    spam: SpamAssessmentResult
    assignment_source: AssignmentSource
    model_or_rule_version: str


@dataclass(frozen=True)
class EventCorrelationMatch:
    name: str
    organization: Optional[str] = None
    location: Optional[str] = None
    confidence: Optional[float] = None
    evidence: Optional[str] = None


@dataclass(frozen=True)
class EventCorrelationResult:
    events: list[EventCorrelationMatch]
    assignment_source: AssignmentSource
    model_or_rule_version: str


@dataclass(frozen=True)
class ReplySuggestionResult:
    draft_text: str
    rationale: Optional[str]
    assignment_source: AssignmentSource
    model_or_rule_version: str


@dataclass(frozen=True)
class PersonNameCandidate:
    person_id: str
    project_id: str
    raw_name: str
    current_name: str
    vanity_name: Optional[str] = None
    profile_url: Optional[str] = None
    username: Optional[str] = None


@dataclass(frozen=True)
class PersonNameNormalizationResult:
    person_id: str
    project_id: str
    raw_name: str
    normalized_name: str
    first_name: Optional[str] = None
    last_name: Optional[str] = None
    stripped_extras: Optional[str] = None
    assignment_source: AssignmentSource = AssignmentSource.RULE
    confidence: float = 1.0
    model_or_rule_version: str = "person-name-norm-v1"


@dataclass
class EnrichmentScanSummary:
    started_at: datetime = field(default_factory=lambda: datetime.now(timezone.utc))
    completed_at: Optional[datetime] = None
    identities_found: int = 0
    identities_resolved: int = 0
    identities_failed: int = 0
    people_found: int = 0
    people_normalized: int = 0
    people_failed: int = 0
    conversations_found: int = 0
    conversations_enriched: int = 0
    conversations_failed: int = 0
    notifications_found: int = 0
    notifications_enriched: int = 0
    notifications_failed: int = 0
    changes_emitted: int = 0
    errors: list[str] = field(default_factory=list)

    def to_dict(self) -> dict[str, Any]:
        payload = asdict(self)
        payload["started_at"] = self.started_at.isoformat()
        payload["completed_at"] = (
            self.completed_at.isoformat() if self.completed_at else None
        )
        return payload
