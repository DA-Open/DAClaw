import { pathId } from "./harnessClient";

export type TransformRegistration = {
  state: "available" | "active" | "stopped" | "unavailable";
  can_register: boolean;
  output_revision?: number;
  progress?: string;
};

export type TransformWatch = {
  id: string;
  task_id: string;
  title: string;
  source_names: string[];
  conversation_id?: string;
  project_name?: string;
  paused: boolean;
  output_revision?: number;
  progress?: string;
};

export const transformPath = (task: string) => "/data-transforms/" + pathId(task);
export const transformWatchPath = (task: string) => "/watches?" + new URLSearchParams({ transform: task });
