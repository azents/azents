import type { AgentBrowserConfiguration } from "@azents/public-client";

export type BrowserChoiceState =
  | { type: "LOADING" }
  | { type: "ERROR"; message: string }
  | {
      type: "READY";
      configuration: AgentBrowserConfiguration;
      browserEnabled: boolean;
      readOnly: boolean;
      saving: boolean;
      error: string | null;
    };

export interface AgentBrowserChoiceProps {
  state: BrowserChoiceState;
  onRetry: () => void;
  onRefresh: () => void;
}
