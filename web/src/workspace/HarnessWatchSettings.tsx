import { useEffect, useState } from "react";
import { SettingsGroup, SettingsRow } from "./HarnessSettingsLayout";
import { HarnessWatchSetup, HarnessWatchSuggestions } from "./HarnessWatchSetup";
import { HarnessWatchHistory } from "./HarnessWatchHistory";
import { HarnessSilentDigest } from "./HarnessSilentDigest";
import { HarnessWatchDelivery } from "./HarnessWatchDelivery";
import type { WatchDeliveryPreferences } from "./HarnessWatchDelivery";
import { convPath, pathId } from "./harnessClient";
import type { HarnessClient, Page, Watch } from "./harnessClient";
import { schedules, watchCheckReason } from "./harnessProactive";
import "./harness-watch-settings.css";

type PendingWatch = { watch: Watch; label: string; token: string };

export function HarnessWatchSettings({ client, dara }: { client: HarnessClient; dara?: string }) {
  const [watches, setWatches] = useState<Watch[]>();
  const [expandedWatch, setExpandedWatch] = useState<string>();
  const [watchHistoryId, setWatchHistoryId] = useState<string>();
  const [digestId, setDigestId] = useState<string>();
  const [watchReport, setWatchReport] = useState<{id: string; text: string}>();
  const [pending, setPending] = useState<PendingWatch>();
  const [busy, setBusy] = useState(false);
  const [status, setStatus] = useState("");

  useEffect(() => {
    const controller = new AbortController();
    void client.get<Page<Watch>>("/me/watches", controller.signal).then(value => {
      if (!controller.signal.aborted) setWatches(value.items);
    }).catch(error => { if (!controller.signal.aborted) setStatus(String(error)); });
    return () => controller.abort();
  }, [client]);

  async function refresh() { setWatches((await client.get<Page<Watch>>("/me/watches")).items); }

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

  async function propose(watch: Watch, operation: "pause" | "resume" | "revoke" | "preferences", label: string,
                         preferences?: WatchDeliveryPreferences & { proactivity?: string; schedule?: string | null }) {
    const cid = dara || (await client.get<{id: string}>("/conversations/dara")).id;
    const value = await client.write<{ confirmation_token: string }>(convPath(cid) + "/actions", "POST", {
      subscription_id: watch.id, operation, preferences,
    });
    setPending({ watch, label, token: value.confirmation_token });
  }

  function button(label: string, action: () => void) {
    return <button type="button" className="dara-secondary" disabled={busy} onClick={action}>{label}</button>;
  }

  return <div className="dara-watch-settings">
        <SettingsGroup title="Dara 的关注建议">
          <HarnessWatchSuggestions client={client} refresh={refresh} />
        </SettingsGroup>
        <SettingsGroup title="建立数据关注">
          <HarnessWatchSetup client={client} refresh={refresh} />
        </SettingsGroup>
        <SettingsGroup title="数据关注">
          {!watches && <p role="status">正在读取关注…</p>}
          {watches?.length === 0 && <p>暂无关注指标。</p>}
          {watches?.map(watch => <SettingsRow key={watch.id} title={watch.metric || watch.goal}
            description={`${watch.project_name || "个人"} · ${watch.paused ? "已暂停" : "运行中"}`} controls={<>
              {button("立即检查", () => { void run(async () => {
                const result = await client.write<{decision?: string; reason?: string; tasks?: string[]}>("/subscriptions/" + pathId(watch.id) + "/check", "POST");
                setWatchReport({id: watch.id, text: result.tasks?.length ? "已提交检查任务" : watchCheckReason(result.reason) ?? "本次检查未提交新任务"});
              }, ""); })}
              <button type="button" className="dara-secondary" aria-expanded={expandedWatch === watch.id}
                aria-controls={expandedWatch === watch.id ? "dara-watch-details-" + watch.id : undefined}
                onClick={() => {
                  setExpandedWatch(expandedWatch === watch.id ? undefined : watch.id);
                  setWatchHistoryId(undefined);
                  setDigestId(undefined);
                }}>{expandedWatch === watch.id ? "收起管理" : "管理"}</button>
            </>}>
              {expandedWatch === watch.id && <div className="dara-watch-details" id={"dara-watch-details-" + watch.id}>
                <SettingsRow title="检查方式" controls={<select aria-label="检查方式" disabled={busy} value={watch.schedule ?? ""} onChange={event => {
                  const schedule = event.target.value;
                  void run(() => propose(watch, "preferences", "改为" + schedules[schedule], { schedule: schedule || null }), "");
                }}>{watch.schedule && !(watch.schedule in schedules) && <option value={watch.schedule}>{watch.schedule}（UTC）</option>}
                  {Object.entries(schedules).map(([cron, label]) => <option key={cron} value={cron}>{label}</option>)}</select>} />
                <SettingsRow title="主动程度" controls={<select aria-label="调整主动程度" value="" disabled={busy} onChange={event => {
                  if (event.target.value) void run(() => propose(watch, "preferences", "修改主动程度", { proactivity: event.target.value }), "");
                }}><option value="">选择主动程度</option><option value="quiet">安静</option><option value="normal">适中</option><option value="eager">积极</option></select>} />
                <HarnessWatchDelivery watch={watch} busy={busy} propose={(message, preferences) => {
                  void run(() => propose(watch, "preferences", message, preferences), "");
                }} />
                <div className="dara-watch-item-actions">
                  <button type="button" className="dara-secondary" aria-expanded={watchHistoryId === watch.id}
                    aria-controls={watchHistoryId === watch.id ? "dara-watch-history-" + watch.id : undefined}
                    onClick={() => setWatchHistoryId(watchHistoryId === watch.id ? undefined : watch.id)}>
                    {watchHistoryId === watch.id ? "关闭检查记录" : "查看检查记录"}
                  </button>
                  <button type="button" className="dara-secondary" aria-expanded={digestId === watch.id}
                    onClick={() => setDigestId(digestId === watch.id ? undefined : watch.id)}>
                    {digestId === watch.id ? "收起静默摘要" : "查看静默摘要"}
                  </button>
                  {button(watch.paused ? "恢复此关注" : "暂停此关注", () => {
                    void run(() => propose(watch, watch.paused ? "resume" : "pause", watch.paused ? "恢复" : "暂停"), "");
                  })}
                  {button("取消关注", () => { void run(() => propose(watch, "revoke", "取消关注"), ""); })}
                </div>
                {watchHistoryId === watch.id && <HarnessWatchHistory client={client} subscriptionId={watch.id}
                  panelId={"dara-watch-history-" + watch.id} title={watch.metric || watch.goal} />}
                {digestId === watch.id && <HarnessSilentDigest client={client} id={watch.id} />}
              </div>}
              {watchReport?.id === watch.id && <p className="dara-watch-report" role="status">{watchReport.text}</p>}
              {pending?.watch.id === watch.id && <div className="dara-harness-confirm">
                <p>确认对「{pending.watch.metric || pending.watch.goal}」{pending.label}？</p>
                <div className="dara-harness-row">
                  {button("确认修改关注", () => {
                    void run(async () => {
                      const cid = dara || (await client.get<{id: string}>("/conversations/dara")).id;
                      await client.write(convPath(cid) + "/actions/confirm", "POST", { token: pending.token });
                      setPending(undefined);
                      setWatches((await client.get<Page<Watch>>("/me/watches")).items);
                    });
                  })}
                  {button("取消本次确认", () => setPending(undefined))}
                </div>
              </div>}
            </SettingsRow>)}
        </SettingsGroup>
        {status && <p role="status">{status}</p>}
    </div>;
}
