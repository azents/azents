"use client";

import { useAgentLifecycle } from "@/shared/agent-session/useAgentLifecycle";
import { trpc } from "@/trpc/client";
import type { AgentBrowserChoiceProps } from "../browserChoiceTypes";

export function useAgentBrowserChoice({
  handle,
  agentId,
  disabled,
}: {
  handle: string;
  agentId: string;
  disabled: boolean;
}): AgentBrowserChoiceProps {
  const utils = trpc.useUtils();
  const input = { handle, agentId };
  const { agent, readOnly } = useAgentLifecycle({ handle, agentId });
  const query = trpc.agent.getBrowserConfiguration.useQuery(input, {
    refetchInterval: (current): number | false => {
      switch (current.state.data?.state) {
        case "applying":
          return 2_000;
        case "offline":
          return 5_000;
        default:
          return false;
      }
    },
  });
  const mutation = trpc.agent.replaceBrowserConfiguration.useMutation({
    onSuccess: async (configuration): Promise<void> => {
      utils.agent.getBrowserConfiguration.setData(input, configuration);
      await Promise.all([
        utils.agent.getBrowserConfiguration.invalidate(input),
        utils.browser.invalidate(),
      ]);
    },
    onError: async (): Promise<void> => {
      await utils.agent.getBrowserConfiguration.invalidate(input);
    },
  });
  const browserEnabled = agent?.browser_enabled === true;
  const canManage =
    browserEnabled &&
    !disabled &&
    !readOnly &&
    agent.toolkit_management_available === true;
  return {
    state: query.isError
      ? { type: "ERROR", message: query.error.message }
      : !query.data
        ? { type: "LOADING" }
        : {
            type: "READY",
            configuration: query.data,
            browserEnabled,
            readOnly: !canManage,
            saving: mutation.isPending,
            error: mutation.error?.message ?? null,
          },
    onRetry: (): void => {
      if (canManage && !mutation.isPending && query.data?.state === "failed") {
        mutation.mutate({
          ...input,
          expectedIntentId: query.data.intent_id,
          implementation: "patchright",
          retry: true,
        });
      }
    },
    onRefresh: (): void => {
      void utils.agent.getBrowserConfiguration.invalidate(input);
    },
  };
}
