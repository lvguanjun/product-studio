(function (root, factory) {
  const exportsObj = factory();
  if (typeof module === "object" && module.exports) {
    module.exports = exportsObj;
  }
  if (root) {
    root.ProductStudioOverlayStack = exportsObj;
  }
})(typeof globalThis !== "undefined" ? globalThis : this, function () {
  const FOCUSABLE_SELECTOR =
    'a[href], button:not([disabled]), input:not([disabled]):not([type="hidden"]), select:not([disabled]), textarea:not([disabled]), [tabindex]:not([tabindex="-1"])';

  function getFocusableElements(container) {
    if (!container || typeof container.querySelectorAll !== "function") {
      return [];
    }
    return Array.from(container.querySelectorAll(FOCUSABLE_SELECTOR)).filter(
      (element) => !element.hidden && element.offsetParent !== null
    );
  }

  function resolveFocusTarget(target) {
    if (typeof target === "function") return target();
    return target || null;
  }

  function canFocus(element) {
    if (!element || typeof element.focus !== "function") return false;
    if (element.isConnected === false) return false;
    return true;
  }

  function resolveBooleanOption(option, defaultValue) {
    if (typeof option === "function") return Boolean(option());
    if (option === undefined) return defaultValue;
    return Boolean(option);
  }

  function createOverlayStack(options = {}) {
    const doc = options.doc || (typeof document !== "undefined" ? document : null);
    const win = options.win || (typeof window !== "undefined" ? window : null);
    const lockClassName = options.lockClassName || "overlay-open";
    const entries = [];
    let lockedScrollY = null;

    function scheduleFocus(fn) {
      if (win && typeof win.requestAnimationFrame === "function") {
        win.requestAnimationFrame(fn);
      } else {
        fn();
      }
    }

    function syncScrollLock() {
      if (!doc || !doc.body || !doc.documentElement) return false;
      const shouldLock = entries.some((entry) =>
        resolveBooleanOption(entry.lockScroll, true)
      );
      const isLocked = doc.body.classList.contains(lockClassName);
      if (shouldLock && !isLocked) {
        lockedScrollY = win ? win.scrollY || win.pageYOffset || 0 : 0;
        doc.body.style.top = `-${lockedScrollY}px`;
        doc.documentElement.classList.toggle(lockClassName, true);
        doc.body.classList.toggle(lockClassName, true);
      } else if (!shouldLock && isLocked) {
        doc.documentElement.classList.toggle(lockClassName, false);
        doc.body.classList.toggle(lockClassName, false);
        const restoreY = lockedScrollY;
        lockedScrollY = null;
        doc.body.style.top = "";
        if (typeof restoreY === "number" && win && typeof win.scrollTo === "function") {
          win.scrollTo(0, restoreY);
        }
      }
      return shouldLock;
    }

    function open(overlay) {
      const id = overlay.id;
      const existingIndex = entries.findIndex((entry) => entry.id === id);
      const returnFocusEl =
        overlay.returnFocus !== undefined
          ? overlay.returnFocus
          : existingIndex >= 0
            ? entries[existingIndex].returnFocusEl
            : doc
              ? doc.activeElement
              : null;

      if (existingIndex >= 0) {
        entries.splice(existingIndex, 1);
      }

      const entry = {
        id,
        container: overlay.container || null,
        initialFocus: overlay.initialFocus || null,
        onDismiss: typeof overlay.onDismiss === "function" ? overlay.onDismiss : null,
        onKeyDown: typeof overlay.onKeyDown === "function" ? overlay.onKeyDown : null,
        lockScroll: overlay.lockScroll === undefined ? true : overlay.lockScroll,
        trapTab: overlay.trapTab === undefined ? true : overlay.trapTab,
        restoreFocus: overlay.restoreFocus === undefined ? true : overlay.restoreFocus,
        returnFocusEl,
      };
      entries.push(entry);
      syncScrollLock();

      if (entry.initialFocus) {
        scheduleFocus(() => {
          if (!entries.length || entries[entries.length - 1] !== entry) return;
          const target = resolveFocusTarget(entry.initialFocus);
          if (canFocus(target)) {
            target.focus();
          }
        });
      }
      return entry;
    }

    function close(id, closeOptions = {}) {
      const index = entries.findIndex((entry) => entry.id === id);
      if (index < 0) return false;
      const wasTop = index === entries.length - 1;
      const [removed] = entries.splice(index, 1);
      syncScrollLock();
      const shouldRestore =
        closeOptions.restoreFocus !== undefined
          ? Boolean(closeOptions.restoreFocus)
          : resolveBooleanOption(removed.restoreFocus, true);
      if (wasTop && shouldRestore) {
        const target = resolveFocusTarget(removed.returnFocusEl);
        if (canFocus(target)) target.focus();
      }
      return true;
    }

    function size() {
      return entries.length;
    }

    function top() {
      return entries.length ? entries[entries.length - 1] : null;
    }

    function has(id) {
      return entries.some((entry) => entry.id === id);
    }

    function trapTabKey(event, container) {
      const focusables = getFocusableElements(container);
      if (!focusables.length) return false;
      const first = focusables[0];
      const last = focusables[focusables.length - 1];
      const active = doc ? doc.activeElement : null;
      const isInside = Boolean(
        active && container && typeof container.contains === "function" && container.contains(active)
      );
      if (!isInside) {
        event.preventDefault();
        (event.shiftKey ? last : first).focus();
        return true;
      }
      if (event.shiftKey && active === first) {
        event.preventDefault();
        last.focus();
        return true;
      }
      if (!event.shiftKey && active === last) {
        event.preventDefault();
        first.focus();
        return true;
      }
      return false;
    }

    function handleKeyDown(event) {
      const current = top();
      if (!current) return false;
      if (event.key === "Escape") {
        if (current.onDismiss) {
          current.onDismiss(event);
        } else {
          close(current.id);
        }
        return true;
      }
      if (current.onKeyDown && current.onKeyDown(event) === true) {
        return true;
      }
      if (
        event.key === "Tab" &&
        resolveBooleanOption(current.trapTab, true) &&
        current.container
      ) {
        return trapTabKey(event, current.container);
      }
      return false;
    }

    return {
      open,
      close,
      size,
      top,
      has,
      syncScrollLock,
      handleKeyDown,
      getFocusableElements,
    };
  }

  return {
    createOverlayStack,
    getFocusableElements,
  };
});
