import { useEffect, useRef, useState } from "react";
import type { InputHTMLAttributes } from "react";

type CommitInputProps = Omit<InputHTMLAttributes<HTMLInputElement>, "value" | "defaultValue" | "onChange"> & {
  /** Stored value, as a string ("" for none). */
  value: string;
  /** Called with the draft on blur / Enter, only when it differs from `value`. */
  onCommit: (value: string) => void;
  /**
   * Identity of the edited entity (node/link id…). When it changes the draft
   * is reset; a pending draft is first committed to the PREVIOUS entity.
   */
  entityKey?: string;
};

/**
 * Text/number input that edits a local draft and commits it once — on blur
 * or Enter — instead of saving on every keystroke (one PUT and one undo step
 * per edit, no 422 on half-typed values). Escape reverts the draft. The draft
 * follows the stored value when it changes (save, rollback, refresh).
 */
export function CommitInput({ value, onCommit, entityKey, onBlur, onKeyDown, ...rest }: CommitInputProps) {
  const [draft, setDraft] = useState(value);
  // Resync when the stored value or the edited entity changes (adjusted
  // during render rather than in an effect).
  const [synced, setSynced] = useState({ value, entityKey });
  if (synced.value !== value || synced.entityKey !== entityKey) {
    setSynced({ value, entityKey });
    setDraft(value);
  }

  // Latest draft/value/onCommit, for the commit-on-unmount/switch below.
  const latest = useRef({ draft, value, onCommit });
  useEffect(() => {
    latest.current = { draft, value, onCommit };
  });

  // The input can disappear without a blur (selection cleared, another entity
  // selected): commit a pending draft to the entity it was typed for. The
  // cleanup runs before `latest` is refreshed, so it still holds that entity's
  // onCommit.
  useEffect(
    () => () => {
      const l = latest.current;
      if (l.draft !== l.value) {
        l.value = l.draft;
        l.onCommit(l.draft);
      }
    },
    [entityKey],
  );

  const commit = () => {
    if (draft === value) return;
    // Mark as committed so the unmount cleanup cannot send it twice.
    latest.current = { ...latest.current, draft, value: draft };
    onCommit(draft);
  };

  return (
    <input
      {...rest}
      value={draft}
      onChange={(e) => setDraft(e.target.value)}
      onBlur={(e) => {
        commit();
        onBlur?.(e);
      }}
      onKeyDown={(e) => {
        if (e.key === "Enter") {
          e.preventDefault();
          commit();
        } else if (e.key === "Escape") {
          // Revert only; keep the editor's global Escape (deselect) out of it.
          e.stopPropagation();
          latest.current = { ...latest.current, draft: value, value };
          setDraft(value);
        }
        onKeyDown?.(e);
      }}
    />
  );
}
