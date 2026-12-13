import { useEffect, useRef, useState } from "react";
import { Bot, Ellipsis, Plus } from "lucide-react";
import { Dialog } from "./components";
import { SettingsGroup, SettingsRow } from "./HarnessSettingsLayout";
import { feishuDeliveryLabel } from "./harnessProactive";
import { pathId } from "./harnessClient";
import type { HarnessClient, Page } from "./harnessClient";
import "./harness-feishu-settings.css";

type BotRecord = {
  id: string; name: string; app_id: string; selected: boolean; verified: boolean;
  status: "online" | "offline" | "unknown"; checked_at: string | null;
  inbound_enabled?: boolean; inbound_can_enable?: boolean;
};
type SavedBots = {
  enabled: boolean; items: BotRecord[]; selected_id: string | null;
  local_personal_entry: boolean; delivery_available: boolean | null; unavailable_reason?: string;
  scheduled_delivery_status?: "not_enabled" | "needs_verified_bot" | "paused" | "waiting_scheduler" | "ready";
  scheduled_delivery_unavailable_reason?: string | null;
  private_chat_available?: boolean;
  private_chat_status?: keyof typeof inboundLabels;
};
type Delivery = { id: string; topic: string; updated_at: string; status: string };
type Panel = { kind: "add" } | { kind: "manage" | "verify" | "remove" | "inbound"; id: string };
const botsPath = "/me/feishu/bots";
const botPath = (id: string) => botsPath + "/" + pathId(id);
const checkedTime = new Intl.DateTimeFormat("zh-CN", { month: "short", day: "numeric", hour: "2-digit", minute: "2-digit" });
const scheduledLabels = {
  not_enabled: "当前运行环境未启用个人定时投递。",
  needs_verified_bot: "请先验证并选择一个机器人。",
  paused: "当前账号的后台任务暂不可用。",
  waiting_scheduler: "已选择收件机器人，等待后台调度状态确认。",
  ready: "可在定时任务中勾选「本人飞书」并保存。断开或更换机器人后，请重新保存需要投递的任务。",
};
const inboundLabels = {
  not_enabled: "尚未允许接收本人私聊。",
  waiting: "已允许，等待接收服务开始。",
  connecting: "正在连接飞书接收服务。",
  connected: "已连接。可向选中的机器人发送本人私聊文本。",
  retrying: "连接中断，正在重试。",
  unavailable: "暂无法连接。请检查机器人订阅、权限和本机网络。",
  ambiguous: "此应用有多个接收授权，请先关闭重复设置。",
  stopped: "接收服务已停止。",
};

function availability(bot: BotRecord, reachable: boolean) {
  if (!bot.verified) return "待验证";
  if (!reachable || bot.status === "unknown") return "状态待确认";
  return bot.status === "online" ? "在线" : "暂时无法连接";
}

function message(error: unknown) {
  return error instanceof Error ? error.message : "操作未完成，请重试。";
}

export function HarnessFeishuSettings({ client, nickname }: { client: HarnessClient; nickname: string }) {
  const [bots, setBots] = useState<SavedBots>();
  const [reachable, setReachable] = useState(true);
  const [panel, setPanel] = useState<Panel>();
  const [feedback, setFeedback] = useState("");
  const [problem, setProblem] = useState("");
  const [busy, setBusy] = useState(false);
  const [deliveries, setDeliveries] = useState<Delivery[]>();
  const [loadingHistory, setLoadingHistory] = useState(false);
  const generation = useRef(0);
  const writing = useRef(false);
  const checkTimes = useRef(new Map<string, number>());

  useEffect(() => {
    let request: AbortController | undefined;
    let timer: ReturnType<typeof setTimeout>;
    function stop() {
      clearTimeout(timer);
      request?.abort();
    }
    async function read() {
      stop();
      if (!navigator.onLine) { setReachable(false); return; }
      if (document.hidden) return;
      const call = new AbortController();
      request = call;
      const version = generation.current;
      const current = () => !call.signal.aborted && !writing.current && generation.current === version;
      try {
        if (!writing.current) {
          const list = await client.get<SavedBots>(botsPath, AbortSignal.any([call.signal, AbortSignal.timeout(8000)]));
          if (current()) {
            setBots(list);
            setReachable(true);
            const now = Date.now();
            const due = list.items.filter(bot => list.enabled && bot.id !== "deployment" && bot.verified
              && bot.status === "unknown" && now - (checkTimes.current.get(bot.id) ?? 0) > 120000).slice(0, 2);
            if (due.length) {
              await Promise.allSettled(due.map(bot => {
                checkTimes.current.set(bot.id, now);
                return client.write(botPath(bot.id) + "/check", "POST");
              }));
              if (current()) {
                const updated = await client.get<SavedBots>(botsPath, call.signal);
                if (current()) setBots(updated);
              }
            }
          }
        }
      } catch {
        if (current()) setReachable(false);
      } finally {
        if (!call.signal.aborted) timer = setTimeout(read, 15000);
      }
    }
    void read();
    window.addEventListener("offline", read);
    window.addEventListener("online", read);
    document.addEventListener("visibilitychange", read);
    return () => {
      stop();
      window.removeEventListener("offline", read);
      window.removeEventListener("online", read);
      document.removeEventListener("visibilitychange", read);
    };
  }, [client]);

  function show(next?: Panel) {
    setFeedback("");
    setProblem("");
    setPanel(next);
  }

  async function change(path: string, verb: "POST" | "DELETE", body?: object,
                        saved?: (list: SavedBots) => void) {
    if (writing.current) return;
    writing.current = true;
    generation.current++;
    setBusy(true);
    setProblem("");
    setFeedback("");
    try {
      const list = await client.write<SavedBots>(path, verb, body);
      setBots(list);
      setReachable(true);
      saved?.(list);
    } catch (error) {
      setProblem(message(error));
      // A failed verification can still update the saved bot's health.
      try {
        setBots(await client.get<SavedBots>(botsPath));
        setReachable(true);
      } catch {
        setReachable(false);
      }
    } finally {
      writing.current = false;
      setBusy(false);
    }
  }

  async function loadHistory() {
    setLoadingHistory(true);
    setProblem("");
    try {
      setDeliveries((await client.get<Page<Delivery>>("/me/feishu/deliveries")).items);
    } catch (error) { setProblem(message(error)); }
    finally { setLoadingHistory(false); }
  }

  const active = panel && panel.kind !== "add" ? bots?.items.find(bot => bot.id === panel.id) : undefined;
  const notice = <>{problem && <p role="alert">{problem}</p>}{feedback && <p role="status">{feedback}</p>}</>;
  const disabled = busy || !reachable;
  const personalSchedule = bots?.scheduled_delivery_status !== undefined && bots.scheduled_delivery_status !== "not_enabled";
  const selectedBot = bots?.items.find(bot => bot.selected);

  return <>
    <SettingsGroup title="我的机器人">
      <SettingsRow title={nickname || "当前账号"} description="机器人会保存在这个账号中。" controls={
        bots?.enabled && <button className="dara-secondary dara-feishu-add" type="button"
          disabled={disabled} onClick={() => show({ kind: "add" })}><Plus size={15} />添加机器人</button>
      } />
      {!reachable && <p role="status">暂时连不上 Dara，连接恢复后会自动更新。</p>}
      {!bots && reachable && <p role="status">正在读取已保存的机器人…</p>}
      {bots && !bots.enabled && <p>{bots.unavailable_reason ?? "当前账号尚未启用飞书机器人。"}</p>}
      {bots?.enabled && !bots.items.length && <p>还没有添加机器人。</p>}
      {bots?.items.map(bot => <SettingsRow key={bot.id} title={<span className="dara-feishu-name"><Bot size={17} />{bot.name}</span>}
        description={<span className="dara-feishu-state"><span>{availability(bot, reachable)}</span>
          {bot.selected && <span> · {personalSchedule ? "已选为收件机器人"
            : bots.delivery_available === false ? "提醒投递已暂停"
              : bot.status === "online" && reachable && bots.delivery_available ? "当前接收提醒" : "已选为收件机器人"}</span>}</span>}
        controls={<>
          {bots.enabled && <button type="button" className="dara-secondary" disabled={disabled} onClick={() => {
            if (!bot.verified) show({ kind: "verify", id: bot.id });
            else void change(botPath(bot.id) + (bot.selected ? "/disconnect" : "/select"), "POST");
          }}>{!bot.verified ? "输入验证码" : bot.selected ? "断开" : personalSchedule ? "选择" : "连接"}</button>}
          <button type="button" className="dara-icon" aria-label={"管理" + bot.name}
            disabled={busy} onClick={() => show({ kind: "manage", id: bot.id })}><Ellipsis size={17} /></button>
        </>} />)}
    </SettingsGroup>
    {bots && <SettingsGroup title="飞书与 Dara">
      <SettingsRow title="定时私聊投递" description={bots.scheduled_delivery_unavailable_reason ??
        (bots.scheduled_delivery_status && bots.scheduled_delivery_status !== "not_enabled"
        ? scheduledLabels[bots.scheduled_delivery_status]
        : bots.delivery_available ? "现有部署已启用提醒投递。" : scheduledLabels.not_enabled)} />
      <SettingsRow title="飞书私聊中的 Dara"
        description={!bots.private_chat_available ? "当前运行环境未启用私聊问答。"
          : selectedBot?.verified && !selectedBot.inbound_can_enable
            ? "接收私聊前，请用此应用下的个人 Open ID 重新完成验证码验证。"
            : inboundLabels[bots.private_chat_status ?? "not_enabled"]}
        controls={bots.private_chat_available && selectedBot?.inbound_can_enable
          ? <button type="button" className="dara-secondary" disabled={disabled} onClick={() => {
            if (selectedBot.inbound_enabled) {
              void change(botPath(selectedBot.id) + "/inbound", "POST", { enabled: false });
            } else {
              show({ kind: "inbound", id: selectedBot.id });
            }
          }}>{selectedBot.inbound_enabled ? "停止接收私聊" : "允许接收本人私聊"}</button> : undefined} />
    </SettingsGroup>}
    <SettingsGroup title="投递历史">
      <SettingsRow title="最近的提醒" controls={<button type="button" className="dara-secondary" disabled={loadingHistory}
        onClick={() => { void loadHistory(); }}>{loadingHistory ? "读取中…" : deliveries ? "刷新投递记录" : "查看投递记录"}</button>}>
        {deliveries && (deliveries.length ? <ul className="dara-feishu-history">{deliveries.map(row => <li key={row.id}>
          <strong>{row.topic}</strong><span>{feishuDeliveryLabel(row.status)} · {new Date(row.updated_at).toLocaleString()}</span>
        </li>)}</ul> : <p>当前账号暂无飞书投递记录。</p>)}
      </SettingsRow>
    </SettingsGroup>
    {(!panel || (panel.kind !== "add" && !active)) && notice}
    {panel && (panel.kind === "add" || active) && <Dialog className="dara-feishu-dialog"
      title={panel.kind === "add" ? "添加飞书机器人" : panel.kind === "verify" ? "验证机器人" : panel.kind === "remove" ? "删除机器人"
        : panel.kind === "inbound" ? "允许接收本人私聊" : active!.name}
      close={() => { if (!busy) show(); }}>
      {panel.kind === "add" && <form className="dara-dialog-form" autoComplete="off" onSubmit={event => {
        event.preventDefault();
        const values = new FormData(event.currentTarget);
        const value = (key: string) => String(values.get(key) ?? "").trim();
        const app_id = value("app_id");
        void change(botsPath, "POST", { name: value("name"), app_id, app_secret: value("app_secret"), recipient: value("recipient") }, list => {
          const added = list.items.find(item => item.app_id === app_id && !item.verified);
          show(added ? { kind: "verify", id: added.id } : undefined);
          setFeedback("验证码已发送，请查看飞书机器人私聊。");
        });
      }}>
        <p>填写自建应用的信息，机器人会向你的飞书私聊发送验证码。</p>
        <label>应用 ID<input name="app_id" required maxLength={100} spellCheck={false} placeholder="cli_…" /></label>
        <label>应用密钥<input name="app_secret" type="password" autoComplete="new-password" required minLength={8} maxLength={256} /></label>
        <label>你的飞书邮箱或个人 Open ID<input name="recipient" required maxLength={256} spellCheck={false}
          placeholder="双向私聊请填此应用内的个人 Open ID" /></label>
        <label>机器人名称（可选）<input name="name" maxLength={80} placeholder="留空使用飞书里的名称" /></label>
        <details><summary>在哪里找到这些信息？</summary><p>在飞书开放平台的应用「凭证与基础信息」中查看应用 ID 和密钥。收件人可填自己的飞书登录邮箱，也可填管理员提供的、你在这个应用下的 Open ID。</p></details>
        <button type="submit" className="dara-primary" disabled={disabled}>{busy ? "发送中…" : "发送验证码"}</button>
      </form>}
      {panel.kind === "verify" && active && <form className="dara-dialog-form" onSubmit={event => {
        event.preventDefault();
        const code = String(new FormData(event.currentTarget).get("code") ?? "").trim();
        void change(botPath(active.id) + "/verify", "POST", { code }, () => { show(); setFeedback("已验证并选择「" + active.name + "」。"); });
      }}>
        <p>输入「{active.name}」私聊里的验证码。验证后会选择这个机器人，你可以再到定时任务中核对并保存投递设置。</p>
        <label>验证码<input name="code" required autoComplete="one-time-code" inputMode="numeric" pattern="[0-9]{6}" maxLength={6} placeholder="6 位数字" /></label>
        <div className="dara-feishu-actions"><button type="button" className="dara-secondary" disabled={disabled}
          onClick={() => { void change(botPath(active.id) + "/resend", "POST", undefined, () => setFeedback("新的验证码已发送。")); }}>重新发送</button>
          <button type="submit" className="dara-primary" disabled={disabled}>{personalSchedule ? "验证并选择" : "验证并连接"}</button></div>
      </form>}
      {panel.kind === "manage" && active && <div className="dara-dialog-form">
        <p>{availability(active, reachable)}{active.checked_at && <> · 上次检查 <time dateTime={active.checked_at}>{checkedTime.format(new Date(active.checked_at))}</time></>}</p>
        <div className="dara-feishu-actions">
          {/^cli_[A-Za-z0-9]+$/.test(active.app_id) && <a className="dara-secondary"
            href={"https://applink.feishu.cn/client/bot/open?appId=" + encodeURIComponent(active.app_id)} target="_blank" rel="noreferrer">打开飞书机器人 ↗</a>}
          {bots?.enabled && <button type="button" className="dara-secondary" disabled={disabled}
            onClick={() => { void change(botPath(active.id) + "/check", "POST", undefined, () => setFeedback("已更新连接状态。")); }}>检查连接</button>}
        </div>
        {bots?.enabled && <button type="button" className="dara-secondary" disabled={disabled} onClick={() => show({ kind: "remove", id: active.id })}>删除机器人</button>}
      </div>}
      {panel.kind === "inbound" && active && <div className="dara-dialog-form">
        <p>允许后，发给「{active.name}」的本人私聊文本会进入「你的 Dara」，回复发回同一私聊。</p>
        <p>需要在飞书开放平台启用机器人、以长连接订阅接收消息事件、授予私聊收发权限并发布应用。Dara 服务需要保持运行，并设置可用的对话模型。</p>
        <div className="dara-feishu-actions">
          <button type="button" className="dara-secondary" disabled={busy} onClick={() => show()}>取消</button>
          <button type="button" className="dara-primary" disabled={disabled} onClick={() => {
            void change(botPath(active.id) + "/inbound", "POST", { enabled: true }, () => { show(); setFeedback("已允许接收本人私聊。"); });
          }}>确认允许</button>
        </div>
      </div>}
      {panel.kind === "remove" && active && <div className="dara-dialog-form"><p>从当前账号删除「{active.name}」？再次使用时需要重新添加。</p>
        <div className="dara-feishu-actions"><button type="button" className="dara-secondary" disabled={busy} onClick={() => show()}>取消</button>
          <button type="button" className="dara-primary" disabled={disabled} onClick={() => {
            void change(botPath(active.id), "DELETE", undefined, () => { show(); setFeedback("机器人已删除。"); });
          }}>确认删除</button></div></div>}
      {notice}
    </Dialog>}
  </>;
}
