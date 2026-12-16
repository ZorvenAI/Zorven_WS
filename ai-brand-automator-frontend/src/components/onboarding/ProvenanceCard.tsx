'use client';

import { useId, useLayoutEffect, useRef, useState } from 'react';
import { Check, FileText, Image, Loader2, Sparkles, X } from 'lucide-react';

import ProvenanceValue from '@/components/onboarding/ProvenanceValue';
import SourcePanel from '@/components/onboarding/SourcePanel';
import {
  BudgetEditor,
  SalesChannelsEditor,
} from '@/components/onboarding/StructuredFieldEditors';
import {
  STRUCTURED_FIELDS,
  emptyBudget,
  parseBudget,
  parseSalesChannels,
  serializeBudget,
  serializeSalesChannels,
  type BudgetRange,
  type SalesChannel,
} from '@/lib/structured-fields';
import { formatTime } from '@/lib/onboarding-sessions';
import type {
  ConflictCandidate,
  EditOptions,
  FieldProvenanceRow,
  FieldClassification,
  ProvenanceStatus,
} from '@/lib/onboarding-sessions';

const CLASSIFICATION_STYLE: Record<FieldClassification, string> = {
  KEY: 'bg-blue-500/20 text-blue-400',
  SECONDARY: 'bg-zinc-700/50 text-brand-silver',
};

const STATUS_STYLE: Record<ProvenanceStatus, string> = {
  PENDING: 'bg-yellow-500/20 text-yellow-400',
  CONFIRMED: 'bg-emerald-500/20 text-emerald-400',
  EDITED: 'bg-purple-500/20 text-purple-400',
  CONFLICT: 'bg-red-500/20 text-red-400',
};

function humanFieldName(raw: string): string {
  return raw.replace(/_/g, ' ').replace(/\b\w/g, (c) => c.toUpperCase());
}

type EditorKind = 'budget' | 'channels' | 'json' | 'text';

/** Which editor a field gets (#712). */
export function editorKind(field: string): EditorKind {
  if (field === 'marketing_budget_range') return 'budget';
  if (field === 'sales_channels') return 'channels';
  if (STRUCTURED_FIELDS.has(field)) return 'json';
  return 'text';
}

/** An empty value of the field's shape, as editable JSON. */
function emptyJsonFor(field: string): string {
  return field === 'digital_presence' ? '{}' : '[]';
}

/** The text box's starting content. */
function editText(value: unknown): string {
  if (value === null || value === undefined) return '';
  if (typeof value === 'string') return value;
  if (typeof value === 'number' || typeof value === 'boolean') {
    return String(value);
  }
  return JSON.stringify(value, null, 2);
}

/** A refused edit's reason, from `editProvenance`'s `API 400: {...}` error. */
export function editErrorMessage(err: unknown): string {
  const raw = err instanceof Error ? err.message : String(err);
  const status = Number(/^(?:Error:\s*)?API (\d{3}):/.exec(raw)?.[1] ?? 0);
  // Only a 4xx is about the value. A 5xx, a gateway error or no response at
  // all is not, and saying "check your value" would send the reviewer off
  // changing correct input.
  if (status >= 500) {
    // The server answered but failed. Retrying the same value may fail the
    // same way, so don't call it a connection problem.
    return 'The server hit an error saving this value. Your changes are still here; try again, and if it keeps failing, report it.';
  }
  if (status < 400) {
    return 'Could not reach the server. Your changes are still here; try Save again.';
  }
  const body = raw.replace(/^Error:\s*/, '').replace(/^API \d+:\s*/, '');
  try {
    const parsed = JSON.parse(body) as unknown;
    const messages = collectMessages(
      parsed && typeof parsed === 'object' && 'final_value' in parsed
        ? (parsed as { final_value: unknown }).final_value
        : parsed,
    );
    if (messages.length > 0) return messages.join(' ');
  } catch {
    /* not JSON: fall through */
  }
  return 'Could not save this value. Please check it and try again.';
}

function collectMessages(value: unknown): string[] {
  if (typeof value === 'string') return [value];
  if (Array.isArray(value)) return value.flatMap(collectMessages);
  if (value && typeof value === 'object') {
    return Object.values(value).flatMap(collectMessages);
  }
  return [];
}

interface ProvenanceCardProps {
  row: FieldProvenanceRow;
  onConfirm?: (row: FieldProvenanceRow) => Promise<void>;
  onEdit?: (
    row: FieldProvenanceRow,
    finalValue: unknown,
    options?: EditOptions,
  ) => Promise<void>;
}

export default function ProvenanceCard({
  row,
  onConfirm,
  onEdit,
}: ProvenanceCardProps) {
  const [editing, setEditing] = useState(false);
  const [editValue, setEditValue] = useState('');
  const [budget, setBudget] = useState<BudgetRange>(emptyBudget);
  const [channels, setChannels] = useState<SalesChannel[]>([]);
  const [editError, setEditError] = useState<string | null>(null);
  const [saving, setSaving] = useState(false);
  const [pickingIndex, setPickingIndex] = useState<number | null>(null);
  const [pickError, setPickError] = useState<string | null>(null);
  // The source opens under the value, inside the card, so the reviewer can
  // read it and confirm or edit without leaving the card.
  const [sourceOpen, setSourceOpen] = useState(false);
  const sourcePanelId = useId();
  const editBoxRef = useRef<HTMLTextAreaElement | null>(null);

  // The edit box is as tall as its text, so the whole value is in view from
  // the moment Edit is pressed and stays so while typing. A fixed three rows
  // hid most of a long value behind a small scrollbar.
  useLayoutEffect(() => {
    const box = editBoxRef.current;
    if (!editing || !box) return;

    const fit = () => {
      // Measuring means collapsing the box for a moment. Hold its wrapper at
      // its present height meanwhile: otherwise the page gets shorter, the
      // browser pulls the scroll position up to fit, and never puts it back.
      const wrapper = box.parentElement;
      const held = wrapper ? wrapper.style.minHeight : '';
      if (wrapper) wrapper.style.minHeight = `${wrapper.offsetHeight}px`;
      box.style.height = 'auto';
      // scrollHeight leaves out the borders; without them the last line clips.
      const borders = box.offsetHeight - box.clientHeight;
      box.style.height = `${box.scrollHeight + borders}px`;
      if (wrapper) wrapper.style.minHeight = held;
    };
    fit();

    // A narrower box wraps the same text onto more lines (window resized,
    // zoom, a scrollbar appearing), so fit again whenever the width changes.
    if (typeof ResizeObserver === 'undefined') return;
    let width = box.offsetWidth;
    const observer = new ResizeObserver(() => {
      if (box.offsetWidth === width) return;
      width = box.offsetWidth;
      fit();
    });
    observer.observe(box);
    return () => observer.disconnect();
  }, [editing, editValue]);

  // What the field holds now: the reviewer's value once there is one.
  const currentValue = row.final_value ?? row.extracted_value;
  // #725: what the dispute is about. Only shown while it's open.
  const candidates: ConflictCandidate[] =
    row.status === 'CONFLICT' ? (row.conflict_candidates ?? []) : [];
  const kind = editorKind(row.field_name);
  // One request per card at a time: a pick racing a Save or a Confirm would
  // leave the result to whichever /edit/ arrived last (#725 review).
  const busy = saving || pickingIndex !== null;

  const hasSource = row.source_span !== null || row.source_media !== null;
  const confidencePct =
    row.confidence != null ? Math.round(Number(row.confidence) * 100) : null;

  const handleConfirm = async () => {
    if (!onConfirm) return;
    setSaving(true);
    try {
      await onConfirm(row);
    } finally {
      setSaving(false);
    }
  };

  const startEdit = () => {
    setEditError(null);
    if (kind === 'budget') setBudget(parseBudget(currentValue));
    else if (kind === 'channels') setChannels(parseSalesChannels(currentValue));
    else if (kind === 'json' && typeof currentValue === 'string') {
      // Stored as plain text, the shape #712 refuses: start from an empty
      // value of the right shape. The text stays visible above the box.
      setEditValue(currentValue.trim() === '' ? '' : emptyJsonFor(row.field_name));
      setEditError(
        currentValue.trim() === ''
          ? null
          : 'This value was saved as plain text. Re-enter it in the box as JSON.',
      );
    } else setEditValue(editText(currentValue));
    setEditing(true);
  };

  const cancelEdit = () => {
    setEditing(false);
    setEditValue('');
    setEditError(null);
  };

  /** The value to send, or an error to show without sending (#712). */
  const valueToSave = (): { value: unknown } | { error: string } => {
    switch (kind) {
      case 'budget': {
        const value = serializeBudget(budget);
        return value ? { value } : { error: 'Enter a minimum amount.' };
      }
      case 'channels':
        // The wizard stores "none" as null, but an edit needs a list: [].
        return { value: serializeSalesChannels(channels) ?? [] };
      case 'json':
        try {
          return { value: JSON.parse(editValue) as unknown };
        } catch {
          return { error: 'Not valid JSON. Check brackets, quotes and commas.' };
        }
      default:
        return { value: editValue };
    }
  };

  const saveEdit = async () => {
    if (!onEdit) return;
    const next = valueToSave();
    if ('error' in next) {
      setEditError(next.error);
      return;
    }
    setEditError(null);
    setSaving(true);
    try {
      await onEdit(row, next.value);
      setEditing(false);
      setEditValue('');
    } catch (err) {
      // Refused (e.g. 400 from the shape check): keep the editor open with
      // the reason beside the inputs, so nothing typed is lost.
      setEditError(editErrorMessage(err));
    } finally {
      setSaving(false);
    }
  };

  // Picking a competing value is an edit to that value, so the shape checks,
  // the KEY-field Admin rule and the profile write all apply (#725).
  const pickCandidate = async (index: number) => {
    if (!onEdit) return;
    setPickError(null);
    setPickingIndex(index);
    try {
      // #728: a pick, not a correction. The server checks it is still offered.
      await onEdit(row, candidates[index].value, { fromCandidate: true });
    } catch (err) {
      setPickError(editErrorMessage(err));
    } finally {
      setPickingIndex(null);
    }
  };

  const canConfirm =
    onConfirm && (row.status === 'PENDING' || row.status === 'CONFLICT');
  // Every status can be edited, an EDITED one included: a reviewer who
  // mistypes a correction has to be able to correct it again. Only the role
  // decides (no `onEdit` means this reviewer may not edit this field).
  const canEdit = Boolean(onEdit);

  return (
    <div className="rounded-lg border border-white/10 bg-white/5 p-4">
      <div className="mb-2 flex flex-wrap items-center gap-2">
        <h4 className="text-sm font-medium text-white">
          {humanFieldName(row.field_name)}
        </h4>
        <span
          className={`rounded px-1.5 py-0.5 text-xs font-medium ${CLASSIFICATION_STYLE[row.classification]}`}
        >
          {row.classification}
        </span>
        <span
          className={`rounded px-1.5 py-0.5 text-xs font-medium ${STATUS_STYLE[row.status]}`}
        >
          {row.status}
        </span>
        {row.origin === 'GENERATED' && (
          <span
            className="inline-flex items-center gap-1 rounded bg-fuchsia-500/20 px-1.5 py-0.5 text-xs font-medium text-fuchsia-300"
            title="Written by the AI, not said in the meeting. Check it before confirming."
          >
            <Sparkles className="h-3 w-3" aria-hidden />
            AI-generated
          </span>
        )}
      </div>

      {candidates.length > 0 && (
        <p className="mb-1 text-xs font-medium text-brand-silver">Current value</p>
      )}
      <ProvenanceValue field={row.field_name} value={currentValue} />

      {candidates.length > 0 && (
        <div className="mb-3 space-y-2" data-testid="conflict-candidates">
          {candidates.map((c, i) => {
            const pct =
              c.confidence != null ? Math.round(Number(c.confidence) * 100) : null;
            const at =
              c.source_span?.t_start != null ? formatTime(c.source_span.t_start) : null;
            return (
              <div
                key={`${c.added_at}-${i}`}
                className="rounded border border-red-500/30 bg-red-500/5 p-3"
              >
                <p className="mb-1 text-xs font-medium text-red-300">
                  Competing value
                  {pct != null && <span className="text-brand-silver"> · {pct}%</span>}
                  {at && <span className="text-brand-silver"> · at {at}</span>}
                </p>
                <ProvenanceValue field={row.field_name} value={c.value} />
                {onEdit && (
                  <button
                    type="button"
                    onClick={() => pickCandidate(i)}
                    disabled={busy}
                    className="inline-flex items-center gap-1 rounded bg-purple-500/20 px-3 py-1 text-xs text-purple-400 hover:bg-purple-500/30 disabled:opacity-50"
                    aria-label={`Use competing value ${i + 1} for ${humanFieldName(row.field_name)}`}
                  >
                    {pickingIndex === i ? (
                      <Loader2 className="h-3 w-3 animate-spin" aria-hidden />
                    ) : (
                      <Check className="h-3 w-3" aria-hidden />
                    )}
                    Use this value
                  </button>
                )}
              </div>
            );
          })}
          {pickError && (
            <p role="alert" className="text-xs text-red-400">
              {pickError}
            </p>
          )}
        </div>
      )}

      {editing && (
        <div className="mb-3 space-y-2">
          {kind === 'budget' ? (
            <BudgetEditor
              value={budget}
              onChange={setBudget}
              label={`Edit value for ${humanFieldName(row.field_name)}`}
            />
          ) : kind === 'channels' ? (
            <SalesChannelsEditor
              value={channels}
              onChange={setChannels}
              label={`Edit value for ${humanFieldName(row.field_name)}`}
            />
          ) : (
            <textarea
              ref={editBoxRef}
              value={editValue}
              onChange={(e) => setEditValue(e.target.value)}
              className={`w-full rounded border border-white/20 bg-white/5 px-3 py-2 text-sm text-white placeholder-brand-silver focus:border-brand-electric focus:outline-none overflow-y-auto resize-none ${kind === 'json' ? 'font-mono' : ''}`}
              rows={kind === 'json' ? 6 : 3}
              aria-label={`Edit value for ${humanFieldName(row.field_name)}`}
            />
          )}
          {editError && (
            <p role="alert" className="text-xs text-red-400">
              {editError}
            </p>
          )}
          <div className="flex gap-2">
            <button
              type="button"
              onClick={saveEdit}
              disabled={busy}
              className="inline-flex items-center gap-1 rounded bg-purple-500/20 px-3 py-1 text-xs text-purple-400 hover:bg-purple-500/30 disabled:opacity-50"
            >
              {saving ? (
                <Loader2 className="h-3 w-3 animate-spin" aria-hidden />
              ) : (
                <Check className="h-3 w-3" aria-hidden />
              )}
              Save
            </button>
            <button
              type="button"
              onClick={cancelEdit}
              disabled={busy}
              className="inline-flex items-center gap-1 rounded px-3 py-1 text-xs text-brand-silver hover:bg-white/10 disabled:opacity-50"
            >
              <X className="h-3 w-3" aria-hidden />
              Cancel
            </button>
          </div>
        </div>
      )}

      <div className="flex flex-wrap items-center gap-3">
        {confidencePct != null && (
          <div className="flex items-center gap-1.5 text-xs text-brand-silver">
            <div className="h-1.5 w-16 overflow-hidden rounded-full bg-white/10">
              <div
                className="h-full rounded-full bg-brand-electric"
                style={{ width: `${confidencePct}%` }}
              />
            </div>
            <span>{confidencePct}%</span>
          </div>
        )}

        {hasSource && (
          <button
            type="button"
            onClick={() => setSourceOpen((open) => !open)}
            className="inline-flex items-center gap-1 rounded px-2 py-1 text-xs text-brand-electric hover:bg-white/10"
            aria-label={`${sourceOpen ? 'Hide' : 'View'} source for ${humanFieldName(row.field_name)}`}
            aria-expanded={sourceOpen}
            aria-controls={sourcePanelId}
          >
            {row.source_span ? (
              <FileText className="h-3.5 w-3.5" aria-hidden />
            ) : (
              <Image className="h-3.5 w-3.5" aria-hidden />
            )}
            {sourceOpen ? 'Hide source' : 'View source'}
          </button>
        )}

        {canConfirm && !editing && (
          <button
            type="button"
            onClick={handleConfirm}
            disabled={busy}
            className="inline-flex items-center gap-1 rounded px-2 py-1 text-xs text-emerald-400 hover:bg-emerald-500/10 disabled:opacity-50"
          >
            {saving && (
              <Loader2 className="h-3 w-3 animate-spin" aria-hidden />
            )}
            Confirm
          </button>
        )}

        {canEdit && !editing && (
          <button
            type="button"
            onClick={startEdit}
            disabled={busy}
            className="rounded px-2 py-1 text-xs text-purple-400 hover:bg-purple-500/10 disabled:opacity-50"
          >
            Edit
          </button>
        )}
      </div>

      {hasSource && sourceOpen && (
        <SourcePanel
          row={row}
          id={sourcePanelId}
          label={`Source for ${humanFieldName(row.field_name)}`}
        />
      )}
    </div>
  );
}
