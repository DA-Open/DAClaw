import { useEffect, useRef, useState, type ReactNode } from "react";
import { pathId, type HarnessClient, type Page, type Project, type Source } from "./harnessClient";
import {
  chooseLocalDirectory, deviceManagementError, devicesPath, projectLocalDevice, projectTableSyncs, projectWorkspaces,
  type Device, type Pairing, type TableSync, type WorkspaceBinding,
} from "./harnessDeviceApi";
import { SettingsGroup, SettingsRow } from "./HarnessSettingsLayout";
import "./harness-device-management.css";

type ListState<T> = { client: HarnessClient; path: string; read: number; items?: T[]; failure?: string };

function useDeviceList<T extends { id: string }>(client: HarnessClient, path?: string) {
  const [state, setState] = useState<ListState<T>>();
  const [read, setRead] = useState(0);
  const current = state?.client === client && state.path === path ? state : undefined;

  useEffect(() => {
    if (!path) return;
    const abort = new AbortController();
    void client.get<Page<T>>(path, abort.signal).then(result => {
      if (!abort.signal.aborted) setState({ client, path, read, items: result.items });
    }).catch(failure => {
      if (!abort.signal.aborted) {
        setState(prior => ({
          client, path, read, failure: deviceManagementError(failure),
          items: prior?.client === client && prior.path === path ? prior.items : undefined,
        }));
      }
    });
    return () => abort.abort();
  }, [client, path, read]);

  return {
    items: current?.items, failure: current?.read === read ? current.failure : undefined,
    loading: !!path && current?.read !== read,
    refresh: () => setRead(value => value + 1),
    apply: (item: T) => setState(previous => {
      if (previous?.client !== client || previous.path !== path || !previous.items) return previous;
      return { ...previous, items: previous.items.map(row => row.id === item.id ? item : row) };
    }),
  };
}

function useDeviceAction(client: HarnessClient, projectId?: string) {
  const running = useRef(false);
  const active = useRef<AbortController>(undefined);
  const identity = useRef({ client, projectId });
  identity.current = { client, projectId };
  const [busy, setBusy] = useState(false);
  const [failure, setFailure] = useState("");

  useEffect(() => {
    setBusy(false);
    setFailure("");
    running.current = false;
    return () => active.current?.abort();
  }, [client, projectId]);

  async function run<T>(work: (signal: AbortSignal) => Promise<T>, done: (result: T) => void) {
    if (running.current) return;
    running.current = true;
    setBusy(true);
    setFailure("");
    const abort = new AbortController();
    active.current = abort;
    const current = () => !abort.signal.aborted && identity.current.client === client && identity.current.projectId === projectId;
    try {
      const result = await work(abort.signal);
      if (current()) done(result);
    } catch (error) {
      if (current()) setFailure(deviceManagementError(error));
    } finally {
      if (current()) {
        running.current = false;
        setBusy(false);
      }
    }
  }

  return { busy, failure, run };
}

const deviceStatus = { active: "授权有效", revoked: "已撤销", expired: "已过期" };
const bindingStatus = { pending: "待确认", ...deviceStatus };
const syncStatus = { ...deviceStatus, conflict: "版本冲突" };

function expiry(value: string) {
  return new Date(value).toLocaleString();
}

function Controls({ refresh, loading }: { refresh: () => void; loading?: boolean }) {
  return <button type="button" className="dara-secondary" disabled={loading} onClick={refresh}>刷新列表</button>;
}

function ListNotice({ loading, failure, count, empty }: {
  loading?: boolean; failure?: string; count?: number; empty: string;
}) {
  if (failure) return <p role="alert">{failure}{count ? " 下方保留上次读取的记录。" : ""}</p>;
  if (loading) return <p role="status">正在读取…</p>;
  return count === 0 ? <p>{empty}</p> : null;
}

function DeviceRow({device, projectName, identifiedHere, disabled, revoke}: {
  device: Device; projectName: string; identifiedHere: boolean; disabled: boolean; revoke: () => void;
}) {
  return <SettingsRow title={device.name}
    description={<>所属项目：{projectName} · {deviceStatus[device.status] ?? "状态未知"} · 凭据到期：{expiry(device.expires_at)}</>}
    controls={device.status === "active" && <button className="dara-secondary" type="button"
      disabled={disabled} onClick={revoke}>撤销设备授权</button>}>
    {device.status === "active" && !identifiedHere && <span>设备在线状态未知</span>}
  </SettingsRow>;
}

function DeviceRows({ items, projectName, localDeviceId, disabled, revoke }: {
  items?: Device[]; projectName: (id: string) => string; localDeviceId?: string;
  disabled: boolean; revoke: (device: Device) => void;
}) {
  return items?.map(device => <DeviceRow key={device.id} device={device} projectName={projectName(device.project_id)} disabled={disabled}
    identifiedHere={device.id === localDeviceId}
    revoke={() => {
      if (window.confirm("撤销「" + device.name + "」的设备授权？该设备的项目目录授权也会失效。")) revoke(device);
    }} />);
}

export function HarnessAccountDeviceManagement({ client, management, localDeviceBridge, appLocalSession, projects = [], onChange, onProjectAccess }: {
  onProjectAccess: (project: Project) => void;
  client: HarnessClient; management: boolean; localDeviceBridge: boolean; appLocalSession?: boolean;
  projects?: Project[]; onChange?: () => void;
}) {
  const [selection, setSelection] = useState("");
  const target = projects.find(item => item.id === selection) ?? projects[0];
  const list = useDeviceList<Device>(client, management ? devicesPath : undefined);
  const action = useDeviceAction(client);
  if (!management) return <p>当前账号未开放设备管理。</p>;

  return <>
    <SettingsGroup title="项目目录授权">
      <div className="dara-device-access">
        <p>{appLocalSession
          ? "Windows 和 macOS 桌面端登录后会核验本机。新项目可从侧栏「项目 ＋」选择本地文件夹。连接本机不会自动授权目录。"
          : localDeviceBridge
            ? "此版本使用 Windows 本机桥。先选项目，再选择文件夹并确认授权，无需手动输入配对码。"
            : "普通网页需要配对设备。选择项目后填写设备名称，申请配对码，在目标设备完成配对和目录登记，再回到项目确认授权。"}</p>
        {target ? <div className="dara-panel-line">
          <select aria-label="授权项目" value={target.id} onChange={event => setSelection(event.target.value)}>
            {projects.map(item => <option value={item.id} key={item.id}>{item.name}</option>)}
          </select>
          <button type="button" className="dara-secondary" onClick={() => onProjectAccess(target)}>管理项目授权</button>
        </div> : <p>请先从侧栏「项目 ＋」创建或打开项目。</p>}
      </div>
    </SettingsGroup>
    <SettingsGroup title="已配对设备">
    <div className="dara-device-tools"><p>{appLocalSession ? "管理各项目已登记的设备和目录授权。"
      : localDeviceBridge ? "在项目数据页选择文件夹时自动连接本机。"
      : "从所属项目的数据页申请配对。"}</p><Controls refresh={list.refresh} loading={list.loading} /></div>
    <ListNotice {...list} count={list.items?.length} empty="此账号还没有已配对设备。" />
    <DeviceRows items={list.items} projectName={id => projects.find(project => project.id === id)?.name ?? id}
      disabled={action.busy || list.loading || !!list.failure}
      revoke={device => void action.run(
        () => client.write<Device>(devicesPath + "/" + pathId(device.id), "DELETE"),
        updated => { list.apply(updated); list.refresh(); onChange?.(); },
      )} />
    {action.failure && <p role="alert">{action.failure}</p>}
  </SettingsGroup></>;
}

function ConfirmButton({ children, question, disabled, action }: {
  children: ReactNode; question: string; disabled: boolean; action: () => void;
}) {
  return <button type="button" className="dara-secondary" disabled={disabled}
    onClick={() => { if (window.confirm(question)) action(); }}>{children}</button>;
}

function DevicePairingForm({ client, projectId, disabled }: { client: HarnessClient; projectId: string; disabled: boolean }) {
  const [name, setName] = useState("");
  const [pair, setPair] = useState<{ client: HarnessClient; receipt: Pairing }>();
  const pairing = pair?.client === client ? pair.receipt : undefined;
  const action = useDeviceAction(client, projectId);

  useEffect(() => {
    if (!pairing) return;
    const timer = window.setTimeout(() => setPair(undefined), Math.max(0, Date.parse(pairing.expires_at) - Date.now()));
    return () => window.clearTimeout(timer);
  }, [pairing]);

  return <>
    <form className="dara-device-pairing" onSubmit={event => {
      event.preventDefault();
      setPair(undefined);
      void action.run(() => client.write<Pairing>(devicesPath + "/pairings", "POST", {
        project_id: projectId, device_name: name.trim(),
      }), receipt => {
        if (Date.parse(receipt.expires_at) > Date.now()) setPair({ client, receipt });
        setName("");
      });
    }}>
      <label>设备名称<input required maxLength={80} value={name} onChange={event => setName(event.target.value)} /></label>
      <button type="submit" className="dara-secondary" disabled={action.busy || !name.trim() || disabled}>申请配对</button>
    </form>
    {pairing && <div className="dara-device-code" role="status" aria-label="本次设备配对码">
      <strong>本次配对码 · {expiry(pairing.expires_at)} 到期</strong><code>{pairing.code}</code>
      <p>在待配对设备的终端运行 <code>python -m harness.device_cli pair --server &lt;设备入口&gt;</code>，按提示输入此码。设备入口由部署方提供，异机请使用可信 HTTPS。</p>
      <p>配对后运行 <code>python -m harness.device_cli register &lt;本机目录&gt; --alias &lt;目录别名&gt;</code>，再刷新这里确认授权。</p>
      <button type="button" className="dara-secondary" onClick={() => setPair(undefined)}>隐藏配对码</button>
    </div>}
    {action.failure && <p role="alert">{action.failure}</p>}
  </>;
}

type ProjectDeviceProps = {
  initiallyOpen?: boolean;
  client: HarnessClient; projectId: string; projectName?: string; sources?: Source[]; management: boolean;
  bridge?: boolean; localConnection?: boolean; sync: boolean; onChange?: () => void;
};

export function HarnessProjectDeviceManagement(props: ProjectDeviceProps) {
  const [open, setOpen] = useState(!!props.initiallyOpen);
  const { management, sync } = props;
  if (!management && !sync) return null;
  const title = management ? (sync ? "设备与目录授权 · 单表同步" : "设备与目录授权") : "单表同步";
  return <details open={open} className="dara-project-devices" onToggle={event => setOpen(event.currentTarget.open)}>
    <summary>{title}</summary>
    {open && <ProjectDevicePanel key={props.projectId} {...props} />}
  </details>;
}

type LocalDeviceView = { path: string; client: HarnessClient; read: number; device: Device | null; failure?: string };

function ProjectDevicePanel({ client, projectId, projectName, sources = [], management, bridge, localConnection, sync, onChange }: ProjectDeviceProps) {
  const localPath = management && bridge ? projectLocalDevice(projectId) : undefined;
  const connectedPath = localConnection === false ? undefined : localPath;
  const [localView, setLocalView] = useState<LocalDeviceView>();
  const [localRead, setLocalRead] = useState(0);
  const [directoryAlias, setDirectoryAlias] = useState("项目资料");
  const [localNotice, setLocalNotice] = useState("");
  const [pendingDirectory, setPendingDirectory] = useState<string>();
  const local = localView?.client === client && localView.path === connectedPath ? localView : undefined;
  const readingLocal = !!connectedPath && local?.read !== localRead;
  const localDevice = local?.device?.status === "active" ? local.device : undefined;

  useEffect(() => {
    if (!connectedPath) return;
    const abort = new AbortController();
    void client.get<{ device: Device | null }>(connectedPath, abort.signal).then(({device}) => {
      if (!abort.signal.aborted) setLocalView({ path: connectedPath, client, read: localRead, device });
    }).catch(problem => {
      if (!abort.signal.aborted) setLocalView({
        path: connectedPath, client, read: localRead, device: null, failure: deviceManagementError(problem),
      });
    });
    return () => abort.abort();
  }, [client, connectedPath, localRead]);
  const devices = useDeviceList<Device>(client, management ? devicesPath : undefined);
  const bindingsPath = projectWorkspaces(projectId);
  const syncPath = projectTableSyncs(projectId);
  const bindings = useDeviceList<WorkspaceBinding>(client, management ? bindingsPath : undefined);
  const syncs = useDeviceList<TableSync>(client, sync ? syncPath : undefined);
  const action = useDeviceAction(client, projectId);
  const directoryAction = useDeviceAction(client, connectedPath);
  const busy = action.busy || directoryAction.busy;
  const pickerDisabled = !connectedPath || busy || readingLocal || !!local?.failure || !directoryAlias.trim();
  const projectDevices = devices.items?.filter(device => device.project_id === projectId);
  const bindingName = (id: string) => bindings.items?.find(binding => binding.id === id)?.alias ?? id;

  function refresh() {
    if (management) { devices.refresh(); bindings.refresh(); }
    if (sync) syncs.refresh();
    if (localPath) setLocalRead(value => value + 1);
  }

  function updateBinding(binding: WorkspaceBinding, confirm: boolean) {
    const path = bindingsPath + "/" + pathId(binding.id);
    void action.run(
      () => confirm
        ? client.write<WorkspaceBinding>(path + "/confirm", "POST", { expected_generation: binding.generation })
        : client.write<WorkspaceBinding>(path, "DELETE"),
      updated => {
        bindings.apply(updated);
        if (updated.id === pendingDirectory) { setPendingDirectory(undefined); setLocalNotice(""); }
        refresh(); onChange?.();
      },
    );
  }

  return <div className="dara-device-management">
    {management && <SettingsGroup title="设备与目录授权">
      <div className="dara-device-tools">
        <p>{localPath ? (localConnection === false ? "请在设置的设备页连接本机，然后在此项目选择目录。"
          : readingLocal ? localConnection ? "正在核对项目设备…" : "正在识别本机…"
          : localDevice ? <>{localConnection ? "本项目设备已登记" : "已连接本机"} · <strong>{localDevice.name}</strong></>
          : local?.failure ? localConnection ? "暂时无法核对项目设备。" : "暂时无法核对本机。"
          : localConnection ? "选择文件夹后，请确认该目录的项目授权。"
          : "已识别本机 · 首次选择文件夹时自动连接")
          : "设备配对后，在本机选择目录发起授权。设备在线状态由本机确认。"}</p>
        <Controls refresh={refresh} loading={busy || readingLocal || devices.loading || bindings.loading || syncs.loading} />
      </div>
      {localPath ? <>
        {local?.failure && <p role="alert">{local.failure}</p>}
        <form className="dara-device-pairing" onSubmit={event => {
          event.preventDefault();
          if (!connectedPath || pickerDisabled) return;
          setLocalNotice("");
          void directoryAction.run(
            signal => chooseLocalDirectory(client, connectedPath, directoryAlias.trim(), localDevice?.id, signal),
            ({binding}) => {
              if (!binding) { setLocalNotice("未选择文件夹。"); return; }
              setPendingDirectory(binding.status === "pending" ? binding.id : undefined);
              setLocalNotice(binding.status === "pending" ? "已选择文件夹，请在项目目录中确认授权。" : "已选择文件夹。");
              refresh(); onChange?.();
            },
          );
        }}>
          <label>目录别名<input required maxLength={80} value={directoryAlias} onChange={event => setDirectoryAlias(event.target.value)} /></label>
          <button type="submit" className="dara-secondary" disabled={pickerDisabled}>选择文件夹</button>
        </form>
        <p>{localConnection === undefined ? "点击后会弹出 Windows 文件夹选择框。" : "选择本机文件夹后，请在下方确认项目授权。"}</p>
        {directoryAction.failure && <p role="alert">{directoryAction.failure}</p>}
        {localNotice && <p role="status">{localNotice}</p>}
      </> : <DevicePairingForm key={projectId} client={client} projectId={projectId} disabled={!!devices.failure || !!bindings.failure} />}
      <section aria-label="项目设备" className="dara-device-subgroup">
        <h4>项目设备</h4>
        <ListNotice {...devices} count={projectDevices?.length} empty="此项目还没有已配对设备。" />
        <DeviceRows items={projectDevices} projectName={() => projectName ?? projectId} localDeviceId={localDevice?.id}
          disabled={busy || devices.loading || !!devices.failure}
          revoke={device => void action.run(() => client.write<Device>(devicesPath + "/" + pathId(device.id), "DELETE"),
            updated => {
              devices.apply(updated);
              if (localPath && localDevice?.id === device.id) {
                setLocalView({path: localPath, client, read: localRead, device: null});
                setPendingDirectory(undefined);
                setLocalNotice("已撤销本机设备。");
              }
              refresh(); onChange?.();
            })} />
      </section>
      <section aria-label="项目目录" className="dara-device-subgroup">
        <h4>项目目录</h4>
        <ListNotice {...bindings} count={bindings.items?.length} empty="此项目还没有目录授权。" />
        {bindings.items?.map(binding => {
          const disabled = busy || bindings.loading || !!bindings.failure;
          return <SettingsRow key={binding.id} title={binding.alias}
            description={<>设备：{devices.items?.find(item => item.id === binding.device_id)?.name ?? binding.device_id} · {bindingStatus[binding.status] ?? "状态未知"} · 到期：{expiry(binding.expires_at)}</>}
            controls={<>
              {binding.status === "pending" && <button className={binding.id === pendingDirectory ? "dara-primary" : "dara-secondary"}
                type="button" disabled={disabled}
                onClick={() => updateBinding(binding, true)}>确认目录授权</button>}
              {["pending", "active"].includes(binding.status) && <ConfirmButton disabled={disabled}
                question={"撤销「" + binding.alias + "」的目录授权？相关资料读取与单表同步会失效。"}
                action={() => updateBinding(binding, false)}>撤销目录授权</ConfirmButton>}
            </>}>
            {binding.status === "active" && <span>目录绑定 ID：<code>{binding.id}</code></span>}
          </SettingsRow>;
        })}
      </section>
    </SettingsGroup>}
    {sync && <SettingsGroup title="单表同步">
      <div className="dara-device-tools">
        <p>在已配对设备首次绑定、启动或停止同步。网页可撤销同步授权，无法停止设备上的进程。</p>
        {!management && <Controls refresh={syncs.refresh} loading={syncs.loading} />}
      </div>
      <ListNotice {...syncs} count={syncs.items?.length} empty="此项目还没有单表同步绑定。" />
      {syncs.items?.map(item => {
        const source = sources.find(source => source.id === item.source_id);
        const sourceName = source?.name || item.source_id;
        const disabled = busy || syncs.loading || !!syncs.failure;
        return <SettingsRow key={item.id} title={sourceName}
          description={<>目录：{bindingName(item.workspace_binding_id)} · {item.format.toUpperCase()} · {syncStatus[item.status] ?? "状态未知"}</>}
          controls={["active", "conflict"].includes(item.status) && <ConfirmButton disabled={disabled}
            question="撤销此表的同步授权？已发布版本仍由项目管理，本机进程需在设备上停止。"
            action={() => void action.run(() => client.write<TableSync>(syncPath + "/" + pathId(item.id), "DELETE"),
              updated => {
                syncs.apply({ ...updated, current_revision: item.current_revision });
                syncs.refresh();
                onChange?.();
              })}>撤销同步授权</ConfirmButton>}>
          <div className="dara-device-sync-meta">
            <span>{item.synced_at ? "最近同步版本" : "首次绑定基准版本"}：{item.revision}</span>
            <span>项目当前版本：{item.current_revision ?? "未能确认"}</span>
            {item.synced_at && <span>最近同步：{expiry(item.synced_at)}</span>}
            <span>授权到期：{expiry(item.expires_at)}</span>
          </div>
          {item.status === "conflict" && <p>项目表已变化。核对当前版本后，可撤销旧绑定，在设备端重新选择本机文件并绑定。</p>}
        </SettingsRow>;
      })}
      <details className="dara-device-help">
        <summary>在本机绑定表格</summary>
        <p>先在设备端将一个 CSV 或 XLSX 绑定到现有项目源，再运行同步；停止时请在本机终端结束进程。</p>
        <code>python -m harness.device_cli sync bind &lt;文件&gt; --project {projectId} --workspace &lt;目录绑定ID&gt; --source &lt;项目源ID&gt; --expected-revision &lt;当前版本&gt;</code>
        <code>python -m harness.device_cli sync watch --source &lt;项目源ID&gt;</code>
        {sources.length > 0 && <ul>{sources.map(source => <li key={source.id}>{source.name || source.id}：<code>{source.id}</code>
          {source.revision !== undefined && <> · 版本 {source.revision}</>}</li>)}</ul>}
      </details>
    </SettingsGroup>}
    {action.failure && <p role="alert">{action.failure}</p>}
  </div>;
}
