import { useEffect, useRef, useState } from "react";
import type { ReactNode } from "react";
import { Database, FileSpreadsheet, FileText, Image, Search, X } from "lucide-react";
import { sourceKindFor } from "./harnessComposer";
import type { ComposerSkill, ComposerSkillId, SourceKind } from "./harnessComposer";
import "./harness-composer-menus.css";

export type ComposerMenu = "attachments" | "skills";
export function SkillList({ entries, selected, select, loading, error, retry, busy, focusSearch }: {
  entries: ComposerSkill[]; selected?: ComposerSkillId; select: (skill: ComposerSkillId) => void;
  loading: boolean; error: string; retry: () => void; busy: boolean; focusSearch?: boolean;
}) {
  const [query, setQuery] = useState("");
  const search = useRef<HTMLInputElement>(null);
  useEffect(() => { if (focusSearch) search.current?.focus(); }, [focusSearch]);
  const searchTerm = query.trim().toLocaleLowerCase();
  const matches = entries.filter(skill => `${skill.label} ${skill.description}`.toLocaleLowerCase().includes(searchTerm));
  const groups = [
    { name: "数据", entries: matches.filter(skill => sourceKindFor(skill.id) === "table") },
    { name: "图片", entries: matches.filter(skill => sourceKindFor(skill.id) === "image") },
    { name: "联网", entries: matches.filter(skill => skill.id === "web_search") },
    { name: "写作", entries: matches.filter(skill => skill.id === "writing") },
  ];
  return <div className="dara-harness-skill-list">
    <label className="dara-harness-skill-search"><Search size={16} aria-hidden="true" />
      <input ref={search} aria-label="搜索技能" placeholder="搜索技能" type="search" value={query} onChange={event => setQuery(event.target.value)} />
    </label>
    {error && <p role="alert">{error} <button type="button" className="dara-secondary" onClick={retry}>重试</button></p>}
    {loading && <p role="status">正在读取技能…</p>}
    {groups.filter(group => group.entries.length > 0).map(group => <section key={group.name} aria-label={group.name}>
      <h3>{group.name}</h3>
      {group.entries.map(({ id, icon: Icon, label, description, enabled }) => <button type="button" key={id}
        className="dara-harness-menu-row" disabled={busy || !enabled} aria-pressed={selected === id} onClick={() => select(id)}>
        <Icon size={17} aria-hidden="true" />
        <span><strong>{label}</strong><small>{enabled ? description : "当前不可用"}</small></span>
      </button>)}
    </section>)}
    {!matches.length && !loading && <p>没有匹配的技能。</p>}
  </div>;
}

export function ComposerPopover({ kind, close, children }: { kind: ComposerMenu; close: () => void; children: ReactNode }) {
  const panel = useRef<HTMLDivElement>(null);
  useEffect(() => {
    const dismiss = (event: PointerEvent) => {
      const target = event.target;
      if (target instanceof Element && !panel.current?.contains(target) && !target.closest("[data-composer-trigger]")) close();
    };
    if (kind === "attachments") panel.current?.focus();
    document.addEventListener("pointerdown", dismiss);
    return () => document.removeEventListener("pointerdown", dismiss);
  }, [close, kind]);
  return <div ref={panel} id={`dara-composer-${kind}`} className="dara-harness-composer-popover"
    data-menu={kind} role="dialog" aria-label={kind === "skills" ? "更多技能" : "添加附件"} tabIndex={-1}
    onKeyDown={event => {
      if (event.key !== "Escape") return;
      event.preventDefault();
      close();
      document.querySelector<HTMLButtonElement>(`[data-composer-trigger=${kind}]`)?.focus();
    }}>{children}</div>;
}

export function AttachmentMenu({ singleTable, canAddTable, canAddImage, hasProject, selectFile, selectProject, selectText, textUnavailable, skills, selectSkill, selected, loading, error, retry }: {
  singleTable: boolean; canAddTable: boolean; canAddImage: boolean; hasProject: boolean; selectFile: (kind: SourceKind) => void;
  selectProject: () => void; skills: ComposerSkill[]; selectSkill: (skill: ComposerSkillId) => void; selected?: ComposerSkillId;
  selectText: () => void; textUnavailable: string;
  loading: boolean; error: string; retry: () => void;
}) {
  const plugins = skills.filter(skill => skill.enabled && sourceKindFor(skill.id));
  return <div className="dara-harness-add-list">
    <section aria-label="添加">
      <h3>添加</h3>
      {canAddTable && <button type="button" className="dara-harness-menu-row" onClick={() => selectFile("table")}><FileSpreadsheet size={17} />选择本机数据表</button>}
      {canAddImage && <button type="button" className="dara-harness-menu-row" onClick={() => selectFile("image")}><Image size={17} />选择本机图片</button>}
      {(canAddTable || canAddImage) && <p>添加数据表或图片会上传副本，不会关联本机文件夹。</p>}
      <button type="button" className="dara-harness-menu-row" aria-label="引用文本文件" aria-describedby="dara-text-quote-help"
        disabled={Boolean(textUnavailable)} onClick={selectText}>
        <FileText size={17} /><span><strong>引用文本文件</strong><small id="dara-text-quote-help">{textUnavailable || "TXT 或 MD，先预览再确认发送"}</small></span>
      </button>
      {canAddTable && hasProject && <button type="button" className="dara-harness-menu-row" onClick={selectProject}><Database size={17} />选择项目数据表</button>}
      {canAddTable && singleTable && <p>本机单表预览每次处理一张表。跨表分析需要支持多表的部署模型。</p>}
      {canAddTable && !hasProject && <p>已绑定的数据表可在所属项目的对话中选择。</p>}
      {loading && <p role="status">正在读取附件能力…</p>}
      {error && <p role="alert">{error} <button type="button" className="dara-secondary" onClick={retry}>重试</button></p>}
    </section>
    {plugins.length > 0 && <section aria-label="插件">
      <h3>插件</h3>
      {plugins.map(({ id, icon: Icon, label }) => <button type="button" className="dara-harness-menu-row"
        key={id} aria-pressed={selected === id} onClick={() => selectSkill(id)}><Icon size={17} />{label}</button>)}
    </section>}
  </div>;
}

function PicturePreview({ file }: { file: File }) {
  const image = useRef<HTMLImageElement>(null);
  useEffect(() => {
    const preview = image.current;
    if (!preview) return;
    const url = URL.createObjectURL(file);
    preview.src = url;
    return () => URL.revokeObjectURL(url);
  }, [file]);
  return <img alt="待发送图片预览" ref={image} width={36} height={36}
    style={{ objectFit: "contain", borderRadius: 5 }} />;
}

export function SelectedAttachments({ files, active, remove, retry, busy }: {
  files: Partial<Record<SourceKind, { id: string; label: string; error?: string; uploaded?: object; file?: File }[]>>;
  active?: SourceKind; remove: (kind: SourceKind, id: string) => void;
  retry: (kind: SourceKind, id: string) => void; busy: boolean;
}) {
  return <div className="dara-harness-selected-files">
    {(["table", "image"] as const).flatMap(kind => (files[kind] ?? []).map(file => {
      const Icon = kind === "image" ? Image : FileSpreadsheet;
      return <span key={file.id} className="dara-harness-selected-file" aria-label={file.label} data-active={active === kind}>
        {kind === "image" && file.file ? <PicturePreview file={file.file} /> : <Icon size={15} aria-hidden="true" />}
        <span title={file.label}>{file.label}</span>
        {active !== kind && <small>已保留</small>}
        {file.error ? <button className="dara-upload-retry" type="button" disabled={busy} title={file.error} onClick={() => retry(kind, file.id)}>重试上传</button>
          : file.uploaded && <small>已上传</small>}
        <button type="button" aria-label={`移除 ${file.label}`} disabled={busy} onClick={() => remove(kind, file.id)}><X size={14} aria-hidden="true" /></button>
      </span>;
    }))}
  </div>;
}
