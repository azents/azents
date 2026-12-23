const COMPOSER = "textarea[data-fit-visual-viewport]";
const TAP_DISTANCE = 8;
const TAP_DURATION_MS = 350;
const ABRUPT_RESIZE = 48;
const RESIZE_DURATION_MS = 145;

export function containedComposer(
  target: EventTarget | null,
): HTMLTextAreaElement | null {
  return target instanceof HTMLTextAreaElement && target.matches(COMPOSER)
    ? target
    : null;
}

interface ComposerTap {
  field: HTMLTextAreaElement;
  id: number;
  x: number;
  y: number;
  time: number;
}

function moved(touch: Touch, start: ComposerTap): boolean {
  return (
    Math.hypot(touch.clientX - start.x, touch.clientY - start.y) > TAP_DISTANCE
  );
}

export function observeContainedComposerKeyboard(
  frame: HTMLElement,
  visual: VisualViewport,
  heightProperty: string,
): () => void {
  const navigator = window.navigator;
  if (
    !/iPhone|iPad|iPod/.test(navigator.userAgent) &&
    !(navigator.platform === "MacIntel" && navigator.maxTouchPoints > 1)
  ) {
    return () => {};
  }

  const { body, documentElement } = document;
  const motion = window.matchMedia("(prefers-reduced-motion: reduce)");
  const listeners = new AbortController();
  const { signal } = listeners;
  let tap: ComposerTap | null = null;
  let initialHeight: number | null = null;
  let previousHeight = body.getBoundingClientRect().height;
  let previousGeometry = "";
  let animation: Animation | null = null;

  frame.addEventListener(
    "touchstart",
    (event) => {
      tap = null;
      const field = containedComposer(event.target);
      const touch = event.touches.item(0);
      if (
        !field ||
        !touch ||
        event.touches.length !== 1 ||
        field === document.activeElement ||
        field.disabled ||
        field.readOnly ||
        visual.scale !== 1
      ) {
        return;
      }
      tap = {
        field,
        id: touch.identifier,
        x: touch.clientX,
        y: touch.clientY,
        time: event.timeStamp,
      };
    },
    { capture: true, passive: true, signal },
  );
  frame.addEventListener(
    "touchmove",
    (event) => {
      const touch = event.touches.item(0);
      if (
        tap &&
        (!touch ||
          event.touches.length !== 1 ||
          touch.identifier !== tap.id ||
          moved(touch, tap))
      ) {
        tap = null;
      }
    },
    { capture: true, passive: true, signal },
  );
  frame.addEventListener(
    "touchcancel",
    () => {
      tap = null;
    },
    { capture: true, passive: true, signal },
  );
  frame.addEventListener(
    "touchend",
    (event) => {
      const start = tap;
      tap = null;
      const touch = event.changedTouches.item(0);
      if (
        !start ||
        !touch ||
        !event.cancelable ||
        event.defaultPrevented ||
        event.touches.length !== 0 ||
        event.target !== start.field ||
        touch.identifier !== start.id ||
        moved(touch, start) ||
        event.timeStamp - start.time > TAP_DURATION_MS ||
        visual.scale !== 1 ||
        !start.field.isConnected ||
        start.field === document.activeElement ||
        start.field.disabled ||
        start.field.readOnly
      ) {
        return;
      }

      // Keep focus in the original touch event so it can open the native IME.
      // WebKit otherwise scrolls the document to reveal the caret.
      const heightBeforeFocus = body.getBoundingClientRect().height;
      start.field.focus({ preventScroll: true });
      if (document.activeElement === start.field) {
        // With existing text, keep the native click that positions the caret
        // after focus has already been established.
        if (!start.field.value) {
          event.preventDefault();
        }
        if (initialHeight === null) {
          initialHeight = heightBeforeFocus;
          previousHeight = initialHeight;
        }
      }
    },
    { capture: true, passive: false, signal },
  );

  motion.addEventListener(
    "change",
    () => {
      if (motion.matches) {
        animation?.cancel();
      }
    },
    { signal },
  );
  const observer = new ResizeObserver(() => {
    // Resizing the body during the animation also notifies the observer. Only
    // respond to a change in the underlying viewport geometry.
    const geometry = `${documentElement.clientHeight}:${visual.height}:${body.style.getPropertyValue(heightProperty)}`;
    if (geometry === previousGeometry) {
      return;
    }
    previousGeometry = geometry;
    const from =
      animation?.playState === "running"
        ? body.getBoundingClientRect().height
        : previousHeight;
    animation?.cancel();
    const to = body.getBoundingClientRect().height;
    previousHeight = to;
    if (initialHeight === null) {
      return;
    }
    if (
      to >= initialHeight - 1 &&
      !frame.contains(containedComposer(document.activeElement))
    ) {
      initialHeight = null;
    }
    if (
      motion.matches ||
      visual.scale !== 1 ||
      Math.abs(from - to) < ABRUPT_RESIZE
    ) {
      return;
    }
    animation = body.animate([{ height: `${from}px` }, { height: `${to}px` }], {
      duration: RESIZE_DURATION_MS,
      easing: "cubic-bezier(.18,.75,.28,1)",
    });
  });
  observer.observe(body);
  return () => {
    listeners.abort();
    observer.disconnect();
    animation?.cancel();
  };
}
