'use client';

/**
 * OnboardingUnified — single-screen OIA interface.
 *
 * Replaces the three-page flow (OnboardingHome → SessionDetail → Meeting/Review)
 * with a master-detail layout: session list on the left, tabbed detail on the right.
 *
 * The 5-step wizard forms (step-1 through step-5) are untouched and linked
 * from the header.
 */

import { useCallback, useEffect, useState } from 'react';
import Link from 'next/link';
import { useRouter, useSearchParams } from 'next/navigation';
import {
  CalendarDays,
  ClipboardCheck,
  FileSignature,
  FileText,
  LayoutDashboard,
  Radio,
} from 'lucide-react';

import { useHasMounted } from '@/hooks/useHasMounted';
import { useTenantRole } from '@/hooks/useTenantRole';
import SessionListSidebar from '@/components/onboarding/SessionListSidebar';
import SessionOverviewTab from '@/components/onboarding/SessionOverviewTab';
import MeetingTab from '@/components/onboarding/MeetingTab';
import KeyFindingsReview from '@/components/onboarding/KeyFindingsReview';
import CalendarTab from '@/components/onboarding/CalendarTab';
import DescriptionTab from '@/components/onboarding/DescriptionTab';
import DocumentsTab from '@/components/onboarding/DocumentsTab';
import {
  listSessions,
  wizardDeepLink,
  type OnboardingSessionSummary,
} from '@/lib/onboarding-sessions';

type DetailTab =
  | 'overview'
  | 'meeting'
  | 'review'
  | 'description'
  | 'documents'
  | 'calendar';

function isValidTab(value: string | null): value is DetailTab {
  return value === 'overview' || value === 'meeting' || value === 'review' || value === 'description' || value === 'documents' || value === 'calendar';
}

/**
 * The session a `?session=` param names, looked up in the sidebar's list (#716).
 *
 * - no param, or the list not loaded yet → nothing, and not missing (wait);
 * - found → that session;
 * - loaded but absent (deleted, other workspace) → nothing, and `missing`.
 */
export function resolveSelection(
  sessions: OnboardingSessionSummary[] | null,
  sessionParam: string | null,
): { session: OnboardingSessionSummary | null; missing: boolean } {
  if (!sessionParam || sessions === null) return { session: null, missing: false };
  const session = sessions.find((s) => s.id === sessionParam) ?? null;
  return { session, missing: session === null };
}

export default function OnboardingUnified() {
  const router = useRouter();
  const searchParams = useSearchParams();
  const { canEdit: canEditRole } = useTenantRole();
  const hasMounted = useHasMounted();
  const canEdit = hasMounted && canEditRole;

  // Derive state from URL — the URL is the source of truth (fixes #9, #5, #6).
  const sessionParam = searchParams?.get('session') ?? null;
  const tabParam = searchParams?.get('tab') ?? null;
  const activeTab: DetailTab = isValidTab(tabParam) ? tabParam : sessionParam ? 'overview' : 'calendar';
  const calendarSubTab = tabParam === 'calendar-chat' ? 'chat' as const : undefined;

  const [selectedSession, setSelectedSession] =
    useState<OnboardingSessionSummary | null>(null);
  // The sidebar's list; null until its first load (#716).
  const [sessions, setSessions] = useState<OnboardingSessionSummary[] | null>(null);
  const [sidebarCollapsed, setSidebarCollapsed] = useState(false);

  // Track whether a meeting recording is in progress to prevent unmount.
  const [meetingRecordingActive, setMeetingRecordingActive] = useState(false);
  const [meetingSessionId, setMeetingSessionId] = useState<string | null>(null);

  // Follow the URL when the session param changes (render-time adjustment
  // avoids the react-hooks/set-state-in-effect rule). A click has already
  // selected the session it pushes, so this only acts on back/forward and
  // links: it opens the named session from the list rather than clearing the
  // pane (#716).
  //
  // While a meeting records, the URL may not leave its session: a click is
  // refused in handleSelectSession, and back/forward (which bypass it) leave
  // the selection alone here and are undone by the effect below. Switching
  // would unmount the recorder and lose the audio.
  const recordingElsewhere =
    meetingRecordingActive && !!meetingSessionId && sessionParam !== meetingSessionId;
  const [prevSessionParam, setPrevSessionParam] = useState(sessionParam);
  if (sessionParam !== prevSessionParam) {
    setPrevSessionParam(sessionParam);
    if (recordingElsewhere) {
      // keep the recording session open
    } else if (!sessionParam) {
      setSelectedSession(null);
      setMeetingSessionId(null);
    } else if (selectedSession?.id !== sessionParam) {
      setSelectedSession(resolveSelection(sessions, sessionParam).session);
      setMeetingSessionId(null);
    }
  }

  // A page load with `?session=` opens it once the list arrives. A session
  // picked before then (a click) is kept.
  const handleSessionsLoaded = useCallback(
    (list: OnboardingSessionSummary[]) => {
      setSessions(list);
      const { session } = resolveSelection(list, sessionParam);
      if (session) setSelectedSession((prev) => prev ?? session);
    },
    [sessionParam],
  );

  const updateUrl = useCallback(
    (sessionId: string | null, tab: DetailTab | 'calendar-chat', { replace = false }: { replace?: boolean } = {}) => {
      const params = new URLSearchParams();
      if (sessionId) params.set('session', sessionId);
      params.set('tab', tab);
      const url = `/onboarding?${params.toString()}`;
      if (replace) {
        router.replace(url, { scroll: false });
      } else {
        router.push(url, { scroll: false });
      }
    },
    [router],
  );

  const handleSelectSession = useCallback(
    (session: OnboardingSessionSummary) => {
      if (meetingRecordingActive && meetingSessionId && meetingSessionId !== session.id) {
        return;
      }
      setSelectedSession(session);
      const tab = activeTab === 'calendar' ? 'overview' : activeTab;
      updateUrl(session.id, tab);
    },
    [activeTab, updateUrl, meetingRecordingActive, meetingSessionId],
  );

  const handleTabChange = useCallback(
    (tab: DetailTab) => {
      if (meetingRecordingActive && tab !== 'meeting') {
        return;
      }
      updateUrl(selectedSession?.id ?? sessionParam, tab);
    },
    [selectedSession, sessionParam, updateUrl, meetingRecordingActive],
  );

  useEffect(() => {
    if (recordingElsewhere && meetingSessionId) {
      updateUrl(meetingSessionId, 'meeting', { replace: true });
    }
  }, [recordingElsewhere, meetingSessionId, updateUrl]);

  // A link to a session that isn't in the list: the list may simply predate
  // the session, so fetch it once more. Still absent (deleted, another
  // workspace) → the calendar, replacing the URL so a refresh doesn't repeat
  // the miss (#716).
  const missingSession =
    !selectedSession &&
    !recordingElsewhere &&
    resolveSelection(sessions, sessionParam).missing;
  useEffect(() => {
    if (!missingSession || !sessionParam) return;
    let cancelled = false;
    (async () => {
      try {
        const fresh = await listSessions();
        if (cancelled) return;
        const { session } = resolveSelection(fresh, sessionParam);
        if (session) {
          setSessions(fresh);
          setSelectedSession(session);
          return;
        }
      } catch {
        /* treat as absent */
      }
      if (!cancelled) updateUrl(null, 'calendar', { replace: true });
    })();
    return () => {
      cancelled = true;
    };
  }, [missingSession, sessionParam, updateUrl]);

  // Fix #7: "prepare in chat" should open the chat subtab, not just calendar.
  const handleSwitchToChat = useCallback(() => {
    updateUrl(null, 'calendar-chat');
  }, [updateUrl]);

  const handleMeetingRecordingChange = useCallback((active: boolean) => {
    setMeetingRecordingActive(active);
    if (active && selectedSession) {
      setMeetingSessionId(selectedSession.id);
    }
  }, [selectedSession]);

  const showOverviewTab = !!selectedSession;
  const showMeetingTab =
    !!selectedSession &&
    (selectedSession.status === 'READY' ||
      selectedSession.status === 'MEETING_LIVE' ||
      selectedSession.status === 'GATHERED' ||
      activeTab === 'meeting');
  const showReviewTab =
    !!selectedSession &&
    (selectedSession.status === 'REVIEW_PENDING' ||
      selectedSession.status === 'CONFIRMED' ||
      selectedSession.status === 'COMPLETED' ||
      activeTab === 'review');
  const showDescriptionTab =
    !!selectedSession &&
    (selectedSession.status === 'GATHERED' ||
      selectedSession.status === 'PROCESSING' ||
      selectedSession.status === 'REVIEW_PENDING' ||
      selectedSession.status === 'CONFIRMED' ||
      selectedSession.status === 'COMPLETED' ||
      activeTab === 'description');
  // A record is made from a meeting's description and transcript, so the
  // Documents tab appears exactly when the Description tab does.
  const showDocumentsTab = showDescriptionTab || activeTab === 'documents';

  // Fix #2: Keep MeetingTab mounted (hidden) while recording to prevent
  // audio loss. The meeting session ID tracks which session owns the recorder.
  const keepMeetingMounted = meetingRecordingActive && meetingSessionId;

  return (
    <div className="flex h-[calc(100vh-4rem)] flex-col">
      {/* Header */}
      <header className="flex shrink-0 items-center justify-between border-b border-white/10 px-4 py-2">
        <div>
          <h1 className="text-lg font-semibold text-white">Onboarding</h1>
          <p className="text-xs text-brand-silver">
            Prepare, meet, review — all in one place.
          </p>
        </div>
        {/* Fix #8: Only show "Go to Forms" for editors, matching OnboardingHome guard. */}
        {canEdit && (
          <Link
            href={wizardDeepLink(selectedSession)}
            className="inline-flex items-center gap-1.5 rounded-lg border border-white/10 px-3 py-1.5 text-xs text-brand-silver transition-colors hover:bg-white/5 hover:text-white"
          >
            <FileText className="h-3.5 w-3.5" aria-hidden />
            Go to Forms
          </Link>
        )}
      </header>

      {/* Main content: sidebar + detail */}
      <div className="flex min-h-0 flex-1">
        <SessionListSidebar
          selectedSessionId={selectedSession?.id ?? sessionParam}
          onSelectSession={handleSelectSession}
          onSwitchToChat={handleSwitchToChat}
          collapsed={sidebarCollapsed}
          onToggleCollapse={() => setSidebarCollapsed((c) => !c)}
          onSessionsLoaded={handleSessionsLoaded}
        />

        {/* Detail panel */}
        <div className="flex min-h-0 min-w-0 flex-1 flex-col">
          {/* Tab bar */}
          {selectedSession && (
            <div className="flex shrink-0 items-center gap-1 border-b border-white/10 px-4 py-1.5">
              <TabButton
                icon={<LayoutDashboard className="h-3.5 w-3.5" />}
                label="Overview"
                active={activeTab === 'overview'}
                visible={showOverviewTab}
                onClick={() => handleTabChange('overview')}
              />
              <TabButton
                icon={<Radio className="h-3.5 w-3.5" />}
                label="Meeting"
                active={activeTab === 'meeting'}
                visible={showMeetingTab}
                onClick={() => handleTabChange('meeting')}
              />
              <TabButton
                icon={<ClipboardCheck className="h-3.5 w-3.5" />}
                label="Review"
                active={activeTab === 'review'}
                visible={showReviewTab}
                onClick={() => handleTabChange('review')}
              />
              <TabButton
                icon={<FileText className="h-3.5 w-3.5" />}
                label="Description"
                active={activeTab === 'description'}
                visible={showDescriptionTab}
                onClick={() => handleTabChange('description')}
              />
              <TabButton
                icon={<FileSignature className="h-3.5 w-3.5" />}
                label="Documents"
                active={activeTab === 'documents'}
                visible={showDocumentsTab}
                onClick={() => handleTabChange('documents')}
              />
              <div className="mx-2 h-4 w-px bg-white/10" />
              <TabButton
                icon={<CalendarDays className="h-3.5 w-3.5" />}
                label="Calendar"
                active={activeTab === 'calendar'}
                visible
                onClick={() => handleTabChange('calendar')}
              />
            </div>
          )}

          {/* Tab content */}
          <div className="min-h-0 flex-1 overflow-y-auto">
            {/* Fix #1: Key by session ID so React remounts on session switch, resetting child state. */}
            {activeTab === 'overview' && selectedSession && (
              <SessionOverviewTab
                key={selectedSession.id}
                sessionId={selectedSession.id}
                onOpenMeeting={() => handleTabChange('meeting')}
                onOpenReview={() => handleTabChange('review')}
              />
            )}
            {/* Fix #2: Keep MeetingTab mounted (hidden) during recording. */}
            {keepMeetingMounted && meetingSessionId && activeTab !== 'meeting' && (
              <div className="hidden">
                <MeetingTab
                  key={meetingSessionId}
                  sessionId={meetingSessionId}
                  onBack={() => handleTabChange('overview')}
                  onRecordingChange={handleMeetingRecordingChange}
                />
              </div>
            )}
            {activeTab === 'meeting' && selectedSession && (
              <MeetingTab
                key={selectedSession.id}
                sessionId={selectedSession.id}
                onBack={() => handleTabChange('overview')}
                onRecordingChange={handleMeetingRecordingChange}
              />
            )}
            {activeTab === 'review' && selectedSession && (
              <KeyFindingsReview key={selectedSession.id} sessionId={selectedSession.id} />
            )}
            {activeTab === 'description' && selectedSession && (
              <DescriptionTab key={selectedSession.id} sessionId={selectedSession.id} />
            )}
            {activeTab === 'documents' && selectedSession && (
              <DocumentsTab key={selectedSession.id} sessionId={selectedSession.id} />
            )}
            {/* Fix #4: Pass initialSubTab so chat vs calendar can be distinguished. */}
            {activeTab === 'calendar' && <CalendarTab initialSubTab={calendarSubTab} />}
            {!selectedSession && activeTab !== 'calendar' && (
              <div className="flex h-full flex-col items-center justify-center gap-3 text-brand-silver">
                <LayoutDashboard className="h-10 w-10 opacity-30" />
                <p className="text-sm">Select a session to get started</p>
                {canEdit && (
                  <button
                    type="button"
                    onClick={handleSwitchToChat}
                    className="text-sm text-brand-electric hover:underline"
                  >
                    or prepare a new one in chat
                  </button>
                )}
              </div>
            )}
          </div>
        </div>
      </div>
    </div>
  );
}

function TabButton({
  icon,
  label,
  active,
  visible,
  onClick,
}: {
  icon: React.ReactNode;
  label: string;
  active: boolean;
  visible: boolean;
  onClick: () => void;
}) {
  if (!visible) return null;
  return (
    <button
      type="button"
      role="tab"
      aria-selected={active}
      onClick={onClick}
      className={`inline-flex items-center gap-1.5 rounded px-2.5 py-1.5 text-xs font-medium transition-colors ${
        active
          ? 'bg-white/10 text-white'
          : 'text-brand-silver hover:bg-white/5 hover:text-white'
      }`}
    >
      {icon}
      {label}
    </button>
  );
}
