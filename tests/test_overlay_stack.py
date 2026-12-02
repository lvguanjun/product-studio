from __future__ import annotations

import json
import subprocess
from typing import Any

import pytest

from product_studio.app import STATIC_DIR

OVERLAY_STACK_PATH = STATIC_DIR / "overlay_stack.js"


def _run_overlay_node_test(body_js: str) -> Any:
    harness = f"""
const {{ createOverlayStack }} = require({json.dumps(str(OVERLAY_STACK_PATH))});

function createFakeClassList() {{
  const set = new Set();
  return {{
    add(...names) {{ for (const n of names) set.add(n); }},
    remove(...names) {{ for (const n of names) set.delete(n); }},
    toggle(name, force) {{
      const next = force === undefined ? !set.has(name) : Boolean(force);
      if (next) set.add(name);
      else set.delete(name);
      return next;
    }},
    contains(name) {{ return set.has(name); }},
    toArray() {{ return Array.from(set); }},
  }};
}}

function createFakeEnv({{ initialScrollY = 0 }} = {{}}) {{
  const scrollCalls = [];
  let activeElement = null;
  let currentScrollY = initialScrollY;

  function makeElement(id, options = {{}}) {{
    const el = {{
      id,
      hidden: Boolean(options.hidden),
      disabled: Boolean(options.disabled),
      offsetParent: options.offsetParent === undefined ? {{}} : options.offsetParent,
      isConnected: options.isConnected === undefined ? true : options.isConnected,
      children: [],
      focusCalls: 0,
      focus() {{
        el.focusCalls += 1;
        activeElement = el;
      }},
      contains(target) {{
        if (target === el) return true;
        return el.children.some((child) => child === target || child.contains(target));
      }},
      querySelectorAll() {{
        const results = [];
        const walk = (node) => {{
          for (const child of node.children) {{
            if (!child.disabled) results.push(child);
            walk(child);
          }}
        }};
        walk(el);
        return results;
      }},
      appendChild(child) {{
        el.children.push(child);
        return child;
      }},
    }};
    return el;
  }}

  const doc = {{
    get activeElement() {{ return activeElement; }},
    set activeElement(v) {{ activeElement = v; }},
    documentElement: {{ classList: createFakeClassList() }},
    body: {{ classList: createFakeClassList(), style: {{ top: "" }} }},
  }};

  const win = {{
    get scrollY() {{ return currentScrollY; }},
    set scrollY(v) {{ currentScrollY = v; }},
    scrollTo(x, y) {{
      currentScrollY = y;
      scrollCalls.push([x, y]);
    }},
    requestAnimationFrame(fn) {{
      fn();
    }},
  }};

  function makeKeyEvent(key, {{ shiftKey = false }} = {{}}) {{
    let prevented = false;
    return {{
      key,
      shiftKey,
      get defaultPrevented() {{ return prevented; }},
      preventDefault() {{ prevented = true; }},
    }};
  }}

  return {{ doc, win, makeElement, makeKeyEvent, scrollCalls }};
}}

const result = (() => {{
{body_js}
}})();
process.stdout.write(JSON.stringify(result));
"""
    completed = subprocess.run(
        ["node", "-e", harness],
        capture_output=True,
        text=True,
        check=False,
    )
    if completed.returncode != 0:
        raise AssertionError(
            f"Node overlay stack test failed (code {completed.returncode}): {completed.stderr}"
        )
    return json.loads(completed.stdout)


@pytest.mark.node
def test_nested_overlays_restore_focus_in_lifo_order_without_clobbering() -> None:
    result = _run_overlay_node_test(
        """
        const env = createFakeEnv();
        const stack = createOverlayStack({ doc: env.doc, win: env.win });

        const drawerTrigger = env.makeElement("advancedSettingsBtn");
        const drawer = env.makeElement("advancedDrawer");
        const drawerClose = env.makeElement("closeAdvancedBtn");
        const drawerAction = env.makeElement("resetDefaultsBtn");
        drawer.appendChild(drawerClose);
        drawer.appendChild(drawerAction);

        const dialog = env.makeElement("appDialog");
        const dialogConfirm = env.makeElement("appDialogConfirmBtn");
        dialog.appendChild(dialogConfirm);

        drawerTrigger.focus();
        stack.open({
          id: "advanced-drawer",
          container: drawer,
          initialFocus: () => drawerClose,
        });
        const focusAfterDrawerOpen = env.doc.activeElement.id;

        drawerAction.focus();
        stack.open({
          id: "app-dialog",
          container: dialog,
          initialFocus: () => dialogConfirm,
        });
        const focusAfterDialogOpen = env.doc.activeElement.id;

        stack.close("app-dialog");
        const focusAfterDialogClose = env.doc.activeElement.id;

        stack.close("advanced-drawer");
        const focusAfterDrawerClose = env.doc.activeElement.id;

        return {
          focusAfterDrawerOpen,
          focusAfterDialogOpen,
          focusAfterDialogClose,
          focusAfterDrawerClose,
          finalSize: stack.size(),
        };
        """
    )
    assert result == {
        "focusAfterDrawerOpen": "closeAdvancedBtn",
        "focusAfterDialogOpen": "appDialogConfirmBtn",
        "focusAfterDialogClose": "resetDefaultsBtn",
        "focusAfterDrawerClose": "advancedSettingsBtn",
        "finalSize": 0,
    }


@pytest.mark.node
def test_tab_wrapping_traps_focus_inside_top_overlay() -> None:
    result = _run_overlay_node_test(
        """
        const env = createFakeEnv();
        const stack = createOverlayStack({ doc: env.doc, win: env.win });

        const modal = env.makeElement("compareModal");
        const firstBtn = env.makeElement("closeModalBtn");
        const hiddenBtn = env.makeElement("hiddenBtn", { hidden: true });
        const disabledBtn = env.makeElement("disabledBtn", { disabled: true });
        const lastBtn = env.makeElement("modalDownloadLink");
        modal.appendChild(firstBtn);
        modal.appendChild(hiddenBtn);
        modal.appendChild(disabledBtn);
        modal.appendChild(lastBtn);

        stack.open({
          id: "compare-modal",
          container: modal,
          initialFocus: () => firstBtn,
        });

        const shiftTabAtFirst = env.makeKeyEvent("Tab", { shiftKey: true });
        const handledShift = stack.handleKeyDown(shiftTabAtFirst);
        const afterShiftTab = env.doc.activeElement.id;

        const tabAtLast = env.makeKeyEvent("Tab", { shiftKey: false });
        const handledForward = stack.handleKeyDown(tabAtLast);
        const afterForwardTab = env.doc.activeElement.id;

        const outsideEl = env.makeElement("outsideBtn");
        outsideEl.focus();
        const tabFromOutside = env.makeKeyEvent("Tab", { shiftKey: false });
        const handledOutside = stack.handleKeyDown(tabFromOutside);
        const afterOutsideTab = env.doc.activeElement.id;

        return {
          handledShift,
          shiftPrevented: shiftTabAtFirst.defaultPrevented,
          afterShiftTab,
          handledForward,
          forwardPrevented: tabAtLast.defaultPrevented,
          afterForwardTab,
          handledOutside,
          outsidePrevented: tabFromOutside.defaultPrevented,
          afterOutsideTab,
        };
        """
    )
    assert result == {
        "handledShift": True,
        "shiftPrevented": True,
        "afterShiftTab": "modalDownloadLink",
        "handledForward": True,
        "forwardPrevented": True,
        "afterForwardTab": "closeModalBtn",
        "handledOutside": True,
        "outsidePrevented": True,
        "afterOutsideTab": "closeModalBtn",
    }


@pytest.mark.node
def test_escape_dismisses_only_top_of_stack_overlay_in_sequence() -> None:
    result = _run_overlay_node_test(
        """
        const env = createFakeEnv();
        const stack = createOverlayStack({ doc: env.doc, win: env.win });
        const dismissed = [];

        const trigger = env.makeElement("openCompareBtn");
        const compare = env.makeElement("compareModal");
        const compareClose = env.makeElement("closeModalBtn");
        compare.appendChild(compareClose);

        const dialog = env.makeElement("appDialog");
        const dialogConfirm = env.makeElement("appDialogConfirmBtn");
        dialog.appendChild(dialogConfirm);

        trigger.focus();
        stack.open({
          id: "compare-modal",
          container: compare,
          initialFocus: () => compareClose,
          onDismiss: () => {
            dismissed.push("compare-modal");
            stack.close("compare-modal");
          },
        });
        stack.open({
          id: "app-dialog",
          container: dialog,
          initialFocus: () => dialogConfirm,
          onDismiss: () => {
            dismissed.push("app-dialog");
            stack.close("app-dialog");
          },
        });

        const firstEsc = stack.handleKeyDown(env.makeKeyEvent("Escape"));
        const topAfterFirst = stack.top() ? stack.top().id : null;
        const focusAfterFirst = env.doc.activeElement.id;

        const secondEsc = stack.handleKeyDown(env.makeKeyEvent("Escape"));
        const topAfterSecond = stack.top() ? stack.top().id : null;
        const focusAfterSecond = env.doc.activeElement.id;

        const thirdEsc = stack.handleKeyDown(env.makeKeyEvent("Escape"));

        return {
          dismissed,
          firstEsc,
          topAfterFirst,
          focusAfterFirst,
          secondEsc,
          topAfterSecond,
          focusAfterSecond,
          thirdEsc,
        };
        """
    )
    assert result == {
        "dismissed": ["app-dialog", "compare-modal"],
        "firstEsc": True,
        "topAfterFirst": "compare-modal",
        "focusAfterFirst": "closeModalBtn",
        "secondEsc": True,
        "topAfterSecond": None,
        "focusAfterSecond": "openCompareBtn",
        "thirdEsc": False,
    }


@pytest.mark.node
def test_scroll_lock_reference_semantics_across_nested_overlays_and_resize() -> None:
    result = _run_overlay_node_test(
        """
        const env = createFakeEnv({ initialScrollY: 240 });
        const stack = createOverlayStack({ doc: env.doc, win: env.win });

        let mobileViewport = false;
        const balanceSheet = env.makeElement("balancePopover");
        const drawer = env.makeElement("advancedDrawer");
        const dialog = env.makeElement("appDialog");

        // Desktop balance popover does not lock scroll initially
        stack.open({
          id: "balance-sheet",
          container: balanceSheet,
          lockScroll: () => mobileViewport,
          trapTab: () => mobileViewport,
        });
        const desktopPopoverLocked = env.doc.body.classList.contains("overlay-open");

        // Switching viewport to mobile and calling syncScrollLock activates scroll lock
        mobileViewport = true;
        stack.syncScrollLock();
        const mobileSheetLocked = env.doc.body.classList.contains("overlay-open");
        const htmlLocked = env.doc.documentElement.classList.contains("overlay-open");
        const topOffsetAfterLock = env.doc.body.style.top;

        // Opening drawer and nested dialog keeps lock held and preserves original scrollY
        env.win.scrollY = 0;
        stack.open({ id: "advanced-drawer", container: drawer });
        stack.open({ id: "app-dialog", container: dialog });
        const lockedWithThree = env.doc.body.classList.contains("overlay-open");

        // Closing dialog and drawer while mobile balance sheet remains open keeps scroll locked
        stack.close("app-dialog");
        stack.close("advanced-drawer");
        const lockedWithBalanceRemaining = env.doc.body.classList.contains("overlay-open");
        const scrollCallsBeforeLastClose = env.scrollCalls.length;

        // Closing the final scroll-locking overlay unlocks scroll and restores original scrollY
        stack.close("balance-sheet");
        const unlockedAtEnd =
          !env.doc.body.classList.contains("overlay-open") &&
          !env.doc.documentElement.classList.contains("overlay-open");
        const topOffsetAfterUnlock = env.doc.body.style.top;

        return {
          desktopPopoverLocked,
          mobileSheetLocked,
          htmlLocked,
          topOffsetAfterLock,
          lockedWithThree,
          lockedWithBalanceRemaining,
          scrollCallsBeforeLastClose,
          unlockedAtEnd,
          topOffsetAfterUnlock,
          scrollCalls: env.scrollCalls,
        };
        """
    )
    assert result == {
        "desktopPopoverLocked": False,
        "mobileSheetLocked": True,
        "htmlLocked": True,
        "topOffsetAfterLock": "-240px",
        "lockedWithThree": True,
        "lockedWithBalanceRemaining": True,
        "scrollCallsBeforeLastClose": 0,
        "unlockedAtEnd": True,
        "topOffsetAfterUnlock": "",
        "scrollCalls": [[0, 240]],
    }


@pytest.mark.node
def test_reopening_existing_overlay_preserves_trigger_and_non_top_close_does_not_steal_focus() -> (
    None
):
    result = _run_overlay_node_test(
        """
        const env = createFakeEnv();
        const stack = createOverlayStack({ doc: env.doc, win: env.win });

        const cardBtn = env.makeElement("historyCardBtn");
        const compare = env.makeElement("compareModal");
        const compareClose = env.makeElement("closeModalBtn");
        const compareNext = env.makeElement("modalNextBtn");
        compare.appendChild(compareClose);
        compare.appendChild(compareNext);

        const dialog = env.makeElement("appDialog");
        const dialogConfirm = env.makeElement("appDialogConfirmBtn");
        dialog.appendChild(dialogConfirm);

        cardBtn.focus();
        stack.open({
          id: "compare-modal",
          container: compare,
          initialFocus: () => compareClose,
        });

        // Stepping to next history item re-opens compare-modal while focus is inside it
        compareNext.focus();
        stack.open({
          id: "compare-modal",
          container: compare,
          initialFocus: () => compareClose,
        });
        const sizeAfterReopen = stack.size();

        // Open dialog on top, then close underlying compare-modal first
        stack.open({
          id: "app-dialog",
          container: dialog,
          initialFocus: () => dialogConfirm,
        });
        stack.close("compare-modal");
        const focusAfterUnderlyingClose = env.doc.activeElement.id;

        // Now close compare again on a fresh cycle to verify original trigger was preserved
        stack.close("app-dialog");
        cardBtn.focus();
        stack.open({
          id: "compare-modal",
          container: compare,
          initialFocus: () => compareClose,
        });
        compareNext.focus();
        stack.open({
          id: "compare-modal",
          container: compare,
          initialFocus: () => compareClose,
        });
        stack.close("compare-modal");
        const focusAfterReopenedClose = env.doc.activeElement.id;

        return {
          sizeAfterReopen,
          focusAfterUnderlyingClose,
          focusAfterReopenedClose,
        };
        """
    )
    assert result == {
        "sizeAfterReopen": 1,
        "focusAfterUnderlyingClose": "appDialogConfirmBtn",
        "focusAfterReopenedClose": "historyCardBtn",
    }


@pytest.mark.node
def test_custom_key_handler_and_initial_focus_callback_run_only_for_top_overlay() -> (
    None
):
    result = _run_overlay_node_test(
        """
        const env = createFakeEnv();
        const stack = createOverlayStack({ doc: env.doc, win: env.win });
        const events = [];

        const compare = env.makeElement("compareModal");
        const dialog = env.makeElement("appDialog");
        const inputEl = env.makeElement("appDialogInput");
        inputEl.selected = false;
        inputEl.select = () => { inputEl.selected = true; };
        dialog.appendChild(inputEl);

        stack.open({
          id: "compare-modal",
          container: compare,
          onKeyDown: (event) => {
            if (event.key === "ArrowRight") {
              events.push("compare:ArrowRight");
              return true;
            }
            return false;
          },
        });

        stack.open({
          id: "app-dialog",
          container: dialog,
          initialFocus: () => {
            inputEl.focus();
            inputEl.select();
            return inputEl;
          },
          onKeyDown: (event) => {
            if (event.key === "Enter") {
              events.push("dialog:Enter");
              return true;
            }
            return false;
          },
        });

        const arrowWhileDialogOpen = stack.handleKeyDown(env.makeKeyEvent("ArrowRight"));
        const enterWhileDialogOpen = stack.handleKeyDown(env.makeKeyEvent("Enter"));
        stack.close("app-dialog");
        const arrowAfterDialogClosed = stack.handleKeyDown(env.makeKeyEvent("ArrowRight"));

        return {
          events,
          inputSelected: inputEl.selected,
          arrowWhileDialogOpen,
          enterWhileDialogOpen,
          arrowAfterDialogClosed,
        };
        """
    )
    assert result == {
        "events": ["dialog:Enter", "compare:ArrowRight"],
        "inputSelected": True,
        "arrowWhileDialogOpen": False,
        "enterWhileDialogOpen": True,
        "arrowAfterDialogClosed": True,
    }
