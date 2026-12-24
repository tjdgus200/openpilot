"use strict";
const EN = {
  title: "Driving models", internal: "Internal model", external: "External model",
  internal_help: "Used without an external GPU or when it disconnects. Restart comma to apply. Scarab and K-model Nav compile on first use.",
  internal_saved: "Saved. Restart comma to apply.", failed: "Internal model failed to start. Using CD210.",
  help: "One choice for eGPU and Jetson. Choosing saves the next-boot selection. Reboot comma and Jetson while parked with ignition off and internet available. First use downloads files; Jetson also prepares its engine.",
  change: "Change model", close: "Close", pending_apply: "Apply after restart",
  current: "This boot", next: "Next boot", saved: "Saved. Reboot comma and Jetson to apply.",
  noo: "NOO supported", no_noo: "NOO not supported", shared: "N16 Nav, K-model Nav and Springbock NOO v8 support navigation inputs. The v8 model requires Jetson. An eGPU uses standard Springbock.",
  px_changes: "Training changes",
  px_summary: "The model was trained with additional recent drives and driver takeovers. The map encoder now distinguishes different road images. Carrot runs Parallax without a map. NOO v8 keeps its separate route input. Steering and speed predictions may change.",
  px_watch: "Watch for · The model may change lanes or turn unexpectedly and may take an exit from the wrong lane. It may drift on highways and does not reliably stop for pedestrians.",
  v8_warning: "⚠ Caution", v8_confirm: "Experimental Jetson model. Steering and acceleration may change. Road performance is unverified. Select only while parked.",
  live_help: "USB Jetson models marked Live switch apply without restarting. With driving assist disengaged, comma uses its internal model while Jetson prepares and checks the selected model. Models already on the SSD are reused. Other choices apply after restart.",
  live_choice: "Live switch", selected: "Selected", running: "In use",
  live_requested: "Switch requested",
  live_waiting_control: "Waiting for driving assist to be confirmed disengaged",
  live_internal: "Switched to the comma internal model",
  live_loading: "Jetson is preparing the model",
  live_ready: "Jetson checks passed · waiting to switch",
  live_active: "Jetson switch complete",
  live_failed: "Switch failed",
  live_unsupported: "Live switching unavailable",
  live_retry: "Retry switch",
  live_reason_not_cached: "Model missing from the SSD. Reboot comma and Jetson while parked to install it.",
  live_reason_load_failed: "Jetson could not load the model",
  live_reason_validation: "Jetson inference checks failed",
  live_reason_disconnected: "Jetson connection lost",
  live_reason_internal_failed: "Could not switch to the comma internal model",
  selection_saved: "Model selection saved",
};
const V8_ID = "springbock-noo-v8";
const LIVE_STATES = new Set(["requested", "waiting_control", "internal", "loading", "ready", "active", "failed", "unsupported"]);
function t(key) { return typeof getUIText === "function" ? getUIText(`model_library_${key}`, EN[key]) : EN[key]; }
function text(tag, value) { const e = document.createElement(tag); e.textContent = value; return e; }
function liveSwitch(library) {
  const live = library?.live_switch;
  return live?.target === library?.selected && LIVE_STATES.has(live?.state) ? live : null;
}
function liveRunningModel(live, library) {
  if (!live?.active) return "";
  if (live.backend === "internal") {
    return `${t("running")} · ${t("internal")} ${library.internal_models?.[live.active] || live.active}`;
  }
  if (live.backend === "jetson") {
    const model = library.models.find(candidate => candidate.id === live.active);
    return `${t("running")} · Jetson ${model?.name || live.active}`;
  }
  return "";
}
async function action(kind, model) {
  try {
    const response = await postJson("/api/egpu/model/library", { action: kind, model });
    renderLibrary(response.library, true);
    if (typeof showAppToast === "function") {
      const state = liveSwitch(response.library)?.state;
      const key = kind === "select_internal" ? "internal_saved"
        : response.library?.reboot_required ? "saved"
        : state ? `live_${state}` : "selection_saved";
      showAppToast(t(key));
    }
    globalThis.CarrotEgpuModel?.refresh();
    return true;
  } catch (error) {
    if (typeof showAppToast === "function") showAppToast(error?.message || String(error), { tone: "error" });
    return false;
  }
}
export function renderLibrary(library, force = false) {
  if (!library?.models) return;
  const root = document.getElementById("externalModelLibrary");
  if (!root) return;
  root.hidden = false;
  const dialog = document.getElementById("modelLibraryDialog");
  const editor = document.getElementById("modelLibraryEditor");
  // Keep the submitted choice stable until its response arrives.
  if (!force && (editor.dataset.saving || editor.querySelector("select")?.disabled)) return;
  const effective = library.models.find(m => m.id === library.effective);
  const selected = library.models.find(m => m.id === library.selected);
  const effectiveName = effective?.name || library.effective_name || library.effective;
  const live = liveSwitch(library);
  const liveModels = Array.isArray(library.live_switch_models) ? library.live_switch_models : [];
  const liveEditor = liveModels.length > 0 || !!live;
  if (!root.querySelector("button")) {
    const summary = text("div", "");
    summary.className = "model-library__summary";
    summary.append(text("strong", ""), text("p", ""));
    const button = text("button", "");
    button.id = "btnChangeModel";
    button.type = "button";
    button.className = "btn";
    button.setAttribute("aria-haspopup", "dialog");
    button.setAttribute("aria-controls", "modelLibraryDialog");
    button.addEventListener("click", () => dialog.showModal());
    root.append(summary, button);
    document.getElementById("btnCloseModelLibrary").addEventListener("click", () => dialog.close());
  }
  const selectedName = (library.selected === V8_ID ? t("v8_warning") + " · " : "") + (selected?.name || library.selected);
  root.querySelector("strong").textContent = liveEditor ? `${t("selected")} · ${selectedName}` : selectedName;
  const card = document.getElementById("egpuModelCard");
  const state = card && !card.hidden ? document.getElementById("egpuModelState").textContent : "";
  const internal = library.internal_models;
  const current = library.internal || "CD210";
  const next = internal?.[library.internal_selected];
  const local = `${t("internal")} ${current}${next && next !== current ? " → " + next : ""}`;
  const amount = card && !card.hidden ? document.getElementById("egpuModelAmount").textContent : "";
  const reasonKey = `live_reason_${live?.reason}`;
  const liveText = live ? t(`live_${live.state}`) : "";
  const liveReason = live?.state === "failed" && Object.hasOwn(EN, reasonKey) ? t(reasonKey) : "";
  const liveCurrent = liveRunningModel(live, library);
  root.querySelector("p").textContent = [liveText, liveReason, liveCurrent || (!live && (internal || !state) ? local : ""), library.internal_failed && t("failed"),
    library.reboot_required && `${t("pending_apply")} · ${t("current")} ${effectiveName}`, state, amount].filter(Boolean).join(" · ");
  root.dataset.state = live?.state === "failed" ? "error" : card?.dataset.state || "";
  root.querySelector("button").textContent = t("change");
  document.getElementById("modelLibraryTitle").textContent = t("title");
  document.getElementById("btnCloseModelLibrary").textContent = t("close");
  const signature = JSON.stringify([library.models, library.selected, library.effective,
    library.effective_name, library.effective_noo, library.reboot_required, internal, library.internal_noo, current, next, library.internal_failed,
    liveModels, liveEditor, !!live, t("title")]);
  const liveStatus = [liveText, liveReason, liveCurrent].filter(Boolean).join(" · ");
  const canRetry = live?.state === "failed" && live.reason !== "not_cached" && liveModels.includes(live.target);
  if (!force && editor.dataset.signature === signature) {
    const status = editor.querySelector(".model-library__live-status");
    if (status && status.textContent !== liveStatus) {
      status.textContent = liveStatus;
      status.hidden = !liveStatus;
    }
    editor.querySelector(".model-library__live-retry").hidden = !canRetry;
    return;
  }
  editor.dataset.signature = signature;
  editor.replaceChildren(text("strong", t("external")), text("p", t(liveModels.length > 0 ? "live_help" : "help")));
  if (!live || library.reboot_required) {
    editor.append(text("p", `${t("current")} ${effectiveName} · ${t((effective?.noo ?? library.effective_noo) ? "noo" : "no_noo")}`));
  }
  const status = text("p", liveStatus);
  status.className = "model-library__live-status";
  status.setAttribute("role", "status");
  status.hidden = !liveStatus;
  editor.append(status);
  const label = text("label", t(liveEditor ? "selected" : "next"));
  const select = document.createElement("select");
  select.setAttribute("aria-label", label.textContent);
  for (const model of library.models) {
    const liveLabel = liveModels.includes(model.id) ? ` · ${t("live_choice")}` : "";
    const option = text("option", `${model.id === V8_ID ? t("v8_warning") + " · " : ""}${model.name} · ${t(model.noo ? "noo" : "no_noo")}${liveLabel}`);
    option.value = model.id;
    select.append(option);
  }
  select.value = library.selected;
  label.append(select);
  const controls = [select];
  async function save(kind, model) {
    editor.dataset.saving = "1";
    for (const item of controls) item.disabled = true;
    try {
      if (!await action(kind, model)) renderLibrary(library, true);
    } finally {
      delete editor.dataset.saving;
      for (const item of controls) item.disabled = false;
    }
  }
  select.addEventListener("change", () => {
    if (select.value === V8_ID && library.selected !== V8_ID &&
        !window.confirm(t("v8_warning") + "\n\n" + t("v8_confirm"))) {
      select.value = library.selected;
      return;
    }
    return save("select", select.value);
  });
  const retry = text("button", t("live_retry"));
  retry.type = "button";
  retry.className = "btn model-library__live-retry";
  retry.hidden = !canRetry;
  retry.addEventListener("click", () => save("select", library.selected));
  controls.push(retry);
  editor.append(label, retry, text("p", t("shared")));
  if ([library.selected, library.effective].some(id => id === V8_ID || id === "springbock")) {
    const card = document.createElement("details");
    card.append(text("summary", "Jetson Parallax V4.2.14 · 9d7d0728e778 · " + t("px_changes")),
      text("p", t("px_summary")));
    editor.append(card, text("p", t("px_watch")));
  }
  if (library.selected === V8_ID || library.effective === V8_ID) {
    const warning = text("p", t("v8_warning") + " · " + t("v8_confirm"));
    warning.setAttribute("role", "note");
    editor.append(warning);
  }
  if (library.reboot_required) editor.append(text("p", t("saved")));
  if (!internal) return;
  const internalLabel = text("label", t("internal"));
  const choice = document.createElement("select");
  choice.setAttribute("aria-label", t("internal"));
  for (const [id, name] of Object.entries(internal)) {
    const option = text("option", library.internal_noo?.includes(id) ? `${name} · ${t("noo")}` : name);
    option.value = id;
    choice.append(option);
  }
  choice.value = library.internal_selected;
  controls.push(choice);
  choice.addEventListener("change", () => save("select_internal", choice.value));
  internalLabel.append(choice);
  editor.append(internalLabel, text("p", `${t("current")} ${current} · ${t("internal_help")}`));
  if (library.internal_failed) editor.append(text("p", t("failed")));
  else if (next !== current) editor.append(text("p", t("internal_saved")));
}
