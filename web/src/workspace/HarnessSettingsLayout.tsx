import type { ReactNode } from "react";
import "./harness-settings-layout.css";

export function SettingsGroup({ title, children }: { title: string; children: ReactNode }) {
  return <section className="dara-settings-group" aria-label={title}>
    <h3>{title}</h3>
    <div className="dara-settings-group-items">{children}</div>
  </section>;
}

export function SettingsRow({ title, description, controls, children }: {
  title: ReactNode;
  description?: ReactNode;
  controls?: ReactNode;
  children?: ReactNode;
}) {
  return <div className="dara-settings-row">
    <div className="dara-settings-row-main">
      <div className="dara-settings-row-copy">
        <div className="dara-settings-row-title">{title}</div>
        {description && <div className="dara-settings-description">{description}</div>}
      </div>
      {controls && <div className="dara-settings-row-controls">{controls}</div>}
    </div>
    {children && <div className="dara-settings-row-extra">{children}</div>}
  </div>;
}
