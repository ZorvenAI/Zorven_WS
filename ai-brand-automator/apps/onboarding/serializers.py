"""Serializers for the session API (Design §10.2).

``status`` is accepted on PATCH but never assigned here — the viewset routes
it through ``services.session_state.transition`` so §9.4 is enforced in one
place. Letting the serializer write it would put a second, unvalidated path
to the same field, which is the shape of bug B-02's review caught on
``onboarding_session``.
"""

from __future__ import annotations

from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from django.contrib.auth.models import User
from django.utils import timezone as dj_timezone
from rest_framework import serializers

from apps.onboarding import contract_fields
from apps.onboarding.field_map import all_mapped_fields
from apps.onboarding.models import (
    ConsentRecord,
    FieldProvenance,
    MeetingAttendee,
    MeetingRecording,
    OnboardingSession,
    Question,
    Questionnaire,
    ResearchBrief,
    MeetingOrigin,
    MeetingStatus,
    ScheduledMeeting,
    WorkflowTarget,
    tenant_scope_q,
)


class OnboardingSessionSerializer(serializers.ModelSerializer):
    """Read and write shape for a session.

    ``prompt_versions`` is read-only: the card is explicit that it is written
    server-side by L-03 only. It pins the POI resolution for the session
    (§17.2), so a client able to set it could change which prompt versions a
    meeting runs under — the exact thing that pinning exists to prevent.
    """

    company_name = serializers.SerializerMethodField()
    process_summary = serializers.SerializerMethodField(
        help_text="OIA callback summary, with fields_written counted live",
    )
    legal_next_states = serializers.SerializerMethodField(
        help_text="Statuses reachable from the current one (§9.4)",
    )
    consent = serializers.SerializerMethodField(
        help_text="Consent state for this session (AC-2); granted: false when none",
    )
    is_key_delegate = serializers.SerializerMethodField(
        help_text="True when the requesting user is the named KEY delegate (AC-4)",
    )

    class Meta:
        model = OnboardingSession
        fields = [
            "id",
            "tenant",
            "company",
            "company_name",
            "status",
            "escalated_from",
            "questionnaire",
            "created_by",
            "prompt_versions",
            "evidence_manifest_hash",
            "process_job_id",
            "process_summary",
            "config",
            "is_key_delegate",
            "legal_next_states",
            "consent",
            "created_at",
            "updated_at",
        ]
        read_only_fields = [
            "id",
            "tenant",
            "created_by",
            "created_at",
            "updated_at",
            # Written server-side on escalation and cleared on resolution; a
            # client-supplied value would defeat the round trip §9.4 requires.
            "escalated_from",
            # L-03's, not a client's (§17.2).
            "prompt_versions",
            "process_job_id",
            "process_summary",
            "is_key_delegate",
            "legal_next_states",
            "consent",
        ]

    def get_process_summary(self, obj) -> dict:
        # The stored summary is a snapshot from the PROCESS callback, so its
        # fields_written goes stale as soon as a field is reviewed or edited.
        summary = obj.process_summary or {}
        company = getattr(obj, "company", None)
        if "fields_written" not in summary or company is None:
            return summary
        # Contract details are collected by the fixed questions and the
        # company form, not by PROCESS: counting them would leave a complete
        # run short of its total forever.
        mapped = all_mapped_fields() - set(contract_fields.contract_field_names())
        filled = sum(
            1
            for name in mapped
            if getattr(company, name, None) not in (None, "", [], {})
        )
        return {**summary, "fields_written": filled, "fields_total": len(mapped)}

    def get_company_name(self, obj) -> str | None:
        # `.name`, not `str(company)`: Company.__str__ is "Name (tenant-name)",
        # so the session list rendered "Kalyani Roasters (kalyani)" once the
        # frontend started displaying this field.
        company = getattr(obj, "company", None)
        return getattr(company, "name", "") or None if company else None

    def get_legal_next_states(self, obj) -> list[str]:
        """Advertised so a caller does not have to hold §9.4 in its head.

        The Onboarding Interface drives this API without being trusted to
        know the rules; handing it the legal set turns "which button do I
        render" from a guess into a read.
        """
        from apps.onboarding import state

        return sorted(state.legal_targets(obj.status, obj.escalated_from))

    def get_is_key_delegate(self, obj) -> bool:
        request = self.context.get("request")
        if not request or not getattr(request.user, "is_authenticated", False):
            return False
        delegate_id = (obj.config or {}).get("key_confirm_delegate")
        try:
            delegate_id = int(delegate_id) if delegate_id is not None else None
        except (TypeError, ValueError):
            return False
        return delegate_id is not None and request.user.pk == delegate_id

    def get_consent(self, obj) -> dict:
        """Consent state for this session, never inherited (AC-2, AC-4).

        Consent attaches to the specific conversation being recorded, not to
        the customer relationship — the card calls AC-4 "the one people get
        wrong". Because the FK is to *session*, a new session simply has no
        consent row and reports granted: false. There is no inheritance to
        suppress; the absence is structural.
        """
        prefetched = getattr(obj, "active_consents", None)
        if prefetched is not None:
            # The list endpoint attaches this, so N sessions cost one query
            # rather than N. Falling back below keeps the serializer correct
            # when it is used without the prefetch.
            record = prefetched[0] if prefetched else None
        else:
            record = (
                obj.consent_records.filter(revoked_at__isnull=True)
                .order_by("-granted_at")
                .first()
            )

        if record is None:
            return {
                "granted": False,
                "granted_at": None,
                "method": None,
                "scope": None,
            }
        return {
            "granted": True,
            "granted_at": record.granted_at,
            "method": record.method,
            "scope": record.scope,
        }

    def validate_config(self, value):
        if not isinstance(value, dict):
            raise serializers.ValidationError("config must be a JSON object.")
        allowed_keys = {"key_confirm_delegate"}
        unknown = set(value) - allowed_keys
        if unknown:
            raise serializers.ValidationError(f"Unknown config keys: {sorted(unknown)}")
        request = self.context.get("request")
        if "key_confirm_delegate" in value:
            from tenants.permissions import IsTenantAdmin

            view = self.context.get("view")
            if not (request and IsTenantAdmin().has_permission(request, view)):
                raise serializers.ValidationError(
                    "Only Admin can set key_confirm_delegate."
                )
            delegate_pk = value["key_confirm_delegate"]
            if delegate_pk is not None:
                try:
                    delegate_pk = int(delegate_pk)
                except (TypeError, ValueError):
                    raise serializers.ValidationError(
                        "key_confirm_delegate must be an integer user ID."
                    )
                value["key_confirm_delegate"] = delegate_pk
                if not User.objects.filter(pk=delegate_pk).exists():
                    raise serializers.ValidationError(
                        "key_confirm_delegate references a nonexistent user."
                    )
        return value


class FieldProvenanceSerializer(serializers.ModelSerializer):
    """Read shape for the review page (§10.2).

    ``extracted_value`` is read-only here and everywhere else. The B-06 card
    calls preserving it "the single most important line in the endpoint":
    L-02's golden-dataset candidates compare what a reviewer decided against
    what the agent proposed, so an edit that overwrote the proposal would
    leave the flywheel with no signal at all.
    """

    wizard_page = serializers.SerializerMethodField()
    wizard_page_label = serializers.SerializerMethodField()

    class Meta:
        model = FieldProvenance
        fields = [
            "id",
            "session",
            "model_name",
            "field_name",
            "extracted_value",
            "final_value",
            "conflict_candidates",
            "classification",
            "origin",
            "confidence",
            "source_recording",
            "source_span",
            "source_media",
            "status",
            "reviewed_by",
            "reviewed_at",
            "wizard_page",
            "wizard_page_label",
            "created_at",
            "updated_at",
        ]
        read_only_fields = fields  # the whole row; writes go through the actions

    def get_wizard_page(self, obj) -> int | None:
        from apps.onboarding.field_map import page_for

        return page_for(obj.field_name)

    def get_wizard_page_label(self, obj) -> str:
        from apps.onboarding.field_map import label_for, page_for

        return label_for(page_for(obj.field_name))


class ProvenanceEditSerializer(serializers.Serializer):
    """The body of ``POST /provenance/{id}/edit/``.

    ``final_value``, and whether it was picked from the competing values: the
    reviewer says what the value should be, and the server decides the rest —
    status, reviewer, timestamp and the edit distance. Accepting
    ``extracted_value`` would hand a client the one field that must not move.
    """

    final_value = serializers.JSONField()
    #: True when the reviewer chose one of an open CONFLICT's competing
    #: values rather than typing one (#728). The server checks the value is
    #: really one of them, so a client can't use this to keep a correction
    #: out of the quality metrics.
    from_candidate = serializers.BooleanField(required=False, default=False)


class ConsentScopeSerializer(serializers.Serializer):
    """The v1 shape of ``ConsentRecord.scope``.

    The technical note asks for a declared shape now, because the column is
    JSON precisely so it can grow — audio, transcript, captured media,
    retention period — without a migration. Declaring it here means the growth
    is deliberate rather than whatever a caller happened to send.

    Every key is optional with a default, so an operator who ticks nothing
    still produces a record that says what was consented to.
    """

    audio = serializers.BooleanField(default=True)
    transcript = serializers.BooleanField(default=True)
    captured_media = serializers.BooleanField(default=True)
    retention_days = serializers.IntegerField(
        required=False,
        min_value=1,
        max_value=3650,
        help_text="Tenant retention window for this recording; M-03 erases on it",
    )


class ConsentRecordSerializer(serializers.ModelSerializer):
    """Read and write shape for consent (§10.2, IG-08).

    ``granted_at`` and ``granted_by`` are read-only. FR-REC-01 is explicit
    that the timestamp is server-set, and a client-chosen consent time is the
    single field an incident would turn on — so it is not accepted even to be
    ignored politely.
    """

    is_active = serializers.BooleanField(read_only=True)

    class Meta:
        model = ConsentRecord
        fields = [
            "id",
            "session",
            "subject_name",
            "granted_by",
            "method",
            "scope",
            "granted_at",
            "revoked_at",
            "is_active",
        ]
        read_only_fields = [
            "id",
            "session",
            # Server-set (FR-REC-01). A client-supplied value is discarded.
            "granted_by",
            "granted_at",
            # Set by the revoke action, never by a body.
            "revoked_at",
            "is_active",
        ]

    def validate_scope(self, value):
        if value is None:
            return {}
        if not isinstance(value, dict):
            raise serializers.ValidationError("scope must be an object.")
        nested = ConsentScopeSerializer(data=value)
        nested.is_valid(raise_exception=True)
        # Merged rather than either alone. Returning ``value`` preserved
        # unlisted keys but silently dropped the declared defaults, so a
        # caller who ticked nothing stored ``{}`` — a record that does not say
        # what was consented to, which is the opposite of the point. Returning
        # ``validated_data`` alone would apply the defaults but discard the
        # growth the JSON column exists for.
        #
        # Unlisted keys first, then the validated known keys on top: the
        # latter carry both the defaults and any coercion.
        return {**value, **nested.validated_data}


class SessionConsentStateSerializer(serializers.Serializer):
    """The ``consent`` object on a session read (AC-2).

    A flat ``granted: false`` rather than a null, so the frontend renders a
    state rather than checking for absence — and so "no consent" and "consent
    we failed to load" cannot look alike.
    """

    granted = serializers.BooleanField()
    granted_at = serializers.DateTimeField(allow_null=True)
    method = serializers.CharField(allow_null=True)
    scope = serializers.JSONField(allow_null=True)


class MeetingRecordingSerializer(serializers.ModelSerializer):
    """The library row (AC-3, FR-LIB-01).

    ``has_summary`` rather than the summary blob: AC-3 asks for "summary
    presence", and the library lists rows rather than rendering them. Sending
    the whole summary for every row would make a long meeting's list heavy for
    a boolean's worth of information.
    """

    has_summary = serializers.SerializerMethodField()
    has_transcript = serializers.SerializerMethodField()
    has_description = serializers.SerializerMethodField()
    has_clean_transcript = serializers.SerializerMethodField()
    stream_count = serializers.SerializerMethodField()

    class Meta:
        model = MeetingRecording
        fields = [
            "id",
            "session",
            "modality",
            "status",
            "duration_s",
            "audio_asset",
            # O-07: a count, never the stream_assets blob. Each entry holds a
            # landing path and a resumable session URL — the latter carries
            # its own authorisation, so serialising the list would hand every
            # library reader a writable credential for somebody's meeting
            # audio. The library only needs to know how many mics there were.
            "stream_count",
            # transcript_gcs_path is deliberately absent. It is an internal
            # bucket path, and FR-LIB-01 says media is served "only through
            # short-lived signed URLs minted per request" — handing out the
            # raw path leaks infrastructure detail and routes around the
            # design before it exists. The library only needs to know whether
            # a transcript is there yet, which is the same reasoning that
            # makes summary a presence flag.
            "has_transcript",
            # #662: `has_transcript` stays a presence flag and keeps saying
            # True for a truncated transcript -- there *is* one, and flipping
            # it to False would hide the partial transcript rather than
            # qualify it. This is the qualifier, and it is tri-state: null
            # means coverage was never assessed, which is every row finalised
            # before the agent started reporting it.
            "transcript_complete",
            "transcript_missing_s",
            "has_summary",
            "has_description",
            "has_clean_transcript",
            "started_at",
            "stopped_at",
        ]
        read_only_fields = fields  # writes go through open and stop

    def get_has_summary(self, obj) -> bool:
        return bool(obj.summary)

    def get_has_transcript(self, obj) -> bool:
        return bool(obj.transcript)

    def get_has_description(self, obj) -> bool:
        return bool(obj.description)

    def get_has_clean_transcript(self, obj) -> bool:
        return bool(obj.transcript_clean)

    def get_stream_count(self, obj) -> int:
        return len(obj.stream_assets or [])


class MeetingRecordingDetailSerializer(MeetingRecordingSerializer):
    """Single-recording detail (I-02).

    Adds the summary blob that the list serializer deliberately omits.
    Used by retrieve when the caller needs the full payload.
    """

    summary = serializers.JSONField(read_only=True)

    class Meta(MeetingRecordingSerializer.Meta):
        fields = MeetingRecordingSerializer.Meta.fields + ["summary"]
        read_only_fields = fields


class RecordingStopSerializer(serializers.Serializer):
    """The body of ``POST /recordings/{id}/stop/``.

    ``duration_s`` is optional and comes from the client's MediaRecorder,
    which *is* the audio timeline FR-REC-02 requires — "elapsed time derives
    from the audio timeline, not wall-clock, so a stalled tab does not report
    phantom duration", to under a second over 45 minutes.

    The server deliberately does not compute wall-clock between open and stop.
    A paused upload or a slow network would make that number wrong, and a
    wrong duration shown confidently in the library is worse than none.
    F-03 corrects it from the stored asset once uploads exist.
    """

    duration_s = serializers.IntegerField(required=False, min_value=0, allow_null=True)


class ResearchBriefSerializer(serializers.ModelSerializer):
    """Read-only projection of a stored BusinessResearchBrief (C-02).

    Every field is read-only. The agent writes briefs through the internal
    service-token endpoint; this surface exists so the Onboarding Interface
    can *read* one, and a writable serializer here would be a second, weaker
    write path into the same row.
    """

    class Meta:
        model = ResearchBrief
        fields = [
            "id",
            "session",
            "company_name",
            "normalised_name",
            "brief",
            "degraded",
            "degraded_reason",
            "fact_count",
            "unknown_count",
            "created_at",
            "updated_at",
        ]
        read_only_fields = fields


class QuestionSerializer(serializers.ModelSerializer):
    """One question, as stored (C-03)."""

    class Meta:
        model = Question
        fields = [
            "id",
            "order",
            "text",
            "origin",
            "workflow_target",
            "target_field",
            "category",
            "mandatory",
            "status",
            "required_to_issue",
        ]
        read_only_fields = fields

    required_to_issue = serializers.SerializerMethodField()

    def get_required_to_issue(self, obj) -> bool:
        """Whether a meeting record cannot be issued without this answer."""
        item = contract_fields.get(obj.target_field or "") if obj.mandatory else None
        return bool(item and item.required_to_issue)


class QuestionnaireSerializer(serializers.ModelSerializer):
    """A questionnaire with its ordered children and workflow coverage.

    ``questions`` is nested rather than a separate fetch: every consumer —
    the chat turn, the Onboarding Interface, C-04's approval — wants the set,
    and Question.Meta already orders by (questionnaire_id, order) so the
    ordering AC-4 requires comes from the database rather than from the
    serializer remembering to sort.
    """

    questions = QuestionSerializer(many=True, read_only=True)
    coverage = serializers.SerializerMethodField()

    class Meta:
        model = Questionnaire
        fields = [
            "id",
            "company",
            "session",
            "status",
            "version",
            "depth",
            "question_count",
            "is_template",
            "questions",
            "coverage",
            "created_at",
            "updated_at",
        ]
        read_only_fields = fields

    def get_coverage(self, obj) -> dict:
        """WF1/WF2/WF3 answer coverage — GREEN / total per workflow.

        Computed rather than stored: a stored figure would drift the moment
        C-04 edits or removes a question, and the number is cheap.
        """
        # Contract-detail questions are not part of any workflow. They carry a
        # workflow_target only because the column requires one, and counting
        # them would dilute WF1 with eight questions about legal names.
        questions = [q for q in obj.questions.all() if not q.mandatory]
        if not questions:
            return {t: 0.0 for t in WorkflowTarget.values}
        by_wf: dict[str, list] = {t: [] for t in WorkflowTarget.values}
        for q in questions:
            wf = q.workflow_target or WorkflowTarget.WF1
            if wf in by_wf:
                by_wf[wf].append(q)
        result = {}
        for wf, qs in by_wf.items():
            if not qs:
                result[wf] = 0.0
            else:
                green = sum(1 for q in qs if q.status == "GREEN")
                result[wf] = green / len(qs)
        return result


def _local_time(meeting: ScheduledMeeting) -> str:
    """The meeting's start in the zone it was booked in, e.g.
    ``2026-09-08 19:00 America/Chicago``.

    The operator agreed a local time, so that is the one they can find on the
    calendar; UTC alone sent them looking on the wrong day.
    """
    try:
        local = meeting.starts_at.astimezone(ZoneInfo(meeting.timezone))
    except (ZoneInfoNotFoundError, ValueError):
        return f"{meeting.starts_at:%Y-%m-%d %H:%M} UTC"
    return f"{local:%Y-%m-%d %H:%M} {meeting.timezone}"


class ScheduledMeetingSerializer(serializers.ModelSerializer):
    """An onboarding meeting (D-01).

    ``timezone`` is validated against the live IANA database, not just the
    column's regex. The constraint can reject an offset by shape; only
    ``zoneinfo`` can tell that "Europe/Atlantis" is not a place. Both matter:
    the constraint holds against a data migration, this holds against a typo.
    """

    company = serializers.SerializerMethodField()
    editable = serializers.SerializerMethodField()

    #: Required on write even though the column is nullable.
    #:
    #: D-03 made `session` nullable so external Google events — which have no
    #: onboarding session and never will — can share this table. ModelSerializer
    #: read that as "optional", which would let a client create an in-app
    #: meeting attached to nothing: a row D-01's cancel-releases-the-session
    #: rule has no meaning for. Null stays legal to *read*, so external events
    #: serialise, and illegal to *send*.
    session = serializers.PrimaryKeyRelatedField(
        queryset=OnboardingSession.objects.all(), required=True, allow_null=False
    )

    class Meta:
        model = ScheduledMeeting
        fields = [
            "id",
            "session",
            "origin",
            "editable",
            "company",
            "title",
            "starts_at",
            "ends_at",
            "timezone",
            "organiser",
            "status",
            "created_at",
            "updated_at",
        ]
        read_only_fields = [
            "id",
            "company",
            "editable",
            # Never client-settable. A meeting posted as GOOGLE would be
            # uneditable the moment it was created, and the sync loop would
            # treat it as somebody else's.
            "origin",
            "organiser",
            # Writable status let a client PATCH its way past the cancel
            # action — and back again, un-cancelling a meeting. Cancellation
            # is the only supported transition and it releases the session, so
            # it goes through the action that does that rather than a field
            # anyone can set.
            "status",
            "created_at",
            "updated_at",
        ]

    def get_editable(self, obj) -> bool:
        """Whether this app is the system of record for this entry.

        Sent explicitly rather than left for the client to derive from
        `origin`. The pane has to disable its controls, and a rule duplicated
        in TypeScript is a rule that drifts — the API already knows the answer
        and the viewset enforces the same one.
        """
        return obj.origin != MeetingOrigin.GOOGLE

    def get_company(self, obj) -> str | None:
        """AC-1: "the meeting shows the company".

        Read through the session rather than stored: a meeting whose company
        disagreed with its session's would be a bug nobody could see.
        """
        company = getattr(obj.session, "company", None)
        return str(company) if company else None

    def validate_timezone(self, value: str) -> str:
        try:
            ZoneInfo(value)
        except (ZoneInfoNotFoundError, ValueError):
            raise serializers.ValidationError(
                f"{value!r} is not an IANA timezone name. Use e.g. "
                "'Europe/London' — an offset like '+05:30' is a fact about "
                "one moment, not a rule that survives a DST change."
            )
        return value

    def validate_session(self, value):
        """The session must belong to the caller's tenant.

        Without this a service-authenticated caller — or any caller who can
        guess an id — could attach a meeting to another tenant's session, and
        the serializer's ``company`` field would then read that tenant's
        company straight back out through select_related. A write that leaks
        on read.
        """
        request = self.context.get("request")
        tenant = getattr(request, "tenant", None) if request else None
        if (
            not OnboardingSession.objects.filter(tenant_scope_q(tenant))
            .filter(pk=value.pk)
            .exists()
        ):
            raise serializers.ValidationError(
                "That session does not belong to this tenant."
            )
        return value

    def validate(self, attrs):
        starts = attrs.get("starts_at", getattr(self.instance, "starts_at", None))
        ends = attrs.get("ends_at", getattr(self.instance, "ends_at", None))
        if starts and ends and ends <= starts:
            raise serializers.ValidationError(
                {"ends_at": "A meeting must end after it starts."}
            )

        # A meeting cannot move between sessions. Rescheduling changes the
        # time; moving it to another session would break "one live meeting per
        # session" from the far side — the constraint counts rows per session
        # and cannot see a row arriving from elsewhere — and would carry a
        # cancelled-and-rebooked history onto a session it never belonged to.
        if self.instance is not None and "session" in attrs:
            if attrs["session"].pk != self.instance.session_id:
                raise serializers.ValidationError(
                    {
                        "session": (
                            "A meeting cannot be moved to another session. "
                            "Cancel it and schedule a new one."
                        )
                    }
                )

        # One live meeting per session, reported as a 400 rather than a 500.
        #
        # `one_scheduled_meeting_per_session` is a *conditional*
        # UniqueConstraint (`condition=Q(status="SCHEDULED")`), and DRF only
        # auto-generates uniqueness validators for unconditional ones. So
        # nothing checked this before the database did, and scheduling a
        # second meeting returned an IntegrityError 500 with a debug page
        # instead of telling the operator what was wrong.
        #
        # The message names the remedy because the model's own comment says
        # rescheduling is the supported path: a cancelled predecessor is left
        # behind deliberately so history survives.
        #
        # Only a meeting that has not yet ended blocks. One whose window has
        # passed already happened; `perform_create` marks it COMPLETED in the
        # same transaction as the new booking, which is what frees the
        # database constraint. Without this filter a past meeting stayed
        # SCHEDULED forever and blocked its session permanently -- found by
        # hand, 2026-11-02, on a September meeting that was never cancelled.
        if (
            self.instance is not None
            and self.instance.status == MeetingStatus.COMPLETED
        ):
            raise serializers.ValidationError(
                "This meeting has already taken place and cannot be changed. "
                "Schedule a new meeting instead."
            )

        session = attrs.get("session", getattr(self.instance, "session", None))
        if session is not None:
            clash = ScheduledMeeting.objects.filter(
                session=session,
                status=MeetingStatus.SCHEDULED,
                ends_at__gt=dj_timezone.now(),
            )
            if self.instance is not None:
                clash = clash.exclude(pk=self.instance.pk)
            existing = clash.first()
            if existing is not None:
                raise serializers.ValidationError(
                    {
                        "session": (
                            "This session already has a meeting scheduled for "
                            f"{_local_time(existing)} "
                            f"({existing.starts_at:%Y-%m-%d %H:%M} UTC). "
                            "Reschedule that meeting instead, or cancel it "
                            "before booking another."
                        )
                    }
                )
        return attrs


class CaptureListSerializer(serializers.ModelSerializer):
    """Read-only projection for the library rail (I-01).

    FR-LIB-01: no raw GCS paths. PG-08: no unredacted OCR text.
    Only the fields the frontend actually renders.
    """

    class Meta:
        from onboarding.models import BrandAsset

        model = BrandAsset
        fields = [
            "id",
            "file_name",
            "file_type",
            "file_size",
            "usage_tag",
            "uploaded_at",
            "onboarding_session",
        ]
        read_only_fields = fields


class MediaCaptureSerializer(serializers.Serializer):
    """Validates photo captures submitted via ``POST /sessions/{id}/media/``.

    ``usage_tag`` has no default — the data-protection concern from §11 is
    that an untagged ``identity_document`` would bypass PG-08 downstream.
    """

    USAGE_TAGS = [
        "business_photo",
        "previous_ad",
        "brand_asset",
        "identity_document",
        "other",
    ]

    file = serializers.FileField()
    usage_tag = serializers.ChoiceField(choices=USAGE_TAGS)

    def validate_file(self, value):
        max_size = 50 * 1024 * 1024
        if value.size > max_size:
            raise serializers.ValidationError("File size cannot exceed 50MB")
        return value


# ── O-05: Attendance / roll call ────────────────────────────────────


class AttendeeSerializer(serializers.ModelSerializer):
    class Meta:
        model = MeetingAttendee
        fields = [
            "id",
            "name",
            "role",
            "mic_label",
            "stream_index",
            "checked_in_at",
        ]
        read_only_fields = ["id", "checked_in_at"]


class AttendanceRequestSerializer(serializers.Serializer):
    attendees = AttendeeSerializer(many=True)
