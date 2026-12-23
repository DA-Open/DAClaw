import { useEffect, useRef, useState } from "react";
import { FolderOpen } from "lucide-react";
import { Dialog } from "../workspace/components";
import { HarnessError, type HarnessClient } from "../workspace/harnessClient";
import { displayName, hasDestination, knownPendingCount, pair, workbenchPath, type Board, type Inspection, type Plan, type Row, type Suite, type WorkbenchCopy } from "./researchWorkbench";

type Folder = { ref: string; label: string };
type Pick = (kind: "dataset" | "output" | "download") => Promise<Folder | null>;
type Action = "dataset" | "output" | "destination" | "prepare" | "download" | "start";

function publicLink(value?: string) {
  try {
    const url = new URL(value ?? "");
    return url.protocol === "https:" && !url.username && !url.password ? url.href : undefined;
  } catch { return undefined; }
}

function preflightHint(suite: Suite | undefined, inspection: Inspection | undefined, t: WorkbenchCopy) {
  if (!suite) return;
  if (inspection?.available === 0) {
    if (suite.suite === "gaia2-cli") return t.gaia2Folder;
    return suite.suite === "gaia" ? t.gaiaDataset : t.noDatasetCases;
  }
  if (!suite.reason && !inspection?.reason) return;
  const requirement = Object.entries(t.simulatorRequirements).find(([id]) => id === suite.suite)?.[1];
  return requirement ?? (inspection?.reason ? t.inspectBlocked : t.blockedSuite);
}

export default function ResearchWorkbenchSetup({ board, client, pick, copy: t, close, started, refresh, pending, rememberPlan }: {
  board: Board; client: HarnessClient; pick: Pick; copy: WorkbenchCopy;
  close: () => void; started: (row: Row) => void; refresh: () => void;
  pending?: Plan; rememberPlan: (plan: Plan | null) => void;
}) {
  const [suiteId, setSuiteId] = useState(pending?.suite ?? "");
  const [partition, setPartition] = useState("ambiguity");
  const [profile, setProfile] = useState(board.default_profile ?? "");
  const [effort, setEffort] = useState(board.effort ?? "low");
  const [inspection, setInspection] = useState<Inspection>();
  const [folder, setFolder] = useState<Folder>();
  const [destination, setDestination] = useState<Folder>();
  const [first, setFirst] = useState("1");
  const [amount, setAmount] = useState("1");
  const [plan, setPlan] = useState(pending);
  const [download, setDownload] = useState(false);
  const [confirmed, setConfirmed] = useState(false);
  const [uncertain, setUncertain] = useState(Boolean(pending));
  const [busy, setBusy] = useState<Action>();
  const [error, setError] = useState(pending ? t.startUnknown : "");
  const operation = useRef<AbortController | null>(null);
  const confirmControl = useRef<HTMLInputElement>(null);

  useEffect(() => () => operation.current?.abort(), []);
  useEffect(() => { if (plan || download) confirmControl.current?.focus(); }, [plan, download]);

  const suite = board.benchmarks?.find(item => item.suite === suiteId);
  const hint = preflightHint(suite, inspection, t);
  const homepage = publicLink(suite?.homepage);
  const offset = Number(first) - 1;
  const count = Number(amount);
  const available = inspection?.available ?? 0;
  const rangeOK = Number.isInteger(offset) && Number.isInteger(count) && offset >= 0 && count > 0 && offset + count <= available;
  const selected = board.models?.find(item => item.id === profile);
  const hasModel = board.models ? Boolean(selected) : Boolean(board.model_source);
  const planOK = Boolean(suite && inspection && !inspection.reason && !suite.reason && rangeOK && hasModel);
  const locked = busy === "start" || busy === "download";
  const knownPending = plan && knownPendingCount(plan);

  function stop() {
    operation.current?.abort();
    operation.current = null;
    setBusy(undefined);
  }

  function resetConfirmation() {
    setPlan(undefined);
    setConfirmed(false);
    setUncertain(false);
    setError("");
  }

  function editRange(update: (value: string) => void, value: string) {
    stop();
    resetConfirmation();
    update(value);
  }

  function selectSuite(value: string) {
    stop();
    resetConfirmation();
    setSuiteId(value);
    setPartition("ambiguity");
    setInspection(undefined);
    setFolder(undefined);
    setDestination(undefined);
    setDownload(false);
    setFirst("1");
    setAmount("1");
  }

  async function run(action: Action, work: (signal: AbortSignal) => Promise<void>) {
    operation.current?.abort();
    const controller = new AbortController();
    operation.current = controller;
    const { signal } = controller;
    setBusy(action);
    setError("");
    try { await work(signal); }
    catch (problem) {
      if (signal.aborted) return;
      const status = problem instanceof HarnessError ? problem.status : undefined;
      if (status === 401 || status === 403) {
        if (action === "start") {
          rememberPlan(null);
          setUncertain(false);
        }
        setError(t.rejected);
        refresh();
      } else if (action === "start" && (status === 0 || status === 408 || (status !== undefined && status >= 500))) {
        setUncertain(true);
        setError(t.startUnknown);
        refresh();
      } else {
        if (action === "start") {
          rememberPlan(null);
          setUncertain(false);
        }
        setError(status === 404 || status === 409 || status === 422 ? t.invalid : t.requestError);
      }
    } finally {
      if (operation.current === controller) {
        operation.current = null;
        setBusy(undefined);
      }
    }
  }

  function acceptInspection(value: Inspection) {
    setInspection(value);
    setFirst("1");
    setAmount("1");
  }

  async function inspectFolder(ref: string, split: string, signal: AbortSignal) {
    if (!suite) return;
    setInspection(undefined);
    resetConfirmation();
    const gaia = suite.suite === "gaia2-cli";
    const next = await client.write<Inspection>(workbenchPath, "POST", {
      action: "inspect", suite: suite.suite, dataset_ref: ref, ...(gaia ? { partition: split } : {}),
    }, undefined, signal);
    if (signal.aborted) return;
    if (gaia && next.split !== split) return setError(t.invalid);
    acceptInspection(next);
  }

  function changePartition(value: string) {
    stop();
    resetConfirmation();
    setPartition(value);
    if (inspection) void run("dataset", signal => inspectFolder(inspection.dataset_ref, value, signal));
  }

  function pickDataset() {
    if (!suite) return;
    void run("dataset", async signal => {
      const selected = await pick("dataset");
      if (!selected || signal.aborted) return;
      await inspectFolder(selected.ref, partition, signal);
    });
  }

  function pickOutput() {
    void run("output", async signal => {
      const selected = await pick("output");
      if (!selected || signal.aborted) return;
      resetConfirmation();
      setFolder(selected);
    });
  }

  function prepare() {
    if (!suite || !inspection || !planOK || busy) return;
    void run("prepare", async signal => {
      const next = await client.write<Plan>(workbenchPath, "POST", {
        action: "prepare", suite: suite.suite, dataset_ref: inspection.dataset_ref, offset, count,
        ...(suite.suite === "gaia2-cli" ? { partition } : {}),
        ...(selected ? { profile_id: selected.id, effort } : {}),
        ...(folder ? { output_ref: folder.ref } : {}),
      }, undefined, signal);
      if (signal.aborted) return;
      setConfirmed(false);
      if (!hasDestination(next) || next.split !== inspection.split || next.offset !== offset || next.planned !== count
          || (selected?.source === "account" && next.profile_id !== selected.id)) {
        setError(t.invalid);
        return;
      }
      setPlan(next);
    });
  }

  function start() {
    if (!plan || !confirmed || operation.current) return;
    rememberPlan(plan);
    void run("start", async signal => {
      const receipt = await client.write<Row>(workbenchPath, "POST",
        { action: "start", plan_id: plan.plan_id, confirm_paid: true }, plan.plan_id, signal);
      if (!signal.aborted) {
        rememberPlan(null);
        started(receipt);
      }
    });
  }

  function getDataset() {
    if (!suite || !destination || !confirmed || operation.current) return;
    void run("download", async signal => {
      const next = await client.write<Inspection>(workbenchPath, "POST", {
        action: "download", suite: suite.suite, destination_ref: destination.ref, confirm_download: true,
      }, undefined, signal);
      if (signal.aborted) return;
      acceptInspection(next);
      setDownload(false);
      setDestination(undefined);
      resetConfirmation();
    });
  }

  function back() {
    if (locked) return;
    stop();
    resetConfirmation();
    setDownload(false);
    setDestination(undefined);
  }

  return <Dialog title={download ? t.downloadTitle : t.setup} className="dara-workbench-dialog" closeLabel={t.close}
    close={() => { if (!locked) close(); }}>
    {download && suite?.download ? <div className="dara-workbench-form">
      <dl className="dara-workbench-data">
        <div><dt>{t.publicSource}</dt><dd>{displayName(suite.download.host)}</dd></div>
        <div><dt>{t.expectedSize}</dt><dd>{new Intl.NumberFormat(undefined, { maximumFractionDigits: 1 }).format(suite.download.bytes / 1024 ** 2)} MiB</dd></div>
        <div><dt>{t.output}</dt><dd>{displayName(destination?.label)}</dd></div>
      </dl>
      <button type="button" className="dara-secondary" disabled={Boolean(busy)} onClick={() => void run("destination", async signal => {
        const selected = await pick("download");
        if (!selected || signal.aborted) return;
        setDestination(selected);
        setConfirmed(false);
      })}>{t.destination}</button>
      <label className="dara-workbench-check"><input ref={confirmControl} type="checkbox" checked={confirmed}
        disabled={!destination || Boolean(busy)} onChange={event => setConfirmed(event.target.checked)} />{t.authorizeDownload}</label>
      <footer className="dara-workbench-actions">
        <button type="button" className="dara-secondary" disabled={locked} onClick={back}>{t.back}</button>
        <button type="button" className="dara-primary" disabled={!destination || !confirmed || Boolean(busy)} onClick={getDataset}>
          {busy === "download" ? t.downloadPending : t.confirmDownload}
        </button>
      </footer>
    </div> : plan ? <div className="dara-workbench-form">
      <dl className="dara-workbench-data">
        <div><dt>{t.benchmark}</dt><dd>{displayName(suite?.label ?? plan.suite)} · {displayName(plan.split)}</dd></div>
        <div><dt>{t.coverage}</dt><dd>{pair(plan.planned, plan.total)}</dd></div>
        <div><dt>{t.startAt}</dt><dd>{plan.offset + 1}</dd></div>
        <div><dt>{t.type}</dt><dd>{t.kind[plan.kind]}{knownPending !== undefined && ` · ${t.knownPending(knownPending)}`}</dd></div>
        <div><dt>{t.model}</dt><dd>{displayName(plan.model)} {displayName(plan.effort, "")} · {plan.model_source === "account"
          ? board.models?.find(item => item.id === plan.profile_id)?.name || t.accountModel : t.configuredModel}</dd></div>
        <div><dt>{t.maxCalls}</dt><dd>{plan.max_calls}</dd></div>
        <div><dt>{t.output}</dt><dd>{displayName(plan.output_label, t.defaultOutput)}</dd></div>
      </dl>
      <label className="dara-workbench-check"><input ref={confirmControl} type="checkbox" checked={confirmed}
        disabled={locked} onChange={event => setConfirmed(event.target.checked)} />{t.paid(plan.recipient)}</label>
      <footer className="dara-workbench-actions">
        <button type="button" className="dara-secondary" disabled={locked || uncertain} onClick={back}>{t.back}</button>
        <button type="button" className="dara-primary" disabled={!confirmed || Boolean(busy)} onClick={start}>
          {busy === "start" ? t.startPending : uncertain ? t.retryStart : t.confirmStart}
        </button>
      </footer>
    </div> : <form className="dara-workbench-form" onSubmit={event => { event.preventDefault(); prepare(); }}>
      <label className="dara-workbench-field">{t.benchmark}<select value={suiteId} onChange={event => selectSuite(event.target.value)}>
        <option value="">{t.chooseSuite}</option>
        {board.benchmarks?.map(option => <option key={option.suite} value={option.suite}>{displayName(option.label)}</option>)}
      </select></label>
      {suiteId === "gaia2-cli" && <label className="dara-workbench-field">{t.gaia2Partition}
        <select value={partition} disabled={Boolean(busy)} onChange={event => changePartition(event.target.value)}>
          {["ambiguity", "execution", "search", "adaptability", "time"].map(name =>
            <option key={name} value={name}>{name}</option>)}
        </select>
      </label>}
      <div className="dara-workbench-setting">
        <div><strong>{t.dataset}</strong><small>{displayName(inspection?.label, t.noDataset)}{inspection && <> · {displayName(inspection.split)}</>}</small>
          {inspection && <small>{t.availableScope} {pair(inspection.available, inspection.total)}</small>}</div>
        <div className="dara-workbench-actions">
          {homepage && <a href={homepage} target="_blank" rel="noopener noreferrer">{t.homepage}</a>}
          {suite?.download && <button className="dara-secondary" type="button" disabled={Boolean(busy)} onClick={() => {
            resetConfirmation(); setDownload(true);
          }}>{t.download}</button>}
          <button type="button" className="dara-secondary" disabled={!suite || busy === "dataset"} onClick={pickDataset}>
            <FolderOpen size={15} aria-hidden="true" />{busy === "dataset" ? t.checking : t.chooseDataset}
          </button>
        </div>
      </div>
      {hint && <p className="dara-workbench-muted" role="status">{hint}</p>}
      {board.models && board.models.length > 0 && <div className="dara-workbench-models">
        <label className="dara-workbench-field">{t.evaluationModel}
          <select value={selected?.id ?? ""} disabled={Boolean(busy)} onChange={event => setProfile(event.target.value)}>
            {!selected && <option value="">{t.chooseModel}</option>}
            {board.models.map(option => <option key={option.id} value={option.id}>
              {option.source === "environment" ? t.configuredModel : option.name || t.accountModel} · {option.model}
            </option>)}
          </select>
        </label>
        <label className="dara-workbench-field">{t.effort}
          <select value={effort} disabled={Boolean(busy)} onChange={event => setEffort(event.target.value)}>
            {["low", "medium", "high"].map((value, i) => <option key={value} value={value}>{t.levels[i]}</option>)}
          </select>
        </label>
      </div>}
      {inspection && available > 0 && <div className="dara-workbench-range">
        <label className="dara-workbench-field">{t.startAt}<input type="number" min="1" max={available} value={first}
          onChange={event => editRange(setFirst, event.target.value)} /></label>
        <label className="dara-workbench-field">{t.count}<input type="number" min="1" max={available - offset} value={amount}
          onChange={event => editRange(setAmount, event.target.value)} /></label>
        <button type="button" className="dara-secondary" disabled={offset < 0 || offset >= available}
          onClick={() => editRange(setAmount, String(available - offset))}>{t.allCases}</button>
      </div>}
      <div className="dara-workbench-setting dara-workbench-output">
        <div><strong>{t.output}</strong><small>{displayName(folder?.label, t.defaultOutput)}</small></div>
        <div className="dara-workbench-actions">
          {folder && <button type="button" className="dara-secondary" onClick={() => {
            stop(); resetConfirmation(); setFolder(undefined);
          }}>{t.useDefault}</button>}
          <button type="button" className="dara-secondary" disabled={!suite || busy === "output"} onClick={pickOutput}>{t.chooseOutput}</button>
        </div>
      </div>
      {suite && !hasModel && (!hint || board.models) && <p className="dara-workbench-muted">{board.models
        ? board.models.length ? t.chooseModel : t.missingProfile : t.noModel}</p>}
      {suite && !inspection && !hint && !busy && hasModel && <p className="dara-workbench-muted">{t.needDataset}</p>}
      {available > 0 && !rangeOK && <p className="dara-workbench-error">{t.missingRange}</p>}
      <footer className="dara-workbench-actions">
        <button type="submit" className="dara-primary" disabled={!planOK || Boolean(busy)}>{busy === "prepare" ? t.checking : t.review}</button>
      </footer>
    </form>}
    {error && <p className="dara-workbench-error" role="alert">{error}</p>}
  </Dialog>;
}
