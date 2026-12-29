/**
 * Zero-dependency accessible <dialog> helper for Phase 4c confirmation modals.
 * Uses native showModal() for Escape handling, focus containment, and backdrop.
 */

export function bindModal(dialogEl, { onBeforeClose = null, onAfterClose = null } = {}) {
  if (!dialogEl) {
    return {
      open() {},
      close() {},
      isOpen() {
        return false;
      },
    };
  }

  let lastTrigger = null;
  let closing = false;

  function finishClose() {
    if (closing) return;
    closing = true;
    try {
      if (dialogEl.open) {
        dialogEl.close();
      }
      onAfterClose?.();
    } finally {
      closing = false;
      const target = lastTrigger;
      lastTrigger = null;
      if (target && target.isConnected && typeof target.focus === "function") {
        try {
          target.focus();
        } catch {
          // Ignore focus restoration errors if element became unfocusable.
        }
      }
    }
  }

  function requestClose() {
    if (!dialogEl.open || closing) return;
    if (typeof onBeforeClose === "function") {
      onBeforeClose();
    }
    finishClose();
  }

  dialogEl.addEventListener("cancel", (e) => {
    e.preventDefault();
    requestClose();
  });

  dialogEl.addEventListener("click", (e) => {
    if (e.target === dialogEl) {
      requestClose();
      return;
    }
    const closeBtn = e.target.closest?.("[data-modal-close]");
    if (closeBtn && dialogEl.contains(closeBtn)) {
      e.preventDefault();
      requestClose();
    }
  });

  return {
    open(triggerEl = null) {
      lastTrigger = triggerEl || document.activeElement;
      if (!dialogEl.open) {
        dialogEl.showModal();
      }
    },
    close() {
      requestClose();
    },
    isOpen() {
      return Boolean(dialogEl.open);
    },
  };
}
