import { useState } from "react";
import { SettingsRow } from "./HarnessSettingsLayout";
import type { Watch, WatchDeliveryMode } from "./harnessClient";

type DeliveryMode = Exclude<WatchDeliveryMode, "reply" | "ask">;
type Hours = [number, number];

export type WatchDeliveryPreferences = { quiet_hours?: Hours; delivery_mode?: DeliveryMode };

const deliveryOptions = {
  notify: "提醒",
  digest: "摘要",
  silent: "静默",
} satisfies Record<DeliveryMode, string>;
const legacyOptions = { reply: "直接回复（旧配置）", ask: "询问（旧配置）" };
const hours = Array.from({ length: 24 }, (_, hour) => hour);

function shift(pair: Hours, offset: number): Hours {
  return [(pair[0] + offset + 24) % 24, (pair[1] + offset + 24) % 24];
}

function hourText(hour: number) {
  return String(hour).padStart(2, "0") + ":00";
}

function quietLabel([start, end]: Hours) {
  if (start === end) return "已关闭";
  return `${hourText(start)}–${end < start ? "次日" : ""}${hourText(end)}`;
}

function QuietHours({ saved, busy, propose }: {
  saved?: Hours;
  busy: boolean;
  propose: (message: string, preferences: WatchDeliveryPreferences) => void;
}) {
  const local = shift(saved ?? [0, 0], 8);
  const active = local[0] !== local[1];
  const [enabled, setEnabled] = useState(active);
  const [start, setStart] = useState(active ? local[0] : 22);
  const [end, setEnd] = useState(active ? local[1] : 7);
  const [editing, setEditing] = useState(false);
  const equal = enabled && start === end;
  const changed = enabled !== active || (enabled && (start !== local[0] || end !== local[1]));
  return <SettingsRow title="免打扰时段" description={saved ? `${quietLabel(local)} · 北京时间（UTC+8）` : "未读取当前时段"}
    controls={<button type="button" className="dara-secondary" disabled={busy || !saved} aria-expanded={editing}
      onClick={() => setEditing(!editing)}>{editing ? "收起时段设置" : "设置免打扰"}</button>}>
    {editing && <form onSubmit={event => {
      event.preventDefault();
      if (!changed || equal || busy) return;
      const label = enabled ? `将免打扰时段设为北京时间 ${quietLabel([start, end])}` : "关闭免打扰";
      propose(label, { quiet_hours: enabled ? shift([start, end], -8) : [0, 0] });
    }}>
      <p className="dara-settings-description">以北京时间整点设置，含开始时刻，结束时刻恢复提醒。时段内继续检查，但常规提醒保持静默；复算失败仍可能留下摘要。</p>
      <div className="dara-harness-row">
        <label className="dara-harness-check"><input type="checkbox" checked={enabled} disabled={busy}
          onChange={event => setEnabled(event.target.checked)} />启用免打扰</label>
        {enabled && <>
          <label>开始时间<select value={start} disabled={busy} onChange={event => setStart(Number(event.target.value))}>
            {hours.map(hour => <option key={hour} value={hour}>{hourText(hour)}</option>)}
          </select></label>
          <label>结束时间<select value={end} disabled={busy} onChange={event => setEnd(Number(event.target.value))}>
            {hours.map(hour => <option key={hour} value={hour}>{hourText(hour)}{hour < start ? "（次日）" : ""}</option>)}
          </select></label>
        </>}
      </div>
      {equal && <p role="status">开始时间和结束时间需要不同。要关闭免打扰，请取消勾选。</p>}
      <div className="dara-settings-form-actions">
        <button type="submit" className="dara-secondary" disabled={busy || equal || !changed}>保存免打扰时段</button>
      </div>
    </form>}
  </SettingsRow>;
}

export function HarnessWatchDelivery({ watch, busy, propose }: {
  watch: Watch;
  busy: boolean;
  propose: (message: string, preferences: WatchDeliveryPreferences) => void;
}) {
  const mode = watch.delivery_mode;
  const legacy = mode === "reply" || mode === "ask";
  return <>
    <QuietHours key={watch.quiet_hours?.join(",")} saved={watch.quiet_hours} busy={busy} propose={propose} />
    <SettingsRow title="通知方式"
      description="当前规则下，提醒和摘要都可能投递通过判定的提醒，并受免打扰及权限限制。静默不投递常规提醒，复算失败仍可能留下摘要。"
      controls={<select aria-label="通知方式" value={mode ?? ""} disabled={busy || !mode} onChange={event => {
        const value = event.target.value as DeliveryMode;
        if (Object.hasOwn(deliveryOptions, value) && value !== mode) {
          propose(`将通知方式改为「${deliveryOptions[value]}」`, { delivery_mode: value });
        }
      }}>
        {!mode && <option value="" disabled>未读取通知方式</option>}
        {legacy && <option value={mode} disabled>{legacyOptions[mode]}</option>}
        {Object.entries(deliveryOptions).map(([value, label]) => <option key={value} value={value}>{label}</option>)}
      </select>} />
  </>;
}
