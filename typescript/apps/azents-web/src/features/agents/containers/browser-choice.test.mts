import assert from "node:assert/strict";
import { test } from "node:test";
import {
  HookHarness,
  invoke,
  object,
} from "../../../shared/testing/hook-test-harness.ts";

function fixture(enabled: boolean | null): {
  harness: HookHarness;
  mutations: unknown[];
} {
  const harness = new HookHarness();
  const mutations: unknown[] = [];
  const configuration = {
    intent_id: "intent-1",
    requested: "patchright",
    state: "failed",
    reason_code: "browser_configuration_unsupported",
  };
  harness.load(
    new URL("./useAgentBrowserChoice.ts", import.meta.url),
    "useAgentBrowserChoice",
    {
      react: harness.react,
      "@/shared/agent-session/useAgentLifecycle": {
        useAgentLifecycle: (): unknown => ({
          agent: {
            browser_enabled: enabled,
            toolkit_management_available: true,
          },
          readOnly: false,
        }),
      },
      "@/trpc/client": {
        trpc: {
          useUtils: (): unknown => ({}),
          agent: {
            getBrowserConfiguration: {
              useQuery: (): unknown => ({
                data: configuration,
                isError: false,
              }),
            },
            replaceBrowserConfiguration: {
              useMutation: (): unknown => ({
                isPending: false,
                error: null,
                reset: (): void => {},
                mutate: (input: unknown): void => {
                  mutations.push(input);
                },
              }),
            },
          },
        },
      },
    },
    {},
  );
  harness.render({ handle: "workspace", agentId: "agent-1", disabled: false });
  return {
    harness,
    mutations,
  };
}

for (const enabled of [false, null]) {
  void test(`browser ${String(enabled)} blocks retry`, () => {
    const { harness, mutations } = fixture(enabled);
    const view = harness.render();
    assert.equal(object(view.state).browserEnabled, false);
    assert.equal(object(view.state).readOnly, true);
    invoke(view.onRetry);
    assert.equal(mutations.length, 0);
  });
}

void test("failed Browser startup retries Patchright for the exact intent", () => {
  const { harness, mutations } = fixture(true);
  invoke(harness.render().onRetry);
  assert.deepEqual(
    mutations.map((mutation) => ({ ...object(mutation) })),
    [
      {
        handle: "workspace",
        agentId: "agent-1",
        expectedIntentId: "intent-1",
        implementation: "patchright",
        retry: true,
      },
    ],
  );
});
