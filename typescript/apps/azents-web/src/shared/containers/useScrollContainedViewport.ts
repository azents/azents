import { useEffect, useRef } from "react";
import {
  containedComposer,
  observeContainedComposerKeyboard,
} from "./containedComposerKeyboard";
import type { RefObject } from "react";

const HEIGHT = "--contained-visual-viewport-height";
const TOP = "--contained-visual-viewport-top";

export function useScrollContainedViewport(): RefObject<HTMLDivElement | null> {
  const ref = useRef<HTMLDivElement>(null);

  useEffect(() => {
    const frame = ref.current;
    const visual = window.visualViewport;
    if (!frame || !visual) {
      return;
    }

    const { body, documentElement } = document;
    let pendingFrame: number | null = null;
    let tracking = false;
    const stopObservingKeyboard = observeContainedComposerKeyboard(
      frame,
      visual,
      HEIGHT,
    );

    function reset(): void {
      body.style.removeProperty(HEIGHT);
      body.style.removeProperty(TOP);
    }

    const update = (): void => {
      pendingFrame = null;
      if (visual.scale !== 1) {
        reset();
        return;
      }
      const layoutHeight = documentElement.clientHeight;
      if (visual.height <= 0 || layoutHeight - visual.height < 1) {
        tracking = false;
        reset();
        return;
      }
      if (!tracking) {
        if (!frame.contains(containedComposer(document.activeElement))) {
          return;
        }
        tracking = true;
      }

      // Safari can pan the visual viewport without resizing the layout viewport.
      // Fit the fixed workspace to both visible edges, not just its height.
      // Keep fitting through blur so moving focus does not move a tapped button.
      body.style.setProperty(HEIGHT, `${visual.height}px`);
      body.style.setProperty(TOP, `${visual.offsetTop}px`);
    };

    function scheduleUpdate(): void {
      pendingFrame ??= window.requestAnimationFrame(update);
    }

    frame.addEventListener("focusin", scheduleUpdate);
    visual.addEventListener("resize", scheduleUpdate);
    visual.addEventListener("scroll", scheduleUpdate);
    window.addEventListener("resize", scheduleUpdate);
    update();

    return () => {
      if (pendingFrame !== null) {
        window.cancelAnimationFrame(pendingFrame);
      }
      stopObservingKeyboard();
      frame.removeEventListener("focusin", scheduleUpdate);
      visual.removeEventListener("resize", scheduleUpdate);
      visual.removeEventListener("scroll", scheduleUpdate);
      window.removeEventListener("resize", scheduleUpdate);
      reset();
    };
  }, []);

  return ref;
}
