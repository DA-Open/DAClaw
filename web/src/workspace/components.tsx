import { useEffect, useId, useRef, useState } from "react";
import type { ReactNode } from "react";
import { Check, PenLine, X } from "lucide-react";
import daraCat from "./dara-cat.jpg";
import "./harness-dialogs.css";

export function Wordmark({ dark }: { dark: boolean }) {
  const filterId = useId();
  return <svg role="img" aria-label="DaraOS" className="dara-wordmark"
    viewBox="20 132 2134 408" preserveAspectRatio="xMinYMid meet">
    {dark && <defs>
      <filter id={filterId} colorInterpolationFilters="sRGB">
        {/* Blue and green use higher channel values than red. Keep those accents over the light glyph fill. */}
        <feColorMatrix in="SourceGraphic" type="matrix" result="accents" values="
          1 0 0 0 0
          0 1 0 0 0
          0 0 1 0 0
          -24 12 12 0 -.9" />
        <feFlood floodColor="#f4f2fa" result="glyphFill" />
        <feComposite in="accents" in2="glyphFill" operator="over" />
        <feComposite in2="SourceAlpha" operator="in" />
      </filter>
    </defs>}
    <image href="/daraos-wordmark-gradient.png" width="2172" height="724" filter={dark ? `url(#${filterId})` : undefined} />
  </svg>;
}

export function DaraOutline() {
  const filterId = useId();
  return <svg className="dara-companion-icon" aria-hidden="true" viewBox="398 291 1252 1466">
    <defs>
      <filter id={filterId} colorInterpolationFilters="sRGB">
        <feColorMatrix type="matrix" values="0 0 0 0 0  0 0 0 0 0  0 0 0 0 0  0 -1.15 0 0 1.15" result="ink" />
        <feFlood floodColor="currentColor" />
        <feComposite in2="ink" operator="in" />
      </filter>
    </defs>
    <image href={daraCat} width="2048" height="2048" filter={`url(#${filterId})`} />
  </svg>;
}

export function DaraProfile({ name, compact, rename, disabled = false }: {
  name: string; compact: boolean; rename: (name: string) => void | Promise<void>; disabled?: boolean;
}) {
  const [editing, setEditing] = useState(false);
  const [value, setValue] = useState("");
  const [saving, setSaving] = useState(false);
  const [error, setError] = useState("");
  const editButton = useRef<HTMLButtonElement>(null);
  function endEdit() {
    setEditing(false);
    window.requestAnimationFrame(() => editButton.current?.focus());
  }
  return <section className={`dara-companion-profile${compact ? " dara-companion-compact" : ""}`} aria-label="Dara 伙伴">
    <div className="dara-companion-identity">
      <div className="dara-companion-avatar">
        <img src="/dara-portrait.jpg" width="2048" height="2048" alt="Dara 的彩色形象" draggable={false} />
      </div>
      <form className="dara-companion-name" onSubmit={async event => {
        event.preventDefault();
        const name = value.trim();
        if (!name || saving) return;
        setSaving(true);
        setError("");
        try {
          await rename(name);
          endEdit();
        } catch (problem) {
          setError(problem instanceof Error ? problem.message : "暂时无法保存 Dara 名称。请重试。");
        } finally {
          setSaving(false);
        }
      }} onKeyDown={event => {
        if (editing && !saving && event.key === "Escape" && !event.nativeEvent.isComposing) {
          event.stopPropagation();
          endEdit();
        }
      }}>
        {editing ? <>
          <input aria-label="Dara 名称" autoFocus maxLength={48} value={value} disabled={saving}
            onFocus={event => event.currentTarget.select()} onChange={event => setValue(event.target.value)} />
          <button className="dara-icon" type="submit" aria-label="保存 Dara 名称" disabled={!value.trim() || saving}><Check size={18} /></button>
          <button className="dara-icon" type="button" aria-label="取消改名" onClick={endEdit} disabled={saving}><X size={18} /></button>
        </> : <button ref={editButton} type="button" className="dara-edit-name" disabled={disabled} aria-label={`修改 Dara 名称，当前名称 ${name}`} onClick={() => {
          setValue(name);
          setError("");
          setEditing(true);
        }}><span>{name}</span><PenLine size={15} aria-hidden="true" /></button>}
      </form>
      {editing && error && <p className="dara-companion-rename-error" role="alert">{error}</p>}
    </div>
  </section>;
}

export function Dialog({ title, children, close, className = "", closeLabel = "关闭弹窗" }: {
  title: string; children: ReactNode; close: () => void; className?: string; closeLabel?: string;
}) {
  const node = useRef<HTMLDialogElement>(null);
  useEffect(() => {
    const dialog = node.current;
    dialog?.showModal();
    return () => dialog?.close();
  }, []);
  return <dialog ref={node} className={`dara-dialog ${className}`} aria-label={title}
    onCancel={event => { event.preventDefault(); close(); }}
    onClick={event => { if (event.target === event.currentTarget) close(); }}>
    <div className="dara-dialog-inner">
      <header><h2>{title}</h2><button type="button" className="dara-icon" aria-label={closeLabel} onClick={close}><X /></button></header>
      {children}
    </div>
  </dialog>;
}
