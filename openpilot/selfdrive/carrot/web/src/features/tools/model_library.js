"use strict";
const EN = {
  title: "Driving models", internal: "Internal model", external: "External model",
  internal_help: "Used without an external GPU or when it disconnects. Restart comma to apply. Scarab and K-model Nav compile on first use.",
  internal_saved: "Saved. Restart comma to apply.",
  failed: "Internal model failed to start.", internal_fallback: "Boot fallback",
  saved_internal: "Saved internal model", saved_external: "Saved external model",
  internal_boot: "Internal boot choice", external_boot: "External boot choice",
  running_unknown: "Running model unconfirmed",
  internal_reason_runtime: "The internal model runtime could not start.",
  internal_reason_model_file: "The internal model file could not be loaded.",
  internal_reason_compile: "Model compilation failed.",
  internal_reason_timeout: "Model preparation timed out.",
  internal_reason_worker: "The model preparation process failed.",
  internal_reason_artifact: "The prepared model file could not be used.",
  internal_reason_storage: "The model could not be stored.",
  help: "One choice for eGPU and Jetson. Choosing saves the next-boot selection. Reboot comma and Jetson while parked with ignition off and internet available. First use downloads files; Jetson also prepares its engine.",
  change: "Change model", close: "Close", pending_apply: "Apply after restart",
  current: "This boot", next: "Next boot", saved: "Saved. Reboot comma and Jetson to apply.",
  noo: "NOO supported", no_noo: "NOO not supported", shared: "N16 Nav, K-model Nav and Springbock NOO v8 support navigation inputs. The v8 model requires Jetson. An eGPU uses standard Springbock.",
  px_changes: "Training changes",
  px_summary: "The model was trained with additional recent drives and driver takeovers. Extra wide and cabin window inputs are for the optional shadow comparison only. Carrot runs Parallax without a map. NOO v8 keeps its separate route input. Steering and speed predictions may change.",
  px_watch: "Watch for · The model may change lanes or turn unexpectedly and may take an exit from the wrong lane. It may drift on highways and does not reliably stop for pedestrians.",
  v8_warning: "⚠ Caution", v8_confirm: "Experimental Jetson model. Steering and acceleration may change. Road performance is unverified. Select only while parked.",
  live_help: "USB Jetson models marked Live switch apply without restarting. For queued changes, when stopped in Park with driving assist off, comma uses its internal model while Jetson prepares and checks the selected model. Models already on the SSD are reused. Other choices apply after restart.",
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
  status_pending: "Selection saved. Checking status again.",
  selection_saved: "Model selection saved",
  switch_pending: "Latest choice saved. Automatically retries when Jetson is ready, stopped in Park with driving assist off.",
  waiting_park: "Waiting for a full stop in Park with driving assist off",
  ssd_count: "Jetson SSD · {ready}/{total} ONNX model files stored",
  ssd_checking: "Checking files",
  ssd_downloading: "Downloading a model file",
  ssd_sending: "Sending a model file over USB",
  ssd_space: "Insufficient SSD space",
  ssd_busy: "Waiting for Jetson to finish another task",
  ssd_error: "File preparation failed",
  ssd_ready: "File check complete",
  ssd_waiting: "Waiting to prepare files",
  ssd_engine: "Jetson runs one model at a time. Preparing the engine on first load may take time.",
  live_waiting_ssd: "Waiting for offroad download to the Jetson SSD, then automatic retry in Park with driving assist off.",
};
const V8_ID = "springbock-noo-v8";
const LIVE_STATES = new Set(["requested", "waiting_control", "internal", "loading", "ready", "active", "failed", "waiting_ssd", "unsupported"]);
const SSD_STATES = new Set(["checking", "downloading", "sending", "space", "busy", "error", "ready", "waiting"]);
function t(key) { return typeof getUIText === "function" ? getUIText(`model_library_${key}`, EN[key]) : EN[key]; }
function text(tag, value) { const e = document.createElement(tag); e.textContent = value; return e; }
function liveSwitch(library) {
  const live = library?.live_switch;
  return live?.target === library?.selected && LIVE_STATES.has(live?.state) ? live : null;
}
function jetsonSsdProgress(ssd) {
  if (!SSD_STATES.has(ssd?.state) || !Number.isSafeInteger(ssd.ready) || !Number.isSafeInteger(ssd.total)
      || ssd.ready < 0 || ssd.total <= 0 || ssd.ready > ssd.total) return "";
  const count = t("ssd_count").replace("{ready}", ssd.ready).replace("{total}", ssd.total);
  return `${count} · ${t(`ssd_${ssd.state}`)}`;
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
    if (!response.status_pending) renderLibrary(response.library, true);
    if (typeof showAppToast === "function") {
      const state = liveSwitch(response.library)?.state;
      const key = response.status_pending ? "status_pending"
        : kind === "select_internal" ? "internal_saved"
        : response.library?.switch_pending === true ? "switch_pending"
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
  const switchPending = library.switch_pending === true;
  const rebootRequired = !switchPending && library.reboot_required;
  const liveEditor = liveModels.length > 0 || !!live || switchPending;
  if (!root.querySelector("button")) {
    const summary = text("div", "");
    summary.className = "model-library__summary";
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
  const card = document.getElementById("egpuModelCard");
  const state = card && !card.hidden ? document.getElementById("egpuModelState").textContent : "";
  const internal = library.internal_models;
  const current = library.internal;
  const next = internal?.[library.internal_selected];
  const failedModel = ["scarab", "k-model"].includes(library.internal_failed_model)
    ? internal?.[library.internal_failed_model] : "";
  const internalReasonKey = `internal_reason_${library.internal_failure_reason}`;
  const internalReason = library.internal_failed && Object.hasOwn(EN, internalReasonKey) ? t(internalReasonKey) : "";
  const internalBoot = library.internal_failed
    ? [t("failed"), failedModel, current && `${t("internal_fallback")} · ${current}`].filter(Boolean).join(" ")
    : current && `${t("internal_boot")} · ${current}`;
  const amount = card && !card.hidden ? document.getElementById("egpuModelAmount").textContent : "";
  const reasonKey = `live_reason_${live?.reason}`;
  const pendingText = switchPending ? t("switch_pending") : "";
  const deferred = live?.deferred && ["requested", "waiting_control", "ready"].includes(live.state);
  const liveText = deferred ? (switchPending ? "" : t("waiting_park"))
    : live?.state === "failed" && Object.hasOwn(EN, reasonKey) ? t(reasonKey)
    : live ? t(`live_${live.state}`) : "";
  const liveCurrent = liveRunningModel(library.running_model || live, library);
  const runningStatus = liveCurrent || ((switchPending || library.internal_failed) ? t("running_unknown") : "");
  const bootStatus = rebootRequired && [
    effectiveName && `${t("external_boot")} · ${effectiveName}`, t("pending_apply"),
  ].filter(Boolean).join(" · ");
  const deviceStatus = [state, amount].filter(Boolean).join(" · ");
  const ssdProgress = jetsonSsdProgress(library.jetson_ssd);
  const summaryLines = [
    runningStatus, internalBoot, next && (next !== current || library.internal_failed) && `${t("saved_internal")} · ${next}`,
    liveText, pendingText, bootStatus, deviceStatus, ssdProgress,
  ].filter(Boolean);
  root.querySelector(".model-library__summary").replaceChildren(
    text("strong", `${t("saved_external")} · ${selectedName}`),
    ...Array.from(new Set(summaryLines), line => text("p", line)),
  );
  root.querySelector("button").textContent = t("change");
  document.getElementById("modelLibraryTitle").textContent = t("title");
  document.getElementById("btnCloseModelLibrary").textContent = t("close");
  const signature = JSON.stringify([library.models, library.selected, library.effective,
    library.effective_name, library.effective_noo, rebootRequired, switchPending, internal, library.internal_noo, current, next, internalBoot, internalReason,
    liveModels, liveEditor, !!live, t("title")]);
  const liveStatus = [pendingText, liveText, runningStatus, deviceStatus, ssdProgress, ssdProgress && t("ssd_engine")]
    .filter(Boolean).join("\n");
  const canRetry = !switchPending && live?.state === "failed" && live.reason !== "not_cached" && liveModels.includes(live.target);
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
  editor.replaceChildren(text("strong", t("external")), text("p", t(liveModels.length > 0 || switchPending ? "live_help" : "help")));
  if (effectiveName && ((!live && !switchPending) || rebootRequired)) {
    editor.append(text("p", `${t("external_boot")} · ${effectiveName} · ${t((effective?.noo ?? library.effective_noo) ? "noo" : "no_noo")}`));
  }
  const status = text("p", liveStatus);
  status.style.whiteSpace = "pre-line";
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
    card.append(text("summary", "Jetson Parallax V4.2.25 · 4e49f4939dae · " + t("px_changes")),
      text("p", t("px_summary")));
    editor.append(card, text("p", t("px_watch")));
  }
  if (library.selected === V8_ID || library.effective === V8_ID) {
    const warning = text("p", t("v8_warning") + " · " + t("v8_confirm"));
    warning.setAttribute("role", "note");
    editor.append(warning);
  }
  if (rebootRequired) editor.append(text("p", t("saved")));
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
  editor.append(internalLabel);
  if (internalBoot) editor.append(text("p", internalBoot));
  if (internalReason) editor.append(text("p", internalReason));
  if (next && next !== current) editor.append(text("p", t("internal_saved")));
  editor.append(text("p", t("internal_help")));
}
