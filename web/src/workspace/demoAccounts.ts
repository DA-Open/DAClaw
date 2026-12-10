import { defaultSkills } from "./catalog";
import type { SkillId } from "./catalog";

export const demoAccounts = {
  primary: { name: "演示账号 A", identifier: "demo-a" },
  secondary: { name: "演示账号 B", identifier: "demo-b" },
};
export type AccountId = keyof typeof demoAccounts;
export const accountIds = Object.keys(demoAccounts) as AccountId[];
export type Appearance = "light" | "dark";
export type LocalProfile = {
  name: string;
  avatar?: string;
  appearance: Appearance;
  shortcuts: SkillId[];
};
export type IdentitySummary = Pick<LocalProfile, "name" | "avatar">;
export type IdentityDirectory = Partial<Record<AccountId, IdentitySummary>>;

export function identitySummary(id: AccountId, profile?: IdentitySummary): IdentitySummary {
  return profile ? { name: profile.name, avatar: profile.avatar } : { name: demoAccounts[id].name };
}

const accountKey = "daraos-demo-account";

export function initialAccount(): AccountId {
  try { return sessionStorage.getItem(accountKey) === "secondary" ? "secondary" : "primary"; }
  catch { return "primary"; }
}

export function rememberAccount(id: AccountId) {
  try { sessionStorage.setItem(accountKey, id); } catch { /* The selection remains active in this tab. */ }
}

export function initialProfile(id: AccountId): LocalProfile {
  let appearance: Appearance = "light";
  try {
    if (id === "primary" && localStorage.getItem("daraos-chat-theme") === "dark") appearance = "dark";
  } catch { /* Use the default theme when browser storage is unavailable. */ }
  return { name: demoAccounts[id].name, appearance, shortcuts: defaultSkills };
}
