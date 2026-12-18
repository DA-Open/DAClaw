import { useEffect, useRef, useState } from "react";
import { desktopBridge, type DesktopUpdates, type UpdateState } from "./desktopSession";
import { SettingsGroup, SettingsRow } from "./HarnessSettingsLayout";

type Build = { version: string; commit: string; api_compat: string };

function isBuild(value: unknown): value is Build {
  if (!value || typeof value !== "object") return false;
  const { version, commit, api_compat } = value as Partial<Build>;
  return typeof version === "string" && /^\d{1,8}\.\d{1,8}\.\d{1,8}$/.test(version) &&
    typeof commit === "string" && /^[0-9a-f]{40}$/.test(commit) &&
    typeof api_compat === "string" && /^[a-z][a-z0-9-]{0,31}$/.test(api_compat);
}

const bundled = {
  version: import.meta.env.VITE_DARA_RELEASE_VERSION,
  commit: import.meta.env.VITE_DARA_RELEASE_COMMIT,
  api_compat: "harness-v1",
};
const currentBuild = isBuild(bundled) ? bundled : null;
const desktopStatus: Record<string, string> = {
  configured: "尚未检查更新",
  unconfigured: "此安装包未配置更新源",
  empty: "发布渠道尚无正式版本",
  checking: "正在检查更新…",
  current: "已是当前版本",
  available: "找到可用更新",
  deferred: "已暂缓更新",
  downloading: "正在下载并核验安装包…",
  installing: "正在退出并安装更新…",
  config: "更新源配置无效",
  network: "无法访问更新服务，可以重试",
  signature: "更新签名无效",
  manifest: "更新清单无效",
  expired: "更新清单已过期或与本机时钟不符，请重新检查",
  incompatible: "更新与当前系统或数据库版本不兼容",
  rollback: "已拒绝较旧版本或重复使用的版本号",
  integrity: "安装包长度或摘要不符",
  staging: "无法创建专用下载目录",
  download: "无法保存安装包，可以重试",
  handoff: "安装更新未完成，请重新检查后重试",
};
const pendingStatuses = new Set(["checking", "downloading", "installing"]);

function BuildDetails({ build }: { build: Build | null }) {
  if (!build) return null;
  return <>
    <SettingsRow title="源码提交" controls={<code title={build.commit}>{build.commit.slice(0, 12)}</code>} />
    <SettingsRow title="构建要求的 API 兼容级别" controls={<code>{build.api_compat}</code>} />
  </>;
}

function DesktopBuildSettings({ updates }: { updates: DesktopUpdates }) {
  const [state, setState] = useState<UpdateState>();
  const [failure, setFailure] = useState(false);
  const [running, setRunning] = useState(false);
  const active = useRef(false);
  const pending = useRef(false);
  useEffect(() => {
    active.current = true;
    let notified = false;
    const unwatch = updates.watch(next => {
      notified = true;
      setState(next);
    });
    void updates.status().then(next => {
      if (active.current && !notified) setState(next);
    }).catch(() => {
      if (active.current && !notified) setFailure(true);
    });
    return () => {
      active.current = false;
      unwatch();
    };
  }, [updates]);

  async function act(action: "check" | "install" | "dismiss") {
    if (pending.current) return;
    pending.current = true;
    setRunning(true);
    setFailure(false);
    try {
      const next = await updates[action]();
      if (active.current) setState(next);
    } catch {
      if (active.current) setFailure(true);
    } finally {
      pending.current = false;
      if (active.current) setRunning(false);
    }
  }

  const busy = running || pendingStatuses.has(state?.status ?? "");
  const offered = state?.status === "available" && state.version;
  const label = failure ? "暂时无法操作更新，请重试" :
    state ? desktopStatus[state.status] ?? desktopStatus.handoff : "正在读取版本…";
  return <SettingsGroup title="DaraOS 桌面版本">
    <SettingsRow title="当前安装版本" controls={<strong>{state?.currentVersion ?? currentBuild?.version ?? "未知"}</strong>} />
    <BuildDetails build={currentBuild} />
    {desktopBridge?.macOS ? <SettingsRow title="桌面更新" description="Mac 试用版需手动替换应用，项目和对话保留在本机。" controls={<span>手动更新</span>} /> :
    <SettingsRow title="桌面更新" description={<span role="status">{label}</span>}
      controls={<button type="button" disabled={busy} onClick={() => void act("check")}>检查更新</button>}>
      {offered && <>
        <strong>可用版本 {offered}</strong>
        {state.notes && <p className="dara-settings-update-notes">{state.notes}</p>}
        <p>确认后将下载并核验安装包。DaraOS 会退出，安装完成后重新打开，个人数据会保留。</p>
        <div className="dara-harness-row">
          <button type="button" className="dara-primary" disabled={busy} onClick={() => void act("install")}>一键更新</button>
          <button type="button" disabled={busy} onClick={() => void act("dismiss")}>暂不更新</button>
        </div>
      </>}
    </SettingsRow>}
  </SettingsGroup>;
}

function BrowserBuildSettings({ paired }: { paired: boolean }) {
  const [site, setSite] = useState<Build>();
  const [status, setStatus] = useState("尚未检查网页版本");
  const [busy, setBusy] = useState(false);
  const request = useRef<AbortController | null>(null);
  useEffect(() => () => request.current?.abort(), []);

  async function check() {
    if (request.current) return;
    const controller = new AbortController();
    request.current = controller;
    setBusy(true);
    setSite(undefined);
    setStatus("正在检查网页版本…");
    try {
      const signal = AbortSignal.any([controller.signal, AbortSignal.timeout(5000)]);
      const reply = await fetch("/assets/dara-release.json", { signal, cache: "no-store", redirect: "error" });
      const value: unknown = reply.ok ? await reply.json() : null;
      if (controller.signal.aborted) return;
      if (!isBuild(value)) {
        setStatus(reply.status >= 500 ? "无法读取站点版本，可以重试" : "此站点未提供可识别的版本信息");
      } else if (!currentBuild) {
        setStatus(`站点版本 ${value.version}。当前页面未记录构建版本`);
      } else if (value.version === currentBuild.version && value.commit === currentBuild.commit) {
        setStatus("已加载站点当前版本");
      } else {
        setSite(value);
        setStatus(`站点现可加载版本 ${value.version}`);
      }
    } catch {
      if (!controller.signal.aborted) setStatus("无法读取站点版本，可以重试");
    } finally {
      request.current = null;
      if (!controller.signal.aborted) setBusy(false);
    }
  }

  return <SettingsGroup title="DaraOS 网页版本">
    <SettingsRow title="当前页面版本" controls={<strong>{currentBuild?.version ?? "未记录"}</strong>} />
    <BuildDetails build={currentBuild} />
    <SettingsRow title="网页更新" description={<span role="status">{status}</span>}
      controls={<button type="button" disabled={busy} onClick={() => void check()}>检查更新</button>}>
      {paired && <p>此页面与本机 DaraOS 共用账号。升级应用请回到桌面的「设置 → 版本」。</p>}
      {site && <>
        <p>请保存正在编辑的内容，刷新后会加载站点当前版本。</p>
        <div className="dara-harness-row">
          <button type="button" className="dara-primary" onClick={() => window.location.reload()}>刷新加载</button>
          <button type="button" onClick={() => {
            setSite(undefined);
            setStatus("已暂缓刷新");
          }}>暂不更新</button>
        </div>
      </>}
    </SettingsRow>
  </SettingsGroup>;
}

export function HarnessBuildSettings({ pairedBrowser = false }: { pairedBrowser?: boolean }) {
  if (desktopBridge?.updates) return <DesktopBuildSettings updates={desktopBridge.updates} />;
  if (desktopBridge) return <SettingsGroup title="DaraOS 桌面版本">
    <SettingsRow title="当前界面版本" controls={<strong>{currentBuild?.version ?? "未记录"}</strong>} />
    <BuildDetails build={currentBuild} />
    <SettingsRow title="桌面更新" description="此桌面程序尚未接入设置中的更新入口，请使用原应用菜单或手动安装新版。" />
  </SettingsGroup>;
  return <BrowserBuildSettings paired={pairedBrowser} />;
}
