"use client";

import {
  Alert,
  Button,
  Group,
  Loader,
  Paper,
  Stack,
  Text,
} from "@mantine/core";
import { useTranslations } from "next-intl";
import type { AgentBrowserChoiceProps } from "../browserChoiceTypes";

export function AgentBrowserChoice({
  state,
  onRetry,
  onRefresh,
}: AgentBrowserChoiceProps): React.ReactElement | null {
  const t = useTranslations("workspace.agents.runtimeSettings.browserChoice");
  switch (state.type) {
    case "LOADING":
      return (
        <Paper withBorder radius="lg" p="lg">
          <Loader size="sm" />
        </Paper>
      );
    case "ERROR":
      return (
        <Alert color="red" title={t("loadError")}>
          <Stack gap="sm">
            <Text size="sm">{state.message}</Text>
            <Button variant="default" onClick={onRefresh}>
              {t("refresh")}
            </Button>
          </Stack>
        </Alert>
      );
    case "READY": {
      const { configuration, browserEnabled, readOnly, saving } = state;
      if (
        !browserEnabled ||
        (configuration.state === "ready" && !saving && !state.error)
      ) {
        return null;
      }
      return (
        <Paper withBorder radius="lg" p="lg">
          <Stack gap="sm">
            {saving ? (
              <Text size="sm" role="status">
                {t("saving")}
              </Text>
            ) : null}
            {!saving && configuration.state === "applying" ? (
              <Text size="sm" role="status">
                {t("applying")}
              </Text>
            ) : null}
            {configuration.state === "offline" ? (
              <Text c="dimmed" size="sm">
                {t("offline")}
              </Text>
            ) : null}
            {configuration.state === "failed" ? (
              <Alert color="red" title={t("failedTitle")}>
                <Stack gap="sm">
                  <Text size="sm">
                    {t(
                      configuration.reason_code ===
                        "browser_configuration_unsupported"
                        ? "unsupported"
                        : "failedDescription",
                    )}
                  </Text>
                  <Group>
                    <Button
                      variant="light"
                      disabled={readOnly || saving}
                      onClick={onRetry}
                    >
                      {t("retry")}
                    </Button>
                    <Button variant="subtle" onClick={onRefresh}>
                      {t("refresh")}
                    </Button>
                  </Group>
                </Stack>
              </Alert>
            ) : null}
            {state.error ? <Alert color="red">{state.error}</Alert> : null}
          </Stack>
        </Paper>
      );
    }
  }
}
