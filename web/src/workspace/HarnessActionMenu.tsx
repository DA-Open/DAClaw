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
    const anchor = button.current;
    if (!open || !popup || !anchor) return;
    const viewport = window.visualViewport;
    const margin = 8;
    const gap = 4;
    const position = () => {
      const left = (viewport?.offsetLeft ?? 0) + margin;
      const top = (viewport?.offsetTop ?? 0) + margin;
      const right = left + (viewport?.width ?? document.documentElement.clientWidth) - 2 * margin;
      const bottom = top + (viewport?.height ?? window.innerHeight) - 2 * margin;
      popup.style.maxWidth = Math.max(0, right - left) + "px";
      popup.style.maxHeight = Math.max(0, bottom - top) + "px";
      const { width, height } = popup.getBoundingClientRect();
      // beforetoggle can commit React state while the native popover still has no box.
      if (!width || !height) return;
      const rect = anchor.getBoundingClientRect();
      const beside = rect.right + gap + width <= right && !anchor.closest("dialog");
      const below = rect.bottom + gap + height <= bottom;
      const x = beside ? rect.right + gap : rect.right - width;
      const y = beside ? rect.top : below ? rect.bottom + gap : rect.top - height - gap;
      popup.style.left = Math.max(left, Math.min(x, right - width)) + "px";
      popup.style.top = Math.max(top, Math.min(y, bottom - height)) + "px";
      if (!popup.hasAttribute("data-positioned")) {
        popup.setAttribute("data-positioned", "");
        popup.querySelector<HTMLElement>('[role="menuitem"]:not(:disabled)')?.focus({preventScroll: true});
      }
    };
    position();
    const observer = new ResizeObserver(position);
    observer.observe(popup);
    window.addEventListener("scroll", position, true);
    window.addEventListener("resize", position);
    viewport?.addEventListener("resize", position);
    viewport?.addEventListener("scroll", position);
    return () => {
      popup.removeAttribute("data-positioned");
      observer.disconnect();
      window.removeEventListener("scroll", position, true);
      window.removeEventListener("resize", position);
      viewport?.removeEventListener("resize", position);
      viewport?.removeEventListener("scroll", position);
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
