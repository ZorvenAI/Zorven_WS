"""The review screen's "View source" reads the cleaned transcript (T2).

The raw transcript (T1) repeats each utterance once per microphone and keeps
every filler. It is the legal record and stays stored, but it is not what the
reviewer is shown. These tests hold both halves: the cleaned turns come back
with the source turn marked, and no raw text comes back at all.
"""

from __future__ import annotations

import pytest
from django.contrib.auth.models import User
from hypothesis import given, settings
from hypothesis import strategies as st
from rest_framework.test import APIClient

from apps.onboarding.clean_transcript import find_source_turn, split_turns
from apps.onboarding.models import SessionStatus
from apps.onboarding.tests.factories import (
    make_company,
    make_consent,
    make_recording,
    make_session,
)
from tenants.models import Membership, Tenant

# Two mics heard the same sentence, so T1 holds it twice (the reported defect).
RAW = [
    {
        "text": "um so our budget is uh around fifty thousand dollars per quarter",
        "speaker": 0,
        "t_start": 10.0,
        "t_end": 16.0,
    },
    {
        "text": "so our budget is around fifty thousand dollars per quarter",
        "speaker": 1,
        "t_start": 10.0,
        "t_end": 16.0,
    },
    {
        "text": "and we mostly sell through wholesale distributors zzrawonly",
        "speaker": 0,
        "t_start": 20.0,
        "t_end": 25.0,
    },
]

CLEAN = (
    "Asha Kalyani (Mic 1): Welcome everyone, thanks for joining today.\n\n"
    "Ravi Menon (Mic 2): Our budget is around fifty thousand dollars per quarter.\n\n"
    "Ravi Menon (Mic 2): We mostly sell through wholesale distributors."
)


# ── split_turns ──────────────────────────────────────────────────────


def test_a_string_becomes_one_turn_per_statement():
    turns = split_turns(CLEAN)

    assert turns == [
        {
            "speaker": "Asha Kalyani (Mic 1)",
            "text": "Welcome everyone, thanks for joining today.",
        },
        {
            "speaker": "Ravi Menon (Mic 2)",
            "text": "Our budget is around fifty thousand dollars per quarter.",
        },
        {
            "speaker": "Ravi Menon (Mic 2)",
            "text": "We mostly sell through wholesale distributors.",
        },
    ]


def test_only_the_first_colon_ends_the_speaker():
    turns = split_turns("Ravi: The split is this: half online, half retail.")

    assert turns == [
        {"speaker": "Ravi", "text": "The split is this: half online, half retail."}
    ]


def test_a_line_with_no_speaker_keeps_all_its_text():
    assert split_turns("Nobody was named here") == [
        {"speaker": "", "text": "Nobody was named here"}
    ]


def test_a_long_prefix_is_text_not_a_speaker():
    line = ("word " * 30).strip() + ": tail"

    assert split_turns(line) == [{"speaker": "", "text": line}]


def test_segments_are_accepted_as_well_as_a_string():
    turns = split_turns(
        [
            {"text": "Our budget is fifty thousand.", "speaker_name": "Ravi Menon"},
            {"text": "   "},
            {"text": "No name on this one."},
        ]
    )

    assert turns == [
        {"speaker": "Ravi Menon", "text": "Our budget is fifty thousand."},
        {"speaker": "", "text": "No name on this one."},
    ]


@pytest.mark.parametrize("empty", ["", "  \n \n", [], None, 7, {}])
def test_no_cleaned_transcript_is_no_turns(empty):
    assert split_turns(empty) == []


# ── find_source_turn ─────────────────────────────────────────────────


def test_the_same_speech_on_two_mics_is_one_cleaned_turn():
    assert find_source_turn(split_turns(CLEAN), RAW, 10.0, 16.0) == 1


def test_a_later_span_finds_the_later_turn():
    assert find_source_turn(split_turns(CLEAN), RAW, 20.0, 25.0) == 2


def test_two_equally_good_turns_mark_neither():
    turns = split_turns(
        "A: Our budget is around fifty thousand dollars per quarter.\n"
        "B: Our budget is around fifty thousand dollars per quarter."
    )

    assert find_source_turn(turns, RAW, 10.0, 16.0) is None


def test_a_weak_match_marks_nothing():
    turns = split_turns("A: Completely unrelated sentence about office plants.")

    assert find_source_turn(turns, RAW, 10.0, 16.0) is None


def test_a_span_with_no_raw_speech_marks_nothing():
    assert find_source_turn(split_turns(CLEAN), RAW, 300.0, 305.0) is None
    assert find_source_turn(split_turns(CLEAN), [], 10.0, 16.0) is None
    assert find_source_turn([], RAW, 10.0, 16.0) is None


def test_a_span_cut_inside_a_segment_uses_the_segment_it_overlaps():
    assert find_source_turn(split_turns(CLEAN), RAW, 21.0, 23.0) == 2


def test_malformed_raw_segments_are_skipped():
    raw = [None, "text", {"text": 5, "t_start": 10, "t_end": 16}, {"text": "x"}, *RAW]

    assert find_source_turn(split_turns(CLEAN), raw, 10.0, 16.0) == 1


# ── properties ───────────────────────────────────────────────────────

WORD = st.text(alphabet="abcdefghijklmnopqrstuvwxyz", min_size=4, max_size=9)
SENTENCE = st.lists(WORD, min_size=1, max_size=12).map(" ".join)


@pytest.mark.property
@settings(max_examples=200, deadline=None)
@given(lines=st.lists(SENTENCE, max_size=12), speaker=st.booleans())
def test_splitting_keeps_every_word(lines, speaker):
    """No statement of the cleaned transcript is dropped or merged."""
    text = "\n\n".join(f"Ravi (Mic 2): {ln}" if speaker else ln for ln in lines)

    turns = split_turns(text)

    assert [t["text"] for t in turns] == lines
    assert {t["speaker"] for t in turns} <= {"Ravi (Mic 2)" if speaker else ""}


@pytest.mark.property
@settings(max_examples=200, deadline=None)
@given(
    turns=st.lists(SENTENCE, max_size=10),
    raw=st.lists(
        st.fixed_dictionaries(
            {
                "text": SENTENCE,
                "t_start": st.floats(0, 100, allow_nan=False),
                "t_end": st.floats(0, 100, allow_nan=False),
            }
        ),
        max_size=10,
    ),
    t_start=st.floats(0, 100, allow_nan=False),
    length=st.floats(0, 50, allow_nan=False),
)
def test_the_source_is_none_or_a_real_turn(turns, raw, t_start, length):
    cleaned = [{"speaker": "", "text": t} for t in turns]

    index = find_source_turn(cleaned, raw, t_start, t_start + length)

    assert index is None or 0 <= index < len(cleaned)


@pytest.mark.property
@settings(max_examples=200, deadline=None)
@given(
    spoken=st.lists(WORD, min_size=3, max_size=12, unique=True),
    others=st.lists(SENTENCE, max_size=8),
    position=st.integers(0, 8),
)
def test_a_turn_made_of_the_spans_own_words_is_the_one_chosen(spoken, others, position):
    """Whatever surrounds it, the turn that repeats the span wins."""
    said = set(spoken)
    # The other turns share less than half of the span's words.
    others = [o for o in others if len(said & set(o.split())) / len(said) < 0.5]
    position = min(position, len(others))
    turns = [{"speaker": "", "text": o} for o in others]
    turns.insert(position, {"speaker": "Ravi", "text": " ".join(spoken)})
    raw = [{"text": "um " + " ".join(spoken), "t_start": 5.0, "t_end": 9.0}]

    assert find_source_turn(turns, raw, 5.0, 9.0) == position


# ── the endpoint ─────────────────────────────────────────────────────


def client_for(user, tenant) -> APIClient:
    client = APIClient()
    client.defaults["SERVER_NAME"] = "localhost"
    client.force_authenticate(user=user)
    client.defaults["HTTP_X_TENANT_ID"] = str(tenant.id)
    return client


@pytest.fixture
def viewer(public_tenant):
    user = User.objects.create_user(
        username="t2_viewer", email="t2_viewer@test.com", password="TestPass123!"
    )
    Membership.objects.create(
        user=user, tenant=public_tenant, role=Membership.Role.VIEWER
    )
    return user


@pytest.fixture
def session(public_tenant):
    session = make_session(tenant=public_tenant, status=SessionStatus.MEETING_LIVE)
    make_consent(session=session)
    return session


def url(recording, query: str = "") -> str:
    return f"/api/v1/onboarding/recordings/{recording.pk}/clean-transcript/{query}"


@pytest.mark.django_db
def test_the_cleaned_turns_come_back_with_the_source_marked(
    session, public_tenant, viewer
):
    recording = make_recording(session=session, transcript=RAW, transcript_clean=CLEAN)

    response = client_for(viewer, public_tenant).get(
        url(recording, "?t_start=10.0&t_end=16.0")
    )

    assert response.status_code == 200
    assert response.data["recording_id"] == str(recording.pk)
    assert response.data["available"] is True
    assert response.data["source_index"] == 1
    assert [t["is_source"] for t in response.data["turns"]] == [False, True, False]
    assert response.data["turns"][1] == {
        "speaker": "Ravi Menon (Mic 2)",
        "text": "Our budget is around fifty thousand dollars per quarter.",
        "is_source": True,
    }


@pytest.mark.django_db
def test_no_raw_text_reaches_the_response(session, public_tenant, viewer):
    """T1 is read to find the turn and goes no further."""
    recording = make_recording(session=session, transcript=RAW, transcript_clean=CLEAN)

    response = client_for(viewer, public_tenant).get(
        url(recording, "?t_start=20.0&t_end=25.0")
    )

    body = response.content.decode()
    assert response.data["source_index"] == 2
    assert "zzrawonly" not in body
    assert " um " not in body
    assert "segments" not in response.data


@pytest.mark.django_db
def test_without_a_span_nothing_is_marked(session, public_tenant, viewer):
    recording = make_recording(session=session, transcript=RAW, transcript_clean=CLEAN)

    response = client_for(viewer, public_tenant).get(url(recording))

    assert response.status_code == 200
    assert response.data["source_index"] is None
    assert [t["is_source"] for t in response.data["turns"]] == [False, False, False]


@pytest.mark.django_db
def test_no_cleaned_transcript_does_not_fall_back_to_raw(
    session, public_tenant, viewer
):
    recording = make_recording(session=session, transcript=RAW)

    response = client_for(viewer, public_tenant).get(
        url(recording, "?t_start=10.0&t_end=16.0")
    )

    assert response.status_code == 200
    assert response.data == {
        "recording_id": str(recording.pk),
        "available": False,
        "turns": [],
        "source_index": None,
    }


@pytest.mark.django_db
@pytest.mark.parametrize(
    "query",
    [
        "?t_start=abc&t_end=16",
        "?t_start=10",
        "?t_end=16",
        "?t_start=16&t_end=10",
        "?t_start=-1&t_end=10",
        "?t_start=nan&t_end=10",
        "?t_start=0&t_end=inf",
    ],
)
def test_a_bad_span_is_refused(session, public_tenant, viewer, query):
    recording = make_recording(session=session, transcript=RAW, transcript_clean=CLEAN)

    response = client_for(viewer, public_tenant).get(url(recording, query))

    assert response.status_code == 400
    assert "t_start and t_end" in str(response.data)


@pytest.mark.django_db
def test_another_tenants_recording_is_404(public_tenant, viewer):
    other = Tenant.objects.create(name="Other T2", schema_name="other_t2_source")
    other_session = make_session(company=make_company(tenant=other, name="OtherCo T2"))
    recording = make_recording(
        session=other_session, transcript=RAW, transcript_clean=CLEAN
    )

    response = client_for(viewer, public_tenant).get(url(recording))

    assert response.status_code == 404


@pytest.mark.django_db
def test_signed_out_is_refused(session):
    recording = make_recording(session=session, transcript=RAW, transcript_clean=CLEAN)
    client = APIClient()
    client.defaults["SERVER_NAME"] = "localhost"

    assert client.get(url(recording)).status_code == 401


@pytest.mark.django_db
def test_a_user_with_no_workspace_is_refused():
    """The same gate as the raw transcript: a tenant role, not just a login.

    A signed-in user who belongs to no workspace is let through by the tenant
    middleware (they must be able to create one), with no tenant on the
    request. Without the role gate on this action they could read the cleaned
    transcript of any recording that has no tenant.
    """
    outsider = User.objects.create_user(
        username="t2_outsider", email="t2_outsider@test.com", password="TestPass123!"
    )
    recording = make_recording(
        session=make_session(), transcript=RAW, transcript_clean=CLEAN
    )
    client = APIClient()
    client.defaults["SERVER_NAME"] = "localhost"
    client.force_authenticate(user=outsider)

    response = client.get(url(recording))

    assert response.status_code == 403
    assert b"fifty thousand" not in response.content
