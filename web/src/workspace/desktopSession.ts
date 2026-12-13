type DesktopBridge = {
  credentialIsolation: boolean;
  managedLocal?: boolean;
  capabilities(): Promise<{ remember: boolean; notifications: boolean }>;
  login(token: string, remember: boolean): Promise<boolean>;
  restore(): Promise<string | null>;
  forget(): Promise<void>;
  notifyConversation(message: { conversationId: string; messageId?: string }): void;
};

export const desktopBridge = (window as Window & { daraDesktop?: DesktopBridge }).daraDesktop;
