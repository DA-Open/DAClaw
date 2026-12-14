import { useEffect, useState } from "react";
import { Database, Folder, FolderOpen, FolderPlus, Pin, PinOff, Settings2, Trash2 } from "lucide-react";
import { Dialog } from "./components";
import { pathId, type HarnessClient, type Project } from "./harnessClient";
import { loadWorkspaceBindings, type WorkspaceBinding } from "./harnessDeviceApi";
import { localFolderStatus, revealLocalFolder } from "./harnessLocalFolderTreeApi";
import type { HarnessCapabilities } from "./harnessCapabilities";
import { HarnessActionMenu } from "./HarnessActionMenu";
import "./harness-project-panels.css";

export function HarnessProjectMenu({ client, project, connected, settings, data, changed, failed }: {
  client: HarnessClient; project: Project; connected: boolean; settings: () => void; data: () => void;
  changed: (removed: boolean) => Promise<void>; failed: (message: string) => void;
}) {
  const [open, setOpen] = useState(false);
  const [busy, setBusy] = useState(false);
  const [canReveal, setCanReveal] = useState(false);

  useEffect(() => {
    if (!open || !connected) return;
    const ctrl = new AbortController();
    void localFolderStatus(client, project.id, ctrl.signal).then(gate => {
      if (!ctrl.signal.aborted) setCanReveal(gate.status === "available" && gate.can_reveal === true);
    }).catch(() => { if (!ctrl.signal.aborted) setCanReveal(false); });
    return () => ctrl.abort();
  }, [client, connected, open, project.id]);

  async function act(operation: "pin" | "remove" | "reveal") {
    if (operation === "remove" && !window.confirm("确认删除项目「" + project.name + "」？此操作无法撤销，不会删除本机文件夹。")) return;
    const path = "/projects/" + pathId(project.id);
    setBusy(true);
    try {
      if (operation === "reveal") {
        const result = await revealLocalFolder(client, project.id, new AbortController().signal);
        if (!result.opened) throw new Error();
        return;
      }
      if (operation === "pin") await client.write(path + "/pin", "PUT", { pinned: !project.pinned });
      else await client.write(path, "DELETE");
      await changed(operation === "remove");
    } catch (problem) {
      failed(operation === "reveal" ? "无法打开本机文件夹，请检查本机连接和项目授权。" : String(problem));
    } finally { setBusy(false); }
  }
  return <HarnessActionMenu label={project.name + " 项目操作"} disabled={busy}
    onOpenChange={visible => { setOpen(visible); setCanReveal(false); }}>
      <button type="button" tabIndex={-1} role="menuitem" className="dara-recent-menu-item" onClick={() => void act("pin")}>
        {project.pinned ? <PinOff size={16}/> : <Pin size={16}/>}{project.pinned ? "取消置顶" : "置顶"}</button>
      <button type="button" tabIndex={-1} role="menuitem" className="dara-recent-menu-item" onClick={settings}>
        <Settings2 size={16}/>项目设置</button>
      <div role="separator" />
      <button type="button" tabIndex={-1} role="menuitem" className="dara-recent-menu-item" onClick={data}>
        <Database size={16}/>项目数据</button>
      {connected && canReveal && <button type="button" tabIndex={-1} role="menuitem" className="dara-recent-menu-item" onClick={() => void act("reveal")}>
        <FolderOpen size={16}/>打开本机文件夹</button>}
      <div role="separator" />
      <button type="button" tabIndex={-1} role="menuitem" className="dara-recent-menu-item dara-recent-menu-danger" onClick={() => void act("remove")}>
        <Trash2 size={16}/>移除项目</button>
  </HarnessActionMenu>;
}

export function HarnessProjectSettings({ client, project, capabilities, close, saved, data, connected }: {
  client: HarnessClient; project: Project; capabilities: HarnessCapabilities; close: () => void;
  saved: (project: Project) => void; data: (devices: boolean) => void; connected?: boolean;
}) {
  const [name, setName] = useState(project.name);
  const [saving, setSaving] = useState(false);
  const [error, setError] = useState("");
  const [bindings, setBindings] = useState<WorkspaceBinding[] | null>();
  const manage = capabilities.workspace_management === 1;
  const editable = capabilities.project_rename === 1;
  const dirty = name.trim() !== project.name;
  useEffect(() => {
    if (!manage) return;
    const ctrl = new AbortController();
    void loadWorkspaceBindings(client, project.id, ctrl.signal).then(result => {
      if (!ctrl.signal.aborted) setBindings(result.items.filter(item => item.status === "active" || item.status === "pending"));
    }).catch(() => { if (!ctrl.signal.aborted) setBindings(null); });
    return () => ctrl.abort();
  }, [client, manage, project.id]);

  function openData(devices: boolean) {
    if (dirty && !window.confirm("放弃尚未保存的项目名称？")) return;
    data(devices);
  }
  return <Dialog title="项目设置" className="dara-project-settings" close={() => { if (!saving) close(); }}>
    <form className="dara-harness-settings-body" onSubmit={async event => {
      event.preventDefault();
      if (!editable || !dirty || !name.trim() || saving) return;
      setError(""); setSaving(true);
      try {
        saved(await client.write<Project>("/projects/" + pathId(project.id), "PATCH", {name: name.trim()}));
      } catch (problem) { setError(String(problem)); } finally { setSaving(false); }
    }}>
      <label className="dara-project-title"><span><Folder size={21}/></span>
        <input aria-label="项目名称" required maxLength={80} readOnly={!editable || saving} value={name} onChange={event => setName(event.target.value)}/>
      </label>
      {manage && <section aria-label="源文件夹">
        <div className="dara-panel-line"><h3>源文件夹</h3>
          <button className="dara-secondary" type="button" disabled={saving} onClick={() => openData(true)}>
            <FolderPlus size={15}/>{capabilities.local_device_bridge && connected !== false ? "添加文件夹" : "设备与目录授权"}</button></div>
        {bindings?.length ? bindings.map(item => <div key={item.id} className="dara-panel-line dara-project-source">
          <Folder size={16}/><span>{item.alias}</span><small>{item.status === "pending" ? "待确认" : "已授权"}</small>
        </div>) : <p>{bindings === null ? "暂时无法读取目录授权。" : bindings ? "尚未关联文件夹" : "正在读取文件夹…"}</p>}
      </section>}
      <button className="dara-project-data-link" type="button" disabled={saving} onClick={() => openData(false)}>
        <Database size={16}/>管理项目数据</button>
      {error && <p role="alert">{error}</p>}
      <footer className="dara-panel-line">
        <button className="dara-secondary" type="button" disabled={saving} onClick={close}>{editable ? "取消" : "关闭"}</button>
        {editable && <button className="dara-primary" disabled={saving || !dirty || !name.trim()}>{saving ? "保存中…" : "保存"}</button>}
      </footer>
    </form>
  </Dialog>;
}
