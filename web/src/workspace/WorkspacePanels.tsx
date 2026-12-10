import { useRef, useState } from "react";
import { Check, ChevronRight, CircleUserRound, Monitor, Moon, PanelTop, Puzzle, Settings, Shapes, Sun, Upload } from "lucide-react";
import { Dialog } from "./components";
import { accountIds, demoAccounts } from "./demoAccounts";
import type { AccountId, Appearance, IdentityDirectory, LocalProfile } from "./demoAccounts";
import { skillOrder, skills } from "./catalog";
import type { SkillId } from "./catalog";
import "./panels.css";

export type SettingsSection = "profile" | "accounts" | "skills" | "appearance";

type AccountControls = {
  account: AccountId;
  profile: LocalProfile;
  identities: IdentityDirectory;
  pending: boolean;
  selectAccount: (id: AccountId) => void;
  addAccount: (id: AccountId) => Promise<void>;
};

export function Avatar({ account, profile }: { account: AccountId; profile?: Pick<LocalProfile, "avatar"> }) {
  return <span className={`dara-avatar dara-avatar-${account}`} aria-hidden="true">
    {profile?.avatar ? <img src={profile.avatar} alt="" /> : (account === "primary" ? "A" : "B")}
  </span>;
}

export function AccountChoices({ account, profile, identities, pending, selectAccount, addAccount, startAdding = false }: AccountControls & { startAdding?: boolean }) {
  const [showAdd, setShowAdd] = useState(startAdding);
  const [adding, setAdding] = useState(false);
  const [error, setError] = useState("");
  async function addDemo() {
    setAdding(true);
    setError("");
    try {
      await addAccount("secondary");
      selectAccount("secondary");
    } catch {
      setError("未能添加演示账号，请重试。");
    } finally {
      setAdding(false);
    }
  }
  return <div className="dara-account-choices" role="group" aria-label="演示身份">
    {accountIds.map(id => {
      const summary = id === account ? profile : identities[id];
      return summary && <button type="button" key={id} className="dara-account-choice" disabled={pending && id !== account}
        aria-current={id === account ? "true" : undefined} onClick={() => selectAccount(id)}>
        <Avatar account={id} profile={summary} />
        <span>{summary.name}<small>{demoAccounts[id].identifier}</small></span>
        {id === account && <Check size={16} aria-label="当前账号" />}
      </button>;
    })}
    {!identities.secondary && <>
      {!showAdd && <button type="button" className="dara-account-choice" onClick={() => setShowAdd(true)}><CircleUserRound size={17} />添加账号</button>}
      {showAdd && <div className="dara-account-add">
        <p>添加本地演示身份。无需登录。</p>
        <button type="button" className="dara-primary" disabled={pending || adding} onClick={() => { void addDemo(); }}>添加演示账号 B</button>
        {error && <p className="dara-error" role="alert">{error}</p>}
      </div>}
    </>}
    {pending && <p role="status">请先完成当前账号的保存。</p>}
  </div>;
}

export function AppearanceChoices({ value, update }: { value: Appearance; update: (value: Appearance) => void }) {
  return <div className="dara-appearance-options" role="group" aria-label="外观主题">
    {(["light", "dark"] as const).map(mode => <button type="button" key={mode} aria-pressed={value === mode} onClick={() => update(mode)}>
      {mode === "dark" ? <Moon size={17} /> : <Sun size={17} />}
      {mode === "dark" ? "深色" : "浅色"}
      {value === mode && <Check size={16} />}
    </button>)}
  </div>;
}

export function AccountMenu({ open, toggle, onSettings, changeAppearance, ...props }: AccountControls & {
  open: boolean;
  toggle: () => void;
  onSettings: (section: SettingsSection) => void;
  changeAppearance: (appearance: Appearance) => void;
}) {
  const [section, setSection] = useState<"appearance" | "accounts">();
  return <div className="dara-account-shell">
    <div className="dara-account-footer">
      <button type="button" className="dara-account-trigger" aria-label={`账号菜单，${props.profile.name}`} aria-expanded={open}
        onClick={() => { setSection(undefined); toggle(); }}>
        <Avatar account={props.account} profile={props.profile} />
        <span>{props.profile.name}<small>本地演示身份</small></span>
      </button>
      <button type="button" className="dara-icon" title="设置" aria-label="设置" onClick={() => onSettings("profile")}><Settings size={18} /></button>
    </div>
    {open && <div className="dara-popover dara-popover-up dara-account-popover" role="group" aria-label="账号菜单">
      <button type="button" onClick={() => onSettings("profile")}><Settings />设置</button>
      <button type="button" aria-expanded={section === "appearance"} onClick={() => setSection(section === "appearance" ? undefined : "appearance")}>
        <Sun />外观设置<ChevronRight />
      </button>
      {section === "appearance" && <AppearanceChoices value={props.profile.appearance} update={changeAppearance} />}
      <div className="dara-panel-divider" />
      <button type="button" aria-expanded={section === "accounts"} onClick={() => setSection(section === "accounts" ? undefined : "accounts")}>
        <CircleUserRound />{props.identities.secondary ? "切换账号" : "添加账号"}<ChevronRight />
      </button>
      {section === "accounts" && <AccountChoices {...props} startAdding={!props.identities.secondary} />}
    </div>}
  </div>;
}

function ProfileEditor({ account, profile, update }: {
  account: AccountId; profile: LocalProfile; update: (details: Pick<LocalProfile, "name" | "avatar">) => void;
}) {
  const [name, setName] = useState(profile.name);
  const [avatar, setAvatar] = useState(profile.avatar);
  const [error, setError] = useState("");
  const [reading, setReading] = useState(false);
  const upload = useRef<HTMLInputElement>(null);

  async function readAvatar(file: File) {
    setError("");
    if (!["image/png", "image/jpeg", "image/webp"].includes(file.type) || file.size > 1024 * 1024) {
      setError("请选择 1 MB 以内的 PNG、JPEG 或 WebP 图片。");
      return;
    }
    setReading(true);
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
      setAvatar(data);
    } catch {
      setError("无法读取这张图片。");
    } finally {
      setReading(false);
    }
  }

  const changed = name.trim() !== profile.name || avatar !== profile.avatar;
  return <form className="dara-profile-form" onSubmit={event => {
    event.preventDefault();
    if (name.trim() && changed && !reading) update({ name: name.trim(), avatar });
  }}>
    <div className="dara-profile-media">
      <Avatar account={account} profile={{ avatar }} />
      <button type="button" className="dara-secondary" disabled={reading} onClick={() => upload.current?.click()}><Upload size={16} />更换头像</button>
      {avatar && <button type="button" className="dara-muted-button" disabled={reading} onClick={() => setAvatar(undefined)}>恢复默认</button>}
      <input type="file" ref={upload} className="dara-visually-hidden" tabIndex={-1} aria-label="选择本地头像" accept="image/png,image/jpeg,image/webp"
        onChange={event => {
          const file = event.target.files?.[0];
          if (file) void readAvatar(file);
          event.target.value = "";
        }} />
    </div>
    {error && <p className="dara-error" role="alert">{error}</p>}
    <label>昵称<input value={name} onChange={event => setName(event.target.value)} maxLength={36} /></label>
    <div className="dara-account-field"><span>DaraOS ID</span><code>{demoAccounts[account].identifier}</code></div>
    <button type="submit" className="dara-primary" disabled={!changed || !name.trim() || reading}>完成</button>
  </form>;
}

const settingLabels = {
  profile: "个人资料",
  accounts: "账号管理",
  skills: "技能管理",
  appearance: "外观",
};
const settingIcons = { profile: CircleUserRound, accounts: Monitor, skills: Puzzle, appearance: Sun };

export function SettingsPanel({ section, setSection, close, update, saveFailed, retrySave, ...props }: AccountControls & {
  section: SettingsSection;
  setSection: (section: SettingsSection) => void;
  close: () => void;
  update: (profile: Partial<LocalProfile>) => void;
  saveFailed: boolean;
  retrySave: () => void;
}) {
  return <Dialog title="设置" className="dara-settings-dialog" close={close}>
    <div className="dara-settings-layout">
      <nav aria-label="设置分类">{(Object.keys(settingLabels) as SettingsSection[]).map(key => {
        const Icon = settingIcons[key];
        return <button key={key} type="button" aria-current={section === key ? "page" : undefined} onClick={() => setSection(key)}>
          <Icon size={17} />{settingLabels[key]}
        </button>;
      })}</nav>
      <div className="dara-settings-content">
        <h3>{settingLabels[section]}</h3>
        {saveFailed && <div className="dara-save-warning" role="alert"><span>这次更改尚未保存，刷新可能丢失。</span>
          <button type="button" onClick={retrySave}>重试保存</button></div>}
        {section === "profile" && <ProfileEditor account={props.account} profile={props.profile} update={update} />}
        {section === "accounts" && <>
          <p>在此浏览器切换演示身份。每个身份分别保存资料、对话和 Dara 名称。</p>
          <AccountChoices {...props} />
        </>}
        {section === "appearance" && <AppearanceChoices value={props.profile.appearance} update={appearance => update({ appearance })} />}
        {section === "skills" && <>
          <p>选择显示在输入框下方的快捷入口。</p>
          <SkillRows current={props.profile.shortcuts} toggle={id => update({
            shortcuts: props.profile.shortcuts.includes(id)
              ? props.profile.shortcuts.filter(item => item !== id)
              : skillOrder.filter(item => item === id || props.profile.shortcuts.includes(item)),
          })} />
        </>}
      </div>
    </div>
  </Dialog>;
}

function SkillRows({ current, toggle }: { current: SkillId[]; toggle: (id: SkillId) => void }) {
  return <div className="dara-catalog-rows">
    {skillOrder.map(id => {
      const { name, icon: Icon } = skills[id];
      const shown = id === "data" || current.includes(id);
      return <div key={id}><Icon size={18} /><span>{name}</span><button type="button" aria-label={`${name}快捷入口`}
        aria-pressed={shown} disabled={id === "data"} onClick={() => toggle(id)}>{id === "data" ? "默认显示" : shown ? "已显示" : "显示"}</button></div>;
    })}
  </div>;
}

export function SkillDirectory({ close, manage, choose }: { close: () => void; manage: () => void; choose: (id: SkillId) => void }) {
  const [tab, setTab] = useState<"plugins" | "skills">("skills");
  const [add, setAdd] = useState(false);
  const [query, setQuery] = useState("");
  const shown = skillOrder.filter(id => skills[id].name.includes(query.trim()));
  return <Dialog title="插件 · 技能 · 伙伴" className="dara-directory-dialog" close={close}>
    <div className="dara-directory-bar">
      <div className="dara-directory-tabs" role="group" aria-label="目录分类">
        <button type="button" aria-pressed={tab === "plugins"} onClick={() => { setTab("plugins"); setAdd(false); }}><Puzzle size={16} />插件</button>
        <button type="button" aria-pressed={tab === "skills"} onClick={() => { setTab("skills"); setAdd(false); }}><Shapes size={16} />技能</button>
      </div>
      <div className="dara-directory-actions">
        <button type="button" onClick={manage}>管理</button>
        <button type="button" aria-expanded={add} onClick={() => setAdd(!add)}>添加</button>
        {add && <div className="dara-popover dara-popover-right" role="group" aria-label="添加技能或插件">
          {["与 DaraOS 对话新建技能", "上传技能", "新建自定义连接器"].map(label => <button type="button" disabled key={label}>{label}</button>)}
          <p>连接服务后可用</p>
        </div>}
      </div>
    </div>
    {tab === "plugins" ? <p className="dara-directory-note">当前没有已接入的插件。</p> : <>
      <input type="search" aria-label="搜索技能" placeholder="搜索技能" value={query} onChange={event => setQuery(event.target.value)} />
      <p className="dara-directory-note">技能可选入输入框，执行服务尚未接入。</p>
      <div className="dara-catalog-rows">
        {shown.map(id => {
          const { name, icon: Icon } = skills[id];
          return <div key={id}><Icon size={18} /><span>{name}</span><button type="button" aria-label={`选择${name}`} onClick={() => choose(id)}>
            <PanelTop size={15} />选入输入框
          </button></div>;
        })}
        {!shown.length && <p className="dara-directory-note">没有匹配的技能。</p>}
      </div>
    </>}
  </Dialog>;
}
