import { useId, useLayoutEffect, useRef, useState } from "react";
import type { KeyboardEvent, ReactNode } from "react";
import { Archive, ArrowLeft, ChevronRight, CircleDot, Copy, Ellipsis, ExternalLink, Folder, FolderPlus, Link, Pencil, Pin, Share2, Trash2 } from "lucide-react";
import type { Conversation, Project } from "./harnessClient";
import "./harness-recent-menu.css";

type Submenu = "project" | "share" | "copy";
type Props = {
  conversation: Conversation;
  projects: Project[];
  open: boolean;
  onOpenChange: (open: boolean) => void;
  onRename: () => void;
  onPin: () => Promise<void>;
  onUnread: () => Promise<void>;
  onMove: (project: string | null) => Promise<void>;
  onCreateProject: () => void;
  onOpenWindow: () => void;
  onExportMarkdown: () => Promise<void>;
  onCopyLink: () => Promise<void>;
  onCopyName: () => Promise<void>;
  onCopyText: () => Promise<void>;
  onArchive: () => Promise<void>;
  onDelete: () => void;
};

function MenuItem({ icon, children, shortcut, submenu, danger, disabled, onClick }: {
  icon: ReactNode; children: ReactNode; shortcut?: string; submenu?: Submenu;
  danger?: boolean; disabled?: boolean; onClick: () => void;
}) {
  return <button type="button" role="menuitem" tabIndex={-1}
    className={danger ? "dara-recent-menu-item dara-recent-menu-danger" : "dara-recent-menu-item"}
    aria-keyshortcuts={shortcut} aria-haspopup={submenu ? "menu" : undefined}
    data-recent-submenu={submenu} disabled={disabled} onClick={onClick}>
    <span className="dara-recent-menu-icon" aria-hidden="true">{icon}</span>
    <span className="dara-recent-menu-text">{children}</span>
    {shortcut && <kbd aria-hidden="true">{shortcut}</kbd>}
    {submenu && <ChevronRight size={15} className="dara-recent-menu-arrow" aria-hidden="true" />}
  </button>;
}

export function HarnessRecentMenu({
  conversation, projects, open, onOpenChange, onRename, onPin, onUnread, onMove, onCreateProject, onOpenWindow,
  onExportMarkdown, onCopyLink, onCopyName, onCopyText, onArchive, onDelete,
}: Props) {
  const id = useId();
  const trigger = useRef<HTMLButtonElement>(null);
  const panel = useRef<HTMLDivElement>(null);
  const backTo = useRef<Submenu | undefined>(undefined);
  const request = useRef(0);
  const [submenu, setSubmenu] = useState<Submenu>();
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState("");

  const candidates = projects.filter(project => project.id !== conversation.project_id);

  function close(focus = true) {
    request.current++;
    onOpenChange(false);
    if (focus) trigger.current?.focus();
  }

  function show() {
    request.current++;
    setSubmenu(undefined);
    setBusy(false);
    setError("");
    onOpenChange(true);
  }

  useLayoutEffect(() => {
    const popup = panel.current;
    const button = trigger.current;
    if (!open || !popup || !button) return;
    if (!popup.matches(":popover-open")) popup.showPopover();
    const position = () => {
      const anchor = button.getBoundingClientRect();
      const width = popup.offsetWidth;
      const viewport = document.documentElement;
      const right = anchor.right + 5;
      const fitsBeside = right + width + 8 <= viewport.clientWidth;
      const above = anchor.top - 13;
      const below = viewport.clientHeight - anchor.bottom - 13;
      const fitsAboveOrBelow = !fitsBeside && Math.max(above, below) >= 120;
      popup.style.maxHeight = (fitsAboveOrBelow ? Math.max(above, below) : viewport.clientHeight - 16) + "px";
      const height = popup.offsetHeight;
      const x = Math.min(viewport.clientWidth - width - 8, fitsBeside ? right : anchor.right - width);
      const y = fitsAboveOrBelow
        ? below >= height || below >= above ? anchor.bottom + 5 : anchor.top - height - 5
        : anchor.top + height + 8 <= viewport.clientHeight ? anchor.top : anchor.bottom - height;
      popup.style.left = Math.max(8, x) + "px";
      popup.style.top = Math.max(8, Math.min(viewport.clientHeight - height - 8, y)) + "px";
    };
    position();
    const resize = new ResizeObserver(position);
    resize.observe(popup);
    window.addEventListener("resize", position);
    window.addEventListener("scroll", position, true);
    return () => {
      resize.disconnect();
      window.removeEventListener("resize", position);
      window.removeEventListener("scroll", position, true);
    };
  }, [open]);

  useLayoutEffect(() => {
    if (!open) return;
    const selector = backTo.current ? `[data-recent-submenu=${backTo.current}]` : '[role="menuitem"]';
    panel.current?.querySelector<HTMLButtonElement>(selector)?.focus();
    backTo.current = undefined;
  }, [open, submenu]);

  useLayoutEffect(() => {
    if (!open) return;
    const dismiss = (event: PointerEvent) => {
      if (event.target instanceof Node && !panel.current?.contains(event.target) && !trigger.current?.contains(event.target)) {
        request.current++;
        onOpenChange(false);
      }
    };
    document.addEventListener("pointerdown", dismiss, true);
    return () => document.removeEventListener("pointerdown", dismiss, true);
  }, [open, onOpenChange]);

  async function perform(action: () => void | Promise<void>, focus = true) {
    if (busy) return;
    const version = ++request.current;
    const chosen = document.activeElement instanceof HTMLButtonElement ? document.activeElement : undefined;
    setError("");
    setBusy(true);
    try {
      await action();
      if (request.current === version) close(focus);
    } catch (problem) {
      if (request.current === version) {
        setError(problem instanceof Error ? problem.message : String(problem));
        window.requestAnimationFrame(() => {
          if (chosen && request.current === version && panel.current?.contains(chosen)) chosen.focus();
        });
      }
    } finally {
      if (request.current === version) setBusy(false);
    }
  }

  function back() {
    backTo.current = submenu;
    setSubmenu(undefined);
    setError("");
  }

  function handleKeys(event: KeyboardEvent<HTMLDivElement>) {
    const items = [...event.currentTarget.querySelectorAll<HTMLButtonElement>('[role="menuitem"]:not(:disabled)')];
    const selected = items.indexOf(document.activeElement as HTMLButtonElement);
    const movement = event.key === "ArrowDown" ? 1 : event.key === "ArrowUp" ? -1 : 0;
    if (movement || event.key === "Home" || event.key === "End") {
      event.preventDefault();
      const position = event.key === "Home" ? 0 : event.key === "End" ? items.length - 1
        : selected < 0 ? (movement > 0 ? 0 : items.length - 1) : (selected + movement + items.length) % items.length;
      items[position]?.focus();
    } else if (event.key === "Escape" || (event.key === "ArrowLeft" && submenu)) {
      event.preventDefault();
      event.stopPropagation();
      if (submenu && !busy) back();
      else close();
    } else if (event.key === "Tab") {
      close();
    } else if (event.key === "ArrowRight" && items[selected]?.hasAttribute("data-recent-submenu")) {
      event.preventDefault();
      items[selected].click();
    } else if (!event.ctrlKey && !event.metaKey && !event.altKey && event.key.length === 1) {
      const shortcut = items.find(item => item.getAttribute("aria-keyshortcuts") === event.key.toUpperCase());
      if (shortcut) { event.preventDefault(); shortcut.click(); }
    }
  }

  return <>
    <button type="button" ref={trigger} className="dara-icon" aria-label={conversation.title + " 对话操作"}
      aria-expanded={open} aria-haspopup="menu" aria-controls={open ? id : undefined}
      onKeyDown={event => {
        if (!open && event.key === "ArrowDown") { event.preventDefault(); show(); }
      }}
      onClick={() => { if (open) close(); else show(); }}><Ellipsis size={16} aria-hidden="true" /></button>
    {open && <div ref={panel} id={id} role="menu" aria-label={submenu === "project" ? "移动到项目" : submenu === "copy" ? "复制对话" : submenu === "share" ? "分享对话" : "对话操作"}
      popover="manual" className="dara-recent-menu" onKeyDown={handleKeys}>
      {submenu === "project" ? <>
        <MenuItem icon={<ArrowLeft size={16} />} disabled={busy} onClick={back}>返回</MenuItem>
        <div role="separator" />
        {candidates.map(project => <MenuItem key={project.id} icon={<Folder size={16} />} disabled={busy}
          onClick={() => void perform(() => onMove(project.id))}>{project.name}</MenuItem>)}
        {conversation.project_id && <MenuItem icon={<Folder size={16} />} disabled={busy}
          onClick={() => void perform(() => onMove(null))}>移出项目</MenuItem>}
        {!candidates.length && !conversation.project_id && <p className="dara-recent-menu-note">暂无可移动到的项目。</p>}
        <MenuItem icon={<FolderPlus size={16} />} disabled={busy}
          onClick={() => void perform(onCreateProject, false)}>新建项目</MenuItem>
      </> : submenu === "copy" ? <>
        <MenuItem icon={<ArrowLeft size={16} />} disabled={busy} onClick={back}>返回</MenuItem>
        <div role="separator" />
        <MenuItem icon={<Link size={16} />} disabled={busy} onClick={() => void perform(onCopyLink)}>复制私有链接</MenuItem>
        <MenuItem icon={<Copy size={16} />} disabled={busy} onClick={() => void perform(onCopyName)}>复制标题</MenuItem>
        <MenuItem icon={<Copy size={16} />} disabled={busy} onClick={() => void perform(onCopyText)}>复制最近 25 条消息正文</MenuItem>
        <p className="dara-recent-menu-note">私有链接仅当前账号可访问。</p>
      </> : submenu === "share" ? <>
        <MenuItem icon={<ArrowLeft size={16} />} disabled={busy} onClick={back}>返回</MenuItem>
        <div role="separator" />
        <MenuItem icon={<Share2 size={16} />} disabled={busy} onClick={() => void perform(onExportMarkdown)}>导出最近 25 条消息 Markdown</MenuItem>
        <p className="dara-recent-menu-note">保存到本机，由你决定是否转发。</p>
      </> : <>
        <MenuItem icon={<Pencil size={16} />} shortcut="R" disabled={busy} onClick={() => void perform(onRename, false)}>重命名</MenuItem>
        <MenuItem icon={<Pin size={16} />} shortcut="P" disabled={busy} onClick={() => void perform(onPin)}>{conversation.pinned ? "取消置顶" : "置顶"}</MenuItem>
        <MenuItem icon={<CircleDot size={16} />} shortcut="U" disabled={busy} onClick={() => void perform(onUnread)}>{conversation.unread ? "标记为已读" : "标记为未读"}</MenuItem>
        <MenuItem icon={<ExternalLink size={16} />} shortcut="W" disabled={busy} onClick={() => void perform(onOpenWindow)}>在新窗口中打开</MenuItem>
        <div role="separator" />
        <MenuItem icon={<Folder size={16} />} submenu="project" disabled={busy} onClick={() => setSubmenu("project")}>项目</MenuItem>
        <MenuItem icon={<Share2 size={16} />} submenu="share" disabled={busy} onClick={() => setSubmenu("share")}>分享</MenuItem>
        <MenuItem icon={<Copy size={16} />} submenu="copy" disabled={busy} onClick={() => setSubmenu("copy")}>复制</MenuItem>
        <div role="separator" />
        <MenuItem icon={<Archive size={16} />} shortcut="A" disabled={busy} onClick={() => void perform(onArchive)}>归档</MenuItem>
        <MenuItem icon={<Trash2 size={16} />} danger disabled={busy} onClick={() => void perform(onDelete, false)}>永久删除</MenuItem>
      </>}
      {error && <p role="alert" className="dara-recent-menu-error">{error}</p>}
    </div>}
  </>;
}
