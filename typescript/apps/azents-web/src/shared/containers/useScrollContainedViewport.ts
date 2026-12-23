import { useEffect, useRef } from "react";
import type { RefObject } from "react";

const HEIGHT = "--contained-visual-viewport-height";
const TOP = "--contained-visual-viewport-top";
// Viewport coordinates may be fractional while clientHeight is rounded.
const DOCUMENT_EDGE_TOLERANCE = 2;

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
    let correctedDocumentScroll = false;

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
      const focused = document.activeElement;
      const composerFocused =
        focused?.matches("[data-fit-visual-viewport]") &&
        frame.contains(focused);
      if (!tracking) {
        if (!composerFocused) {
          return;
        }
        tracking = true;
      }

      // WebKit can scroll the document during focus even when its overflow is
      // hidden. If the visual viewport is clipped at the document's bottom,
      // restore the root scroll before applying any clipped bounds. The next
      // frame reads the corrected geometry, or fits it if the scroll failed.
      const documentScroll = window.scrollY;
      if (
        composerFocused &&
        !correctedDocumentScroll &&
        documentScroll >= 1 &&
        Math.abs(visual.pageTop - documentScroll) < DOCUMENT_EDGE_TOLERANCE &&
        Math.abs(layoutHeight - visual.pageTop - visual.height) <
          DOCUMENT_EDGE_TOLERANCE
      ) {
        correctedDocumentScroll = true;
        window.scrollTo({ top: 0, left: 0, behavior: "instant" });
        scheduleUpdate();
        return;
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

    function beginComposerInteraction(event: Event): void {
      if (
        event.target instanceof HTMLElement &&
        event.target.matches("[data-fit-visual-viewport]")
      ) {
        correctedDocumentScroll = false;
        scheduleUpdate();
      }
    }

    frame.addEventListener("focusin", beginComposerInteraction);
    frame.addEventListener("pointerdown", beginComposerInteraction);
    visual.addEventListener("resize", scheduleUpdate);
    visual.addEventListener("scroll", scheduleUpdate);
    window.addEventListener("resize", scheduleUpdate);
    window.addEventListener("scroll", scheduleUpdate);
    update();

    return () => {
      if (pendingFrame !== null) {
        window.cancelAnimationFrame(pendingFrame);
      }
      frame.removeEventListener("focusin", beginComposerInteraction);
      frame.removeEventListener("pointerdown", beginComposerInteraction);
      visual.removeEventListener("resize", scheduleUpdate);
      visual.removeEventListener("scroll", scheduleUpdate);
      window.removeEventListener("resize", scheduleUpdate);
      window.removeEventListener("scroll", scheduleUpdate);
      reset();
    };
  }, []);

  return ref;
}
