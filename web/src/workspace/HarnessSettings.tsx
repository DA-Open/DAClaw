import { HarnessAccountDeviceManagement } from "./HarnessDeviceManagement";
import { HarnessFeishuSettings } from "./HarnessFeishuSettings";
import { useEffect, useRef, useState } from "react";
import { Archive, Bell, Brain, CircleUser, Cpu, Info, Laptop, Radio, Search, Send } from "lucide-react";
import { Dialog } from "./components";
import { HarnessAccountAvatar } from "./HarnessAccountAvatar";
import { HarnessArchivedSettings } from "./HarnessArchivedSettings";
import { HarnessBuildSettings } from "./HarnessBuildSettings";
import { HarnessMemorySettings } from "./HarnessMemorySettings";
import { HarnessModelSettings } from "./HarnessModelSettings";
import { HarnessWatchSettings } from "./HarnessWatchSettings";
import { SettingsGroup, SettingsRow } from "./HarnessSettingsLayout";
import type { BrowserSession, HarnessClient, Me, Page, Project, Watch } from "./harnessClient";
import type { LocalSessionControls } from "./useHarnessLocalSession";
import { desktopBridge } from "./desktopSession";

const sections = {
  个人信息: { icon: CircleUser, description: "设置在对话中显示的昵称和头像。" },
  记忆: { icon: Brain, description: "决定 Dara 在对话中使用哪些个人偏好，并管理已经记录的内容。" },
  已归档对话: { icon: Archive, description: "从归档中恢复对话后，它会重新出现在侧栏。" },
  模型: { icon: Cpu, description: "个人模型用于文本聊天和 Dara 对话。数据专家和主动任务使用部署模型。" },
  主动服务: { icon: Radio, description: "管理个人提醒，查看关注任务的调度状态。" },
  关注: { icon: Bell, description: "管理关注指标的触发方式和提醒频率。" },
  设备: { icon: Laptop, description: "查看配对设备、所属项目和设备授权。" },
  飞书: { icon: Send, description: "选择用哪个机器人接收 Dara 提醒。" },
  版本: { icon: Info, description: "查看当前版本，按需检查更新。" },
} as const;
type Section = keyof typeof sections;
const loginMethods = { feishu: "飞书登录", bearer: "访问令牌", local_session: "本机浏览器登录" };
type AccountIdentity = { account_id: string; login_method: keyof typeof loginMethods };
const sectionNames = Object.keys(sections) as Section[];
const avatarTypes = ["image/png", "image/jpeg", "image/webp"];
const avatarLimit = 1024 * 1024;

type RuntimeStatus = {
  scheduler: { at: string; error?: string | null } | null;
  subscriptions: { id: string; state: string; next_check_at?: string; next_check_reason?: string; last_check?: string }[];
};
const runtimeLabels: Record<string, string> = {
  not_due: "等待触发", paused: "已暂停", failed: "检查失败", checking: "检查中",
  result_ready: "已有提醒", silent: "上次检查未产生提醒", revoked: "关注已取消",
};

export function HarnessSettings({ feishuLogin, client, dara, me, onMe, close, signOut, onRestore, devices, localDeviceBridge, localSession,
  showDevicesFirst, personalAdvice,
  projects, onAccessChange, onProjectAccess }: {
  onProjectAccess: (project: Project) => void;
  client: HarnessClient; dara?: string; me: Me; onMe: (value: Me) => void; close: () => void; signOut: () => Promise<void>;
  onRestore: () => Promise<void>; feishuLogin: boolean;
  devices: boolean; localDeviceBridge: boolean; projects: Project[]; onAccessChange: () => void;
  localSession?: LocalSessionControls; showDevicesFirst?: boolean; personalAdvice?: boolean;
}) {
  const [section, setSection] = useState<Section>(showDevicesFirst ? "设备" : "个人信息");
  const [filter, setFilter] = useState("");
  const [nickname, setNickname] = useState(me.nickname);
  const [avatar, setAvatar] = useState(me.avatar ?? null);
  const [readingAvatar, setReadingAvatar] = useState(false);
  const avatarInput = useRef<HTMLInputElement>(null);
  const [watches, setWatches] = useState<Watch[]>();
  const [browserSession, setBrowserSession] = useState<BrowserSession>();
  const [identity, setIdentity] = useState<AccountIdentity>();
  const [pairingCode, setPairingCode] = useState("");
  const [status, setStatus] = useState("");
  const [runtime, setRuntime] = useState<RuntimeStatus>();
  const [busy, setBusy] = useState(false);
  const managedLocal = desktopBridge?.managedLocal === true;

  useEffect(() => {
    const ctrl = new AbortController();
    const signal = ctrl.signal;
    const report = (error: unknown) => { if (!signal.aborted) setStatus(String(error)); };
    if (section === "个人信息") void client.get<AccountIdentity>("/me/session", signal).then(value => {
      if (!signal.aborted) setIdentity(value);
    }).catch(report);
    if (section === "个人信息" || (section === "版本" && !desktopBridge)) void client.browserSession(signal).then(value => {
      if (!signal.aborted) setBrowserSession(value);
    }).catch(() => {});
    return () => ctrl.abort();
  }, [client, section]);

  async function run(action: () => Promise<void>, success = "已保存") {
    setBusy(true);
    setStatus("");
    try {
      await action();
      setStatus(success);
    } catch (error) {
      setStatus(String(error));
    } finally {
      setBusy(false);
    }
  }

  async function readAvatar(file: File) {
    if (!avatarTypes.includes(file.type) || file.size > avatarLimit) {
      setStatus("请选择 1 MB 以内的 PNG、JPEG 或 WebP 图片。");
      return;
    }
    setReadingAvatar(true);
    setStatus("");
    try {
      const reader = new FileReader();
      const data = await new Promise<string>((resolve, reject) => {
        reader.onload = () => resolve(String(reader.result));
        reader.onerror = () => reject(reader.error);
        reader.readAsDataURL(file);
      });
      const image = new Image();
      image.src = data;
      await image.decode();
      if (image.naturalWidth * image.naturalHeight > 12_000_000) {
        setStatus("请选择像素总数不超过 1200 万的头像图片。");
        return;
      }
      setAvatar(data);
    } catch {
      setStatus("无法读取这张头像图片。");
    } finally {
      setReadingAvatar(false);
    }
  }

  function button(label: string, action: () => void) {
    return <button type="button" className="dara-secondary" disabled={busy} onClick={action}>{label}</button>;
  }

  return <Dialog title="设置" close={close} className="dara-account-settings">
    <aside className="dara-settings-side"><label className="dara-settings-search"><Search size={16}/><input aria-label="搜索设置" placeholder="搜索设置" value={filter} onChange={e => setFilter(e.target.value)} /></label>
    <nav aria-label="设置分类">{sectionNames.filter(name => name !== "设备" || devices || localSession).filter(name => name.includes(filter.trim())).map(name => {
      const Icon = sections[name].icon;
      return <button type="button" key={name} disabled={busy} aria-pressed={section === name}
        onClick={() => {
          if (section === name) return;
          setSection(name); setStatus("");
        }}><Icon size={17}/>{name}</button>;
    })}{!sectionNames.some(name => name.includes(filter.trim())) && <p>没有匹配的设置</p>}</nav></aside>
    <section className="dara-harness-settings-body dara-settings-pane" aria-label={section} key={section}>
      <div className="dara-settings-page-title"><h2>{section}</h2><p>{managedLocal && feishuLogin && section === "模型"
        ? "与网页版共用模型配置，修改后两端同时生效。"
        : managedLocal && section === "模型"
        ? "启用的个人模型用于本机聊天和需要模型的数据任务。固定计算可直接在本机执行。"
        : sections[section].description}</p></div>
      {section === "设备" && <>
        {localSession && <LocalSessionSettings session={localSession} />}
        {devices && <HarnessAccountDeviceManagement client={client} management={devices} localDeviceBridge={localDeviceBridge} appLocalSession={!!localSession}
          projects={projects} onChange={onAccessChange} onProjectAccess={project => { close(); onProjectAccess(project); }} />}
      </>}
      {section === "已归档对话" && <HarnessArchivedSettings client={client} onRestore={onRestore} />}
      {section === "个人信息" && <form onSubmit={event => {
        event.preventDefault();
        if (busy || readingAvatar) return;
        void run(async () => {
          const changes: { nickname?: string; avatar?: string | null } = {};
          if (nickname.trim() !== me.nickname) changes.nickname = nickname;
          if (avatar !== (me.avatar ?? null)) changes.avatar = avatar;
          const saved = await client.write<Me>("/me", "PATCH", changes);
          setNickname(saved.nickname);
          setAvatar(saved.avatar ?? null);
          onMe(saved);
        });
      }}>
        <SettingsGroup title="个人资料">
        <SettingsRow title="头像" description="用于侧栏和账号设置" controls={<div className="dara-harness-profile-photo">
          <button type="button" className="dara-harness-avatar-upload" aria-label="上传头像" title="上传头像"
            disabled={busy || readingAvatar} onClick={() => avatarInput.current?.click()}>
            <HarnessAccountAvatar avatar={avatar} />
          </button>
          <input ref={avatarInput} type="file" accept={avatarTypes.join(",")} aria-label="选择本地头像"
            className="dara-visually-hidden" tabIndex={-1} disabled={busy || readingAvatar} onChange={event => {
              const file = event.currentTarget.files?.[0];
              event.currentTarget.value = "";
              if (file) void readAvatar(file);
            }} />
        </div>} />
        <SettingsRow title={<label htmlFor="dara-settings-nickname">昵称</label>} controls={
          <input id="dara-settings-nickname" autoComplete="off" maxLength={80} value={nickname} disabled={busy}
            onChange={event => setNickname(event.target.value)} />
        } />
        </SettingsGroup>
        <div className="dara-settings-form-actions">
          <button className="dara-primary" type="submit" disabled={busy || readingAvatar}>保存个人信息</button>
        </div>
        <SettingsGroup title="当前账号">
          {identity && <>
            <SettingsRow title="登录方式" controls={<span>{managedLocal && !feishuLogin ? "本机私有账号" : loginMethods[identity.login_method] ?? "未知"}</span>} />
            <SettingsRow title="账号标识" description={<span title={identity.account_id}>{identity.account_id.slice(0, 12)}…{identity.account_id.slice(-6)}</span>}
              controls={button("复制账号标识", () => { void run(() => navigator.clipboard.writeText(identity.account_id), "已复制账号标识"); })} />
          </>}
          {!managedLocal && !feishuLogin && browserSession?.available && <SettingsRow title="本人账号" description={browserSession.remembered
            ? "此浏览器可自动恢复本人登录。切换账号会结束这次登录。"
            : "可在此浏览器保留登录，重新打开网页时直接进入本人账号。"}
            controls={browserSession.remembered ? <span>已保持登录</span> : button("在此浏览器保持登录", () => {
              void run(async () => setBrowserSession(await client.write<BrowserSession>("/me/browser-session", "POST")), "已保持本人登录");
            })} />}
          {!feishuLogin && browserSession?.available && browserSession.pairing_admin !== false &&
          <SettingsRow title={managedLocal ? "在本机浏览器打开 DaraOS" : "在另一浏览器使用本人账号"}
            description={managedLocal
              ? "桌面运行时，可在本机浏览器使用同一账号的项目和对话。本机原件操作仍需在桌面批准。"
              : "生成的配对码在 5 分钟内有效，只能用一次。"}
            controls={button("生成配对码", () => {
              void run(async () => {
                const value = await client.write<{ code: string }>("/me/browser-pairing/code", "POST");
                setPairingCode(value.code);
              }, "");
            })}>
            {managedLocal && <div className="dara-harness-row">
              <span>{window.location.origin}</span>
              {button("复制浏览器地址", () => {
                void run(() => navigator.clipboard.writeText(window.location.origin), "已复制浏览器地址");
              })}
            </div>}
            {pairingCode && <div className="dara-harness-row">
              <output aria-label="本人配对码">{pairingCode}</output>
              {button("复制配对码", () => { void run(() => navigator.clipboard.writeText(pairingCode), "已复制配对码"); })}
              {managedLocal && <span>在浏览器选择「使用本人账号」并输入配对码。配对码 5 分钟内有效，只能使用一次。</span>}
            </div>}
          </SettingsRow>}
          {managedLocal && feishuLogin && <SettingsRow title="桌面应用" description="与网页共用账号。本机文件夹仍需单独授权。"
            controls={button("退出登录", () => { void run(signOut, ""); })} />}
          {!managedLocal && <SettingsRow title="切换账号" description={feishuLogin ? "返回登录页。换浏览器时，也可以用同一飞书账号登录。" : "返回登录页，使用另一账号连接。"}
            controls={button("切换账号", () => { void run(signOut, ""); })} />}
        </SettingsGroup>
      </form>}
      {section === "模型" && <HarnessModelSettings client={client} localMode={managedLocal && !feishuLogin} />}
      {section === "记忆" && <HarnessMemorySettings client={client} enabled={me.use_memory} busy={busy} personalAdvice={personalAdvice}
        onToggle={() => void run(async () =>
          onMe(await client.write<Me>("/me", "PATCH", { use_memory: !me.use_memory })))} />}
      {section === "主动服务" && <>
        <SettingsGroup title="个人提醒">
          <SettingsRow title="主动提醒" description={<>
            {me.proactive_paused ? "你的主动提醒已暂停。" : "你的主动提醒已开启。"}{" "}
            {me.global_paused ? "部署管理员已暂停主动服务。" : me.scope_paused ? "当前范围的主动服务已暂停。" : undefined}
          </>} controls={button(me.proactive_paused ? "恢复我的主动服务" : "暂停我的主动服务", () => {
            void run(async () => onMe(await client.write<Me>("/me/proactive-pause", "PUT", { paused: !me.proactive_paused })));
          })} />
          <SettingsRow title="调度状态" description="关注会在数据变化时检查，也可改用定时巡检。" controls={button("查看调度状态", () => {
            void run(async () => {
              const [current, watchList] = await Promise.all([
                client.get<RuntimeStatus>("/runtime/status"), client.get<Page<Watch>>("/me/watches"),
              ]);
              setWatches(watchList.items);
              setRuntime(current);
            }, "");
          })}>
            {runtime && <div>
              <p>{runtime.scheduler?.at
                ? `调度器最近心跳 · ${new Date(runtime.scheduler.at).toLocaleString()}${runtime.scheduler.error ? " · 该轮运行发生错误" : ""}`
                : "当前服务未取得调度器心跳。"} 心跳只用于报告进程状态。</p>
              {!watches?.length && <p>暂无个人关注任务。</p>}{watches?.map(watch => {
                const check = runtime.subscriptions.find(row => row.id === watch.id);
                if (!check) return null;
                return <div className="dara-settings-runtime-entry" key={watch.id}><strong>{watch.metric || watch.goal}</strong>
                  <p>{runtimeLabels[check.state] ?? "状态未知"}</p>
                  {check.last_check && <p>上次调度判定 · {new Date(check.last_check).toLocaleString()}</p>}
                  {check.next_check_at && <p>下次定时巡检 · {new Date(check.next_check_at).toLocaleString()}</p>}
                  {check.next_check_reason === "waiting_for_data" && <p>等待数据版本变化</p>}</div>;
              })}
            </div>}
          </SettingsRow>
        </SettingsGroup>
      </>}
      {section === "关注" && <HarnessWatchSettings client={client} dara={dara} />}
      {section === "飞书" && <HarnessFeishuSettings client={client} nickname={me.nickname} />}
      {section === "版本" && <HarnessBuildSettings pairedBrowser={browserSession?.pairing_admin === false} />}
      {status && <p role="status">{status}</p>}
    </section>
  </Dialog>;
}

function LocalSessionSettings({ session }: { session: LocalSessionControls }) {
  const { state, busy, failed, refresh, connect, disconnect } = session;
  useEffect(refresh, [refresh]);
  const connected = state?.status === "connected";
  const unavailable = failed || state?.status === "unavailable";
  const status = connected ? "已连接" : unavailable ? "本机暂不可用" : busy ? "正在核验本机连接…" : "已断开";
  return <SettingsGroup title="本机连接">
    <SettingsRow title={<span role="status">{status}</span>} description={connected && state.verified_at
      ? "最近核验：" + new Date(state.verified_at).toLocaleString()
      : state?.status === "disconnected" && !state.auto_connect ? "已关闭自动连接，可在这里手动重新连接。" : undefined}
      controls={connected ? <>
        <button type="button" className="dara-secondary" disabled={busy} onClick={refresh}>重新核验</button>
        <button type="button" className="dara-secondary" disabled={busy} onClick={disconnect}>断开本机</button>
      </> : <button type="button" className="dara-secondary" disabled={busy} onClick={connect}>
        {unavailable ? "重试连接" : "连接本机"}
      </button>} />
  </SettingsGroup>;
}
