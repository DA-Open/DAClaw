const featureNames = [
  "workspace_management", "local_device_bridge", "local_session", "local_folder_projects", "local_folder_tree",
  "workspace_wait", "workspace_evidence", "workspace_pages",
  "workspace_multi_source", "table_sync", "device_export", "device_revision", "device_fixed_jobs", "dialogue_recovery",
  "table_input_revisions", "project_rename", "workbook_formulas", "ranked_preview",
  "local_folder_discovery", "personal_advice",
  "order_refund_reconciliation", "local_order_refund_intake",
  "local_workspace_snapshots", "local_workspace_wait_resume", "local_folder_table_operations", "local_csv_export",
] as const;

export type HarnessCapabilities = Partial<Record<typeof featureNames[number], 1>> & {
  foregroundUploads: boolean;
  foregroundVersions: boolean;
};
type SkillFlags = Partial<Record<typeof featureNames[number], unknown>> & {
  foreground_tables?: { uploads?: unknown; versions?: unknown } | null;
};

export function readHarnessCapabilities(value?: SkillFlags): HarnessCapabilities {
  const enabled: HarnessCapabilities = {
    foregroundUploads: value?.foreground_tables?.uploads === 1,
    foregroundVersions: value?.foreground_tables?.versions === 1,
  };
  for (const feature of featureNames) {
    if (value?.[feature] === 1) enabled[feature] = 1;
  }
  return enabled;
}
