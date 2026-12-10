import type { HarnessClient } from "./harnessClient";
import { HarnessWatchSuggestions } from "./HarnessWatchSetup";

export function HarnessScheduledSuggestions({ client }: { client: HarnessClient }) {
  return <section className="dara-scheduled-suggestions" aria-labelledby="dara-scheduled-suggestions-title">
    <h2 id="dara-scheduled-suggestions-title">关注建议</h2>
    <HarnessWatchSuggestions client={client} />
  </section>;
}
