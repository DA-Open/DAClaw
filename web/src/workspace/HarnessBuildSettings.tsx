import { useEffect, useState } from "react";
import { SettingsGroup, SettingsRow } from "./HarnessSettingsLayout";

type Build = { version: string; commit: string; api_compat: string };

function isBuild(value: unknown): value is Build {
  if (!value || typeof value !== "object") return false;
  const { version, commit, api_compat } = value as Partial<Build>;
  return typeof version === "string" && /^\d{1,8}\.\d{1,8}\.\d{1,8}$/.test(version) &&
    typeof commit === "string" && /^[0-9a-f]{40}$/.test(commit) &&
    typeof api_compat === "string" && /^[a-z][a-z0-9-]{0,31}$/.test(api_compat);
}

export function HarnessBuildSettings() {
  const [build, setBuild] = useState<Build | null>();
  useEffect(() => {
    const request = new AbortController();
    const signal = AbortSignal.any([request.signal, AbortSignal.timeout(5000)]);
    void fetch("/assets/dara-release.json", { signal, cache: "no-store", redirect: "error" })
      .then(async response => response.ok ? await response.json() as unknown : null)
      .then(value => {
        if (!request.signal.aborted) setBuild(isBuild(value) ? value : null);
      }).catch(() => {
        if (!request.signal.aborted) setBuild(null);
      });
    return () => request.abort();
  }, []);

  return <SettingsGroup title="DaraOS">
    <SettingsRow title="界面构建版本" controls={build === undefined ? <span role="status">正在读取版本…</span>
      : build === null ? <span>此构建未提供版本信息</span> : <strong>{build.version}</strong>} />
    {build && <>
      <SettingsRow title="源码提交" controls={<code title={build.commit}>{build.commit.slice(0, 12)}</code>} />
      <SettingsRow title="构建要求的 API 兼容级别" controls={<code>{build.api_compat}</code>} />
    </>}
  </SettingsGroup>;
}
