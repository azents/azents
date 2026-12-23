import { useRef, useState } from "react";
import { expect, userEvent, waitFor, within } from "storybook/test";
import { ScrollContainedViewport } from "@/shared/components/ScrollContainedViewport";
import { createChatMessage } from "../story-fixtures";
import { workspacePanelStoryFixture } from "../workspace-story-fixture";
import { ChatSessionView } from "./ChatSessionView";
import type { ChatSessionContainerOutput } from "../containers/useChatSessionContainer";
import type { ChatSessionViewContainerOutput } from "../containers/useChatSessionViewContainer";
import type { SessionPanelView } from "../session-panel/sessionPanel";
import type { SubagentNavigationLinks } from "../subagentNavigation";
import type { WorkspacePanelContainerOutput } from "../workspace/containers/useWorkspacePanelContainer";
import type { ComposerSubscriptionUsagePresentationProps } from "@/shared/subscription-usage/ComposerSubscriptionUsage";
import type {
  AgentModelSelection,
  AgentResponse,
  AgentSessionResponse,
} from "@azents/public-client";
import type { Meta, StoryObj } from "@storybook/nextjs-vite";

type RuntimeTerminalContainerOutput =
  ChatSessionViewContainerOutput["terminal"];

const noop = (): void => {};
const sendMessage = (): Promise<boolean> => Promise.resolve(true);

const subscriptionModel: AgentModelSelection = {
  llm_provider_integration_id: "integration-openrouter",
  provider: "openrouter",
  model_identifier: "openai/gpt-5.1",
  model_display_name: "GPT 5.1",
  model_developer: "openai",
  model_family: "gpt-5",
  normalized_capabilities: {
    reasoning: { supported: true, effort_levels: ["low", "medium", "high"] },
    built_in_tools: { supported: ["web_search"] },
    context_window: { max_input_tokens: 128_000, max_output_tokens: null },
    modalities: { input: ["text"], output: ["text"] },
    tool_calling: { supported: true },
    parameters: {},
    compatibility: {},
  },
  model_snapshot: {},
  pricing: null,
  source_metadata: null,
  last_refreshed_at: "2026-08-20T10:00:00Z",
};

const agent: AgentResponse = {
  deletion_status: null,
  id: "agent_release",
  name: "Release Operator",
  description: "Coordinates release checklists and CI follow-up.",
  type: "private",
  enabled: true,
  avatar: null,
  selectable_model_options: [
    {
      label: "default",
      candidates: [
        {
          model_selection: subscriptionModel,
          settings: {
            context_window_tokens: null,
            max_output_tokens: null,
            builtin_tools: [{ name: "web_search" }],
          },
        },
      ],
      subagent_enabled: true,
      subagent_guidance: "Use for release coordination.",
      execution_option_definitions: [],
    },
  ],
  main_model_label: "default",
  lightweight_model_label: "default",
  effective_context_window_tokens: 128_000,
  effective_auto_compaction_threshold_tokens: 115_000,
  model_parameters: { reasoning_effort: "medium" },
  system_prompt: "Coordinate release work for the workspace.",
  runtime_profile_id: "runtime_profile_standard",
  runtime_profile_selection_version: 1,
  runtime_profile_available: true,
  runtime_profile_availability_reason_code: null,
  runtime_capability: "managed",
  runtime_capability_version: 2,
  runtime_profile_configuration_status: "configured",
  runtime_add_available: false,
  runtime_remove_available: true,
  toolkit_management_available: true,
  browser_enabled: false,
  terminal_enabled: true,
  infrastructure_terminal_enabled: true,
  workspace_terminal_enabled: true,
  effective_terminal_enabled: true,
  terminal_denied_scope: null,
  memory_enabled: true,
  tool_search_enabled: false,
  max_turns: null,
  auto_archive_ttl_days: 30,
  routine_check_interval_minutes: 30,
  routine_min_action_delay_minutes: 30,
  subagent_settings: { max_subagents: 3, max_depth: 1 },
  created_at: "2026-08-20T09:00:00Z",
  updated_at: "2026-08-20T09:00:00Z",
};

const session: AgentSessionResponse = {
  id: "session_release",
  agent_id: agent.id,
  current_model_target_label: "default",
  current_reasoning_effort: "medium",
  current_enabled_execution_options: [],
  title: "Release readiness review",
  title_source: "manual",
  status: "active",
  archived_at: null,
  purge_after: null,
  archive_retention_days_snapshot: null,
  primary_kind: null,
  product_mode: "team",
  run_state: "idle",
  pinned: false,
  unread_terminal_run_id: null,
  auto_archive_after: null,
  created_at: "2026-08-20T09:30:00Z",
  updated_at: "2026-08-20T10:00:00Z",
};

const subscriptionUsage: ComposerSubscriptionUsagePresentationProps = {
  resetKey: "integration-openrouter",
  onRefresh: async (): Promise<void> => {},
  state: {
    type: "UNAVAILABLE",
    reason: "temporarily_unavailable",
    retryable: true,
  },
};

const workspacePanel: WorkspacePanelContainerOutput = {
  state: workspacePanelStoryFixture.state,
  metricsState: { type: "LOADING" },
  workspaceUploads: workspacePanelStoryFixture.workspaceUploads,
  readOnly: false,
  runtimeWebServices: {
    readOnly: false,
    state: {
      type: "READY",
      services: [],
      runtimeAvailable: false,
    },
    action: null,
    mutationError: null,
    onCreate: noop,
    onUpdate: noop,
    onTurnOn: noop,
    onTurnOff: noop,
    onReset: noop,
    onDelete: noop,
  },
  activeTab: "workspace",
  restartConfirmOpen: false,
  resetConfirmOpen: false,
  onSetActiveTab: noop,
  onOpenRestartConfirm: noop,
  onCloseRestartConfirm: noop,
  onConfirmRestart: noop,
  onOpenResetConfirm: noop,
  onCloseResetConfirm: noop,
  onConfirmReset: noop,
  projectState: {
    type: "READY",
    projects: [],
    registrationDialog: { type: "CLOSED" },
    isRegisteringProject: false,
    isCreatingWorktree: false,
    registerProjectError: null,
    pendingDeleteProjectId: null,
  },
  runtimeSettingsHref: "/w/engineering/agents/agent_release/settings/runtime",
  onStartRuntime: noop,
  onStopRuntime: noop,
  onRestartRuntime: noop,
  onResetRuntime: noop,
  onOpenDirectory: noop,
  onOpenFile: noop,
  onShowInfo: noop,
  onBackToBrowser: noop,
  onToggleSelectedPath: noop,
  onClearSelection: noop,
  onRefresh: noop,
  onCreateDirectory: noop,
  onRenamePath: noop,
  onMovePath: noop,
  onDeletePath: noop,
  onBulkMovePaths: noop,
  onBulkDeletePaths: noop,
  getDownloadHref: (path: string): string => `/download?path=${path}`,
  projectPickerState: { type: "CLOSED" },
  isProjectPickerOpen: false,
  onOpenProjectPicker: noop,
  onCloseProjectPicker: noop,
  onOpenProjectPickerDirectory: noop,
  onSelectProjectPickerDirectory: noop,
  onRefreshProjectPicker: noop,
  onStartRuntimeForProjectPicker: noop,
  onRestartRuntimeForProjectPicker: noop,
  onCloseProjectRegistration: noop,
  onSetProjectRegistrationMode: noop,
  onSetProjectRegistrationStartingRef: noop,
  onSubmitProjectRegistration: noop,
  onDeleteProject: noop,
  onRemoveProjectEntry: noop,
  onDeleteWorktreeProjectEntry: noop,
  onSetBrowserMode: noop,
};

const chatSession: ChatSessionContainerOutput = {
  sessionId: session.id,
  chatViewState: { type: "READY" },
  chatTimelineState: { type: "LATEST_FOLLOWING" },
  messages: [
    createChatMessage({
      id: "message-user",
      role: "user",
      content: "Summarize the release blockers.",
      senderUserId: "user_ada",
    }),
    createChatMessage({
      id: "message-assistant",
      content: "The staging deployment is ready for approval.",
    }),
  ],
  timelineEvents: [],
  pendingInputBuffers: [],
  pendingMailboxEntries: [],
  connectionStatus: "connected",
  isResponsePending: false,
  isWritePending: false,
  isModelResponsePending: false,
  lastEventReceivedAt: "2026-08-20T10:00:00Z",
  liveRun: null,
  hasMore: false,
  isLoadingMore: false,
  isLoadingNewer: false,
  appliedInferenceProfile: null,
  defaultInferenceProfile: {
    model_target_label: "default",
    reasoning_effort: "medium",
    enabled_execution_options: [],
  },
  onApplyInferenceProfile: sendMessage,
  onSendInput: sendMessage,
  onDeletePendingInputBuffer: noop,
  onClearGoal: sendMessage,
  onUpdateGoal: sendMessage,
  onPauseGoal: sendMessage,
  onResumeGoal: sendMessage,
  onLoadMore: noop,
  onLoadNewer: noop,
  onResetToLatest: noop,
  onSubmitMessageEdit: sendMessage,
  onRetryFailedRun: sendMessage,
  isCompacting: false,
  wasCommandBlocked: false,
  isStopAvailable: false,
  isStopPending: false,
  onStopRequest: noop,
  inputActions: [],
  authorizationRequests: [],
  onAuthorizationComplete: noop,
  actionExecutions: [],
  tokenUsage: null,
  goal: { objective: null, status: null },
  todo: { items: [] },
};

const subagentNavigation: SubagentNavigationLinks = {
  currentName: "CI investigator",
  currentPath: "/ci-investigator",
  parent: {
    session_agent_id: "session-agent-parent",
    agent_session_id: "session_parent",
    parent_session_agent_id: null,
    name: "Release coordinator",
    path: "/",
  },
  root: {
    session_agent_id: "session-agent-root",
    agent_session_id: "session_root",
    parent_session_agent_id: null,
    name: "Release coordinator",
    path: "/",
  },
};

const terminal: RuntimeTerminalContainerOutput = {
  readOnly: false,
  projection: {
    state: "ready",
    reason_code: null,
    denied_scope: null,
    can_start_runtime: false,
    can_open_or_attach: true,
    terminal: null,
  },
  projectionLoading: false,
  presentation: "collapsed",
  connection: { type: "idle" },
  replayTruncated: false,
  hasNewOutput: false,
  ctrlActive: false,
  altActive: false,
  hostRef: noop,
  onExpand: noop,
  onFocus: noop,
  onCollapse: noop,
  onReturnToDock: noop,
  onTerminate: noop,
  onRetry: noop,
  onToggleCtrl: noop,
  onToggleAlt: noop,
  onSoftwareKey: noop,
  onFocusKeyboard: noop,
  dockHeight: 260,
  onDockResizeStart: noop,
  onDockResizeBy: noop,
};

const args: ChatSessionViewContainerOutput = {
  handle: "engineering",
  agent,
  sessionId: session.id,
  headerSession: session,
  onUpdateTitle: () => Promise.resolve(session),
  chatSession,
  currentWorkspaceProfile: { userId: "user_ada", name: "Ada Lovelace" },
  subscriptionUsage,
  onInferenceProfileChange: noop,
  workspacePanel,
  subagentNavigation: null,
  terminal,
  terminalMobile: false,
  supportingContent: null,
  panel: {
    activeView: "files",
    activationRevision: 0,
    opened: true,
    onSelect: noop,
    onOpen: noop,
    onClose: noop,
    containerRef: { current: null },
    chatRatio: 0.55,
    onResizeStart: noop,
    onResizeBy: noop,
    initialTaskId: null,
    openInitialTaskForEdit: false,
  },
  onSessionTitleChange: noop,
};

function InteractiveSession(
  props: ChatSessionViewContainerOutput,
): React.ReactElement {
  const [activeView, setActiveView] = useState<SessionPanelView>(
    props.panel.activeView,
  );
  const [activationRevision, setActivationRevision] = useState(
    props.panel.activationRevision,
  );
  const [opened, setOpened] = useState(props.panel.opened);
  const containerRef = useRef<HTMLDivElement>(null);
  const [chatRatio, setChatRatio] = useState(props.panel.chatRatio);
  return (
    <ChatSessionView
      {...props}
      panel={{
        ...props.panel,
        activeView,
        activationRevision,
        opened,
        containerRef,
        chatRatio,
        onSelect: (view) => {
          setActiveView(view);
          setActivationRevision((revision) => revision + 1);
        },
        onOpen: () => {
          setOpened(true);
          setActivationRevision((revision) => revision + 1);
        },
        onClose: () => setOpened(false),
        onResizeBy: (delta) =>
          setChatRatio((value) =>
            Math.min(0.75, Math.max(0.35, value + delta)),
          ),
      }}
    />
  );
}

const meta = {
  component: ChatSessionView,
  tags: ["ci-contract"],
  render: (props) => <InteractiveSession {...props} />,
  decorators: [
    (Story) => (
      <ScrollContainedViewport>
        <Story />
      </ScrollContainedViewport>
    ),
  ],
  args,
} satisfies Meta<typeof ChatSessionView>;

export default meta;

type Story = StoryObj<typeof meta>;

export const Conversation = {
  play: async ({ canvasElement }) => {
    const canvas = within(canvasElement);
    const tablist = canvas.getByRole("tablist", { name: "Files" });
    const firstTab = canvas.getByRole("tab", { name: "Files" });
    const label = firstTab.querySelector("span");
    const separator = canvas.getByRole("separator", {
      name: "Resize session panel",
    });
    if (label === null) {
      throw new Error("Expected the desktop tab label element.");
    }

    await expect(getComputedStyle(label).display).toBe("none");
    const initialTablistWidth = tablist.getBoundingClientRect().width;
    const initialSeparatorLeft = separator.getBoundingClientRect().left;
    await expect(initialTablistWidth).toBeGreaterThan(0);
    await expect(initialSeparatorLeft).toBeGreaterThan(0);
  },
} satisfies Story;

export const BrowserDisabled = {
  args: {
    agent: { ...agent, browser_enabled: false },
    panel: { ...args.panel, activeView: "browser" },
    supportingContent: (
      <div data-browser-panel-probe>Browser content must not mount</div>
    ),
  },
  play: async ({ canvasElement }) => {
    const canvas = within(canvasElement);
    await expect(canvas.queryByRole("tab", { name: "Browser" })).toBeNull();
    await expect(
      canvasElement.querySelector("[data-browser-panel-probe]"),
    ).toBeNull();
  },
} satisfies Story;

export const BrowserEnabled = {
  args: { agent: { ...agent, browser_enabled: true } },
  play: async ({ canvasElement }) => {
    await expect(
      within(canvasElement).getByRole("tab", { name: "Browser" }),
    ).toBeInTheDocument();
  },
} satisfies Story;

export const MobilePanel = {
  args: { terminalMobile: true },
  globals: { viewport: { value: "mobile1", isRotated: false } },
  play: async ({ canvasElement }) => {
    const title = canvasElement.querySelector("[data-session-panel-title]");
    const panel = title === null ? null : title.closest("[aria-label]");
    if (title === null || panel === null) {
      throw new Error("Expected the mobile session panel title.");
    }
    await expect(title).toHaveTextContent("Tools");
    await expect(panel.getBoundingClientRect().top).toBeGreaterThan(0);
    const canvas = within(canvasElement);
    await expect(
      Math.abs(panel.getBoundingClientRect().width - window.innerWidth),
    ).toBeLessThan(1);
    await expect(canvas.queryByRole("tab", { name: "Chat" })).toBeNull();
    await expect(document.documentElement.scrollWidth).toBeLessThanOrEqual(
      window.innerWidth,
    );
    await userEvent.click(
      await canvas.findByRole("button", { name: "Scroll to more tabs" }),
    );
    await expect(
      await canvas.findByRole("button", { name: "Scroll to previous tabs" }),
    ).toBeVisible();
  },
} satisfies Story;

export const MobileChat = {
  args: { terminalMobile: true, panel: { ...args.panel, opened: false } },
  globals: { viewport: { value: "mobile1", isRotated: false } },
  play: async ({ canvasElement }) => {
    const canvas = within(canvasElement);
    const composer = canvasElement.querySelector(
      'textarea[name="chat-message"]',
    );
    if (!(composer instanceof HTMLTextAreaElement)) {
      throw new Error("Expected the conversation composer.");
    }
    const draft = "Keep this draft while inspecting the session";
    await userEvent.type(composer, draft);
    await userEvent.click(
      canvas.getByRole("button", { name: "Toggle session panel" }),
    );
    await userEvent.click(canvas.getByRole("tab", { name: "Services" }));
    await expect(canvas.getByRole("tab", { name: "Services" })).toHaveAttribute(
      "aria-selected",
      "true",
    );
    await userEvent.click(canvas.getByRole("tab", { name: "Context" }));
    await expect(canvas.getByRole("tab", { name: "Context" })).toHaveAttribute(
      "aria-selected",
      "true",
    );
    await userEvent.click(
      canvas.getByRole("button", { name: "Close session panel" }),
    );
    await expect(composer).toBeVisible();
    await expect(composer).toHaveValue(draft);
  },
} satisfies Story;

export const MobileKeyboardDemo = {
  args: {
    headerSession: { ...session, title: "Composer overlay" },
    terminalMobile: true,
    panel: { ...args.panel, opened: false },
    subscriptionUsage: null,
    chatSession: {
      ...chatSession,
      sessionId: "mobile-keyboard-css-demo",
      messages: Array.from({ length: 16 }, (_, index) =>
        createChatMessage({
          id: `keyboard-css-demo-${index}`,
          role: index % 2 === 0 ? "user" : "assistant",
          content:
            index % 2 === 0
              ? "Can I scroll the conversation while keeping the input stable?"
              : "The input floats above the conversation. Space at the end follows the input height so the final message can be read above it.",
        }),
      ),
    },
  },
} satisfies Story;

class SimulatedVisualViewport extends EventTarget {
  height = document.documentElement.clientHeight;
  offsetTop = 0;
  scale = 1;
}

function replaceVisualViewport(
  value: SimulatedVisualViewport | null,
): () => void {
  const descriptor = Object.getOwnPropertyDescriptor(window, "visualViewport");
  Object.defineProperty(window, "visualViewport", {
    configurable: true,
    value,
  });
  return () => {
    if (descriptor) {
      Object.defineProperty(window, "visualViewport", descriptor);
    } else {
      Reflect.deleteProperty(window, "visualViewport");
    }
  };
}

export const MobileKeyboardViewport = {
  ...MobileKeyboardDemo,
  globals: { viewport: { value: "mobile1", isRotated: false } },
  beforeEach: () => replaceVisualViewport(new SimulatedVisualViewport()),
  play: async ({ canvasElement }) => {
    const canvas = within(canvasElement);
    const composer = canvas.getByRole("textbox", { name: "Chat message" });
    const frame = canvasElement.querySelector(
      "[data-scroll-contained-viewport]",
    );
    const overlay = canvasElement.querySelector("[data-chat-composer-overlay]");
    const visual = window.visualViewport;
    if (
      !(frame instanceof HTMLElement) ||
      !(overlay instanceof HTMLElement) ||
      !(visual instanceof SimulatedVisualViewport)
    ) {
      throw new Error(
        "Expected the chat frame, composer and simulated viewport.",
      );
    }
    const original = frame.getBoundingClientRect();
    const layoutHeight = document.documentElement.clientHeight;
    visual.height = layoutHeight;

    const expectBounds = async (top: number, height: number): Promise<void> => {
      await waitFor(async () => {
        await expect(frame.getBoundingClientRect().top).toBeCloseTo(top, 0);
        await expect(frame.getBoundingClientRect().height).toBeCloseTo(
          height,
          0,
        );
        await expect(overlay.getBoundingClientRect().bottom).toBeCloseTo(
          top + height,
          0,
        );
      });
    };

    await userEvent.click(composer);
    await expect(composer).toHaveFocus();
    await expectBounds(original.top, original.height);

    // Simulate Safari shrinking and then panning the visual viewport while
    // leaving the layout viewport unchanged.
    visual.height = Math.round(layoutHeight * 0.6);
    visual.dispatchEvent(new Event("resize"));
    await expectBounds(0, visual.height);
    visual.offsetTop = Math.round(layoutHeight * 0.18);
    visual.dispatchEvent(new Event("scroll"));
    await expectBounds(visual.offsetTop, visual.height);
    await expect(document.documentElement.clientHeight).toBe(layoutHeight);
    await expect(composer).toHaveFocus();

    visual.scale = 1.5;
    visual.dispatchEvent(new Event("resize"));
    await expectBounds(original.top, original.height);
    visual.scale = 1;
    visual.dispatchEvent(new Event("resize"));
    await expectBounds(visual.offsetTop, visual.height);

    // The keyboard can be dismissed without blurring the textarea.
    visual.offsetTop = 0;
    visual.height = layoutHeight;
    visual.dispatchEvent(new Event("resize"));
    await expectBounds(original.top, original.height);
    await expect(composer).toHaveFocus();

    visual.height = Math.round(layoutHeight * 0.6);
    visual.dispatchEvent(new Event("resize"));
    await expectBounds(0, visual.height);
    const model = canvas.getByRole("button", { name: "Model" });
    const pointer = userEvent.setup();
    await pointer.pointer({ target: model, keys: "[MouseLeft>]" });
    await expect(composer).not.toHaveFocus();
    // Blurring on pointer down must not move the button before release.
    await expectBounds(0, visual.height);
    await pointer.pointer({ target: model, keys: "[/MouseLeft]" });
    await waitFor(() =>
      expect(
        within(document.body).getByRole("dialog", { name: "Model" }),
      ).toBeVisible(),
    );
    visual.height = layoutHeight;
    visual.dispatchEvent(new Event("resize"));
    await expectBounds(original.top, original.height);
    // A later change without composer focus must not start tracking again.
    visual.offsetTop = Math.round(layoutHeight * 0.18);
    visual.height = Math.round(layoutHeight * 0.6);
    visual.dispatchEvent(new Event("resize"));
    await expectBounds(original.top, original.height);
  },
} satisfies Story;

export const MobileKeyboardTouchFocus = {
  ...MobileKeyboardDemo,
  globals: { viewport: { value: "mobile1", isRotated: false } },
  beforeEach: () => {
    const restoreVisual = replaceVisualViewport(new SimulatedVisualViewport());
    const userAgent = Object.getOwnPropertyDescriptor(navigator, "userAgent");
    Object.defineProperty(navigator, "userAgent", {
      configurable: true,
      value: "iPhone",
    });
    return () => {
      restoreVisual();
      if (userAgent) {
        Object.defineProperty(navigator, "userAgent", userAgent);
      } else {
        Reflect.deleteProperty(navigator, "userAgent");
      }
    };
  },
  play: async ({ canvasElement }) => {
    const input = within(canvasElement).getByRole("textbox", {
      name: "Chat message",
    });
    const visual = window.visualViewport;
    if (
      !(visual instanceof SimulatedVisualViewport) ||
      !(input instanceof HTMLTextAreaElement)
    ) {
      throw new Error("Expected the composer and simulated visual viewport.");
    }
    const layoutHeight = document.documentElement.clientHeight;
    visual.height = layoutHeight;
    const body = document.body;
    const focusProperty = Object.getOwnPropertyDescriptor(input, "focus");
    const focus = input.focus.bind(input);
    let focusWithoutScroll = 0;
    Object.defineProperty(input, "focus", {
      configurable: true,
      value: (options?: FocusOptions): void => {
        if (options?.preventScroll) {
          focusWithoutScroll++;
        }
        focus(options);
      },
    });
    const animateProperty = Object.getOwnPropertyDescriptor(body, "animate");
    const animate = body.animate.bind(body);
    const animations: Animation[] = [];
    body.animate = (keyframes, options) => {
      const animation = animate(keyframes, options);
      animation.pause();
      animations.push(animation);
      return animation;
    };

    const start = new Touch({ identifier: 1, target: input, clientX: 10 });
    const dragEnd = new Touch({ identifier: 1, target: input, clientX: 30 });
    const sendTouch = (
      type: "touchstart" | "touchend",
      touch: Touch,
    ): boolean =>
      input.dispatchEvent(
        new TouchEvent(type, {
          bubbles: true,
          cancelable: true,
          touches: type === "touchstart" ? [touch] : [],
          changedTouches: [touch],
        }),
      );

    try {
      sendTouch("touchstart", start);
      await expect(sendTouch("touchend", dragEnd)).toBe(true);
      await expect(focusWithoutScroll).toBe(0);
      sendTouch("touchstart", start);
      await expect(sendTouch("touchend", start)).toBe(false);
      await expect(input).toHaveFocus();
      await expect(focusWithoutScroll).toBe(1);
      sendTouch("touchstart", start);
      await expect(sendTouch("touchend", start)).toBe(true);
      await expect(focusWithoutScroll).toBe(1);

      visual.height = Math.round(layoutHeight * 0.6);
      visual.dispatchEvent(new Event("resize"));
      await waitFor(() => expect(animations.length).toBe(1));
      const resizeAnimation = animations.at(0);
      if (!resizeAnimation) {
        throw new Error("Expected a keyboard resize animation.");
      }
      resizeAnimation.currentTime = 40;
      const intermediate = body.getBoundingClientRect().height;
      await expect(intermediate).toBeGreaterThan(visual.height);
      await expect(intermediate).toBeLessThan(layoutHeight);
      resizeAnimation.finish();
      await expect(body.getBoundingClientRect().height).toBe(visual.height);
      await expect(window.scrollY).toBe(0);

      await userEvent.type(input, "A draft with a caret position");
      input.blur();
      sendTouch("touchstart", start);
      await expect(sendTouch("touchend", start)).toBe(true);
      await expect(input).toHaveFocus();
      await expect(focusWithoutScroll).toBe(2);
    } finally {
      for (const animation of animations) {
        animation.cancel();
      }
      if (focusProperty) {
        Object.defineProperty(input, "focus", focusProperty);
      } else {
        Reflect.deleteProperty(input, "focus");
      }
      if (animateProperty) {
        Object.defineProperty(body, "animate", animateProperty);
      } else {
        Reflect.deleteProperty(body, "animate");
      }
    }
  },
} satisfies Story;

export const OverlayWithoutVisualViewport = {
  ...MobileKeyboardDemo,
  args: {
    ...MobileKeyboardDemo.args,
    headerSession: { ...session, title: "Composer overlay · no viewport API" },
  },
  beforeEach: () => replaceVisualViewport(null),
  play: async ({ canvasElement }) => {
    await expect(window.visualViewport).toBeNull();
    const overlay = canvasElement.querySelector("[data-chat-composer-overlay]");
    const column = canvasElement.querySelector("[data-chat-gesture-column]");
    if (!(overlay instanceof HTMLElement) || !(column instanceof HTMLElement)) {
      throw new Error(
        "Expected the floating input and chat column without the optional API.",
      );
    }
    await expect(getComputedStyle(overlay).position).toBe("absolute");
    await expect(overlay.getBoundingClientRect().bottom).toBe(
      column.getBoundingClientRect().bottom,
    );
    const canvas = within(canvasElement);
    await expect(
      canvas.getByRole("textbox", { name: "Chat message" }),
    ).toBeEnabled();
  },
} satisfies Story;

export const FadeScrollbarDemo = {
  ...MobileKeyboardDemo,
  play: async ({ canvasElement }) => {
    const column = canvasElement.querySelector("[data-chat-gesture-column]");
    const input = canvasElement.querySelector('textarea[name="chat-message"]');
    const card = canvasElement.querySelector("[data-chat-composer-card]");
    const viewport = canvasElement.querySelector("[data-chat-scroll-viewport]");
    if (
      !(column instanceof HTMLElement) ||
      !(card instanceof HTMLElement) ||
      !(input instanceof HTMLTextAreaElement) ||
      !(viewport instanceof HTMLElement)
    ) {
      throw new Error(
        "Expected the chat column, composer card and vertical scrollbar.",
      );
    }
    await userEvent.hover(
      column.querySelector("[data-chat-scroll-viewport]") ?? column,
    );
    await waitFor(() =>
      expect(
        column.querySelector(
          '.mantine-ScrollArea-scrollbar[data-orientation="vertical"]',
        ),
      ).not.toBeNull(),
    );
    const track = column.querySelector(
      '.mantine-ScrollArea-scrollbar[data-orientation="vertical"]',
    );
    if (!(track instanceof HTMLElement)) {
      throw new Error("Expected the mounted vertical scrollbar.");
    }
    await waitFor(() =>
      expect(getComputedStyle(track).display).not.toBe("none"),
    );
    const assertBoundaries = async (): Promise<void> => {
      await userEvent.hover(viewport);
      await waitFor(() =>
        expect(
          Math.abs(
            track.getBoundingClientRect().bottom -
              card.getBoundingClientRect().top,
          ),
        ).toBeLessThan(1),
      );
      const probe = document.createElement("div");
      probe.style.position = "absolute";
      probe.style.visibility = "hidden";
      column.append(probe);
      try {
        probe.style.height = "var(--chat-composer-top-inset)";
        await expect(
          Math.abs(
            probe.getBoundingClientRect().height -
              (column.getBoundingClientRect().bottom -
                card.getBoundingClientRect().top),
          ),
        ).toBeLessThan(1);
        probe.style.height = "var(--chat-composer-bottom-inset)";
        await expect(
          Math.abs(
            probe.getBoundingClientRect().height -
              (column.getBoundingClientRect().bottom -
                card.getBoundingClientRect().bottom),
          ),
        ).toBeLessThan(1);
      } finally {
        probe.remove();
      }
    };
    await assertBoundaries();
    await expect(getComputedStyle(viewport).maskImage).toContain(
      "linear-gradient",
    );
    await expect(getComputedStyle(card).maskImage).toBe("none");
    await expect(getComputedStyle(track).maskImage).toBe("none");
    const initialHeight = card.getBoundingClientRect().height;
    await userEvent.clear(input);
    await userEvent.type(
      input,
      "First line{Shift>}{Enter}{/Shift}Second line{Shift>}{Enter}{/Shift}Third line",
    );
    await waitFor(() =>
      expect(card.getBoundingClientRect().height).toBeGreaterThan(
        initialHeight,
      ),
    );
    await assertBoundaries();
    viewport.scrollTop = viewport.scrollHeight;
    const last = viewport.querySelector("[data-chat-timeline-content]")
      ?.lastElementChild?.lastElementChild;
    if (!(last instanceof HTMLElement)) {
      throw new Error("Expected the last conversation item.");
    }
    await waitFor(() =>
      expect(last.getBoundingClientRect().bottom).toBeLessThanOrEqual(
        card.getBoundingClientRect().top,
      ),
    );
    await userEvent.clear(input);
    await assertBoundaries();
  },
} satisfies Story;

export const DesktopComposerFade = {
  ...FadeScrollbarDemo,
  args: { ...MobileKeyboardDemo.args, terminalMobile: false },
} satisfies Story;

export const ChatPanOwnership = {
  ...MobileKeyboardDemo,
  play: async ({ canvasElement }) => {
    const canvas = within(canvasElement);
    const viewport = canvasElement.querySelector("[data-chat-scroll-viewport]");
    const frame = canvasElement.querySelector(
      "[data-scroll-contained-viewport]",
    );
    const composer = canvasElement.querySelector(
      'textarea[name="chat-message"]',
    );
    if (
      !(viewport instanceof HTMLElement) ||
      !(frame instanceof HTMLElement) ||
      !(composer instanceof HTMLTextAreaElement)
    ) {
      throw new Error(
        "Expected the workspace, timeline viewport and native input.",
      );
    }
    await expect(getComputedStyle(document.body).position).toBe("fixed");
    await expect(getComputedStyle(document.body).touchAction).toBe(
      "pinch-zoom",
    );
    await expect(getComputedStyle(document.documentElement).touchAction).toBe(
      "pinch-zoom",
    );
    await expect(getComputedStyle(frame).touchAction).toBe("pinch-zoom");
    await expect(getComputedStyle(viewport).touchAction).toBe(
      "pan-y pinch-zoom",
    );
    const chatColumn = viewport.closest("[data-chat-gesture-column]");
    if (!(chatColumn instanceof HTMLElement)) {
      throw new Error("Expected the non-scrolling conversation column.");
    }
    await expect(getComputedStyle(chatColumn).touchAction).toBe("pinch-zoom");
    const overlay = canvasElement.querySelector("[data-chat-composer-overlay]");
    const content = canvasElement.querySelector("[data-chat-timeline-content]");
    if (
      !(overlay instanceof HTMLElement) ||
      !(content instanceof HTMLElement)
    ) {
      throw new Error("Expected the transparent overlay and timeline content.");
    }
    await expect(getComputedStyle(overlay).position).toBe("absolute");
    await expect(getComputedStyle(overlay).backgroundColor).toBe(
      "rgba(0, 0, 0, 0)",
    );
    await expect(getComputedStyle(overlay).overflow).toBe("visible");
    await expect(getComputedStyle(overlay).pointerEvents).toBe("none");
    await expect(
      getComputedStyle(document.documentElement).backgroundColor,
    ).toBe(getComputedStyle(chatColumn).backgroundColor);
    await waitFor(() =>
      expect(
        Number.parseFloat(getComputedStyle(content).paddingBottom),
      ).toBeGreaterThanOrEqual(overlay.getBoundingClientRect().height),
    );
    viewport.scrollTop = viewport.scrollHeight;
    const anchors = content.querySelectorAll("[data-chat-scroll-anchor]");
    const last = anchors.item(anchors.length - 1);
    if (!(last instanceof HTMLElement)) {
      throw new Error("Expected a final conversation message.");
    }
    await waitFor(() =>
      expect(last.getBoundingClientRect().bottom).toBeLessThanOrEqual(
        overlay.getBoundingClientRect().top,
      ),
    );
    await expect(viewport.scrollHeight).toBeGreaterThan(viewport.clientHeight);
    viewport.scrollTop = 100;
    await expect(viewport.scrollTop).toBe(100);
    await userEvent.clear(composer);
    await userEvent.type(composer, "Keep this draft");
    composer.setSelectionRange(5, 9);
    await expect(composer.selectionStart).toBe(5);
    await expect(getComputedStyle(composer).touchAction).toBe("auto");
    await userEvent.click(
      canvas.getByRole("button", { name: "Toggle session panel" }),
    );
    await userEvent.click(
      canvas.getByRole("button", { name: "Close session panel" }),
    );
    await expect(composer).toHaveValue("Keep this draft");
    await expect(
      document.querySelectorAll('meta[name="viewport"]'),
    ).toHaveLength(1);
    await expect(
      document.querySelector('meta[name="viewport"]')?.getAttribute("content"),
    ).toContain("interactive-widget=resizes-content");
  },
} satisfies Story;

export const RuntimePanel = {
  args: { panel: { ...args.panel, activeView: "runtime" } },
  play: async ({ canvasElement }) => {
    const title = canvasElement.querySelector("[data-session-panel-title]");
    const sessionHeader = canvasElement.querySelector(
      "[data-agent-session-header]",
    );
    const panelHeader = canvasElement.querySelector(
      "[data-session-panel-header]",
    );
    if (title === null || sessionHeader === null || panelHeader === null) {
      throw new Error("Expected aligned desktop session headers.");
    }
    await expect(title).toHaveTextContent("Runtime");
    await expect(panelHeader.getBoundingClientRect().height).toBe(
      sessionHeader.getBoundingClientRect().height,
    );
  },
} satisfies Story;

export const TerminalPanel = {
  args: {
    terminalMobile: true,
    panel: { ...args.panel, activeView: "terminal" },
    terminal: { ...terminal, presentation: "focused" },
  },
} satisfies Story;

export const LoadingHistory = {
  args: {
    chatSession: {
      ...chatSession,
      chatViewState: { type: "LOADING_HISTORY" },
      messages: [],
    },
    subscriptionUsage: null,
  },
} satisfies Story;

export const SubagentConversation = {
  args: {
    subagentNavigation,
  },
} satisfies Story;

export const PolicyDeniedTerminal = {
  args: {
    terminal: {
      ...terminal,
      projection: {
        state: "unavailable",
        reason_code: "terminal_disabled",
        denied_scope: "agent",
        can_start_runtime: false,
        can_open_or_attach: false,
        terminal: null,
      },
    },
  },
} satisfies Story;

export const RuntimeFreeTerminal = {
  args: {
    agent: {
      ...agent,
      runtime_capability: "none",
      runtime_profile_id: null,
      runtime_profile_available: false,
      runtime_profile_availability_reason_code: "runtime_profile_unconfigured",
      runtime_profile_configuration_status: "not_applicable",
      infrastructure_terminal_enabled: null,
      workspace_terminal_enabled: null,
      effective_terminal_enabled: false,
      terminal_denied_scope: "runtime",
    },
    terminal: {
      ...terminal,
      projection: {
        state: "absent",
        reason_code: "runtime_free_agent",
        denied_scope: "runtime",
        can_start_runtime: false,
        can_open_or_attach: false,
        terminal: null,
      },
    },
  },
} satisfies Story;
