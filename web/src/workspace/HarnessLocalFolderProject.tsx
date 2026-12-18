import { useEffect, useRef, useState, type FormEvent } from "react";
import { FolderPlus, Plus } from "lucide-react";
import { Dialog } from "./components";
import { HarnessError, key, type HarnessClient } from "./harnessClient";
import {
  deviceManagementError, openLocalFolder, selectLocalFolder, type LocalFolderProject, type LocalFolderSelection,
} from "./harnessDeviceApi";
import type { LocalSessionControls } from "./useHarnessLocalSession";

function dateLabel(value: string) {
  return new Date(value).toLocaleString();
}

export function HarnessLocalFolderProject({ client, session, onEmpty, onOpened, openSettings, close }: {
  client: HarnessClient;
  session: LocalSessionControls;
  onEmpty: () => void;
  onOpened: (project: LocalFolderProject, showFiles?: boolean) => void;
  openSettings: () => void;
  close: () => void;
}) {
  const [selection, setSelection] = useState<LocalFolderSelection>();
  const [name, setName] = useState("");
  const [confirmed, setConfirmed] = useState<{ request: string; name: string }>();
  const [stage, setStage] = useState<"selecting" | "opening">();
  const [error, setError] = useState("");
  const [originalUnavailable, setOriginalUnavailable] = useState(false);
  const pending = useRef<AbortController>(undefined);
  const connected = session.state?.status === "connected";

  useEffect(() => () => pending.current?.abort(), []);

  async function choose() {
    if (!connected || pending.current) return;
    const request = new AbortController();
    pending.current = request;
    setStage("selecting");
    setError("");
    try {
      const { selection: chosen } = await selectLocalFolder(client, request.signal);
      if (request.signal.aborted) return;
      if (!chosen) return;
      setSelection(chosen);
      setName(chosen.existing_project?.name ?? chosen.alias);
      setOriginalUnavailable(false);
    } catch (problem) {
      if (!request.signal.aborted) setError(deviceManagementError(problem));
    } finally {
      if (!request.signal.aborted) {
        pending.current = undefined;
        setStage(undefined);
      }
    }
  }

  async function submit(event: FormEvent) {
    event.preventDefault();
    if (!connected || !selection || pending.current || !name.trim()) return;
    const request = new AbortController();
    pending.current = request;
    const command = confirmed ?? { name: name.trim(), request: key() };
    setConfirmed(command);
    setStage("opening");
    setError("");
    try {
      const result = await openLocalFolder(client, selection, command.name, command.request, request.signal);
      if (!request.signal.aborted) onOpened(result.project);
    } catch (problem) {
      if (!request.signal.aborted) {
        const detail = deviceManagementError(problem);
        const conflict = problem instanceof HarnessError && problem.status === 409;
        setOriginalUnavailable(conflict && Boolean(selection.existing_project));
        setError(conflict ? detail : detail + " 可以重试本次确认。");
      }
    } finally {
      if (!request.signal.aborted) {
        pending.current = undefined;
        setStage(undefined);
      }
    }
  }

  function dismiss() {
    if (stage === "opening") return;
    close();
  }

  const original = selection?.existing_project;
  const showOriginal = selection && original && (originalUnavailable || Date.parse(selection.access_expires_at) <= Date.now());
  return <Dialog title={selection ? "确认本地文件夹项目" : "添加项目"} className="dara-project-create" close={dismiss}>
    {selection ? <form className="dara-dialog-form" onSubmit={event => void submit(event)}>
      <label>项目名称<input required maxLength={100} value={name} disabled={Boolean(stage)}
        readOnly={Boolean(confirmed || selection.existing_project)} onChange={event => setName(event.target.value)} /></label>
      <div>
        <p>目录：{selection.alias}</p>
        <p>授权范围：所选文件夹内的资料，只读</p>
        <p>授权有效期至：{dateLabel(selection.access_expires_at)}</p>
        <p>本次选择有效期至：{dateLabel(selection.expires_at)}</p>
      </div>
      {error && <p role="alert">{error}</p>}
      {showOriginal && <p>可在原项目文件中核对目录状态。已到期的原目录可单独确认续期。</p>}
      <footer>
        <button type="button" className="dara-secondary" disabled={Boolean(stage)} onClick={close}>取消</button>
        {showOriginal && <button type="button" className="dara-primary" disabled={Boolean(stage)}
          onClick={() => onOpened(original, true)}>打开原项目文件</button>}
        {!showOriginal && <button className="dara-primary" disabled={!connected || !name.trim() || Boolean(stage)}>
          {stage === "opening" ? "正在打开…" : confirmed ? "重试本次确认" : selection.existing_project ? "确认打开项目" : "确认创建并打开"}
        </button>}
      </footer>
    </form> : <div className="dara-harness-settings-body">
      <p>关联本地文件夹让项目读取已授权的原件，不会上传整个文件夹。写入原件需要另外批准。</p>
      <div className="dara-project-options">
        <button type="button" className="dara-secondary" disabled={Boolean(stage)} onClick={onEmpty}>
          <Plus size={16} aria-hidden="true" />新建空项目
        </button>
        <button type="button" className="dara-secondary" disabled={!connected || Boolean(stage)} onClick={() => void choose()}>
          <FolderPlus size={16} aria-hidden="true" />添加本地文件夹
        </button>
      </div>
      {stage === "selecting" && <p role="status">请在本机窗口选择文件夹。</p>}
      {!connected && (session.busy ? <p role="status">正在核验本机连接…</p>
        : <p>添加文件夹需要本机连接。<button type="button" className="dara-secondary" onClick={openSettings}>前往设备设置</button></p>)}
      {error && <p role="alert">{error}</p>}
    </div>}
  </Dialog>;
}
