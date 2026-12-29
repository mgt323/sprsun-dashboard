/**
 * Independent DB-backed Power & COP Calibration Editor (Phase 4c).
 * - Completely independent of SPRSUN_CONTROL_ENABLED and Modbus Edit Mode.
 * - Strictly read-only by default (zero active inputs).
 * - Unlocks all 16 editable `power_calibration` columns in logical groups.
 * - Local diff confirmation modal calling PUT /api/v1/calibration with expected_updated_at CAS.
 * - Handles 409 Conflict cleanly with one-click reload.
 * - Builds DOM exclusively with createElement/textContent (zero untrusted innerHTML).
 */

import { ApiError } from "/static/api.js";
import { bindModal } from "/static/modal.js";
import { formatAxisNumber, formatDateTime, t } from "/static/i18n.js";

const CALIBRATION_GROUPS = [
  {
    titleKey: "cal.groupInverter",
    fields: [
      { key: "inverter_efficiency", labelKey: "cal.invEff", type: "number", gt: 0, le: 1, step: 0.001, decimals: 3 },
      { key: "motor_pf", labelKey: "cal.motorPf", type: "number", gt: 0, le: 1, step: 0.001, decimals: 3 },
      { key: "inverter_active_overhead_w", labelKey: "cal.invOverhead", type: "number", ge: 0, step: 0.1, unit: "W", decimals: 1 },
      { key: "default_comp_model", labelKey: "cal.defaultModel", type: "select", options: ["vi", "direct"] },
    ],
  },
  {
    titleKey: "cal.groupFans",
    fields: [
      { key: "fan_idle_w", labelKey: "cal.field.fan_idle_w", type: "number", ge: 0, step: 0.1, unit: "W", decimals: 1 },
      { key: "fan_max_w", labelKey: "cal.field.fan_max_w", type: "number", ge: 0, step: 0.1, unit: "W", decimals: 1 },
      { key: "fan_ref_rpm", labelKey: "cal.fanRefRpm", type: "number", gt: 0, step: 1, unit: "rpm", decimals: 0 },
    ],
  },
  {
    titleKey: "cal.groupPumpHeaters",
    fields: [
      { key: "pump_min_w", labelKey: "cal.field.pump_min_w", type: "number", ge: 0, step: 0.1, unit: "W", decimals: 1 },
      { key: "pump_var_w", labelKey: "cal.field.pump_var_w", type: "number", ge: 0, step: 0.1, unit: "W", decimals: 1 },
      { key: "chassis_heater_w", labelKey: "cal.chassisW", type: "number", ge: 0, step: 0.1, unit: "W", decimals: 1 },
      { key: "crank_heater_w", labelKey: "cal.crankW", type: "number", ge: 0, step: 0.1, unit: "W", decimals: 1 },
      { key: "backup_heater_w", labelKey: "cal.backupW", type: "number", ge: 0, step: 1, unit: "W", decimals: 0 },
      { key: "standby_w", labelKey: "cal.standbyW", type: "number", ge: 0, step: 0.1, unit: "W", decimals: 1 },
    ],
  },
  {
    titleKey: "cal.groupCopThermal",
    fields: [
      { key: "estimated_flow_lpm", labelKey: "cal.field.estimated_flow_lpm", type: "number", gt: 0, le: 200, step: 0.1, unit: "L/min", decimals: 1 },
      { key: "glycol_heat_cap_wh_per_l_k", labelKey: "cal.field.glycol_heat_cap_wh_per_l_k", type: "number", gt: 0.5, le: 1.5, step: 0.01, unit: "Wh/(L·K)", decimals: 2 },
    ],
  },
];

const NOTES_FIELD = {
  key: "notes",
  labelKey: "cal.groupNotes",
  type: "text",
  maxLength: 1000,
};

const ALL_FIELDS = [...CALIBRATION_GROUPS.flatMap((g) => g.fields), NOTES_FIELD];

function clearEl(el) {
  if (el) el.replaceChildren();
}

function normalizeNotes(val) {
  if (val === null || val === undefined) return null;
  const trimmed = String(val).trim();
  return trimmed === "" ? null : trimmed;
}

function valuesEqual(field, a, b) {
  if (field.type === "text") {
    return normalizeNotes(a) === normalizeNotes(b);
  }
  if (field.type === "select") {
    return String(a) === String(b);
  }
  if (a === null || a === undefined || b === null || b === undefined) {
    return a === b;
  }
  return Math.abs(Number(a) - Number(b)) <= 1e-9;
}

function formatFieldValue(field, val) {
  if (val === null || val === undefined) {
    return field.type === "text" ? t("cal.emptyNotes") : "—";
  }
  if (field.type === "select") {
    return String(val).toUpperCase();
  }
  if (field.type === "text") {
    return String(val);
  }
  const formatted = formatAxisNumber(val, field.decimals ?? 2);
  return field.unit ? `${formatted} ${field.unit}` : formatted;
}

function validateField(field, rawValue, badInput = false) {
  if (field.type === "select") {
    const str = String(rawValue);
    if (!field.options.includes(str)) {
      return { valid: false, value: null, errorKey: "ctrl.errInvalidNum", errorVars: null };
    }
    return { valid: true, value: str, errorKey: null, errorVars: null };
  }
  if (field.type === "text") {
    const text = String(rawValue ?? "");
    if (text.length > field.maxLength) {
      return {
        valid: false,
        value: null,
        errorKey: "cal.errNotesLen",
        errorVars: { max: field.maxLength },
      };
    }
    return { valid: true, value: normalizeNotes(text), errorKey: null, errorVars: null };
  }

  const trimmed = String(rawValue ?? "").trim().replace(",", ".");
  if (badInput || trimmed === "") {
    return { valid: false, value: null, errorKey: "ctrl.errInvalidNum", errorVars: null };
  }
  const num = Number(trimmed);
  if (!Number.isFinite(num)) {
    return { valid: false, value: null, errorKey: "ctrl.errInvalidNum", errorVars: null };
  }
  if (field.gt !== undefined && !(num > field.gt)) {
    return {
      valid: false,
      value: null,
      errorKey: "cal.errGt",
      errorVars: { min: formatAxisNumber(field.gt, field.decimals ?? 2) },
    };
  }
  if (field.ge !== undefined && num < field.ge - 1e-9) {
    return {
      valid: false,
      value: null,
      errorKey: "cal.errGe",
      errorVars: { min: formatAxisNumber(field.ge, field.decimals ?? 2) },
    };
  }
  if (field.le !== undefined && num > field.le + 1e-9) {
    return {
      valid: false,
      value: null,
      errorKey: "cal.errLe",
      errorVars: { max: formatAxisNumber(field.le, field.decimals ?? 2) },
    };
  }
  const rounded = Number(num.toFixed(field.decimals ?? 3));
  return { valid: true, value: rounded, errorKey: null, errorVars: null };
}

export function createCalibrationController({ api, getTz, onCalibrationSaved = null }) {
  let calibrationData = null;
  let pendingCalibrationData = null;
  let editMode = false;
  let baseline = null;
  /** @type {Map<string, { rawText: string, value: any, valid: boolean, errorKey: string | null, errorVars: object | null }>} */
  const drafts = new Map();

  let modalState = null;

  const modalEl = document.getElementById("calibration-modal");
  const modal = bindModal(modalEl, {
    onAfterClose: () => {
      modalState = null;
    },
  });

  // Scroll-wheel protection on focused number inputs inside the calibration card
  const calCard = document.getElementById("settings-calibration-card");
  if (calCard) {
    calCard.addEventListener(
      "wheel",
      (e) => {
        const target = e.target;
        if (target && target.tagName === "INPUT" && target.type === "number" && document.activeElement === target) {
          e.preventDefault();
        }
      },
      { passive: false }
    );
  }

  function getDraftCounts() {
    let dirty = 0;
    let invalid = 0;
    if (!baseline) return { dirty: 0, invalid: 0 };
    for (const field of ALL_FIELDS) {
      const d = drafts.get(field.key);
      if (!d) continue;
      if (!d.valid) {
        invalid += 1;
        dirty += 1;
      } else if (!valuesEqual(field, d.value, baseline[field.key])) {
        dirty += 1;
      }
    }
    return { dirty, invalid };
  }

  function getOrderedDiffs() {
    const diffs = [];
    if (!baseline) return diffs;
    for (const field of ALL_FIELDS) {
      const d = drafts.get(field.key);
      if (!d || !d.valid) continue;
      if (!valuesEqual(field, d.value, baseline[field.key])) {
        diffs.push({
          field,
          currentValue: baseline[field.key] ?? null,
          proposedValue: d.value,
        });
      }
    }
    return diffs;
  }

  function updateActions() {
    const actionsEl = document.getElementById("cal-actions");
    if (!actionsEl) return;
    clearEl(actionsEl);

    if (!editMode) {
      const editBtn = document.createElement("button");
      editBtn.type = "button";
      editBtn.className = "btn-outline";
      editBtn.id = "btn-cal-edit";
      editBtn.textContent = t("ctrl.editMode");
      editBtn.disabled = !calibrationData;
      editBtn.addEventListener("click", () => {
        if (!calibrationData) return;
        editMode = true;
        baseline = { ...calibrationData };
        drafts.clear();
        renderCard();
        document.getElementById("btn-cal-cancel")?.focus();
      });
      actionsEl.appendChild(editBtn);
    } else {
      const { dirty, invalid } = getDraftCounts();
      const cancelBtn = document.createElement("button");
      cancelBtn.type = "button";
      cancelBtn.className = "btn-outline";
      cancelBtn.id = "btn-cal-cancel";
      cancelBtn.textContent = t("ctrl.cancel");
      cancelBtn.addEventListener("click", () => {
        editMode = false;
        drafts.clear();
        if (pendingCalibrationData) {
          calibrationData = pendingCalibrationData;
          pendingCalibrationData = null;
        }
        baseline = null;
        renderCard();
      });

      const saveBtn = document.createElement("button");
      saveBtn.type = "button";
      saveBtn.className = "btn-primary";
      saveBtn.id = "btn-cal-save";
      saveBtn.textContent = t("ctrl.saveChanges", { count: dirty });
      saveBtn.disabled = dirty === 0 || invalid > 0;
      saveBtn.addEventListener("click", (e) => openDiffModal(e.currentTarget));

      actionsEl.append(cancelBtn, saveBtn);
    }
  }

  function updateSaveButtonOnly() {
    const saveBtn = document.getElementById("btn-cal-save");
    if (!saveBtn) return;
    const { dirty, invalid } = getDraftCounts();
    saveBtn.textContent = t("ctrl.saveChanges", { count: dirty });
    saveBtn.disabled = dirty === 0 || invalid > 0;
  }

  function applyRowVisualState(tr, field, inputEl, errEl) {
    const d = drafts.get(field.key);
    const isInvalid = Boolean(d && !d.valid);
    const isDirty = Boolean(d && d.valid && baseline && !valuesEqual(field, d.value, baseline[field.key]));
    tr.classList.toggle("is-dirty", isDirty && !isInvalid);
    tr.classList.toggle("is-invalid", isInvalid);
    if (inputEl) {
      inputEl.setAttribute("aria-invalid", isInvalid ? "true" : "false");
    }
    if (errEl) {
      if (isInvalid && d?.errorKey) {
        errEl.textContent = t(d.errorKey, d.errorVars);
        errEl.hidden = false;
      } else {
        errEl.textContent = "";
        errEl.hidden = true;
      }
    }
  }

  function renderCard() {
    const metaEl = document.getElementById("cal-editor-meta");
    const bodyEl = document.getElementById("settings-cal-body");
    updateActions();
    if (!bodyEl) return;
    clearEl(bodyEl);

    if (!calibrationData) {
      if (metaEl) metaEl.textContent = t("diag.calUnavailable");
      return;
    }

    if (metaEl) {
      const updated = calibrationData.updated_at
        ? formatDateTime(Date.parse(calibrationData.updated_at), getTz())
        : "—";
      metaEl.textContent = t("cal.editorMeta", {
        name: calibrationData.name,
        updated,
      });
    }

    const activeSource = editMode && baseline ? baseline : calibrationData;
    const grid = document.createElement("div");
    grid.className = "cal-groups-grid";

    for (const group of CALIBRATION_GROUPS) {
      const wrap = document.createElement("div");
      wrap.className = "table-wrap";
      const table = document.createElement("table");
      table.className = "data-table settings-table";

      const thead = document.createElement("thead");
      const hRow = document.createElement("tr");
      const thTitle = document.createElement("th");
      thTitle.colSpan = 2;
      thTitle.textContent = t(group.titleKey);
      hRow.appendChild(thTitle);
      thead.appendChild(hRow);

      const tbody = document.createElement("tbody");
      for (const field of group.fields) {
        const tr = document.createElement("tr");
        const tdLabel = document.createElement("td");
        tdLabel.textContent = t(field.labelKey);

        const tdVal = document.createElement("td");
        tdVal.className = "setting-val";

        if (!editMode) {
          tdVal.textContent = formatFieldValue(field, activeSource[field.key]);
        } else if (field.type === "select") {
          const select = document.createElement("select");
          select.className = "ctrl-select";
          select.dataset.calKey = field.key;
          select.setAttribute("aria-label", t(field.labelKey));
          for (const opt of field.options) {
            const option = document.createElement("option");
            option.value = opt;
            option.textContent = opt.toUpperCase();
            select.appendChild(option);
          }
          const existing = drafts.get(field.key);
          select.value = existing ? String(existing.value) : String(activeSource[field.key]);
          select.addEventListener("change", () => {
            const res = validateField(field, select.value);
            if (res.valid && valuesEqual(field, res.value, baseline[field.key])) {
              drafts.delete(field.key);
            } else {
              drafts.set(field.key, {
                rawText: select.value,
                value: res.value,
                valid: res.valid,
                errorKey: res.errorKey,
                errorVars: res.errorVars,
              });
            }
            applyRowVisualState(tr, field, select, null);
            updateSaveButtonOnly();
          });
          tdVal.appendChild(select);
          applyRowVisualState(tr, field, select, null);
        } else {
          const wrapEl = document.createElement("div");
          const rowWrap = document.createElement("div");
          rowWrap.className = "num-input-wrap";
          const input = document.createElement("input");
          input.type = "number";
          input.className = "ctrl-num";
          input.dataset.calKey = field.key;
          input.step = String(field.step);
          if (field.ge !== undefined) input.min = String(field.ge);
          else if (field.gt !== undefined) input.min = String(field.gt);
          if (field.le !== undefined) input.max = String(field.le);
          input.setAttribute("aria-label", t(field.labelKey));

          const existing = drafts.get(field.key);
          input.value = existing ? existing.rawText : String(activeSource[field.key]);

          const errEl = document.createElement("div");
          errEl.className = "field-err";
          errEl.hidden = true;

          input.addEventListener("input", () => {
            const res = validateField(field, input.value, input.validity?.badInput);
            if (res.valid && valuesEqual(field, res.value, baseline[field.key])) {
              drafts.delete(field.key);
            } else {
              drafts.set(field.key, {
                rawText: input.value,
                value: res.value,
                valid: res.valid,
                errorKey: res.errorKey,
                errorVars: res.errorVars,
              });
            }
            applyRowVisualState(tr, field, input, errEl);
            updateSaveButtonOnly();
          });

          rowWrap.appendChild(input);
          if (field.unit) {
            const u = document.createElement("span");
            u.className = "ctrl-unit";
            u.textContent = field.unit;
            rowWrap.appendChild(u);
          }
          wrapEl.append(rowWrap, errEl);
          tdVal.appendChild(wrapEl);
          applyRowVisualState(tr, field, input, errEl);
        }

        tr.append(tdLabel, tdVal);
        tbody.appendChild(tr);
      }

      table.append(thead, tbody);
      wrap.appendChild(table);
      grid.appendChild(wrap);
    }

    bodyEl.appendChild(grid);

    // Notes row
    const notesWrap = document.createElement("div");
    notesWrap.className = "table-wrap cal-notes-row";
    const notesTable = document.createElement("table");
    notesTable.className = "data-table settings-table";
    const notesBody = document.createElement("tbody");
    const trNotes = document.createElement("tr");
    const tdNotesLabel = document.createElement("td");
    tdNotesLabel.style.width = "180px";
    tdNotesLabel.textContent = t(NOTES_FIELD.labelKey);
    const tdNotesVal = document.createElement("td");

    if (!editMode) {
      tdNotesVal.className = "setting-note-cell";
      tdNotesVal.textContent = formatFieldValue(NOTES_FIELD, activeSource.notes);
    } else {
      const ctrlRow = document.createElement("div");
      ctrlRow.className = "cal-notes-controls";
      const input = document.createElement("input");
      input.type = "text";
      input.className = "ctrl-text";
      input.dataset.calKey = NOTES_FIELD.key;
      input.maxLength = NOTES_FIELD.maxLength;
      input.setAttribute("aria-label", t(NOTES_FIELD.labelKey));
      const existing = drafts.get(NOTES_FIELD.key);
      input.value = existing ? existing.rawText : activeSource.notes || "";

      const clearBtn = document.createElement("button");
      clearBtn.type = "button";
      clearBtn.className = "btn-outline btn-sm";
      clearBtn.id = "btn-cal-clear-notes";
      clearBtn.textContent = t("cal.clearNotes");
      clearBtn.disabled = input.value.trim() === "";

      const errEl = document.createElement("div");
      errEl.className = "field-err";
      errEl.hidden = true;

      const syncNotes = () => {
        clearBtn.disabled = input.value.trim() === "";
        const res = validateField(NOTES_FIELD, input.value);
        if (res.valid && valuesEqual(NOTES_FIELD, res.value, baseline.notes)) {
          drafts.delete(NOTES_FIELD.key);
        } else {
          drafts.set(NOTES_FIELD.key, {
            rawText: input.value,
            value: res.value,
            valid: res.valid,
            errorKey: res.errorKey,
            errorVars: res.errorVars,
          });
        }
        applyRowVisualState(trNotes, NOTES_FIELD, input, errEl);
        updateSaveButtonOnly();
      };

      input.addEventListener("input", syncNotes);
      clearBtn.addEventListener("click", () => {
        input.value = "";
        syncNotes();
        input.focus();
      });

      ctrlRow.append(input, clearBtn);
      tdNotesVal.append(ctrlRow, errEl);
      applyRowVisualState(trNotes, NOTES_FIELD, input, errEl);
    }

    trNotes.append(tdNotesLabel, tdNotesVal);
    notesBody.appendChild(trNotes);
    notesTable.appendChild(notesBody);
    notesWrap.appendChild(notesTable);
    bodyEl.appendChild(notesWrap);
  }

  /* ---------------- Local Diff Confirmation Modal ---------------- */

  function openDiffModal(triggerEl) {
    const diffs = getOrderedDiffs();
    if (diffs.length === 0 || !baseline) return;
    modalState = {
      diffs,
      submitting: false,
      error: null,
      conflict: false,
    };
    renderDiffModal();
    modal.open(triggerEl);
  }

  async function submitCalibrationUpdate() {
    if (!modalState || modalState.submitting || !baseline) return;
    const patch = {};
    for (const d of modalState.diffs) {
      patch[d.field.key] = d.proposedValue;
    }

    modalState.submitting = true;
    modalState.error = null;
    modalState.conflict = false;
    renderDiffModal();

    try {
      const updated = await api.updateCalibration({
        patch,
        expected_updated_at: baseline.updated_at,
        confirm: true,
      });
      if (!updated) return;
      calibrationData = updated;
      pendingCalibrationData = null;
      baseline = null;
      editMode = false;
      drafts.clear();
      modal.close();
      renderCard();
      await onCalibrationSaved?.(updated);
    } catch (err) {
      if (!modalState) return;
      modalState.submitting = false;
      if (err instanceof ApiError && err.status === 409) {
        modalState.conflict = true;
        modalState.error = t("cal.conflictMsg");
      } else {
        modalState.error = err?.detail || String(err);
      }
      renderDiffModal();
    }
  }

  async function handleConflictReload() {
    if (!modalState) return;
    try {
      const fresh = await api.getCalibration();
      if (!fresh) return;
      calibrationData = fresh;
      pendingCalibrationData = null;
      baseline = { ...fresh };
      // Drop drafts that now match fresh DB values
      for (const field of ALL_FIELDS) {
        const d = drafts.get(field.key);
        if (d && d.valid && valuesEqual(field, d.value, fresh[field.key])) {
          drafts.delete(field.key);
        }
      }
      const nextDiffs = getOrderedDiffs();
      if (nextDiffs.length === 0) {
        editMode = false;
        drafts.clear();
        modal.close();
        renderCard();
        return;
      }
      modalState.diffs = nextDiffs;
      modalState.conflict = false;
      modalState.error = null;
      renderCard();
      renderDiffModal();
    } catch (err) {
      modalState.error = err?.detail || String(err);
      renderDiffModal();
    }
  }

  function renderDiffModal() {
    if (!modalEl || !modalState) return;
    const subEl = document.getElementById("cal-modal-subtitle");
    const bodyEl = document.getElementById("cal-modal-body");
    const footerEl = document.getElementById("cal-modal-footer");
    if (!bodyEl || !footerEl) return;

    clearEl(bodyEl);
    clearEl(footerEl);

    if (subEl) {
      subEl.textContent = t("cal.modalSubtitle", { count: modalState.diffs.length });
    }

    if (modalState.error) {
      const banner = document.createElement("div");
      banner.className = "modal-summary-banner is-err";
      banner.textContent = modalState.error;
      bodyEl.appendChild(banner);
    }

    const note = document.createElement("p");
    note.className = "panel-note";
    note.style.margin = "0";
    note.textContent = t("cal.modalRetroactiveNote");
    bodyEl.appendChild(note);

    const wrap = document.createElement("div");
    wrap.className = "table-wrap";
    const table = document.createElement("table");
    table.className = "data-table settings-table";
    const thead = document.createElement("thead");
    const hr = document.createElement("tr");
    for (const key of ["cal.colField", "cal.colCurrent", "cal.colProposed"]) {
      const th = document.createElement("th");
      th.textContent = t(key);
      hr.appendChild(th);
    }
    thead.appendChild(hr);
    const tbody = document.createElement("tbody");

    for (const d of modalState.diffs) {
      const tr = document.createElement("tr");
      const tdName = document.createElement("td");
      tdName.textContent = t(d.field.labelKey);
      const tdCur = document.createElement("td");
      tdCur.className = "setting-val";
      tdCur.textContent = formatFieldValue(d.field, d.currentValue);
      const tdProp = document.createElement("td");
      tdProp.className = "setting-val";
      tdProp.textContent = formatFieldValue(d.field, d.proposedValue);
      tr.append(tdName, tdCur, tdProp);
      tbody.appendChild(tr);
    }
    table.append(thead, tbody);
    wrap.appendChild(table);
    bodyEl.appendChild(wrap);

    if (modalState.conflict) {
      const reloadBtn = document.createElement("button");
      reloadBtn.type = "button";
      reloadBtn.className = "btn-outline";
      reloadBtn.id = "cal-modal-reload";
      reloadBtn.textContent = t("cal.reloadBtn");
      reloadBtn.addEventListener("click", handleConflictReload);
      footerEl.appendChild(reloadBtn);
    }

    const cancelBtn = document.createElement("button");
    cancelBtn.type = "button";
    cancelBtn.className = "btn-outline";
    cancelBtn.setAttribute("data-modal-close", "");
    cancelBtn.textContent = t("ctrl.cancel");
    cancelBtn.disabled = modalState.submitting;

    const saveBtn = document.createElement("button");
    saveBtn.type = "button";
    saveBtn.className = "btn-primary";
    saveBtn.id = "cal-modal-confirm";
    saveBtn.textContent = modalState.submitting ? t("cal.saving") : t("cal.confirmSave");
    saveBtn.disabled = modalState.submitting || modalState.conflict;
    saveBtn.addEventListener("click", submitCalibrationUpdate);

    footerEl.append(cancelBtn, saveBtn);
  }

  return {
    setData(cal) {
      if (!cal) return;
      if (editMode) {
        pendingCalibrationData = cal;
        return;
      }
      calibrationData = cal;
      renderCard();
    },
    rerenderFromCache() {
      renderCard();
      if (modal.isOpen() && modalState) {
        renderDiffModal();
      }
    },
    isEditMode() {
      return editMode;
    },
  };
}
