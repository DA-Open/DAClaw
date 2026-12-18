import { lazy, Suspense, useCallback, useEffect, useLayoutEffect, useMemo, useRef, useState } from "react";
import type { FormEvent } from "react";
import { Link, useLocation, useNavigate } from "react-router-dom";
import { ArrowUp, Bell, CalendarCheck, CircleAlert, Clock3, FlaskConical, Folder, Home, Menu, MessageSquare, Moon, PanelLeftClose, PanelLeftOpen, Plus, Puzzle, Settings, ShieldAlert, Sparkles, Sun, X } from "lucide-react";
import ResearchPage, { ResearchNav } from "../pages/ResearchPage";
import { DaraOutline, DaraProfile, Dialog, Wordmark } from "./components";
import { HarnessMessageInputs } from "./HarnessMessageInputs";
import { HarnessArtifacts } from "./HarnessArtifacts";
import { AttachmentMenu, ComposerPopover, SelectedAttachments, SkillList } from "./HarnessComposerMenus";
import { ConfirmTextQuote, SaveTextQuote, TextQuotePreview } from "./HarnessTextQuote";
import { countMessageCharacters, readTextQuote, textQuoteLimit, textQuoteMessage } from "./harnessTextQuoteData";
import type { TextQuote } from "./harnessTextQuoteData";
import { ComposerForm } from "./ComposerForm";
import type { ComposerMenu } from "./HarnessComposerMenus";
import { acceptsAttachment, attachmentFormats, composerSkills, sourceKindFor } from "./harnessComposer";
import type { ComposerSkill, ComposerSkillId, HarnessSkill, SourceKind } from "./harnessComposer";
import { HarnessAccountAvatar } from "./HarnessAccountAvatar";
import { HarnessReminder } from "./HarnessReminder";
import { HarnessSettings } from "./HarnessSettings";
import { FeishuSendDialog, FeishuSendHistory } from "./HarnessFeishuSend";
import { createFeishuPreview, explicitFeishuText, useFeishuHistory, type FeishuDraft } from "./feishuChatSendApi";
import { HarnessLocalFolderProject } from "./HarnessLocalFolderProject";
import type { LocalFolderProject } from "./harnessDeviceApi";
import { useHarnessLocalSession } from "./useHarnessLocalSession";
import { useRecentLocalFolders } from "./useRecentLocalFolders";
import { localFolderPage } from "./harnessLocalFolderTreeApi";
import { HarnessAttentionPage } from "./HarnessAttentionPage";
import { HarnessScheduledTasks } from "./HarnessScheduledTasks";
import { HarnessTaskPanel } from "./HarnessTaskPanel";
import { readHarnessCapabilities } from "./harnessCapabilities";
import { hasWorkspaceContext, withoutWorkspaceContent } from "./harnessWorkspaceProjection";
import { LocalEvidenceComposer, WorkspaceComposer, WorkspaceMessageDetails } from "./HarnessWorkspaceEvidence";
import { useProjectLocalFolder } from "./useLocalEvidenceFolder";
import type { WorkspaceBinding, WorkspaceWaitReceipt } from "./workspaceEvidenceApi";
import { HarnessMessageRecovery } from "./HarnessMessageRecovery";
import { HarnessSearchTrace } from "./HarnessSearchTrace";
import { DownloadFormula } from "./HarnessFormulaCopy";
import { HarnessProjectFiles } from "./HarnessProjectFiles";
import { HarnessProjectMenu, HarnessProjectSettings } from "./HarnessProjectMenu";
import { HarnessLocalFolderDiscovery, type DiscoveryHandoff } from "./HarnessLocalFolderDiscovery";
import { HarnessOrderRefundAnalysis } from "./HarnessOrderRefundAnalysis";
import { HarnessRecentMenu } from "./HarnessRecentMenu";
import { copyConversationTitle, copyPrivateConversationLink, copyRecentConversationText, exportRecentConversationMarkdown } from "./harnessConversationActions";
import { MessageActions } from "./MessageActions";
import { AdviceButton } from "./HarnessPersonalAdvice";
import { offersWeatherSchedule } from "./harnessWeather";
import { convPath, HarnessClient, HarnessError, key, pathId, rememberSession, sessionToken } from "./harnessClient";
import type { Conversation, Flow, Me, Message, Page, Project, Source, Timeline, UploadedAttachment } from "./harnessClient";
import { desktopBridge } from "./desktopSession";
import { messageAnchor, daraMessagePath, useHistoricalMessage } from "./historyAnchor";
import "./workspace.css";
import "./data-expert.css";
import "./harness-workspace.css";

const HarnessAnswerMarkdown = lazy(() => import("./HarnessAnswerMarkdown"));

type Session = { client: HarnessClient; id: string; me: Me };
type WorkspaceEntry = { panel: "skills" | "settings" | "projects" | "watches" | "scheduled"; projectId?: string };
type SourceChoice = { file: File; label: string } |
  { sourceId: string; label: string; revision?: number; requireLegacyRevisionCheck?: boolean };
type SourceSelection = SourceChoice & { id: string; foreground?: boolean; uploaded?: UploadedAttachment & { cid: string }; error?: string };
type SendReceipt = { messageId?: string; workflowId?: string };
type OutgoingMessage = {
  request: string;
  draft: string;
  visit: number;
  cid?: string;
  text: string;
  status: "sending" | "accepted" | "failed";
  after?: number;
  receipt?: SendReceipt;
};
type SendRetry = { request: string; draft: string; cid?: string; creationUncertain?: boolean };

function replacesOutgoing(item: OutgoingMessage, message: Message) {
  if (message.kind !== "user") return false;
  if (item.receipt?.messageId) return message.id === item.receipt.messageId;
  return Boolean(item.receipt?.workflowId && message.workflow_id === item.receipt.workflowId);
}
type QuoteAttempt = { cid: string; payload: string; request: string };
type QuoteDraft = { scope: string; file: TextQuote; dialog?: "send" | "save"; attempt?: QuoteAttempt };
type DataReuseCandidate = { message_id: string; inputs: { name: string; revision?: number }[]; expected_revisions?: Record<string, number> };
type DataReuseChoice = { draft: string; question: string; items: DataReuseCandidate[]; message?: string };
type RecentDecision = { action: "rename" | "delete"; conversation: Conversation };
const statuses: Record<string, string> = {
  queued: "已排队", running: "正在运行", waiting: "等待处理", cancelling: "正在取消", cancelled: "已取消", failed: "任务失败", succeeded: "已完成", unavailable: "内容不可用",
};
const dataFailures = {
  verification_failed: { title: "结果未通过核验", next: "请核对源表和本次要求，再尝试运行。", icon: ShieldAlert },
  model_error: { title: "模型执行出错", next: "可以稍后重试。若反复出现，请检查模型连接。", icon: CircleAlert },
  budget_exhausted: { title: "本次运行已达到预算上限", next: "可以缩小数据范围或拆分要求，再发起任务。", icon: Clock3 },
} satisfies Record<NonNullable<Message["failure_code"]>, { title: string; next: string; icon: typeof CircleAlert }>;
const messagePath = (id: string) => convPath(id) + "/messages";
const appearanceKey = (id: string) => "daraos-harness-theme:" + id;
const draftsKey = (id: string) => "daraos-harness-drafts:" + id;
const selectedConversation = (id: string | undefined, dara: Conversation | undefined) => id === "dara" ? dara?.id : id;
const conversationHref = (value: Conversation) => "/chat/" + (value.kind === "dara" ? "dara" : pathId(value.id));

function readTheme(id: string) {
  try { return localStorage.getItem(appearanceKey(id)) === "dark"; }
  catch { return false; }
}

function readDrafts(id: string): Record<string, string> {
  try {
    const value = JSON.parse(sessionStorage.getItem(draftsKey(id)) ?? "{}") as Record<string, unknown>;
    return Object.fromEntries(Object.entries(value).filter(([, draft]) =>
      typeof draft === "string" && draft.length <= 8000).slice(-40)) as Record<string, string>;
  } catch {
    return {};
  }
}

export function HarnessWorkspace({ id, research, workspaceEntry }: { id?: string; research: boolean; workspaceEntry?: WorkspaceEntry }) {
  const [session, setSession] = useState<Session>();
  const [token, setToken] = useState("");
  const [feishuLogin, setFeishuLogin] = useState(false);
  const [desktopLogin, setDesktopLogin] = useState(false);
  const [sharedLogin, setSharedLogin] = useState(false);
  const [waiting, setWaiting] = useState(false);
  const [advancedLogin, setAdvancedLogin] = useState(false);
  const [canRememberDesktop, setCanRememberDesktop] = useState(false);
  const [rememberDesktop, setRememberDesktop] = useState(false);
  const [pairingAvailable, setPairingAvailable] = useState(false);
  const [usePairing, setUsePairing] = useState(() => new URLSearchParams(window.location.search).get("connect") === "personal");
  const [busy, setBusy] = useState(true);
  const [error, setError] = useState("");
  const navigate = useNavigate();

  const connect = useCallback(async (value: string, signal?: AbortSignal, desktopIntent?: boolean) => {
    setBusy(true);
    setError("");
    const client = new HarnessClient(value);
    try {
      const [identity, me] = await Promise.all([
        client.get<{ account_id: string }>("/me/session", signal), client.get<Me>("/me", signal),
      ]);
      if (signal?.aborted) return;
      if (desktopIntent !== undefined && desktopBridge?.credentialIsolation
          && !await desktopBridge.login(value, desktopIntent)) {
        throw new Error("无法核验此桌面所配置的账号。一个桌面配置仅连接一个账号，更换账号请使用对应配置重启。");
      }
      if (signal?.aborted) return;
      rememberSession(value);
      setSession({ client, id: identity.account_id, me });
      setToken("");
    } catch (problem) {
      if (!signal?.aborted) {
        if (problem instanceof HarnessError && problem.status === 401) rememberSession("");
        setError(problem instanceof Error ? problem.message : "无法访问 Harness 服务。");
      }
    } finally {
      if (!signal?.aborted) setBusy(false);
    }
  }, []);

  useEffect(() => {
    const abort = new AbortController();
    async function restore() {
      const client = new HarnessClient("");
      const login = await client.feishuLogin(abort.signal).catch(() => undefined);
      if (abort.signal.aborted) return;
      if (login?.site && !desktopBridge && /^http:\/\/127\.0\.0\.1:\d+$/.test(login.site)) {
        window.location.replace(login.site);
        return;
      }
      setFeishuLogin(Boolean(login?.enabled));
      setSharedLogin(Boolean(login?.shared));
      if (login?.shared) {
        rememberSession("");
        if (login.remembered) await connect("", abort.signal);
        else {
          if (new URLSearchParams(window.location.search).get("login")) setError("飞书登录未完成，请重试。");
          setBusy(false);
        }
        return;
      }
      if (login?.desktop && desktopBridge?.managedLocal) {
        setDesktopLogin(true);
        rememberSession("");
        if (login.remembered) await connect("", abort.signal);
        else setBusy(false);
        return;
      }
      let restored = sessionToken();
      if (desktopBridge?.credentialIsolation) {
        const capabilities = await desktopBridge.capabilities().catch(() => undefined);
        if (abort.signal.aborted) return;
        setCanRememberDesktop(Boolean(capabilities?.remember));
        if (!restored) restored = await desktopBridge.restore().catch(() => null) ?? "";
        if (abort.signal.aborted) return;
      }
      if (restored) { await connect(restored, abort.signal); return; }
      if (login?.remembered) { await connect("", abort.signal); return; }
      const issue = new URLSearchParams(window.location.search).get("login");
      if (issue) {
        setError(issue === "expired" ? "登录请求已过期，请重新使用飞书登录。" : issue === "cancelled" ? "已取消飞书授权。" : "未能验证飞书身份，请重试或联系应用管理员。");
        setBusy(false);
        return;
      }
      void new HarnessClient("").browserSession(abort.signal).then(value => {
        if (abort.signal.aborted) return;
        setPairingAvailable(Boolean(value.pairing));
        if (value.remembered) void connect("", abort.signal);
        else setBusy(false);
      }).catch(() => { if (!abort.signal.aborted) setBusy(false); });
    }
    void restore();
    return () => abort.abort();
  }, [connect]);

  useEffect(() => {
    if (!waiting) return;
    const abort = new AbortController();
    const client = new HarnessClient("");
    const deadline = Date.now() + 300_000;
    let timer: number;
    async function poll() {
      const status = await client.feishuLogin(abort.signal).catch(() => undefined);
      if (abort.signal.aborted) return;
      if (status?.desktop && status.remembered) {
        setWaiting(false);
        await connect("");
      } else if (Date.now() >= deadline) {
        setWaiting(false);
        setError("登录请求已过期，请重试。");
      } else timer = window.setTimeout(poll, 1600);
    }
    void poll();
    return () => { abort.abort(); window.clearTimeout(timer); };
  }, [waiting, connect]);

  async function startDesktopLogin() {
    setBusy(true);
    setError("");
    try {
      await new HarnessClient("").write("/auth/feishu/start", "POST");
      setWaiting(true);
    } catch (problem) {
      setError(problem instanceof Error ? problem.message : "无法启动登录，请检查网页服务。");
    } finally {
      setBusy(false);
    }
  }

  async function pair(code: string) {
    setBusy(true);
    setError("");
    try {
      await new HarnessClient("").write("/me/browser-pairing", "POST", { code });
      await connect("");
      if (new URLSearchParams(window.location.search).get("connect") === "personal") navigate("/", { replace: true });
    } catch (problem) {
      setError(problem instanceof Error ? problem.message : "暂时无法连接本人账号。");
      setBusy(false);
    }
  }

  if (session) return <SignedWorkspace key={session.id} feishuLogin={feishuLogin} id={id} research={research} workspaceEntry={workspaceEntry} session={session} onMe={me => setSession({ ...session, me })}
    signOut={async () => {
      if (feishuLogin) await session.client.write("/auth/feishu/logout", "POST");
      if (desktopBridge?.credentialIsolation) await desktopBridge.forget();
      await session.client.clearBrowserSession();
      rememberSession("");
      setSession(undefined);
      setUsePairing(false);
      setRememberDesktop(false);
      navigate("/", { replace: true });
      void new HarnessClient("").browserSession().then(value => {
        setPairingAvailable(Boolean(value.pairing));
      }).catch(() => {});
    }} />;

  const pairing = pairingAvailable && usePairing;
  return <main className="dara-workspace dara-harness-login" data-theme="light">
    <form onSubmit={event => {
      event.preventDefault();
      const value = token.trim();
      if (value) void (pairing ? pair(value) : connect(value, undefined, rememberDesktop));
    }} autoComplete="off">
      <Wordmark dark={false} />
      <h1>{feishuLogin ? "登录 DaraOS" : "连接 DaraOS"}</h1>
      {desktopLogin && <>
        <p>{waiting ? "请在浏览器确认登录，完成后会自动进入。" : "使用网页版的飞书账号，继续已有对话和项目。"}</p>
        <button type="button" className="dara-primary" disabled={busy} onClick={() => void startDesktopLogin()}>
          {waiting ? "重新打开浏览器" : "使用飞书登录"}
        </button>
      </>}
      {feishuLogin && !desktopLogin && <>
        <button type="button" className="dara-primary" disabled={busy} onClick={() => {
          rememberSession("");
          window.location.assign("/api/harness/auth/feishu/start");
        }}>使用飞书登录</button>
        {!sharedLogin && <button type="button" className="dara-secondary" aria-expanded={advancedLogin} onClick={() => setAdvancedLogin(!advancedLogin)}>其他登录方式</button>}
      </>}
      {(!feishuLogin || advancedLogin) && <>
      <label>{pairing ? "本人配对码" : "Harness 访问令牌"}<input type="password" autoComplete="off" value={token} required
        onChange={event => setToken(event.target.value)} disabled={busy} /></label>
      {canRememberDesktop && !pairing && <label className="dara-desktop-remember">
        <input type="checkbox" checked={rememberDesktop} disabled={busy}
          onChange={event => setRememberDesktop(event.target.checked)} />
        在此桌面保持登录
      </label>}
      {pairing && <p>在已连接的本人网页打开「设置 → 个人信息」生成 8 位配对码。连接后，这个浏览器会记住你的本人账号。</p>}
      <button type="submit" className="dara-primary" disabled={busy || !token.trim()}>
        {busy ? "正在连接…" : pairing ? "连接本人账号" : "连接"}
      </button>
      {pairingAvailable && <button type="button" className="dara-secondary" disabled={busy} onClick={() => {
        setUsePairing(!pairing);
        setToken("");
        setError("");
      }}>{pairing ? "使用访问令牌" : "使用本人账号"}</button>}
      </>}
      {error && <p role="alert">{error}</p>}
      {error && sessionToken() && <button type="button" className="dara-secondary"
        disabled={busy} onClick={() => void connect(sessionToken())}>重试连接</button>}
    </form>
  </main>;
}

function SignedWorkspace({ id, research, workspaceEntry, session, onMe, signOut, feishuLogin }: {
  feishuLogin: boolean;
  id?: string; research: boolean; workspaceEntry?: WorkspaceEntry; session: Session; onMe: (me: Me) => void; signOut: () => Promise<void>;
}) {
  const { client, me } = session;
  const navigate = useNavigate();
  const location = useLocation();
  const [dark, setDark] = useState(() => readTheme(session.id));
  const [collapsed, setCollapsed] = useState(false);
  const [drawer, setDrawer] = useState(false);
  const [peek, setPeek] = useState<"home">();
  const [settings, setSettings] = useState(false);
  const [showDevicesFirst, setShowDevicesFirst] = useState(false);
  const [taskDetails, setTaskDetails] = useState<{ id: string; failureTitle?: string }>();
  const [projectSettings, setProjectSettings] = useState<Project>();
  const [recentMenu, setRecentMenu] = useState<string>();
  const [recentDecision, setRecentDecision] = useState<RecentDecision>();
  const [recentName, setRecentName] = useState("");
  const [recentActionError, setRecentActionError] = useState("");
  const [recentActionBusy, setRecentActionBusy] = useState(false);
  const visitedRecent = useRef<string | undefined>(undefined);
  const [fileProject, setFileProject] = useState<Project & { showDevices?: boolean }>();
  const [searchOpen, setSearchOpen] = useState(false);
  const [searchText, setSearchText] = useState("");
  const [hits, setHits] = useState<Page<{user: Message; reply: Message}>>();
  const [searched, setSearched] = useState("");
  const [dara, setDara] = useState<Conversation>();
  const [clearDecision, setClearDecision] = useState<{ cid: string; visit: number; error?: string }>();
  const [clearingDara, setClearingDara] = useState<string>();
  const [daraHistoryVersion, setDaraHistoryVersion] = useState(0);
  const [clearedDara, setClearedDara] = useState<string>();
  const clearRequest = useRef<string>(undefined);
  const daraReadVersion = useRef(0);
  const [recent, setRecent] = useState<Page<Conversation>>({ items: [] });
  const [projects, setProjects] = useState<Page<Project>>({ items: [] });
  const [project, setProject] = useState<string>();
  const [projectName, setProjectName] = useState<string>();
  const [projectEntryOpen, setProjectEntryOpen] = useState(false);
  const [conversation, setConversation] = useState<Conversation>();
  const [timeline, setTimeline] = useState<Timeline>({ items: [] });
  const [historyLimit, setHistoryLimit] = useState({ id: "", pages: 1 });
  const [connectionIssue, setConnectionIssue] = useState("");
  const [navigationIssue, setNavigationIssue] = useState("");
  const [navigationAttempt, setNavigationAttempt] = useState(0);
  const [flows, setFlows] = useState<Record<string, Flow>>({});
  const [restartingWorkflow, setRestartingWorkflow] = useState<string>();
  const [settingsError, setError] = useState("");
  const [drafts, setDrafts] = useState(() => readDrafts(session.id));
  const [skillId, setSkillId] = useState<ComposerSkillId | undefined>(() => new URLSearchParams(location.search).get("skill") === "data" ? "data_expert" : undefined);
  const [legacyPartnerName, setLegacyPartnerName] = useState(() => {
    try { return localStorage.getItem("dara-partner:" + session.id) || ""; } catch { return ""; }
  });
  const [directory, setDirectory] = useState(false);
  const directoryOpen = directory || workspaceEntry?.panel === "skills";
  const [composerMenu, setComposerMenu] = useState<ComposerMenu>();
  const closeComposerMenu = useCallback(() => setComposerMenu(undefined), []);
  const projectEntryId = workspaceEntry?.panel === "projects" ? workspaceEntry.projectId : undefined;
  const [entryProject, setEntryProject] = useState<Project>();
  const [entryProjectError, setEntryProjectError] = useState<{ id: string; message: string }>();
  const [catalogRetry, setCatalogRetry] = useState(0);
  const [catalog, setCatalog] = useState<HarnessSkill[]>();
  const [capabilities, setCapabilities] = useState(readHarnessCapabilities);
  const [feishuChatEnabled, setFeishuChatEnabled] = useState(false);
  const localSession = useHarnessLocalSession(client, capabilities.local_session === 1);
  const localConnection = capabilities.local_session === 1 ? localSession.state?.status === "connected" : undefined;
  const canOpenLocalProject = capabilities.local_folder_projects === 1 && capabilities.local_session === 1;
  const localFolderTree = capabilities.local_folder_tree === 1 && capabilities.local_session === 1;
  const [localVisits, setLocalVisits] = useState(0);
  const updateLocalVisits = useCallback(() => setLocalVisits(count => count + 1), []);
  const recentLocalProjects = useRecentLocalFolders(client, localFolderTree, localVisits);
  const [accessVersion, setAccessVersion] = useState(0);
  const [tableLimit, setTableLimit] = useState(12);
  const [catalogError, setCatalogError] = useState("");
  useEffect(() => {
    const abort = new AbortController();
    setCatalog(undefined); setCatalogError("");
    void client.get<Page<HarnessSkill> & { max_table_inputs?: number; feishu_chat_sends?: number }
      & NonNullable<Parameters<typeof readHarnessCapabilities>[0]>>("/dialogue/skills", abort.signal).then(value => {
      if (abort.signal.aborted) return;
      setTableLimit(value.max_table_inputs ?? 12);
      setCatalog(value.items);
      setCapabilities(readHarnessCapabilities(value));
      setFeishuChatEnabled(value.feishu_chat_sends === 1);
    })
      .catch(error => { if (!abort.signal.aborted) setCatalogError(String(error)); });
    return () => abort.abort();
  }, [client, catalogRetry]);
  useEffect(() => {
    if (!projectEntryId) return;
    const abort = new AbortController();
    void client.get<Project>("/projects/" + pathId(projectEntryId), abort.signal)
      .then(value => {
        if (abort.signal.aborted) return;
        setEntryProject(value);
        setEntryProjectError(undefined);
      })
      .catch(error => {
        if (!abort.signal.aborted) setEntryProjectError({ id: projectEntryId, message: String(error) });
      });
    return () => abort.abort();
  }, [client, projectEntryId]);
  const [pickerProject, setPickerProject] = useState<string>();
  const [sources, setSources] = useState<Source[]>();
  const [checkedSources, setCheckedSources] = useState<string[]>([]);
  const draftConversation = useRef<{ draft: string; cid?: string } | undefined>(undefined);
  const [sourceError, setSourceError] = useState("");
  const [selections, setSelections] = useState<Partial<Record<SourceKind, SourceSelection[]>>>({});
  const [reminder, setReminder] = useState<Message>();
  const [parent, setParent] = useState<string>();
  const [workspaceInput, setWorkspaceInput] = useState<{ draft: string; binding: WorkspaceBinding }>();
  const [discoveryDraft, setDiscoveryDraft] = useState<{
    project: string; conversation?: string; access: number; value: DiscoveryHandoff;
  }>();
  const [timelineRefresh, setTimelineRefresh] = useState(0);
  const refreshTimeline = useRef<() => void>(undefined);
  const timelineRead = useRef<{ cid: string; stop: () => void }>(undefined);
  const evidenceVisible = useRef(false);
  const [sending, setSending] = useState(false);
  const sendingNow = useRef(false);
  const [outgoing, setOutgoing] = useState<OutgoingMessage[]>([]);
  const failedSends = useRef(new Map<string, SendRetry>());
  const tableInput = useRef<HTMLInputElement>(null);
  const imageInput = useRef<HTMLInputElement>(null);
  const textInput = useRef<HTMLInputElement>(null);
  const [quoteDraft, setQuoteDraft] = useState<QuoteDraft>();
  const [feishuDraft, setFeishuDraft] = useState<FeishuDraft & { scope: string }>();
  const [feishuRefresh, setFeishuRefresh] = useState(0);
  const refreshFeishu = useCallback(() => setFeishuRefresh(current => current + 1), []);
  const feishuRequest = useRef<AbortController>(undefined);
  const feishuRetry = useRef<{ scope: string; text: string; key: string }>(undefined);
  const [readingQuote, setReadingQuote] = useState<string>();
  const quoteRead = useRef(0);
  const quoteScopeRef = useRef<string>(undefined);
  const quoteSend = useRef<AbortController>(undefined);
  const editor = useRef<HTMLTextAreaElement>(null);
  const log = useRef<HTMLDivElement>(null);
  const anchorNode = useRef<HTMLElement>(null);
  const follow = useRef(true);
  const [reuseChoice, setReuseChoice] = useState<DataReuseChoice>();
  const seenCursor = useRef<string | undefined>(undefined);
  const currentConversation = selectedConversation(id, dara);
  const anchor = messageAnchor(location.pathname, location.search);
  const historical = useHistoricalMessage(client, currentConversation, anchor,
    currentConversation && currentConversation === dara?.id ? daraHistoryVersion : 0);
  const waitingForDara = id === "dara" && !currentConversation;
  const daraPage = id === "dara" && dara?.kind === "dara" && !research && !workspaceEntry;
  const clearingCurrent = clearingDara !== undefined && clearingDara === currentConversation;
  const active = anchor ? historical.conversation : conversation?.id === currentConversation ? conversation : undefined;
  const maxPages = currentConversation === historyLimit.id ? historyLimit.pages : 1;
  const activeProject = id ? active?.project_id : project;
  const reconciliationEnabled = capabilities.order_refund_reconciliation === 1 && capabilities.local_order_refund_intake === 1;
  const handoffDraft = discoveryDraft?.project === activeProject && discoveryDraft?.access === accessVersion &&
    discoveryDraft?.conversation === currentConversation && localConnection === true ? discoveryDraft?.value : undefined;
  const evidencePaths = handoffDraft?.kind === "evidence" ? handoffDraft.paths : undefined;
  const projectFolder = useProjectLocalFolder(client, activeProject, localConnection === true &&
    (localFolderTree || capabilities.local_workspace_snapshots === 1 || capabilities.local_workspace_wait_resume === 1), accessVersion);
  const localEvidenceFolder = projectFolder?.status === "available";
  const canSaveInLocalFolder = localFolderTree && localEvidenceFolder && projectFolder.can_request_write === true;
  const draftKey = id ? "chat:" + id : "new:" + (project ?? "");
  const showFeishuHistory = feishuChatEnabled && !anchor && (!id || !!active);
  const canOpenFeishu = showFeishuHistory && !clearingCurrent;
  const visibleFeishuDraft = canOpenFeishu && feishuDraft?.scope === draftKey ? feishuDraft : undefined;
  const feishuHistory = useFeishuHistory(client, showFeishuHistory ? active?.id : undefined, feishuRefresh,
    active?.kind === "dara" ? daraHistoryVersion : 0);
  const workspaceBinding = capabilities.workspace_wait === 1 && workspaceInput?.draft === draftKey &&
    workspaceInput.binding.project_id === activeProject ? workspaceInput.binding : undefined;
  const text = drafts[draftKey] ?? "";
  const [visiting, setVisiting] = useState({ locationKey: location.key, visit: 0 });
  const visit = visiting.locationKey === location.key ? visiting.visit : visiting.visit + 1;
  if (visit !== visiting.visit) setVisiting({ locationKey: location.key, visit });
  const visibleClear = daraPage && clearDecision?.cid === dara?.id && clearDecision?.visit === visit ? clearDecision : undefined;
  const currentDraft = useRef(draftKey);
  const currentVisit = useRef(visit);
  const partnerName = legacyPartnerName && (!dara || dara.title === "你的 Dara")
    ? legacyPartnerName : dara?.title || "Dara";
  const skills = useMemo(() => composerSkills(catalog), [catalog]);
  const preferredTable = skills.find(skill => skill.enabled && sourceKindFor(skill.id) === "table");
  const canAddImage = skills.some(skill => skill.id === "image_read" && skill.enabled);
  const selectedSkill = skills.find(skill => skill.id === skillId);
  const sourceKind = sourceKindFor(skillId);
  const selection = sourceKind ? selections[sourceKind] : undefined;
  const shownTimeline = anchor ? historical.result : timeline;
  const items = useMemo(() => active ? shownTimeline?.items ?? [] : [], [active, shownTimeline?.items]);
  const visibleOutgoing = outgoing.filter(item => item.cid === currentConversation && Boolean(item.cid) ||
    item.draft === draftKey && (!item.cid || !currentConversation) &&
    (item.status !== "accepted" || item.visit === visit));
  const unreconciled = visibleOutgoing.filter(item => !items.some(message => replacesOutgoing(item, message)) &&
    (item.status !== "failed" || drafts[item.draft]?.trim() !== item.text));
  // A competing timeline read may already contain the durable row while POST
  // is still waiting for its receipt. Hold new user rows and their replies
  // until the receipt tells us which one belongs to the pending bubble.
  const heldUsers = new Set(anchor ? [] : items.filter(item => item.kind === "user" &&
    visibleOutgoing.some(send => send.status === "sending" && send.after !== undefined &&
      item.position > send.after)).map(item => item.id));
  const waitingOnDevice = items.some(item => item.workspace_wait?.status === "waiting_local");
  const hasAttachments = Object.values(selections).some(files => !!files.length);
  const quoteScope = JSON.stringify([draftKey, activeProject, workspaceEntry?.panel, research]);
  const quote = quoteDraft?.scope === quoteScope ? quoteDraft : undefined;
  if (quoteDraft && !quote) setQuoteDraft(undefined);
  if (readingQuote && readingQuote !== quoteScope) setReadingQuote(undefined);
  const conflictingInputs = !!parent || !!skillId || hasAttachments || !!reuseChoice || waitingOnDevice;
  const quoteBlocked = conflictingInputs || !!workspaceBinding || Boolean(id && !active);
  const quoteMessage = quote ? textQuoteMessage(text.trim(), quote.file) : "";
  const quoteTooLong = Boolean(quote && countMessageCharacters(quoteMessage) > textQuoteLimit);
  const workspaceBlocked = sending || conflictingInputs || !!quote;
  const imageOnly = sourceKind === "image" && !!selection?.length && !quote && !workspaceBinding;
  const canSend = (!!text.trim() || imageOnly) && !evidencePaths && !sending && !clearingCurrent && readingQuote !== quoteScope && !waitingForDara && !waitingOnDevice &&
    (quote ? !quoteBlocked && !quoteTooLong && !quote.attempt :
      workspaceBinding ? !workspaceBlocked : (!skillId || !!selectedSkill?.enabled) &&
        (!sourceKind || !!selection?.length) && (sourceKind !== "table" || (selection?.length ?? 0) <= tableLimit));
  const latestUserPosition = items.reduce((latest, item) => item.kind === "user" ? Math.max(latest, item.position) : latest, 0);
  const byId = useMemo(() => new Map(items.map(item => [item.id, item])), [items]);
  const workflowInputs = useMemo(() => new Set(items.flatMap(item =>
    item.kind === "user" && item.mode === "transform" && item.workflow_id ? [item.workflow_id] : [])), [items]);
  const timelineTasks = useMemo(() => new Set(items.flatMap(item => item.task_id ? [item.task_id] : [])), [items]);
  const searchQuestions = useMemo(() => new Set(items.flatMap(item =>
    item.kind === "assistant" && item.search_trace && item.reply_to ? [item.reply_to] : [])), [items]);
  const replyTarget = parent && active ? byId.get(parent) : undefined;

  useLayoutEffect(() => {
    currentDraft.current = draftKey;
    currentVisit.current = visit;
  }, [draftKey, visit]);
  useEffect(() => {
    if (!currentConversation || anchor || !items.length) return;
    setOutgoing(current => {
      const remaining = current.filter(item => item.cid !== currentConversation ||
        !items.some(message => replacesOutgoing(item, message)) ||
        (item.receipt?.workflowId && !flows[item.receipt.workflowId]?.analysis_goal));
      return remaining.length === current.length ? current : remaining;
    });
  }, [items, flows, currentConversation, anchor]);
  useLayoutEffect(() => () => feishuRequest.current?.abort(), [draftKey, anchor]);
  useLayoutEffect(() => {
    quoteScopeRef.current = quoteScope;
    return () => {
      quoteScopeRef.current = undefined;
      quoteRead.current += 1;
      quoteSend.current?.abort();
    };
  }, [quoteScope]);
  useEffect(() => { evidenceVisible.current = items.some(item => hasWorkspaceContext(item) || !!item.fixed_job); }, [items]);

  function refreshAfterDeviceChange() {
    setAccessVersion(value => value + 1);
    setWorkspaceInput(undefined);
    setDiscoveryDraft(undefined);
    if (anchor) historical.retry();
    else {
      setTimeline(previous => ({ ...previous, items: previous.items.map(item =>
        item.kind === "assistant" && hasWorkspaceContext(item) ? withoutWorkspaceContent(item) : item) }));
      setTimelineRefresh(value => value + 1);
    }
  }

  function refreshAfterWorkspaceWait(receipt?: WorkspaceWaitReceipt) {
    if (anchor) historical.retry();
    else setTimelineRefresh(value => value + 1);
    if (receipt?.workspace_wait.status === "submitted") follow.current = true;
  }

  function recoveryControl(message: Message, allowSource = false) {
    if (!active || (!capabilities.dialogue_recovery && !capabilities.device_export &&
        !capabilities.device_revision && !capabilities.device_fixed_jobs)) return null;
    return <HarnessMessageRecovery key={active.id + "/" + message.id} client={client}
      conversationId={active.id} message={message} projectId={active.project_id}
      canRecover={capabilities.dialogue_recovery === 1 && !message.search_trace && !searchQuestions.has(message.id)}
      canExport={capabilities.device_export === 1}
      canLocalReport={canSaveInLocalFolder}
      canLocalCsv={canSaveInLocalFolder && capabilities.local_csv_export === 1}
      canRevise={capabilities.device_revision === 1} canFixedJobs={capabilities.device_fixed_jobs === 1}
      accessVersion={accessVersion} onSelectSource={allowSource && active.project_id && !waitingOnDevice
        ? (sourceId, revision) => chooseSources("table", [{
          sourceId, revision, requireLegacyRevisionCheck: true, label: "项目派生表 · 版本 " + revision,
        }], true)
        : undefined} />;
  }
  useEffect(() => {
    if (!pickerProject) return;
    const abort = new AbortController();
    void client.get<Page<Source>>("/projects/" + pathId(pickerProject) + "/sources", abort.signal)
      .then(result => { if (!abort.signal.aborted) setSources(result.items.filter(source => source.available)); })
      .catch(error => { if (!abort.signal.aborted) setSourceError(String(error)); });
    return () => abort.abort();
  }, [client, pickerProject]);
  useEffect(() => {
    try { sessionStorage.setItem(draftsKey(session.id), JSON.stringify(drafts)); } catch { /* The current tab still has the draft. */ }
  }, [session.id, drafts]);

  function updateDraft(scope: string, change: (value: string) => string) {
    setDrafts(current => {
      const old = current[scope] ?? "";
      const value = change(old);
      if (value === old) return current;
      const entries = Object.entries(current).filter(([name]) => name !== scope);
      if (value) entries.push([scope, value]);
      return Object.fromEntries(entries.slice(-40));
    });
  }

  const setText = (value: string) => updateDraft(draftKey, () => value);

  function setBubble(next: OutgoingMessage) {
    setOutgoing(current => [...current.filter(item => item.request !== next.request), next].slice(-40));
  }

  function removeBubble(request: string) {
    setOutgoing(current => current.filter(item => item.request !== request));
  }

  function enterSentConversation(cid: string, scope: string) {
    const target = "chat:" + cid;
    setDrafts(current => {
      if (!current[scope] || current[target]) return current;
      const { [scope]: unsent, ...rest } = current;
      return { ...rest, [target]: unsent };
    });
    go("/chat/" + pathId(cid), true);
  }

  const refreshNavigation = useCallback(async (signal?: AbortSignal) => {
    const parameters = new URLSearchParams({ limit: "40" });
    if (project) parameters.set("project_id", project);
    const version = daraReadVersion.current;
    const results = await Promise.allSettled([
      client.get<Conversation>("/conversations/dara", signal).then(value => {
        if (version === daraReadVersion.current && !signal?.aborted) setDara(value);
      }),
      client.get<Page<Conversation>>("/conversations?" + parameters, signal).then(value => {
        if (version === daraReadVersion.current && !signal?.aborted) setRecent(value);
      }),
      client.get<Page<Project>>("/projects?limit=40", signal).then(setProjects),
    ]);
    const failed = results.find(result => result.status === "rejected");
    if (failed?.status === "rejected") throw failed.reason;
  }, [client, project]);

  const updateRecentConversation = useCallback((updated: Conversation) => {
    setRecent(previous => ({
      ...previous,
      items: previous.items.flatMap(item => item.id !== updated.id ? [item] :
        project && updated.project_id !== project ? [] : [{ ...item, ...updated }]),
    }));
    setConversation(previous => previous?.id === updated.id ? { ...previous, ...updated } : previous);
  }, [project]);

  const clearRecentUnread = useCallback((cid: string) => {
    void client.write<Conversation>(convPath(cid) + "/unread", "PUT", { unread: false })
      .then(updateRecentConversation).catch(() => { /* Failure preserves the server's unread indicator. */ });
  }, [client, updateRecentConversation]);

  useEffect(() => {
    const abort = new AbortController();
    let timer = 0;
    let delay = 3000;
    async function load() {
      try {
        await refreshNavigation(abort.signal);
        if (!abort.signal.aborted) setNavigationIssue("");
      } catch (error) {
        if (abort.signal.aborted) return;
        setNavigationIssue(error instanceof Error ? error.message : "暂时无法载入侧栏。");
        if (error instanceof HarnessError && [401, 403, 404].includes(error.status)) return;
        timer = window.setTimeout(() => { void load(); }, delay);
        delay = Math.min(delay * 2, 15000);
      }
    }
    void load();
    return () => { abort.abort(); window.clearTimeout(timer); };
  }, [refreshNavigation, navigationAttempt]);

  useEffect(() => {
    if (!currentConversation || anchor) {
      visitedRecent.current = undefined;
      return;
    }
    const abort = new AbortController();
    const signal = abort.signal;
    const read = { cid: currentConversation, stop: () => abort.abort() };
    timelineRead.current = read;
    let timer = 0;
    let initial = true;
    let cursor: string | undefined;
    let delay = 1500;
    let lastFullRead = 0;
    let loading = false;
    let refreshRequested = false;
    const desktopNotices = desktopBridge?.capabilities().then(value => value.notifications).catch(() => false);
    async function load() {
      loading = true;
      try {
        if (document.hidden && !initial && !(desktopNotices && await desktopNotices)) return;
        const id = currentConversation!;
        // Full reads also reproject completed device-backed replies after external revocation.
        if (cursor && evidenceVisible.current && Date.now() - lastFullRead >= 12000) cursor = undefined;
        const next = await client.get<Timeline>(messagePath(id) + "?limit=30" + (cursor ? "&after=" + pathId(cursor) : ""), signal);
        if (signal.aborted) return;
        if (next.reset) {
          cursor = undefined; setTimeline({ items: [] }); setFlows({}); return;
        }
        for (let page = 1; !cursor && page < maxPages && next.before; page++) {
          const prior = await client.get<Timeline>(messagePath(id) + "?limit=30&before=" + pathId(next.before), signal);
          next.items = [...prior.items, ...next.items];
          next.before = prior.before;
        }
        if (signal.aborted) return;
        if (initial) {
          const partner = await client.get<Conversation>(convPath(id), signal);
          if (signal.aborted) return;
          setConversation(partner);
          initial = false;
          if (visitedRecent.current !== id) {
            visitedRecent.current = id;
            if (partner.kind !== "dara" && partner.unread) clearRecentUnread(id);
          }
        }
        if (cursor && desktopNotices && await desktopNotices && !signal.aborted && !document.hasFocus()) {
          for (const message of next.items) {
            if (message.kind === "reminder" || (message.kind === "assistant" && message.status === "succeeded")) {
              desktopBridge?.notifyConversation({ conversationId: id, messageId: message.id });
            }
          }
        }
        if (signal.aborted) return;
        if (!cursor) { setTimeline(next); lastFullRead = Date.now(); }
        else if (next.items.length) setTimeline(previous => {
          const merged = new Map(previous.items.map(item => [item.id, item]));
          for (const item of next.items) {
            if ((merged.get(item.id)?.version ?? -1) <= item.version) merged.set(item.id, item);
          }
          return { ...previous, after: next.after, items: [...merged.values()].sort((a, b) => a.position - b.position) };
        });
        cursor = next.after;
        setConnectionIssue("");
        delay = next.items.length ? 1500 : 3500;
        const ids = [...new Set(next.items.flatMap(item => item.workflow_id ? [item.workflow_id] : []))];
        const values = await Promise.all(ids.map(async flowId => {
          try { return await client.get<Flow>(convPath(id) + "/data-workflows/" + pathId(flowId), signal); }
          catch { return undefined; }
        }));
        if (!signal.aborted && values.length) setFlows(previous => ({ ...previous, ...Object.fromEntries(values.flatMap(value => value ? [[value.id, value]] : [])) }));
      } catch (error) {
        if (!signal.aborted) {
          setConnectionIssue(String(error)); delay = Math.min(delay * 2, 15000);
          if (error instanceof HarnessError && [401, 403, 404].includes(error.status)) {
            cursor = undefined; initial = true; setConversation(undefined); setTimeline({ items: [] }); setFlows({});
          }
        }
      } finally {
        loading = false;
        const wait = refreshRequested ? 0 : delay;
        refreshRequested = false;
        if (!signal.aborted) timer = window.setTimeout(() => { void load(); }, wait);
      }
    }
    const refresh = () => {
      if (loading) refreshRequested = true;
      else {
        window.clearTimeout(timer);
        void load();
      }
    };
    refreshTimeline.current = refresh;
    void load();
    return () => {
      refreshTimeline.current = undefined;
      if (timelineRead.current === read) timelineRead.current = undefined;
      abort.abort();
      window.clearTimeout(timer);
    };
  }, [client, currentConversation, maxPages, clearRecentUnread, anchor, timelineRefresh]);

  useEffect(() => {
    const abort = new AbortController();
    const timer = window.setInterval(() => {
      if (document.hidden) return;
      const version = daraReadVersion.current;
      void client.get<Conversation>("/conversations/dara", abort.signal).then(value => {
        if (version === daraReadVersion.current && !abort.signal.aborted) setDara(value);
      }).catch(() => {});
    }, 6500);
    return () => { abort.abort(); window.clearInterval(timer); };
  }, [client]);

  useEffect(() => {
    if (anchor || research || id !== "dara" || drawer || !active || !dara?.new_reminders || !timeline.after ||
        seenCursor.current === timeline.after) return;
    const cursor = timeline.after;
    const version = daraReadVersion.current;
    seenCursor.current = cursor;
    // The browse cursor clears the navigation badge. Opening the detail is a separate read receipt.
    void client.write<{ new_reminders: number }>(convPath(active.id) + "/browse", "PUT", { cursor })
      .then(value => {
        if (version === daraReadVersion.current) setDara(current => current ? { ...current, ...value } : current);
      })
      .catch(() => {
        if (version === daraReadVersion.current && seenCursor.current === cursor) seenCursor.current = undefined;
      });
  }, [active, client, dara, drawer, id, research, timeline.after, anchor]);

  useEffect(() => {
    if (!anchor && follow.current && log.current) log.current.scrollTop = log.current.scrollHeight;
  }, [items, outgoing, anchor]);

  const locatedAnchor = historical.result ? anchor : undefined;
  useLayoutEffect(() => {
    if (!locatedAnchor || !anchorNode.current) return;
    follow.current = false;
    anchorNode.current.scrollIntoView({ block: "center" });
    anchorNode.current.focus({ preventScroll: true });
  }, [locatedAnchor]);

  function go(to: string, keep = false) {
    setDrawer(false); setPeek(undefined); setError(""); setFileProject(undefined);
    setConnectionIssue("");
    if (to !== location.pathname + location.search) {
      currentVisit.current = -1;
      setConversation(undefined); setTimeline({ items: [] }); setFlows({});
    }
    setParent(undefined); setWorkspaceInput(undefined); setPickerProject(undefined); closeComposerMenu(); setReminder(undefined);
    setDiscoveryDraft(undefined);
    feishuRequest.current?.abort();
    setFeishuDraft(undefined);
    quoteRead.current += 1;
    quoteSend.current?.abort();
    setQuoteDraft(undefined);
    setReadingQuote(undefined);
    follow.current = true;
    if (!keep) {
      draftConversation.current = undefined; setSelections({}); setSkillId(undefined);
    }
    navigate(to);
  }

  function setTheme() {
    const next = !dark;
    setDark(next);
    try { localStorage.setItem(appearanceKey(session.id), next ? "dark" : "light"); } catch { /* Keep the active theme. */ }
  }

  async function renameDara(value: string) {
    if (!dara) return;
    const renamed = await client.write<Conversation>(convPath(dara.id), "PATCH", { title: value });
    setDara(current => current ? { ...current, title: renamed.title } : renamed);
    setLegacyPartnerName("");
    try { localStorage.removeItem("dara-partner:" + session.id); } catch { /* The Harness title is already saved. */ }
  }

  async function clearDaraHistory() {
    if (!visibleClear || visibleClear.visit !== currentVisit.current || clearRequest.current ||
      sending || sendingNow.current || quoteSend.current || feishuRequest.current) return;
    const { cid } = visibleClear;
    clearRequest.current = cid;
    setClearingDara(cid);
    setClearDecision({ ...visibleClear, error: undefined });
    try {
      const result = await client.write<{ cleared: boolean }>(convPath(cid) + "/clear", "POST");
      if (result?.cleared !== true) throw new Error("Missing clear receipt");

      // A read that started before the clear can finish after the receipt.
      daraReadVersion.current += 1;
      setDaraHistoryVersion(daraReadVersion.current);
      if (timelineRead.current?.cid === cid) timelineRead.current.stop();
      seenCursor.current = undefined;
      setDara(current => current?.id === cid ? { ...current, new_reminders: 0 } : current);
      setNavigationAttempt(value => value + 1);
      const belongsToDara = (draft: string) => draft === "chat:dara" || draft === "chat:" + cid;
      setOutgoing(current => current.filter(item => item.cid !== cid && !belongsToDara(item.draft)));
      for (const [fingerprint, retry] of failedSends.current) {
        if (retry.cid === cid || belongsToDara(retry.draft)) failedSends.current.delete(fingerprint);
      }
      if (feishuRetry.current && belongsToDara(feishuRetry.current.scope)) feishuRetry.current = undefined;
      setFeishuDraft(current => current && belongsToDara(current.scope) ? undefined : current);
      setClearedDara(cid);
      setClearDecision(undefined);

      // Only change the open view if it is still the affected conversation.
      if (currentVisit.current !== -1 && belongsToDara(currentDraft.current)) {
        setTimeline({ items: [] });
        setFlows({});
        setHistoryLimit({ id: cid, pages: 1 });
        setTimelineRefresh(value => value + 1);
        setConnectionIssue("");
        setError("");
        setParent(undefined);
        setReuseChoice(undefined);
        setSearchOpen(false);
        setHits(undefined);
        setReminder(undefined);
        setTaskDetails(undefined);
        setQuoteDraft(current => current?.attempt ? { ...current, attempt: undefined } : current);
        follow.current = true;
        if (new URLSearchParams(window.location.search).has("message")) navigate("/chat/dara", { replace: true });
      }
    } catch (problem) {
      setClearDecision(current => current?.cid === cid && current.visit === visibleClear.visit ? {
        ...current, error: problem instanceof HarnessError && [400, 401, 403, 404, 409, 422].includes(problem.status)
          ? problem.message : "未收到清空确认，请先核对历史是否已清空，再决定是否重试。",
      } : current);
    } finally {
      clearRequest.current = undefined;
      setClearingDara(undefined);
    }
  }

  function closeDirectory() {
    setDirectory(false);
    if (workspaceEntry?.panel === "skills") navigate("/", { replace: true });
  }

  function openProjectPicker() {
    if (!activeProject) return;
    setSources(undefined);
    setCheckedSources([]);
    setSourceError("");
    closeComposerMenu();
    setPickerProject(activeProject);
  }

  function removeSource(kind: SourceKind, id?: string) {
    setSelections(current => ({ ...current, [kind]: id ? current[kind]?.filter(item => item.id !== id) : [] }));
  }

  function chooseSources(kind: SourceKind, values: SourceChoice[], usePreferred = false) {
    const previous = kind === "image" || usePreferred ? [] : selections[kind] ?? [];
    const added = values.filter(value => !previous.some(item => "sourceId" in value && "sourceId" in item && value.sourceId === item.sourceId));
    if (kind === "table" && previous.length + added.length > tableLimit) {
      setError(tableLimit === 1 ? "本机单表预览每次处理一张表。请先移除已选表，再选择其他表。" : `每次最多选择 ${tableLimit} 张数据表。`);
      return;
    }
    if (usePreferred || sourceKind !== kind) {
      const next = kind === "image" ? "image_read" : preferredTable?.id ?? "data_expert";
      setSkillId(next);
      if (next === "data_expert") setParent(undefined);
    }
    setWorkspaceInput(undefined);
    setSelections(current => ({ ...current, [kind]: [...previous, ...added.map(item => ({
      ...item, id: key(), foreground: kind === "table" && capabilities.foregroundUploads,
    }))] }));
    setPickerProject(undefined);
    setError("");
    editor.current?.focus();
  }

  function chooseFiles(kind: SourceKind, files: File[]) {
    if (!files.length) return;
    if (kind === "table" ? !preferredTable : !canAddImage) {
      setError(kind === "table" ? "当前无法添加数据表。" : "当前无法添加图片。");
      return;
    }
    if (kind === "image" && files.length > 1) {
      setError("每次只能选择一张图片。");
      return;
    }
    const limit = kind === "image" ? 4 : 16;
    for (const file of files) {
      if (!acceptsAttachment(kind, file) || !file.size || file.size > limit * 1024 * 1024) {
        setError(`${file.name} 无法添加。支持 ${attachmentFormats[kind]}，文件须大于 0 且不超过 ${limit} MiB。`);
        return;
      }
    }
    chooseSources(kind, files.map(file => ({ file, label: file.name })));
  }

  function pasteImage(event: React.ClipboardEvent<HTMLTextAreaElement>) {
    const data = event.clipboardData;
    const items = Array.from(data.items).filter(item => item.kind === "file" && item.type.startsWith("image/"));
    const images = items.length
      ? items.map(item => item.getAsFile()).filter((file): file is File => file !== null)
      : Array.from(data.files).filter(file => file.type.startsWith("image/"));
    if (!images.length) return;
    event.preventDefault();
    if (!canAddImage) return setError("图片解读未启用。请在设置中选择支持图片的模型，并确认服务已开启图片输入。");
    if (sending || quote || workspaceBinding || selections.image?.length || selections.table?.length) {
      return setError("请先完成当前发送，或移除已有附件和引用后再粘贴图片。");
    }
    const suffix: Record<string, string> = { "image/png": "png", "image/jpeg": "jpg", "image/webp": "webp" };
    if (images.some(file => !suffix[file.type])) return setError("请粘贴 PNG、JPEG 或 WebP 图片。");
    closeComposerMenu();
    chooseFiles("image", images.map(file => new File([file], "截图." + suffix[file.type], { type: file.type })));
  }

  function dropFiles(files: File[]) {
    closeComposerMenu();
    if (!files.length) return;
    const images = files.filter(file => acceptsAttachment("image", file));
    if (images.length && images.length !== files.length) {
      setError("图片和其他文件请分开添加。");
      return;
    }
    chooseFiles(images.length ? "image" : "table", files);
  }

  async function uploadSelection(kind: SourceKind, item: SourceSelection, cid: string) {
    if (!("file" in item)) return;
    if (item.uploaded?.cid === cid) return item.uploaded;
    const update = (change: Partial<Pick<SourceSelection, "error" | "uploaded">>) =>
      setSelections(current => ({ ...current, [kind]: current[kind]?.map(value => value.id === item.id ? { ...value, ...change } : value) }));
    try {
      const result = await client.upload(cid, item.file, item.id, item.foreground);
      update({ uploaded: { cid, ...result }, error: undefined });
      return result;
    } catch (error) {
      update({ error: String(error) });
      throw error;
    }
  }

  async function retryUpload(kind: SourceKind, itemId: string) {
    const cid = currentConversation ?? (draftConversation.current?.draft === draftKey ? draftConversation.current.cid : undefined);
    const item = selections[kind]?.find(value => value.id === itemId);
    if (!cid || !item || sending) return;
    setSending(true);
    try { await uploadSelection(kind, item, cid); setError(""); }
    catch (error) { setError(String(error)); }
    finally { setSending(false); }
  }

  async function openEvidenceConversation() {
    if (!activeProject || id || workspaceBlocked || workspaceBinding) return;
    setSending(true);
    setError("");
    try {
      let target = draftConversation.current;
      if (target?.draft !== draftKey) target = { draft: draftKey };
      if (!target.cid) {
        const created = await client.write<Conversation>("/conversations", "POST", {
          title: "本机资料对话", project_id: activeProject,
        });
        if (created.project_id !== activeProject) throw new Error("未能核对新对话的项目。");
        target.cid = created.id;
      }
      if (currentDraft.current !== draftKey) return;
      const next = target.cid;
      setDrafts(current => {
        const question = current[draftKey];
        if (!question) return current;
        const entries = Object.entries(current).filter(([name]) => name !== draftKey);
        entries.push(["chat:" + next, question]);
        return Object.fromEntries(entries.slice(-40));
      });
      go("/chat/" + pathId(next));
      if (handoffDraft) setDiscoveryDraft({ project: activeProject, conversation: next, access: accessVersion, value: handoffDraft });
      void refreshNavigation().catch(() => {});
    } catch {
      setError("未收到新对话的回执。请先在最近对话中核对，再继续。");
      void refreshNavigation().catch(() => {});
    } finally {
      setSending(false);
    }
  }

  function bringDiscoveredFile(projectId: string, value: DiscoveryHandoff) {
    if (localConnection !== true) return;
    const thread = active?.project_id === projectId ? active.id : undefined;
    if (thread) {
      if (anchor) go("/chat/" + pathId(thread), true);
      setFileProject(undefined);
    } else {
      setProject(projectId);
      if (workspaceEntry?.panel === "projects") go("/");
    }
    setDiscoveryDraft({ project: projectId, conversation: thread, access: accessVersion, value });
  }

  async function selectTextQuote(files: File[]) {
    if (!files.length || sending) return;
    if (files.length !== 1 || quote || quoteBlocked) {
      setError("每次只能单独引用一个文本文件。请先移除已有输入。");
      return;
    }
    const sequence = ++quoteRead.current;
    setReadingQuote(quoteScope);
    setError("");
    try {
      const file = await readTextQuote(files[0]);
      if (quoteScopeRef.current !== quoteScope || quoteRead.current !== sequence) return;
      setQuoteDraft({ scope: quoteScope, file });
      editor.current?.focus();
    } catch (problem) {
      if (quoteScopeRef.current === quoteScope && quoteRead.current === sequence) {
        setError(problem instanceof Error ? problem.message : "无法读取所选文本文件。");
      }
    } finally {
      if (quoteRead.current === sequence) setReadingQuote(undefined);
    }
  }

  async function sendTextQuote() {
    if (!quote || quoteBlocked || sending || quoteSend.current || (clearRequest.current && clearRequest.current === currentConversation)
      || (!quote.attempt && (quote.dialog !== "send" || !canSend))) return;
    const request = new AbortController();
    quoteSend.current = request;
    const signal = AbortSignal.any([request.signal, AbortSignal.timeout(60000)]);
    const requestId = quote.attempt?.request ?? key();
    const bubble: OutgoingMessage = { request: requestId, draft: draftKey, visit, cid: currentConversation,
      text: text.trim(), status: "sending", after: active ? latestUserPosition : undefined };
    const restoreDraft = () => updateDraft(draftKey, current => current || text);
    setBubble(bubble);
    updateDraft(draftKey, current => current === text ? "" : current);
    follow.current = true;
    setQuoteDraft({ ...quote, dialog: undefined });
    setSending(true);
    setError("");
    let attempt = quote.attempt;
    try {
      if (!attempt) {
        let cid = currentConversation;
        if (!cid) {
          const saved = draftConversation.current;
          cid = saved?.draft === draftKey ? saved.cid : undefined;
          if (!cid) {
            const created = await client.write<Conversation>("/conversations", "POST", {
              title: text.trim().replace(/\s+/g, " ").slice(0, 80), project_id: project,
            }, undefined, signal);
            if (request.signal.aborted) return;
            cid = created.id;
            draftConversation.current = { draft: draftKey, cid };
          }
        }
        attempt = { cid, payload: quoteMessage, request: requestId };
        setQuoteDraft({ ...quote, dialog: undefined, attempt });
      }
      const accepted = await client.write<{ message_id?: string }>(messagePath(attempt.cid), "POST",
        { text: attempt.payload, mode: "text" }, attempt.request, signal);
      if (!accepted.message_id) throw new Error("Missing message receipt");
      setBubble({ ...bubble, cid: attempt.cid, status: "accepted", receipt: { messageId: accepted.message_id } });
      if (request.signal.aborted) return;
      setQuoteDraft(undefined);
      draftConversation.current = undefined;
      follow.current = true;
      if (!currentConversation) enterSentConversation(attempt.cid, draftKey);
      else refreshTimeline.current?.();
      void refreshNavigation().catch(() => {});
    } catch (problem) {
      restoreDraft();
      if (request.signal.aborted) removeBubble(requestId);
      else setBubble({ ...bubble, status: "failed" });
      if (request.signal.aborted) return;
      if (!attempt) {
        setError("尚未发送引用。请先在最近对话中核对是否已创建会话。");
        void refreshNavigation().catch(() => {});
      } else if (problem instanceof HarnessError && [400, 403, 404, 422].includes(problem.status)) {
        setQuoteDraft({ ...quote, dialog: undefined, attempt: undefined });
        setError(problem.message);
      } else {
        setError("没有收到这条消息的受理回执。可以重试同一条消息。");
      }
    } finally {
      if (request.signal.aborted && !attempt) {
        removeBubble(requestId);
        restoreDraft();
      }
      quoteSend.current = undefined;
      setSending(false);
    }
  }

  async function send(event?: FormEvent, reuseReply?: string) {
    event?.preventDefault();
    if (!canSend || sendingNow.current || (clearRequest.current && clearRequest.current === currentConversation)) return;
    if (quote) {
      if (!reuseReply) setQuoteDraft({ ...quote, dialog: "send" });
      return;
    }
    const sendToFeishu = !anchor && !conflictingInputs && !workspaceBinding && !handoffDraft && !reuseReply
      ? explicitFeishuText(text) : undefined;
    if (sendToFeishu !== undefined) {
      if (!catalog) {
        setError(catalogError ? "暂时无法核对飞书发送能力。请重新读取能力后重试。" : "正在核对飞书发送能力，请稍后重试。");
        return;
      }
      if (feishuChatEnabled) {
        if (canOpenFeishu) await submitFeishuPreview(sendToFeishu, text);
        else setError("正在核对原会话，请稍后再试。");
        return;
      }
    }
    const question = text.trim() || (imageOnly ? "请解读这张图片。" : "");
    const fingerprint = JSON.stringify([draftKey, text, parent, reuseReply, skillId, workspaceBinding?.id,
      selection?.map(item => [item.id, "sourceId" in item ? item.revision : undefined])]);
    const operation = failedSends.current.get(fingerprint) ?? { request: key(), draft: draftKey };
    if (operation.creationUncertain) {
      setError("尚未确认新对话是否已创建。请从最近对话打开后再发送。");
      void refreshNavigation().catch(() => {});
      return;
    }
    const previousConversation = draftConversation.current;
    let cid = currentConversation ?? operation.cid ??
      (previousConversation?.draft === draftKey ? previousConversation.cid : undefined);
    const bubble: OutgoingMessage = {
      request: operation.request, draft: draftKey, visit, cid, text: question,
      status: "sending", after: active ? latestUserPosition : undefined,
    };
    const stillHere = () => currentDraft.current === draftKey && currentVisit.current === visit;
    const restoreDraft = () => updateDraft(draftKey, current => current || text);
    sendingNow.current = true;
    setBubble(bubble);
    updateDraft(draftKey, current => current === text ? "" : current);
    follow.current = true;
    setSending(true); setError("");
    try {
      if (!cid) {
        const conversation = await client.write<Conversation>("/conversations", "POST", {
          title: question.replace(/\s+/g, " ").slice(0, 80), project_id: project,
        });
        cid = conversation.id;
        if (stillHere()) draftConversation.current = { draft: draftKey, cid };
      }
      operation.cid = cid;
      let receipt: SendReceipt;
      if (workspaceBinding) {
        if (reuseReply) throw new Error("目录留题需独立提交。");
        const accepted = await client.write<WorkspaceWaitReceipt>(messagePath(cid), "POST", {
          text: question, mode: "text", workspace_binding_id: workspaceBinding.id,
        }, operation.request);
        if (!accepted.workspace_wait) throw new Error("没有收到目录留题的回执，请重试同一操作。");
        if (stillHere()) refreshAfterWorkspaceWait(accepted);
        receipt = { messageId: accepted.message_id };
      } else if (sourceKind && selection?.length) {
        const checkVersions = sourceKind === "table" && capabilities.table_input_revisions === 1;
        const exactSources = checkVersions ? [] : selection.flatMap(item =>
          "sourceId" in item && item.requireLegacyRevisionCheck && item.revision !== undefined ? [item] : []);
        if (exactSources.length) {
          if (!activeProject) throw new Error("请在派生表所属的项目中继续分析。");
          const { items: current } = await client.get<Page<Source>>("/projects/" + pathId(activeProject) + "/sources");
          if (exactSources.some(item => !current.some(source =>
            source.id === item.sourceId && source.available && source.revision === item.revision))) {
            throw new Error("派生表的原发布版本已发生变化或不可读。请重新选择当前有权使用的表。");
          }
        }
        const files: string[] = [];
        const sourceIds: string[] = [];
        const revisions: Record<string, number> = Object.create(null);
        function recordRevision(id: string, revision?: number | null) {
          if (!checkVersions) return;
          if (revision == null || !Number.isSafeInteger(revision) || revision < 1) {
            throw new Error("所选表缺少可核对的版本，请刷新项目数据或重新上传后再发送。");
          }
          revisions[id] = revision;
        }
        let uploadFailed = false;
        for (const item of selection) {
          if ("sourceId" in item) {
            sourceIds.push(item.sourceId);
            recordRevision(item.sourceId, item.revision);
          } else {
            let uploaded;
            try {
              uploaded = await uploadSelection(sourceKind, item, cid);
            } catch { uploadFailed = true; }
            if (uploaded) {
              files.push(uploaded.id);
              recordRevision(uploaded.id, uploaded.revision);
            }
          }
        }
        if (uploadFailed) throw new Error("有附件上传失败。请重试或移除对应文件后发送。");
        const versions = checkVersions ? { expected_revisions: revisions } : {};
        if (skillId === "data_expert") {
          const flow = await client.write<Flow>(convPath(cid) + "/data-workflows", "POST", {
            transform: "整理所选表以供后续分析。保留原字段和可读数据，规范空值与类型，保留来源血缘。分析目标：" + question.slice(0, 7600),
            analysis: question, source_ids: sourceIds, attachment_ids: files, ...versions,
          }, operation.request);
          receipt = { workflowId: flow.id };
        } else {
          const skill = catalog?.find(value => value.id === skillId);
          if (!skill?.enabled) throw new Error("所选技能当前不可用。");
          const response = await client.write<{ message_id?: string }>(messagePath(cid), "POST", {
            text: question, mode: skill.mode, skills: [skill.id], attachment_ids: files, source_ids: sourceIds, reply_to: parent,
            ...versions,
          }, operation.request);
          receipt = { messageId: response.message_id };
        }
      } else if (reuseReply && capabilities.table_input_revisions === 1) {
        const expected = reuseChoice?.items.find(item => item.message_id === reuseReply)?.expected_revisions;
        if (!expected || !Object.keys(expected).length) throw new Error("请选择要重新分析的历史任务。");
        const flow = await client.write<Flow>(convPath(cid) + "/data-workflows/reuse", "POST", {
          text: question, reply_to: reuseReply, expected_revisions: expected,
        }, operation.request);
        receipt = { workflowId: flow.id };
      } else {
        const writingPrompt = "请帮我写一份文稿，要求如下：\n" + question;
        const prompt = skillId === "writing" && !question.startsWith("请帮我写") && writingPrompt.length <= 8000 ? writingPrompt : question;
        const path = messagePath(cid) + (capabilities.table_input_revisions === 1 ? "?include_input_revisions=true" : "");
        const result = await client.write<{ message_id?: string; reuse_candidates?: DataReuseCandidate[]; message?: string }>(path, "POST", {
          text: prompt, mode: "text", reply_to: reuseReply ?? parent,
          ...(skillId === "web_search" && { skills: ["web_search"] }),
        }, operation.request);
        if (result.reuse_candidates) {
          removeBubble(operation.request);
          restoreDraft();
          if (stillHere()) setReuseChoice({ draft: draftKey, question, items: result.reuse_candidates, message: result.message });
          return;
        }
        receipt = { messageId: result.message_id };
      }
      if (!receipt.messageId && !receipt.workflowId) throw new Error("没有收到消息受理回执，可以重试同一条消息。");
      failedSends.current.delete(fingerprint);
      setBubble({ ...bubble, cid, receipt, status: "accepted" });
      if (stillHere()) {
        setReuseChoice(undefined);
        draftConversation.current = undefined;
        if (sourceKind) removeSource(sourceKind);
        if (skillId === "web_search") setSkillId(undefined);
        setParent(undefined); setWorkspaceInput(undefined);
        follow.current = true;
        if (!currentConversation) enterSentConversation(cid, draftKey);
        else if (anchor) go(location.pathname, true);
        else if (!workspaceBinding) refreshTimeline.current?.();
        void refreshNavigation().catch(() => {});
      }
    } catch (error) {
      if (!cid && (!(error instanceof HarnessError) || error.status >= 500 || error.status === 408)) {
        operation.creationUncertain = true;
        void refreshNavigation().catch(() => {});
      }
      const retained = failedSends.current;
      retained.set(fingerprint, operation);
      if (retained.size > 40) retained.delete(retained.keys().next().value!);
      restoreDraft();
      setBubble({ ...bubble, status: "failed" });
      if (stillHere()) setError(operation.creationUncertain
        ? "尚未确认新对话是否已创建。请从最近对话打开后再发送。" : String(error));
    } finally {
      sendingNow.current = false;
      setSending(false);
    }
  }

  function closeFeishu() {
    feishuRequest.current?.abort();
    setFeishuDraft(undefined);
    refreshFeishu();
  }

  async function submitFeishuPreview(value: string, original?: string) {
    if (!canOpenFeishu || !value.trim() || (clearRequest.current && clearRequest.current === currentConversation) ||
      (feishuRequest.current && !feishuRequest.current.signal.aborted)) return;
    const controller = new AbortController();
    const signal = AbortSignal.any([controller.signal, AbortSignal.timeout(30000)]);
    feishuRequest.current = controller;
    setFeishuDraft({ scope: draftKey, text: value, original, busy: true });
    const retry = feishuRetry.current;
    const request = retry?.scope === draftKey && retry.text === value ? retry.key : key();
    feishuRetry.current = { scope: draftKey, text: value, key: request };
    try {
      let cid = currentConversation;
      if (!cid) {
        if (draftConversation.current?.draft !== draftKey) draftConversation.current = { draft: draftKey };
        const draft = draftConversation.current;
        if (!draft.cid) {
          const created = await client.write<Conversation>("/conversations", "POST", {
            title: "飞书发送", project_id: project,
          }, undefined, signal);
          draft.cid = created.id;
        }
        if (controller.signal.aborted) return;
        cid = draft.cid;
      }
      const record = await createFeishuPreview(client, cid, value, request, signal);
      if (controller.signal.aborted) return;
      if (record.conversation_id !== cid || record.text !== value) throw new Error("Unexpected Feishu send preview");
      feishuRetry.current = undefined;
      const scope = currentConversation ? draftKey : "chat:" + cid;
      setDrafts(current => {
        const kept = original !== undefined && current[draftKey] === original ? undefined : current[draftKey];
        if (scope === draftKey && kept === current[draftKey]) return current;
        const entries = Object.entries(current).filter(([name]) => name !== draftKey && name !== scope);
        if (kept) entries.push([scope, kept]);
        return Object.fromEntries(entries.slice(-40));
      });
      if (!currentConversation) {
        draftConversation.current = undefined;
        go("/chat/" + pathId(cid), true);
        void refreshNavigation().catch(() => {});
      }
      setFeishuDraft({ scope, text: value, record });
      refreshFeishu();
    } catch (problem) {
      if (!controller.signal.aborted) {
        setFeishuDraft({ scope: draftKey, text: value, original, error: problem instanceof HarnessError
          ? problem.message : "未取得发送预览，可以重试这段原文。" });
        if (!currentConversation) void refreshNavigation().catch(() => {});
      }
    } finally {
      if (feishuRequest.current === controller) feishuRequest.current = undefined;
    }
  }

  function isCurrentMessageView(version: number) {
    return currentVisit.current === visit && (active?.kind !== "dara" || daraReadVersion.current === version);
  }

  async function retryMessage(item: Message, useSafeError = false) {
    if (!active || !item.reply_to) return;
    const version = daraReadVersion.current;
    try {
      await client.write(messagePath(active.id) + "/" + pathId(item.reply_to) + "/retry", "POST", undefined, key());
    } catch (error) {
      if (isCurrentMessageView(version)) setError(useSafeError ? "暂时无法重试，请稍后再试。" : String(error));
    }
  }

  function chooseSkill(skill: ComposerSkillId) {
    if (research || workspaceEntry?.panel === "watches" || workspaceEntry?.panel === "scheduled") go("/");
    if (skill === "data_expert") setParent(undefined);
    setWorkspaceInput(undefined);
    setSkillId(current => current === skill ? undefined : skill);
    closeDirectory(); closeComposerMenu();
    window.requestAnimationFrame(() => editor.current?.focus());
  }
  function shortcut({ id: skill, icon: Icon, label }: ComposerSkill) {
    return <button key={skill} type="button" className="dara-chip" disabled={sending || !!workspaceBinding}
      title={label} aria-pressed={skillId === skill} onClick={() => chooseSkill(skill)}><Icon size={16} aria-hidden="true" /><span>{label}</span></button>;
  }

  function pickReply(item: Message) {
    setSkillId(undefined);
    setWorkspaceInput(undefined);
    setParent(item.id);
    setReminder(undefined);
    setError("");
    window.requestAnimationFrame(() => editor.current?.focus());
  }

  async function restartWorkflow(flow: Flow, cid: string, analysisOnly = false) {
    if (restartingWorkflow) return;
    setError("");
    setRestartingWorkflow(flow.id);
    try {
      await client.write(convPath(cid) + "/data-workflows/" + pathId(flow.id) + "/restart" +
        (analysisOnly ? "?analysis_only=true" : ""), "POST", {}, analysisOnly ? flow.analysis_task_id : flow.id);
      follow.current = true;
    } catch (problem) {
      setError(String(problem));
    } finally {
      setRestartingWorkflow(undefined);
    }
  }

  async function searchMessages(more = false) {
    if (!active || !searchText.trim()) return;
    const query = new URLSearchParams({q: searchText.trim()});
    const version = daraReadVersion.current;
    if (more && hits?.before) query.set("before", hits.before);
    try {
      const page = await client.get<Page<{user: Message; reply: Message}>>(convPath(active.id) + "/search?" + query);
      if (!isCurrentMessageView(version)) return;
      setHits(previous => more ? {...page, items: [...(previous?.items || []), ...page.items]} : page);
      setSearched(searchText.trim());
    } catch (e) {
      if (isCurrentMessageView(version)) { setError(String(e)); setSearchOpen(false); }
    }
  }

  async function react(item: Message, emoji: string | undefined) {
    if (!active) return;
    const version = daraReadVersion.current;
    setError("");
    try {
      const result = await client.write<{ reaction: string | null; version: number }>(
        messagePath(active.id) + "/" + pathId(item.id) + "/reaction", "PUT", { emoji: emoji ?? null });
      if (!isCurrentMessageView(version)) return;
      setTimeline(current => ({ ...current, items: current.items.map(row => row.id === item.id && row.version <= result.version
        ? { ...row, ...result } : row) }));
    } catch (error) {
      if (isCurrentMessageView(version)) setError(String(error));
    }
  }

  const openSkills = () => {
    closeComposerMenu(); setDirectory(true); setDrawer(false); setPeek(undefined);
  };
  const skillEntry = <button type="button" className="dara-project-row" onClick={openSkills}><Puzzle size={16} />技能列表</button>;
  const openSettings = () => { setSettings(true); setPeek(undefined); setDrawer(false); };
  const openProjectForm = () => {
    setRecentMenu(undefined); setDrawer(false); setPeek(undefined); setProjectEntryOpen(false); setProjectName("");
  };
  function addProject() {
    if (!canOpenLocalProject) { openProjectForm(); return; }
    setDrawer(false); setPeek(undefined); setProjectEntryOpen(true);
  }
  function enterLocalProject(value: LocalFolderProject, showFiles = false) {
    setProjectEntryOpen(false);
    updateLocalVisits();
    setProjects(page => ({ ...page, items: page.items.some(project => project.id === value.id)
      ? page.items : [{ ...value, pinned: false }, ...page.items] }));
    setProject(value.id);
    go(showFiles && localFolderTree ? "/projects/" + pathId(value.id) : "/");
    if (!showFiles && localFolderTree) {
      void localFolderPage(client, value.id, "", AbortSignal.timeout(15000)).then(updateLocalVisits).catch(() => {});
    }
  }
  function openLocalDeviceSettings() {
    setProjectEntryOpen(false);
    setShowDevicesFirst(true);
    setSettings(true);
  }
  function openRecentDecision(action: RecentDecision["action"], value: Conversation) {
    setRecentMenu(undefined);
    setRecentDecision({ action, conversation: value });
    setRecentName(value.title);
    setRecentActionError("");
    setDrawer(false);
    setPeek(undefined);
  }

  async function refreshRecent() {
    try { await refreshNavigation(); }
    catch (problem) { setNavigationIssue(problem instanceof Error ? problem.message : "暂时无法刷新侧栏。"); }
  }

  async function archiveRecent(value: Conversation) {
    await client.write(convPath(value.id), "PATCH", { archived: true });
    setRecent(previous => ({ ...previous, items: previous.items.filter(item => item.id !== value.id) }));
    if (id === value.id) go("/");
    await refreshRecent();
  }

  async function submitRecentDecision(event: FormEvent) {
    event.preventDefault();
    if (!recentDecision || recentActionBusy) return;
    const { action, conversation: value } = recentDecision;
    if (action === "rename" && !recentName.trim()) return;
    setRecentActionBusy(true);
    setRecentActionError("");
    try {
      if (action === "delete") {
        await client.write(convPath(value.id), "DELETE");
        setRecent(previous => ({ ...previous, items: previous.items.filter(item => item.id !== value.id) }));
        if (id === value.id) go("/");
      } else {
        updateRecentConversation(await client.write<Conversation>(convPath(value.id), "PATCH", { title: recentName.trim() }));
      }
      setRecentDecision(undefined);
      await refreshRecent();
    } catch (problem) {
      setRecentActionError(problem instanceof Error ? problem.message : String(problem));
    } finally {
      setRecentActionBusy(false);
    }
  }

  const nickname = me.nickname || "当前账号";
  const attention = workspaceEntry?.panel === "watches";
  const scheduled = workspaceEntry?.panel === "scheduled";
  return <div className={`dara-workspace dara-harness${collapsed ? " dara-collapsed" : ""}${drawer ? " dara-drawer-open" : ""}`}
    data-theme={dark ? "dark" : "light"} data-route={scheduled ? "scheduled" : attention ? "watches" : research ? "research" : id === "dara" ? "dara" : id ? "chat" : "home"}>
    {drawer && <button className="dara-scrim" type="button" aria-label="关闭侧栏遮罩" onClick={() => setDrawer(false)} />}
    <div className="dara-sidebar-slot" data-peek={peek} onPointerLeave={() => { if (!recentMenu) setPeek(undefined); }}
      onBlur={event => { if (!recentMenu && !event.currentTarget.contains(event.relatedTarget)) setPeek(undefined); }}
      onKeyDown={event => { if (event.key === "Escape") setPeek(undefined); }}>
      {collapsed && <nav className="dara-rail" aria-label="收起的侧栏">
        <button type="button" className="dara-icon" aria-label="首页与对话" aria-expanded={peek === "home"}
          onPointerEnter={() => setPeek("home")} onClick={() => setPeek("home")}><Home size={19} /></button>
        <button type="button" className="dara-icon" aria-label={partnerName} onClick={() => go("/chat/dara")}><DaraOutline /></button>
        <button type="button" className="dara-icon" aria-label="定时任务" title="定时任务" aria-current={scheduled || attention ? "page" : undefined}
          onClick={() => go("/scheduled")}><CalendarCheck size={19} /></button>
        <button type="button" className="dara-icon" aria-label="科研" onClick={() => go("/research")}><FlaskConical size={19} /></button>
        <button type="button" className="dara-icon" aria-label="技能列表" onClick={openSkills}><Puzzle size={19} /></button>
        <button type="button" className="dara-icon dara-rail-account" aria-label={nickname + "的个人设置"} title={nickname} onClick={openSettings}>
          <HarnessAccountAvatar avatar={me.avatar} />
        </button>
      </nav>}
      <aside className="dara-sidebar" aria-label="聊天侧栏">
        <div className="dara-brand-row"><Link to="/" onClick={event => { event.preventDefault(); go("/"); }} aria-label="DaraOS 首页"><Wordmark dark={dark} /></Link>
          <button type="button" className="dara-icon dara-close-drawer" aria-label="关闭侧栏" onClick={() => setDrawer(false)}><X size={20} /></button></div>
        <div className="dara-sidebar-actions">
          <button type="button" className="dara-new" onClick={() => go("/")}><Plus size={20} />新对话</button>
          <Link to="/chat/dara" className="dara-companion-link" onClick={event => { event.preventDefault(); go("/chat/dara"); }}>
            <DaraOutline />{partnerName} {Boolean(dara?.new_reminders) && <span className="dara-harness-badge">{dara?.new_reminders}</span>}
          </Link>
        </div>
        <div className="dara-sidebar-scroll">
          <Link to="/scheduled" className="dara-project-row" aria-current={scheduled || attention ? "page" : undefined}
            onClick={event => { event.preventDefault(); go("/scheduled"); }}><CalendarCheck size={16} />定时任务</Link>
          <Link to="/research" className="dara-project-row dara-research-link" aria-current={research ? "page" : undefined}
            onClick={event => { event.preventDefault(); go("/research"); }}><FlaskConical size={16} />科研</Link>
          {research && <ResearchNav workbench onNavigate={() => setDrawer(false)} />}
          {skillEntry}
          <section className="dara-project-section" aria-labelledby="dara-project-heading">
            <div className="dara-project-header"><h2 id="dara-project-heading">项目</h2>
              <button type="button" className="dara-icon" aria-label="新建项目" onClick={addProject}><Plus size={17} /></button></div>
            {recentLocalProjects.length > 0 && <nav aria-label="最近打开" className="dara-local-recent-projects">
              <h3>最近打开</h3>
              {recentLocalProjects.map(value => {
                const href = "/projects/" + pathId(value.id);
                return <Link key={value.id} to={href} className="dara-project-row"
                  onClick={event => { event.preventDefault(); setProject(value.id); go(href); }}><Folder size={15} />{value.name}</Link>;
              })}
            </nav>}
            {projects.items.map(value => <div className="dara-nav-item-actions" key={value.id}><button type="button" className="dara-project-row"
              aria-pressed={project === value.id} onClick={() => { setProject(project === value.id ? undefined : value.id); go("/"); }}><Folder size={15} />{value.name}{value.pinned && " · 置顶"}</button>
              <HarnessProjectMenu client={client} project={value} connected={localFolderTree && localConnection === true}
                settings={() => setProjectSettings(value)} data={() => setFileProject(value)} failed={setError}
                changed={async removed => {
                  if (removed && project === value.id) setProject(undefined);
                  if (removed && active?.project_id === value.id) go("/");
                  if (!removed || project !== value.id) await refreshNavigation();
                }} /></div>)}
            {projects.before && <button type="button" className="dara-secondary" onClick={() => {
              void client.get<Page<Project>>("/projects?before=" + pathId(projects.before!)).then(page =>
                setProjects({ items: [...projects.items, ...page.items], before: page.before })).catch(error => setError(String(error)));
            }}>更多项目</button>}
          </section>
          <nav aria-label="最近对话" className="dara-recent">
            <div className="dara-recent-heading"><h2>{project ? "项目对话" : "最近对话"}</h2>
              {project && <button type="button" onClick={() => setProject(undefined)}>全部对话</button>}</div>
            {recent.items.filter(value => value.kind !== "dara").map(value => <div className="dara-nav-item-actions" key={value.id}><Link to={conversationHref(value)} title={value.title}
              aria-current={id === value.id ? "page" : undefined} onClick={event => {
                event.preventDefault();
                setRecentMenu(undefined);
                if (id === value.id && value.unread) clearRecentUnread(value.id);
                go(conversationHref(value));
              }}>
              <MessageSquare size={16} /><span>{value.title}{value.pinned && " · 置顶"}</span>
              {value.unread && <span className="dara-conversation-unread" role="img" aria-label="未读" />}
              </Link><HarnessRecentMenu conversation={value} projects={projects.items} open={recentMenu === value.id}
                onOpenChange={open => setRecentMenu(current => open ? value.id : current === value.id ? undefined : current)}
                onRename={() => openRecentDecision("rename", value)}
                onPin={async () => {
                  updateRecentConversation(await client.write<Conversation>(convPath(value.id) + "/pin", "PUT", { pinned: !value.pinned }));
                  await refreshRecent();
                }}
                onUnread={async () => {
                  if (id === value.id) visitedRecent.current = value.id;
                  updateRecentConversation(await client.write<Conversation>(convPath(value.id) + "/unread", "PUT", { unread: !value.unread }));
                }}
                onMove={async project_id => {
                  updateRecentConversation(await client.write<Conversation>(convPath(value.id) + "/project", "PUT", { project_id }));
                  await refreshRecent();
                }}
                onCreateProject={openProjectForm}
                onOpenWindow={() => client.openConversationWindow(value.id)}
                onExportMarkdown={() => exportRecentConversationMarkdown(client, value.id)}
                onCopyLink={() => copyPrivateConversationLink(value.id)}
                onCopyName={() => copyConversationTitle(value.title)}
                onCopyText={() => copyRecentConversationText(client, value.id)}
                onArchive={() => archiveRecent(value)} onDelete={() => openRecentDecision("delete", value)} />
              </div>)}
            {recent.before && <button type="button" className="dara-secondary" onClick={() => {
              const parameters = new URLSearchParams({ before: recent.before! });
              if (project) parameters.set("project_id", project);
              void client.get<Page<Conversation>>("/conversations?" + parameters).then(page =>
                setRecent({ items: [...recent.items, ...page.items], before: page.before })).catch(error => setError(String(error)));
            }}>更多对话</button>}
          </nav>
        </div>
        <div className="dara-sidebar-footer">
          <button type="button" className="dara-harness-account" aria-label={nickname + "的个人设置"} onClick={openSettings}>
            <HarnessAccountAvatar avatar={me.avatar} />
            <span className="dara-harness-account-name">{nickname}</span><Settings size={16} aria-hidden="true" />
          </button></div>
      </aside>
    </div>
    <main className="dara-main" inert={drawer}>
      <header className="dara-topbar">
        <div className="dara-topbar-group">
          {active && !research && !attention && !scheduled && <button className="dara-chip" onClick={() => {setHits(undefined); setSearchText(""); setSearched(""); setSearchOpen(true);}}>搜索对话</button>}
          {daraPage && <button type="button" className="dara-chip" disabled={sending || clearingCurrent}
            onClick={() => {
              setClearedDara(undefined);
              setClearDecision({ cid: dara.id, visit });
            }}>清空历史</button>}
          <button type="button" className="dara-icon dara-mobile-opener" aria-label="打开侧栏" onClick={() => setDrawer(true)}><Menu size={22} /></button>
          <button type="button" className="dara-icon dara-desktop-sidebar-toggle" aria-label={collapsed ? "展开侧栏" : "收起侧栏"}
            onClick={() => { setCollapsed(!collapsed); setPeek(undefined); }}>{collapsed ? <PanelLeftOpen /> : <PanelLeftClose />}</button>
          <span className="dara-heading-title">{scheduled ? "定时任务" : attention ? "关注" : research ? "科研" : id === "dara" ? partnerName : active?.title ?? "对话"}</span>
        </div>
        <div className="dara-topbar-group">
          {research && <Link to="/" className="dara-back-chat" onClick={event => { event.preventDefault(); go("/"); }}>返回聊天</Link>}
          {localFolderTree && activeProject && !research && !attention && !scheduled && workspaceEntry?.panel !== "projects"
            && <button type="button" className="dara-chip" onClick={() => go("/projects/" + pathId(activeProject))}>项目文件</button>}
          {capabilities.local_folder_discovery === 1 && activeProject && !research && !attention && !scheduled
            && workspaceEntry?.panel !== "projects" && <HarnessLocalFolderDiscovery
              key={activeProject + "/" + accessVersion} client={client} projectId={activeProject}
              connected={localConnection === true} evidence={capabilities.local_workspace_snapshots === 1}
              reconciliation={reconciliationEnabled} onHandoff={value => bringDiscoveredFile(activeProject, value)} />}
          {reconciliationEnabled
            && activeProject && currentConversation && !research && !attention && !scheduled && <HarnessOrderRefundAnalysis
              key={currentConversation + "/" + accessVersion} client={client} projectId={activeProject}
              conversationId={currentConversation} connected={localConnection === true}
              handoff={handoffDraft?.kind !== "evidence" ? handoffDraft : undefined} />}
          <button type="button" className="dara-icon" aria-label={dark ? "切换浅色" : "切换深色"} onClick={setTheme}>{dark ? <Sun /> : <Moon />}</button>
        </div>
      </header>
      {settingsError && <div className="dara-save-warning" role="alert">{settingsError}<button type="button" onClick={() => setError("")}>关闭</button></div>}
      {navigationIssue && <div className="dara-save-warning" role="status">{navigationIssue}<button type="button"
        onClick={() => setNavigationAttempt(value => value + 1)}>重试加载侧栏</button></div>}
      {connectionIssue && id && !anchor && <div className="dara-save-warning" role="alert">正在重新连接 · {connectionIssue}</div>}
      {daraPage && clearedDara === dara.id && <div className="dara-save-warning" role="status">
        对话历史已清空，可以继续发言。
        <button type="button" onClick={() => setClearedDara(undefined)}>关闭</button>
      </div>}
      {scheduled ? <HarnessScheduledTasks client={client} openMessage={message => go(daraMessagePath(message))} /> :
        attention ? <HarnessAttentionPage client={client} dara={dara?.id} /> : research ? <ResearchPage account={session.id} client={client} /> : <>
        {id === "dara" && <div className={items.length || unreconciled.length ? "dara-harness-portrait" : "dara-harness-portrait is-empty"}>
          <DaraProfile name={partnerName} compact={items.length + unreconciled.length > 0} disabled={!dara} rename={renameDara} />
        </div>}
        {anchor && <div className="dara-history-anchor-bar">
          {historical.error ? <span role="alert">{historical.error}</span> : <span role="status">
            {historical.result ? "已定位到原消息" : "正在定位原消息…"}
          </span>}
          {historical.retryable && <button type="button" className="dara-secondary" onClick={historical.retry}>重新定位</button>}
          <button type="button" className="dara-secondary" onClick={() => go(location.pathname, true)}>返回最新消息</button>
        </div>}
        {(unreconciled.length > 0 || (id && (id !== "dara" || items.length > 0 || feishuHistory.items.length > 0))) && <div className="dara-log" ref={log} onScroll={event => {
          const node = event.currentTarget; follow.current = node.scrollHeight - node.scrollTop - node.clientHeight < 100;
        }}><div className="dara-thread" aria-label="对话消息">
          {active && shownTimeline?.before && <button type="button" className="dara-secondary" disabled={historical.loadingMore} onClick={() => {
            follow.current = false;
            if (anchor) void historical.more();
            else setHistoryLimit({ id: active.id, pages: maxPages + 1 });
          }}>加载更早消息</button>}
          {historical.moreError && <p role="alert">{historical.moreError}</p>}
          {items.map(item => {
            if (heldUsers.has(item.id) || (item.kind === "assistant" && item.reply_to && heldUsers.has(item.reply_to))) return null;
            const anchored = item.id === locatedAnchor;
            const anchorProps = anchored ? { ref: anchorNode, tabIndex: -1, "aria-label": "已定位的原消息" } : {};
            const turnClass = anchored ? "dara-turn dara-history-anchor-target" : "dara-turn";
            if (item.kind === "reminder") return <section className={turnClass} key={item.id} {...anchorProps}>
              {item.status === "unavailable" ? <p>这条提醒已不可用。</p> : <div className="dara-reminder-actions-row">
                <button type="button" className="dara-harness-reminder" onClick={() => setReminder(item)}><Bell size={16} />{item.notice?.topic || item.notice?.summary || item.notice?.title || "Dara 提醒"} · 查看详情</button>
                <MessageActions value={item.reaction ?? undefined} onReact={emoji => { void react(item, emoji); }} onReply={() => pickReply(item)} />
              </div>}
            </section>;
            const user = item.kind === "assistant" && item.reply_to ? byId.get(item.reply_to) : item;
            const flow = user?.workflow_id ? flows[user.workflow_id] : undefined;
            if (item.kind === "user") {
              if (item.mode === "analysis" && item.workflow_id && workflowInputs.has(item.workflow_id)) return null;
              return <section className={turnClass} key={item.id} {...anchorProps}><div className="dara-user-message">
                {item.quote && !item.workflow_id && <blockquote className="dara-reply-quote">{item.quote.text}</blockquote>}
                {item.channel === "feishu" && <small>来自飞书私聊</small>}
                <p>{flow?.analysis_goal || visibleOutgoing.find(send =>
                  send.receipt?.workflowId && send.receipt.workflowId === item.workflow_id)?.text || item.text}</p>
                {item.reused_from_message_id && <small>复用历史分析的数据</small>}
                {active && !!item.inputs?.length && <HarnessMessageInputs client={client} cid={active.id} mid={item.id}
                  inputs={item.inputs} showVersions={!!item.reused_from_message_id} />}
                {recoveryControl(item)}
              </div></section>;
            }
            if (flow && flow.transform_task_id === item.task_id && flow.analysis_task_id && timelineTasks.has(flow.analysis_task_id)) return null;
            const dataTurn = user?.mode === "analysis" || user?.mode === "transform";
            const failure = dataTurn && item.status === "failed" && !user?.workflow_id && !item.workflow_id && !item.search_trace
              && item.failure_code && Object.hasOwn(dataFailures, item.failure_code) ? dataFailures[item.failure_code] : undefined;
            const FailureIcon = failure?.icon;
            const combinedPrep = user?.mode === "transform" && !!user.workflow_id;
            const finished = dataTurn && item.status === "succeeded" && !combinedPrep;
            const trace = !dataTurn && item.status !== "unavailable" && item.status !== "revoked" && item.status !== "expired"
              ? item.search_trace : undefined;
            const subscribeWeather = !dataTurn && offersWeatherSchedule(user?.text ?? "", trace?.queries);
            const searchEnded = item.status === "cancelled" || item.status === "failed" || item.status === "succeeded"
              ? item.status : undefined;
            const answer = failure || combinedPrep || (trace && item.status !== "succeeded") ? undefined : item.text;
            const renderText = (value: string) => <Suspense fallback={trace ? null : <p>{value}</p>}>
              <HarnessAnswerMarkdown text={value} dark={dark} search={!!trace} />
            </Suspense>;
            const workflowEnded = flow?.phase === "failed" || flow?.phase === "cancelled";
            const workflowIssue = flow?.analysis_error ?? flow?.transform_error;
            const needsAction = (status?: string) => !!status && ["failed", "waiting", "cancelling", "cancelled"].includes(status);
            const detailTask = flow && needsAction(flow.analysis_status) ? flow.analysis_task_id
              : flow && needsAction(flow.transform_status) ? flow.transform_task_id
              : !dataTurn || needsAction(item.status) ? item.task_id : undefined;
            const taskButton = detailTask && <button type="button" className="dara-task-details"
              onClick={() => setTaskDetails({ id: detailTask, failureTitle: failure?.title })}>任务详情</button>;
            const retryButton = item.status === "failed" && !flow && <button type="button" className="dara-secondary"
              onClick={() => { void retryMessage(item, Boolean(failure)); }}>重试</button>;
            return <section className={turnClass} key={item.id} {...anchorProps}><div className={answer || trace ? "dara-assistant dara-assistant-markdown" : "dara-assistant"}>
              <div className="dara-assistant-mark">{id === "dara" ? <DaraOutline /> : <Sparkles size={17} />}</div><div className="dara-answer"><strong>{id === "dara" ? partnerName : "DaraOS"}</strong>
                {flow && !finished && <p role="status">
                  整理（DE）· {statuses[flow.transform_status] ?? flow.transform_status} → 分析（DA）· {flow.analysis_status
                    ? statuses[flow.analysis_status] ?? flow.analysis_status : workflowEnded ? "未开始" : "等待整理"}
                </p>}
                {active?.project_id && item.status === "succeeded" && item.workbook_formula && capabilities.workbook_formulas === 1 &&
                  <div className="dara-project-toolbar"><DownloadFormula client={client} project={active.project_id} cid={active.id}
                    message={item.id} revision={item.workbook_formula.revision} source={item.workbook_formula.source_id}/></div>}
                {trace && <HarnessSearchTrace key={searchEnded ? "result" : "live"} trace={trace} ended={searchEnded}>
                  {taskButton}
                </HarnessSearchTrace>}
                {answer ? renderText(answer) : !failure && !trace && !flow && !finished && !(item.workspace_wait && !item.task_id) && <p role="status">
                  {statuses[item.status ?? "queued"] ?? item.status}{item.queue_position ? ` · 排队第 ${item.queue_position} 位` : ""}
                </p>}
                {active && <WorkspaceMessageDetails key={active.id + "/" + item.id + "/" + accessVersion}
                  client={client} conversationId={active.id} message={item}
                  localProject={localEvidenceFolder && capabilities.local_workspace_wait_resume === 1 ? active.project_id : undefined}
                  onRefresh={refreshAfterWorkspaceWait} />}
                {!failure && !trace && !finished && item.progress && <p role="status">
                  {item.progress.status === "running" ? "当前步骤" : "最近步骤"} · {item.progress.label} ·
                  {" "}{statuses[item.progress.status] ?? (item.progress.status === "needs_approval" ? "等待审批" : "等待确认")}
                </p>}
                {failure && FailureIcon ? <div className="dara-data-failure" role="group" aria-label={failure.title}>
                  <FailureIcon size={17} aria-hidden="true" />
                  <div role="status"><strong>{failure.title}</strong><p>{failure.next}</p></div>
                  <div className="dara-data-failure-actions">{taskButton}{retryButton}</div>
                </div> : retryButton}
                {item.status === "queued" && active && user?.mode === "text" && <button type="button" className="dara-secondary" onClick={async () => {
                  const extra = window.prompt("补充到这条正在排队的消息")?.trim();
                  if (extra) try {await client.write(messagePath(active.id) + "/" + pathId(user.id) + "/supplement", "POST", {text: extra}, key());}
                  catch (e) {setError(String(e));}
                }}>补充信息</button>}
                {flow && workflowEnded && <>{workflowIssue?.message && <p>{workflowIssue.message}</p>}
                  {active && !anchor && !!flow.analysis_task_id && user?.position === latestUserPosition &&
                    <button type="button" className="dara-secondary" disabled={!!restartingWorkflow}
                      onClick={() => { void restartWorkflow(flow, active.id, true); }}>
                      {restartingWorkflow === flow.id ? "正在提交…" : "重试分析"}
                    </button>}
                  {active && <button type="button" className="dara-secondary" disabled={!!restartingWorkflow}
                    onClick={() => { void restartWorkflow(flow, active.id); }}>
                    {restartingWorkflow === flow.id ? "正在提交…" : "用原表重跑"}
                  </button>}
                </>}
                {active && !combinedPrep && <HarnessArtifacts client={client} conversation={active} message={item} mode={user?.mode}
                  renderFullText={trace ? renderText : undefined} flow={flow?.analysis_task_id === item.task_id ? flow : undefined} />}
                {recoveryControl(item, true)}
                {!trace && !failure && taskButton}
                {capabilities.personal_advice === 1 && item.status === "succeeded" && (trace || subscribeWeather) &&
                  <div className="dara-recovery-buttons">
                    {trace && <AdviceButton client={client} />}
                    {subscribeWeather && <button type="button" className="dara-secondary"
                      onClick={() => go("/scheduled?new=weather", true)}>订阅每日天气</button>}
                  </div>}
              </div>
              {item.status === "succeeded" && <MessageActions value={item.reaction ?? undefined} onReact={emoji => { void react(item, emoji); }}
                onReply={() => pickReply(item)} onCopy={!combinedPrep && (answer || item.full_text_url) ? async () => {
                  const text = item.preview_truncated && item.full_text_url ? await client.artifact(item.full_text_url) : answer;
                  if (!text || !navigator.clipboard) throw new Error("当前无法复制");
                  await navigator.clipboard.writeText(text);
                } : undefined} />}
            </div></section>;
          })}
          {unreconciled.map(item => <section className="dara-turn" key={item.request}>
            <div className="dara-user-message">
              <p>{item.text}</p>
              <small role="status">{item.status === "sending" ? "正在发送…" : item.status === "accepted" ? "已提交" : "未确认受理"}</small>
            </div>
          </section>)}
          {showFeishuHistory && <FeishuSendHistory history={feishuHistory}
            inspect={record => setFeishuDraft({ scope: draftKey, text: record.text, record })} />}
        </div></div>}
        <div className={id ? "dara-thread-composer" : "dara-home"}><div className={id ? "" : "dara-home-inner"}>
          {!id && <h1>{project ? projects.items.find(value => value.id === project)?.name ?? "项目对话" : "今天想聊些什么？"}</h1>}
          <ComposerForm onFiles={sending || workspaceBinding ? undefined : dropFiles} onSubmit={event => { void send(event); }}
            onDirectoryDrop={() => {
              closeComposerMenu();
              setError(canOpenLocalProject ? "请从侧栏的项目入口添加文件夹。聊天附件只能添加文件。" : "聊天附件只能添加文件，请选择单个文件。");
            }}>
            {waitingOnDevice && <p className="dara-harness-source">这条会话正在等待本机设备。可在原消息查看或取消，也可切换到其他会话。</p>}
            {activeProject && <WorkspaceComposer key={draftKey + "/" + activeProject + "/" + accessVersion}
              client={client} projectId={activeProject} conversationId={currentConversation} capabilities={capabilities}
              selection={workspaceBinding} blocked={workspaceBlocked} onSelect={binding => {
                setWorkspaceInput(binding ? { draft: draftKey, binding } : undefined);
              }} />}
            {localEvidenceFolder && capabilities.local_workspace_snapshots === 1 && activeProject && active && !anchor &&
              <LocalEvidenceComposer key={active.id + "/" + accessVersion} client={client} projectId={activeProject}
                conversationId={active.id} question={text} suggestedPaths={evidencePaths} blocked={workspaceBlocked || !!workspaceBinding}
                onSubmitted={() => {
                  setDiscoveryDraft(undefined);
                  setText(""); follow.current = true;
                  setTimelineRefresh(value => value + 1);
                  void refreshNavigation().catch(() => {});
                }} />}
            {handoffDraft && <p className="dara-harness-source">
              {handoffDraft.kind === "evidence" ? "待核对 " + handoffDraft.paths.length + " 份本机文本"
                : !currentConversation ? "已带入核算草稿，先打开项目会话" : "已带入文件，打开核算后核对版本"}
              <button type="button" className="dara-chip" onClick={() => setDiscoveryDraft(undefined)}>清除本机选择</button>
            </p>}
            {localConnection === true && activeProject && !id &&
              (localEvidenceFolder && capabilities.local_workspace_snapshots === 1 || Boolean(handoffDraft)) &&
              <button type="button" className="dara-secondary" disabled={workspaceBlocked || !!workspaceBinding}
                onClick={() => void openEvidenceConversation()}>新建项目资料对话</button>}
            {reuseChoice?.draft === draftKey && reuseChoice.question === text.trim() && !selection?.length && !parent &&
              <div role="group" aria-label="选择要重新分析的数据">
                <p className="dara-harness-source">{reuseChoice.message || "请选择要复用的数据。"}<button type="button"
                  disabled={sending} onClick={() => setReuseChoice(undefined)}>取消</button></p>
                <div className="dara-harness-selected-files">{reuseChoice.items.map(item => <button key={item.message_id}
                  type="button" className="dara-chip" disabled={sending} onClick={() => void send(undefined, item.message_id)}>
                  {item.inputs.map(({name, revision}) => name + (revision === undefined ? "" : " · 版本 " + revision)).join("、")}
                </button>)}</div>
              </div>}
            {parent && <p className="dara-harness-source">
              <span>{replyTarget?.status === "unavailable" ? "引用内容已不可用" :
                replyTarget?.text || replyTarget?.notice?.topic || "引用选中的消息"}</span>
              <button type="button" onClick={() => setParent(undefined)}>取消引用</button></p>}
            {selectedSkill && <div className="dara-harness-current-skill"><button type="button" className="dara-selected-skill"
              aria-label="清除已选技能" disabled={sending} onClick={() => chooseSkill(selectedSkill.id)}>{selectedSkill.label}<X size={14} aria-hidden="true" /></button></div>}
            <SelectedAttachments files={selections} active={sourceKind} busy={sending} remove={removeSource} retry={(kind, id) => void retryUpload(kind, id)} />
            {readingQuote === quoteScope && <p role="status">正在本机读取文本…</p>}
            {quote && <TextQuotePreview quote={quote.file} blocked={quoteBlocked} waiting={Boolean(quote.attempt)}
              canSave={canSaveInLocalFolder} busy={sending}
              remove={() => { setQuoteDraft(undefined); setError(""); }}
              retry={() => void sendTextQuote()} save={() => setQuoteDraft({ ...quote, dialog: "save" })} />}
            {quoteTooLong && <p role="alert">问题、引用和说明合计超过 8000 字。请缩短问题或更换文本文件。</p>}
            <input ref={textInput} type="file" aria-label="选择引用文本文件" hidden accept=".txt,.md"
              onChange={event => {
                const files = Array.from(event.currentTarget.files ?? []);
                event.currentTarget.value = "";
                void selectTextQuote(files);
              }} />
            <input ref={tableInput} type="file" multiple={tableLimit > 1} aria-label="选择本机数据表" hidden accept={attachmentFormats.table}
              onChange={event => { const files = Array.from(event.currentTarget.files ?? []); event.currentTarget.value = ""; chooseFiles("table", files); }} />
            {canAddImage && <input ref={imageInput} type="file" aria-label="选择本机图片" hidden accept={attachmentFormats.image}
              onChange={event => { const files = Array.from(event.currentTarget.files ?? []); event.currentTarget.value = ""; chooseFiles("image", files); }} />}
            <textarea ref={editor} onPaste={pasteImage} aria-label="消息" placeholder={id === "dara" ? `给 ${partnerName} 发消息` : "给 DaraOS 发消息"} rows={2} value={text} maxLength={8000}
              disabled={(sending && !outgoing.some(item => item.status === "sending")) || Boolean(quote?.attempt)}
              onChange={event => { setText(event.target.value); setReuseChoice(undefined); }}
              onKeyDown={event => {
                if (event.key === "Enter" && !event.shiftKey && !event.nativeEvent.isComposing && event.keyCode !== 229) {
                  event.preventDefault(); event.currentTarget.form?.requestSubmit();
                }
              }} />
            <div className="dara-compose-actions">
              <button type="button" className="dara-icon dara-attach" aria-label="添加附件" aria-haspopup="dialog"
                aria-expanded={composerMenu === "attachments"} aria-controls={composerMenu === "attachments" ? "dara-composer-attachments" : undefined}
                data-composer-trigger="attachments" disabled={sending || !!workspaceBinding}
                onClick={() => setComposerMenu(menu => menu === "attachments" ? undefined : "attachments")}><Plus size={20} /></button>
              <div className="dara-harness-shortcuts" aria-label="常用技能">
                {skills.filter(skill => skill.enabled).map(shortcut)}
              </div>
              <button type="button" className="dara-chip dara-harness-more-skills" aria-label="更多技能" aria-haspopup="dialog"
                aria-expanded={composerMenu === "skills"} aria-controls={composerMenu === "skills" ? "dara-composer-skills" : undefined}
                data-composer-trigger="skills" disabled={sending || !!workspaceBinding}
                onClick={() => setComposerMenu(menu => menu === "skills" ? undefined : "skills")}><Puzzle size={16} /><span>更多技能</span></button>
              {canOpenFeishu && <button type="button" className="dara-chip" disabled={sending}
                onClick={() => { closeComposerMenu(); setFeishuDraft({ scope: draftKey, text: "" }); }}>发到飞书</button>}
              <button type="submit" aria-label="发送" className="dara-send"
                disabled={!canSend}><ArrowUp size={20} /></button>
            </div>
            {composerMenu && <ComposerPopover kind={composerMenu} close={closeComposerMenu}>
              {composerMenu === "skills" ? <SkillList entries={skills} selected={skillId} select={chooseSkill} busy={sending}
                loading={!catalog && !catalogError} error={catalogError} retry={() => setCatalogRetry(count => count + 1)} focusSearch />
                : <AttachmentMenu singleTable={tableLimit === 1} canAddTable={Boolean(preferredTable)} canAddImage={canAddImage} hasProject={Boolean(activeProject)}
                  selectFile={kind => { closeComposerMenu(); (kind === "table" ? tableInput : imageInput).current?.click(); }}
                  selectText={() => { closeComposerMenu(); textInput.current?.click(); }}
                  textUnavailable={quote ? "请先移除当前引用" : readingQuote === quoteScope ? "正在读取文本" : quoteBlocked ? "请先清除其他输入" : ""}
                  selectProject={openProjectPicker} skills={skills} selectSkill={chooseSkill} selected={skillId}
                  loading={!catalog && !catalogError} error={catalogError} retry={() => setCatalogRetry(count => count + 1)} />}
            </ComposerPopover>}
          </ComposerForm>
        </div></div>
      </>}
    </main>
    {visibleFeishuDraft && <FeishuSendDialog key={visibleFeishuDraft.scope + "/" + (visibleFeishuDraft.record?.id ?? "preview")}
      client={client} draft={visibleFeishuDraft} close={closeFeishu} onChange={refreshFeishu}
      onPreview={value => void submitFeishuPreview(value, visibleFeishuDraft.original)}
      openSettings={() => { closeFeishu(); openSettings(); }} />}
    {quote?.dialog === "send" && <ConfirmTextQuote message={quoteMessage}
      close={() => setQuoteDraft({ ...quote, dialog: undefined })} send={() => void sendTextQuote()} />}
    {quote?.dialog === "save" && activeProject && canSaveInLocalFolder &&
      <SaveTextQuote client={client} project={activeProject} quote={quote.file}
        close={() => setQuoteDraft({ ...quote, dialog: undefined })} />}
    {(settings || workspaceEntry?.panel === "settings") && <HarnessSettings feishuLogin={feishuLogin} client={client} dara={dara?.id} me={me} onMe={onMe} close={() => {
      setSettings(false);
      setShowDevicesFirst(false);
      if (workspaceEntry?.panel === "settings") navigate("/", { replace: true });
    }} signOut={() => localSession.release(signOut)} onRestore={refreshNavigation} devices={capabilities.workspace_management === 1}
      personalAdvice={capabilities.personal_advice === 1}
      localSession={capabilities.local_session === 1 ? localSession : undefined} showDevicesFirst={showDevicesFirst}
      localDeviceBridge={capabilities.local_device_bridge === 1} projects={projects.items} onAccessChange={refreshAfterDeviceChange}
      onProjectAccess={item => setFileProject({ ...item, showDevices: true })} />}
    {taskDetails && <HarnessTaskPanel key={taskDetails.id} id={taskDetails.id} failureTitle={taskDetails.failureTitle}
      client={client} close={() => setTaskDetails(undefined)} />}
    {fileProject && <HarnessProjectFiles key={fileProject.id} project={fileProject} client={client} showDevices={fileProject.showDevices}
      capabilities={capabilities} localConnection={localConnection} accessVersion={accessVersion} onLocalVisit={updateLocalVisits}
      onDiscoveryHandoff={value => bringDiscoveredFile(fileProject.id, value)}
      onAccessChange={refreshAfterDeviceChange}
      capabilityLoading={!catalog && !catalogError} capabilityError={catalogError} retryCapabilities={() => setCatalogRetry(count => count + 1)} close={() => setFileProject(undefined)} analyze={s => {
      setProject(fileProject.id); go("/");
      chooseSources("table", [{sourceId: s.id, label: s.name || s.path, revision: s.revision}], true);
      setFileProject(undefined);
    }}/>}
    {projectEntryId && entryProject?.id === projectEntryId && <HarnessProjectFiles key={projectEntryId} project={entryProject} client={client}
      capabilities={capabilities} localConnection={localConnection} accessVersion={accessVersion} onLocalVisit={updateLocalVisits}
      onDiscoveryHandoff={value => bringDiscoveredFile(entryProject.id, value)}
      onAccessChange={refreshAfterDeviceChange}
      capabilityLoading={!catalog && !catalogError} capabilityError={catalogError} retryCapabilities={() => setCatalogRetry(count => count + 1)} close={() => navigate("/", { replace: true })} analyze={source => {
        setProject(entryProject.id); go("/");
        chooseSources("table", [{sourceId: source.id, label: source.name || source.path, revision: source.revision}], true);
      }} />}
    {workspaceEntry?.panel === "projects" && (!projectEntryId || entryProject?.id !== projectEntryId) && projectName === undefined && !projectEntryOpen &&
      <Dialog title={projectEntryId ? "项目数据" : "项目"} close={() => navigate("/", { replace: true })}>
        <div className="dara-harness-settings-body">
          {projectEntryId ? (entryProjectError?.id === projectEntryId ? <p role="alert">{entryProjectError.message}</p>
            : <p role="status">正在读取项目…</p>) : <>
            {!projects.items.length && <p>暂无项目。</p>}
            <button type="button" className="dara-secondary" onClick={addProject}>新建项目</button>
            {projects.items.map(value => <Link key={value.id} className="dara-secondary" to={"/projects/" + pathId(value.id)}>{value.name}</Link>)}
          </>}
        </div>
      </Dialog>}
    {visibleClear && <Dialog title="清空「你的 Dara」对话历史"
      close={() => { if (!clearRequest.current) setClearDecision(undefined); }}>
      <div className="dara-harness-settings-body">
        <p>清空后无法从对话中恢复。已保存的长期记忆会保留，尚未保存的相关记忆建议可能失效。</p>
        {visibleClear.error && <p className="dara-danger-text" role="alert">{visibleClear.error}</p>}
        {clearingCurrent && <p role="status">正在清空对话历史…</p>}
        <div className="dara-recent-rename-actions">
          <button type="button" className="dara-secondary" autoFocus disabled={clearingCurrent}
            onClick={() => setClearDecision(undefined)}>取消</button>
          <button type="button" className="dara-secondary dara-danger-text" disabled={clearingCurrent || sending}
            onClick={() => void clearDaraHistory()}>确认清空</button>
        </div>
      </div>
    </Dialog>}
    {recentDecision && <Dialog title={recentDecision.action === "rename" ? "重命名对话" : "永久删除对话"}
      close={() => { if (!recentActionBusy) setRecentDecision(undefined); }}>
      <form className="dara-harness-settings-body dara-recent-rename" onSubmit={event => { void submitRecentDecision(event); }}>
        {recentDecision.action === "rename"
          ? <label>对话名称<input value={recentName} onChange={event => setRecentName(event.target.value)}
              maxLength={120} required autoFocus disabled={recentActionBusy}/></label>
          : <p>确认永久删除「{recentDecision.conversation.title}」？删除后无法从已归档对话恢复。</p>}
        {recentActionError && <p role="alert" className="dara-danger-text">{recentActionError}</p>}
        <div className="dara-recent-rename-actions">
          <button type="button" className="dara-secondary" disabled={recentActionBusy} onClick={() => setRecentDecision(undefined)}>取消</button>
          <button type="submit" className={recentDecision.action === "delete" ? "dara-secondary dara-danger-text" : "dara-primary"}
            disabled={recentActionBusy || (recentDecision.action === "rename" && !recentName.trim())}>
            {recentDecision.action === "delete" ? "永久删除" : "保存"}
          </button>
        </div>
      </form>
    </Dialog>}
    {projectSettings && <HarnessProjectSettings client={client} project={projectSettings} capabilities={capabilities}
      connected={localConnection} close={() => setProjectSettings(undefined)}
      data={showDevices => { setFileProject({ ...projectSettings, showDevices }); setProjectSettings(undefined); }}
      saved={updated => {
        setProjects(page => ({ ...page, items: page.items.map(item => item.id === updated.id ? updated : item) }));
        setEntryProject(item => item?.id === updated.id ? updated : item);
        setProjectSettings(undefined);
      }} />}
    {searchOpen && active && <Dialog title="搜索当前对话" className="dara-search-dialog" close={() => setSearchOpen(false)}><div className="dara-harness-settings-body">
      <form onSubmit={e => {e.preventDefault(); void searchMessages();}}>
        <input aria-label="关键词" placeholder="输入关键词搜索消息" autoFocus required maxLength={160}
          value={searchText} onChange={e => setSearchText(e.target.value)}/>
        <button type="submit" className="dara-primary" disabled={!searchText.trim()}>查找</button>
      </form>
      {hits && !hits.items.length && <p>没有匹配的消息。</p>}{hits?.items.map(hit => <article key={hit.user.id}><p>{hit.user.text}</p><p>{hit.reply.text}</p>{hit.reply.status === "succeeded" && <button className="dara-secondary" onClick={() => {
        setSearchOpen(false); pickReply(hit.reply);
      }}>引用回复</button>}</article>)}{hits?.before && searched === searchText.trim() && <button className="dara-secondary" onClick={() => void searchMessages(true)}>更多结果</button>}
    </div></Dialog>}
    {reminder && active && <HarnessReminder client={client} conversation={active.id} message={reminder} close={() => setReminder(undefined)}
      reply={() => pickReply(reminder)} />}
    {directoryOpen && <Dialog title="技能列表" close={closeDirectory} className="dara-harness-settings dara-harness-skill-dialog">
      <div className="dara-harness-settings-body">
        <SkillList entries={skills} selected={skillId} select={chooseSkill} busy={sending}
          loading={!catalog && !catalogError} error={catalogError} retry={() => setCatalogRetry(count => count + 1)} />
      </div>
    </Dialog>}
    {pickerProject && <Dialog title="选择项目数据表" close={() => setPickerProject(undefined)} className="dara-harness-settings dara-table-picker">
      <div className="dara-harness-settings-body">
        {!sources && !sourceError && <p role="status">正在读取项目数据表…</p>}
        {sourceError && <p role="alert">{sourceError}</p>}
        {tableLimit === 1 && <p>本机单表预览每次处理一张表。</p>}
        {sources?.length === 0 && <p>项目中暂无可分析的数据表。</p>}
        {sources?.map(source => {
          const added = selections.table?.some(item => "sourceId" in item && item.sourceId === source.id);
          const full = (selections.table?.length ?? 0) + checkedSources.length >= tableLimit;
          return <label className="dara-table-choice" key={source.id}><input type="checkbox"
            disabled={added || (!checkedSources.includes(source.id) && full)}
            checked={!!added || checkedSources.includes(source.id)} onChange={event => setCheckedSources(current =>
              event.target.checked ? [...current, source.id] : current.filter(id => id !== source.id))} /> {source.name || source.path}
            {capabilities.table_input_revisions === 1 && source.revision !== undefined && " · 版本 " + source.revision}</label>;
        })}
        {!!sources?.length && <footer className="dara-dialog-actions">
          <button type="button" className="dara-secondary" onClick={() => setPickerProject(undefined)}>取消</button>
          <button type="button" className="dara-primary" disabled={!checkedSources.length}
          onClick={() => chooseSources("table", sources.filter(source => checkedSources.includes(source.id)).map(source =>
            ({ sourceId: source.id, label: source.name || source.path, revision: source.revision })))}>添加所选数据表</button></footer>}
      </div>
    </Dialog>}
    {projectEntryOpen && canOpenLocalProject && <HarnessLocalFolderProject key={localSession.state?.status ?? "unknown"}
      client={client} session={localSession} onEmpty={openProjectForm} onOpened={enterLocalProject}
      openSettings={openLocalDeviceSettings} close={() => setProjectEntryOpen(false)} />}
    {projectName !== undefined && <Dialog title="新建项目" close={() => setProjectName(undefined)}>
      <form className="dara-dialog-form" onSubmit={event => {
        event.preventDefault();
        void client.write<Project>("/projects", "POST", { name: projectName.trim() }).then(value => {
          setProjectName(undefined); setProject(value.id); go("/");
        }).catch(error => setError(String(error)));
      }}><label>项目名称<input required maxLength={80} value={projectName} onChange={event => setProjectName(event.target.value)} /></label>
        <footer><button type="button" className="dara-secondary" onClick={() => setProjectName(undefined)}>取消</button>
          <button type="submit" className="dara-primary" disabled={!projectName.trim()}>创建</button></footer></form>
    </Dialog>}
  </div>;
}
