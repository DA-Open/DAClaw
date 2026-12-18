export type UpdateState = { status: string; currentVersion: string; version?: string; notes?: string };

export type DesktopUpdates = {
  status(): Promise<UpdateState>;
  check(): Promise<UpdateState>;
  install(): Promise<UpdateState>;
  dismiss(): Promise<UpdateState>;
  watch(listener: (value: UpdateState) => void): () => void;
};

type DesktopBridge = {
  credentialIsolation: boolean;
  managedLocal?: boolean;
  macOS?: boolean;
  updates?: DesktopUpdates;
  capabilities(): Promise<{ remember: boolean; notifications: boolean }>;
  login(token: string, remember: boolean): Promise<boolean>;
  restore(): Promise<string | null>;
  forget(): Promise<void>;
  pickEvaluationFolder?(kind: "dataset" | "output" | "download"): Promise<{ ref: string; label: string } | null>;
  notifyConversation(message: { conversationId: string; messageId?: string }): void;
};

export const desktopBridge = (window as Window & { daraDesktop?: DesktopBridge }).daraDesktop;
