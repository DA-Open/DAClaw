import { useId, useLayoutEffect, useRef, useState, type ReactNode } from "react";
import { Ellipsis } from "lucide-react";
import "./harness-recent-menu.css";

// Native popovers stay inside the parent dialog's focus scope and above its scrolling content.
export function HarnessActionMenu({ label, disabled, children, onOpenChange }: {
  label: string; disabled: boolean; children: ReactNode; onOpenChange?: (visible: boolean) => void;
}) {
  const id = useId();
  const button = useRef<HTMLButtonElement>(null);
  const menu = useRef<HTMLDivElement>(null);
  const [open, setOpen] = useState(false);

  useLayoutEffect(() => {
    const popup = menu.current;
    if (!open || !popup) return;
    const position = () => {
      const anchor = button.current;
      if (!anchor) return;
      const rect = anchor.getBoundingClientRect();
      const width = popup.offsetWidth, height = popup.offsetHeight;
      const beside = rect.right + width + 12 <= document.documentElement.clientWidth && !anchor.closest("dialog");
      const y = beside ? rect.top : rect.bottom + height + 12 <= window.innerHeight ? rect.bottom + 4 : rect.top - height - 4;
      popup.style.left = Math.max(8, beside ? rect.right + 4 : rect.right - width) + "px";
      popup.style.top = Math.max(8, Math.min(y, window.innerHeight - height - 8)) + "px";
    };
    position();
    popup.querySelector<HTMLElement>('[role="menuitem"]:not(:disabled)')?.focus({preventScroll: true});
    const observer = new ResizeObserver(position);
    observer.observe(popup);
    window.addEventListener("scroll", position, true);
    window.addEventListener("resize", position);
    return () => {
      observer.disconnect();
      window.removeEventListener("scroll", position, true);
      window.removeEventListener("resize", position);
    };
  }, [open]);

  function dismiss() {
    menu.current?.hidePopover();
    button.current?.focus();
  }

  return <>
    <button type="button" ref={button} className="dara-icon" disabled={disabled} popoverTarget={id}
      aria-label={label} aria-haspopup="menu" aria-expanded={open}><Ellipsis size={16}/></button>
    <div id={id} ref={menu} popover="auto" role="menu" aria-label={label}
      className="dara-recent-menu dara-action-menu" onBeforeToggle={event => {
        setOpen(event.newState === "open");
        onOpenChange?.(event.newState === "open");
      }} onClick={event => {
        if (event.target instanceof Element && event.target.closest('[role="menuitem"]:not(:disabled)')) dismiss();
      }} onKeyDown={event => {
        if (event.key === "Escape") { event.preventDefault(); dismiss(); return; }
        if (event.key === "Tab") { dismiss(); return; }
        const items = [...event.currentTarget.querySelectorAll<HTMLElement>('[role="menuitem"]:not(:disabled)')];
        const i = items.indexOf(document.activeElement as HTMLElement);
        const next = { ArrowUp: i - 1, ArrowDown: i + 1, Home: 0, End: items.length - 1 }[event.key];
        if (items.length && next !== undefined) {
          event.preventDefault();
          items[(next + items.length) % items.length]?.focus();
        }
      }}>
      {children}
    </div>
  </>;
}
