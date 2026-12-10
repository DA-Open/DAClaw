import { useCallback, useEffect, useRef, useState } from "react";
import type { FormEvent, ReactNode } from "react";
import { Link, useLocation, useNavigate } from "react-router-dom";
import {
  ArrowUp, BookOpen, Check, ChevronDown, Cloud, Copy, Ellipsis, FlaskConical, Folder, Home, Laptop, Lightbulb, Menu,
  MessageSquare, Moon, PanelLeftClose, PanelLeftOpen, Paperclip, PenLine, Plus, Puzzle,
  RotateCcw, Search, Sparkles, Square, Sun, Trash2, X,
} from "lucide-react";
import { DaraOutline, DaraProfile, Dialog, Wordmark } from "./components";
import { ComposerForm } from "./ComposerForm";
import { daraId, makeId, makeTurn, sampleChat, sampleReadyTime, starters, updateChat } from "./chatState";
import type { Chat, FileLabel, ReplyStyle, ReplyTarget, Turn } from "./chatState";
import { MessageActions } from "./MessageActions";
import { useAccountDirectory, useChatStore } from "./useChatStore";
import { initialAccount, initialProfile, rememberAccount } from "./demoAccounts";
import type { AccountId, IdentityDirectory, LocalProfile } from "./demoAccounts";
import { modes, skillOrder, skills } from "./catalog";
import type { Mode, SkillId } from "./catalog";
import { AccountMenu, SettingsPanel, SkillDirectory } from "./WorkspacePanels";
import type { SettingsSection } from "./WorkspacePanels";
import { DataArtifactLinks, DataArtifactPreview, DataProgress, DataTablePicker } from "./DataExpertPanels";
import { demoQuestion } from "./dataExpert";
import type { DataArtifact, DataSelection } from "./dataExpert";
import ResearchPage, { ResearchNav } from "../pages/ResearchPage";
import "./workspace.css";

const styles: Record<ReplyStyle, string> = { brief: "快速", detail: "专家" };
const modeIcons = { chat: MessageSquare, desktop: Laptop, cloud: Cloud };
const emptyDraft = { text: "", files: [] as FileLabel[], data: undefined as DataSelection | undefined, replyTo: undefined as ReplyTarget | undefined };
const dates = new Intl.DateTimeFormat("zh-CN", { month: "numeric", day: "numeric" });
type MenuName = "attachments" | "style" | "project" | "workspace" | "thread" | "account" | "mode" | "skills";
type DialogName = "project" | "sidebarProject" | "rename" | "delete";

function IconButton({ label, children, run, className = "" }: { label: string; children: ReactNode; run: () => void; className?: string }) {
  return <button type="button" className={`dara-icon ${className}`} title={label} aria-label={label} onClick={run}>{children}</button>;
}

export function DaraWorkspace({ id, research = false }: { id?: string; research?: boolean }) {
  const navigate = useNavigate();
  const [account, setAccount] = useState(initialAccount);
  const { identities, add } = useAccountDirectory();
  return <AccountWorkspace key={account} id={id} research={research} account={account} identities={identities} addAccount={add} switchAccount={next => {
    if (next === account) return;
    rememberAccount(next);
    setAccount(next);
    if (id && id !== daraId && !research) navigate("/", { replace: true });
  }} />;
}

function AccountWorkspace({ id, research, account, identities, addAccount, switchAccount }: {
  id?: string; research: boolean; account: AccountId; identities: IdentityDirectory; addAccount: (id: AccountId) => Promise<void>;
  switchAccount: (id: AccountId) => void;
}) {
  const navigate = useNavigate();
  const { search } = useLocation();
  const { store, update: setStore, ready, saveFailed, retry: retrySave, pendingCount } = useChatStore(account);
  const [defaults] = useState(() => initialProfile(account));
  const profile = store.profile ?? defaults;
  const dark = profile.appearance === "dark";
  const [collapsed, setCollapsed] = useState(false);
  const [drawer, setDrawer] = useState(false);
  const [projectListOpen, setProjectListOpen] = useState(true);
  const [sidebarGroup, setSidebarGroup] = useState<string>();
  const [searchOpen, setSearchOpen] = useState(false);
  const [query, setQuery] = useState("");
  const [drafts, setDrafts] = useState<Record<string, typeof emptyDraft>>({});
  const [style, setStyle] = useState<ReplyStyle>("brief");
  const [mode, setMode] = useState<Mode>("chat");
  const [skill, setSkill] = useState<SkillId | undefined>(() => new URLSearchParams(search).get("skill") === "data" ? "data" : undefined);
  const [group, setGroup] = useState<string>();
  const [menu, setMenu] = useState<MenuName | null>(null);
  const [dialog, setDialog] = useState<DialogName | null>(null);
  const [settings, setSettings] = useState<SettingsSection>();
  const [directory, setDirectory] = useState(false);
  const [artifact, setArtifact] = useState<DataArtifact>();
  const [peek, setPeek] = useState<"home" | "more">();
  const [formValue, setFormValue] = useState("");
  const [announcement, setAnnouncement] = useState("");
  const [fileError, setFileError] = useState("");
  const editor = useRef<HTMLTextAreaElement>(null);
  const drawerOpener = useRef<HTMLButtonElement>(null);
  const drawerClose = useRef<HTMLButtonElement>(null);
  const searchInput = useRef<HTMLInputElement>(null);
  const fileInput = useRef<HTMLInputElement>(null);
  const homeButton = useRef<HTMLButtonElement>(null);
  const moreButton = useRef<HTMLButtonElement>(null);
  const log = useRef<HTMLDivElement>(null);
  const follow = useRef(true);
  const composing = useRef(false);

  const isDara = id === daraId;
  const thread = isDara ? store.dara : store.chats.find(chat => chat.id === id);
  const draftKey = thread?.id ?? "fresh";
  const draft = drafts[draftKey] ?? emptyDraft;
  const isData = !isDara && skill === "data";
  const canSend = isData ? Boolean(draft.data) : Boolean(draft.text.trim() || draft.files.length);
  const shortcutIds: SkillId[] = ["data", ...profile.shortcuts.filter(id => id !== "data")];
  const waiting = thread?.turns.find(turn => turn.status === "pending");
  const activeGroup = store.groups.find(item => item.id === (thread ? thread.group : group));
  const phrase = query.trim().toLocaleLowerCase();
  const threads = store.chats.filter(chat => (!sidebarGroup || chat.group === sidebarGroup) && chat.title.toLocaleLowerCase().includes(phrase))
    .sort((a, b) => b.updated - a.updated);
  const waitingTimes = [store.dara, ...store.chats].flatMap(chat => chat.turns.filter(turn => turn.status === "pending").map(turn => turn.readyAt));
  const nextCompletion = waitingTimes.length ? Math.min(...waitingTimes) : null;
  const dismissDrawer = useCallback(() => {
    setDrawer(false);
    window.requestAnimationFrame(() => drawerOpener.current?.focus());
  }, []);

  useEffect(() => {
    const previous = document.documentElement.lang;
    document.documentElement.lang = "zh-CN";
    return () => { document.documentElement.lang = previous; };
  }, []);
  useEffect(() => {
    if (nextCompletion == null) return;
    const timer = window.setTimeout(() => {
      const now = Date.now();
      const due = (turn: Turn) => turn.status === "pending" && turn.readyAt <= now;
      const complete = (chat: Chat) => chat.turns.some(due) ? {
        ...chat, turns: chat.turns.map(turn => due(turn) ? sampleChat.complete(turn) : turn),
      } : chat;
      setStore(current => ({ ...current, chats: current.chats.map(complete), dara: complete(current.dara) }));
    }, Math.max(0, nextCompletion - Date.now()) + 20);
    return () => window.clearTimeout(timer);
  }, [nextCompletion, setStore]);
  useEffect(() => {
    if (follow.current && log.current) log.current.scrollTop = log.current.scrollHeight;
  }, [id, thread?.turns]);
  useEffect(() => {
    if (!menu) return;
    function clickOutside(event: PointerEvent) {
      if (!(event.target instanceof HTMLElement || event.target instanceof SVGElement) || !event.target.closest("[data-dara-menu]")) setMenu(null);
    }
    document.addEventListener("pointerdown", clickOutside);
    return () => document.removeEventListener("pointerdown", clickOutside);
  }, [menu]);
  useEffect(() => {
    function onKey(event: KeyboardEvent) {
      if (event.key === "Escape") {
        setMenu(null);
        if (!dialog && !settings && !directory && !artifact) {
          if (drawer) dismissDrawer();
          if (peek) {
            setPeek(undefined);
            (peek === "home" ? homeButton : moreButton).current?.focus();
          }
        }
      }
      if (!dialog && !settings && !directory && !artifact && event.ctrlKey && event.shiftKey && event.key.toLowerCase() === "k") {
        event.preventDefault();
        setMenu(null); setDrawer(false); setGroup(sidebarGroup); setFileError(""); navigate("/");
        setDrafts(current => ({ ...current, fresh: emptyDraft }));
        setMode("chat"); setSkill(undefined); setPeek(undefined);
        window.requestAnimationFrame(() => editor.current?.focus());
      }
    }
    document.addEventListener("keydown", onKey);
    return () => document.removeEventListener("keydown", onKey);
  }, [artifact, dialog, directory, dismissDrawer, drawer, navigate, peek, settings, sidebarGroup]);

  useEffect(() => {
    if (!drawer) return;
    drawerClose.current?.focus();
    const narrow = window.matchMedia("(max-width: 760px)");
    function onResize() { if (!narrow.matches) setDrawer(false); }
    narrow.addEventListener("change", onResize);
    return () => narrow.removeEventListener("change", onResize);
  }, [drawer]);

  function changeDraft(update: Partial<typeof emptyDraft>) {
    setDrafts(current => ({ ...current, [draftKey]: { ...(current[draftKey] ?? emptyDraft), ...update } }));
  }
  function go(path: string) {
    follow.current = true;
    setMenu(null); setDrawer(false); setPeek(undefined); setFileError(""); setAnnouncement("");
    setMode("chat"); setSkill(undefined);
    if (path === "/") setGroup(undefined);
    navigate(path);
  }
  function startNew() {
    setDrafts(current => ({ ...current, fresh: emptyDraft }));
    go("/");
    setGroup(sidebarGroup);
    window.requestAnimationFrame(() => editor.current?.focus());
  }
  function toggle(next: MenuName) { setMenu(menu === next ? null : next); }
  function updateProfile(update: Partial<LocalProfile>) {
    setStore(current => ({ ...current, profile: { ...(current.profile ?? defaults), ...update } }));
  }
  function openSettings(section: SettingsSection) {
    setMenu(null); setDirectory(false); setPeek(undefined); setSettings(section);
  }
  function chooseSkill(id: SkillId) {
    if (isDara || research) go("/");
    setSkill(!isDara && !research && skill === id ? undefined : id);
    setMode("chat"); setMenu(null); setDirectory(false); setDrawer(false);
    window.requestAnimationFrame(() => editor.current?.focus());
  }
  function submit() {
    const question = draft.text.trim() || (isData && draft.data?.kind === "demo" ? demoQuestion : "");
    if (!canSend || waiting) return;
    const { turn, createdAt } = makeTurn(question, isData ? [] : draft.files, style, isDara ? undefined : mode,
      isDara ? undefined : skill, isData ? draft.data : undefined);
    if (isDara && draft.replyTo) turn.replyTo = draft.replyTo;
    follow.current = true;
    setStore(current => {
      if (thread) return updateChat(current, thread.id, chat => ({ ...chat, turns: [...chat.turns, turn], updated: createdAt }));
      const title = (question.replace(/\s+/g, " ") || (isData ? draft.data?.name : draft.files[0]?.name) || "新对话").slice(0, 29);
      const chat: Chat = { id: turn.id, title, updated: createdAt, group, turns: [turn] };
      return { ...current, chats: [chat, ...current.chats] };
    });
    changeDraft(emptyDraft);
    setFileError(""); setMenu(null); setAnnouncement("");
    if (!thread) navigate(`/chat/${turn.id}`);
    window.requestAnimationFrame(() => editor.current?.focus());
  }
  function stop() {
    if (!thread || !waiting) return;
    setStore(current => updateChat(current, thread.id, chat => ({
      ...chat, turns: chat.turns.map(turn => turn.id === waiting.id ? { ...turn, status: "stopped" } : turn),
    })));
  }
  function retry(turn: Turn) {
    if (!thread || waiting) return;
    follow.current = true;
    const readyAt = sampleReadyTime();
    setStore(current => updateChat(current, thread.id, chat => ({
      ...chat, turns: chat.turns.map(item => item.id === turn.id ? { ...item, status: "pending", readyAt } : item),
    })));
  }
  function attach(files: File[]) {
    setMenu(null);
    if (draft.files.length + files.length > 4) { setFileError("每条消息最多可添加 4 个文件。"); return; }
    if (files.some(file => file.size > 20 * 1024 * 1024)) { setFileError("单个文件请控制在 20 MB 以内。"); return; }
    if (files.length) changeDraft({ files: [...draft.files, ...files.map(file => ({ id: makeId(), name: file.name, size: file.size }))] });
    setFileError("");
  }
  function chooseData(value: DataSelection) {
    changeDraft({ data: value, ...(value.kind === "demo" && !draft.text.trim() ? { text: demoQuestion } : {}) });
    setMenu(null); setFileError("");
    window.requestAnimationFrame(() => editor.current?.focus());
  }
  function chooseFiles(files: File[]) {
    if (!isData) { attach(files); return; }
    if (!files.length) return;
    if (files.length > 1) { setFileError("每次只能选择一张数据表。"); return; }
    if (!/\.(csv|tsv|xlsx|parquet)$/i.test(files[0].name)) {
      setFileError("请选择 CSV、TSV、XLSX 或 Parquet 数据表。");
      return;
    }
    chooseData({ kind: "file", name: files[0].name });
  }
  function selectProject(next: string | undefined) {
    if (!thread) setGroup(next);
    else setStore(current => ({ ...current, chats: current.chats.map(chat => chat.id === thread.id ? { ...chat, group: next } : chat) }));
    setMenu(null);
  }
  function openDialog(next: typeof dialog) {
    setMenu(null); setDialog(next); setFormValue(next === "rename" ? thread?.title ?? "" : "");
  }
  function applyDialog(event: FormEvent) {
    event.preventDefault();
    if (dialog === "delete" && thread && !isDara) {
      setStore(current => ({ ...current, chats: current.chats.filter(chat => chat.id !== thread.id) }));
      setDrafts(current => Object.fromEntries(Object.entries(current).filter(([key]) => key !== thread.id)));
      go("/");
    }
    if (dialog === "rename" && thread && !isDara && formValue.trim()) {
      setStore(current => updateChat(current, thread.id, chat => ({ ...chat, title: formValue.trim() })));
    }
    if ((dialog === "project" || dialog === "sidebarProject") && formValue.trim()) {
      const item = { id: makeId(), name: formValue.trim() };
      setStore(current => {
        const next = { ...current, groups: [...current.groups, item] };
        return dialog === "project" && thread ? updateChat(next, thread.id, chat => ({ ...chat, group: item.id })) : next;
      });
      if (dialog === "sidebarProject") {
        setProjectListOpen(true);
        setSidebarGroup(item.id);
      } else if (!thread) setGroup(item.id);
    }
    setDialog(null);
  }
  async function copy(answer: string) {
    try { await navigator.clipboard.writeText(answer); setAnnouncement("已复制回复"); }
    catch { setAnnouncement("未获得剪贴板权限，可以选中文字复制。"); }
  }
  const ModeIcon = modeIcons[mode];
  const accountControls = {
    account, profile, identities, addAccount, pending: pendingCount > 0,
    selectAccount: (next: AccountId) => {
      if (pendingCount) return;
      setMenu(null); setSettings(undefined);
      switchAccount(next);
    },
  };
  const workspaceActions = <>
    <button type="button" onClick={() => openSettings("profile")}>设置</button>
    <button type="button" onClick={() => openSettings("appearance")}>外观设置</button>
    <button type="button" onClick={() => { setMenu(null); setPeek(undefined); setDirectory(true); }}>插件 · 技能 · 伙伴</button>
  </>;

  const composer = <ComposerForm onFiles={isDara ? undefined : chooseFiles} onSubmit={event => { event.preventDefault(); submit(); }}>
    {isDara && draft.replyTo && <div className="dara-reply-draft">
      <span>回复 {store.dara.title} · {draft.replyTo.excerpt}</span>
      <IconButton label="取消引用" run={() => changeDraft({ replyTo: undefined })}><X size={14} /></IconButton>
    </div>}
    {!isDara && menu === "attachments" && <div className="dara-popover dara-popover-up dara-wide-compose-menu" data-dara-menu role="group" aria-label="附件操作">
      {isData ? <DataTablePicker choose={chooseData} chooseFile={() => fileInput.current?.click()} /> : <>
      <p>添加</p>
      <button type="button" onClick={() => { setMenu(null); fileInput.current?.click(); }}><Paperclip />上传文件或图片</button>
      <button type="button" disabled><Folder />选择资料库文件</button>
      <button type="button" disabled><Puzzle />我的作品库</button>
      <p>资料库和作品库尚未接入</p></>}
    </div>}
    {!isDara && menu === "skills" && <div className="dara-popover dara-popover-up dara-choice-menu dara-wide-compose-menu" data-dara-menu
      role="group" aria-label="更多技能">
      {skillOrder.map(id => {
        const { name, icon: Icon } = skills[id];
        return <button type="button" key={id}
          aria-pressed={skill === id} onClick={() => chooseSkill(id)}>
          <Icon />{name}{skill === id && <Check />}
        </button>;
      })}
      <button type="button" onClick={() => { setMenu(null); setDirectory(true); }}><Puzzle />查看技能目录</button>
      <p>选择会随消息保存，技能执行尚未接入</p>
    </div>}
    {!isData && !!draft.files.length && <ul className="dara-files" aria-label="已添加的文件">{draft.files.map(file => <li key={file.id}>
      <Paperclip size={15} /><span title={file.name}>{file.name}</span>
      <IconButton label={`移除 ${file.name}`} run={() => changeDraft({ files: draft.files.filter(item => item.id !== file.id) })}><X size={15} /></IconButton>
    </li>)}</ul>}
    {!isDara && skill && <div className="dara-skill-context">
      <div className="dara-selected-skill">
        <span>{skills[skill].name} · 本地选择</span>
        <IconButton label="取消技能选择" run={() => setSkill(undefined)}><X size={15} /></IconButton>
      </div>
      {isData && <div className="dara-selection-hint">
        {draft.data ? <><span>{draft.data.name} · {draft.data.kind === "demo" ? "内置合成示例" : "仅登记，正式分析未接入"}</span>
          <IconButton label="移除数据表" run={() => changeDraft({ data: undefined })}><X size={14} /></IconButton></>
          : "点「＋」选择数据表。"}
      </div>}
    </div>}
    <textarea ref={editor} aria-label="消息" placeholder={isDara ? `给 ${store.dara.title} 发消息` : "给 DaraOS 发消息"} rows={2} value={draft.text} maxLength={8000}
      onChange={event => changeDraft({ text: event.target.value })} onCompositionStart={() => { composing.current = true; }}
      onCompositionEnd={() => { composing.current = false; }}
      onKeyDown={event => {
        if (event.key === "Enter" && !event.shiftKey && !event.nativeEvent.isComposing && !composing.current) {
          event.preventDefault(); submit();
        }
      }} />
    {fileError && <p className="dara-error" role="alert">{fileError}</p>}
    <div className="dara-compose-actions">
      {!isDara && <><input ref={fileInput} type="file" multiple={!isData} aria-label={isData ? "选择本机数据表" : "选择文件"} className="dara-visually-hidden" tabIndex={-1}
        accept={isData ? ".csv,.tsv,.xlsx,.parquet" : undefined}
        onChange={event => {
          const files = Array.from(event.target.files ?? []);
          event.target.value = "";
          chooseFiles(files);
        }} />
      <div className="dara-menu-anchor" data-dara-menu>
        <button type="button" className="dara-icon dara-attach" aria-label={isData ? "添加数据表" : "添加附件"}
          title={isData ? "添加数据表" : "添加附件"} aria-expanded={menu === "attachments"} onClick={() => toggle("attachments")}><Plus /></button>
      </div></>}
      {!isDara && <div className="dara-menu-anchor" data-dara-menu>
        <button type="button" className="dara-chip dara-mode-trigger" aria-label={`模式：${modes[mode]}`} aria-expanded={menu === "mode"}
          onClick={() => toggle("mode")}><ModeIcon /><span>{mode === "chat" ? "对话" : "工作任务"}</span><ChevronDown /></button>
        {menu === "mode" && <div className="dara-popover dara-popover-up dara-choice-menu" role="group" aria-label="对话模式">
          {(Object.keys(modes) as Mode[]).map(id => {
            const Icon = modeIcons[id];
            return <button type="button" key={id} aria-pressed={mode === id} onClick={() => { setMode(id); if (id !== "chat") setSkill(undefined); setMenu(null); }}>
              <Icon />{modes[id]}{mode === id && <Check />}
            </button>;
          })}
          <p>工作任务当前仅演示选择</p>
        </div>}
      </div>}
      {!isDara && <div className="dara-menu-anchor" data-dara-menu>
        <button type="button" className="dara-chip dara-project-trigger" aria-label={activeGroup?.name ?? "项目"}
          aria-expanded={menu === "project"} onClick={() => toggle("project")}>
          <Folder /><span>{activeGroup?.name ?? "项目"}</span><ChevronDown />
        </button>
        {menu === "project" && <div className="dara-popover dara-popover-up dara-project-menu" role="group" aria-label="项目">
          <button type="button" onClick={() => openDialog("project")}><Plus />新建项目</button>
          {store.groups.map(item => <button type="button" key={item.id} onClick={() => selectProject(item.id)}><Folder />{item.name}{activeGroup?.id === item.id && <Check />}</button>)}
          {activeGroup && <button type="button" onClick={() => selectProject(undefined)}><X />取消关联</button>}
        </div>}
      </div>}
      {!isDara && <>
        <div className="dara-skill-strip" aria-label="快捷技能">
          {shortcutIds.map(id => {
            const { name, icon: Icon } = skills[id];
            return <button type="button" key={id} className="dara-chip" aria-pressed={skill === id} onClick={() => chooseSkill(id)}>
              <Icon /><span>{name}</span>
            </button>;
          })}
        </div>
        <div className="dara-menu-anchor dara-more-skills" data-dara-menu>
          <button type="button" className="dara-chip" aria-label="更多技能" aria-expanded={menu === "skills"} onClick={() => toggle("skills")}>
            <Puzzle /><span>更多技能</span><ChevronDown />
          </button>
        </div>
      </>}
      <span className="dara-spacer" />
      <div className="dara-menu-anchor" data-dara-menu>
        <button type="button" className="dara-chip dara-answer-style" aria-label={`模型选项：${styles[style]}`} aria-expanded={menu === "style"} onClick={() => toggle("style")}>
          <span>{styles[style]}</span><ChevronDown />
        </button>
        {menu === "style" && <div className="dara-popover dara-popover-up dara-popover-right dara-choice-menu" role="group" aria-label="模型选项">
          {(Object.keys(styles) as ReplyStyle[]).map(item => <button type="button" key={item} aria-pressed={style === item}
            onClick={() => { setStyle(item); setMenu(null); }}>
            {styles[item]}{style === item && <Check />}
          </button>)}
          <p>当前使用本地样例回复</p>
        </div>}
      </div>
      {waiting ? <button type="button" className="dara-send" aria-label="停止回复" title="停止回复" onClick={stop}><Square size={16} fill="currentColor" /></button>
        : <button type="submit" className="dara-send" aria-label="发送" title="发送 · Enter" disabled={!canSend}><ArrowUp size={20} /></button>}
    </div>
    {!isDara && <button type="button" className="dara-chip dara-mobile-data-shortcut" aria-pressed={isData} onClick={() => chooseSkill("data")}>
      <skills.data.icon /><span>数据专家</span>
    </button>}
  </ComposerForm>;

  const projectDialog = dialog === "project" || dialog === "sidebarProject";

  return <div className={`dara-workspace${collapsed ? " dara-collapsed" : ""}${drawer ? " dara-drawer-open" : ""}`}
    data-theme={dark ? "dark" : "light"} data-account={account} data-route={research ? "research" : isDara ? "dara" : id ? "chat" : "home"}>
    {drawer && <button type="button" className="dara-scrim" aria-label="关闭侧栏遮罩" onClick={dismissDrawer} />}
    <div className="dara-sidebar-slot" data-peek={peek}
      onPointerLeave={event => { if (event.pointerType === "mouse") setPeek(undefined); }}
      onBlur={event => { if (!event.currentTarget.contains(event.relatedTarget)) setPeek(undefined); }}>
      {collapsed && <nav className="dara-rail" aria-label="收起的侧栏">
        <button type="button" ref={homeButton} className="dara-icon" aria-label="首页与对话" aria-controls="dara-sidebar"
          aria-expanded={peek === "home"} onPointerEnter={event => { if (event.pointerType === "mouse") setPeek("home"); }}
          onClick={event => {
            const next = event.detail === 0 || peek !== "home";
            setPeek(next ? "home" : undefined);
            if (next && event.detail === 0) window.requestAnimationFrame(() => document.getElementById("dara-sidebar")?.querySelector("a")?.focus());
          }}><Home size={19} /></button>
        <Link to={`/chat/${daraId}`} className="dara-icon" aria-label={store.dara.title}
          onClick={event => { event.preventDefault(); go(`/chat/${daraId}`); }}><DaraOutline /></Link>
        <Link to="/research" className="dara-icon" aria-label="科研" onClick={event => { event.preventDefault(); go("/research"); }}><FlaskConical size={19} /></Link>
        <button type="button" ref={moreButton} className="dara-icon dara-rail-more" aria-label="更多入口" aria-expanded={peek === "more"}
          onPointerEnter={event => { if (event.pointerType === "mouse") setPeek("more"); }}
          onClick={event => {
            const next = event.detail === 0 || peek !== "more";
            setPeek(next ? "more" : undefined);
            if (next && event.detail === 0) window.requestAnimationFrame(() => document.querySelector<HTMLButtonElement>(".dara-rail-menu button")?.focus());
          }}><Ellipsis size={21} /></button>
        {peek === "more" && <div className="dara-popover dara-rail-menu" role="group" aria-label="更多入口">{workspaceActions}</div>}
      </nav>}
    <aside className="dara-sidebar" aria-label="聊天侧栏" id="dara-sidebar">
      <div className="dara-brand-row">
        <Link to="/" onClick={event => { event.preventDefault(); go("/"); }} aria-label="DaraOS 首页"><Wordmark dark={dark} /></Link>
        <div className="dara-brand-actions">
          <button type="button" className="dara-icon" aria-label="搜索对话" aria-expanded={searchOpen} aria-controls="dara-history-search" onClick={() => {
            setSearchOpen(!searchOpen);
            if (searchOpen) setQuery("");
            else window.requestAnimationFrame(() => searchInput.current?.focus());
          }}><Search size={17} /></button>
          <button ref={drawerClose} type="button" className="dara-icon dara-close-drawer" aria-label="关闭侧栏" onClick={dismissDrawer}><X size={20} /></button>
        </div>
      </div>
      <div className="dara-sidebar-actions">
        <button type="button" className="dara-new" title="新对话 · Ctrl+Shift+K" onClick={startNew}>
          <Plus size={20} /><span>新对话</span>
        </button>
        <Link to={`/chat/${daraId}`} className="dara-companion-link" aria-current={isDara ? "page" : undefined}
          title={store.dara.title} onClick={event => { event.preventDefault(); go(`/chat/${daraId}`); }}>
          <DaraOutline /><span>{store.dara.title}</span>
        </Link>
      </div>
      {searchOpen && <input ref={searchInput} id="dara-history-search" className="dara-sidebar-search" type="search"
        aria-label="搜索普通会话标题" placeholder="搜索普通会话标题" value={query} onChange={event => setQuery(event.target.value)} />}
      <div className="dara-sidebar-scroll">
        <Link to="/research" className="dara-project-row dara-research-link" aria-current={research ? "page" : undefined}
          onClick={event => { event.preventDefault(); go("/research"); }}><FlaskConical size={16} />科研</Link>
        <button type="button" className="dara-project-row dara-skill-directory-link"
          onClick={() => { setMenu(null); setDirectory(true); }}><Puzzle size={16} />插件 · 技能 · 伙伴</button>
        <section className="dara-project-section" aria-label="项目">
          <div className="dara-project-header">
            <button type="button" aria-expanded={projectListOpen} aria-controls="dara-sidebar-projects"
              onClick={() => setProjectListOpen(!projectListOpen)}><ChevronDown size={15} />项目</button>
            <IconButton label="新建项目" run={() => openDialog("sidebarProject")}><Plus size={17} /></IconButton>
          </div>
          <div hidden={!projectListOpen} id="dara-sidebar-projects">
            {store.groups.map(item => <button type="button" className="dara-project-row" key={item.id}
              aria-pressed={item.id === sidebarGroup} title={item.name}
              onClick={() => setSidebarGroup(item.id === sidebarGroup ? undefined : item.id)}>
              <Folder size={15} /><span>{item.name}</span>
            </button>)}
          </div>
        </section>
        <nav className="dara-recent" aria-label="最近对话">
          <div className="dara-recent-heading">
            <h2>{sidebarGroup ? "项目对话" : "最近对话"}</h2>
            {sidebarGroup && <button type="button" onClick={() => setSidebarGroup(undefined)}>全部对话</button>}
          </div>
          {!threads.length && (phrase || sidebarGroup) && <p className="dara-sidebar-empty">没有匹配的对话</p>}
          {threads.map(chat => <Link key={chat.id} to={`/chat/${chat.id}`} aria-current={thread?.id === chat.id ? "page" : undefined}
            title={chat.title} onClick={event => { event.preventDefault(); go(`/chat/${chat.id}`); }}>
            <MessageSquare size={16} /><span>{chat.title}</span>
          </Link>)}
        </nav>
      </div>
      <div className="dara-sidebar-footer" data-dara-menu>
        <button type="button" className="dara-more" aria-label="更多入口" aria-expanded={menu === "workspace"} onClick={() => toggle("workspace")}><Ellipsis size={19} /><span>更多</span></button>
        {menu === "workspace" && <div className="dara-popover dara-popover-up" role="group" aria-label="更多入口">
          {workspaceActions}
        </div>}
        <AccountMenu {...accountControls} open={menu === "account"} toggle={() => toggle("account")}
          onSettings={openSettings} changeAppearance={appearance => updateProfile({ appearance })} />
      </div>
    </aside>
    </div>
    <main className="dara-main" inert={drawer}>
      <header className="dara-topbar">
        <div className="dara-topbar-group">
          <button ref={drawerOpener} type="button" className="dara-icon dara-mobile-opener" aria-label="打开侧栏" aria-controls="dara-sidebar" aria-expanded={drawer} onClick={() => setDrawer(true)}><Menu size={22} /></button>
          <button type="button" className="dara-icon dara-desktop-sidebar-toggle" aria-label={collapsed ? "展开侧栏" : "收起侧栏"}
            aria-controls="dara-sidebar" aria-expanded={!collapsed} onClick={() => { setCollapsed(!collapsed); setPeek(undefined); }}>
            {collapsed ? <PanelLeftOpen size={19} /> : <PanelLeftClose size={19} />}
          </button>
          {research ? <ResearchNav /> : <>
            {!thread && <span className="dara-mobile-wordmark"><Wordmark dark={dark} /></span>}
            <div className={`dara-heading-title${thread ? "" : " dara-home-title"}`}>{thread?.title ?? "对话"}</div>
          </>}
        </div>
        <div className="dara-topbar-group">
          {research && <Link to="/" className="dara-back-chat" onClick={event => { event.preventDefault(); go("/"); }}>返回聊天</Link>}
          {thread && !isDara && <div className="dara-menu-anchor" data-dara-menu>
            <button type="button" className="dara-icon" aria-label="会话选项" title="会话选项" aria-expanded={menu === "thread"} onClick={() => toggle("thread")}><Ellipsis /></button>
            {menu === "thread" && <div className="dara-popover dara-popover-right" role="group" aria-label="会话选项">
              <button type="button" onClick={() => openDialog("rename")}><PenLine />重命名</button>
              <button type="button" className="dara-danger-text" onClick={() => openDialog("delete")}><Trash2 />删除对话</button>
            </div>}
          </div>}
          <IconButton label={dark ? "切换浅色" : "切换深色"} run={() => updateProfile({ appearance: dark ? "light" : "dark" })}>
            {dark ? <Sun size={19} /> : <Moon size={19} />}
          </IconButton>
        </div>
      </header>
      {saveFailed && !settings && <div className="dara-save-warning" role="alert">
        <span>这次更改尚未保存，刷新可能丢失。</span>
        <button type="button" onClick={retrySave}>重试保存</button>
      </div>}
      {research ? <ResearchPage account={account} /> : thread ? <>
        {isDara && <DaraProfile name={store.dara.title} compact={thread.turns.length > 0}
          rename={title => setStore(current => updateChat(current, daraId, chat => ({ ...chat, title })))} />}
        {thread.turns.length > 0 && <div className="dara-log" ref={log} onScroll={event => {
          const el = event.currentTarget;
          follow.current = el.scrollHeight - el.scrollTop - el.clientHeight < 100;
        }}>
          <div className="dara-thread" aria-label="对话消息">
            <p className="dara-date">{dates.format(thread.updated)}</p>
            {thread.turns.map(turn => <section key={turn.id} className="dara-turn">
              <div className="dara-user-message">
                {turn.replyTo && <button type="button" className="dara-reply-quote" title={turn.replyTo.excerpt}
                  onClick={() => document.getElementById(`dara-answer-${turn.replyTo?.turnId}`)?.focus()}>
                  回复 {store.dara.title} · {turn.replyTo.excerpt}
                </button>}
                {turn.question && <p>{turn.question}</p>}
                {turn.skill && <span className="dara-user-file">{skills[turn.skill].name} · 本地选择</span>}
                {turn.data && <span className="dara-user-file">{turn.data.name} · {turn.data.kind === "demo" ? "内置合成" : "未分析"}</span>}
                {turn.mode && turn.mode !== "chat" && <span className="dara-user-file">{modes[turn.mode]} · 演示</span>}
                {turn.files.map(file => <span className="dara-user-file" key={file.id}><Paperclip size={14} />{file.name}</span>)}
              </div>
              <div className="dara-assistant">
                <div className="dara-assistant-mark" aria-hidden="true"><Sparkles size={17} /></div>
                <div className="dara-answer" id={`dara-answer-${turn.id}`} tabIndex={-1}>
                  <strong>{isDara ? store.dara.title : "DaraOS"}</strong>
                  {turn.status === "pending" ? (turn.data?.kind === "demo" ? <DataProgress key={turn.readyAt} readyAt={turn.readyAt} />
                    : <div className="dara-thinking" role="status"><i /><i /><i /><span>正在回复</span></div>) :
                    turn.status === "stopped" ? <p className="dara-stopped">已停止回复</p> : <p>{turn.answer}</p>}
                  {turn.status === "ready" && turn.data?.kind === "demo" && <DataArtifactLinks open={setArtifact} />}
                  {turn.status !== "pending" && <div className="dara-answer-actions">
                    {turn.answer && turn.status === "ready" && <IconButton label="复制回复" run={() => { void copy(turn.answer ?? ""); }}><Copy size={16} /></IconButton>}
                    <button type="button" className="dara-icon" title="重新生成" aria-label="重新生成" disabled={!!waiting} onClick={() => retry(turn)}><RotateCcw size={16} /></button>
                  </div>}
                </div>
                {isDara && turn.status === "ready" && turn.answer && <MessageActions value={turn.reaction}
                  onReact={reaction => setStore(current => updateChat(current, daraId, chat => ({
                    ...chat, turns: chat.turns.map(item => item.id === turn.id ? { ...item, reaction } : item),
                  })))}
                  onReply={() => {
                    changeDraft({ replyTo: { turnId: turn.id, excerpt: (turn.answer ?? "").replace(/\s+/g, " ").slice(0, 140) } });
                    editor.current?.focus();
                  }} />}
              </div>
            </section>)}
          </div>
        </div>}
        <div className="dara-thread-composer">{composer}</div>
      </> : <div className="dara-home">
        <div className="dara-home-inner">
          {id && ready && <p className="dara-error">这段对话在此浏览器中不可用。你可以开始新对话。</p>}
          <h1>今天想聊些什么？</h1>
          {composer}
          <div className="dara-starters" aria-label="试试这样问">
            {starters.map(item => {
              const Icon = { idea: Lightbulb, write: PenLine, steps: BookOpen }[item.icon];
              return <button type="button" key={item.label} onClick={() => { changeDraft({ text: item.prompt }); editor.current?.focus(); }}>
                <Icon size={16} /><span>{item.label}</span>
              </button>;
            })}
          </div>
        </div>
      </div>}
    </main>
    {announcement && <div className="dara-toast" role="status">{announcement}<IconButton label="关闭消息" run={() => setAnnouncement("")}><X size={16} /></IconButton></div>}
    {dialog && <Dialog title={projectDialog ? "新建项目" : dialog === "rename" ? "重命名对话" : "删除对话"} close={() => setDialog(null)}>
      <form className="dara-dialog-form" onSubmit={applyDialog}>
        {dialog === "delete" ? <p>删除「{thread?.title}」会同时移除此浏览器内的聊天记录。</p> :
          <label>{projectDialog ? "项目名称" : "对话名称"}<input autoFocus value={formValue} maxLength={80} onChange={event => setFormValue(event.target.value)} /></label>}
        <footer><button type="button" className="dara-secondary" onClick={() => setDialog(null)}>取消</button>
          <button type="submit" disabled={dialog !== "delete" && !formValue.trim()} className={dialog === "delete" ? "dara-danger" : "dara-primary"}>
            {projectDialog ? "创建" : dialog === "rename" ? "保存" : "删除"}
          </button></footer>
      </form>
    </Dialog>}
    {settings && <SettingsPanel {...accountControls} section={settings} setSection={setSettings}
      close={() => setSettings(undefined)} update={updateProfile} saveFailed={saveFailed} retrySave={retrySave} />}
    {directory && <SkillDirectory close={() => setDirectory(false)} manage={() => openSettings("skills")} choose={chooseSkill} />}
    {artifact && <DataArtifactPreview artifact={artifact} close={() => setArtifact(undefined)} />}
  </div>;
}
