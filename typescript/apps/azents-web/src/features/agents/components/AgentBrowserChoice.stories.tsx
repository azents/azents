import { expect, fn, userEvent, within } from "storybook/test";
import { StorybookCanvas } from "@/shared/storybook/StorybookCanvas";
import { AgentBrowserChoice } from "./AgentBrowserChoice";
import type { BrowserChoiceState } from "../browserChoiceTypes";
import type { AgentBrowserConfiguration } from "@azents/public-client";
import type { Meta, StoryObj } from "@storybook/nextjs-vite";

const configuration: AgentBrowserConfiguration = {
  agent_id: "agent-1",
  intent_id: "0123456789abcdef0123456789abcdef",
  requested: "patchright",
  applied: null,
  state: "failed",
  reason_code: "browser_unavailable",
  runtime_id: "runtime-1",
  runner_generation: 7,
};

function ready(
  overrides: Partial<Extract<BrowserChoiceState, { type: "READY" }>>,
): BrowserChoiceState {
  return {
    type: "READY",
    configuration,
    browserEnabled: true,
    readOnly: false,
    saving: false,
    error: null,
    ...overrides,
  };
}

const meta = {
  title: "Agents/BrowserChoice",
  tags: ["ci-contract"],
  component: AgentBrowserChoice,
  decorators: [
    (Story): React.ReactElement => (
      <StorybookCanvas>
        <Story />
      </StorybookCanvas>
    ),
  ],
  args: { state: ready({}), onRetry: fn(), onRefresh: fn() },
} satisfies Meta<typeof AgentBrowserChoice>;
export default meta;
type Story = StoryObj<typeof meta>;

export const Applying: Story = {
  args: {
    state: ready({
      configuration: { ...configuration, state: "applying", reason_code: null },
    }),
  },
};

export const Offline: Story = {
  args: {
    state: ready({
      configuration: {
        ...configuration,
        state: "offline",
        reason_code: null,
        runtime_id: null,
        runner_generation: null,
      },
    }),
  },
};

export const Failed: Story = {
  play: async ({ canvasElement, args }): Promise<void> => {
    await userEvent.click(
      within(canvasElement).getByRole("button", {
        name: "Retry browser startup",
      }),
    );
    await expect(args.onRetry).toHaveBeenCalledOnce();
  },
};

export const ReadOnly: Story = {
  args: { state: ready({ readOnly: true }) },
  play: async ({ canvasElement }): Promise<void> => {
    await expect(
      within(canvasElement).getByRole("button", {
        name: "Retry browser startup",
      }),
    ).toBeDisabled();
  },
};

export const BrowserDisabled: Story = {
  args: {
    state: ready({
      browserEnabled: false,
      error: "Browser settings changed elsewhere.",
    }),
  },
  play: async ({ canvasElement }): Promise<void> => {
    await expect(
      within(canvasElement).queryByRole("alert"),
    ).not.toBeInTheDocument();
  },
};
