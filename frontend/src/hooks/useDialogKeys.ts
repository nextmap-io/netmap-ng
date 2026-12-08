import { useEffect, useRef, type RefObject } from "react";

/**
 * Modal dialog keyboard basics: Escape closes it, and focus moves into it on
 * open (its first field, else the dialog container — give it tabIndex={-1}).
 * With focus inside `[role="dialog"]`, the map editor's global shortcuts
 * (Delete, Ctrl+Z, arrows) stay off.
 */
export function useDialogKeys(
  open: boolean,
  onClose: () => void,
  dialogRef: RefObject<HTMLElement | null>,
): void {
  // Latest handler: keep the keydown listener stable across renders.
  const onCloseRef = useRef(onClose);
  useEffect(() => {
    onCloseRef.current = onClose;
  });

  useEffect(() => {
    if (!open) return;
    const handler = (e: KeyboardEvent) => {
      if (e.key === "Escape") onCloseRef.current();
    };
    window.addEventListener("keydown", handler);
    const dialog = dialogRef.current;
    const field = dialog?.querySelector<HTMLElement>("input, select, textarea");
    (field ?? dialog)?.focus();
    return () => window.removeEventListener("keydown", handler);
  }, [open, dialogRef]);
}
