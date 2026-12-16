"""Session CRUD and the state-machine API (Design §10.2, §9.4).

The Onboarding Interface drives a session through these endpoints without
being trusted to know the transition rules, so every status change is
validated here rather than in the client.
"""

from __future__ import annotations

import hashlib
import logging
import json
import math
import re
import uuid

from django.db import IntegrityError
from django.shortcuts import get_object_or_404
from django.db.models import F, Prefetch, Q
from django.db import transaction as db_transaction
from django.utils import timezone
from rest_framework import mixins
from rest_framework import status as http
from rest_framework import viewsets
from rest_framework.decorators import action
from rest_framework.permissions import SAFE_METHODS, IsAuthenticated
from rest_framework.response import Response

import hmac

from decouple import config as decouple_config
from django.utils.dateparse import parse_datetime
from django.utils import timezone as django_timezone
from datetime import timezone as dt_timezone
from rest_framework.exceptions import PermissionDenied, ValidationError
from django.conf import settings
from django.http import Http404
from rest_framework.decorators import (
    api_view,
    authentication_classes,
    permission_classes,
)
from rest_framework.permissions import AllowAny

from brand_automator.validators import sanitize_filename
from files.services import gcs_service
from onboarding.models import BrandAsset, Company
from onboarding.serializers import BrandAssetSerializer, validate_company_field
from onboarding.services import get_pipeline_service
from tenants.models import Tenant

from apps.onboarding import errors
from apps.onboarding.commands import publish_consent_revoked
from apps.onboarding.clean_transcript import find_source_turn, split_turns
from apps.onboarding.transcript_assembler import (
    assemble_header,
    build_speaker_map,
    enrich_segments,
)
from apps.onboarding.erasure.tasks import execute_erasure_cascade
from apps.onboarding import contract_fields
from apps.onboarding.field_map import all_mapped_fields, label_for, page_for
from apps.onboarding.live_tickets import USABLE_SECONDS, mint, resolve
from apps.onboarding.uploads import (
    UploadSessionError,
    create_resumable_session,
    degraded_message,
)
from apps.onboarding.events import (
    ACTION_CONFIRM,
    ACTION_EDIT,
    ACTION_PICK,
    emit_consent_verified,
    emit_provenance_reviewed,
)
from apps.onboarding.models import (
    CONFLICT_CANDIDATE_LIMIT,
    PROTECTED_STATUSES,
    ConsentRecord,
    FieldClassification,
    FieldProvenance,
    MeetingAttendee,
    MeetingOrigin,
    MeetingRecording,
    MeetingStatus,
    OnboardingSession,
    ProvenanceOrigin,
    ProvenanceStatus,
    Question,
    QuestionCategory,
    QuestionOrigin,
    QuestionStatus,
    Questionnaire,
    QuestionnaireStatus,
    RecordingStatus,
    ResearchBrief,
    ScheduledMeeting,
    TERMINAL_STATUSES,
    SessionStatus,
    WorkflowTarget,
    depth_from,
    tenant_scope_q,
)
from apps.onboarding.serializers import (
    AttendanceRequestSerializer,
    AttendeeSerializer,
    CaptureListSerializer,
    ConsentRecordSerializer,
    FieldProvenanceSerializer,
    MediaCaptureSerializer,
    MeetingRecordingDetailSerializer,
    MeetingRecordingSerializer,
    OnboardingSessionSerializer,
    ProvenanceEditSerializer,
    QuestionnaireSerializer,
    RecordingStopSerializer,
    ResearchBriefSerializer,
    ScheduledMeetingSerializer,
)
from apps.onboarding.records.lifecycle import recording_is_frozen
from apps.onboarding.records.models import FROZEN_RECORD_STATUSES, MeetingRecord
from apps.onboarding.services.contract_details import outstanding_contract_fields
from apps.onboarding.services.provenance import write_provenance
from apps.onboarding.services.session_state import (
    InvalidTransition,
    failed_run_target,
    transition,
)
from apps.onboarding.state import TRANSITIONS
from apps.onboarding.text import levenshtein, normalise_company_name
from tenants.permissions import (
    IsTenantAdmin,
    IsTenantEditor,
    IsTenantViewer,
    RoleBasedPermissionMixin,
)

logger = logging.getLogger(__name__)


class OnboardingSessionViewSet(RoleBasedPermissionMixin, viewsets.ModelViewSet):
    """``/api/v1/onboarding/sessions/``.

    Per §15, Owner, Admin and Editor may create and patch; Viewer may read.
    ``IsTenantEditor`` already admits the roles above it, matching how the
    rest of the platform expresses the same matrix.
    """

    serializer_class = OnboardingSessionSerializer
    queryset = OnboardingSession.objects.all()

    role_permissions = {
        "list": [IsAuthenticated, IsTenantViewer],
        "retrieve": [IsAuthenticated, IsTenantViewer],
        "create": [IsAuthenticated, IsTenantEditor],
        "update": [IsAuthenticated, IsTenantEditor],
        "partial_update": [IsAuthenticated, IsTenantEditor],
        "destroy": [IsAuthenticated, IsTenantEditor],
        # Custom actions are not covered by the entries above: an action name
        # missing from this dict falls back to DEFAULT_PERMISSION_CLASSES,
        # which is bare IsAuthenticated. A user with no tenant membership
        # would then reach tenant_scope_q(None) and read pre-tenant rows.
        "provenance": [IsAuthenticated, IsTenantViewer],
        # §10.2 says Editor+ for consent. The story narrative says "As an
        # Admin", but the endpoint table is the contract, and an Editor
        # running the meeting is who captures consent. This is not the
        # KEY/SECONDARY asymmetry from B-06 — consent is not Admin-gated.
        #
        # Listed explicitly because a custom action missing from this dict
        # falls through to DEFAULT_PERMISSION_CLASSES, which is bare
        # IsAuthenticated. That was the hole review caught on B-06.
        "consent": [IsAuthenticated, IsTenantEditor],
        # F-04: a ticket is permission to open the live socket, so it is
        # gated exactly as running the meeting is. Listed explicitly —
        # an action missing from this dict falls back to bare
        # IsAuthenticated, which is the hole review caught on B-06.
        "live_ticket": [IsAuthenticated, IsTenantEditor],
        # GET lists the library and POST opens a recording, so the method
        # decides the role rather than the action name. Editor+ is enforced
        # inside for the write; the entry keeps Viewer out of neither.
        "recordings": [IsAuthenticated, IsTenantViewer],
        # I-01: GET lists captures (Viewer+), POST uploads (Editor+). The
        # action-level entry admits Viewer so GET works; POST re-checks
        # Editor inside the handler.
        "media": [IsAuthenticated, IsTenantViewer],
        # J-01: dispatching PROCESS requires Editor+ (the operator running
        # the session). Listed explicitly — see the B-06 comment above.
        "process": [IsAuthenticated, IsTenantEditor],
    }

    def destroy(self, request, *args, **kwargs):
        """Refuse to delete a session holding an issued meeting record.

        The cascade would take the record, its fingerprint and its insert-only
        audit trail with it, without ever calling their guards. The same rule
        as deleting one of its recordings.
        """
        session = self.get_object()
        if MeetingRecord.objects.filter(
            session=session, status__in=FROZEN_RECORD_STATUSES
        ).exists():
            return Response(
                {
                    "error": "session_has_issued_record",
                    "detail": (
                        "A meeting record has been issued in this session, "
                        "so it cannot be deleted."
                    ),
                },
                status=http.HTTP_409_CONFLICT,
            )
        return super().destroy(request, *args, **kwargs)

    def get_queryset(self):
        """Tenant-scoped, which is also what makes a cross-tenant id 404.

        AC-3 wants 404 rather than 403 for another tenant's session, so that
        the API does not confirm the row exists. Filtering the queryset gets
        that for free from ``get_object()`` — no special case, and it matches
        the behaviour of the platform's other viewsets.
        """
        queryset = OnboardingSession.objects.select_related(
            "company", "questionnaire", "created_by"
        ).prefetch_related(
            # Without this the serializer's consent field costs one query per
            # session, and the list endpoint uses the same serializer as
            # retrieve — so a page of 20 sessions became 21 queries.
            Prefetch(
                "consent_records",
                queryset=ConsentRecord.objects.filter(revoked_at__isnull=True).order_by(
                    "-granted_at"
                ),
                to_attr="active_consents",
            )
        )
        # Never read request.tenant directly — the fleet's defensive pattern.
        tenant = getattr(self.request, "tenant", None)
        queryset = queryset.filter(tenant_scope_q(tenant))

        company = self.request.query_params.get("company")
        if company:
            queryset = queryset.filter(company_id=company)
        return queryset

    def perform_create(self, serializer):
        user = self.request.user
        serializer.save(
            tenant=getattr(self.request, "tenant", None),
            created_by=user if user and user.is_authenticated else None,
        )

    def create(self, request, *args, **kwargs):
        """Surface the one-active-session rule as 409 rather than a 500.

        The constraint is the B-01 partial unique index, so the check is the
        database's; this only translates it. Re-checking in Python first
        would be a race — two requests can both pass the check and only one
        can pass the index.
        """
        try:
            return super().create(request, *args, **kwargs)
        except IntegrityError:
            return Response(
                {
                    "code": errors.LIVE_SESSION_ACTIVE,
                    "detail": (
                        "This company already has an active onboarding "
                        "session. Complete or archive it first."
                    ),
                },
                status=http.HTTP_409_CONFLICT,
            )

    @db_transaction.atomic
    def update(self, request, *args, **kwargs):
        """PATCH/PUT, with any status change routed through §9.4.

        The transition is checked and applied **in memory** (``save=False``)
        and only reaches the database through the serializer's save, so the
        request is all-or-nothing in both directions:

        - a refused transition returns 409 having written nothing;
        - a legal transition followed by a serializer error returns 400,
          also having written nothing.

        An earlier version saved the transition first and then called
        ``super().update()``. That looked right — it rejected the whole
        request on a bad transition — but got the other order wrong: a legal
        status change with an invalid field alongside it returned 400 with
        the status already committed. Caught in review on PR #546, and
        ``test_a_serializer_error_does_not_leave_the_status_changed`` now
        holds it.

        ``super().update()`` cannot be reused here because it re-fetches the
        row through ``get_object()`` and would discard the in-memory change.
        """
        partial = kwargs.pop("partial", False)
        session = self.get_object()
        target = request.data.get("status")

        if target and target != session.status:
            try:
                transition(session, target, save=False)
            except InvalidTransition as exc:
                return Response(
                    {
                        "code": exc.code,
                        "detail": str(exc),
                        "current_state": exc.current,
                        "legal_next_states": exc.allowed,
                    },
                    status=http.HTTP_409_CONFLICT,
                )

            if target == "CONFIRMED":
                conflict_fields = list(
                    FieldProvenance.objects.filter(
                        session=session,
                        status=ProvenanceStatus.CONFLICT,
                    ).values_list("field_name", flat=True)
                )
                if conflict_fields:
                    return Response(
                        {
                            "code": "UNRESOLVED_CONFLICTS",
                            "detail": (
                                "All conflicts must be resolved before "
                                "submitting the review."
                            ),
                            "unresolved_fields": conflict_fields,
                        },
                        status=http.HTTP_409_CONFLICT,
                    )

        serializer = self.get_serializer(session, data=request.data, partial=partial)
        serializer.is_valid(raise_exception=True)
        self.perform_update(serializer)
        return Response(serializer.data)

    @action(detail=True, methods=["get"])
    def provenance(self, request, pk=None):
        """``GET /sessions/{id}/provenance/`` — grouped by wizard page (AC-1).

        Grouped rather than flat because the review page shows the extraction
        in the order the operator would have typed it. A field with no page
        lands in ``unmapped`` rather than being dropped, so a field added
        without updating field_map.py looks wrong in review instead of
        silently disappearing from it.
        """
        session = self.get_object()
        rows = (
            FieldProvenance.objects.filter(session=session)
            .select_related("session")
            .order_by("model_name", "field_name")
        )

        buckets: dict[object, list] = {}
        for row in rows:
            buckets.setdefault(page_for(row.field_name), []).append(row)

        groups = []
        for page in sorted(
            buckets, key=lambda p: (p is None, p if p is not None else 0)
        ):
            groups.append(
                {
                    "page": page,
                    "label": label_for(page),
                    "fields": FieldProvenanceSerializer(buckets[page], many=True).data,
                }
            )

        return Response({"session": session.pk, "groups": groups})

    @action(detail=True, methods=["post", "delete"])
    @db_transaction.atomic
    def consent(self, request, pk=None):
        """``POST/DELETE /sessions/{id}/consent/`` — IG-08's prerequisite.

        POST records consent; DELETE revokes it. One action for both because
        they are the same resource, and a client that can find one can find
        the other.
        """
        session = self.get_object()
        if request.method == "DELETE":
            return self._revoke_consent(session)
        return self._grant_consent(request, session)

    def _grant_consent(self, request, session):
        """Record consent, with granted_by and granted_at set server-side.

        FR-REC-01: the timestamp is the server's. A client-chosen consent time
        is the single field an incident would turn on, so the serializer does
        not accept it at all rather than accepting and discarding it.
        """
        # Lock the session before looking for existing consent. Without it
        # the idempotency below is only sequential: two concurrent POSTs can
        # both see none and both create, and there is no unique constraint to
        # catch the second — which would make "was this lawful?" ambiguous in
        # exactly the way one record per conversation exists to prevent.
        (
            self.get_queryset()
            # prefetch_related(None) because this get_queryset() prefetches
            # consent_records for the list endpoint. The locked row is
            # discarded — only the lock matters — so running that prefetch
            # would be a second query inside the critical section, for a
            # result nothing reads.
            .prefetch_related(None)
            .select_for_update(of=("self",))
            .get(pk=session.pk)
        )

        existing = (
            session.consent_records.filter(revoked_at__isnull=True)
            .order_by("-granted_at")
            .first()
        )
        if existing is not None:
            # Idempotent rather than duplicating: two consent rows for one
            # conversation would make "was this lawful?" ambiguous.
            return Response(
                ConsentRecordSerializer(existing).data, status=http.HTTP_200_OK
            )

        payload = ConsentRecordSerializer(data=request.data)
        payload.is_valid(raise_exception=True)

        record = payload.save(
            session=session,
            tenant=session.tenant,
            granted_by=request.user if request.user.is_authenticated else None,
        )

        # F-01 AC-2. Emitted after the row exists, so the event can never
        # describe a consent that failed to save — and never raises, so a
        # broker problem cannot turn a lawful, captured consent into a failed
        # request the operator retries against an idempotent endpoint.
        emit_consent_verified(
            tenant_id=session.tenant_id,
            session_id=session.pk,
            consent_id=record.pk,
            method=record.method,
            subject_name=record.subject_name,
        )
        return Response(
            ConsentRecordSerializer(record).data, status=http.HTTP_201_CREATED
        )

    def _revoke_consent(self, session):
        """Revoke, then tell the agent to drop any live socket.

        The order matters: the revocation is committed to PostgreSQL before
        the notification is attempted, because a revocation must succeed even
        if the agent — or the broker — is down.

        Closing the socket itself is F-04's; ``app/api/ws.py`` is still a stub,
        so there is no socket to close today. This publishes the command with
        the shape F-04 will consume.
        """
        record = (
            session.consent_records.filter(revoked_at__isnull=True)
            .order_by("-granted_at")
            .select_for_update()
            .first()
        )
        if record is None:
            # Idempotent: nothing to revoke is not an error, and a 404 here
            # would make a double-click look like a failure.
            return Response(
                {"granted": False, "detail": "No active consent for this session."},
                status=http.HTTP_200_OK,
            )

        record.revoked_at = timezone.now()
        record.save(update_fields=["revoked_at", "updated_at"])

        # on_commit, not inline: this runs inside the action's atomic block,
        # so publishing here would queue the command before the revocation is
        # visible to anyone else — an agent acting on it could read the row
        # and still see consent granted. The docstring above already claimed
        # commit-then-notify; this makes it true.
        db_transaction.on_commit(
            lambda: publish_consent_revoked(
                session_id=session.pk,
                tenant_id=session.tenant_id,
                consent_id=record.pk,
            )
        )

        from apps.onboarding.erasure.models import ErasureLog

        erasure_log = ErasureLog.objects.create(
            tenant=session.tenant,
            subject_name=record.subject_name,
            reason="consent_revocation",
        )
        _tenant_id = str(session.tenant_id)
        _subject = record.subject_name
        _log_id = erasure_log.pk
        db_transaction.on_commit(
            lambda: execute_erasure_cascade.delay(
                tenant_id=_tenant_id,
                subject_name=_subject,
                requested_by_user_id="system",
                reason="consent_revocation",
                erasure_log_id=_log_id,
            )
        )
        return Response(ConsentRecordSerializer(record).data, status=http.HTTP_200_OK)

    @action(detail=True, methods=["post"], url_path="live-ticket")
    def live_ticket(self, request, pk=None):
        """``POST /sessions/{id}/live-ticket/`` — a ticket to open the socket.

        A-02 finding 2: the token travels as `?jwt=` because browsers cannot
        set headers on a WebSocket handshake, so it lands in gateway logs and
        browser history. A session JWT there is an hour of full API access in
        a log file. This is seconds of permission to open one socket.
        """
        session = self.get_object()
        # `user_role` is what KongAuthenticationMiddleware sets and what every
        # permission class in tenants/permissions.py reads. Naming a different
        # attribute here would mint tickets whose role disagrees with the one
        # that authorised the request.
        role = getattr(request, "user_role", "") or ""
        ticket, claims = mint(session=session, user=request.user, role=role)
        return Response(
            {
                "ticket": ticket,
                # Echoed so the client knows when to stop trying rather than
                # discovering it from a 4401.
                "usable_seconds": USABLE_SECONDS,
                "valid_until": claims.valid_until,
            },
            status=http.HTTP_201_CREATED,
        )

    @action(detail=True, methods=["post"])
    @db_transaction.atomic
    def process(self, request, pk=None):
        """``POST /sessions/{id}/process/`` — dispatch PROCESS to OIA (J-01).

        Builds the evidence manifest, computes its hash, and fires a Celery
        task that POSTs to OIA's ``/v1/process``. AC-4: if the manifest hash
        is unchanged and a job already exists, the existing job_id is returned
        without re-dispatching -- unless ``{"force": true}`` asks for a re-run.
        """
        session = (
            self.get_queryset()
            .prefetch_related(None)
            .select_for_update(of=("self",))
            .get(pk=pk)
        )

        allowed_states = {
            s for s, targets in TRANSITIONS.items() if "PROCESSING" in targets
        }
        if session.status not in allowed_states:
            return Response(
                {
                    "code": errors.INVALID_TRANSITION,
                    "detail": (
                        f"Cannot process from {session.status}. "
                        f"Session must be in GATHERED (or re-run from "
                        f"REVIEW_PENDING / CONFIRMED)."
                    ),
                    "current_state": session.status,
                },
                status=http.HTTP_409_CONFLICT,
            )

        manifest = self._build_evidence_manifest(session)
        manifest_hash = hashlib.sha256(
            json.dumps(manifest, sort_keys=True).encode()
        ).hexdigest()

        # A re-run the operator asks for explicitly must run even on the same
        # evidence: the extraction itself may have changed since (a fix to how
        # sources and confidence are produced is useless if the old results
        # are returned). PROCESSING is not an allowed state above, so this
        # cannot start a second run while one is in flight.
        force = str(request.data.get("force", "")).lower() in ("true", "1")

        if (
            not force
            and manifest_hash == session.evidence_manifest_hash
            and session.process_job_id
        ):
            return Response(
                {
                    "job_id": session.process_job_id,
                    "status": session.status,
                    "idempotent": True,
                },
                status=http.HTTP_200_OK,
            )

        session.evidence_manifest_hash = manifest_hash
        # The previous job is finished with. Clearing its id lets the
        # callback tell this run's result from a late one of the last run;
        # the dispatch task stores the new id when OIA accepts the job.
        session.process_job_id = ""
        transition(session, "PROCESSING", save=False)
        session.save(
            update_fields=[
                "status",
                "evidence_manifest_hash",
                "process_job_id",
                "updated_at",
            ]
        )

        from apps.onboarding.tasks import dispatch_process

        dispatch_process.delay(
            session_id=str(session.pk),
            tenant_id=str(session.tenant_id),
            manifest=manifest,
            manifest_hash=manifest_hash,
            # Every dispatch is a new run with its own OIA idempotency key.
            # Keyed on the evidence alone, evidence that returns to an
            # earlier state would get that run's finished job back, and
            # no callback would ever arrive.
            run_id=uuid.uuid4().hex,
        )

        return Response(
            {
                "job_id": "",
                "status": "PROCESSING",
                "detail": "Process dispatched.",
            },
            status=http.HTTP_202_ACCEPTED,
        )

    def _build_evidence_manifest(self, session):
        """Assemble the evidence manifest per §10.2.2."""
        summarized = list(
            MeetingRecording.objects.filter(
                session=session,
                status=RecordingStatus.SUMMARIZED,
            ).values_list("pk", "transcript")
        )
        recordings = [pk for pk, _ in summarized]
        has_transcript = any(t is not None and t != [] for _, t in summarized)
        media = list(
            BrandAsset.objects.filter(
                onboarding_session=session,
            ).values_list("pk", flat=True)
        )
        has_questionnaire = session.questionnaire_id is not None
        return {
            "recordings": [str(r) for r in sorted(recordings)],
            "media": [str(m) for m in sorted(media)],
            "has_questionnaire": has_questionnaire,
            "has_transcript": has_transcript,
        }

    @action(detail=True, methods=["get", "post"])
    @db_transaction.atomic
    def recordings(self, request, pk=None):
        """``GET/POST /sessions/{id}/recordings/`` — the library and its opener."""
        session = self.get_object()
        if request.method == "POST":
            return self._open_recording(request, session)
        return self._list_recordings(session)

    def _list_recordings(self, session):
        """Newest first, with what the library rail needs (AC-3, FR-LIB-01).

        Read-only for every role including Viewer: a Viewer sees the same
        list, which is what "truthful mid-flight status" means for the person
        watching rather than running the meeting.
        """
        rows = MeetingRecording.objects.filter(session=session).order_by("-started_at")
        return Response(MeetingRecordingSerializer(rows, many=True).data)

    def _list_captures(self, session):
        """Newest first, matching the recordings list (I-01 AC-1).

        Uses ``CaptureListSerializer`` — not the full ``BrandAssetSerializer``
        — so ``gcs_path``, ``ocr_text``, and pipeline internals never reach
        the client (FR-LIB-01, PG-08).
        """
        rows = BrandAsset.objects.filter(onboarding_session=session).order_by(
            "-uploaded_at"
        )
        return Response(CaptureListSerializer(rows, many=True).data)

    def _open_recording(self, request, session):
        """Refuse without consent, server-side (AC-1, IG-08).

        The gate is here and not only in the UI because IG-08 says so, and
        because a client that can call this endpoint can skip whatever the UI
        would have prevented. No row is created on refusal — a RECORDING row
        for a meeting that never lawfully started would be worse than the
        error.
        """
        if not IsTenantEditor().has_permission(request, self):
            return Response(
                {
                    "code": errors.ROLE_DENIED,
                    "detail": "Opening a recording requires Editor or above.",
                },
                status=http.HTTP_403_FORBIDDEN,
            )

        has_consent = session.consent_records.filter(revoked_at__isnull=True).exists()
        if not has_consent:
            return Response(
                {
                    "code": errors.CONSENT_MISSING,
                    "detail": (
                        "This session has no active consent. Record consent "
                        "before starting a recording."
                    ),
                },
                status=http.HTTP_403_FORBIDDEN,
            )

        # Lock the session row to serialise concurrent recording-open
        # requests — without this two requests can each see an empty
        # predecessor set and both create a RECORDING row.
        # The caller (@recordings) is already @db_transaction.atomic.
        # Cannot use self.get_queryset() directly because its
        # select_related produces LEFT OUTER JOINs and PostgreSQL
        # refuses FOR UPDATE on the nullable side of an outer join.
        tenant = getattr(self.request, "tenant", None)
        lock_qs = OnboardingSession.objects.filter(pk=session.pk)
        if tenant:
            lock_qs = lock_qs.filter(Q(tenant=tenant) | Q(tenant__isnull=True))
        lock_qs.select_for_update().get(pk=session.pk)

        MeetingRecording.objects.filter(
            session=session,
            status=RecordingStatus.RECORDING,
            stopped_at__isnull=True,
        ).update(status=RecordingStatus.FAILED)

        recording = MeetingRecording.objects.create(
            session=session,
            tenant=session.tenant,
            status=RecordingStatus.RECORDING,
        )
        return Response(
            MeetingRecordingSerializer(recording).data, status=http.HTTP_201_CREATED
        )

    @action(detail=True, methods=["get", "post"])
    def media(self, request, pk=None):
        """``GET/POST /sessions/{id}/media/`` — list or upload captures.

        GET (I-01): Viewer+ lists captured media for the library rail.
        POST (H-01/H-02): Editor+ uploads a new capture, consent-gated.
        """
        session = self.get_object()

        if request.method == "GET":
            return self._list_captures(session)

        if not IsTenantEditor().has_permission(request, self):
            return Response(
                {
                    "code": errors.ROLE_DENIED,
                    "detail": "Uploading a capture requires Editor or above.",
                },
                status=http.HTTP_403_FORBIDDEN,
            )

        has_consent = session.consent_records.filter(revoked_at__isnull=True).exists()
        if not has_consent:
            return Response(
                {
                    "code": errors.CONSENT_MISSING,
                    "detail": (
                        "This session has no active consent. Record consent "
                        "before capturing media."
                    ),
                },
                status=http.HTTP_403_FORBIDDEN,
            )

        serializer = MediaCaptureSerializer(data=request.data)
        if not serializer.is_valid():
            return Response(serializer.errors, status=http.HTTP_400_BAD_REQUEST)

        file = serializer.validated_data["file"]
        usage_tag = serializer.validated_data["usage_tag"]

        from brand_automator.validators import (
            ALLOWED_IMAGE_TYPES,
            ALLOWED_VIDEO_TYPES,
        )

        ALLOWED_MEDIA_TYPES = ALLOWED_IMAGE_TYPES + ALLOWED_VIDEO_TYPES

        content_type = file.content_type
        if content_type in ("application/octet-stream", "", None):
            import mimetypes

            guessed, _ = mimetypes.guess_type(file.name)
            if guessed:
                content_type = guessed

        # Strip codec parameters (e.g. "video/webm;codecs=vp8" -> "video/webm")
        base_type = content_type.split(";")[0].strip() if content_type else ""

        if base_type not in ALLOWED_MEDIA_TYPES:
            return Response(
                {"file": [f"Unsupported media type: {content_type}"]},
                status=http.HTTP_400_BAD_REQUEST,
            )

        safe_filename = sanitize_filename(file.name)
        tenant = session.tenant
        company = session.company

        existing = BrandAsset.objects.filter(
            tenant=tenant, company=company, file_name=safe_filename
        ).first()
        if existing is not None:
            return Response(
                BrandAssetSerializer(existing).data, status=http.HTTP_200_OK
            )

        tenant_id = tenant.id if tenant else "unknown"
        unique_id = uuid.uuid4().hex[:8]
        landing_path = f"_landing/{tenant_id}/{unique_id}_{safe_filename}"
        raw_bucket = tenant.get_raw_bucket() if tenant else gcs_service.bucket_name

        gcs_uploaded = False
        try:
            target_bucket = gcs_service.get_bucket(raw_bucket)
            if target_bucket:
                gcs_service.upload_file(
                    file, landing_path, content_type, bucket_name=raw_bucket
                )
                gcs_uploaded = True
        except Exception as exc:
            logger.exception(
                "GCS upload failed for %s (bucket=%s): %s",
                safe_filename,
                raw_bucket,
                exc,
            )

        try:
            asset = BrandAsset.objects.create(
                tenant=tenant,
                company=company,
                file_name=safe_filename,
                file_type="video" if base_type in ALLOWED_VIDEO_TYPES else "image",
                file_size=file.size,
                gcs_path=landing_path,
                gcs_bucket=raw_bucket,
                processed=False,
                pipeline_status="pending" if gcs_uploaded else "failed",
                pipeline_error=(
                    "" if gcs_uploaded else "GCS not configured - file not stored"
                ),
                usage_tag=usage_tag,
                onboarding_session=session,
            )
        except IntegrityError:
            existing = BrandAsset.objects.filter(
                tenant=tenant, company=company, file_name=safe_filename
            ).first()
            if existing is not None:
                return Response(
                    BrandAssetSerializer(existing).data, status=http.HTTP_200_OK
                )
            return Response(
                {"error": "duplicate_file", "message": "Concurrent upload."},
                status=http.HTTP_409_CONFLICT,
            )

        if gcs_uploaded:
            pipeline_service = get_pipeline_service()
            pipeline_service.publish_asset_event(asset)

        return Response(BrandAssetSerializer(asset).data, status=http.HTTP_201_CREATED)

    @action(detail=True, methods=["delete"], url_path=r"media/(?P<media_pk>[^/.]+)")
    def media_detail(self, request, pk=None, media_pk=None):
        """``DELETE /sessions/{id}/media/{media_pk}/`` — delete a capture."""
        session = self.get_object()
        if not IsTenantEditor().has_permission(request, self):
            return Response(
                {
                    "code": errors.ROLE_DENIED,
                    "detail": "Deleting captures requires Editor or above.",
                },
                status=http.HTTP_403_FORBIDDEN,
            )
        tenant = getattr(request, "tenant", None)
        qs = BrandAsset.objects.filter(onboarding_session=session, pk=media_pk)
        if tenant:
            qs = qs.filter(Q(tenant=tenant) | Q(tenant__isnull=True))
        asset = qs.first()
        if asset is None:
            return Response(status=http.HTTP_404_NOT_FOUND)
        asset.delete()
        return Response(status=http.HTTP_204_NO_CONTENT)


class MeetingRecordingViewSet(
    RoleBasedPermissionMixin,
    mixins.ListModelMixin,
    mixins.RetrieveModelMixin,
    mixins.DestroyModelMixin,
    viewsets.GenericViewSet,
):
    """``/api/v1/onboarding/recordings/{id}/`` — finalising a cycle (§10.2).

    I-01 adds ``retrieve`` with ``?include=signed_urls`` for playback and
    ``destroy`` for Admin+ deletion (§15 RBAC matrix).
    """

    serializer_class = MeetingRecordingSerializer
    queryset = MeetingRecording.objects.all()

    role_permissions = {
        "list": [IsAuthenticated, IsTenantViewer],
        "retrieve": [IsAuthenticated, IsTenantViewer],
        "transcript": [IsAuthenticated, IsTenantViewer],
        "clean_transcript": [IsAuthenticated, IsTenantViewer],
        "stop": [IsAuthenticated, IsTenantEditor],
        # Hands out a URL that accepts the meeting's audio bytes, so it
        # needs the role that may record: an action missing from this dict
        # falls back to bare IsAuthenticated.
        "upload_session": [IsAuthenticated, IsTenantEditor],
        "destroy": [IsAuthenticated, IsTenantAdmin],
    }

    def get_serializer_class(self):
        if self.action == "retrieve":
            return MeetingRecordingDetailSerializer
        return MeetingRecordingSerializer

    def get_queryset(self):
        tenant = getattr(self.request, "tenant", None)
        return MeetingRecording.objects.select_related("session").filter(
            tenant_scope_q(tenant)
        )

    def destroy(self, request, *args, **kwargs):
        """Refuse to delete a recording an issued meeting record was made from.

        The record would outlive the audio and transcript it rests on. A
        recording with only a draft record can go, and takes the draft with it.
        """
        recording = self.get_object()
        if recording_is_frozen(recording):
            return Response(
                {
                    "error": "recording_has_issued_record",
                    "detail": (
                        "A meeting record has been issued from this recording, "
                        "so it cannot be deleted."
                    ),
                },
                status=http.HTTP_409_CONFLICT,
            )
        return super().destroy(request, *args, **kwargs)

    def retrieve(self, request, *args, **kwargs):
        """``GET /recordings/{id}/`` with optional ``?include=signed_urls``.

        Design §10.2: the library pane requests a playback URL on demand
        rather than receiving one in every list response. Signed URLs are
        short-lived (15 min) and minted per request (FR-LIB-01).
        """
        instance = self.get_object()
        data = self.get_serializer(instance).data
        include = request.query_params.get("include", "").split(",")
        if "signed_urls" in include:
            data["playback_url"] = self._mint_playback_url(instance)
        return Response(data)

    def _mint_playback_url(self, recording):
        asset = recording.audio_asset
        if not asset or not asset.gcs_path:
            return None
        result = gcs_service.generate_signed_url(
            asset.gcs_path,
            expiration_minutes=15,
            bucket_name=asset.gcs_bucket,
        )
        return result.get("url") if isinstance(result, dict) else None

    @action(detail=True, methods=["get"])
    def transcript(self, request, pk=None):
        """``GET /recordings/{id}/transcript/`` — post-redaction segments (I-03, O-06).

        FR-LIB-03: the complete transcript for reading, searching and seeking.
        No role can read pre-redaction text — the stored segments are already
        redacted by F-05's pipeline before they enter Redis and are persisted
        here as-is.

        O-06 extends this to include a legal header (date, attendees, consent)
        and resolve speaker names in each segment.
        """
        recording = self.get_object()
        segments = recording.transcript or []

        attendees = list(
            MeetingAttendee.objects.filter(session=recording.session)
            .order_by("stream_index")
            .values("name", "role", "mic_label", "stream_index", "checked_in_at")
        )
        speaker_map = build_speaker_map(attendees)
        enriched = enrich_segments(segments, speaker_map)

        consent_qs = ConsentRecord.objects.filter(
            session=recording.session, revoked_at__isnull=True
        ).order_by("-granted_at")
        consent_row = consent_qs.first()
        consent_dict = None
        if consent_row:
            consent_dict = {
                "subject_name": consent_row.subject_name,
                "method": consent_row.method,
                "granted_at": consent_row.granted_at.isoformat()
                if consent_row.granted_at
                else None,
                "scope": consent_row.scope or {},
            }

        session = recording.session
        company = getattr(session, "company", None)
        company_name = str(company) if company else None
        header = assemble_header(
            recording=recording,
            attendees=[dict(a) for a in attendees],
            consent=consent_dict,
            session_company=company_name,
        )

        return Response(
            {
                "recording_id": str(recording.pk),
                "duration_s": recording.duration_s,
                "header": header,
                "segments": enriched,
            }
        )

    @action(detail=True, methods=["get"], url_path="clean-transcript")
    def clean_transcript(self, request, pk=None):
        """``GET /recordings/{id}/clean-transcript/`` — T2 for the review screen.

        What "View source" shows. The reviewer reads the cleaned transcript;
        the raw one (T1) is kept as the legal record and is not returned here,
        not even as a fallback when no cleaned transcript exists yet.

        ``?t_start=&t_end=`` is a reviewed field's ``source_span``. The span is
        a time range on T1 and T2 has no times, so the turn it became is found
        by text (``find_source_turn``) and marked ``is_source``.
        """
        recording = self.get_object()

        span = None
        raw_start = request.query_params.get("t_start")
        raw_end = request.query_params.get("t_end")
        if raw_start is not None or raw_end is not None:
            try:
                span = (float(raw_start), float(raw_end))
            except (TypeError, ValueError):
                span = None
            if (
                span is None
                or not all(math.isfinite(t) for t in span)
                or span[0] < 0
                or span[1] < span[0]
            ):
                raise ValidationError(
                    {"detail": "t_start and t_end must be given together, as seconds"}
                )

        attendee_names = MeetingAttendee.objects.filter(
            session=recording.session
        ).values_list("name", flat=True)
        turns = split_turns(recording.transcript_clean, attendee_names)
        source_index = None
        if span is not None:
            source_index = find_source_turn(turns, recording.transcript, *span)

        return Response(
            {
                "recording_id": str(recording.pk),
                "available": bool(turns),
                "turns": [
                    {**turn, "is_source": index == source_index}
                    for index, turn in enumerate(turns)
                ],
                "source_index": source_index,
            }
        )

    @action(detail=True, methods=["post"], url_path="upload-session")
    def upload_session(self, request, pk=None):
        """``POST /recordings/{id}/upload-session/`` — mint or resume (AC-1).

        Idempotent by construction: a row that already has a session URL gets
        the same one back. AC-1 wants a process restart to "resume rather than
        restart", and minting a second session for a recording that already
        has one would strand every byte already accepted by the first — the
        operator would re-upload a meeting they had already given us.

        O-07: an optional ``stream_index`` in the body selects a per-mic
        session instead, held in ``stream_assets``. The same idempotency rule
        applies per stream, for the same reason. A request without the field
        takes the single-stream path unchanged.
        """
        stream_index = request.data.get("stream_index")
        if stream_index is not None:
            return self._stream_upload_session(request, pk, stream_index)

        with db_transaction.atomic():
            recording = self.get_queryset().select_for_update(of=("self",)).get(pk=pk)

            if not recording.upload_session_url:
                try:
                    url, path = create_resumable_session(
                        recording, origin=request.headers.get("Origin", "")
                    )
                except UploadSessionError as exc:
                    # 503, not 500: the recording is fine and the operator can
                    # retry. A 500 tells the browser to give up on a meeting
                    # that is still running.
                    return Response(
                        {"error": "upload_unavailable", "detail": str(exc)},
                        status=http.HTTP_503_SERVICE_UNAVAILABLE,
                    )
                recording.upload_session_url = url
                recording.upload_gcs_path = path
                recording.save(update_fields=["upload_session_url", "upload_gcs_path"])

            return Response(
                {
                    "session_url": recording.upload_session_url,
                    "gcs_path": recording.upload_gcs_path,
                    # AC-3: the browser shows this when uploads are failing, and
                    # it comes from configuration rather than being hardcoded in
                    # a component. §18.2: "these strings are the entire user
                    # experience of a failure".
                    "degraded_message": degraded_message(),
                }
            )

    def _stream_upload_session(self, request, pk, raw_index):
        """Mint or resume one mic's session (O-07 AC-1).

        Keyed on ``stream_index`` within ``stream_assets``. Re-minting for a
        stream that already has a session would strand that mic's uploaded
        bytes exactly as it would for the single-stream path, and the operator
        would lose one participant's audio rather than the whole meeting —
        which is harder to notice.

        The GCS round trip happens **outside** the row lock. The browser opens
        one session per mic concurrently against the same recording row, so
        holding the lock across the mint would make N requests queue behind
        each other, each waiting a full network round trip, and tie up N
        workers per recording. The lock is taken afterwards, only to merge the
        result into the JSON column.
        """
        # Parsed rather than coerced. `int(1.5)` is 1, so a client bug that
        # sends a fraction would silently upload to the wrong mic's object
        # instead of saying so. Booleans are ints in Python and are excluded
        # for the same reason.
        if isinstance(raw_index, bool):
            stream_index = None
        elif isinstance(raw_index, int):
            stream_index = raw_index
        elif isinstance(raw_index, str) and re.fullmatch(r"-?\d+", raw_index.strip()):
            # Form-encoded clients send strings; the value is still integral.
            # A full match, not a stripped prefix: `"--5".lstrip("-")` is all
            # digits but `int("--5")` raises, which would answer a malformed
            # body with a 500 instead of the 400 below.
            stream_index = int(raw_index)
        else:
            stream_index = None

        if stream_index is None:
            return Response(
                {
                    "error": "invalid_stream_index",
                    "detail": "stream_index must be an integer.",
                },
                status=http.HTTP_400_BAD_REQUEST,
            )
        # O-03 carries the index in a single byte, so the protocol cannot
        # address a stream outside this range.
        if not 0 <= stream_index <= 255:
            return Response(
                {
                    "error": "invalid_stream_index",
                    "detail": "stream_index must be between 0 and 255.",
                },
                status=http.HTTP_400_BAD_REQUEST,
            )

        def payload(entry):
            return Response(
                {
                    "session_url": entry["session_url"],
                    "gcs_path": entry["gcs_path"],
                    "stream_index": stream_index,
                    "degraded_message": degraded_message(),
                }
            )

        recording = self.get_queryset().get(pk=pk)
        existing = next(
            (
                s
                for s in recording.stream_assets or []
                if s.get("stream_index") == stream_index
            ),
            None,
        )
        # The resume case takes no lock and makes no GCS call, which is the
        # common one: the browser re-asks after a reconnect.
        if existing and existing.get("session_url"):
            return payload(existing)

        try:
            url, path = create_resumable_session(
                recording,
                origin=request.headers.get("Origin", ""),
                stream_index=stream_index,
            )
        except UploadSessionError as exc:
            return Response(
                {"error": "upload_unavailable", "detail": str(exc)},
                status=http.HTTP_503_SERVICE_UNAVAILABLE,
            )

        with db_transaction.atomic():
            locked = self.get_queryset().select_for_update(of=("self",)).get(pk=pk)
            streams = list(locked.stream_assets or [])
            entry = next(
                (s for s in streams if s.get("stream_index") == stream_index), None
            )
            if entry and entry.get("session_url"):
                # A concurrent request for this same mic won the race. Return
                # the winner's session so both clients address one object; the
                # session minted above is left empty and GCS expires it. Two
                # live sessions for one mic would split its audio across two
                # objects, which is worse than one abandoned session.
                return payload(entry)
            if entry is None:
                entry = {"stream_index": stream_index}
                streams.append(entry)
            entry["session_url"] = url
            entry["gcs_path"] = path
            streams.sort(key=lambda s: s.get("stream_index", 0))
            locked.stream_assets = streams
            locked.save(update_fields=["stream_assets", "updated_at"])

        return payload(entry)

    @action(detail=True, methods=["post"])
    @db_transaction.atomic
    def stop(self, request, pk=None):
        """Finalise exactly the row it opened (AC-2).

        ``UPLOADED``, never ``TRANSCRIBED``: the transcript arrives
        asynchronously from F-05 or the F-06 backfill, and the library has to
        be able to say "transcribing" honestly rather than claiming a
        transcript that does not exist yet.
        """
        recording = self.get_object()
        # Re-locked through get_queryset(), not the global manager: that
        # keeps the tenant filter and select_related("session") applied. The
        # authorisation is not lost today — get_object() above already
        # 404s a cross-tenant id — but a global re-fetch means the lock and
        # the permission check disagree about which rows exist, and it costs
        # an extra session query during serialisation.
        #
        # of=("self",) is required, not stylistic. These querysets
        # select_related nullable FKs, which become LEFT OUTER JOINs, and
        # PostgreSQL refuses "FOR UPDATE cannot be applied to the nullable
        # side of an outer join". Locking only this table sidesteps that
        # while still locking the row that is about to be written — and it
        # is why the original code reached for the global manager.
        recording = (
            self.get_queryset().select_for_update(of=("self",)).get(pk=recording.pk)
        )

        if recording.stopped_at is not None:
            # Idempotent: a second stop must not move the duration. An
            # operator double-clicking should not change what the library
            # reports about their meeting.
            #
            # F-03 AC-4 strengthens this: "replaying the same finalisation
            # with the same Idempotency-Key produces no second asset". The
            # early return already prevents that for a retry of a *completed*
            # stop, and _register_asset below is keyed as well, so the
            # protection does not depend on which of the two fires first.
            return Response(MeetingRecordingSerializer(recording).data)

        payload = RecordingStopSerializer(data=request.data)
        payload.is_valid(raise_exception=True)

        recording.stopped_at = timezone.now()
        recording.status = RecordingStatus.UPLOADED
        # Only when the client reported one. Wall-clock is never computed —
        # see RecordingStopSerializer for why.
        duration = payload.validated_data.get("duration_s")
        fields = ["stopped_at", "status", "updated_at", "finalise_key"]
        if duration is not None:
            recording.duration_s = duration
            fields.append("duration_s")

        # AC-4: the recording row reflects reality. B-08 left `audio_asset`
        # null because there was no upload to point at; there is now.
        asset = self._register_asset(recording, request)
        if asset is not None:
            recording.audio_asset = asset
            fields.append("audio_asset")

        # O-06: snapshot attendees and consent at stop time so the legal
        # header is frozen even if the data changes later.
        attendees = list(
            MeetingAttendee.objects.filter(session=recording.session)
            .order_by("stream_index")
            .values("name", "role", "mic_label", "stream_index", "checked_in_at")
        )

        # O-07 AC-4: one BrandAsset per mic, registered inside this same
        # atomic block as the legacy asset above. Finalisation is all-or-none
        # across streams — a half-registered meeting would send some
        # participants' audio through ingestion and silently drop the rest.
        if self._register_stream_assets(recording, request, attendees):
            fields.append("stream_assets")

        consent_qs = ConsentRecord.objects.filter(
            session=recording.session, revoked_at__isnull=True
        ).order_by("-granted_at")
        consent_row = consent_qs.first()
        consent_snapshot = None
        if consent_row:
            consent_snapshot = {
                "subject_name": consent_row.subject_name,
                "method": consent_row.method,
                "granted_at": consent_row.granted_at.isoformat()
                if consent_row.granted_at
                else None,
                "scope": consent_row.scope or {},
            }
        recording.summary = {
            **recording.summary,
            "legal_header": {
                "started_at_utc": recording.started_at.isoformat()
                if recording.started_at
                else None,
                "attendees": [
                    {
                        "name": a["name"],
                        "role": a["role"],
                        "mic_label": a["mic_label"],
                        "stream_index": a["stream_index"],
                        "checked_in_at": a["checked_in_at"].isoformat()
                        if a.get("checked_in_at")
                        else None,
                    }
                    for a in attendees
                ],
                "consent": consent_snapshot,
            },
        }
        if "summary" not in fields:
            fields.append("summary")

        recording.save(update_fields=fields)

        # I-02: trigger async summary generation via the OIA service.
        from apps.onboarding.tasks import trigger_recording_summary

        duration = (recording.stopped_at - recording.started_at).total_seconds()
        try:
            trigger_recording_summary.delay(
                tenant_id=str(recording.tenant_id),
                recording_id=str(recording.pk),
                session_id=str(recording.session_id),
                started_at=0.0,
                stopped_at=duration,
            )
        except Exception:
            logger.warning("Could not enqueue summary for recording %s", recording.pk)

        return Response(MeetingRecordingSerializer(recording).data)

    def _register_asset(self, recording, request):
        """Point a BrandAsset at the uploaded object, once (AC-4).

        Once is the whole requirement. The browser retries finalisation after
        a network drop — that is the same drop AC-2 is about — so this runs
        more than once in the ordinary course of a bad connection, and a
        second BrandAsset would put the same meeting through ingestion twice
        and into RAG twice.

        The key comes from the caller's `Idempotency-Key` header, falling back
        to the upload path, which is itself unique per recording. Falling back
        rather than requiring the header keeps an older client from creating
        duplicates simply by not knowing about it.
        """
        if recording.audio_asset_id:
            return recording.audio_asset
        if not recording.upload_gcs_path:
            # Nothing was uploaded — a recording that never started, or one
            # whose session could not be minted. Finalising is still correct;
            # inventing an asset for absent bytes is not.
            return None

        # Header first, then the body.
        #
        # The header is the convention and other clients should use it. The
        # body is there because this project's apiClient takes no custom
        # headers and forbids raw fetch — widening shared HTTP infrastructure
        # so one endpoint can read one header is a larger change than the
        # requirement justifies. Both are the same key; neither is preferred
        # by the logic below.
        key = (
            request.headers.get("Idempotency-Key", "").strip()
            or str(request.data.get("idempotency_key") or "").strip()
            or recording.upload_gcs_path
        )[:128]

        existing = MeetingRecording.objects.filter(
            pk=recording.pk, finalise_key=key, audio_asset__isnull=False
        ).first()
        if existing is not None:
            return existing.audio_asset

        company = recording.session.company
        asset = BrandAsset.objects.create(
            tenant=recording.tenant,
            company=company,
            onboarding_session=recording.session,
            file_name=recording.upload_gcs_path.rsplit("/", 1)[-1],
            # "other", not "video": §10.1 calls this audio, and the curation
            # pipeline branches on this value. Miscalling it video would send
            # a meeting recording down a frame-extraction path.
            file_type="other",
            file_size=0,
            gcs_path=recording.upload_gcs_path,
        )
        recording.finalise_key = key
        return asset

    def _register_stream_assets(self, recording, request, attendees) -> bool:
        """One BrandAsset per mic stream (O-07 AC-1, AC-4).

        Returns whether ``stream_assets`` changed, so the caller can include
        it in ``update_fields`` rather than saving the column unconditionally.

        Replay-safe for the same reason ``_register_asset`` is, by a different
        mechanism: the browser retries finalisation after a network drop, and a
        second BrandAsset would put one participant's audio through ingestion
        and into RAG twice. Here the guard is the landing path — unique per
        mint — rather than an idempotency key, because the key identifies the
        request and what needs identifying is the object.

        ``speaker_name`` is denormalised onto the entry from O-05's roll call
        rather than looked up later. The attendee row is editable and the
        asset is an archive: what the archive claims about who was recorded
        must be what was true when the recording stopped.
        """
        streams = list(recording.stream_assets or [])
        if not streams:
            return False

        speaker_names = {
            a["stream_index"]: a.get("name", "") for a in attendees if a.get("name")
        }

        company = recording.session.company
        changed = False

        for entry in streams:
            index = entry.get("stream_index")
            path = entry.get("gcs_path")
            if entry.get("brand_asset_id") or not path:
                # Already registered, or nothing was uploaded for this mic —
                # a stream whose session was never minted. Inventing an asset
                # for absent bytes is worse than leaving the entry bare.
                continue

            # The landing path is the replay guard: it carries a fresh uuid per
            # mint, so one already attached to an asset means this stream was
            # registered by an earlier finalisation attempt.
            existing = BrandAsset.objects.filter(
                tenant=recording.tenant, gcs_path=path
            ).first()
            asset = existing or BrandAsset.objects.create(
                tenant=recording.tenant,
                company=company,
                # Set, unlike the single-stream asset, so the M-02 BrandAsset
                # store can find these rows. `DjangoBrandAssetStore` filters on
                # `onboarding_session`, so leaving it null would delete the
                # audio from the bucket while the rows describing it — path,
                # file name, speaker — survived the erasure.
                onboarding_session=recording.session,
                file_name=path.rsplit("/", 1)[-1],
                # "other" for the same reason as the single-stream asset:
                # §10.1 calls this audio and curation branches on the value.
                file_type="other",
                file_size=0,
                gcs_path=path,
            )
            entry["brand_asset_id"] = str(asset.pk)
            # Set on both branches. A resumed finalisation must leave the entry
            # in the same state a first-pass one would, or the archive's claim
            # about who was recorded depends on how many times the browser
            # retried.
            if index in speaker_names:
                entry["speaker_name"] = speaker_names[index]
            changed = True

        if changed:
            recording.stream_assets = streams
        return changed


class FieldProvenanceViewSet(
    RoleBasedPermissionMixin, mixins.RetrieveModelMixin, viewsets.GenericViewSet
):
    """``/api/v1/onboarding/provenance/{id}/`` — review actions (§10.2).

    Confirm and edit are POST actions rather than PATCH because they are not
    field updates: each one records a human decision, sets the reviewer and
    timestamp, and emits EVT-109. A PATCH surface would invite a client to
    write ``status`` or ``extracted_value`` directly.
    """

    serializer_class = FieldProvenanceSerializer
    queryset = FieldProvenance.objects.all()

    role_permissions = {
        "retrieve": [IsAuthenticated, IsTenantViewer],
        "confirm": [IsAuthenticated, IsTenantEditor],
        "edit": [IsAuthenticated, IsTenantEditor],
    }

    def get_queryset(self):
        tenant = getattr(self.request, "tenant", None)
        return FieldProvenance.objects.select_related("session").filter(
            tenant_scope_q(tenant)
        )

    def _refuse_key_without_admin(self, row):
        """§15 and §10.2: "Admin (KEY) / Editor (SECONDARY)".

        An Editor may run extraction but may not sign off an identity-defining
        field — §3 puts it plainly, "KEY fields require explicit ADMIN
        confirmation before final submit". Returns a response to send, or None
        to proceed.

        AC-4 delegation: an Owner may name an Editor as ``key_confirm_delegate``
        in the session config. That Editor can then confirm KEY fields for that
        session only.
        """
        if row.classification != FieldClassification.KEY:
            return None
        if IsTenantAdmin().has_permission(self.request, self):
            return None
        session = row.session
        delegate_id = (session.config or {}).get("key_confirm_delegate")
        try:
            delegate_id = int(delegate_id) if delegate_id is not None else None
        except (TypeError, ValueError):
            delegate_id = None
        if delegate_id is not None and self.request.user.pk == delegate_id:
            return None
        return Response(
            {
                "code": errors.ROLE_DENIED,
                "detail": (
                    "A KEY field requires Admin confirmation. Editors may "
                    "review SECONDARY fields only."
                ),
                "classification": row.classification,
            },
            status=http.HTTP_403_FORBIDDEN,
        )

    @action(detail=True, methods=["post"])
    @db_transaction.atomic
    def confirm(self, request, pk=None):
        """Accept the extracted value as-is.

        Idempotent: confirming an already-CONFIRMED row returns 200 and emits
        nothing. A second event would inflate the confirm-without-edit rate
        that §17.3 reads as extraction quality.
        """
        row = self.get_object()

        refusal = self._refuse_key_without_admin(row)
        if refusal is not None:
            return refusal

        # Lock before reading the status. Without this the idempotency below
        # is only *sequentially* idempotent: two concurrent confirms can both
        # read PENDING, both write CONFIRMED and both emit EVT-109, which
        # inflates the confirm-without-edit rate §17.3 reads as quality.
        row = self.get_queryset().select_for_update(of=("self",)).get(pk=row.pk)

        if row.status == ProvenanceStatus.CONFIRMED:
            return Response(self.get_serializer(row).data)

        row.status = ProvenanceStatus.CONFIRMED
        row.reviewed_by = request.user if request.user.is_authenticated else None
        row.reviewed_at = timezone.now()
        # #725: a resolved dispute keeps none of the rejected values.
        row.conflict_candidates = []
        row.save(
            update_fields=[
                "status",
                "reviewed_by",
                "reviewed_at",
                "conflict_candidates",
                "updated_at",
            ]
        )

        emit_provenance_reviewed(
            tenant_id=row.tenant_id,
            session_id=row.session_id,
            field_name=row.field_name,
            action=ACTION_CONFIRM,
            edit_distance=0,
            classification=row.classification,
        )
        return Response(self.get_serializer(row).data)

    @action(detail=True, methods=["post"])
    @db_transaction.atomic
    def edit(self, request, pk=None):
        """Record a human value alongside — never over — the extracted one."""
        row = self.get_object()

        refusal = self._refuse_key_without_admin(row)
        if refusal is not None:
            return refusal

        row = self.get_queryset().select_for_update(of=("self",)).get(pk=row.pk)

        payload = ProvenanceEditSerializer(data=request.data)
        payload.is_valid(raise_exception=True)
        final_value = payload.validated_data["final_value"]
        # #728: a pick is a choice between two extractions, not a correction.
        # Only a value the row actually offers counts as one; a stale card
        # (dispute settled, or the value dropped past the cap) must reload.
        picked = payload.validated_data["from_candidate"]
        if picked:
            # Compared in a type-preserving canonical form: Python's == treats
            # True == 1 and 1200 == 1200.0 as equal, which would let a client
            # record a different value as a pick. The row then stores the
            # candidate's own value, never the client's copy of it.
            wanted = _canonical(final_value)
            match = next(
                (
                    c
                    for c in row.conflict_candidates or []
                    if _canonical(c.get("value")) == wanted
                ),
                None,
            )
            if row.status != ProvenanceStatus.CONFLICT or match is None:
                return Response(
                    {
                        "final_value": (
                            "That competing value is no longer offered. "
                            "The field now shows its current values."
                        )
                    },
                    status=http.HTTP_409_CONFLICT,
                )
            final_value = match["value"]

        # Same shape rules as the profile (#712): a string where the budget
        # object belongs is refused here, before anything is written.
        if row.model_name == "Company":
            try:
                validate_company_field(row.field_name, final_value)
            except ValidationError as exc:
                raise ValidationError({"final_value": exc.detail})

        extracted_text = _as_text(row.extracted_value)
        final_text = _as_text(final_value)
        distance = levenshtein(extracted_text, final_text)

        # An EDITED row can be edited again. Saving it with the value it
        # already holds is not a new correction: no review event and no
        # golden candidate, or a pick (#728) re-saved untouched would enter
        # the dataset as a human edit. The row and, for an Admin, the profile
        # are still written, so an Admin can put an Editor's value into the
        # profile by saving it as it stands.
        unchanged = (
            not picked
            and row.status == ProvenanceStatus.EDITED
            and _canonical(row.final_value) == _canonical(final_value)
        )

        row.final_value = final_value
        row.status = ProvenanceStatus.EDITED
        row.reviewed_by = request.user if request.user.is_authenticated else None
        row.reviewed_at = timezone.now()
        # #725: a resolved dispute keeps none of the rejected values.
        row.conflict_candidates = []
        row.save(
            update_fields=[
                "final_value",
                "status",
                "reviewed_by",
                "reviewed_at",
                "conflict_candidates",
                "updated_at",
            ]
        )
        # Same transaction as the row: the profile and the review never
        # disagree, and a failed write takes the edit (and its event) with it.
        # Only for those allowed to change the profile directly: PATCH
        # /companies/ is Admin-only, and an Editor (or a KEY delegate) may
        # review but must not reach the profile through this side door.
        if IsTenantAdmin().has_permission(request, self):
            _write_reviewed_value(row)

        if unchanged:
            return Response(self.get_serializer(row).data)

        emit_provenance_reviewed(
            tenant_id=row.tenant_id,
            session_id=row.session_id,
            field_name=row.field_name,
            action=ACTION_PICK if picked else ACTION_EDIT,
            edit_distance=0 if picked else distance,
            classification=row.classification,
        )

        # The golden dataset scores the extraction prompt against what the
        # reviewer decided. A generated row's text came from the generation
        # prompt, so an edit to it says nothing about extraction (#709). A
        # pick holds no human-written value, only a choice between two
        # extractions, the first of which a reviewer had accepted (#728).
        if row.origin == ProvenanceOrigin.GENERATED or picked:
            return Response(self.get_serializer(row).data)

        normalised = distance / max(len(extracted_text), len(final_text), 1)

        # #733: queued only once the edit has committed (a rolled-back edit
        # sends nothing), and a broker outage costs one candidate, never the
        # reviewer's edit.
        candidate = dict(
            tenant_id=str(row.tenant_id),
            session_id=str(row.session_id),
            field_name=row.field_name,
            extracted_value=extracted_text,
            admin_final_value=final_text,
            edit_distance=normalised,
            classification=row.classification,
            evidence_ref=_build_evidence_ref(row),
        )
        db_transaction.on_commit(lambda: _queue_golden_candidate(candidate))

        return Response(self.get_serializer(row).data)


_SEND_SOCKET_TIMEOUTS = {"socket_connect_timeout": 1, "socket_timeout": 1}


def _queue_golden_candidate(candidate: dict) -> None:
    """Send a golden-dataset candidate to Celery; log, never raise (#733).

    Runs from ``on_commit``, after the edit is saved and the row lock is
    released, but still inside the reviewer's request, so the send is bounded:
    the task ignores its result (no result-backend wait), and it goes over its
    own connection with 1 s socket timeouts and one retry. The app's pooled
    connection has no socket timeout, so a broker that drops packets rather
    than refusing them would hold the request for the OS connect timeout
    (minutes) on every attempt. Measured: ~0.6 s refused, ~2 s black-holed.

    A failed send loses the candidate (#733 D-2): the log names the field and
    the error type, never the values, which are the reviewer's words.
    """
    from brand_automator.celery import app
    from apps.onboarding.tasks import emit_golden_candidate

    try:
        with app.connection_for_write(transport_options=_SEND_SOCKET_TIMEOUTS) as c:
            emit_golden_candidate.apply_async(
                kwargs=candidate, connection=c, retry_policy={"max_retries": 1}
            )
    except Exception as exc:  # noqa: BLE001 - any broker failure, by design
        logger.warning(
            "golden_candidate_not_queued field=%s error=%s",
            candidate["field_name"],
            type(exc).__name__,
        )


def _write_reviewed_value(row) -> None:
    """Put a reviewer's edit into the company profile (#719).

    The wizard writes the profile and then the review row; the review screen
    used to write only the row, so the profile kept the value the reviewer
    had just corrected. Called inside ``edit``'s transaction, after the #712
    shape check, so ``final_value`` already meets the profile's rules.

    Only the one field is saved, so a wizard save of another field made
    meanwhile is kept; ``post_save`` still queues the RAG sync. ``None``
    never arrives: ``ProvenanceEditSerializer`` refuses it, and a discard is
    the field's own empty value (``[]``, ``""``).
    """
    # The allow-list extraction writes through (``patch_company_fields``):
    # contract details such as the signatory's email are never written from
    # the review flow either.
    writable = all_mapped_fields() - contract_fields.written_only_fields()
    if row.model_name != "Company" or row.field_name not in writable:
        return
    company = (
        # Scoped through the row, which ``edit`` fetched from the
        # tenant-scoped queryset: the session's own company, nothing wider.
        Company.objects.filter(pk=row.session.company_id)
        .select_for_update()
        .first()
    )
    if company is None:
        return
    setattr(company, row.field_name, row.final_value)
    company.save(update_fields=[row.field_name, "updated_at"])


def _reviewed_fields(company, fields) -> set[str]:
    """Fields of ``company`` a person has settled or disputed (PG-06, #719).

    CONFIRMED and EDITED values are the reviewer's; a CONFLICT is waiting for
    one. A machine write may replace none of them -- the same rule
    ``_generation_gaps`` applies to generated text.
    """
    return set(
        FieldProvenance.objects.filter(
            session__company=company,
            model_name="Company",
            field_name__in=list(fields),
            status__in=(*PROTECTED_STATUSES, ProvenanceStatus.CONFLICT),
        ).values_list("field_name", flat=True)
    )


def _as_text(value) -> str:
    """A value's string form, for edit distance only.

    JSON values are canonicalised with sorted keys so that a reordering is
    not mistaken for an edit. The result is used to compute one integer and
    then discarded — it never reaches the event.
    """
    if isinstance(value, str):
        return value
    return json.dumps(value, sort_keys=True, default=str)


def _build_evidence_ref(row) -> str:
    """Build a concise evidence reference from a FieldProvenance row (L-02)."""
    span = row.source_span
    if isinstance(span, dict) and "recording_id" in span:
        t_start = span.get("t_start", 0)
        t_end = span.get("t_end", 0)
        return f"recording:{span['recording_id']}:{t_start}-{t_end}"
    if row.source_recording_id:
        return f"recording:{row.source_recording_id}"
    if row.source_media_id:
        return f"media:{row.source_media_id}"
    return "unknown"


class ResearchBriefViewSet(
    RoleBasedPermissionMixin,
    mixins.RetrieveModelMixin,
    mixins.ListModelMixin,
    viewsets.GenericViewSet,
):
    """``/api/v1/onboarding/research-briefs/`` — read a stored brief (C-02).

    Read-only by design. The agent writes through
    :func:`upsert_research_brief` behind ``X-Service-Token``; exposing a
    writable surface here would be a second way into the same row with weaker
    guarantees, and the brief is the agent's output rather than something an
    operator authors.

    VIEWER may read. §15 puts SKL-OIA-01 at ALLOW/ALLOW/ALLOW/DENY, but that
    governs *invoking* research — spending money on Tavily calls — not reading
    a brief that already exists. §15's own VIEW_RESULT verdict exists for
    exactly this distinction.
    """

    serializer_class = ResearchBriefSerializer
    queryset = ResearchBrief.objects.all()

    role_permissions = {
        "list": [IsAuthenticated, IsTenantViewer],
        "retrieve": [IsAuthenticated, IsTenantViewer],
    }

    def get_queryset(self):
        tenant = getattr(self.request, "tenant", None)
        qs = ResearchBrief.objects.select_related("session").filter(
            tenant_scope_q(tenant)
        )
        name = self.request.query_params.get("company_name")
        if name:
            # Normalised, so a caller searching "Kalyani Roasters Pvt Ltd"
            # finds the brief stored under "kalyani roasters". Matching the
            # raw string would make the lookup depend on how the operator
            # typed it, which is the thing normalisation exists to remove.
            qs = qs.filter(normalised_name=normalise_company_name(name))
        return qs


def _service_tenant(request):
    """The tenant an internal service is acting for, from ``X-Tenant-ID``.

    **Not** ``request.tenant``. Settings put
    ``django_tenants.middleware.default.DefaultTenantMiddleware`` in the chain,
    which falls back to the *public* tenant whenever the host does not match a
    tenant domain — which is always, for an internal service-to-service call
    over the cluster network. Reading ``request.tenant`` on these endpoints
    therefore attributed every agent write to the public tenant regardless of
    which operator it was for.

    That is a cross-tenant defect, not a cosmetic one: ResearchBrief is unique
    on ``(tenant, normalised_name)``, so two tenants researching the same
    business would collide on one public-tenant row — the second overwriting
    the first, and both able to read it.

    ``X-Tenant-ID`` is the fleet's established convention for this; see
    ``automation/internal_views.py`` and the header table in the root
    CLAUDE.md. It is trusted because the caller already proved itself with the
    shared service token. §15's "never read the role from a body" governs a
    *user's* claims; this is a service naming which tenant it acts for.

    Returns ``(tenant, error_response)``. A missing or unknown id is an error
    rather than a fallback, because every fallback available here is wrong:
    the public tenant mixes tenants together, and None makes the row visible
    to all of them.
    """
    raw = request.META.get("HTTP_X_TENANT_ID", "").strip()
    if not raw:
        return None, Response(
            {"error": "X-Tenant-ID header required"},
            status=http.HTTP_400_BAD_REQUEST,
        )
    try:
        tenant = Tenant.objects.filter(pk=raw).first()
    except (ValueError, TypeError):
        # The pk is a BigAutoField, so a non-numeric header raises ValueError
        # out of the queryset rather than returning nothing — a 500 on a
        # request boundary, from a caller sending a malformed header. An id
        # that cannot name a tenant is the same answer as one that names no
        # tenant.
        tenant = None
    if tenant is None:
        return None, Response(
            {"error": f"unknown tenant {raw!r}"},
            status=http.HTTP_400_BAD_REQUEST,
        )
    return tenant, None


@api_view(["POST"])
@permission_classes([AllowAny])
def upsert_research_brief(request):
    """``POST /api/v1/onboarding/research-briefs/upsert/`` — the agent's write.

    ``X-Service-Token`` rather than JWT, matching the fleet: the caller is
    OIA, not a browser, and there is no user session behind it. ``AllowAny``
    is on the DRF permission because the token check below *is* the
    authentication — the same shape as ``orchestration.views.callback_debug``.

    ``hmac.compare_digest`` rather than ``==``: token comparison is the one
    place an early-exit equality check leaks length and prefix through timing.

    **Upsert, not create.** Re-running research for the same business updates
    the row in place. The alternative — accumulating versions — would put a
    second, differently-shaped history alongside Questionnaire's for something
    the backlog never asks to version.

    **A degraded brief never overwrites a good one.** It represents the
    absence of research, so persisting one would let a brief Tavily outage
    erase real findings that cost money to obtain. The agent applies the same
    rule to its Redis cache; enforcing it here too means a future caller
    cannot bypass it.
    """
    token = request.META.get("HTTP_X_SERVICE_TOKEN", "")
    expected = getattr(settings, "OIA_SERVICE_TOKEN", "") or decouple_config(
        "OIA_SERVICE_TOKEN", default=""
    )
    if not expected or not hmac.compare_digest(token, expected):
        return Response(
            {"error": "Invalid or missing X-Service-Token"},
            status=http.HTTP_403_FORBIDDEN,
        )

    brief = request.data.get("brief")
    company_name = str(request.data.get("company_name") or "").strip()
    if not isinstance(brief, dict) or not company_name:
        return Response(
            {"error": "company_name and a brief object are required"},
            status=http.HTTP_400_BAD_REQUEST,
        )

    degraded = bool(brief.get("degraded"))
    normalised = normalise_company_name(company_name)

    tenant, error = _service_tenant(request)
    if error is not None:
        return error

    if degraded:
        # Return the existing row if there is one, so the caller sees what is
        # actually stored rather than assuming its degraded copy landed.
        existing = (
            ResearchBrief.objects.filter(tenant_scope_q(tenant))
            .filter(normalised_name=normalised)
            .first()
        )
        return Response(
            {
                "stored": False,
                "reason": "a degraded brief does not overwrite stored research",
                "existing": (
                    ResearchBriefSerializer(existing).data if existing else None
                ),
            },
            status=http.HTTP_200_OK,
        )

    session_id = request.data.get("session_id")
    session = None
    if session_id:
        session = (
            OnboardingSession.objects.filter(tenant_scope_q(tenant))
            .filter(pk=session_id)
            .first()
        )

    with db_transaction.atomic():
        row, created = ResearchBrief.objects.update_or_create(
            tenant=tenant,
            normalised_name=normalised,
            defaults={
                "company_name": company_name,
                "brief": brief,
                "session": session,
                "degraded": False,
                "degraded_reason": "",
                "fact_count": len(brief.get("facts") or []),
                "unknown_count": len(brief.get("open_unknowns") or []),
            },
        )

    return Response(
        {
            "stored": True,
            "created": created,
            "brief": ResearchBriefSerializer(row).data,
        },
        status=http.HTTP_201_CREATED if created else http.HTTP_200_OK,
    )


def _mandatory_refusal(verb: str) -> Response:
    """Why a contract-detail question cannot be changed.

    Their wording is fixed so it is the same for every client and can be
    reviewed once; dropping one would let a record be prepared without the
    detail it needs.
    """
    return Response(
        {
            "error": f"a mandatory question cannot be {verb}",
            "detail": (
                "Contract-detail questions are fixed. Once the detail is "
                "confirmed, the next revision of the questionnaire leaves "
                "the question out."
            ),
        },
        status=http.HTTP_409_CONFLICT,
    )


class QuestionnaireViewSet(
    RoleBasedPermissionMixin,
    mixins.RetrieveModelMixin,
    mixins.ListModelMixin,
    viewsets.GenericViewSet,
):
    """``/api/v1/onboarding/questionnaires/`` — read a generated set (C-03).

    Read-only here. The agent writes through :func:`create_questionnaire`
    behind ``X-Service-Token``, and C-04 adds the edit and approval actions as
    explicit POSTs rather than a PATCH surface, for the same reason
    FieldProvenance does: those record human decisions, not field updates.
    """

    serializer_class = QuestionnaireSerializer
    queryset = Questionnaire.objects.all()

    role_permissions = {
        "list": [IsAuthenticated, IsTenantViewer],
        "retrieve": [IsAuthenticated, IsTenantViewer],
        # Refinement follows §15's SKL-OIA-01..03 row, which is ALLOW for
        # OWNER, ADMIN and EDITOR and DENY for VIEWER.
        "rewrite": [IsAuthenticated, IsTenantEditor],
        "drop": [IsAuthenticated, IsTenantEditor],
        "reorder": [IsAuthenticated, IsTenantEditor],
        "revise": [IsAuthenticated, IsTenantEditor],
        "clone": [IsAuthenticated, IsTenantEditor],
        # Approval is ADMIN. §15 has no row for it — a gap worth reporting —
        # so this follows the card's "As an Admin" and the precedent of
        # CONFIRM_KEY_FIELD, which is ADMIN-only because it is a decision
        # rather than an edit. Approval gates whether a meeting may start.
        "approve": [IsAuthenticated, IsTenantAdmin],
    }

    def get_queryset(self):
        tenant = getattr(self.request, "tenant", None)
        # Prefetch the children: the serializer nests them, and without this
        # a list of N questionnaires is N+1 queries.
        queryset = (
            Questionnaire.objects.select_related("company", "session")
            .prefetch_related("questions")
            .filter(tenant_scope_q(tenant))
        )

        # Filtered server-side (C-05). The Onboarding Interface wants "the
        # approved questionnaire for this session"; without these the client
        # would fetch the list and filter it, which is correct only until the
        # list is long enough to paginate and then silently shows nothing.
        session = self.request.query_params.get("session")
        if session:
            try:
                queryset = queryset.filter(session_id=session)
            except (ValueError, TypeError):
                queryset = queryset.none()

        status = self.request.query_params.get("status")
        if status:
            queryset = queryset.filter(status=status.upper())

        return queryset

    # ── AC-1 · refinement, per question and per set ──────────────────

    def _draft_or_refuse(self, locked: bool = True):
        """The questionnaire, if it is still a DRAFT.

        An APPROVED set is frozen (AC-2). Refusing here rather than letting
        the database trigger fire gives the operator the useful answer —
        "revise it" — instead of an integrity error.
        """
        queryset = self.get_queryset()
        if locked:
            queryset = queryset.select_for_update(of=("self",))
        row = queryset.filter(pk=self.kwargs["pk"]).first()
        if row is None:
            raise Http404
        if row.status != QuestionnaireStatus.DRAFT:
            return None, Response(
                {
                    "error": f"questionnaire {row.pk} is {row.status}",
                    "detail": "Approved sets are frozen. POST to revise/ first.",
                },
                status=http.HTTP_409_CONFLICT,
            )
        return row, None

    @staticmethod
    def _renumber(questionnaire) -> None:
        """Make ordering contiguous from zero.

        AC-1 requires it after *every* operation, which is why this is one
        helper rather than arithmetic repeated in four places — a dropped
        question that left a hole would put the meeting view out of step with
        the numbers the operator refers to out loud.
        """
        for index, question in enumerate(
            questionnaire.questions.order_by("order", "id")
        ):
            if question.order != index:
                question.order = index
                question.save(update_fields=["order"])
        # Queried fresh, not through the related manager: get_queryset()
        # prefetches "questions", so questionnaire.questions.count() answers
        # from the cache populated before this request deleted anything, and
        # the stored count silently drifts from the rows.
        questionnaire.question_count = Question.objects.filter(
            questionnaire=questionnaire
        ).count()
        questionnaire.save(update_fields=["question_count", "updated_at"])

    @action(detail=True, methods=["post"])
    def rewrite(self, request, pk=None):
        """Replace one question's text."""
        with db_transaction.atomic():
            questionnaire, refusal = self._draft_or_refuse()
            if refusal is not None:
                return refusal

            question = questionnaire.questions.filter(
                pk=request.data.get("question_id")
            ).first()
            text = str(request.data.get("text") or "").strip()
            if question is None:
                return Response(
                    {"error": "question_id is not in this questionnaire"},
                    status=http.HTTP_400_BAD_REQUEST,
                )
            if not text:
                return Response(
                    {"error": "text is required"},
                    status=http.HTTP_400_BAD_REQUEST,
                )
            if question.mandatory:
                return _mandatory_refusal("reworded")

            question.text = text
            question.origin = QuestionOrigin.PREPARED
            question.save(update_fields=["text", "origin", "updated_at"])

        return Response(QuestionnaireSerializer(questionnaire).data)

    @action(detail=True, methods=["post"])
    def drop(self, request, pk=None):
        """Remove one question and close the gap."""
        with db_transaction.atomic():
            questionnaire, refusal = self._draft_or_refuse()
            if refusal is not None:
                return refusal

            question = questionnaire.questions.filter(
                pk=request.data.get("question_id")
            ).first()
            if question is None:
                return Response(
                    {"error": "question_id is not in this questionnaire"},
                    status=http.HTTP_400_BAD_REQUEST,
                )
            if question.mandatory:
                return _mandatory_refusal("dropped")
            question.delete()
            self._renumber(questionnaire)

        questionnaire.refresh_from_db()
        return Response(QuestionnaireSerializer(questionnaire).data)

    @action(detail=True, methods=["post"])
    def reorder(self, request, pk=None):
        """Set the order from a full list of question ids.

        The list must name every question exactly once. A partial list would
        leave the rest in an order nobody chose, and silently accepting one
        is how an operator ends up reading questions in a sequence they did
        not approve.
        """
        with db_transaction.atomic():
            questionnaire, refusal = self._draft_or_refuse()
            if refusal is not None:
                return refusal

            requested = request.data.get("question_ids")
            existing = list(questionnaire.questions.values_list("id", flat=True))
            if not isinstance(requested, list) or sorted(
                str(i) for i in requested
            ) != sorted(str(i) for i in existing):
                return Response(
                    {
                        "error": "question_ids must list every question exactly once",
                        "expected": existing,
                    },
                    status=http.HTTP_400_BAD_REQUEST,
                )

            for index, question_id in enumerate(requested):
                questionnaire.questions.filter(pk=question_id).update(order=index)
            self._renumber(questionnaire)

        questionnaire.refresh_from_db()
        return Response(QuestionnaireSerializer(questionnaire).data)

    # ── AC-2 · approval freezes a version ────────────────────────────

    @action(detail=True, methods=["post"])
    def approve(self, request, pk=None):
        """Freeze the set and move the session PREPARING → READY."""
        with db_transaction.atomic():
            questionnaire, refusal = self._draft_or_refuse()
            if refusal is not None:
                return refusal

            if not questionnaire.questions.exists():
                return Response(
                    {"error": "an empty questionnaire cannot be approved"},
                    status=http.HTTP_400_BAD_REQUEST,
                )

            questionnaire.status = QuestionnaireStatus.APPROVED
            questionnaire.approved_by = request.user
            questionnaire.approved_at = timezone.now()
            questionnaire.save(
                update_fields=["status", "approved_by", "approved_at", "updated_at"]
            )

            # Through B-04's table, never by assignment — the card's note, and
            # the reason the state machine has no hole. The table already had
            # this edge.
            if questionnaire.session is not None:
                try:
                    transition(questionnaire.session, SessionStatus.READY)
                except InvalidTransition as exc:
                    return Response(
                        {"error": errors.INVALID_TRANSITION, "detail": str(exc)},
                        status=http.HTTP_409_CONFLICT,
                    )

        questionnaire.refresh_from_db()
        return Response(QuestionnaireSerializer(questionnaire).data)

    # ── AC-3 · revision creates a version, never mutates ─────────────

    @action(detail=True, methods=["post"])
    def revise(self, request, pk=None):
        """Open version n+1 as a DRAFT, leaving version n intact.

        ``select_for_update`` on the approved row is the real protection
        against two operators revising at once — not the partial unique
        constraint, which cannot bite while ``company`` is NULL, and NULL is
        the common case because prep precedes onboarding.
        """
        with db_transaction.atomic():
            approved = (
                self.get_queryset()
                .select_for_update(of=("self",))
                .filter(pk=pk)
                .first()
            )
            if approved is None:
                raise Http404
            if approved.status != QuestionnaireStatus.APPROVED:
                return Response(
                    {"error": f"questionnaire {approved.pk} is not APPROVED"},
                    status=http.HTTP_409_CONFLICT,
                )
            if hasattr(approved, "superseded_by"):
                return Response(
                    {
                        "error": "this version has already been revised",
                        "next_version": approved.superseded_by.pk,
                    },
                    status=http.HTTP_409_CONFLICT,
                )

            draft = Questionnaire.objects.create(
                tenant=approved.tenant,
                company=approved.company,
                session=approved.session,
                status=QuestionnaireStatus.DRAFT,
                version=approved.version + 1,
                depth=approved.depth,
                question_count=approved.question_count,
                source_chat_session_id=approved.source_chat_session_id,
                supersedes=approved,
            )
            Question.objects.bulk_create(
                [
                    Question(
                        questionnaire=draft,
                        order=q.order,
                        text=q.text,
                        origin=q.origin,
                        workflow_target=q.workflow_target,
                        target_field=q.target_field,
                        category=q.category,
                        mandatory=q.mandatory,
                        status=QuestionStatus.OPEN,
                    )
                    for q in approved.questions.order_by("order", "id")
                ]
            )
            # A revision is usually opened for a later meeting: drop the
            # contract questions answered since, add any that are new.
            # Prep runs before onboarding, so the questionnaire's own company
            # is usually NULL; the session's is the one onboarding filled in.
            company = approved.company or getattr(approved.session, "company", None)
            _sync_mandatory_questions(draft, company)

        draft.refresh_from_db()
        return Response(
            QuestionnaireSerializer(draft).data, status=http.HTTP_201_CREATED
        )

    # ── D-05 · reuse a template for another company ──────────────────

    @action(detail=True, methods=["post"])
    def clone(self, request, pk=None):
        """Copy a template questionnaire for another company in this tenant.

        Only from ``is_template``: cloning an arbitrary questionnaire would
        let one company's prepared questions appear under another's name with
        no record of where they came from. The template flag is the operator
        saying "this set is meant to be reused".
        """
        source = self.get_queryset().filter(pk=pk).first()
        if source is None:
            raise Http404
        if not source.is_template:
            return Response(
                {"error": "only a template questionnaire can be cloned"},
                status=http.HTTP_409_CONFLICT,
            )

        tenant = getattr(request, "tenant", None)
        company = Company.objects.filter(
            tenant=tenant, pk=request.data.get("company_id")
        ).first()
        if company is None:
            return Response(
                {"error": "company_id must name a company in this tenant"},
                status=http.HTTP_400_BAD_REQUEST,
            )

        with db_transaction.atomic():
            clone = Questionnaire.objects.create(
                tenant=source.tenant,
                company=company,
                status=QuestionnaireStatus.DRAFT,
                version=1,
                depth=source.depth,
                question_count=source.question_count,
            )
            Question.objects.bulk_create(
                [
                    Question(
                        questionnaire=clone,
                        order=q.order,
                        text=q.text,
                        origin=QuestionOrigin.PREPARED,
                        workflow_target=q.workflow_target,
                        target_field=q.target_field,
                        category=q.category,
                        mandatory=q.mandatory,
                        status=QuestionStatus.OPEN,
                    )
                    for q in source.questions.order_by("order", "id")
                ]
            )
            # A template carries the template company's outstanding details,
            # not this one's.
            _sync_mandatory_questions(clone, company)

        clone.refresh_from_db()
        return Response(
            QuestionnaireSerializer(clone).data, status=http.HTTP_201_CREATED
        )


def _normalised(text: str) -> str:
    """A question's identity for dedupe: case and spacing are not meaning."""
    return " ".join(text.lower().split())


def _contract_fields_outstanding(company) -> list[contract_fields.ContractField]:
    """The contract details still to be collected for this company.

    Outstanding means empty, or filled by extraction and not yet confirmed. A
    value the agent wrote and nobody has reviewed is a guess about a legal
    name or an address, and asking once more is cheaper than signing a guess.

    With no company — the common case before onboarding starts — everything
    is outstanding.
    """
    return outstanding_contract_fields(company)


def _sync_mandatory_questions(questionnaire, company) -> int:
    """Make a DRAFT carry exactly the outstanding contract questions, first.

    Called wherever a draft is created or grown, so no path can produce a
    questionnaire without them. Returns how many were added.

    - an outstanding detail with no question gets one, at the front;
    - a mandatory question whose detail has since been answered and confirmed
      is removed, so a later meeting does not ask for it again;
    - everything else is left where the operator put it.

    Only ever touches a DRAFT. An approved set is frozen, and a contract
    question appearing in it after approval would be a checklist the operator
    did not approve.
    """
    if questionnaire.status != QuestionnaireStatus.DRAFT:
        return 0

    outstanding = _contract_fields_outstanding(company)
    wanted = {item.field for item in outstanding}

    present: set[str] = set()
    for question in questionnaire.questions.filter(mandatory=True):
        if question.target_field in wanted:
            present.add(question.target_field)
        else:
            question.delete()

    missing = [item for item in outstanding if item.field not in present]
    if missing:
        # Open a gap at the front, then fill it. Ordering is made contiguous
        # again below, so the size of the shift only has to be large enough.
        questionnaire.questions.update(order=F("order") + len(missing))
        Question.objects.bulk_create(
            [
                Question(
                    questionnaire=questionnaire,
                    order=index,
                    text=item.question,
                    origin=QuestionOrigin.PREPARED,
                    workflow_target=WorkflowTarget.WF1,
                    target_field=item.field,
                    category=QuestionCategory.CONTRACTUAL,
                    mandatory=True,
                    status=QuestionStatus.OPEN,
                )
                for index, item in enumerate(missing)
            ]
        )

    QuestionnaireViewSet._renumber(questionnaire)
    return len(missing)


def _land_questions(*, tenant, company, session, cleaned, depth, chat_session_id):
    """Where a generated set lands, and what it adds (#668).

    Returns ``(questionnaire, created_count, appended)``.

    A second prep turn used to create another version 1, because this endpoint
    hardcoded the version and ignored whatever the session already had. Four
    cases, and the one that matters is the third:

    - nothing yet — version 1 DRAFT, which is what this endpoint always did.
    - a DRAFT — append to it. Nothing is approved, so there is no curation to
      protect and a new version would be noise.
    - an APPROVED version — open version n+1 as a DRAFT with ``supersedes``
      set, carrying the approved questions forward *and* appending the new
      ones. The approved row is never mutated and ``session.questionnaire``
      is left pointing at it, so the operator keeps the checklist they
      approved until they approve its successor. Repointing it at a draft is
      precisely the defect that got the first implementation of this removed.
    - an APPROVED version already superseded — append to the existing
      successor. ``supersedes`` is a OneToOneField, so a second draft for the
      same parent cannot exist.

    Mirrors ``QuestionnaireViewSet.revise``, which is C-04's pattern: the
    approved row is locked for update, because the partial unique constraint
    cannot bite while ``company`` is NULL and NULL is the common case before
    onboarding starts.

    Locking, in the order it has to happen:

    The **session** row is locked first, not the questionnaire. Locking only
    the questionnaire leaves the first turn unserialised — there is no row to
    lock yet — so two concurrent callbacks both saw ``existing is None`` and
    each created its own version 1. The partial unique constraint does not
    catch it either, for the same reason it does not catch a double revise:
    ``company`` is NULL before onboarding starts. The session row always
    exists, so locking it serialises the whole read-then-create sequence.

    Both locks go through the tenant scope rather than the global manager, so
    the lock and the permission check cannot disagree about which rows exist.
    ``tests/test_locking_is_tenant_scoped.py`` enforces that by inspecting this
    module's source, and it is right to: a global lock here is invisible until
    two tenants collide.

    Residual, accepted: a questionnaire with no session (``session is None``)
    cannot be serialised this way, because there is no row to lock. Nothing
    ties those rows together either, so "a duplicate version 1 for the
    session" is not a state they can reach.
    """
    existing = None
    if session is not None:
        # Serialise on the session before reading, or the first turn races.
        (
            OnboardingSession.objects.filter(tenant_scope_q(tenant))
            .select_for_update()
            .filter(pk=session.pk)
            .first()
        )
        existing = (
            Questionnaire.objects.filter(tenant_scope_q(tenant))
            .select_for_update(of=("self",))
            .filter(session=session)
            .order_by("-version", "-id")
            .first()
        )

    carried: list[Question] = []
    appended = False

    if existing is None:
        target = Questionnaire.objects.create(
            tenant=tenant,
            company=company,
            session=session,
            status=QuestionnaireStatus.DRAFT,
            version=1,
            depth=depth,
            question_count=0,
            source_chat_session_id=chat_session_id,
        )
    elif existing.status == QuestionnaireStatus.DRAFT:
        target = existing
        appended = True
    else:
        successor = getattr(existing, "superseded_by", None)
        if successor is not None:
            target = successor
            appended = True
        else:
            target = Questionnaire.objects.create(
                tenant=existing.tenant,
                company=existing.company,
                session=existing.session,
                status=QuestionnaireStatus.DRAFT,
                version=existing.version + 1,
                depth=depth,
                question_count=0,
                source_chat_session_id=chat_session_id,
                supersedes=existing,
            )
            carried = list(existing.questions.order_by("order", "id"))

    seen = {_normalised(q.text) for q in carried}
    seen.update(_normalised(t) for t in target.questions.values_list("text", flat=True))

    rows: list[Question] = []
    order = target.questions.count()
    for q in carried:
        rows.append(
            Question(
                questionnaire=target,
                order=order,
                text=q.text,
                origin=q.origin,
                workflow_target=q.workflow_target,
                target_field=q.target_field,
                category=q.category,
                mandatory=q.mandatory,
                status=QuestionStatus.OPEN,
            )
        )
        order += 1

    for item in cleaned:
        key = _normalised(item["text"])
        if key in seen:
            # Repeated prep turns re-surface the same unknowns, and a
            # questionnaire that asks the operator the same thing four times is
            # worse than one that asks it once.
            continue
        seen.add(key)
        rows.append(
            Question(
                # No tenant field: B-01 scopes Question through its
                # questionnaire rather than repeating the FK, so the tenant is
                # one row away and cannot disagree with itself.
                questionnaire=target,
                order=order,
                text=item["text"],
                origin=QuestionOrigin.PREPARED,
                workflow_target=item["workflow_target"],
                target_field=item["target_field"],
                status=QuestionStatus.OPEN,
            )
        )
        order += 1

    Question.objects.bulk_create(rows)
    target.question_count = target.questions.count()
    target.save(update_fields=["question_count", "updated_at"])
    # After the generated set has landed, so the contract questions are always
    # on top of the count the operator asked for rather than part of it.
    _sync_mandatory_questions(target, company)
    # Carried rows are not additions. On the superseding path `rows` holds the
    # whole new draft -- every approved question copied forward plus whatever
    # was new -- so returning len(rows) reported the draft's size and told a
    # caller that asked for two questions that it had added fifteen. The two
    # existing assertions on this number both sat on the DRAFT-append path,
    # where nothing is carried and the two expressions agree, which is why it
    # read as correct.
    return target, len(rows) - len(carried), appended


@api_view(["POST"])
@permission_classes([AllowAny])
def create_questionnaire(request):
    """``POST /api/v1/onboarding/questionnaires/generate/`` — the agent's write.

    ``X-Service-Token`` and ``AllowAny`` for the same reason as
    :func:`upsert_research_brief`: the caller is OIA, not a browser, and the
    token check below is the authentication.

    **Validation happens here, not only in the agent.** ``target_field`` is
    checked against B-06's shared vocabulary and WF3 coverage is required,
    because C-03's technical note is explicit that an invented field name
    breaks J-02's join, and FR-PREP-08 says a set covering only the wizard
    pages "fails generation". Enforcing that at the write boundary means a
    second caller — a replay, a fixture, a future story — cannot bypass it.

    Always creates version 1 in DRAFT (AC-4). Regeneration and versioning are
    C-04's, and inventing a version scheme here would prejudge it.
    """
    token = request.META.get("HTTP_X_SERVICE_TOKEN", "")
    expected = getattr(settings, "OIA_SERVICE_TOKEN", "")
    if not expected or not hmac.compare_digest(token, expected):
        return Response(
            {"error": "Invalid or missing X-Service-Token"},
            status=http.HTTP_403_FORBIDDEN,
        )

    questions = request.data.get("questions")
    if not isinstance(questions, list) or not questions:
        return Response(
            {"error": "questions must be a non-empty list"},
            status=http.HTTP_400_BAD_REQUEST,
        )

    vocabulary = all_mapped_fields()
    cleaned: list[dict] = []
    invented: list[str] = []

    for index, item in enumerate(questions):
        if not isinstance(item, dict):
            return Response(
                {"error": f"question {index} is not an object"},
                status=http.HTTP_400_BAD_REQUEST,
            )
        text = str(item.get("text") or "").strip()
        if not text:
            return Response(
                {"error": f"question {index} has no text"},
                status=http.HTTP_400_BAD_REQUEST,
            )

        target = str(item.get("workflow_target") or "").strip().upper()
        if target not in WorkflowTarget.values:
            return Response(
                {
                    "error": (
                        f"question {index} has workflow_target {target!r}; "
                        f"expected one of {sorted(WorkflowTarget.values)}"
                    )
                },
                status=http.HTTP_400_BAD_REQUEST,
            )

        field = str(item.get("target_field") or "").strip()
        if field and field not in vocabulary:
            # Dropped to empty rather than rejecting the whole set: one
            # invented name should cost that question its mapping, not cost
            # the operator their questionnaire. Reported so it is visible.
            invented.append(field)
            field = ""
        elif field in contract_fields.contract_field_names():
            # The fixed contract question owns this field; a generated one
            # claiming it would sit beside it as a second, unreviewed ask.
            field = ""

        cleaned.append(
            {
                "text": text,
                "workflow_target": target,
                "target_field": field,
            }
        )

    covered = {q["workflow_target"] for q in cleaned}
    missing = sorted(set(WorkflowTarget.values) - covered)
    if WorkflowTarget.WF3 in missing:
        # FR-PREP-08 names this one specifically: "a set that covers only the
        # five wizard pages fails generation". WF3 is the clause the
        # requirement review added, and it is the one a model silently drops.
        return Response(
            {
                "error": "no WF3 question was generated",
                "detail": (
                    "FR-PREP-08 requires campaign and creative coverage — "
                    "existing ads, business photography, brand assets in use"
                ),
                "missing_workflows": missing,
            },
            status=http.HTTP_400_BAD_REQUEST,
        )

    tenant, error = _service_tenant(request)
    if error is not None:
        return error

    session = None
    session_id = request.data.get("session_id")
    if session_id:
        # Strict, not tenant_scope_q. That predicate admits tenant-less rows,
        # which is correct for a user reading data that predates
        # multi-tenancy and wrong for a service write that was handed an
        # explicit tenant: there is no reason to attach a row from outside it.
        try:
            session = OnboardingSession.objects.filter(
                tenant=tenant, pk=session_id
            ).first()
        except (ValueError, TypeError):
            session = None

    company = None
    company_id = request.data.get("company_id")
    if company_id:
        # Scoped to the header tenant. Unscoped, a service-token caller could
        # attach this questionnaire to another tenant's Company by guessing an
        # id — the same class of cross-tenant defect this PR exists to fix,
        # one field further along.
        try:
            company = Company.objects.filter(tenant=tenant, pk=company_id).first()
        except (ValueError, TypeError):
            company = None
        if company is None:
            return Response(
                {"error": f"company {company_id!r} does not belong to this tenant"},
                status=http.HTTP_400_BAD_REQUEST,
            )
    elif session is not None:
        company = session.company

    with db_transaction.atomic():
        questionnaire, created_count, appended = _land_questions(
            tenant=tenant,
            company=company,
            session=session,
            cleaned=cleaned,
            depth=depth_from(request.data.get("depth")),
            chat_session_id=str(request.data.get("chat_session_id") or "")[:64],
        )

    body = QuestionnaireSerializer(questionnaire).data
    # So a caller can tell "a new version is open" from "your draft grew", and
    # how much of what it sent was new rather than a repeat.
    body["appended_to_existing"] = appended
    body["questions_added"] = created_count
    if invented:
        body["dropped_target_fields"] = sorted(set(invented))
    if missing:
        body["thin_workflows"] = missing

    return Response(body, status=http.HTTP_201_CREATED)


@api_view(["GET"])
@permission_classes([AllowAny])
def field_vocabulary(request):
    """``GET /api/v1/onboarding/field-vocabulary/`` — the target_field names.

    C-03's technical note requires target_field to be "drawn from the shared
    apps/onboarding/field_map.py vocabulary introduced in B-06, not invented
    per generation, or J-02 cannot join questions to fields".

    Served rather than duplicated into the agent. The generator needs the list
    *in its prompt* — the write endpoint already drops invented names, but a
    generator working blind would have most of its mappings dropped, which
    satisfies the constraint while losing the joins J-02 needs. One source
    beats two that drift, and this is a list of field names, not a secret.

    Service-token authenticated because the caller is OIA, and tenant-free
    because the vocabulary is a property of the schema rather than of a
    tenant's data.
    """
    token = request.META.get("HTTP_X_SERVICE_TOKEN", "")
    expected = getattr(settings, "OIA_SERVICE_TOKEN", "")
    if not expected or not hmac.compare_digest(token, expected):
        return Response(
            {"error": "Invalid or missing X-Service-Token"},
            status=http.HTTP_403_FORBIDDEN,
        )
    return Response(
        {
            "fields": sorted(all_mapped_fields()),
            # What the fixed contract questions already ask about, so the
            # generator spends none of its own count repeating them.
            "covered": [
                {"field": item.field, "topic": item.topic}
                for item in contract_fields.CONTRACT_FIELDS
            ],
        },
        status=http.HTTP_200_OK,
    )


def _consent_block(session) -> dict:
    """One session's consent state, for IG-08 (F-01).

    Reported on *every* branch of live-precheck, including the ones that refuse
    for other reasons. A caller that finds `consent` present on one response
    and absent on another has to guess, and the agent's safe guess — refuse —
    would turn an unapproved questionnaire into a consent error on the
    operator's screen.

    The subject's name is deliberately absent. §19 and FR-GDPR-01 put it in the
    tenant-scoped database, which is the subject-access-request surface; the
    agent needs to know *whether* there is consent, never whose.
    """
    latest = (
        ConsentRecord.objects.filter(session=session).order_by("-granted_at").first()
    )
    if latest is None:
        return {"present": False, "active": False, "consent_id": None}
    return {
        "present": True,
        "active": latest.is_active,
        "consent_id": str(latest.pk),
    }


def _ticket_block(request, session) -> dict:
    """Resolve the socket ticket the agent presented (F-04 AC-1).

    Returns a uniform shape on every path — valid or not, present or not — so
    the agent never has to distinguish "this deploy does not send auth" from
    "this ticket is bad". The first would be a reason to fail open, and
    failing open on authentication is how a gate becomes decorative.

    `role` is the role the ticket was minted with, not one re-derived here:
    the ticket is a record of a decision Django already made, and re-deriving
    it would let a role change mid-meeting silently widen what an open socket
    may do.
    """
    claims = resolve(request.query_params.get("ticket", ""))
    if claims is None:
        return {"valid": False, "reason": "invalid_or_expired_ticket"}

    if claims.session_id != str(session.pk):
        # A ticket for another session. Refused rather than honoured for the
        # session it names, because the caller asked about *this* one.
        return {"valid": False, "reason": "ticket_session_mismatch"}

    return {
        "valid": True,
        "tenant_id": claims.tenant_id,
        "company_id": claims.company_id,
        "user_id": claims.user_id,
        "role": claims.role,
        # NFR-SEC-02: the socket closes 4401 when this passes, whether or not
        # a message is in flight.
        "valid_until": claims.valid_until,
    }


@api_view(["GET"])
@permission_classes([AllowAny])
def live_precheck(request, pk):
    """``GET /api/v1/onboarding/sessions/{id}/live-precheck/`` — IG-10's data.

    One call that answers exactly the question the WebSocket gate asks, rather
    than making the agent fetch a session, read its questionnaire id and fetch
    that too. Two reads to decide one thing is two chances to decide it on a
    stale half.

    Returns ``approved`` plus the reason, because C-04 AC-4 requires the close
    to carry "a message naming the missing approval" — a bare false would make
    the agent invent the wording, and it would drift from what Django knows.
    """
    token = request.META.get("HTTP_X_SERVICE_TOKEN", "")
    expected = getattr(settings, "OIA_SERVICE_TOKEN", "")
    if not expected or not hmac.compare_digest(token, expected):
        return Response(
            {"error": "Invalid or missing X-Service-Token"},
            status=http.HTTP_403_FORBIDDEN,
        )

    tenant, error = _service_tenant(request)
    if error is not None:
        return error

    try:
        session = (
            OnboardingSession.objects.select_related("questionnaire", "company")
            .prefetch_related("questionnaire__questions")
            .filter(tenant=tenant, pk=pk)
            .first()
        )
    except (ValueError, TypeError):
        session = None

    if session is None:
        # 404, not 403 — FR-PREP-06 is explicit that a cross-tenant read must
        # not confirm the row exists.
        return Response({"error": "session not found"}, status=http.HTTP_404_NOT_FOUND)

    # F-04 AC-1: the handshake authenticates, resolves the tenant, checks the
    # role and confirms consent — "all before accept()". The agent already
    # calls this endpoint at that moment, so the answer to all of it travels
    # in one response. Two reads to decide one thing is two chances to decide
    # it on a stale half, which is the argument this endpoint was built on.
    auth = _ticket_block(request, session)

    company_name = ""
    if session.company is not None:
        company_name = getattr(session.company, "name", "") or ""

    questionnaire = session.questionnaire
    if questionnaire is None:
        return Response(
            {
                "approved": False,
                "session_status": session.status,
                "questionnaire_status": None,
                "company_name": company_name,
                "consent": _consent_block(session),
                "auth": auth,
                "reason": (
                    "This session has no questionnaire yet. Prepare and approve "
                    "one before starting the meeting."
                ),
            }
        )

    approved = questionnaire.status == QuestionnaireStatus.APPROVED

    questions = []
    if approved:
        questions = [
            {
                "id": q.pk,
                "text": q.text,
                "order": q.order,
                "target_field": q.target_field,
                "workflow_target": q.workflow_target,
                "status": q.status,
            }
            for q in questionnaire.questions.order_by("order", "id")
        ]

    return Response(
        {
            "approved": approved,
            "session_status": session.status,
            "questionnaire_status": questionnaire.status,
            "questionnaire_id": questionnaire.pk,
            "company_name": company_name,
            "consent": _consent_block(session),
            "auth": auth,
            "questions": questions,
            "reason": (
                ""
                if approved
                else (
                    f"Questionnaire {questionnaire.pk} is "
                    f"{questionnaire.status}. Approve it in preparation before "
                    "starting the meeting."
                )
            ),
        }
    )


class ScheduledMeetingViewSet(
    RoleBasedPermissionMixin,
    mixins.ListModelMixin,
    mixins.RetrieveModelMixin,
    mixins.CreateModelMixin,
    mixins.UpdateModelMixin,
    viewsets.GenericViewSet,
):
    """``/api/v1/onboarding/calendar/events/`` — the in-app calendar (D-01).

    §10.2 writes the path as ``/calendar/events/``. Mounted under
    ``/onboarding/`` because every other endpoint in this app is, and a lone
    top-level route would be the odd one out for a calendar that, per the
    card, "shows onboarding meetings and nothing else".

    AC-3 maps directly onto §15: Owner, Admin and Editor create and edit; a
    Viewer reads. Deletion is deliberately absent — cancelling *releases* the
    session and keeps the record, which is what AC-1 asks for and what D-03's
    sync will need to reconcile against.
    """

    serializer_class = ScheduledMeetingSerializer
    queryset = ScheduledMeeting.objects.all()

    role_permissions = {
        "list": [IsAuthenticated, IsTenantViewer],
        "retrieve": [IsAuthenticated, IsTenantViewer],
        "create": [IsAuthenticated, IsTenantEditor],
        "update": [IsAuthenticated, IsTenantEditor],
        "partial_update": [IsAuthenticated, IsTenantEditor],
        "cancel": [IsAuthenticated, IsTenantEditor],
    }

    #: What a client is told when it tries to edit somebody's own diary entry.
    EXTERNAL_IS_READ_ONLY = (
        "This meeting was created in Google Calendar. Edit it there — this app "
        "mirrors it and is not its system of record."
    )

    def _refuse_if_external(self, meeting) -> None:
        """§11: external meetings appear "read-only alongside in-app ones".

        Enforced here rather than by the database, because sharing one table
        was the deliberate choice (§10.2 names a single endpoint) and a check
        constraint cannot express "writable through the API but writable by
        the sync loop". Every write path routes through this method so there
        is one place to be wrong, and a test per path.

        It also keeps AC-4 honest. If a client could edit a GOOGLE-origin
        meeting, the next pull would silently overwrite the edit — the rule
        says Google wins for externally created events — and the operator
        would watch their change evaporate with no explanation.
        """
        if meeting is not None and meeting.origin == MeetingOrigin.GOOGLE:
            raise PermissionDenied(self.EXTERNAL_IS_READ_ONLY)

    def get_object(self):
        instance = super().get_object()
        if self.request.method not in SAFE_METHODS:
            # Re-read under a row lock. `update()` below holds the transaction
            # open across lookup, validation and save, so an edit and a new
            # booking on the same session serialise: either the edit commits
            # first, or it waits, then sees the COMPLETED status the booking
            # wrote and is refused by the serializer. Without the lock the
            # edit validated a stale SCHEDULED row and saved that status back
            # over COMPLETED, tripping `one_scheduled_meeting_per_session` as
            # a 500 -- even for a title-only change (PR #693 review).
            instance = (
                self._tenant_scoped()
                .select_for_update(of=("self",))
                .get(pk=instance.pk)
            )
            self._refuse_if_external(instance)
        return instance

    def update(self, request, *args, **kwargs):
        # The transaction the row lock in get_object lives in. PUT and PATCH
        # both arrive here (partial_update delegates to update).
        with db_transaction.atomic():
            return super().update(request, *args, **kwargs)

    def _tenant_scoped(self):
        """Every meeting this tenant may see, with no window applied.

        Separate from get_queryset because the window belongs to *listing*.
        cancel() used the filtered queryset and would 404 a meeting that
        exists whenever the client happened to send from/to — a detail route
        inheriting a list concern.
        """
        tenant = getattr(self.request, "tenant", None)
        return ScheduledMeeting.objects.select_related(
            "session", "session__company"
        ).filter(tenant_scope_q(tenant))

    def get_queryset(self):
        queryset = self._tenant_scoped()

        # A calendar asks for a window, not for everything. Filtered
        # server-side for the same reason C-05's questionnaire list is: a
        # client narrowing a paginated response is correct until page two.
        #
        # Parsed rather than passed through. A raw string went straight into a
        # DateTimeField lookup, so "?from=soon" raised out of the queryset and
        # became a 500 on an ordinary GET; a naive value also compares against
        # aware columns unpredictably. An unparseable window is a client bug,
        # so it is a 400 rather than a silent full-range read.
        # `to` is exclusive. The pane sends the day *after* the last square in
        # the grid, so an inclusive lte fetched a meeting starting exactly on
        # that boundary and then never rendered it — a row paid for, counted,
        # and invisible. `from` stays inclusive: it is the first square.
        for param, lookup in (("from", "ends_at__gte"), ("to", "starts_at__lt")):
            raw = self.request.query_params.get(param)
            if not raw:
                continue
            parsed = parse_datetime(raw)
            if parsed is None:
                raise ValidationError({param: f"{raw!r} is not an ISO-8601 datetime."})
            if django_timezone.is_naive(parsed):
                # UTC, not the server's local zone: the column is UTC and a
                # naive value from a browser is already an instant.
                parsed = django_timezone.make_aware(parsed, dt_timezone.utc)
            queryset = queryset.filter(**{lookup: parsed})
        return queryset

    def create(self, request, *args, **kwargs):
        """Create, converting the one-per-session clash into a 409.

        The serializer rejects a session that already has a scheduled
        meeting, with a 400 naming the remedy. This closes the narrow race
        that check cannot: two requests can both pass validation before
        either inserts, and the loser reaches the database.

        Without this the loser got an IntegrityError 500. A 409 is the
        honest answer -- someone booked first, which is a different fact
        from "your request was malformed" -- and it tells the client to
        re-read rather than treat the response as a bug.
        """
        try:
            return super().create(request, *args, **kwargs)
        except IntegrityError as exc:
            if "one_scheduled_meeting_per_session" not in str(exc):
                raise
            return Response(
                {
                    "session": [
                        "This session was given a scheduled meeting while "
                        "this request was in flight. Reload and reschedule "
                        "the existing meeting instead."
                    ]
                },
                status=http.HTTP_409_CONFLICT,
            )

    def perform_create(self, serializer):
        with db_transaction.atomic():
            # A meeting on this session whose window has already passed
            # happened; it is no longer the session's live booking. Marking
            # it COMPLETED is what lets the new row past
            # `one_scheduled_meeting_per_session`, and doing it in the same
            # transaction means a failed insert leaves the old one untouched.
            #
            # `update()` rather than `save()`: it leaves `updated_at` alone,
            # so the D-03 push sweep does not see the past meeting as edited
            # and re-patch an event that already took place.
            session = serializer.validated_data.get("session")
            if session is not None:
                ScheduledMeeting.objects.filter(
                    session=session,
                    status=MeetingStatus.SCHEDULED,
                    ends_at__lte=timezone.now(),
                ).update(status=MeetingStatus.COMPLETED)

            serializer.save(
                tenant=getattr(self.request, "tenant", None),
                organiser=self.request.user,
                # Set here, never taken from the client. A caller that could
                # post origin=GOOGLE would mint a meeting nobody can
                # subsequently edit, and one the sync loop believes Google
                # owns.
                origin=MeetingOrigin.APP,
            )

    @action(detail=True, methods=["post"])
    def cancel(self, request, pk=None):
        """Cancel the meeting and release its session (AC-1).

        The row survives. Deleting it would erase the fact that a meeting was
        booked at all, which an operator asking "what happened to Tuesday"
        needs, and would leave D-03 unable to tell a cancellation from a
        record that never existed.
        """
        with db_transaction.atomic():
            # _tenant_scoped, not get_queryset: cancelling must not depend on
            # whether the caller happened to include from/to on the request.
            meeting = (
                self._tenant_scoped()
                .select_for_update(of=("self",))
                .filter(pk=pk)
                .first()
            )
            if meeting is None:
                raise Http404
            # cancel() reads through _tenant_scoped rather than get_object, so
            # the guard there does not cover it. Cancelling an external meeting
            # is an edit like any other.
            self._refuse_if_external(meeting)
            if meeting.status == MeetingStatus.CANCELLED:
                return Response(
                    {"error": "This meeting is already cancelled."},
                    status=http.HTTP_409_CONFLICT,
                )
            if meeting.status == MeetingStatus.COMPLETED:
                return Response(
                    {"error": "This meeting has already taken place."},
                    status=http.HTTP_409_CONFLICT,
                )

            meeting.status = MeetingStatus.CANCELLED
            meeting.save(update_fields=["status", "updated_at"])

        return Response(ScheduledMeetingSerializer(meeting).data)


# ── Three-Tier Transcript: session description (F-01) ────────────────


@api_view(["GET"])
@permission_classes([IsAuthenticated, IsTenantViewer])
def session_description(request, pk):
    """``GET /api/v1/onboarding/sessions/<pk>/description/``

    Returns the T3 description and T2 transcript of every recording in the
    session, oldest first — a session can hold any number of meetings.
    """
    tenant = getattr(request, "tenant", None)
    qs = OnboardingSession.objects.all()
    if tenant:
        qs = qs.filter(tenant_scope_q(tenant))
    else:
        qs = qs.filter(tenant__isnull=True)

    session = get_object_or_404(qs, pk=pk)
    recordings = MeetingRecording.objects.filter(session=session).order_by("created_at")
    return Response(
        {
            "meetings": [
                {
                    "recording_id": rec.pk,
                    "started_at": rec.started_at,
                    "description": rec.description or "",
                    "transcript_clean": rec.transcript_clean or "",
                }
                for rec in recordings
            ]
        }
    )


# ── Internal service-to-service endpoint (I-02) ─────────────────────


@api_view(["PATCH"])
@permission_classes([AllowAny])
def update_recording_summary(request, pk):
    """``PATCH /api/v1/onboarding/internal/recordings/<pk>/summary/``

    OIA writes the generated summary back to MeetingRecording and transitions
    status to SUMMARIZED. X-Service-Token auth (same pattern as
    upsert_research_brief).
    """
    token = request.META.get("HTTP_X_SERVICE_TOKEN", "")
    expected = getattr(settings, "OIA_SERVICE_TOKEN", "") or decouple_config(
        "OIA_SERVICE_TOKEN", default=""
    )
    if not expected or not hmac.compare_digest(token, expected):
        return Response(
            {"error": "Invalid or missing X-Service-Token"},
            status=http.HTTP_403_FORBIDDEN,
        )

    tenant, error = _service_tenant(request)
    if error is not None:
        return error

    summary = request.data.get("summary")
    if not isinstance(summary, dict):
        return Response(
            {"error": "summary object is required"},
            status=http.HTTP_400_BAD_REQUEST,
        )

    with db_transaction.atomic():
        recording = (
            MeetingRecording.objects.filter(pk=pk, tenant=tenant)
            .select_for_update(of=("self",))
            .first()
        )
        if recording is None:
            return Response(
                {"error": "Recording not found"},
                status=http.HTTP_404_NOT_FOUND,
            )

        if recording.status == RecordingStatus.FAILED:
            return Response(
                {"error": "Cannot summarise a failed recording"},
                status=http.HTTP_409_CONFLICT,
            )

        recording.summary = summary
        transcript = request.data.get("transcript")
        update_fields = ["summary", "status", "updated_at"]
        # Once a meeting record has been issued from this recording, the texts
        # it was made from are fixed: a record that says one thing beside a
        # transcript that now says another is worse than either alone. The
        # summary and paths may still move; the words may not.
        frozen = recording_is_frozen(recording)
        if frozen:
            logger.info(
                "recording_texts_frozen recording=%s — transcript, clean "
                "transcript and description left unchanged",
                recording.pk,
            )
        if (
            not frozen
            and isinstance(transcript, list)
            and all(
                isinstance(seg, dict)
                and isinstance(seg.get("text"), str)
                and isinstance(seg.get("t_start"), (int, float))
                and isinstance(seg.get("t_end"), (int, float))
                for seg in transcript
            )
        ):
            recording.transcript = transcript
            update_fields.append("transcript")

        # #662: record whether the transcript covers the whole recording.
        #
        # Columns rather than a read through `summary["transcript_coverage"]`
        # because the library list has to answer "is this partial?" for every
        # row at once, and a free-form JSON blob cannot be filtered or
        # indexed. They stay NULL when the agent sends no coverage block —
        # "never assessed" is a third state, distinct from complete, and it is
        # the honest answer for anything finalised by an older agent.
        coverage = summary.get("transcript_coverage")
        if (
            not frozen
            and isinstance(coverage, dict)
            and isinstance(coverage.get("complete"), bool)
        ):
            recording.transcript_complete = coverage["complete"]
            missing = coverage.get("missing_s")
            if isinstance(missing, (int, float)) and missing >= 0:
                recording.transcript_missing_s = int(missing)
            update_fields += ["transcript_complete", "transcript_missing_s"]

        # Three-Tier Transcript: T2 clean transcript, T3 description, GCS paths.
        transcript_clean = request.data.get("transcript_clean")
        if (
            not frozen
            and isinstance(transcript_clean, (list, str))
            and transcript_clean
        ):
            recording.transcript_clean = transcript_clean
            update_fields.append("transcript_clean")

        description_text = request.data.get("description")
        if not frozen and isinstance(description_text, str) and description_text:
            recording.description = description_text
            update_fields.append("description")

        for gcs_field in (
            "transcript_clean_gcs_path",
            "description_gcs_path",
            "raw_transcript_gcs_path",
        ):
            value = request.data.get(gcs_field)
            # The stored copies are part of what was frozen: repointing one
            # would let the GCS text drift from the signed record.
            if not frozen and isinstance(value, str) and value:
                setattr(recording, gcs_field, value)
                update_fields.append(gcs_field)

        recording.status = RecordingStatus.SUMMARIZED
        recording.save(update_fields=update_fields)

    return Response(
        {
            "recording_id": recording.pk,
            "status": recording.status,
        },
        status=http.HTTP_200_OK,
    )


# ── Internal service-to-service endpoint (J-01) ─────────────────────


@api_view(["POST"])
@permission_classes([AllowAny])
def process_callback(request, pk):
    """``POST /api/v1/onboarding/internal/sessions/<pk>/process/callback/``

    OIA calls back when PROCESS completes. X-Service-Token auth (same
    pattern as ``update_recording_summary``).

    On ``SUCCEEDED``: transitions session → REVIEW_PENDING, stores summary.
    On ``FAILED``: transitions session → GATHERED (§9.4).
    """
    token = request.META.get("HTTP_X_SERVICE_TOKEN", "")
    expected = getattr(settings, "OIA_SERVICE_TOKEN", "") or decouple_config(
        "OIA_SERVICE_TOKEN", default=""
    )
    if not expected or not hmac.compare_digest(token, expected):
        return Response(
            {"error": "Invalid or missing X-Service-Token"},
            status=http.HTTP_403_FORBIDDEN,
        )

    tenant, error = _service_tenant(request)
    if error is not None:
        return error

    cb_status = request.data.get("status", "").upper()
    if cb_status not in ("SUCCEEDED", "FAILED"):
        return Response(
            {"error": "status must be SUCCEEDED or FAILED"},
            status=http.HTTP_400_BAD_REQUEST,
        )

    with db_transaction.atomic():
        session = (
            OnboardingSession.objects.filter(pk=pk, tenant=tenant)
            .select_for_update(of=("self",))
            .first()
        )
        if session is None:
            return Response(
                {"error": "Session not found"},
                status=http.HTTP_404_NOT_FOUND,
            )

        if session.status != "PROCESSING":
            return Response(
                {
                    "error": (f"Session is {session.status}, expected PROCESSING"),
                },
                status=http.HTTP_409_CONFLICT,
            )

        job_id = str(request.data.get("job_id", "") or "")[:64]
        # A re-run clears process_job_id at dispatch and the dispatch task
        # stores the new job's id. Once it is set, a callback from any other
        # job is late or duplicated from an earlier run and must not be
        # taken as this run's result.
        if session.process_job_id and job_id and job_id != session.process_job_id:
            return Response(
                {"error": "Callback is for a job that is not the current run"},
                status=http.HTTP_409_CONFLICT,
            )
        if job_id:
            session.process_job_id = job_id

        removed_count = 0
        if cb_status == "SUCCEEDED":
            summary = request.data.get("summary", {})
            recording_tiers: list = []
            if isinstance(summary, dict):
                raw = json.dumps(summary)
                if len(raw) > 1_000_000:
                    return Response(
                        {"error": "summary exceeds 1 MB limit"},
                        status=http.HTTP_400_BAD_REQUEST,
                    )
                # The transcript tiers belong on their recordings, not copied
                # into the session summary.
                summary = dict(summary)
                tiers = summary.pop("recording_tiers", [])
                if isinstance(tiers, list):
                    recording_tiers = [t for t in tiers if isinstance(t, dict)]
                session.process_summary = summary

            prompt_versions = request.data.get("prompt_versions", {})
            if isinstance(prompt_versions, dict) and prompt_versions:
                session.prompt_versions = prompt_versions

            target = "REVIEW_PENDING"

            # Persist T2/T3 on the recording each was generated from. An
            # existing value is never replaced: these are legal records, and
            # re-processing must not reword what a meeting already produced.
            for tier in recording_tiers:
                rec_id = str(tier.get("recording_id", ""))
                if not rec_id.isdigit():
                    continue
                rec = (
                    MeetingRecording.objects.filter(session=session, pk=int(rec_id))
                    .select_for_update(of=("self",))
                    .first()
                )
                if rec is None:
                    continue
                rec_fields: list[str] = []
                # Already write-once (only when empty). The freeze makes the
                # same promise explicit for a recording with an issued record,
                # so it does not rest on the texts happening to be non-empty.
                rec_frozen = recording_is_frozen(rec)
                for name in ("transcript_clean", "description"):
                    value = tier.get(name)
                    if (
                        not rec_frozen
                        and isinstance(value, str)
                        and value
                        and not getattr(rec, name)
                    ):
                        setattr(rec, name, value)
                        rec_fields.append(name)
                for name in (
                    "transcript_clean_gcs_path",
                    "description_gcs_path",
                    "raw_transcript_gcs_path",
                ):
                    value = tier.get(name)
                    if not rec_frozen and isinstance(value, str) and value:
                        setattr(rec, name, value)
                        rec_fields.append(name)
                if rec_fields:
                    rec_fields.append("updated_at")
                    rec.save(update_fields=rec_fields)

            # Only now, with the whole run known to have succeeded, are an
            # earlier run's leftovers removed. OIA sends ``keep_fields`` only
            # when every wizard page was extracted; a partial run sends none
            # and removes nothing.
            keep = request.data.get("keep_fields")
            if isinstance(keep, list):
                removed_count = _remove_stale_provenance(session, keep)
        else:
            target = failed_run_target(session)

        try:
            transition(session, target, save=False)
        except InvalidTransition:
            return Response(
                {"error": f"Cannot transition to {target}"},
                status=http.HTTP_409_CONFLICT,
            )

        update_fields = [
            "status",
            "process_job_id",
            "process_summary",
            "prompt_versions",
            "updated_at",
        ]
        session.save(update_fields=update_fields)

    return Response(
        {
            "session_id": session.pk,
            "status": session.status,
            "removed": removed_count,
        },
        status=http.HTTP_200_OK,
    )


def _empty_value(field):
    if field.null:
        return None
    if field.has_default():
        return field.get_default()
    return ""


def _remove_stale_provenance(session, keep: list) -> int:
    """Delete this session's unreviewed values that the run did not produce.

    ``keep`` lists ``{"model_name", "field_name"}`` for every field the run
    wrote, skipped as protected or raised a conflict on. Rows are locked and
    re-checked as PENDING in the same transaction as the delete, so a value
    confirmed meanwhile is never removed. A removed value is also cleared from
    the Company record when it still holds exactly that value -- otherwise it
    would stay in the profile with no source and no review entry.
    """
    kept = {
        (str(k.get("model_name", "Company")), str(k.get("field_name", "")))
        for k in keep
        if isinstance(k, dict)
    }
    stale = [
        p
        # Generated rows are never "stale": ``keep`` lists what extraction
        # produced, and generation is not extraction. Removing them here
        # would erase every generated value at the end of the run that made
        # it (#709). They leave the queue by review, or when a later
        # extraction turns them into extracted rows.
        for p in FieldProvenance.objects.filter(
            session=session,
            status=ProvenanceStatus.PENDING,
            origin=ProvenanceOrigin.EXTRACTED,
        )
        .select_for_update()
        .only("pk", "model_name", "field_name", "extracted_value")
        if (p.model_name, p.field_name) not in kept
    ]
    if not stale:
        return 0

    company = (
        Company.objects.filter(pk=session.company_id).select_for_update().first()
        if session.company_id
        else None
    )
    if company is not None:
        mapped = all_mapped_fields()
        cleared: list[str] = []
        for p in stale:
            if p.model_name != "Company" or p.field_name not in mapped:
                continue
            if getattr(company, p.field_name, None) != p.extracted_value:
                continue
            setattr(
                company,
                p.field_name,
                _empty_value(Company._meta.get_field(p.field_name)),
            )
            cleared.append(p.field_name)
        if cleared:
            company.save(update_fields=cleared)

    removed, _ = FieldProvenance.objects.filter(
        pk__in=[p.pk for p in stale], status=ProvenanceStatus.PENDING
    ).delete()
    return removed


# ── Internal service-to-service endpoint (L-03: LIVE prompt versions) ──


@api_view(["PATCH"])
@permission_classes([AllowAny])
def patch_session_prompt_versions(request, pk):
    """``PATCH /api/v1/onboarding/internal/sessions/<pk>/prompt-versions/``

    OIA persists resolved prompt versions at LIVE session end.
    X-Service-Token auth. Fire-and-forget from OIA's WS teardown.
    """
    token = request.META.get("HTTP_X_SERVICE_TOKEN", "")
    expected = getattr(settings, "OIA_SERVICE_TOKEN", "") or decouple_config(
        "OIA_SERVICE_TOKEN", default=""
    )
    if not expected or not hmac.compare_digest(token, expected):
        return Response(
            {"error": "Invalid or missing X-Service-Token"},
            status=http.HTTP_403_FORBIDDEN,
        )

    tenant, error = _service_tenant(request)
    if error is not None:
        return error

    prompt_versions = request.data.get("prompt_versions", {})
    if not isinstance(prompt_versions, dict) or not prompt_versions:
        return Response(
            {"error": "prompt_versions must be a non-empty dict"},
            status=http.HTTP_400_BAD_REQUEST,
        )

    with db_transaction.atomic():
        session = (
            OnboardingSession.objects.filter(pk=pk, tenant=tenant)
            .select_for_update(of=("self",))
            .first()
        )
        if session is None:
            return Response(
                {"error": "Session not found"},
                status=http.HTTP_404_NOT_FOUND,
            )

        session.prompt_versions = prompt_versions
        session.save(update_fields=["prompt_versions", "updated_at"])

    return Response(
        {"session_id": session.pk, "stored": True},
        status=http.HTTP_200_OK,
    )


# ── Internal service-to-service endpoint (J-02) ─────────────────────


@api_view(["GET"])
@permission_classes([AllowAny])
def session_evidence(request, pk):
    """``GET /api/v1/onboarding/internal/sessions/<pk>/evidence/``

    OIA fetches the full evidence bundle for a session. X-Service-Token auth.
    Returns recordings (with transcripts), media OCR, and questions.
    """
    token = request.META.get("HTTP_X_SERVICE_TOKEN", "")
    expected = getattr(settings, "OIA_SERVICE_TOKEN", "") or decouple_config(
        "OIA_SERVICE_TOKEN", default=""
    )
    if not expected or not hmac.compare_digest(token, expected):
        return Response(
            {"error": "Invalid or missing X-Service-Token"},
            status=http.HTTP_403_FORBIDDEN,
        )

    tenant, error = _service_tenant(request)
    if error is not None:
        return error

    session = (
        OnboardingSession.objects.filter(
            Q(tenant=tenant) | Q(tenant__isnull=True), pk=pk
        )
        .select_related("questionnaire")
        .first()
    )
    if session is None:
        return Response(
            {"error": "Session not found"},
            status=http.HTTP_404_NOT_FOUND,
        )

    recordings_qs = MeetingRecording.objects.filter(session=session).select_related(
        "audio_asset"
    )

    recordings_data = []
    for rec in recordings_qs:
        recordings_data.append(
            {
                "id": str(rec.pk),
                "transcript": rec.transcript or [],
                "summary": rec.summary or {},
                "has_description": bool(rec.description),
                "started_at": (rec.started_at.isoformat() if rec.started_at else None),
                "stopped_at": (rec.stopped_at.isoformat() if rec.stopped_at else None),
            }
        )

    media_qs = list(BrandAsset.objects.filter(onboarding_session=session))
    media_data = []
    ocr_pending_count = 0
    for asset in media_qs:
        media_data.append(
            {
                "id": asset.pk,
                "media_id": str(asset.pk),
                "ocr_text": asset.ocr_text or "",
                "ocr_confidence": asset.ocr_confidence,
                "sensitivity_class": asset.sensitivity_class or "",
                "usage_tag": asset.usage_tag or "",
                "rag_excluded": asset.rag_excluded,
            }
        )
        if (
            asset.ocr_text is None
            and asset.ocr_confidence is None
            and getattr(asset, "file_type", None) != "document"
        ):
            ocr_pending_count += 1

    questions_data = []
    if session.questionnaire:
        for q in session.questionnaire.questions.all().order_by("order"):
            questions_data.append(
                {
                    "id": str(q.pk),
                    "text": q.text,
                    "target_field": q.target_field,
                    "workflow_target": q.workflow_target,
                    "status": q.status,
                    "origin": q.origin,
                    "evidence": q.evidence or [],
                    "sufficiency_score": q.sufficiency_score,
                    "answer_summary": q.answer_summary or "",
                }
            )

    return Response(
        {
            "recordings": recordings_data,
            "media": media_data,
            "questions": questions_data,
            "has_questionnaire": session.questionnaire is not None,
            "ocr_pending_count": ocr_pending_count,
            "company_id": session.company_id,
            # The agent allowlists this so PROCESS-mode egress redaction does
            # not strip a person-shaped business name out of its own brand
            # profile — "Sarah Johnson Consulting" became "<PERSON> Consulting"
            # without it (#655).
            # `.name`, not `str(company)`: Company.__str__ is
            # "Name (tenant-name)", and this value becomes an egress-redaction
            # allowlist entry matched by containment — so shipping the composite
            # would allowlist the tenant's own name and let any PERSON matching
            # it through OG-02 unredacted.
            "company_name": getattr(session.company, "name", "") or None,
        },
        status=http.HTTP_200_OK,
    )


@api_view(["PATCH"])
@permission_classes([AllowAny])
def patch_company_fields(request, pk):
    """``PATCH /api/v1/onboarding/internal/companies/<pk>/fields/``

    OIA writes extracted Company fields back. X-Service-Token auth.
    Only accepts fields in ``all_mapped_fields()``.
    """
    token = request.META.get("HTTP_X_SERVICE_TOKEN", "")
    expected = getattr(settings, "OIA_SERVICE_TOKEN", "") or decouple_config(
        "OIA_SERVICE_TOKEN", default=""
    )
    if not expected or not hmac.compare_digest(token, expected):
        return Response(
            {"error": "Invalid or missing X-Service-Token"},
            status=http.HTTP_403_FORBIDDEN,
        )

    tenant, error = _service_tenant(request)
    if error is not None:
        return error

    with db_transaction.atomic():
        return _patch_company_fields_locked(request, tenant, pk)


def _patch_company_fields_locked(request, tenant, pk):
    """Body of ``patch_company_fields``, holding the company row's lock.

    The lock serialises this write with a reviewer's edit (#719), which takes
    the same lock: whichever comes second sees the other's result, so a run
    that started before the edit cannot write over it.
    """
    company = (
        Company.objects.filter(Q(tenant=tenant) | Q(tenant__isnull=True), pk=pk)
        .select_for_update()
        .first()
    )
    if company is None:
        return Response(
            {"error": "Company not found"},
            status=http.HTTP_404_NOT_FOUND,
        )

    from onboarding.serializers import CompanyUpdateSerializer

    # Written-only contract details are never filled from a recording. The
    # agent is not given them as extraction targets; refusing them here as
    # well means a replay or a future caller cannot write a misheard email
    # address into the field signing links are sent to.
    mapped = all_mapped_fields() - contract_fields.written_only_fields()
    accepted_data = {k: v for k, v in request.data.items() if k in mapped}
    rejected = [k for k in request.data if k not in mapped and k != "id"]
    if rejected:
        logger.warning("patch_company_fields_rejected_fields: %s", rejected)

    # Each field is validated on its own. All-or-nothing let one off-list
    # value (a sales channel of "dine_in") reject every field of a run, while
    # OIA still recorded provenance for all of them -- so review showed
    # values the company record never received. Valid fields are saved; the
    # rest are named, and OIA records provenance only for what was written.
    # PG-06, enforced here as well as in OIA (#719). OIA checks protection
    # before a slow model call; a reviewer can edit in between, and the edit
    # now writes the profile. Under the lock this check sees that edit. The
    # field is left out of ``fields_written``, so OIA records no provenance
    # for it either.
    protected = sorted(_reviewed_fields(company, accepted_data))
    for name in protected:
        del accepted_data[name]
    if protected:
        logger.info("patch_company_fields_protected_fields: %s", protected)

    valid: dict = {}
    invalid: dict = {}
    for name, value in accepted_data.items():
        probe = CompanyUpdateSerializer(company, data={name: value}, partial=True)
        if probe.is_valid():
            valid[name] = value
        else:
            invalid[name] = probe.errors.get(name, probe.errors)
    if invalid:
        # Names only: the values are customer data.
        logger.warning("patch_company_fields_invalid_fields: %s", sorted(invalid))
    if accepted_data and not valid:
        return Response(invalid, status=http.HTTP_400_BAD_REQUEST)

    if valid:
        serializer = CompanyUpdateSerializer(company, data=valid, partial=True)
        serializer.is_valid(raise_exception=True)
        serializer.save()

    return Response(
        {
            "fields_written": list(valid.keys()),
            "invalid_fields": invalid,
            "protected_fields": protected,
        },
        status=http.HTTP_200_OK,
    )


def _canonical(value) -> str:
    """JSON with sorted keys: equal only when type and value both match
    (``1200`` and ``1200.0``, ``True`` and ``1`` stay different)."""
    return json.dumps(value, sort_keys=True)


def _current_value(row):
    """What the field holds now: the reviewer's value once there is one."""
    return row.final_value if row.final_value is not None else row.extracted_value


def _conflict_candidate(record) -> dict:
    """One competing value for an open CONFLICT, from a bulk record (#725)."""
    return {
        "value": record.get("extracted_value"),
        "confidence": record.get("confidence"),
        "classification": record.get("classification"),
        "source_span": record.get("source_span"),
        "added_at": timezone.now().isoformat(),
    }


def _add_conflict_candidate(row, candidate) -> bool:
    """Add a competing value to an open CONFLICT row (#725).

    A value equal to the row's current value or to a stored candidate is not
    added again. Past CONFLICT_CANDIDATE_LIMIT the oldest is dropped. Returns
    whether anything was added; the caller saves.
    """
    value = candidate["value"]
    stored = row.conflict_candidates or []
    if value == _current_value(row) or any(c.get("value") == value for c in stored):
        return False
    row.conflict_candidates = [*stored, candidate][-CONFLICT_CANDIDATE_LIMIT:]
    return True


@api_view(["POST"])
@permission_classes([AllowAny])
def create_provenance_bulk(request, pk):
    """``POST /api/v1/onboarding/internal/sessions/<pk>/provenance/bulk/``

    OIA bulk-creates FieldProvenance records. X-Service-Token auth.
    Enforces PG-06: EDITED/CONFIRMED rows are never overwritten, and an
    open CONFLICT is never reset to PENDING (#723).
    """
    token = request.META.get("HTTP_X_SERVICE_TOKEN", "")
    expected = getattr(settings, "OIA_SERVICE_TOKEN", "") or decouple_config(
        "OIA_SERVICE_TOKEN", default=""
    )
    if not expected or not hmac.compare_digest(token, expected):
        return Response(
            {"error": "Invalid or missing X-Service-Token"},
            status=http.HTTP_403_FORBIDDEN,
        )

    tenant, error = _service_tenant(request)
    if error is not None:
        return error

    session = OnboardingSession.objects.filter(
        Q(tenant=tenant) | Q(tenant__isnull=True), pk=pk
    ).first()
    if session is None:
        return Response(
            {"error": "Session not found"},
            status=http.HTTP_404_NOT_FOUND,
        )

    records = request.data.get("records", [])
    if not isinstance(records, list):
        return Response(
            {"error": "'records' must be a list"},
            status=http.HTTP_400_BAD_REQUEST,
        )

    created_count = 0
    updated_count = 0
    skipped = []
    conflicts = []
    candidates_added = []

    with db_transaction.atomic():
        for record in records:
            model_name = record.get("model_name", "Company")
            field_name = record.get("field_name", "")
            if not field_name:
                continue

            # Lock the row: confirm/edit lock it too, so a review can't land
            # between this read and the save below and be reverted to PENDING.
            existing = (
                FieldProvenance.objects.filter(
                    session=session,
                    model_name=model_name,
                    field_name=field_name,
                )
                .select_for_update()
                .first()
            )

            if existing and existing.status == ProvenanceStatus.CONFLICT:
                # #723: an open dispute waits for a reviewer. No record,
                # whatever its status, resets it to PENDING or changes the
                # values being compared. #725: a CONFLICT record still adds
                # its value to the candidates the reviewer chooses from.
                if record.get("status") == ProvenanceStatus.CONFLICT:
                    if _add_conflict_candidate(existing, _conflict_candidate(record)):
                        existing.save(
                            update_fields=["conflict_candidates", "updated_at"]
                        )
                        candidates_added.append(field_name)
                    continue
                skipped.append(
                    {
                        "field_name": field_name,
                        "reason": "conflict_open",
                        "status": existing.status,
                    }
                )
                continue

            if existing and existing.status in PROTECTED_STATUSES:
                incoming_status = record.get("status", "")
                if incoming_status == ProvenanceStatus.CONFLICT and (
                    record.get("candidate")
                    or record.get("extracted_value") == _current_value(existing)
                ):
                    # #725: a candidate for a dispute the reviewer has since
                    # closed, or a "challenger" equal to the reviewed value,
                    # is no dispute. Reopening would block the submit with
                    # nothing to choose between.
                    skipped.append(
                        {
                            "field_name": field_name,
                            "reason": (
                                "dispute_closed"
                                if record.get("candidate")
                                else "same_as_reviewed"
                            ),
                            "status": existing.status,
                        }
                    )
                    continue
                if incoming_status == ProvenanceStatus.CONFLICT:
                    # J-05: OIA explicitly signals a conflict — mark the
                    # existing record so K-02's review queue can find it.
                    # Values stay untouched (AC-3).
                    reviewed_status = existing.status
                    existing.status = ProvenanceStatus.CONFLICT
                    # #725: keep the challenger. A new dispute starts with
                    # only this value; candidates of a resolved one are gone.
                    existing.conflict_candidates = [_conflict_candidate(record)]
                    existing.save(
                        update_fields=["status", "conflict_candidates", "updated_at"]
                    )
                    conflicts.append(
                        {
                            "field_name": field_name,
                            "existing_status": reviewed_status,
                            "existing_value": existing.extracted_value,
                            "new_value": record.get("extracted_value"),
                            "marked": True,
                        }
                    )
                    updated_count += 1
                    continue
                skipped.append(
                    {
                        "field_name": field_name,
                        "reason": "protected",
                        "status": existing.status,
                    }
                )
                conflicts.append(
                    {
                        "field_name": field_name,
                        "existing_status": existing.status,
                        "existing_value": existing.extracted_value,
                        "new_value": record.get("extracted_value"),
                    }
                )
                continue

            source_span = record.get("source_span")
            source_recording_id = record.get("source_recording_id")
            source_media_id = record.get("source_media_id")

            source_recording = None
            if source_recording_id:
                source_recording = MeetingRecording.objects.filter(
                    pk=source_recording_id
                ).first()

            source_media = None
            if source_media_id:
                source_media = BrandAsset.objects.filter(pk=source_media_id).first()

            if existing:
                existing.extracted_value = record.get("extracted_value")
                existing.confidence = record.get("confidence")
                existing.classification = record.get("classification", "SECONDARY")
                existing.source_span = source_span
                existing.source_recording = source_recording
                existing.source_media = source_media
                # The meeting now backs this value: an AI-generated row it
                # replaces becomes an extracted one (#709).
                existing.origin = ProvenanceOrigin.EXTRACTED
                existing.status = ProvenanceStatus.PENDING
                existing.save(
                    update_fields=[
                        "extracted_value",
                        "confidence",
                        "classification",
                        "source_span",
                        "source_recording",
                        "source_media",
                        "origin",
                        "status",
                        "updated_at",
                    ]
                )
                updated_count += 1
            else:
                FieldProvenance.objects.create(
                    tenant=tenant,
                    session=session,
                    model_name=model_name,
                    field_name=field_name,
                    extracted_value=record.get("extracted_value"),
                    confidence=record.get("confidence"),
                    classification=record.get("classification", "SECONDARY"),
                    source_span=source_span,
                    source_recording=source_recording,
                    source_media=source_media,
                    origin=ProvenanceOrigin.EXTRACTED,
                    status=ProvenanceStatus.PENDING,
                )
                created_count += 1

    return Response(
        {
            "created": created_count,
            "updated": updated_count,
            "skipped": skipped,
            "conflicts": conflicts,
            "candidates_added": candidates_added,
        },
        status=http.HTTP_200_OK,
    )


@api_view(["GET"])
@permission_classes([AllowAny])
def get_session_provenance(request, pk):
    """``GET /api/v1/onboarding/internal/sessions/<pk>/provenance/``

    OIA fetches existing FieldProvenance for PG-06 checks before writing.
    X-Service-Token auth.
    """
    token = request.META.get("HTTP_X_SERVICE_TOKEN", "")
    expected = getattr(settings, "OIA_SERVICE_TOKEN", "") or decouple_config(
        "OIA_SERVICE_TOKEN", default=""
    )
    if not expected or not hmac.compare_digest(token, expected):
        return Response(
            {"error": "Invalid or missing X-Service-Token"},
            status=http.HTTP_403_FORBIDDEN,
        )

    tenant, error = _service_tenant(request)
    if error is not None:
        return error

    session = OnboardingSession.objects.filter(
        Q(tenant=tenant) | Q(tenant__isnull=True), pk=pk
    ).first()
    if session is None:
        return Response(
            {"error": "Session not found"},
            status=http.HTTP_404_NOT_FOUND,
        )

    provenance_qs = FieldProvenance.objects.filter(session=session)
    records = [
        {
            "field_name": p.field_name,
            "model_name": p.model_name,
            "status": p.status,
            "extracted_value": p.extracted_value,
        }
        for p in provenance_qs
    ]

    return Response(
        {"records": records},
        status=http.HTTP_200_OK,
    )


def _is_blank(value) -> bool:
    return value is None or (isinstance(value, str) and not value.strip())


def _generation_gaps(company, fields) -> list[str]:
    """Fields generation may fill: blank on the record, and not settled in
    review. A CONFIRMED or EDITED value is the reviewer's decision -- even
    an empty one -- and is never replaced. A CONFLICT row is a dispute over
    such a decision, waiting for a person; generating over it would erase
    both. A PENDING row with no value on the record does not block: nothing
    reached the profile, so there is nothing to contradict."""
    settled = set(
        FieldProvenance.objects.filter(
            session__company=company,
            model_name="Company",
            field_name__in=fields,
            status__in=(*PROTECTED_STATUSES, ProvenanceStatus.CONFLICT),
        ).values_list("field_name", flat=True)
    )
    return [
        name
        for name in fields
        if name not in settled and _is_blank(getattr(company, name, None))
    ]


def _request_body(request) -> dict:
    """The JSON body as a dict; anything else (a list, a scalar) as empty."""
    data = request.data
    return data if isinstance(data, dict) else {}


def _generation_session(request, company, tenant):
    """The session a generated value is reviewed in, or ``(None, response)``.

    OIA sends ``session_id``; it must belong to this company and tenant. An
    older OIA sends nothing, so fall back to the company's one active session
    -- and with none, generate nothing: a value with no review entry is the
    bug this exists to prevent (#709).
    """
    scope = Q(tenant=tenant) | Q(tenant__isnull=True)
    session_id = _request_body(request).get("session_id")
    if session_id not in (None, ""):
        try:
            session_pk = int(session_id)
        except (TypeError, ValueError):
            session_pk = None
        session = (
            OnboardingSession.objects.filter(
                scope, pk=session_pk, company=company
            ).first()
            if session_pk is not None
            else None
        )
        if session is None:
            return None, Response(
                {"error": "Session not found for this company"},
                status=http.HTTP_404_NOT_FOUND,
            )
        if session.status in TERMINAL_STATUSES:
            # Nobody reviews a closed session; rows filed there would sit
            # PENDING forever with their text already on the profile.
            return None, Response(
                {"error": "Session is closed"},
                status=http.HTTP_409_CONFLICT,
            )
        return session, None
    # unique_active_session_per_company: at most one matches.
    session = (
        OnboardingSession.objects.filter(scope, company=company)
        .exclude(status__in=TERMINAL_STATUSES)
        .first()
    )
    return session, None


def _generation_classification(request, fields) -> dict:
    """KEY or SECONDARY per field, as OIA (which owns the KEY list) says.

    A field OIA did not classify is KEY: an admin signing off text nobody
    said is the safe side of the mistake.
    """
    given = _request_body(request).get("classification")
    given = given if isinstance(given, dict) else {}
    return {
        name: (
            FieldClassification.SECONDARY
            if given.get(name) == FieldClassification.SECONDARY
            else FieldClassification.KEY
        )
        for name in fields
    }


def _fill_generated_gaps(company, fields, generate, session, classification=None):
    """Write generated text only into fields nothing else has filled (#709).

    After PROCESS extracts what the meeting said, J-06 generation used to
    overwrite those fields with its own text. The profile then held
    unreviewed generated text while review showed the meeting's value and
    source, and confirming in review confirmed nothing that was stored.

    ``generate(established)`` is given the values already in place, so the
    text it writes stays consistent with them. It is not called at all when
    nothing is missing.

    The model call takes seconds, and a re-run or a reviewer can fill a field
    meanwhile. So after it returns, the company row is locked and the gaps
    are worked out again; only fields still open are written.

    Every value written gets a PENDING ``GENERATED`` review row on
    ``session``, in the same transaction, so generated text never reaches
    the profile unreviewed. With no session nothing is generated at all.

    Returns ``(written, kept, result)``.
    """
    gaps = _generation_gaps(company, fields) if session is not None else []
    if not gaps:
        return [], list(fields), {}
    classification = classification or {}

    established = {
        name: getattr(company, name)
        for name in fields
        if name not in gaps and not _is_blank(getattr(company, name, None))
    }
    result = generate(established) or {}

    try:
        written = _write_generated(
            company, fields, gaps, result, session, classification
        )
    except IntegrityError:
        # Extraction inserted a row for one of these fields after we read
        # (unique_provenance_per_field). The whole write rolled back, value
        # and rows together; the meeting now speaks for that field, and the
        # next run fills any other gap.
        logger.info("generation lost race to extraction: company=%s", company.pk)
        written = []

    kept = [name for name in fields if name not in written]
    return written, kept, {name: result[name] for name in written}


def _write_generated(company, fields, gaps, result, session, classification):
    """Write the generated values and their review rows in one transaction."""
    with db_transaction.atomic():
        locked = Company.objects.filter(pk=company.pk).select_for_update().get()
        still_open = set(_generation_gaps(locked, fields))
        written = [n for n in gaps if n in still_open and not _is_blank(result.get(n))]
        for name in written:
            setattr(locked, name, result[name])
        if written:
            locked.save(update_fields=[*written, "updated_at"])
            # Sources and score are cleared explicitly: a PENDING extracted
            # row whose value never reached the profile may be replaced
            # here, and a generated row may not cite the meeting.
            write_provenance(
                session,
                [
                    {
                        "model_name": "Company",
                        "field_name": name,
                        "extracted_value": result[name],
                        "final_value": None,
                        "classification": classification.get(
                            name, FieldClassification.KEY
                        ),
                        "confidence": None,
                        "source_recording": None,
                        "source_span": None,
                        "source_media": None,
                        "origin": ProvenanceOrigin.GENERATED,
                        "status": ProvenanceStatus.PENDING,
                    }
                    for name in written
                ],
            )
    return written


@api_view(["POST"])
@permission_classes([AllowAny])
def internal_generate_brand_strategy(request, pk):
    """``POST /api/v1/onboarding/internal/companies/<pk>/generate-strategy/``

    OIA triggers brand strategy generation (J-06, SKL-OIA-12).
    X-Service-Token auth. Wraps the same ``ai_service.generate_brand_strategy``
    that the user-facing endpoint calls.
    """
    token = request.META.get("HTTP_X_SERVICE_TOKEN", "")
    expected = getattr(settings, "OIA_SERVICE_TOKEN", "") or decouple_config(
        "OIA_SERVICE_TOKEN", default=""
    )
    if not expected or not hmac.compare_digest(token, expected):
        return Response(
            {"error": "Invalid or missing X-Service-Token"},
            status=http.HTTP_403_FORBIDDEN,
        )

    tenant, error = _service_tenant(request)
    if error is not None:
        return error

    company = Company.objects.filter(
        Q(tenant=tenant) | Q(tenant__isnull=True), pk=pk
    ).first()
    if company is None:
        return Response(
            {"error": "Company not found"},
            status=http.HTTP_404_NOT_FOUND,
        )

    from ai_services.services import ai_service

    company_data = {
        "tenant": tenant,
        "name": company.name,
        "industry": company.industry,
        "target_audience": company.target_audience,
        "core_problem": company.core_problem,
        "brand_voice": company.brand_voice,
    }
    session, error = _generation_session(request, company, tenant)
    if error is not None:
        return error
    fields = (
        "vision_statement",
        "mission_statement",
        "values",
        "positioning_statement",
    )
    written, kept, result = _fill_generated_gaps(
        company,
        fields,
        lambda established: ai_service.generate_brand_strategy(
            {**company_data, "established": established}
        ),
        session,
        _generation_classification(request, fields),
    )

    return Response(
        {
            "success": True,
            "data": result,
            "fields_written": written,
            "fields_kept": kept,
        },
        status=http.HTTP_200_OK,
    )


@api_view(["POST"])
@permission_classes([AllowAny])
def internal_generate_brand_identity(request, pk):
    """``POST /api/v1/onboarding/internal/companies/<pk>/generate-identity/``

    OIA triggers brand identity generation (J-06, SKL-OIA-12).
    X-Service-Token auth. Wraps the same ``ai_service.generate_brand_identity``
    that the user-facing endpoint calls.
    """
    token = request.META.get("HTTP_X_SERVICE_TOKEN", "")
    expected = getattr(settings, "OIA_SERVICE_TOKEN", "") or decouple_config(
        "OIA_SERVICE_TOKEN", default=""
    )
    if not expected or not hmac.compare_digest(token, expected):
        return Response(
            {"error": "Invalid or missing X-Service-Token"},
            status=http.HTTP_403_FORBIDDEN,
        )

    tenant, error = _service_tenant(request)
    if error is not None:
        return error

    company = Company.objects.filter(
        Q(tenant=tenant) | Q(tenant__isnull=True), pk=pk
    ).first()
    if company is None:
        return Response(
            {"error": "Company not found"},
            status=http.HTTP_404_NOT_FOUND,
        )

    from ai_services.services import ai_service

    company_data = {
        "tenant": tenant,
        "name": company.name,
        "industry": company.industry,
        "brand_voice": company.brand_voice,
        "target_audience": company.target_audience,
    }
    session, error = _generation_session(request, company, tenant)
    if error is not None:
        return error
    fields = ("color_palette_desc", "font_recommendations", "messaging_guide")
    written, kept, result = _fill_generated_gaps(
        company,
        fields,
        lambda established: ai_service.generate_brand_identity(
            {**company_data, "established": established}
        ),
        session,
        _generation_classification(request, fields),
    )

    return Response(
        {
            "success": True,
            "data": result,
            "fields_written": written,
            "fields_kept": kept,
        },
        status=http.HTTP_200_OK,
    )


@api_view(["POST"])
@permission_classes([AllowAny])
@authentication_classes([])
def finalize_stuck_session(request, pk):
    """``POST /api/v1/onboarding/internal/sessions/<pk>/finalize-stuck/``

    M-04 watchdog: transition a stuck MEETING_LIVE session to GATHERED.
    X-Service-Token auth. Django owns the actual state transition because
    GCS spool finalization and batch STT live here, not in OIA.
    """
    token = request.META.get("HTTP_X_SERVICE_TOKEN", "")
    expected = getattr(settings, "OIA_SERVICE_TOKEN", "") or decouple_config(
        "OIA_SERVICE_TOKEN", default=""
    )
    if not expected or not hmac.compare_digest(token, expected):
        return Response(
            {"error": "Invalid or missing X-Service-Token"},
            status=http.HTTP_403_FORBIDDEN,
        )

    tenant_id = request.META.get("HTTP_X_TENANT_ID", "")
    qs = OnboardingSession.objects.all()
    if tenant_id:
        qs = qs.filter(company__tenant_id=tenant_id)

    with db_transaction.atomic():
        try:
            session = qs.select_for_update(of=("self",)).get(pk=pk)
        except OnboardingSession.DoesNotExist:
            return Response(
                {"error": "Session not found"},
                status=http.HTTP_404_NOT_FOUND,
            )

        if session.status != SessionStatus.MEETING_LIVE:
            return Response(
                {
                    "error": (
                        f"Session is {session.status}, not MEETING_LIVE. "
                        "Only MEETING_LIVE sessions can be finalized as stuck."
                    ),
                    "current_status": session.status,
                },
                status=http.HTTP_409_CONFLICT,
            )

        from apps.onboarding.services.session_state import transition

        transition(session, SessionStatus.GATHERED)

    reason = request.data.get("reason", "watchdog_stuck_session")
    logger.info(
        "Session %s finalized as stuck (reason=%s, was MEETING_LIVE)",
        pk,
        reason,
    )

    return Response(
        {
            "status": session.status,
            "session_id": session.pk,
        },
        status=http.HTTP_200_OK,
    )


# ── O-05: Attendance / roll call ────────────────────────────────────


@api_view(["POST", "GET"])
@permission_classes([IsAuthenticated])
def session_attendance(request, pk):
    """Create or list attendees for a session's voice roll call."""
    tenant = getattr(request, "tenant", None)
    qs = OnboardingSession.objects.filter(tenant_scope_q(tenant))
    try:
        session = qs.get(pk=pk)
    except OnboardingSession.DoesNotExist:
        return Response(
            {"detail": "Session not found."},
            status=http.HTTP_404_NOT_FOUND,
        )

    if request.method == "GET":
        attendees = MeetingAttendee.objects.filter(session=session).order_by(
            "stream_index"
        )
        serializer = AttendeeSerializer(attendees, many=True)
        return Response({"attendees": serializer.data})

    ser = AttendanceRequestSerializer(data=request.data)
    ser.is_valid(raise_exception=True)

    created = []
    for item in ser.validated_data["attendees"]:
        attendee, _ = MeetingAttendee.objects.update_or_create(
            session=session,
            stream_index=item["stream_index"],
            defaults={
                "tenant": tenant,
                "name": item["name"],
                "role": item["role"],
                "mic_label": item.get("mic_label", ""),
            },
        )
        created.append(attendee)

    out = AttendeeSerializer(created, many=True)
    return Response({"attendees": out.data}, status=http.HTTP_201_CREATED)


@api_view(["POST"])
@permission_classes([IsAuthenticated])
def session_transcribe_clip(request, pk):
    """Proxy an audio clip to OIA for one-shot transcription (O-05)."""
    import requests as http_requests
    from decouple import config

    tenant = getattr(request, "tenant", None)
    qs = OnboardingSession.objects.filter(tenant_scope_q(tenant))
    if not qs.filter(pk=pk).exists():
        return Response(
            {"detail": "Session not found."},
            status=http.HTTP_404_NOT_FOUND,
        )

    audio = request.body
    if not audio:
        return Response(
            {"detail": "Empty audio body."},
            status=http.HTTP_400_BAD_REQUEST,
        )

    oia_url = config(
        "OIA_SERVICE_URL",
        default="http://onboarding-intelligence-agent-svc:8120",
    )
    oia_token = config("OIA_SERVICE_TOKEN", default="")

    headers = {
        "X-Service-Token": oia_token,
        "Content-Type": "application/octet-stream",
        "X-Audio-Codec": request.headers.get("X-Audio-Codec", "WEBM_OPUS"),
        "X-Audio-Sample-Rate": request.headers.get("X-Audio-Sample-Rate", "48000"),
        "X-Audio-Language": request.headers.get("X-Audio-Language", "en-US"),
    }

    try:
        resp = http_requests.post(
            f"{oia_url.rstrip('/')}/v1/transcribe-clip",
            data=audio,
            headers=headers,
            timeout=(3, 30),
        )
    except http_requests.RequestException:
        return Response(
            {"detail": "Transcription service unavailable."},
            status=http.HTTP_503_SERVICE_UNAVAILABLE,
        )

    if resp.status_code >= 400:
        return Response(
            {"detail": "Transcription failed."},
            status=resp.status_code,
        )

    try:
        return Response(resp.json())
    except ValueError:
        return Response(
            {"detail": "Invalid response from transcription service."},
            status=http.HTTP_502_BAD_GATEWAY,
        )
