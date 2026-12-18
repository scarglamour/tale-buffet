"use strict";

// ---------------------------------------------------------------------------
// Helpers
// ---------------------------------------------------------------------------

const $ = (id) => document.getElementById(id);

function el(tag, attrs = {}, ...children) {
  const node = document.createElement(tag);
  for (const [k, v] of Object.entries(attrs)) {
    if (k === "class") node.className = v;
    else if (k.startsWith("on")) node.addEventListener(k.slice(2), v);
    else if (v !== undefined && v !== null && v !== false) node.setAttribute(k, v === true ? "" : v);
  }
  for (const c of children.flat()) {
    if (c === null || c === undefined || c === false) continue;
    node.append(c instanceof Node ? c : document.createTextNode(String(c)));
  }
  return node;
}

// Children for replaceChildren / append, which (unlike el) write null as the text "null".
const kids = (...xs) => xs.flat().filter((c) => c !== null && c !== undefined && c !== false);

// Every editor backdrop's resync (attachEmphasis): run when something changes the text's
// metrics without resizing the textarea (the bundled font arriving, the theme, the text size settings).
const emphasisSyncs = new Set();

async function api(path, body) {
  const opts = body === undefined ? {} : {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify(body),
  };
  const resp = await fetch(path, opts);
  const data = await resp.json().catch(() => ({}));
  if (!resp.ok) {
    const err = new Error(data.error || (typeof data.detail === "string" ? data.detail : null) || `HTTP ${resp.status}`);
    err.status = resp.status;
    throw err;
  }
  return data;
}

let state = null;
// Chronicles (section 20): the chronicle view shows the current scene's Plan
// part (a conversation, like a chat) or its Play part (a story, like a tale).
const inChronicle = () => !!state && state.view === "chronicle";
const sceneTab = () => (inChronicle() ? state.chronicle.scene.tab : null);
const chatLike = () => !!state && (state.view === "chat" || sceneTab() === "plan");
const storyLike = () => !!state && (state.view === "story" || sceneTab() === "play");
// A turn being edited. The page is redrawn after every action (changing the
// model, the title, a setting…), so the text typed so far is kept here, not
// only in the text box.
let editing = null; // node id being edited
let editDraft = null; // its text as typed so far
let editFocus = false; // put the cursor into the edit box on the next draw (once, when the edit starts)
function stopEditing() { editing = null; editDraft = null; editFocus = false; }
// Versions (2026-11-29, section 4.2): a preview of another version of an
// earlier turn: the path to it and its last-used continuation. Page state
// only: it never changes the cursor, a branch head or the file, and ends on
// Back, reload, or when the cursor, branch, scene or document changes.
let preview = null;  // {node, turns, summaries, key}
const shownTurns = () => (preview ? preview.turns : state.turns);
const previewKey = () => [state.view, state.tale.name, state.tale.rev, state.chronicle && state.chronicle.name,
  state.chronicle && state.chronicle.rev, state.chronicle && state.chronicle.scene.id, sceneTab(),
  state.active_branch, state.cursor].join("|");
async function startPreview(nodeId) {
  try {
    const res = await api("/api/version_preview", { node_id: nodeId });
    preview = { ...res, key: previewKey() };
    showStatus("");
  } catch (e) { showStatus(e.message, "error"); return; }
  render();
}
async function refreshPreview() {  // after an Edit in the preview
  try { preview = { ...(await api("/api/version_preview", { node_id: preview.node })), key: previewKey() }; }
  catch { preview = null; }
}
function endPreview() { preview = null; stopEditing(); render(); }
let runawayDismissed = false;

// In-page replacement for the browser's confirm and prompt dialogs: some browsers (VS Code's
// built-in one, or a page whose dialogs were silenced) answer those with
// Cancel without showing anything. ask(msg) -> true/false;
// ask(msg, { input: "default" }) -> the text, or null when cancelled.
// ask(msg, { alt: "Label" }) -> true / false / "alt" (a third choice; Esc: false).
// ask(msg, { more: [{ label, value }] }) -> also `value` of a further choice (shown before OK).
function ask(message, { input = null, ok = "OK", danger = false, cancel = "Cancel", alt = null, more = [], focusCancel = false, head = null } = {}) {
  return new Promise((resolve) => {
    const d = $("ask-dialog"), field = $("ask-input"), okBtn = $("ask-ok");
    $("ask-text").replaceChildren(...(head ? [el("strong", {}, head), " "] : []), message);  // head: a bold first sentence
    $("ask-cancel").textContent = cancel;
    field.hidden = input === null;
    field.value = input ?? "";
    okBtn.textContent = ok;
    okBtn.className = danger ? "danger" : "primary";
    let answer = input === null ? false : null;
    const finish = (yes) => {
      if (yes) answer = input === null ? true : field.value;
      d.close();
    };
    okBtn.onclick = () => finish(true);
    $("ask-cancel").onclick = () => finish(false);
    $("ask-alt").hidden = !alt;
    $("ask-alt").textContent = alt || "";
    $("ask-alt").onclick = () => { answer = "alt"; d.close(); };
    d.querySelectorAll(".ask-more").forEach((b) => b.remove());
    for (const m of more) {
      okBtn.before(el("button", { class: "ask-more", onclick: () => { answer = m.value; d.close(); } }, m.label));
    }
    field.onkeydown = (e) => { if (e.key === "Enter") { e.preventDefault(); finish(true); } };
    d.addEventListener("close", () => resolve(answer), { once: true });  // also Esc
    d.showModal();
    (input !== null ? field : focusCancel ? $("ask-cancel") : okBtn).focus();
    if (input !== null) field.select();
  });
}

function showStatus(text, kind = "") {
  const s = $("status");
  if (!text) { s.hidden = true; return; }
  s.hidden = false;
  s.className = "bar " + kind;
  s.textContent = text;
}

async function act(path, body) {
  try {
    state = await api(path, body ?? {});
    showStatus("");
    render();
  } catch (e) {
    showStatus(e.message, "error");
  }
}

// ---------------------------------------------------------------------------
// Rendering: story
// ---------------------------------------------------------------------------

// Delete removes the version shown and the turns after it; the other versions stay (section 4.2, 2026-12-13).
function deleteQuestion(t) {
  const n = t.removed_after || 0;
  const after = n ? ` and the ${n === 1 ? "turn" : `${n} turns`} after it` : "";
  if (t.sibling_count > 1) {
    const k = t.sibling_count - 1;
    return `Delete this version${after}? ${k === 1 ? "The other version of this turn stays." : `The other ${k} versions of this turn stay.`}`;
  }
  return `Delete this turn${after}?`;
}

// What the output scripts did to a reply (meta.script_output, section 18, 2026-12-18):
// "removed 42 characters from this reply (and added 10)" / "added 10 characters to this reply".
function scriptOutputWords(m, what = "this reply") {
  const n = (k) => `${k.toLocaleString()} character${k === 1 ? "" : "s"}`;
  const removed = m.removed || 0, added = m.added || 0;
  if (removed) return `removed ${n(removed)} from ${what}${added ? ` (and added ${added.toLocaleString()})` : ""}`;
  if (added) return `added ${n(added)} to ${what}`;
  return `changed ${what}`;
}

function renderTurn(t, isLast) {
  const head = el("div", { class: "turn-head" },
    el("span", { class: "role" }, chatLike() ? (t.role === "user" ? "you" : "assistant") : t.role),
    t.meta.edited ? el("span", { class: "badge", title: "edited by the user" }, "edited") : null,
    t.meta.origin === "retry" ? el("span", { class: "badge" }, "retry") : null,
    t.meta.origin === "guided_retry" ? el("span", { class: "badge", title: `Critique: ${t.meta.guided_retry_critique || ""}` }, "guided retry") : null,
    t.meta.script_input != null ? el("span", { class: "badge", title: `The input script changed this turn. You typed:\n${t.meta.script_input}` }, "script") : null,
    t.meta.script_output ? el("span", { class: "badge", title: `A script ${scriptOutputWords(t.meta.script_output)}. The model's own text is in the Inspector.` }, "✂ script") : null,
  );
  if (t.sibling_count > 1) {
    // Versions (2026-11-29): on the cursor's turn the switcher switches; on an
    // earlier turn, a fixed one or in a preview it previews (chats and Plan: it switches).
    const switches = chatLike() || (!preview && t.id === state.cursor && !t.fixed);
    const pick = (i) => (switches ? act("/api/sibling", { node_id: t.id, index: i }) : startPreview(t.sibling_ids[i]));
    const how = switches ? ". Versions of this reply (retries and rewrites). Not branches: those are in the left panel."
      : " (preview: nothing changes until New branch here)";
    head.append(el("span", { class: `ver-pill${preview && preview.node === t.id ? " preview" : ""}` },
      el("button", { title: `Previous version${how}`, disabled: t.sibling_index === 0 || state.generating,
        onclick: () => pick(t.sibling_index - 1) }, "‹"),
      el("span", { title: "Versions of this reply (retries and rewrites). Not branches: those are in the left panel." },
        `version ${t.sibling_index + 1} of ${t.sibling_count}`),
      el("button", { title: `Next version${how}`, disabled: t.sibling_index === t.sibling_count - 1 || state.generating,
        onclick: () => pick(t.sibling_index + 1) }, "›"),
    ));
  }
  head.append(el("span", { class: "spacer" }));
  if (t.meta.model) head.append(el("span", { class: "muted", title: "model" }, t.meta.model));
  const copyBtn = (label, title, fn) => el("button", {
    class: "copy-to", title,
    onmousedown: (e) => e.preventDefault(),  // keep the text selection
    onclick: () => fn(copySource(t)),
  }, label);
  // Chat → story (section 16, 2026-12-13): an attached chat asks before sending to what
  // it is about; an unattached one picks a tale or chronicle each time.
  const chatA = state.view === "chat" ? state.chat.attached : null;
  const where = chatA ? copyTargetLabel() : "the tale or chronicle you choose";
  const chatCopyBtn = (field, label, title) => copyBtn(label, `${title} ${where} (the selected text, or this whole reply)`,
    (src) => chatCopy(field, src));
  const copyTools = state.view === "chat" && t.role === "assistant" ? [
    chatCopyBtn("summary", "→ Opening summary", "Append to the opening summary (shared by all branches) of"),
    chatCopyBtn("plot_essentials", "→ Plot Ess.", "Append to the Plot Essentials of"),
    !chatA || chatA.kind === "chronicle" ? chatCopyBtn("authors_note", "→ Author's Note", "Append to the Author's Note of") : null,
    chatCopyBtn("world_info", "→ Lore", "Add a Lore entry to"),
    !chatA || chatA.kind === "chronicle" ? chatCopyBtn("outline", "→ Outline", "Add the list items as new beats after the outline of") : null,
    chatCopyBtn("input", "→ Story input", "Put the text into the input box of"),
  ].filter(Boolean) : sceneTab() === "plan" && t.role === "assistant" ? [
    copyBtn("→ Outline", "Make the selected text, or this whole reply, the scene's beats: its list items (else its paragraphs) replace the outline or are added after it", (txt) => copyToScene("outline", txt)),
    copyBtn("→ Plot Ess.", "Append to this scene's Plot Essentials (the selected text, or this whole reply)", (txt) => copyToScene("plot_essentials", txt)),
    copyBtn("→ Author's Note", "Append to this scene's Author's Note (the selected text, or this whole reply)", (txt) => copyToScene("authors_note", txt)),
  ] : [];
  const ending = sceneTab() === "play" ? state.chronicle.scene.endings[t.id] : null;
  const editBtn = el("button", { onclick: () => { editing = t.id; editDraft = t.content; editFocus = true; render(); } }, "Edit");
  // New branch here: the only way to fork from an earlier turn (2026-11-29). Not on the
  // last turn shown (2026-12-06): + New branch, the ended bar and the preview bar have it.
  const lastHere = isLast && state.view !== "chat";
  const branchBtn = sceneTab() === "plan" || lastHere ? null : el("button", {
    title: "Keep the story as it is in its branch, and start a new branch that ends here (the way to write on from here)",
    onclick: () => newBranch(t.id) }, "New branch here");
  // Resume (2026-12-06): on the reply it continues, the cursor's turn, when it can be continued;
  // at its bottom edge, after the text (2026-12-15): a reply cut off at Max output is long.
  const cont = state.continue;
  const resumeBtn = !preview && t.id === state.cursor && cont && cont.available ? el("button", {
    id: "more", class: "resume", disabled: !state.model || !!readOnlyNote(),
    "data-label": cont.reasoning ? "Resume thinking" : "Resume text",
    "data-title": `${cont.reasoning ? "Continue the cut-off thinking, then the reply" : "Continue the cut-off reply"} (${cont.reason})`,
    onclick: () => generate("continue") }, cont.reasoning ? "Resume thinking" : "Resume text") : null;
  const analysis = state.view === "story" && !!state.analysis_tools;  // Export for discussion (section 19)
  const tools = preview ? el("span", { class: "tools" }, ...copyTools, editBtn, branchBtn) : el("span", { class: "tools" },
    ...copyTools,
    editBtn,
    branchBtn,
    // The last turn's End scene here / New next scene: the composer and the ended bar have them (2026-12-06).
    sceneTab() === "play" && !isLast ? el("button", {
      // On a path with next scenes End scene here is missing: the button says why (section 20).
      disabled: !ending && !!t.fixed,
      title: ending ? "Start another next scene from this ending (no model call)" : t.fixed
        || "End the scene at this turn: the model writes a summary and Lore suggestions",
      onclick: () => (ending ? newNextScene(t.id) : startEndScene(t.id)) }, ending ? "New next scene" : "End scene here") : null,
    ending ? el("button", { title: "Ask the model again for this ending's summary and Lore changes (scenes already started from it change only where you tick it)",
      onclick: () => startRedoSummary(state.chronicle.scene.id, t.id) }, "Redo summary…") : null,
    analysis ? el("button", { title: "Export for discussion: from this turn to the end of the story",
      onclick: () => openExport({ start: turnNumber(t) }) }, "Export from here") : null,
    analysis && !isLast ? el("button", { title: "Export for discussion: from the start (or the turn chosen with Export from here) to this turn",
      onclick: () => openExport({ end: turnNumber(t) }) }, "Export to here") : null,
    el("button", { class: "danger", title: t.sibling_count > 1
        ? "Delete this version of the turn and the turns after it (the other versions stay)"
        : "Delete this turn and the turns after it",
      onclick: async () => { if (await ask(deleteQuestion(t), { ok: "Delete", danger: true })) act("/api/delete", { node_id: t.id }); } }, "Delete"),
  );
  if (!state.generating) head.append(tools);

  const box = el("div", { class: `turn ${t.role}`, "data-id": t.id }, head);
  if (t.meta.direction) {  // what guided this reply (section 5); a record, not editable
    box.append(el("details", { class: "reasoning direction" }, el("summary", {}, "Direction"), el("pre", {}, t.meta.direction)));
  }
  if (t.reasoning) {
    const words = t.reasoning.split(/\s+/).filter(Boolean).length;
    box.append(el("details", { class: "reasoning" }, el("summary", {}, `Reasoning · ${words} word${words === 1 ? "" : "s"}`), el("pre", {}, t.reasoning)));
  }
  if (editing === t.id) {
    const ta = el("textarea", { class: "turn-edit" });
    ta.value = editDraft ?? t.content;
    ta.addEventListener("input", () => { editDraft = ta.value; });
    const save = async () => {
      // The edit stays open with its text if the save is refused (e.g. a reply is streaming).
      try { state = await api("/api/edit", { node_id: t.id, content: ta.value }); }
      catch (e) { showStatus(`Edit not saved: ${e.message}`, "error"); return; }
      if (preview) await refreshPreview();
      stopEditing();
      showStatus("");
      render();
    };
    box.append(storyLike() ? attachEmphasis(ta) : ta, el("div", { class: "edit-actions" },
      el("button", { class: "primary", onclick: save }, "Save"),
      el("button", { onclick: () => { stopEditing(); render(); } }, "Cancel"),
      el("span", { class: "muted" }, `role stays "${t.role}"`),
    ));
    if (editFocus) { editFocus = false; setTimeout(() => ta.focus(), 0); }
  } else if (!t.content && t.role === "user" && t.meta.script_input != null) {
    box.append(el("div", { class: "content muted", title: "A script command: it is kept so Undo can take back what the script did, and never sent to the model" },
      `(script command: ${t.meta.script_input})`));
  } else if (!t.content && t.role === "assistant") {
    box.append(el("div", { class: "content muted" }, t.reasoning
      ? "(No reply yet: the thinking stopped before the reply. Resume thinking continues it.)"
      : "(empty)"));
  } else if (chatLike() && t.role === "assistant") {
    const div = el("div", { class: "content md" });
    div.innerHTML = renderMarkdown(t.content);  // escaped inside renderMarkdown
    box.append(div);
  } else if (storyLike()) {
    box.append(emphasisContent(t.content));
  } else {
    box.append(el("div", { class: "content" }, t.content));
  }
  if (resumeBtn && !state.generating) box.append(el("div", { class: "resume-row" }, resumeBtn));
  if (ending) {
    const next = ending.next || [];
    const reach = ending.branches && ending.branches.length ? ` (${ending.branches.join(", ")})` : "";
    box.append(el("div", { class: "scene-ended" }, `Scene ended here${reach} → `,
      ...(next.length ? next.flatMap((n, i) => [i ? ", " : null, el("a", { onclick: () => openScene(n.id) }, n.title)])
        : [el("span", {}, "no next scene (its scenes were deleted): New next scene starts one")])));
  }
  return box;
}

// Story text with *italic* / **bold** shown as such (section 16); escaped inside renderEmphasisHTML.
function emphasisContent(text) {
  const div = el("div", { class: "content emph" });
  div.innerHTML = renderEmphasisHTML(text);
  return div;
}

// Follow the stream only while the user is at the bottom of the scroll area;
// scrolling up stops following, scrolling back down resumes it.
function nearBottom() {
  const sc = $("scroll");
  return sc.scrollHeight - sc.scrollTop - sc.clientHeight < 40;
}
let followStream = true;
$("scroll").addEventListener("scroll", () => { followStream = nearBottom(); });

// A box with its own scroll bar that streams text (the reasoning box, the
// one-off dialogs' previews; 2026-12-18): it stays at the bottom while text
// arrives unless the user scrolled up in it; back at the bottom, it follows again.
function followBox(box) {
  box.dataset.follow = "1";
  if (box.dataset.followWired) return box;
  box.dataset.followWired = "1";
  box.addEventListener("scroll", () => {
    box.dataset.follow = box.scrollHeight - box.scrollTop - box.clientHeight < 24 ? "1" : "";
  });
  return box;
}
function setFollowed(box, text) {
  if (box.textContent === text) return;
  box.textContent = text;
  if (box.dataset.follow) box.scrollTop = box.scrollHeight;
}

// ---- Theme (section 13): System / Light / Dark ---------------------------------
// index.html's <head> script sets data-theme from the cached choice before the
// first paint; here the setting from the state is applied, cached for the next
// load, and System follows the operating system live.
const darkQuery = window.matchMedia ? window.matchMedia("(prefers-color-scheme: dark)") : null;
let themeChoice = (() => { try { return localStorage.getItem("theme") || "system"; } catch { return "system"; } })();

function resolveTheme() {
  const dark = themeChoice === "dark" || (themeChoice !== "light" && !!darkQuery && darkQuery.matches);
  const theme = dark ? "dark" : "light";
  if (document.documentElement.dataset.theme === theme) return;
  document.documentElement.dataset.theme = theme;
  resyncEmphasis();
}

function applyTheme(choice) {
  if (!["system", "light", "dark"].includes(choice)) choice = "system";
  if (choice !== themeChoice) {
    themeChoice = choice;
    try { localStorage.setItem("theme", choice); } catch { /* per-browser cache only */ }
  }
  resolveTheme();
}

if (darkQuery) darkQuery.addEventListener("change", () => { if (themeChoice === "system") resolveTheme(); });
resolveTheme();

// ---- Text size (section 21, 2026-12-15): Default / +1 pt / +2 pt, for the UI and the story text.
// index.html's <head> script sets the cached sizes before the first paint; here the
// settings from the state are applied and cached for the next load.
let textSizesKey = null;
function applyTextSizes(ui, story) {
  if (`${ui}|${story}` === textSizesKey) return;
  textSizesKey = `${ui}|${story}`;
  const root = document.documentElement.style;
  let changed = false;
  for (const [prop, key, v] of [["--fs-ui-plus", "uiTextSize", ui], ["--fs-story-plus", "storyTextSize", story]]) {
    const n = [0, 1, 2].includes(v) ? v : 0;
    try { localStorage.setItem(key, String(n)); } catch { /* per-browser cache only */ }
    if (root.getPropertyValue(prop) === `${n}pt` || (!n && !root.getPropertyValue(prop))) continue;
    root.setProperty(prop, `${n}pt`);
    changed = true;
  }
  if (changed) resyncEmphasis();  // the editors' backdrops follow the new size
}

function render() {
  if (!state) return;
  applyTheme(state.theme);
  applyTextSizes(state.ui_text_size, state.story_text_size);
  const story = $("story");
  const atBottom = nearBottom();
  // An edit of a turn that is no longer shown (Undo, another branch or tale) ends.
  if (preview && preview.key !== previewKey()) preview = null;  // the cursor, branch, scene or document changed
  if (editing && !shownTurns().some((t) => t.id === editing)) stopEditing();
  // Redrawing replaces the edit box: if the cursor is in it, put it back where it was.
  const box = document.activeElement;
  const caret = box && box.classList.contains("turn-edit")
    ? { start: box.selectionStart, end: box.selectionEnd, top: box.scrollTop } : null;
  story.replaceChildren(...storyItems());
  if (caret) {
    const ta = story.querySelector("textarea.turn-edit");
    if (ta) { ta.focus(); ta.setSelectionRange(caret.start, caret.end); ta.scrollTop = caret.top; }
  }
  if (!state.turns.length) story.append(el("p", { class: "muted" }, state.view === "chat" && state.chat.role === "creator"
    ? `Creator chat about “${state.chat.attached_title || (state.chat.attached && state.chat.attached.name) || "?"}”${state.chat.scene ? `, ${state.chat.scene.title}` : ""}. Describe the story you want, or ask about the setup it has: the field guide (? in the top bar) is in this chat's prompt. Review setup checks the current fields; Propose changes… turns what you agree on into field and card edits you review before anything is written.`
    : state.view === "chat"
    ? `New chat${state.chat.attached ? ` about “${state.chat.attached_title || state.chat.attached.name}”${state.chat.scene ? `, ${state.chat.scene.title}` : ""}: the story is given to the assistant as reference (Chat tab)` : ""}. Ask anything below.`
    : sceneTab() === "plan" ? "Plan this scene with the model: what should happen, the beats, who is there. Copy what you like to the Outline (→ Outline on a reply, or the Scene tab), then switch to Play."
    : sceneTab() === "play" ? "The scene has no turns yet. Write its opening below, or send nothing to let the model begin it (the Outline guides it)."
    : "Empty story. Write the opening prompt below, or send nothing to let the model start."));
  renderSceneHead();

  const gen = state.generating;
  const ro = readOnlyNote();  // a newer file (SPEC section 4.5): nothing that adds turns
  $("read-only-bar").hidden = !ro;
  $("read-only-text").textContent = ro || "";
  $("send").disabled = gen || !state.model || !!ro;
  updateSendLabel();
  $("retry").disabled = gen || !state.can_retry || !state.model || !!ro;
  updateRetryTitle();
  renderDirectionToggle();
  const gr = state.guided_retry;
  renderSummarize(state.meter && state.meter.summarize);
  $("guided").disabled = gen || !state.model || !gr.available || !!ro;
  $("guided").title = gr.available ? "Rewrite the last reply according to your critique" : gr.reason;
  $("guided-go").disabled = gen || !state.model || !gr.available;
  if (!gr.available && !$("guided-panel").hidden && !gen) $("guided-panel").hidden = true;
  renderGuidedTemplateState();
  $("undo").disabled = gen || !state.can_undo;
  $("redo").disabled = gen || !state.can_redo;
  document.body.classList.toggle("analysis-off", !state.analysis_tools);
  renderEndSceneButton();
  renderUpkeep();
  renderEndedLock();
  renderPreviewBar();

  const p = state.pending_partial;
  $("partial-bar").hidden = !p;
  if (p) {
    const sizes = `${p.content.length} chars of reply${p.reasoning ? `, ${p.reasoning.length} chars of reasoning` : ""}`;
    const what = p.action === "continue" ? "Continuation" : "Reply";
    $("partial-text").textContent =
      p.kind === "cutoff" ? `The model was still thinking when it hit the output limit (${p.reasoning.length} chars of reasoning, no reply yet).`
      : p.kind === "reasoning_only" ? `The model only produced reasoning, no reply (${p.reasoning.length} chars).`
      : p.kind === "error" ? `The connection broke after ${sizes}. Keep what arrived?`
      : p.kind === "script_error" ? `The output script failed (${p.error}). Keep stores the reply as the model wrote it.`
      : `Aborted. ${what} so far: ${sizes}. Keep it in the story?`;
    $("continue-partial").hidden = !p.can_continue;
  }
  $("runaway-bar").hidden = !state.runaway || runawayDismissed;
  renderBusy();

  renderTopbar();
  renderTaleBar();
  renderStoryNav();
  renderViewParts();
  renderChronicleParts();
  renderPresets();
  if ($("input").value.trim()) scheduleMeter(); else renderMeter(state.meter);
  if (state.connection !== modelsLoadedFor) { modelsLoadedFor = state.connection; loadModels(); }
  if (ctxKeyNow() !== ctxRev) loadContext();
  else { refreshWorldInfo(); renderLayerUi(); renderPov(); }
  renderSceneStartRow();  // appears with the scene's first Play turn
  refreshScripts();
  if ($("export-dialog").open) markExportRange();
  if (atBottom) $("scroll").scrollTop = $("scroll").scrollHeight;
}

// A request whose connection dropped is probably still running at the
// provider (Featherless keeps generating to max output and counts it against
// the concurrency limit). The server estimates how long; the buttons that
// would send right away show the countdown. They stay usable.
let busyDeadline = null;
let busyTimer = null;
function renderBusy() {
  const b = state.provider_busy;
  busyDeadline = b ? Date.now() + b.seconds_left * 1000 : null;
  $("partial-busy").dataset.since = b ? b.since : "";
  tickBusy();
  if (busyDeadline && !busyTimer) busyTimer = setInterval(tickBusy, 1000);
}
function tickBusy() {
  const left = busyDeadline ? Math.ceil((busyDeadline - Date.now()) / 1000) : 0;
  if (left <= 0) {
    busyDeadline = null;
    if (busyTimer) { clearInterval(busyTimer); busyTimer = null; }
  }
  const clock = left > 0 ? `${Math.floor(left / 60)}:${String(left % 60).padStart(2, "0")}` : "";
  const more = $("more"), keep = $("continue-partial"), note = $("partial-busy");  // more: on the cursor's turn, when shown
  if (more) more.textContent = (more.dataset.label || "Resume") + (clock ? ` (${clock})` : "");
  keep.textContent = "Keep & continue" + (clock ? ` (${clock})` : "");
  note.hidden = !clock;
  const why = clock
    ? `The request whose connection dropped at ${note.dataset.since} is probably still running at the provider`
      + ` for about ${clock} (estimated from its speed and max output). A request sent before then may be refused`
      + ` with HTTP 429 (concurrency limit).`
    : "";
  note.textContent = why;
  keep.classList.toggle("warn-text", !!clock);
  keep.title = why || "Keep it and let the model continue from where it stopped";
  if (more) {
    more.classList.toggle("warn-text", !!clock);
    more.title = why || more.dataset.title || "";
  }
}

// ---------------------------------------------------------------------------
// Top bar: connection / model / limits
// ---------------------------------------------------------------------------

function renderTopbar() {
  const sel = $("connection");
  if (sel.options.length !== state.connections.length + 1) {
    sel.replaceChildren(...state.connections.map((c) => el("option", { value: c.id }, c.name)),
      el("option", { value: MANAGE_CONNECTIONS }, "Manage connections…"));
  }
  sel.value = state.connection;
  $("api-mode").querySelector('option[value="text"]').disabled = state.text_mode_allowed === false;
  $("api-mode").value = state.api_mode;
  $("api-mode").disabled = state.generating;
  $("api-mode").classList.toggle("warn-text", state.api_mode !== state.send_mode);
  if (document.activeElement !== $("model")) $("model").value = state.model || "";
  if (document.activeElement !== $("max-tokens")) $("max-tokens").value = state.max_tokens;
  renderMaxPick();
  if (document.activeElement !== $("context-size")) $("context-size").value = state.context_size;
  const pi = state.preset_info;
  $("preset-info").textContent = !state.model ? "no model selected" : !state.preset ? "no preset matched: fallback" : pi.override ? "chosen for this tale" : pi.reason;
  $("preset-info").title = [...(state.warnings || []), pi.notes].filter(Boolean).join("\n\n");
  $("preset-info").classList.toggle("warn-text", !!(state.model && !state.preset));
  const th = state.thinking;
  $("thinking-field").hidden = !th.supported;
  $("thinking").checked = th.on;
  $("thinking").disabled = !th.can_toggle || state.generating;
  $("thinking-field").title = th.can_toggle ? "Ask the model to reason before replying" : th.locked || "This model always reasons; it cannot be switched off";
  $("effort-field").hidden = !th.supported || !th.effort_values.length;
  $("thinking-label").hidden = $("thinking-group").hidden = !th.supported;  // the whole Thinking row
  $("thinking-warn").hidden = !th.warning;
  $("thinking-warn").title = th.warning || "";
  renderModelContext();
  renderModelUnlisted();
  const eff = $("effort");
  const opts = ["", ...th.effort_values];
  // Compare as JSON: [""] and an empty list both join to "" (the select would stay empty).
  if (JSON.stringify([...eff.options].map((o) => o.value)) !== JSON.stringify(opts)) {
    eff.replaceChildren(...opts.map((v) => el("option", { value: v }, v)));
  }
  eff.options[0].textContent = th.effort_default ? `default (${th.effort_default})` : "default (not sent)";
  eff.value = th.effort ?? "";
  eff.disabled = !th.on || state.generating;
  if (presetsLoadedFor !== presetsKey()) loadPresets();
  renderModelChip();
}

// The model chip (2026-12-06): connection · model · context size, and a ⚠ when one
// of the popover's warnings shows. The settings themselves are in the popover.
const shortTokens = (n) => (n >= 1000 ? `${Math.floor(n / 1000)}k` : String(n));
function renderModelChip() {
  if (!state) return;
  const conn = (state.connections || []).find((c) => c.id === state.connection);
  $("chip-conn").textContent = conn ? conn.name : state.connection || "";
  // A provider without a key: say so where the connection is chosen, with the way to add one.
  $("conn-key-missing").hidden = !conn?.needs_key;
  if (conn?.needs_key) $("conn-key-missing-text").textContent = `${conn.name} needs an API key.`;
  const model = $("chip-model");
  model.textContent = state.model ? state.model.split("/").pop() : "Choose a model";
  model.classList.toggle("warn-text", !state.model);
  $("chip-ctx").textContent = state.model && state.context_size ? shortTokens(state.context_size) : "";
  const shown = (id) => {  // shown in the popover (open or not)
    for (let n = $(id); n && n.id !== "model-popover"; n = n.parentElement) if (n.hidden) return false;
    return true;
  };
  const reasons = [
    shown("conn-key-missing") ? $("conn-key-missing-text").textContent : "",
    shown("model-unlisted") ? $("model-unlisted").title : "",
    shown("thinking-warn") ? `Thinking: ${$("thinking-warn").title || $("thinking-warn").textContent}` : "",
    shown("context-over") ? `Context: ${$("context-over").textContent}` : "",
  ].filter(Boolean);
  $("chip-warn").hidden = !reasons.length;
  const chip = $("model-chip");
  chip.title = [
    state.model ? `${conn ? conn.name : state.connection} · ${state.model} · context ${state.context_size.toLocaleString()} tokens, max output ${state.max_tokens.toLocaleString()}`
      : "No model chosen: choose one here",
    reasons.length ? reasons.map((r) => `⚠ ${r}`).join("\n") : "",
    "Click: connection, template, model, preset, thinking, context and max output",
  ].filter(Boolean).join("\n\n");
}

// The model popover: not modal; opens and closes on the chip, Esc and a click
// outside close it; it stays open while its fields change.
function setModelPopover(open) {
  if (!open) otherModelFor = null;  // Other model… closed without a model: Cancel
  $("model-popover").hidden = !open;
  $("model-chip").setAttribute("aria-expanded", open ? "true" : "false");
  if (open && !$("model").value) setTimeout(() => $("model").focus(), 0);
}
$("model-chip").addEventListener("click", (e) => { e.stopPropagation(); setModelPopover($("model-popover").hidden); });
document.addEventListener("click", (e) => {
  if (!$("model-popover").hidden && !$("model-anchor").contains(e.target)) setModelPopover(false);
});
document.addEventListener("keydown", (e) => {
  if (e.key === "Escape" && !$("model-popover").hidden && !document.querySelector("dialog[open]")) {
    setModelPopover(false);
    $("model-chip").focus();
  }
});

// Recent models are kept per connection on the server since 2026-12-06 (§7);
// the old browser-wide list can't be assigned to a connection, so it's dropped.
try { localStorage.removeItem("recentModels"); } catch { /* storage unavailable */ }

// ⚠ beside the model field: the document's model is not in this connection's
// loaded list (never blocks a request, §7).
function renderModelUnlisted() {
  const unlisted = !!state && state.model_listed === false;
  $("model-unlisted").hidden = !unlisted;
  $("model-unlisted").title = unlisted ? `“${state.model}” is not in this connection's model list (↻ reloads it). Requests with it may fail.` : "";
  renderModelChip();
}

let modelTimer = null;
let modelsLoadedFor = null; // connection whose model list is shown
const modelContext = {};  // model id -> context length reported by the server
function renderModelContext() {
  const n = state && state.model ? modelContext[state.model] : null;
  $("model-count").title = n ? `${state.model}: context window ${n} tokens (reported by the server)` : "models matching the search / all models";
  $("context-size").title = n ? `The model's context window in tokens. The server reports ${n} for ${state.model}.` : "The model's context window in tokens (the prompt and the reply together)";
  renderContextLimit();
}
// A Context above the model's reported length is marked, never clamped (2026-11-27, §13).
function renderContextLimit() {
  const n = state && state.model ? (state.context_reported ?? modelContext[state.model]) : null;
  const over = !!n && (state.context_over || state.context_size > n);
  $("context-size").classList.toggle("over-limit", over);
  $("context-over").hidden = !over;
  $("context-over").textContent = over ? `Above this model's reported ${n.toLocaleString()} tokens: requests may be refused or cut off.` : "";
  $("meter-over").hidden = !over;
  $("meter-over").title = over ? `Context ${state.context_size.toLocaleString()} is above the ${n.toLocaleString()} tokens the server reports for ${state.model}: over model limit.` : "";
  renderModelChip();
}

async function loadModels(refresh = false) {
  const q = $("model").value.trim();
  try {
    const data = await api(`/api/models?q=${encodeURIComponent(q)}&refresh=${refresh}`);
    const recent = data.recent || [];  // this connection's, filtered by the search on the server
    const ids = [...recent, ...data.models.map((m) => m.id).filter((id) => !recent.includes(id))];
    const ctx = Object.fromEntries(data.models.map((m) => [m.id, m.context_length]));
    // The option text is the model id itself: some browsers (VS Code's) show only the label.
    $("model-list").replaceChildren(...ids.slice(0, 200).map((id) => el("option", { value: id }, id)));
    Object.assign(modelContext, ctx);
    $("model-count").textContent = `${data.matching} / ${data.total}`;
    renderModelContext();
    // The list may have loaded for the first time (or ↻): the ⚠ follows it.
    if (state && data.connection === state.connection && data.model_listed !== undefined) {
      state.model_listed = data.model_listed;
      renderModelUnlisted();
    }
  } catch (e) {
    $("model-count").textContent = "";
    showStatus(`Model list: ${e.message}`, "error");
  }
}

$("connection").addEventListener("change", async (e) => {
  if (e.target.value === MANAGE_CONNECTIONS) {  // Settings › Connections (section 21)
    e.target.value = state.connection;
    setModelPopover(false);
    openSettings("connections");
    return;
  }
  await act("/api/configure", { connection: e.target.value });  // render() reloads the model list
});
$("model").addEventListener("input", () => {
  clearTimeout(modelTimer);
  modelTimer = setTimeout(() => loadModels(), 250);
});
$("model").addEventListener("change", async (e) => {
  const id = e.target.value.trim();
  const other = otherModelFor;
  if (other && other.duringWait) { otherModelChosen(id); return; }  // the re-run sets it (section 7)
  await act("/api/configure", { model: id });
  if (other) await otherModelChosen(id);
});
$("refresh-models").addEventListener("click", () => loadModels(true));
$("thinking").addEventListener("change", (e) => act("/api/thinking", { on: e.target.checked }));
$("effort").addEventListener("change", (e) => act("/api/thinking", { effort: e.target.value }));
$("api-mode").addEventListener("change", (e) => act("/api/configure", { mode: e.target.value }));
// Max output: any number can be typed; the ▾ list has powers of 2 from 512,
// or from 4096 while thinking is on (the reasoning counts toward the limit).
let maxPickFrom = null;
function renderMaxPick() {
  const from = state && state.thinking && state.thinking.on ? 4096 : 512;
  if (from === maxPickFrom) return;
  maxPickFrom = from;
  const sizes = [];
  for (let n = from; n <= 131072; n *= 2) sizes.push(n);
  $("max-pick").replaceChildren(el("option", { value: "", hidden: true }, ""),
    ...sizes.map((n) => el("option", { value: String(n) }, n.toLocaleString("en-US"))));
}
function setMaxTokens(text) {
  const n = Number(String(text).replace(/[\s,._]/g, ""));
  if (!Number.isInteger(n) || n < 1) {
    $("max-tokens").value = state.max_tokens;
    showStatus(`Max output: “${text}” is not a whole number of tokens.`, "error");
    return;
  }
  act("/api/configure", { max_tokens: n });
}
$("max-tokens").addEventListener("change", (e) => setMaxTokens(e.target.value));
$("max-tokens").addEventListener("keydown", (e) => { if (e.key === "Enter") e.target.blur(); });
$("max-pick").addEventListener("change", (e) => {
  if (e.target.value) { $("max-tokens").value = e.target.value; setMaxTokens(e.target.value); }
  e.target.value = "";
});
// Suggestions: multiples of 8192 (any other number can be typed).
// A text field (any number) with a ▾ list of common sizes; the list always shows every size.
$("context-pick").replaceChildren(el("option", { value: "", hidden: true }, ""),
  ...Array.from({ length: 16 }, (_, i) => el("option", { value: String(8192 * (i + 1)) }, (8192 * (i + 1)).toLocaleString("en-US"))));
function setContextSize(text) {
  const n = Number(String(text).replace(/[\s,._]/g, ""));
  if (!Number.isInteger(n) || n < 1) {
    $("context-size").value = state.context_size;
    showStatus(`Context: “${text}” is not a whole number of tokens.`, "error");
    return;
  }
  act("/api/configure", { context_size: n });
}
$("context-size").addEventListener("change", (e) => setContextSize(e.target.value));
$("context-size").addEventListener("keydown", (e) => { if (e.key === "Enter") e.target.blur(); });
$("context-pick").addEventListener("change", (e) => {
  if (e.target.value) { $("context-size").value = e.target.value; setContextSize(e.target.value); }
  e.target.value = "";
});

// ---------------------------------------------------------------------------
// Generation (SSE over fetch)
// ---------------------------------------------------------------------------

let live = null; // {reasoning, content, reasoningEl, contentEl}

function startPending(input, base) {
  const pending = $("pending");
  pending.hidden = false;
  followStream = true;  // a new reply: show it; scrolling up stops following
  // Generate More: the turn being continued is shown live, with its text so far.
  const continuing = base && base.node_id;
  if (continuing) {
    const old = document.querySelector(`#story .turn[data-id="${base.node_id}"]`);
    if (old) old.hidden = true;
  }
  const reasoningPre = el("pre", {});
  followBox(reasoningPre);  // the reasoning follows the stream, as the story does (2026-12-18)
  const reasoningBox = el("details", { class: "reasoning", open: true, hidden: true }, el("summary", {}, "Reasoning…"), reasoningPre);
  const contentEl = el("div", { class: storyLike() ? "content emph" : "content" });
  const retryEl = el("div", { class: "retry-wait", hidden: true });  // the provider is busy (section 7)
  pending.replaceChildren(...[
    input ? el("div", { class: "turn user pending" }, el("div", { class: "turn-head" }, el("span", {}, "user (not saved yet)")), storyLike() ? emphasisContent(input) : el("div", { class: "content" }, input)) : null,
    el("div", { class: "turn assistant pending" }, el("div", { class: "turn-head" }, el("span", {}, continuing ? "assistant (continuing…)" : "assistant (generating…)")), retryEl, reasoningBox, contentEl),
  ].filter(Boolean));
  live = { reasoning: continuing ? base.reasoning || "" : "", content: continuing ? base.content || "" : "", reasoningPre, reasoningBox, contentEl, retryEl };
  applyEvent({ type: "none" });
}

function applyEvent(ev) {
  if (!live) return;
  if (ev.type === "reasoning") live.reasoning += ev.text;
  else if (ev.type === "content") live.content += ev.text;
  else if (ev.type === "reclassify") { live.reasoning += live.content; live.content = ""; }
  live.reasoningBox.hidden = !live.reasoning;
  setFollowed(live.reasoningPre, live.reasoning);
  // Story: emphasis as it arrives; an opener still waiting for its closer shows as a literal asterisk.
  if (storyLike()) live.contentEl.innerHTML = renderEmphasisHTML(live.content);
  else live.contentEl.textContent = live.content;
  if (followStream) $("scroll").scrollTop = $("scroll").scrollHeight;
}

function endPending() {
  stopRetryWait();
  live = null;
  $("pending").hidden = true;
  $("pending").replaceChildren();
}

let waitingForFirstToken = false;

// The input box is emptied only of the text that went into the story. Text
// typed while a reply streams, or a draft waiting during Retry / Resume /
// Guided Retry, stays.
function clearSentInput(sent) {
  if (!sent) return;
  const box = $("input");
  if (box.value.trimEnd() === sent.trimEnd()) box.value = "";
  else if (box.value.startsWith(sent)) box.value = box.value.slice(sent.length).trimStart();
  else return;
  updateSendLabel();
}
let sentInput = "";  // the text of the Send that is running
let sentDirection = "";  // the direction box's text it carries

// The direction box (section 5): guidance for the next reply only. Shown or
// hidden by the Direction toggle (remembered per browser); its text is sent
// only while it is shown, and only in the story view.
let directionShown = (() => { try { return localStorage.getItem("directionShown") === "1"; } catch { return false; } })();
function directionText() {
  return directionShown && storyLike() ? $("direction-input").value.trim() : "";
}
function renderDirectionToggle() {
  const story = storyLike();
  $("direction-toggle").hidden = !story;
  $("direction-toggle").classList.toggle("active", directionShown);
  $("direction-toggle").setAttribute("aria-pressed", directionShown ? "true" : "false");
  $("direction-box").hidden = !(story && directionShown);
}
function setDirectionShown(on) {
  directionShown = on;
  try { localStorage.setItem("directionShown", on ? "1" : "0"); } catch { /* per-browser convenience only */ }
  renderDirectionToggle();
  updateRetryTitle();
  scheduleMeter();
  if (on) $("direction-input").focus();
}
// Emptied only of the text that was sent, after a reply that succeeded.
function clearSentDirection(sent) {
  if (!sent) return;
  const box = $("direction-input");
  if (box.value.trim() === sent) box.value = "";
  updateRetryTitle();
}
function updateRetryTitle() {
  if (state.fixed && state.fixed.retry_reason) { $("retry").title = state.fixed.retry_reason; return; }
  if (!storyLike()) { $("retry").title = "Generate another version of the last reply"; return; }
  const last = state.turns[state.turns.length - 1];
  const which = directionText() ? "with the direction from the box"
    : last && last.meta.direction ? "with the same direction as this reply" : "with no direction";
  $("retry").title = `Generate another version of the last reply, ${which}`;
}

// The running generate() (2026-12-17): Abort and switch waits for it to end.
let genRunning = null;
function generate(action, extra = {}) {
  if (state.generating) return Promise.resolve();
  const p = runGenerate(action, extra);
  genRunning = p;
  const clear = () => { if (genRunning === p) genRunning = null; };
  p.then(clear, clear);
  return p;
}

// While a request runs (2026-12-17, §10): one request at a time, but switching
// branch, document or view asks to abort first instead of not responding.
const RUNNING_NAMES = {
  summarize: "Summarize", end_scene: "End scene", redo_summary: "Redo summary", scene_update: "Propose updates",
  pov_convert: "The point of view conversion", pov_convert_card: "The Lore card conversion", creator_propose: "The Creator's proposal",
};
// true: go on with the switch (nothing ran, or it was aborted and has ended).
// `sameView`: the switch stays in this view, so an aborted reply's partial text
// would be lost: it asks whether to keep it first (another view keeps it pending).
async function confirmSwitchWhileBusy({ sameView = true } = {}) {
  if (!state.generating) return true;
  const one = RUNNING_NAMES[genAction];
  const q = one ? `${one} is running. Stop it and switch?` : "A reply is streaming. Abort it and switch?";
  if (!(await ask(q, { ok: one ? "Stop and switch" : "Abort and switch", cancel: "Keep waiting", focusCancel: true }))) return false;
  if (state.generating) {
    if (pcJob && pcJob.running) pcJob.stopped = true;  // the card run: no next card
    await stopRequest();  // the Abort button's path
    if (genRunning) await genRunning.catch(() => {});
    for (let i = 0; i < 50 && state.generating; i++) {  // a request this page did not start
      await new Promise((r) => setTimeout(r, 200));
      try { state = await api("/api/state"); } catch { break; }
    }
    render();
    if (state.generating) { showStatus("The request has not stopped yet. Try again in a moment.", "warn"); return false; }
  }
  const p = state.pending_partial;
  if (sameView && p && !one) {
    const keep = await ask("Aborted. Keep the partial reply in the story before switching?", { ok: "Keep", cancel: "Discard", focusCancel: true });
    if (keep) {
      const hadInput = p.input;
      await act("/api/partial", { keep: true });
      if (!state.pending_partial) clearSentInput(hadInput);
    } else {
      await act("/api/partial", { keep: false });
    }
  }
  return true;
}

async function runGenerate(action, extra = {}) {
  if (state.generating) return;
  // Keep retrying / Switch model (section 7, Busy provider): the server runs the
  // failed request again with its own inputs; the page keeps what it sent.
  const rr = rerunNext;
  rerunNext = null;
  genAction = action;
  lastDone = null;
  // Show "busy" right away: the buttons lock and the user sees that the
  // request is on its way, even before the server answers.
  state.generating = true;
  render();
  showStatus(action === "continue" ? "Continuing… waiting for the model's first token."
    : action === "guided_retry" ? "Rewriting… waiting for the model's first token."
    : action === "end_scene" ? "Ending the scene… waiting for the model's first token."
    : action === "redo_summary" ? "Redoing the summary… waiting for the model's first token."
    : action === "scene_update" ? "Asking for updates… waiting for the model's first token."
    : action === "summarize" ? "Summarizing… waiting for the model's first token."
    : action === "pov_convert" ? "Converting the fields… waiting for the model's first token."
    : action === "pov_convert_card" ? "Converting a Lore entry… waiting for the model's first token."
    : action === "creator_propose" ? "Asking for the proposed changes… waiting for the model's first token."
    : "Sent… waiting for the model's first token.");
  waitingForFirstToken = true;
  const input = rr ? sentInput : action === "send" ? $("input").value : "";
  sentInput = input;
  // The direction box goes with Send and Retry (Retry: only when it holds
  // text; otherwise the server reuses the reply's own direction).
  const direction = rr ? sentDirection : action === "send" || action === "retry" ? directionText() : "";
  sentDirection = direction;
  runawayDismissed = false;
  let resp;
  const fail = async (msg) => {
    waitingForFirstToken = false;
    showStatus(msg, "error");
    try { state = await api("/api/state"); } catch { state.generating = false; }
    render();
  };
  try {
    await flushContext();
    await flushChat();
    await flushScripts();
    resp = await fetch(rr ? "/api/rerun" : "/api/generate", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify(rr ? { model: rr.model } : { action, input, direction, ...extra }),
    });
  } catch (e) { await fail(e.message); return; }
  if (!resp.ok) {
    const data = await resp.json().catch(() => ({}));
    await fail(data.error || `HTTP ${resp.status}`);
    return;
  }

  const reader = resp.body.getReader();
  const decoder = new TextDecoder();
  let buf = "";
  try {
    for (;;) {
      const { value, done } = await reader.read();
      if (done) break;
      buf += decoder.decode(value, { stream: true });
      let i;
      while ((i = buf.indexOf("\n\n")) >= 0) {
        const block = buf.slice(0, i);
        buf = buf.slice(i + 2);
        const data = block.split("\n").filter((l) => l.startsWith("data:")).map((l) => l.slice(5).trimStart()).join("\n");
        if (data) handleEvent(JSON.parse(data));
      }
    }
  } catch (e) {
    showStatus(`Connection to the app lost: ${e.message}`, "error");
  }
  endPending();
  state = await api("/api/state");
  render();
  loadInspector();
  await afterBusy(action, lastDone);
}

function handleEvent(ev) {
  if (ev.type === "done") lastDone = ev;
  if (ev.type === "retry_wait") {
    waitingForFirstToken = false;
    if (!ONE_OFF_RESTART[genAction]) showStatus("");
    showRetryWait(ev);
    return;
  }
  if (ev.type === "retry_sent") { retrySent(ev); return; }
  if (ev.type !== "heartbeat") stopRetryWait();
  if (endSceneJob && handleEndSceneEvent(ev)) return;
  if (suJob && handleSceneUpdateEvent(ev)) return;
  if (smJob && handleSummarizeEvent(ev)) return;
  if (pcJob && handleCardEvent(ev)) return;  // the card run (also inside the POV dialog)
  if (pvJob && handlePovEvent(ev)) return;
  if (crJob && handleCreatorEvent(ev)) return;
  switch (ev.type) {
    case "start":
      startPending(ev.input, ev.action === "continue" ? ev.base : null);
      updateSendLabel();
      if (ev.warnings && ev.warnings.length) { waitingForFirstToken = false; showStatus(ev.warnings.join(" · "), "warn"); }
      break;
    case "reasoning": case "content": case "reclassify":
      if (waitingForFirstToken) { waitingForFirstToken = false; showStatus(""); }
      applyEvent(ev);
      break;
    case "runaway":
      break;
    case "done": {
      waitingForFirstToken = false;
      showStatus("");
      state = ev.state;
      const said = [...(ev.script_messages || []).map((m) => `📜 ${m}`),
        ...(ev.card_notices || []).map((m) => `🗂 ${m}`),
        ...(ev.script_overlaps || []).map((m) => `⚠ ${m} (each change is listed in Scripts → Last run)`)];
      if (ev.status === "script_stop") {
        clearSentInput(sentInput);
        showStatus([ev.error, ...said].join("\n"), "warn");
      } else if (ev.status === "completed") {
        clearSentInput(sentInput);
        clearSentDirection(sentDirection);
        const notes = [...said, ...(ev.flags || [])];
        showStatus(notes.join(" · "), ev.flags && ev.flags.length ? "warn" : "");
      } else if (ev.status === "aborted") {
        showStatus(ev.state.pending_partial ? "" : "Aborted. Nothing was received.", "");
      } else if (ev.status === "reasoning_only") {
        showStatus(ev.flags && ev.flags.length ? ev.flags.join(" · ") : "", "warn");
      } else {
        showStatus(`${ev.status === "empty" ? "Empty reply" : "Error"}: ${ev.error}${/\.$/.test(ev.error || "") ? "" : "."}${ev.state.pending_partial || /nothing was sent/i.test(ev.error || "") ? "" : " The story was not changed."}`, "error");
      }
      break;
    }
  }
}

// ---------------------------------------------------------------------------
// The provider is busy (section 7, 2026-12-11): the server retries on its own
// and says so (retry_wait); the page shows the attempt, the time passed and
// the time to the next attempt, with Switch to <fallback> and Other model….
// When the window runs out (or retries are off), the user chooses.
// ---------------------------------------------------------------------------

let genAction = null;  // the action of the request that runs (or ran last)
let lastDone = null;  // its "done" event
let rerunNext = null;  // {model}: the next generate() posts /api/rerun
let afterAbort = null;  // {model}: Switch model during a wait, once the abort ended the request
let otherModelFor = null;  // {action, duringWait}: Other model… opened the model popover
let retryWait = null;  // {ev, at, text}: the retry line shown
let retryTimer = null;
// The one-off requests' dialogs: what sends them again (the server ignores
// their fields on a re-run), and where their status line is.
const ONE_OFF_RESTART = {
  end_scene: () => runEndScene(), redo_summary: () => runEndScene(), scene_update: () => runSceneUpdate(),
  summarize: () => startSummarize(), pov_convert: () => startPovConvert(), creator_propose: () => runCreatorPropose(),
  pov_convert_card: () => generate("pov_convert_card"),  // the same card again (/api/rerun); the run goes on after it
};
const ONE_OFF_PREFIX = { end_scene: "es", redo_summary: "es", scene_update: "su", summarize: "sm", pov_convert: "pv", creator_propose: "cr" };
const mmss = (s) => `${Math.floor(s / 60)}:${String(Math.floor(s % 60)).padStart(2, "0")}`;
const shortModel = (id) => (id || "").split("/").pop();

function showRetryWait(ev) {
  const oneOff = !!ONE_OFF_RESTART[genAction];
  const text = el("span", {});
  const buttons = [
    ev.fallback ? el("button", { title: `Abort this request and send it to ${ev.fallback}`,
      onclick: (e) => { e.stopPropagation(); switchDuringWait(ev.fallback); } }, `Switch to ${shortModel(ev.fallback)}`) : null,
    oneOff ? null : el("button", { title: "Abort this request and choose another model for it (and for this document)",
      // Not to the document: its click handler closes the popover this opens.
      onclick: (e) => { e.stopPropagation(); openOtherModel(genAction, true); } }, "Other model…"),
  ].filter(Boolean);
  const box = el("div", { class: "retry-wait" }, text, ...buttons);
  if (oneOff) $(`${ONE_OFF_PREFIX[genAction]}-progress-text`).replaceChildren(box);
  else if (live) { live.retryEl.hidden = false; live.retryEl.replaceChildren(...box.childNodes); }
  retryWait = { ev, at: Date.now(), text };
  tickRetryWait();
  if (!retryTimer) retryTimer = setInterval(tickRetryWait, 1000);
}
function tickRetryWait() {
  if (!retryWait) return;
  const { ev, at, text } = retryWait;
  const passed = (Date.now() - at) / 1000;
  const left = Math.max(0, Math.ceil(ev.next_in_s - passed));
  const what = ev.kind === "concurrency" ? "Concurrency limit reached" : `${shortModel(ev.model)} is busy (at capacity)`;
  text.textContent = `${what} — attempt ${ev.attempt} · ${mmss(ev.elapsed_s + passed)} · next in ${left >= 60 ? mmss(left) : `${left} s`}`;
  text.title = ev.message || "";
}
// The next attempt went out: the counter stops until it is refused again (a
// new retry_wait) or the reply starts (the line goes).
function retrySent(ev) {
  if (!retryWait) return;
  if (retryTimer) { clearInterval(retryTimer); retryTimer = null; }
  retryWait.text.textContent = `${shortModel(ev.model)}: attempt ${ev.attempt} sent… waiting for the model's first token`;
}
function stopRetryWait() {
  if (retryTimer) { clearInterval(retryTimer); retryTimer = null; }
  if (retryWait && live) { live.retryEl.hidden = true; live.retryEl.replaceChildren(); }
  retryWait = null;
}
function switchDuringWait(model) {
  afterAbort = { model };
  stopRequest();
}
// Other model…: the model popover with the field focused (recent models first);
// a model chosen there runs the request again. Closing it without one: Cancel.
function openOtherModel(action, duringWait) {
  otherModelFor = { action, duringWait };
  setModelPopover(true);
  setTimeout(() => { $("model").focus(); $("model").select(); }, 0);
}
async function otherModelChosen(id) {
  const o = otherModelFor;
  otherModelFor = null;
  if (!o || !id) return;
  setModelPopover(false);
  if (o.duringWait && state.generating) switchDuringWait(id);
  else await rerunFailed(o.action, id);
}
function rerunFailed(action, model = null) {
  rerunNext = { model };
  const restart = ONE_OFF_RESTART[action];
  return restart ? restart() : generate(action);
}
// After a request ended: a Switch chosen during a wait, or the choice when the
// provider stayed busy.
async function afterBusy(action, done) {
  const r = done && done.retry;
  if (afterAbort) {
    const { model } = afterAbort;
    afterAbort = null;
    if (r && done.status === "aborted") { await rerunFailed(action, model); return; }
  }
  if (done && done.cold && done.status === "error") { await afterCold(action, done.cold); return; }
  if (!r || done.status !== "error") return;
  if (action === "pov_convert_card") return;  // the card run marks it failed and goes on (2026-12-15)
  const head = r.exhausted
    ? `“${r.model}” is still busy after ${mmss(r.window_s)} (${r.attempts} attempt${r.attempts === 1 ? "" : "s"}).`
    : r.kind === "concurrency" ? "The provider's concurrency limit is reached."
    : `“${r.model}” is busy at the provider.`;
  if (r.one_off) {
    if (await ask(`${head} To use another model, change it with “Change for this request” in the dialog and send it again.`,
      { ok: "Keep retrying" })) await rerunFailed(action);
    return;
  }
  const more = r.fallback ? [{ label: `Switch to ${shortModel(r.fallback)}`, value: "switch" }] : [];
  const choice = await ask(head, { ok: "Keep retrying", alt: "Other model…", more });
  if (choice === true) await rerunFailed(action);
  else if (choice === "switch") await rerunFailed(action, r.fallback);
  else if (choice === "alt") openOtherModel(action, false);
}

// The provider has not loaded the model yet (section 7, 2026-12-18): say so in
// plain words; Try again sends the same request, or choose another model.
// Never retried on its own.
async function afterCold(action, c) {
  if (action === "pov_convert_card") return;  // the card run marks it failed and goes on
  if (c.one_off) {
    if (await ask(`${c.text} To use another model, change it with “Change for this request” in the dialog and send it again.`,
      { head: c.head, ok: "Try again" })) await rerunFailed(action);
    return;
  }
  const choice = await ask(c.text, { head: c.head, ok: "Try again", alt: "Choose another model…" });
  if (choice === true) await rerunFailed(action);
  else if (choice === "alt") openOtherModel(action, false);
}

// Send reads Abort while a request runs (2026-12-06): one button, same place.
const stopRequest = () => api("/api/abort", {}).catch((e) => showStatus(e.message, "error"));
$("send").addEventListener("click", () => (state.generating ? stopRequest() : generate("send")));
$("direction-toggle").addEventListener("click", () => setDirectionShown(!directionShown));
$("direction-input").addEventListener("input", () => { scheduleMeter(); updateRetryTitle(); updateSendLabel(); });
$("direction-input").addEventListener("keydown", (e) => {
  if (e.key === "Enter" && !e.shiftKey && !e.isComposing) {
    e.preventDefault();
    if (!$("send").disabled) generate("send");
  }
});
$("retry").addEventListener("click", () => generate("retry"));

// Guided Retry panel. The template textarea starts from the session template;
// an edited template is sent with the request (this request only) unless saved.
function renderGuidedTemplateState() {
  const gr = state.guided_retry, t = $("guided-template").value;
  $("guided-template-state").textContent =
    t === gr.template ? (t === gr.default_template ? "(built-in)" : "(your default)") : "(edited, used for this rewrite)";
}
function openGuided() {
  const gr = state.guided_retry;
  if (!$("guided-template").value) $("guided-template").value = gr.template;
  $("guided-panel").hidden = false;
  renderGuidedTemplateState();
  $("guided-critique").focus();
}
async function runGuided() {
  const critique = $("guided-critique").value;
  if (!critique.trim()) { showStatus("Describe what is wrong with the reply first.", "warn"); $("guided-critique").focus(); return; }
  const template = $("guided-template").value;
  const extra = { critique, notes: $("guided-notes").value };
  if (template !== state.guided_retry.template) extra.template = template;
  $("guided-panel").hidden = true;
  await generate("guided_retry", extra);
}
$("guided").addEventListener("click", () => ($("guided-panel").hidden ? openGuided() : ($("guided-panel").hidden = true)));
$("guided-cancel").addEventListener("click", () => { $("guided-panel").hidden = true; });
$("guided-go").addEventListener("click", runGuided);
for (const id of ["guided-critique", "guided-notes"]) {
  $(id).addEventListener("keydown", (e) => {
    if (e.key === "Enter" && e.ctrlKey) { e.preventDefault(); if (!$("guided-go").disabled) runGuided(); }
    if (e.key === "Escape") $("guided-panel").hidden = true;
  });
}
$("guided-template").addEventListener("input", renderGuidedTemplateState);
$("guided-save-default").addEventListener("click", async () => {
  try {
    state = await api("/api/guided_retry/template", { template: $("guided-template").value, save_default: true });
    render();
    showStatus("Revision template saved as default.");
  } catch (e) { showStatus(e.message, "error"); }
});
$("guided-reset").addEventListener("click", () => {
  $("guided-template").value = state.guided_retry.default_template;
  renderGuidedTemplateState();
});
$("continue-partial").addEventListener("click", async () => {
  const hadInput = state.pending_partial && state.pending_partial.input;
  await act("/api/partial", { keep: true });
  if (!state.pending_partial) clearSentInput(hadInput);
  if (state.continue && state.continue.available) generate("continue");
  else if (state.continue) showStatus(state.continue.reason, "warn");
});
$("undo").addEventListener("click", () => act("/api/undo"));
$("redo").addEventListener("click", () => act("/api/redo"));
$("keep-partial").addEventListener("click", async () => {
  const hadInput = state.pending_partial && state.pending_partial.input;
  await act("/api/partial", { keep: true });
  if (!state.pending_partial) clearSentInput(hadInput);
});
$("discard-partial").addEventListener("click", () => act("/api/partial", { keep: false }));
$("trim-runaway").addEventListener("click", () => act("/api/trim_runaway"));
$("dismiss-runaway").addEventListener("click", () => { runawayDismissed = true; render(); });

// Context meter: estimated prompt size of the next Send (including the text
// being typed) against the budget (context - max output - margin).
let meterTimer = null;
function renderMeter(m) {
  if (!m) return;
  const box = $("meter");
  const ratio = m.tokens != null && m.budget > 0 ? m.tokens / m.budget : 1;
  $("meter-fill").style.width = `${Math.min(100, Math.round(ratio * 100))}%`;
  box.classList.toggle("over", !!m.error);
  box.classList.toggle("warn", !m.error && (m.dropped > 0 || ratio > 0.9));
  $("meter-text").textContent = m.error ? "over budget"
    : `~${m.tokens.toLocaleString()} / ${m.budget.toLocaleString()}${m.dropped ? ` · ${m.dropped} turn(s) dropped` : ""}`;
  meterLines = [
    m.error,
    "Estimated prompt size of the next Send (chars / 3.5), including the text in the input box.",
    `Budget = context ${m.context_size} − max output ${m.max_output} − 5% safety margin.`,
    m.dropped ? `${m.dropped} of the oldest history turns would be dropped to fit (see Inspector after sending).` : "",
    m.summarize && m.summarize.summarized_turns
      ? `${m.summarize.summarized_turns} summarized turn(s) (~${m.summarize.summarized_tokens.toLocaleString()} tok): sent while there is room and left out first${m.summarize.summarized_dropped ? ` (${m.summarize.summarized_dropped} left out now)` : ""}; their summaries are sent with the opening summary.` : "",
  ].filter(Boolean);
  if (state && m.summarize !== undefined) { state.meter = m; renderSummarize(m.summarize); }
  else renderMeterButton(state && state.meter ? state.meter.summarize : null);
}
// Summarize… lives in the composer (2026-12-17, back from the meter); the meter
// opens the context breakdown, which links to Summarize… too.
let meterLines = [];
function summarizeState(sm) {
  const can = !!(state && sm && sm.available && !state.generating && state.model);
  const why = can ? "" : !sm ? "" : sm.reason || (state && state.generating ? "A request is running." : (state && !state.model ? "Choose a model first." : ""));
  return { can, why };
}
function renderMeterButton(sm) {
  $("meter").title = [...meterLines, "Click: what fills the context"].filter(Boolean).join("\n");
  const { can, why } = summarizeState(sm);
  for (const id of ["summarize-btn", "bd-summarize"]) {
    const b = $(id);
    b.hidden = !sm;
    b.disabled = !can;
    b.title = can ? "Ask the model to summarize the older turns (about half of those not summarized yet); you review the summary and any Plot Essentials or Lore changes. Summarized turns are still sent while there is room and are left out first when it runs out." : why;
  }
  if (!$("meter-popover").hidden) renderBreakdown();
}
$("summarize-btn").addEventListener("click", openSummarize);
$("bd-summarize").addEventListener("click", () => { setMeterPopover(false); openSummarize(); });
$("bd-inspector").addEventListener("click", () => { setMeterPopover(false); renderInspector(); $("inspector-dialog").showModal(); });

// The context breakdown (2026-12-17, §10.1): the meter's estimate by source,
// from the server's `breakdown` (no second estimator here).
function renderBreakdown() {
  const m = state && state.meter;
  const box = $("bd-rows");
  box.replaceChildren();
  $("bd-error").hidden = !(m && m.error);
  $("bd-error").textContent = m && m.error ? m.error : "";
  if (!m) return;
  $("bd-sub").textContent = m.tokens != null ? `~${m.tokens.toLocaleString()} of ${m.context_size.toLocaleString()} tokens, at the cursor` : "";
  const scale = Math.max(1, m.context_size || 1);
  const row = (label, tokens, note, cls) => {
    const bar = el("span", { class: "bd-bar" }, el("span", { class: "bd-fill" + (cls ? ` ${cls}` : "") }));
    bar.firstChild.style.width = `${Math.min(100, (tokens / scale) * 100)}%`;
    box.append(el("div", { class: "bd-row" },
      el("span", { class: "bd-label" }, label, note ? el("span", { class: "muted" }, ` · ${note}`) : ""),
      bar, el("span", { class: "bd-tok" }, `${tokens.toLocaleString()} tok`)));
  };
  const head = (text) => box.append(el("div", { class: "bd-group" }, text));
  const b = m.breakdown;
  if (b) {
    head("System");
    for (const r of b.system) row(r.label, r.tokens, r.key === "lore" ? `${r.count} triggered now` : "");
    if (b.other > 0) row("Template and formatting", b.other, "role tags, nudges");
    const t = b.turns;
    const sm = m.summarize;
    head("Turns");
    const rows = [
      ["Turns sent", t.unsummarized.tokens, `${t.unsummarized.count} not summarized`],
      ...(t.summarized.count || (sm && sm.summarized_turns) ? [["Summarized turns still sent", t.summarized.tokens, `${t.summarized.count}; dropped first when room runs out`]] : []),
      ...(t.previous_scene.count ? [["Previous scene's last turns", t.previous_scene.tokens, `${t.previous_scene.count}`]] : []),
    ].sort((a, c) => c[1] - a[1]);
    for (const [label, tokens, note] of rows) row(label, tokens, note);
    row("Turns left out now", 0, `${t.dropped}${t.dropped_summarized ? ` (${t.dropped_summarized} summarized)` : ""}`);
  }
  head("Room");
  row("Max output reserved", m.max_output, "for the reply", "room");
  const margin = Math.max(0, m.context_size - m.max_output - m.budget);
  if (margin) row("Safety margin", margin, "5%", "room");
  if (m.tokens != null) row("Room left", Math.max(0, m.budget - m.tokens), "before turns are left out", "room");
}
function setMeterPopover(open) {
  $("meter-popover").hidden = !open;
  $("meter").setAttribute("aria-expanded", open ? "true" : "false");
  if (open) renderBreakdown();
}
$("meter").addEventListener("click", (e) => { e.stopPropagation(); setMeterPopover($("meter-popover").hidden); });
document.addEventListener("click", (e) => {
  if (!$("meter-popover").hidden && !$("meter-anchor").contains(e.target)) setMeterPopover(false);
});
document.addEventListener("keydown", (e) => {
  if (e.key === "Escape" && !$("meter-popover").hidden && !document.querySelector("dialog[open]")) {
    setMeterPopover(false);
    $("meter").focus();
  }
});
// ---------------------------------------------------------------------------
// Story summary: summarized turns and "Summarize older turns" (2026-11-27)
// ---------------------------------------------------------------------------

const shownSummaries = new Set();  // summary node ids whose turns are shown (greyed)
let summaryEditing = null;  // the summary node id being edited in place
let summaryDraft = "";
const docGuard = () => (state.view === "chronicle" ? state.chronicle.guard : state.tale.guard);

// The story: summarized turns collapse into one block at the place of their summary.
function storyItems() {
  const turns = shownTurns();
  const sums = preview ? preview.summaries : state.summaries;
  const last = turns.length - 1;
  if (!sums || !sums.ranges.length) return turns.map((t, i) => renderTurn(t, i === last));
  const byNode = Object.fromEntries(sums.ranges.map((r) => [r.node, r]));
  const out = [];
  turns.forEach((t, i) => {
    const owner = sums.covered[t.id];
    if (!owner || shownSummaries.has(owner)) {
      const box = renderTurn(t, i === last);
      if (owner) { box.classList.add("summarized"); box.title = "Summarized: sent while there is room, left out first (its summary is always sent)"; }
      out.push(box);
    }
    if (byNode[t.id]) out.push(renderSummaryBlock(byNode[t.id]));
  });
  return out;
}

function renderSummaryBlock(r) {
  const shown = shownSummaries.has(r.node);
  const head = el("div", { class: "turn-head" },
    el("span", { class: "role" }, `T${r.from}–T${r.to} summarized`),
    el("span", { class: "muted" }, "the summary is sent with the ",
      el("a", { href: "#", title: "Open the Opening summary in the side panel (this path's summaries are listed under it)",
        onclick: (e) => { e.preventDefault(); setSideHidden(false); showSection(inChronicle() ? "scene" : "context", "summary"); } }, "Opening summary"),
      "; these turns are sent while there is room, and left out first"),
    el("span", { class: "spacer" }));
  if (!state.generating) {
    head.append(el("span", { class: "tools" },
      el("button", { title: shown ? "Collapse the summarized turns" : "Show the summarized turns (greyed; you can still edit them)",
        onclick: () => { if (shown) shownSummaries.delete(r.node); else shownSummaries.add(r.node); render(); } },
        shown ? "Hide turns" : "Show turns"),
      preview ? null : el("button", { onclick: () => { summaryEditing = r.node; summaryDraft = r.text; render(); } }, "Edit"),
      preview ? null : el("button", { class: "danger", disabled: !!r.fixed, title: r.fixed || r.branches
        ? "Another branch or a later summary depends on this one: a new branch is made without it, and this one stays as it is"
        : "Delete this summary (its turns stay; they are no longer left out first)", onclick: () => removeSummary(r) },
        "Remove summary")));
  }
  const box = el("div", { class: "turn summary-block", "data-summary": r.node }, head);
  if (summaryEditing === r.node) {
    const ta = el("textarea", { class: "turn-edit" });
    ta.value = summaryDraft;
    ta.addEventListener("input", () => { summaryDraft = ta.value; });
    const save = async () => {
      try { state = await api("/api/summary/edit", { node: r.node, text: ta.value, guard: docGuard() }); }
      catch (e) { showStatus(`Summary not saved: ${e.message}`, "error"); return; }
      summaryEditing = null;
      showStatus("");
      render();
    };
    box.append(ta, el("div", { class: "edit-actions" },
      el("button", { class: "primary", onclick: save }, "Save"),
      el("button", { onclick: () => { summaryEditing = null; render(); } }, "Cancel")));
    setTimeout(() => { if (document.activeElement !== ta) ta.focus(); }, 0);
  } else {
    box.append(el("div", { class: "content" }, r.text));
  }
  if (r.wi_edits && r.wi_edits.length) {
    box.append(el("details", { class: "reasoning" }, el("summary", {}, `Lore edits made with it (${r.wi_edits.length})`),
      el("pre", {}, r.wi_edits.map((e) => `${e.title || "Untitled"} (${e.kind})`).join("\n"))));
  }
  if (r.plot_essentials != null) {
    box.append(el("details", { class: "reasoning" }, el("summary", {}, "Plot Essentials changed with it"),
      el("pre", {}, r.plot_essentials)));
  }
  return box;
}

async function removeSummary(r) {
  const how = r.branches
    ? " Another branch goes through these turns or a later summary builds on this one, so the turns from here to the end are copied into a new branch without it; this branch stays as it is."
    : "";
  const changes = (r.wi_edits && r.wi_edits.length) || r.plot_essentials != null;
  const what = !changes ? ""
    : r.layer ? " The Lore and Plot Essentials changes made with it go with it."
    : " Its Lore and Plot Essentials changes were made before they followed the story's path: they stay.";
  if (!await ask(`Remove the summary of T${r.from}–T${r.to}?${how}${what}`,
    { ok: r.branches ? "New branch without it" : "Remove", danger: !r.branches })) return;
  let res;
  try {
    res = await api("/api/summary/remove", { node: r.node, guard: docGuard() });
  } catch (e) { showStatus(e.message, "error"); return; }
  state = res.state;
  shownSummaries.delete(r.node);
  render();
  showStatus(res.branch ? `New branch “${res.branch}”: the same turns without that summary. The previous branch keeps it.` : "Summary removed.");
}

// The banner above the input, and Summarize… (the composer, the breakdown).
function renderSummarize(sm) {
  const gen = state.generating;
  renderMeterButton(sm);
  const show = !!sm && sm.offer && !gen;
  $("summarize-bar").hidden = !show;
  if (show) {
    $("summarize-bar-text").textContent = !sm.dropping && sm.room != null && sm.room >= 0
      ? `The context is nearly full (about ${sm.room.toLocaleString()} tokens left before turns that are not summarized are left out).`
      : "The context is full: turns that are not summarized are being left out of what is sent.";
  }
  for (const hint of [$("ctx-summaries"), $("sc-summaries")]) {
    const ranges = state.summaries ? state.summaries.ranges : [];
    const n = ranges.length;
    hint.textContent = !state.summaries ? ""
      : n ? `${n} summar${n === 1 ? "y" : "ies"} on this path follow${n === 1 ? "s" : ""} it: ${ranges.map((r) => `T${r.from}–T${r.to}`).join(", ")} (edit them in the story).`
      : "Summaries made with Summarize… will be listed here (kept per branch).";
  }
}

let smJob = null;  // {mode: "pick" | "progress" | "form" | "error", text, result}
let smEdits = [];
let smNotes = [];  // the model's loose notes: {text, title, content, to: "summary" | "plot_essentials" | "card" | "drop"}

// The proposed Plot Essentials: editable, with the diff against the current text.
function fillSummarizePE(pe) {
  const has = pe.proposed != null;
  $("sm-pe-box").hidden = !has;
  if (!has) return;
  $("sm-pe").value = pe.proposed;
  $("sm-pe-on").checked = true;
  const diff = () => renderDiff($("sm-pe-diff"), pe.current || "", $("sm-pe").value);
  $("sm-pe").oninput = diff;
  diff();
}

// One loose note with where it goes; a new card shows its title and text.
function noteRow(n) {
  const where = el("select", {},
    el("option", { value: "summary" }, "→ Summary"),
    el("option", { value: "plot_essentials" }, "→ Plot Essentials"),
    el("option", { value: "card" }, "→ New card"),
    el("option", { value: "drop" }, "Drop"));
  where.value = n.to;
  const title = el("input", { spellcheck: "false", placeholder: "card title (also its key)" });
  title.value = n.title;
  const content = el("textarea", { rows: 3 });
  content.value = n.content;
  const card = el("div", { class: "row" }, title, content);
  const text = el("div", { class: "note-text" }, n.text);
  const sync = () => {
    n.to = where.value; n.title = title.value; n.content = content.value;
    card.hidden = n.to !== "card";
    text.hidden = n.to === "card";
    text.classList.toggle("muted", n.to === "drop");
  };
  where.addEventListener("change", sync);
  title.addEventListener("input", sync);
  content.addEventListener("input", sync);
  sync();
  return el("div", { class: "wi-edit" }, el("div", { class: "row" }, where, text), card);
}
let smRange = null;

function summarizeMode(mode) {
  smJob.mode = mode;
  $("sm-progress").hidden = mode === "pick" || mode === "form";
  $("sm-form").hidden = mode !== "form";
  $("sm-start").hidden = mode !== "pick";
  $("sm-accept").hidden = mode !== "form";
  $("sm-retry").hidden = mode !== "form" && mode !== "error";
  $("sm-cancel").textContent = mode === "progress" ? "Stop" : "Cancel";
  $("sm-end").disabled = mode === "progress";
  renderRun("sm", mode === "progress");
}

function summarizeRangeText() {
  if (!smRange) return;
  const end = smRange.turns.findIndex((r) => r.id === $("sm-end").value);
  const rows = smRange.turns.slice(0, end + 1);
  const tok = rows.reduce((a, r) => a + r.tokens, 0);
  $("sm-range-text").textContent = `${rows.length} turns, ~${tok.toLocaleString()} of the ~${smRange.sent_tokens.toLocaleString()} tokens of turns not summarized yet`;
}

function fillSummarizeRange(info) {
  smRange = info;
  let run = 0;
  const opts = [];
  for (const r of info.turns) {
    run += r.tokens;
    if (r.allowed) opts.push(el("option", { value: r.id }, `T${r.n} (${r.role === "user" ? "your turn" : "model"}) · ~${run.toLocaleString()} tok`));
  }
  $("sm-from").textContent = info.turns.length ? `T${info.turns[0].n}` : "";
  $("sm-end").replaceChildren(...opts);
  $("sm-end").value = info.last;
  summarizeRangeText();
}

async function openSummarize() {
  if (state.generating) return;
  await flushContext();
  let info;
  try { info = await api("/api/summarize/range", {}); } catch (e) { showStatus(e.message, "error"); return; }
  if (!info.available) { showStatus(info.reason, "warn"); return; }
  smJob = { mode: "pick", text: "" };
  await loadRun("sm", "summarize", false);
  fillSummarizeRange(info);
  $("sm-where").textContent = state.view === "chronicle" ? `· “${state.chronicle.scene.title}”` : `· “${state.title || "Untitled"}”`;
  summarizeMode("pick");
  $("summarize-dialog").showModal();
}

async function startSummarize() {
  if (!smJob || state.generating) return;
  smJob.text = "";
  smJob.thought = 0;
  smJob.result = null;
  $("sm-progress-text").textContent = "Asking the model for a summary and Lore changes…";
  followBox($("sm-stream")).textContent = "";
  $("sm-limit").textContent = "";
  $("sm-reasoning-box").hidden = true;
  summarizeMode("progress");
  await generate("summarize", { node_id: $("sm-end").value, run: runOverride("sm") });
  if (smJob && smJob.mode === "progress") {  // refused before it started (the reason is in the status line)
    $("sm-progress-text").textContent = `${$("status").textContent || "The request failed."} Nothing was changed.`;
    summarizeMode("error");
  }
}

function handleSummarizeEvent(ev) {
  if (ev.type === "start") {
    if (ev.action !== "summarize") return false;
    if (ev.warnings && ev.warnings.length) $("sm-progress-text").textContent = ev.warnings.join(" · ");
    $("sm-limit").textContent = outputLimitLine(ev.output_limit);
    return true;
  }
  if (ev.type === "reasoning" || ev.type === "content") {
    waitingForFirstToken = false;
    showStatus("");
    if (ev.type === "content") { smJob.text += ev.text; setFollowed($("sm-stream"), smJob.text); }
    else $("sm-progress-text").textContent = thinkingProgress(smJob, ev.text);
    return true;
  }
  if (ev.type === "done") {
    waitingForFirstToken = false;
    showStatus("");
    state = ev.state;
    showTaskNotes(ev, "sm");
    const r = ev.summarize;
    if (r) {
      smJob.result = r;
      $("sm-summary").value = r.summary;
      smEdits = (r.wi_edits || []).map((e) => ({ ...e, on: true }));
      $("sm-edits").replaceChildren(...(smEdits.length ? smEdits.map(wiEditRow) : [el("div", { class: "muted" }, "No card edits.")]));
      fillSummarizePE(r.plot_essentials || {});
      smNotes = (r.notes || []).map((n) => ({ ...n, to: "summary" }));
      $("sm-notes-box").hidden = !smNotes.length;
      $("sm-notes").replaceChildren(...smNotes.map(noteRow));
      const notes = [];
      if (ev.output_note) notes.push(ev.output_note);
      if (r.left_out) notes.push(`The turns did not all fit the context: ${r.left_out} of the earliest were left out of this request, so the summary may miss them. Choose a shorter range and Retry.`);
      if (r.wi_trimmed) notes.push("Not all Lore cards fit the context: the model saw only the cards these turns mention.");
      $("sm-note").hidden = !notes.length;
      $("sm-note").textContent = notes.join(" ");
      summarizeMode("form");
      if (!$("summarize-dialog").open) $("summarize-dialog").showModal();
      $("sm-summary").focus();
    } else {
      $("sm-progress-text").textContent = ev.status === "aborted" ? "Aborted. Nothing was changed."
        : ev.status === "empty" ? ev.error || "Empty reply. Nothing was changed."
        : `Error: ${ev.error || "no result"}. Nothing was changed.`;
      summarizeMode("error");
    }
    return true;
  }
  return ev.type === "heartbeat" || ev.type === "reclassify" || ev.type === "runaway";
}

$("summarize-offer").addEventListener("click", openSummarize);
$("summarize-dismiss").addEventListener("click", () => act("/api/summarize/dismiss", {}));
$("sm-end").addEventListener("change", () => {
  summarizeRangeText();
  if (smJob && (smJob.mode === "form" || smJob.mode === "error")) summarizeMode("pick");  // another range: ask again
});
$("sm-start").addEventListener("click", startSummarize);
$("sm-retry").addEventListener("click", startSummarize);
$("sm-cancel").addEventListener("click", () => {
  if (smJob && smJob.mode === "progress") stopRequest();
  else $("summarize-dialog").close();
});
$("summarize-dialog").addEventListener("close", () => { if (!state.generating) smJob = null; });
$("sm-accept").addEventListener("click", async () => {
  if (!smJob || !smJob.result) return;
  const r = smJob.result;
  // The loose notes go where the user routed them (2026-11-27).
  const to = (where) => smNotes.filter((n) => n.to === where);
  const summary = [$("sm-summary").value.trim(), ...to("summary").map((n) => n.text.trim())].filter(Boolean).join("\n\n");
  const edits = [...checkedEdits(smEdits), ...to("card").map((n) => ({
    kind: "new", title: n.title.trim(), keys: n.title.trim() ? [n.title.trim()] : [], content: n.content.trim(), card_id: null }))];
  const pe = r.plot_essentials || {};
  let plotEssentials = pe.proposed != null && $("sm-pe-on").checked ? $("sm-pe").value : null;
  const peNotes = to("plot_essentials").map((n) => n.text.trim());
  if (peNotes.length) plotEssentials = [(plotEssentials ?? pe.current ?? "").trim(), ...peNotes].filter(Boolean).join("\n\n");
  try {
    await flushContext();
    state = await api("/api/summarize/accept", { first: r.first, last: r.last, summary, wi_edits: edits,
      plot_essentials: plotEssentials, guard: docGuard() });
  } catch (e) { showStatus(e.message, "error"); return; }
  smJob = null;
  $("summarize-dialog").close();
  if (edits.length || plotEssentials !== null) ctxRev = null;  // the context changed on the server: reload it
  render();
  const changed = edits.length + (plotEssentials !== null ? 1 : 0);
  showStatus(`The turns up to T${(r.range.turns.find((x) => x.id === r.last) || {}).n ?? "?"} are summarized. They are still sent while there is room and are the first left out when the context fills up.${changed ? ` Its ${changed} change${changed === 1 ? "" : "s"} to Plot Essentials / Lore appl${changed === 1 ? "ies" : "y"} from that turn on, on this path (Undo or another branch before it does not have ${changed === 1 ? "it" : "them"}).` : ""}`);
});

function scheduleMeter() {
  clearTimeout(meterTimer);
  meterTimer = setTimeout(async () => {
    try { renderMeter(await api("/api/meter", { input: $("input").value, direction: directionText() })); } catch { /* best-effort */ }
  }, 400);
}
$("input").addEventListener("input", () => { scheduleMeter(); updateSendLabel(); });

// AI Dungeon convention: with an empty box the button continues the story.
function updateSendLabel() {
  $("input").parentElement.setEmphasis?.(storyLike());
  const send = $("send"), running = !!(state && state.generating);
  send.classList.toggle("primary", !running);
  send.classList.toggle("danger", running);
  if (running) {  // Enter in the input never aborts: only a click on the button
    send.textContent = "Abort";
    send.title = "Stop the request (what arrived so far can be kept or discarded)";
    send.disabled = false;
    return;
  }
  const typed = $("input").value.trim() !== "";
  if (chatLike()) {
    const last = state.turns[state.turns.length - 1];
    const canReply = last && last.role === "user";
    $("send").textContent = "Send";
    $("send").disabled = state.generating || !state.model || (!typed && !canReply);
    $("send").title = typed ? "Send your message (Enter)" : canReply ? "Generate the reply to your last message" : "Type a message first";
    $("input").placeholder = inChronicle() ? "Talk about this scene with the model. Enter to send, Shift+Enter for a new line."
      : "Message the assistant. Enter to send, Shift+Enter for a new line.";
    return;
  }
  $("input").placeholder = "Your turn. Enter to send, Shift+Enter for a new line. Empty = let the model continue.";
  $("send").textContent = typed ? "Send" : state && state.turns.length ? "Continue" : "Begin";
  const guided = directionText() ? ", following the direction" : "";
  $("send").title = typed ? `Add your turn and let the model reply${guided} (Enter)`
    : state && state.turns.length ? `Let the model continue the story with a new turn${guided} (Enter on an empty box)`
    : `Let the model begin the story${guided} (Enter on an empty box)`;
}

$("input").addEventListener("keydown", (e) => {
  if (e.key === "Enter" && !e.shiftKey && !e.isComposing) {
    e.preventDefault();
    if (!$("send").disabled) generate("send");
  }
});

// Both side panels are hideable, remembered per browser (2026-12-06): the left one
// (tales / chronicles / chats) and the right one (Tale details, Chronicle details,
// chat settings). The tooltips name the view (2026-12-15).
function sideLabel() {
  const view = state ? state.view : "story";
  const hidden = document.body.classList.contains("side-hidden");
  const label = view === "chat" ? `${hidden ? "Show" : "Hide"} the chat settings (Ctrl+])`
    : `${hidden ? "Show" : "Hide"} ${view === "chronicle" ? "Chronicle" : "Tale"} details (Ctrl+])`;
  $("side-toggle").title = label;
  $("side-toggle").setAttribute("aria-label", label);
  $("side-toggle").setAttribute("aria-pressed", hidden ? "false" : "true");
  navLabel();
}
function navLabel() {
  const view = state ? state.view : "story";
  const hidden = document.body.classList.contains("nav-hidden");
  const label = `${hidden ? "Show" : "Hide"} ${{ chat: "Chat", chronicle: "Chronicle" }[view] || "Tale"} selection panel (Ctrl+[)`;
  $("nav-toggle").title = label;
  $("nav-toggle").setAttribute("aria-label", label);
  $("nav-toggle").setAttribute("aria-pressed", hidden ? "false" : "true");
}
function setSideHidden(hidden) {
  document.body.classList.toggle("side-hidden", hidden);
  sideLabel();
  try { localStorage.setItem("sideHidden", hidden ? "1" : "0"); } catch { /* storage unavailable */ }
}
function setNavHidden(hidden) {
  document.body.classList.toggle("nav-hidden", hidden);
  navLabel();
  try { localStorage.setItem("navHidden", hidden ? "1" : "0"); } catch { /* storage unavailable */ }
}
const toggleSide = () => setSideHidden(!document.body.classList.contains("side-hidden"));
const toggleNav = () => setNavHidden(!document.body.classList.contains("nav-hidden"));
$("side-toggle").addEventListener("click", toggleSide);
$("nav-toggle").addEventListener("click", toggleNav);
try { setSideHidden(localStorage.getItem("sideHidden") === "1"); } catch { setSideHidden(false); }
try { setNavHidden(localStorage.getItem("navHidden") === "1"); } catch { setNavHidden(false); }

document.addEventListener("keydown", (e) => {
  // Ctrl+[ / Ctrl+]: by the physical key (brackets need AltGr on some layouts), Ctrl
  // on every platform (Cmd+[ is Back on macOS). Works in text fields too.
  if (e.ctrlKey && !e.metaKey && !e.altKey && (e.code === "BracketLeft" || e.code === "BracketRight")) {
    e.preventDefault();
    if (e.code === "BracketLeft") toggleNav(); else toggleSide();
    return;
  }
  const t = e.target;
  const inField = t instanceof HTMLInputElement || t instanceof HTMLTextAreaElement || t instanceof HTMLSelectElement || t.isContentEditable;
  if (inField || !(e.ctrlKey || e.metaKey)) return;
  const k = e.key.toLowerCase();
  if (k === "z" && !e.shiftKey && !$("undo").disabled) { e.preventDefault(); act("/api/undo"); }
  else if ((k === "y" || (k === "z" && e.shiftKey)) && !$("redo").disabled) { e.preventDefault(); act("/api/redo"); }
});

// ---------------------------------------------------------------------------
// Tale: title, new / open / save
// ---------------------------------------------------------------------------

function renderTaleBar() {
  const a = state.tale;
  if (document.activeElement !== $("title")) $("title").value = state.title;
  document.title = state.title ? `${state.title} · Tale Buffet` : "Tale Buffet";
  const fs = $("file-status");
  fs.title = "";
  if (!a.storage) fs.textContent = "no storage";
  else if (!a.name) fs.textContent = a.autosave ? "new · saved with the first change" : "not saved yet";
  else fs.textContent = a.dirty ? `${a.name}.json · unsaved changes` : "saved";
  if (a.name) fs.title = `${a.name}.json (named after the title)`;
  if (a.save_error) { fs.textContent += " · autosave failed"; fs.title = a.save_error; }
  fs.classList.toggle("unsaved", a.dirty);
  const busy = state.generating;
  // Every change is saved automatically; the button only shows when that failed.
  $("tale-save").hidden = !(a.storage && (a.save_error || (a.name && a.dirty)));
  $("tale-duplicate").disabled = !a.storage || busy;
  $("tale-convert").disabled = !state.chronicle.storage || busy;
}

async function confirmDiscard(what) {
  if (!state.tale.dirty) return true;
  const never = state.tale.name ? "" : " and was never saved";
  return ask(`The current tale has unsaved changes${never}. ${what} anyway?`, { ok: "Continue", danger: true });
}

// Retry save: saving is automatic; this button only shows after it failed.
async function saveTale() {
  await flushContext();
  try { state = await api("/api/tale/save", {}); }
  catch (e) { showStatus(e.message, "error"); return; }
  showStatus(`Saved as ${state.tale.name}.json`);
  render();
}

// Save a JSON file: the system save dialog where the browser offers one (VS
// Code's browser does not), else a download. Returns where it went ("" when
// cancelled).
async function saveJsonFile(data, filename, description) {
  const text = JSON.stringify(data, null, 2) + "\n";
  if (window.showSaveFilePicker) {
    try {
      const handle = await window.showSaveFilePicker({ suggestedName: filename, types: [{ description, accept: { "application/json": [".json"] } }] });
      const w = await handle.createWritable();
      await w.write(text);
      await w.close();
      return handle.name;
    } catch (e) {
      if (e.name === "AbortError") return "";  // cancelled in the dialog
      // otherwise (not allowed here): fall back to a download
    }
  }
  const a = el("a", { href: URL.createObjectURL(new Blob([text], { type: "application/json" })), download: filename });
  document.body.append(a);
  a.click();
  a.remove();
  setTimeout(() => URL.revokeObjectURL(a.href), 1000);
  return `${filename} (your browser's download folder)`;
}

// Export › Tale Buffet file. Import… opens it again.
async function exportTale() {
  await flushContext();
  let r;
  try { r = await api("/api/tale/export"); } catch (e) { showStatus(e.message, "error"); return; }
  const pkgWarn = r.warnings && r.warnings.length ? ` ⚠ ${r.warnings.join("; ")}.` : "";
  const where = await saveJsonFile(r.data, `${r.name}.json`, "Tale Buffet tale");
  if (where) showStatus(`Exported as ${where}. Import… opens it again.${pkgWarn}`, pkgWarn ? "warn" : "");
}

// Export to other platforms (section 15): a KoboldAI Lite save (tales) or
// AI Dungeon story cards (tales, a chronicle's open scene). The dialog shows
// what is left out before saving; nothing in the tale changes.
let pfKind = null;  // "lite" | "cards" | "chronicle-cards"
let pfResult = null;
const PF_ABOUT = {
  lite: "The current path of the story (the turns from the start to the current one, as shown), Memory (Plot Essentials and the Story summary), the Author's Note and the enabled Lore cards (as Lite's World Info), as a save to open in KoboldAI Lite. Player turns keep their role through Lite's instruct tags.",
  cards: "The enabled Lore cards at the current turn, as a file to import into an AI Dungeon scenario (Story Cards › Import).",
  "chronicle-cards": "The enabled Lore cards of this scene at its current turn, as a file to import into an AI Dungeon scenario (Story Cards › Import).",
};
async function loadPlatformExport() {
  const lite = pfKind === "lite";
  const url = lite ? "/api/tale/export_lite" : pfKind === "cards" ? "/api/tale/export_story_cards" : "/api/chronicle/export_story_cards";
  const body = lite ? { instructions: $("pf-instr").checked ? "system" : "omit" } : { script_cards: $("pf-script").checked };
  try { pfResult = await api(url, body); }
  catch (e) { pfResult = null; $("pf-info").textContent = e.message; $("pf-save").disabled = true; return; }
  const list = $("pf-warnings");
  list.replaceChildren(...pfResult.warnings.map((w) => el("li", {}, w)));
  $("pf-warn-head").hidden = !pfResult.warnings.length;
  $("pf-script-box").hidden = lite || !pfResult.script_cards;
  $("pf-info").textContent = lite
    ? `${pfResult.turns} turn${pfResult.turns === 1 ? "" : "s"}, ${pfResult.cards} card${pfResult.cards === 1 ? "" : "s"} · ${pfResult.filename}`
    : `${pfResult.cards} card${pfResult.cards === 1 ? "" : "s"} · ${pfResult.filename}`;
  $("pf-save").disabled = false;
}
async function openPlatformExport(kind) {
  await flushContext();
  if (kind === "chronicle-cards") await flushChronicle();
  pfKind = kind;
  $("pf-title").textContent = kind === "lite" ? "Export as a KoboldAI Lite save" : kind === "cards" ? "Export as AI Dungeon story cards" : "Export this scene as AI Dungeon story cards";
  $("pf-about").textContent = PF_ABOUT[kind];
  $("pf-instr-box").hidden = kind !== "lite";
  $("pf-instr").checked = false;
  $("pf-script").checked = false;
  $("pf-script-box").hidden = true;
  $("pf-warnings").replaceChildren();
  $("pf-info").textContent = "";
  $("pf-save").disabled = true;
  $("platform-dialog").showModal();
  await loadPlatformExport();
}
$("pf-instr").addEventListener("change", loadPlatformExport);
$("pf-script").addEventListener("change", loadPlatformExport);
$("pf-save").addEventListener("click", async () => {
  if (!pfResult) return;
  const where = await saveJsonFile(pfResult.data, pfResult.filename, pfKind === "lite" ? "KoboldAI Lite save" : "AI Dungeon story cards");
  if (!where) return;
  $("platform-dialog").close();
  showStatus(pfKind === "lite" ? `Exported as ${where}: open it in KoboldAI Lite (Load).` : `Exported as ${where}: import it in AI Dungeon (Story Cards › Import).`);
});

// ---- read-only documents: a file of a newer format version (SPEC section 4.5) ----

const DUPLICATE_WARNING = "The copy is saved in this version's format: anything this version does not know " +
  "(fields added by the newer Tale Buffet) is left out of it. The original file stays as it is.";

function readOnlyNote() {
  if (!state) return null;
  if (state.view === "chat") return state.chat.read_only;
  if (state.view === "chronicle") return state.chronicle.read_only;
  return state.tale.read_only;
}

async function warnReadOnlyCopy(note) {
  return !note || await ask(DUPLICATE_WARNING, { ok: "Make the copy" });
}

$("read-only-duplicate").addEventListener("click", async () => {
  if (state.view === "chat") {
    if (!(await warnReadOnlyCopy(state.chat.read_only))) return;
    await act("/api/chat/duplicate", {});
    if (!state.chat.read_only) showStatus("Made a copy of the chat in this version's format: it is open now.");
  } else if (state.view === "chronicle") $("chronicle-duplicate").click();
  else duplicateTale();
});

async function duplicateTale() {
  if (!(await warnReadOnlyCopy(state.tale.read_only))) return;
  await flushContext();
  const title = await ask("Title of the copy (it opens after it is made; the original stays as it is):", { input: `${state.title || "Untitled"} (copy)`, ok: "Duplicate" });
  if (!title || !title.trim()) return;
  const before = state.title, name = state.tale.name;
  await act("/api/tale/duplicate", { title: title.trim() });
  if (state.tale.name !== name) showStatus(`Made a copy: “${state.title}” is open now; “${before}” is unchanged.`);
}

$("title").addEventListener("change", (e) => act("/api/title", { title: e.target.value, guard: state.tale.guard }));
$("title").addEventListener("keydown", (e) => { if (e.key === "Enter") e.target.blur(); });
$("tale-save").addEventListener("click", () => saveTale());
wireMenu("tale-doc-more", "tale-doc-menu", { file: exportTale, lite: () => openPlatformExport("lite"), cards: () => openPlatformExport("cards") });
$("tale-duplicate").addEventListener("click", duplicateTale);
// ---------------------------------------------------------------------------
// Story view: left panel with the tales and the branches
// ---------------------------------------------------------------------------

async function openTale(name) {
  if (!(await confirmSwitchWhileBusy())) return;
  await flushContext();
  if (!(await confirmDiscard(`Open "${name}"`))) return;
  await act("/api/tale/open", { name });
  if (state.tale.open_note) showStatus(state.tale.open_note, "warn");
  record = null;
  renderInspector();
}

// Redraws a left panel list (tales, chronicles, chats): when the open item was in
// view, it stays in view after a re-sort moved it (2026-12-15).
function replaceNavList(list, parts) {
  const inView = (node) => {
    if (!node) return false;
    const box = (list.closest(".nav-list, #chat-list") || list).getBoundingClientRect(), r = node.getBoundingClientRect();
    return r.bottom > box.top && r.top < box.bottom;
  };
  const was = inView(list.querySelector(".active"));
  list.replaceChildren(...parts);
  const now = list.querySelector(".active");
  if (was && now && !inView(now)) now.scrollIntoView({ block: "nearest" });
}

let taleListKey = null;
async function loadTaleList() {
  let data;
  try { data = await api("/api/tales"); } catch (e) { $("tale-list").replaceChildren(el("div", { class: "muted" }, e.message)); return; }
  const item = (a) => el("div", {
      class: `nav-item${a.name === data.current ? " active" : ""}`,
      title: a.error || `${a.title || a.name}
${a.name}.json · changed ${a.modified.slice(0, 16).replace("T", " ")}`,
      onclick: () => { if (a.name !== data.current && !a.error) openTale(a.name); },
    },
    el("div", { class: "nav-main" },
      el("div", { class: "nav-name" }, a.title || a.name),
      el("div", { class: "muted" }, a.error ? "unreadable"
        : `${a.title && a.title !== a.name ? `${a.name}.json · ` : ""}${a.modified.slice(0, 16).replace("T", " ")}`)),
    el("button", { class: "danger", title: `Delete the file ${a.name}.json`, onclick: async (e) => {
      e.stopPropagation();
      const open = a.name === data.current;
      const then = open ? " It is the open tale: another one opens in its place (or a new, empty one)." : "";
      if (!(await ask(`Delete “${a.title || a.name}” (${a.name}.json)? This cannot be undone.${then}`, { ok: "Delete", danger: true }))) return;
      await act("/api/tale/delete", { name: a.name });
      taleListKey = null;
      if (open) { ctxRev = null; record = null; renderInspector(); }
      render();
    } }, "✕"));
  const parts = [];
  if (!data.current) {  // the open tale has no file yet
    parts.push(el("div", { class: "nav-item active" }, el("div", { class: "nav-main" },
      el("div", { class: "nav-name" }, state.title || "Untitled"),
      el("div", { class: "muted" }, state.tale.autosave ? "new · saved with the first change" : "not saved"))));
  }
  parts.push(...data.tales.map(item));
  if (!parts.length) parts.push(el("div", { class: "muted" }, "No saved tales yet."));
  replaceNavList($("tale-list"), parts);
}

$("tale-new").addEventListener("click", async () => {
  if (!(await confirmSwitchWhileBusy())) return;
  await flushContext();
  if (!(await confirmDiscard("Start a new tale"))) return;
  await act("/api/tale/new", { title: "Untitled" });
  record = null;
  renderInspector();
});

// Import a KoboldAI Lite save or AI Dungeon export as a new tale.
$("import-btn").addEventListener("click", async () => {
  if (!(await confirmSwitchWhileBusy())) return;
  if (!(await confirmDiscard("Import a file (it replaces the open tale in this view)"))) return;
  $("import-file").value = "";
  $("import-file").click();
});
$("import-file").addEventListener("change", async (e) => {
  const file = e.target.files[0];
  if (!file) return;
  let data;
  try { data = JSON.parse(await file.text()); }
  catch (err) { showStatus(`${file.name} is not valid JSON: ${err.message}`, "error"); return; }
  try {
    const r = await api("/api/tale/import", { filename: file.name, data });
    state = r.state;
    ctxRev = null;  // reload the Context tab
    record = null;
    renderInspector();
    render();
    const kind = { tale_buffet: "Tale Buffet tale", aid_export: "AI Dungeon export", aid_lite: "AI Dungeon export (Lite format)", kobold_lite: "KoboldAI Lite save" }[r.import.kind] || "save";
    const where = r.import.saved_as ? `Saved as ${r.import.saved_as}.json.` : "Not saved yet: use Save.";
    const head = `Imported ${kind} “${r.import.title}”: ${r.import.turns} turn(s). ${where}`;
    showStatus([head, ...r.import.warnings.map((w) => `⚠ ${w}`)].join("\n"), r.import.warnings.length ? "warn" : "");
  } catch (err) { showStatus(`Import failed: ${err.message}`, "error"); return; }
  // AI Dungeon / KoboldAI Lite: ask for the point of view (2026-11-30, section 15).
  if (state.pov_offer) await openPovDialog();
});

// Library: every tale and chat in one file.
$("library-export").addEventListener("click", async () => {
  await flushContext();
  let data;
  try { data = await api("/api/library/export"); } catch (e) { showStatus(e.message, "error"); return; }
  const blob = new Blob([JSON.stringify(data, null, 2)], { type: "application/json" });
  const a = el("a", { href: URL.createObjectURL(blob), download: `tale-buffet-library-${data.exported.slice(0, 10)}.json` });
  document.body.append(a);
  a.click();
  a.remove();
  setTimeout(() => URL.revokeObjectURL(a.href), 1000);
  const n = (o) => Object.keys(o).length;
  const skipped = data.skipped ? `\n⚠ Not included (unreadable): ${data.skipped.join("; ")}` : "";
  const pkgWarn = data.warnings ? `\n⚠ Scripts: ${data.warnings.join("; ")}.` : "";
  showStatus(`Exported ${n(data.tales)} tale(s), ${n(data.chats)} chat(s) and ${n(data.chronicles || {})} chronicle(s). Script code is not included: each script names its package.${skipped}${pkgWarn}`,
    data.skipped || data.warnings ? "warn" : "");
});
$("library-import").addEventListener("click", () => { $("library-file").value = ""; $("library-file").click(); });
$("library-file").addEventListener("change", async (e) => {
  const file = e.target.files[0];
  if (!file) return;
  let data;
  try { data = JSON.parse(await file.text()); }
  catch (err) { showStatus(`${file.name} is not valid JSON: ${err.message}`, "error"); return; }
  try {
    const r = await api("/api/library/import", { data });
    state = r.state;
    taleListKey = null;
    render();
    const rep = r.import;
    const lines = [`Library imported: ${rep.added.length} added, ${rep.renamed.length} added under a new name, ${rep.identical.length} already here.`,
      ...rep.renamed.map((x) => `• ${x}`), ...rep.errors.map((x) => `⚠ ${x}`),
      ...(rep.newer || []).map((x) => `⚠ Made by a newer Tale Buffet: ${x}`)];
    showStatus(lines.join("\n"), rep.errors.length || (rep.newer || []).length ? "warn" : "");
    chronicleListKey = null;
    await offerPlanningPrompt(rep.planning_prompt);
  } catch (err) { showStatus(`Library import failed: ${err.message}`, "error"); }
});

// ---- branches (named versions of the story; retries stay "1 / 3" versions) ----
// No pop-up dialogs: VS Code's browser answers them with Cancel. A new branch
// gets a default name, which is then edited in place.

let renamingBranch = null;  // id of the branch whose name is being edited

// The tales' list (Tales view) or the open scene's (Chronicles view, Play tab).
const branchIds = () => (inChronicle() ? { list: "scene-branch-list", add: "scene-branch-new" }
  : { list: "branch-list", add: "branch-new" });

// A small branch mark before each branch's name (styling only; currentColor).
function branchIcon() {
  const span = el("span", { class: "branch-icon", "aria-hidden": "true" });
  span.innerHTML = '<svg viewBox="0 0 16 16" width="14" height="14" fill="none" stroke="currentColor" stroke-width="1.5" stroke-linecap="round">'
    + '<circle cx="4.5" cy="3.5" r="1.75"/><circle cx="4.5" cy="12.5" r="1.75"/><circle cx="11.5" cy="5.5" r="1.75"/>'
    + '<path d="M4.5 5.25v5.5M11.5 7.25c0 2.5-3.5 2.5-6.2 4"/></svg>';
  return span;
}

function renderBranches() {
  const bs = state.branches || [];
  const busy = state.generating;  // rename and remove wait; switching asks (confirmSwitchWhileBusy)
  const ids = branchIds();
  if (!bs.length) {
    $(ids.list).replaceChildren(el("div", { class: "muted nav-hint" },
      inChronicle() ? "Only this version of the scene so far. A new branch keeps it as “Main” and lets you try another."
        : "Only this version so far. A new branch keeps it as “Main” and lets you try another."));
    return;
  }
  const items = bs.map((b) => {
    if (b.id === renamingBranch) {
      const input = el("input", { class: "nav-rename", spellcheck: "false", title: "Enter to save, Esc to cancel" });
      input.value = b.name;
      let done = false;
      const finish = async (save) => {
        if (done) return;
        done = true;
        renamingBranch = null;
        const name = input.value.trim();
        if (save && name && name !== b.name) await act("/api/branch/rename", { id: b.id, name });
        else renderBranches();
      };
      input.addEventListener("keydown", (e) => {
        if (e.key === "Enter") { e.preventDefault(); finish(true); }
        else if (e.key === "Escape") { e.preventDefault(); finish(false); }
      });
      input.addEventListener("blur", () => finish(true));
      setTimeout(() => { input.focus(); input.select(); }, 0);
      return el("div", { class: "nav-item active" }, el("div", { class: "nav-main" }, input));
    }
    return el("div", {
        class: `nav-item${b.active ? " active" : ""}`, title: b.last,
        onclick: async () => { if (!b.active && (await confirmSwitchWhileBusy())) act("/api/branch/switch", { id: b.id }); },
      },
      branchIcon(),
      el("div", { class: "nav-main" },
        el("div", { class: "nav-name" }, b.name),
        el("div", { class: "muted" }, `${b.turns} turn${b.turns === 1 ? "" : "s"}${b.last ? ` · ${b.last}` : ""}`)),
      el("button", { title: "Rename", disabled: busy, onclick: (e) => { e.stopPropagation(); renamingBranch = b.id; renderBranches(); } }, "✎"),
      el("button", { class: "danger", title: "Remove this branch's name. The turns stay, reachable through ‹ › on the turn where it forked.", disabled: busy,
        onclick: async (e) => {
          e.stopPropagation();
          if (!(await ask(`Remove the name of the branch “${b.name}”? The turns stay, reachable through ‹ › on the turn where it forked.`, { ok: "Remove", danger: true }))) return;
          await act("/api/branch/delete", { id: b.id });
          showStatus(`Removed the branch name “${b.name}”. Its turns are still in the story (‹ › on the turns shows them).`);
        } }, "✕"));
  });
  if (!state.active_branch) {
    items.unshift(el("div", { class: "muted nav-hint" }, "Not on a named branch: changes here are not tracked by any branch."));
  }
  $(ids.list).replaceChildren(...items);
}

const activeBranch = () => (state.branches || []).find((x) => x.id === state.active_branch);

async function newBranch(nodeId) {
  if (!(await confirmSwitchWhileBusy())) return;
  const before = state.turns.length;
  await act("/api/branch/new", nodeId ? { node_id: nodeId } : {});
  const b = activeBranch();
  if (!b) return;
  const where = state.turns.length < before ? `from turn ${state.turns.length}` : "from the current point";
  showStatus(`Started the branch “${b.name}” ${where}. The other branches keep their versions; switch between them in the left panel.`);
  renamingBranch = b.id;
  renderBranches();
}
$("branch-new").addEventListener("click", () => newBranch());
$("scene-branch-new").addEventListener("click", () => newBranch());

function renderStoryNav() {
  if (state.view !== "story") return;
  renderBranches();
  const a = state.tale;
  // a.modified: a save moves the open tale to the top at once (2026-12-15).
  const key = [a.name, a.rev, a.modified, state.title, a.dirty, a.storage].join("|");
  if (key !== taleListKey) { taleListKey = key; loadTaleList(); }
}

// ---------------------------------------------------------------------------
// Side panel tabs
// ---------------------------------------------------------------------------

// Sections (2026-12-15, plan 2026-12-15-side-panel): a header row and its content; a
// collapsible one has a chevron button. Collapsed or not is remembered per tab and
// section for the whole app (the same for every tale and chronicle), per browser.
const collapsedKey = (tab, key) => `tb.collapsed.${tab}.${key}`;
function savedCollapsed(tab, key, dflt) {
  try {
    const v = localStorage.getItem(collapsedKey(tab, key));
    return v === null ? dflt : v === "1";
  } catch { return dflt; }
}
function setCollapsed(section, collapsed, remember = true) {
  section.classList.toggle("collapsed", collapsed);
  const chev = section.querySelector(":scope > .section-head > .chev");
  if (chev) chev.setAttribute("aria-expanded", String(!collapsed));
  if (!remember || !section.dataset.secTab) return;
  try { localStorage.setItem(collapsedKey(section.dataset.secTab, section.dataset.sec), collapsed ? "1" : "0"); }
  catch { /* per-browser convenience only */ }
}
function makeCollapsible(section, tabId, key, collapsedByDefault = false) {
  section.dataset.secTab = tabId;
  section.dataset.sec = key;
  const head = section.querySelector(":scope > .section-head");
  if (!head.querySelector(":scope > .chev")) {
    const title = (head.querySelector("b") || head).textContent.trim();
    const chev = el("button", { type: "button", class: "chev", "aria-label": `${title}: show or hide`, title: "Show or hide" });
    chev.addEventListener("click", () => setCollapsed(section, !section.classList.contains("collapsed")));
    head.prepend(chev);
  }
  setCollapsed(section, savedCollapsed(tabId, key, collapsedByDefault), false);
  return section;
}
for (const s of document.querySelectorAll("#side .tab .section[data-sec]")) {
  makeCollapsible(s, s.closest(".tab").id.replace(/^tab-/, ""), s.dataset.sec, s.hasAttribute("data-collapsed"));
}
// Open a tab at one of its sections (expanded and scrolled into view).
function showSection(tab, key) {
  showTab(tab);
  const s = document.querySelector(`#tab-${tab} .section[data-sec="${key}"]`);
  if (!s) return;
  setCollapsed(s, false);
  s.scrollIntoView({ block: "start" });
}

let activeTab = null;
let lastStoryTab = "context";  // the story tab to come back to from the chat view
function showTab(name) {
  // The Story summary tab (until 2026-12-15) is a section of Context now.
  if (name === "memory") name = "context";
  if (!document.querySelector(`#tabs button[data-tab="${name}"]`)) name = "context";
  activeTab = name;
  for (const b of document.querySelectorAll("#tabs button")) b.classList.toggle("active", b.dataset.tab === name);
  for (const t of document.querySelectorAll("#side .tab")) t.hidden = t.id !== `tab-${name}`;
  if (name !== "chat") lastStoryTab = name;
  if (state && lastTabOf[state.view] !== undefined) lastTabOf[state.view] = name;
  // Deferred: this also runs while the page loads, before the Scripts tab's code below.
  if (name === "scripts") setTimeout(() => { scrKey = null; refreshScripts(); }, 0);
  try { localStorage.setItem("sideTab", name); } catch { /* per-browser convenience only */ }
}
for (const b of document.querySelectorAll("#tabs button")) b.addEventListener("click", () => showTab(b.dataset.tab));
showTab((() => { try { return localStorage.getItem("sideTab"); } catch { return null; } })() || "context");

// ---------------------------------------------------------------------------
// Context panel. The browser holds the working copy (`ctx`); edits go to the
// server debounced, whole context at a time. It is reloaded from the server
// only when a different tale is loaded (tale.rev changes) or the summaries
// whose changes apply at the cursor change (the summary layer, 2026-11-30:
// Undo past one, another branch, a new summary), so a render never clobbers
// text being typed.
//
// The summary layer: `ctx` holds the Plot Essentials and World Info in effect
// at the story's cursor when it was loaded (`ctxAt`). Saves send that turn
// back, so the server puts each change where this copy showed it: a value a
// summary set edits that summary's version, the rest the global field.
// ---------------------------------------------------------------------------

let ctx = null;
let ctxRev = null;  // which document and layer `ctx` is (ctxKeyNow); null: reload
let ctxDoc = null;  // which document (ctxDocNow): a save is dropped once another one is loaded
let ctxGuard = null;  // names the tale (or chronicle) `ctx` belongs to; sent with every save
let ctxScene = null;  // in the chronicle view: the id of the scene whose context `ctx` is
let ctxAt = null;  // the story turn whose values `ctx` shows (the cursor when loaded)
// Chronicle scenes edit their own context with the same panel (World Info editor).
function ctxDocNow() {
  return inChronicle() ? `c:${state.chronicle.rev}:${state.chronicle.scene.id}` : `t:${state.tale.rev}`;
}
function ctxKeyNow() {
  const layer = inChronicle() ? state.chronicle.scene.layer : state.tale_layer;
  return `${ctxDocNow()}|${layer ? layer.key : ""}`;
}
let ctxTimer = null;
let ctxSaving = Promise.resolve();

const estimateTokens = (text) => (text ? Math.ceil(text.length / 3.5) : 0);

function newId() {
  if (window.crypto && crypto.randomUUID) return crypto.randomUUID();
  return "xxxxxxxx-xxxx-4xxx-yxxx-xxxxxxxxxxxx".replace(/[xy]/g, (c) => {
    const r = (Math.random() * 16) | 0;
    return (c === "x" ? r : (r & 0x3) | 0x8).toString(16);
  });
}

async function loadContext() {
  // Same document, other summaries in effect: send what is being typed first
  // (to the turn this copy showed), then reload.
  if (ctxTimer && ctxDoc === ctxDocNow()) saveContextNow();
  ctxRev = ctxKeyNow();
  ctxDoc = ctxDocNow();
  clearTimeout(ctxTimer);
  ctxTimer = null;
  if (inChronicle()) {
    ctxGuard = state.chronicle.guard;
    ctxScene = state.chronicle.scene.id;
    ctx = JSON.parse(JSON.stringify(state.chronicle.scene.context));
    ctxAt = state.chronicle.scene.layer ? state.chronicle.scene.layer.at : null;
    $("ctx-status").textContent = "";
    renderContext();
    return;
  }
  ctxGuard = state.tale.guard;
  ctxScene = null;
  let got;
  try {
    got = await api("/api/context");
  } catch (e) { showStatus(`Context: ${e.message}`, "error"); return; }
  ctxAt = got.layer ? got.layer.at : null;
  delete got.layer;
  ctx = got;
  $("ctx-status").textContent = "";
  renderContext();
}

// ---- The summary layer (2026-11-30): values a summary on the path set ----
// What the summaries set at the cursor: {key, at, plot_essentials: {node,
// from, to, fixed, conflict, own} | null, cards: {id: {made, text, off,
// latest, conflict, own}}}.
function ctxLayer() {
  if (!state || !ctx) return null;
  return ctxScene ? state.chronicle.scene.layer : state.tale_layer;
}
const layerSpan = (w) => (w && w.from ? `T${w.from}–T${w.to}` : "an earlier turn");
// Why a value from a summary cannot change now (null: it can): a version
// preview is open (page state), or the summary is on a fixed path (section 20).
function layerLock(...where) {
  if (preview) return "a version preview is open: the tabs show the values at the story's cursor";
  const fixed = where.find((w) => w && w.fixed);
  return fixed ? fixed.fixed : null;
}
function layerCard(id) {
  const L = ctxLayer();
  return L && L.cards ? L.cards[id] || null : null;
}
async function layerAction(action, what, label) {
  if (action === "drop" && !(await ask(`Drop the summary's version of ${label}? From that summary's turn on, this path shows the version before it again.`,
    { ok: "Drop", danger: true }))) return;
  await flushContext();
  try {
    state = await api("/api/summary/layer", { action, what, at: ctxAt, guard: ctxGuard });
  } catch (e) { showStatus(e.message, "error"); return; }
  ctxRev = null;  // the values changed on the server: reload the copy
  render();
  showStatus(action === "permanent" ? `${label}: now your own version, for every turn and branch.` : `${label}: the summary's version was dropped.`);
}
function layerButtons(what, label, lock) {
  return [
    el("button", { disabled: !!lock, title: "Use this version everywhere: it becomes your own (for every turn and branch) and the summaries on this path no longer change it",
      onclick: () => layerAction("permanent", what, label) }, "Make permanent"),
    el("button", { disabled: !!lock, title: "The latest summary on this path no longer changes it",
      onclick: () => layerAction("drop", what, label) }, "Drop the summary's version"),
  ];
}
function renderPeLayer(boxId, fieldId) {
  const L = ctxLayer();
  const pe = L && L.plot_essentials;
  const box = $(boxId);
  const lock = pe ? layerLock(pe) : null;
  $(fieldId).readOnly = !!lock;
  box.hidden = !pe;
  if (!pe) { box.replaceChildren(); return; }
  box.replaceChildren(...kids(
    el("span", { class: "wi-flag summary", title: "Set by a summary of older turns: it follows Undo, Retry and branches" }, "summary"),
    el("span", {}, `From the summary of ${layerSpan(pe)}: it applies from that turn on, on this path. Editing it here edits the summary's version.`),
    pe.conflict ? el("span", { class: "warning", title: pe.own }, "Your own Plot Essentials changed after this summary was made; they are hidden here.") : null,
    lock ? el("span", { class: "muted" }, `Read-only: ${lock}.`) : null,
    ...layerButtons("plot_essentials", "Plot Essentials", lock)));
}
let layerUiKey = null;
// The badges and read-only fields follow the layer and the preview (page state).
function renderLayerUi(force = false) {
  if (!ctx) return;
  const key = JSON.stringify([ctxLayer(), !!preview]);
  if (!force && key === layerUiKey) return;
  layerUiKey = key;
  if (ctxScene) renderPeLayer("sc-pe-layer", "sc-plot_essentials");
  else renderPeLayer("ctx-pe-layer", "ctx-plot_essentials");
  if (!force) {
    renderWiList();
    if (!$("wi-editor").contains(document.activeElement)) renderWiEditor();
  }
}

function updateTok(id) {
  const t = document.querySelector(`.tok[data-for="${id}"]`);
  if (t) t.textContent = `~${estimateTokens($(id).value)} tok`;
}
// Notes are never sent: their head shows their length in words (also while collapsed).
function updateNotesSize(id) {
  const words = ($(id).value.match(/\S+/g) || []).length;
  $(`${id}-size`).textContent = words ? `${words} word${words === 1 ? "" : "s"}` : "empty";
}

function renderContext() {
  if (!ctx) return;
  renderLayerUi(true);
  renderPov();
  if (ctxScene) { renderSceneTab(); renderWorldInfo(); return; }
  for (const key of ["instructions", "plot_essentials", "summary"]) {
    $(`ctx-${key}`).value = ctx[key];
    updateTok(`ctx-${key}`);
  }
  $("ctx-an-text").value = ctx.authors_note.text;
  $("ctx-an-depth").value = ctx.authors_note.depth;
  $("ctx-an-enabled").checked = ctx.authors_note.enabled;
  updateTok("ctx-an-text");
  $("ctx-notes").value = ctx.notes || "";
  updateNotesSize("ctx-notes");
  renderWorldInfo();
}

const parseKeys = (s) => s.split(",").map((k) => k.trim()).filter(Boolean);

let wiSelected = null;  // id of the entry shown in the editor (yours or a script's)
let wiScriptKey = null;  // what the Lore tab last showed of the scripts' cards

// The scripts' side of World Info at the cursor (section 18): their version of
// your cards, their own cards, your cards they hid. Worked out at the cursor,
// so a card moves between the sections with Undo and branches.
const NO_SCRIPT_CARDS = { cards: [], hidden: [], touched_ids: [], touched_types: [] };
// In the Chronicles view: at the open scene's story cursor (section 20).
const scriptCards = () => (state && state.script_cards) || NO_SCRIPT_CARDS;
// Whose scripts the Scripts tab shows: the tale's, or the chronicle's (one list for all scenes).
const scrOwner = () => (inChronicle() ? "chronicle" : "tale");
const SCRIPT_ORIGIN = {
  script_changed: { flag: "changed", text: "A script changed this card of yours. The prompt uses the script's version below, so edits to your own version would not reach the script or the model." },
  script: { flag: "added", text: "A script added this card. It is sent like your cards (when a key matches, or always on)." },
  script_removed: { flag: "hidden", text: "A script hid this card of yours here: it is not sent. Undo to before that turn to get it back." },
};
const NO_TYPE = "\u0000none";

// Every card in the tab: [{entry, origin}], origin null for your own cards.
function wiAll() {
  const sc = scriptCards();
  const theirs = new Map(sc.cards.map((c) => [c.id, c]));
  const hidden = new Set(sc.hidden);
  const out = [];
  for (const e of ctx.world_info) {
    if (hidden.has(e.id)) out.push({ entry: e, origin: "script_removed" });
    else if (theirs.has(e.id)) out.push({ entry: theirs.get(e.id), origin: "script_changed" });
    else out.push({ entry: e, origin: null });
  }
  for (const c of sc.cards) if (c.origin === "script") out.push({ entry: c, origin: "script" });
  return out;
}

function wiMatches(e, q, type) {
  if (type === NO_TYPE ? (e.type || "") !== "" : type && (e.type || "").toLowerCase() !== type) return false;
  if (!q) return true;
  q = q.toLowerCase();
  return [e.title, e.content, e.notes || "", e.type || "", ...e.keys].some((x) => (x || "").toLowerCase().includes(q));
}

function wiTouched(e) {
  const sc = scriptCards();
  return sc.touched_ids.includes(e.id) || Boolean(e.type && sc.touched_types.includes(e.type.toLowerCase()));
}

// The type filter: "All types", each type found (ignoring case), "(no type)". It lists
// every card's type, the scripts' cards included; the Type combo only yours (wiOwnTypes).
function renderWiTypes(all) {
  const sel = $("wi-type"), cur = sel.value;
  const types = new Map();
  let untyped = false;
  for (const { entry: e } of all) {
    if (!e.type) untyped = true;
    else if (!types.has(e.type.toLowerCase())) types.set(e.type.toLowerCase(), e.type);
  }
  const sorted = [...types].sort((a, b) => a[1].localeCompare(b[1]));
  sel.replaceChildren(...kids(el("option", { value: "" }, "All types"),
    ...sorted.map(([k, label]) => el("option", { value: k }, label)),
    untyped && types.size ? el("option", { value: NO_TYPE }, "(no type)") : null));
  sel.value = [...sel.options].some((o) => o.value === cur) ? cur : "";
  sel.hidden = !types.size;
}

// The types on your own cards (not the scripts'), with how many cards have each:
// [{label, n}], sorted by name. Case is ignored; the first spelling found is shown.
function wiOwnTypes() {
  const types = new Map();
  for (const { entry: e, origin } of wiAll()) {
    if (origin || !e.type) continue;
    const k = e.type.toLowerCase();
    if (!types.has(k)) types.set(k, { label: e.type, n: 0 });
    types.get(k).n += 1;
  }
  return [...types.values()].sort((a, b) => a.label.localeCompare(b.label));
}

// Each card's number: its place in the prompt (your cards in their order, then the
// scripts' own cards). Worked out, never stored; a card a script hid has none.
function wiNumbers(all) {
  const out = new Map();
  let n = 0;
  for (const { entry: e, origin } of all) if (origin !== "script_removed") out.set(e.id, ++n);
  return out;
}

// ↑ / ↓ / ✕ on your card: ↑ ↓ move it past the next of your cards (the scripts'
// cards keep their place), by the full order even while a search hides cards.
function wiMoves(id) {
  const managed = new Set(wiAll().filter((x) => x.origin).map((x) => x.entry.id));
  const i = ctx.world_info.findIndex((e) => e.id === id);
  const mineIdx = ctx.world_info.map((x, j) => j).filter((j) => !managed.has(ctx.world_info[j].id));
  const pos = mineIdx.indexOf(i);
  return {
    up: pos > 0, down: pos >= 0 && pos < mineIdx.length - 1,
    move(d) {
      const j = mineIdx[pos + d];
      [ctx.world_info[i], ctx.world_info[j]] = [ctx.world_info[j], ctx.world_info[i]];
      renderWorldInfo();
      saveContextNow();
    },
  };
}
async function wiDelete(e) {
  if (!(await ask(`Delete Lore entry "${(e.title || "(untitled)").replace(/\n/g, " ")}"?`, { ok: "Delete", danger: true }))) return;
  const i = ctx.world_info.findIndex((x) => x.id === e.id);
  if (i < 0) return;
  ctx.world_info.splice(i, 1);
  renderWorldInfo();
  saveContextNow();
}
// Whether a summary makes this card of yours read-only here (no moving or deleting then).
function wiLocked(e) {
  const lc = layerCard(e.id);
  return lc ? layerLock(lc.made, lc.text, lc.off) : null;
}

function renderWorldInfo() {
  const all = wiAll();
  if (!all.some((x) => x.entry.id === wiSelected)) wiSelected = all[0]?.entry.id ?? null;
  wiScriptKey = JSON.stringify(scriptCards());
  renderWiList();
  renderWiEditor();
}

// After a render: show the scripts' changes (a new turn, Undo, another branch).
function refreshWorldInfo() {
  if (!ctx || JSON.stringify(scriptCards()) === wiScriptKey) return;
  const typing = $("wi-editor").contains(document.activeElement);
  const all = wiAll();
  wiScriptKey = JSON.stringify(scriptCards());
  if (!all.some((x) => x.entry.id === wiSelected)) wiSelected = all[0]?.entry.id ?? null;
  renderWiList();
  // Keep a box you are typing in, unless a script has taken that card.
  const sel = all.find((x) => x.entry.id === wiSelected);
  if (!typing || (sel && sel.origin)) renderWiEditor();
}

function renderWiList() {
  renderWiSecondPerson();
  const all = wiAll();
  renderWiTypes(all);
  const nums = wiNumbers(all);
  const q = $("wi-search").value.trim(), type = $("wi-type").value;
  const item = ({ entry: e, origin }) => {
    const selected = e.id === wiSelected;
    let tools = null;
    if (selected && !origin) {
      const m = wiMoves(e.id), lock = !!(wiLocked(e) && layerCard(e.id).made);  // a card a summary made stays
      const stop = (f) => (ev) => { ev.stopPropagation(); f(); };
      tools = el("span", { class: "wi-tools" },
        el("button", { title: "Earlier in the prompt", disabled: !m.up, onclick: stop(() => m.move(-1)) }, "↑"),
        el("button", { title: "Later in the prompt", disabled: !m.down, onclick: stop(() => m.move(1)) }, "↓"),
        el("button", { class: "danger", title: "Delete this entry", disabled: lock, onclick: stop(() => wiDelete(e)) }, "✕"));
    }
    return el("div", {
        class: `wi-item${selected ? " selected" : ""}${e.enabled && origin !== "script_removed" ? "" : " off"}`,
        "data-id": e.id,
        onclick: () => { if (wiSelected === e.id) return; wiSelected = e.id; renderWiList(); renderWiEditor(); },
      },
      el("span", { class: "wi-num", title: nums.has(e.id) ? "Its place in the prompt" : "Not sent: a script hid it" }, nums.has(e.id) ? String(nums.get(e.id)) : "–"),
      el("div", { class: "wi-item-main" },
        el("div", { class: "wi-item-title" }, (e.title || "(untitled)").replace(/\n/g, " "),
          origin ? el("span", { class: "wi-flag script", title: SCRIPT_ORIGIN[origin].text }, SCRIPT_ORIGIN[origin].flag) : null,
          !origin && layerCard(e.id) ? el("span", { class: "wi-flag summary", title: layerCardText(layerCard(e.id)) },
            layerCard(e.id).made ? "summary card" : "summary") : null,
          e.always_on ? el("span", { class: "wi-flag", title: "always on" }, "always") : null,
          e.enabled ? null : el("span", { class: "wi-flag", title: "disabled: never sent" }, "off")),
        el("div", { class: "muted" }, (e.type ? `${e.type} · ` : "") + (e.keys.length ? e.keys.join(", ") : (e.always_on ? "no keys needed" : "no keys")))),
      tools);
  };
  const mine = all.filter((x) => !x.origin), theirs = all.filter((x) => x.origin);
  const shownMine = mine.filter((x) => wiMatches(x.entry, q, type));
  const shownTheirs = theirs.filter((x) => wiMatches(x.entry, q, type));
  const items = [];
  if (theirs.length) items.push(el("div", { class: "wi-section" }, `Your cards (${mine.length})`));
  items.push(...shownMine.map(item));
  if (!mine.length) items.push(el("p", { class: "muted" }, "No entries."));
  else if (!shownMine.length) items.push(el("p", { class: "muted" }, "Nothing matches."));
  if (theirs.length) {
    items.push(el("div", { class: "wi-section", title: "Cards the scripts control at the end of the story as shown. They change with Undo and branches; Take over makes one yours." },
      `Managed by scripts (${theirs.length})`));
    items.push(...shownTheirs.map(item));
    if (!shownTheirs.length) items.push(el("p", { class: "muted" }, "Nothing matches."));
  }
  // Keep the list where it was scrolled to, and the focus on the selected row's buttons.
  const box = $("wi-items"), top = box.scrollTop;
  const focused = box.contains(document.activeElement) ? document.activeElement.textContent : null;
  box.replaceChildren(...items);
  box.scrollTop = top;
  if (focused) {
    const again = [...box.querySelectorAll(".wi-item.selected .wi-tools button")].find((b) => b.textContent === focused && !b.disabled);
    if (again) again.focus();
  }
  const sel = box.querySelector(".wi-item.selected");
  if (sel && (sel.offsetTop < box.scrollTop || sel.offsetTop + sel.offsetHeight > box.scrollTop + box.clientHeight)) {
    sel.scrollIntoView({ block: "nearest" });
  }
  const n = all.length;
  document.querySelector('#tabs button[data-tab="wi"]').textContent = n ? `Lore (${n})` : "Lore";
}

// The entry's first line: its number, the title, the token count.
function wiHeadLine(num, titleNode, tok) {
  return el("div", { class: "wi-head-line" }, el("span", { class: "wi-num", title: "Its place in the prompt" }, num), titleNode, tok);
}
// A section of the entry editor (the same look as the panel's).
function wiSection(head, ...content) {
  return el("div", { class: "section" }, el("div", { class: "section-head" }, ...head), ...content);
}

// A card the scripts control: shown as the prompt uses it, read-only.
function renderScriptCardView(e, origin) {
  const info = SCRIPT_ORIGIN[origin];
  const line = (label, value) => el("div", {}, el("span", { class: "muted" }, `${label}: `), value);
  const num = wiNumbers(wiAll()).get(e.id);
  $("wi-editor").replaceChildren(...kids(
    wiHeadLine(num ? String(num) : "–", el("b", { class: "grow" }, (e.title || "(untitled)").replace(/\n/g, "\\n")),
      el("span", { class: "tok" }, `~${estimateTokens(e.content)} tok`)),
    el("p", { class: "muted hint" }, info.text),
    origin === "script_removed" ? null : el("div", { class: "row" }, el("button", {
      title: "Make this card yours: you can edit it, and it stops changing with Undo and branches. A script may still change it later.",
      disabled: state.generating, onclick: () => adoptCard(e) }, "Take over")),
    line("Type", e.type || "(none)"),
    wiSection([el("b", {}, "Entry"), el("span", { class: "role-tag" }, origin === "script_removed" ? "not sent" : "sent")],
      el("pre", { class: "wi-readonly" }, e.content || "(empty)")),
    wiSection([el("b", {}, "Keys"), helpIcon("keys")],
      line("Keys", e.keys.length ? e.keys.join(", ") : "(none)"),
      line("Sent", origin === "script_removed" ? "no (hidden)" : !e.enabled ? "no (disabled)" : e.always_on ? "always" : "when a key matches")),
    e.notes ? wiSection([el("b", {}, "Notes"), el("span", { class: "role-tag" }, "never sent")], el("pre", { class: "wi-readonly" }, e.notes)) : null,
  ));
}

// What a summary did to a card here, in a sentence.
function layerCardText(lc) {
  const bits = [];
  if (lc.made) bits.push(`The summary of ${layerSpan(lc.made)} made this card: it exists from that turn on, on this path.`);
  if (lc.text && (!lc.made || lc.text.node !== lc.made.node)) bits.push(`Its title, keys and entry are the summary of ${layerSpan(lc.text)}'s version, from that turn on, on this path.`);
  if (lc.off) bits.push(`The summary of ${layerSpan(lc.off)} disabled it from that turn on, on this path.`);
  bits.push("Editing them here edits the summary's version.");
  return bits.join(" ");
}

// The Type combo (2026-12-15): a field with a ▾ that lists the types on your cards,
// with their counts, filtered by what is typed (any case). Any new type can be typed.
// Keys: ↓ / ↑ move through the list (↓ opens it), Enter picks, Esc closes.
function typeCombo(input) {
  const list = el("div", { class: "combo-list", role: "listbox", hidden: true, id: `wi-type-options-${newId()}` });
  const btn = el("button", { type: "button", title: "The types on your cards", "aria-label": "Types in use", tabindex: "-1" }, "▾");
  input.setAttribute("role", "combobox");
  input.setAttribute("aria-autocomplete", "list");
  input.setAttribute("aria-controls", list.id);
  input.setAttribute("aria-expanded", "false");
  input.setAttribute("autocomplete", "off");
  let active = -1, options = [];
  const pick = (label) => {
    input.value = label;
    input.dispatchEvent(new Event("input"));
    close();
  };
  const mark = () => {
    options.forEach((o, i) => o.setAttribute("aria-selected", String(i === active)));
    if (options[active]) { options[active].scrollIntoView({ block: "nearest" }); input.setAttribute("aria-activedescendant", options[active].id); }
    else input.removeAttribute("aria-activedescendant");
  };
  const open = (all) => {
    const q = all ? "" : input.value.trim().toLowerCase();
    const types = wiOwnTypes().filter((t) => !q || t.label.toLowerCase().includes(q));
    options = types.map((t, i) => {
      const o = el("div", { role: "option", id: `${list.id}-${i}`, "aria-selected": "false" },
        t.label, el("span", { class: "muted" }, ` · ${t.n} entr${t.n === 1 ? "y" : "ies"}`));
      o.addEventListener("mousedown", (ev) => { ev.preventDefault(); pick(t.label); });  // before the field's blur
      return o;
    });
    list.replaceChildren(...(options.length ? options
      : [el("div", { class: "muted", style: "padding: 3px 8px" }, wiOwnTypes().length ? "No type in use matches: this one is new." : "No types on your cards yet: type one.")]));
    active = -1;
    list.hidden = false;
    input.setAttribute("aria-expanded", "true");
    mark();
  };
  const close = () => { list.hidden = true; input.setAttribute("aria-expanded", "false"); input.removeAttribute("aria-activedescendant"); active = -1; };
  btn.addEventListener("mousedown", (ev) => ev.preventDefault());
  btn.addEventListener("click", () => { if (list.hidden) { input.focus(); open(true); } else close(); });
  input.addEventListener("input", () => { if (document.activeElement === input) open(false); });
  input.addEventListener("blur", close);
  input.addEventListener("keydown", (ev) => {
    if (ev.key === "ArrowDown") {
      ev.preventDefault();
      if (list.hidden) open(true);
      else if (options.length) { active = (active + 1) % options.length; mark(); }
    } else if (ev.key === "ArrowUp" && !list.hidden && options.length) {
      ev.preventDefault();
      active = active <= 0 ? options.length - 1 : active - 1;
      mark();
    } else if (ev.key === "Enter" && !list.hidden) {
      ev.preventDefault();
      if (options[active]) pick(options[active].firstChild.textContent); else close();
    } else if (ev.key === "Escape" && !list.hidden) {
      ev.preventDefault();
      ev.stopPropagation();
      close();
    }
  });
  return { node: el("div", { class: "type-combo" }, input, btn, list), btn };
}

function renderWiEditor() {
  const box = $("wi-editor");
  const all = wiAll();
  const sel = all.find((x) => x.entry.id === wiSelected);
  if (!sel) { box.replaceChildren(el("p", { class: "muted" }, "Select an entry, or add one.")); return; }
  if (sel.origin) { renderScriptCardView(sel.entry, sel.origin); return; }
  const e = sel.entry;
  // A card a summary on the path changed or made (the summary layer, 2026-11-30).
  const lc = layerCard(e.id);
  const lock = wiLocked(e);
  const layerNote = lc ? el("div", { class: "layer-note" },
    el("span", { class: "wi-flag summary" }, lc.made ? "summary card" : "summary"),
    el("span", {}, layerCardText(lc)),
    lc.conflict && lc.own ? el("span", { class: "warning", title: lc.own.content }, "Your own version of this card changed after the summary was made; it is hidden here.") : null,
    lock ? el("span", { class: "muted" }, `Read-only: ${lock}.`) : null,
    ...layerButtons(e.id, `“${(e.title || "untitled").replace(/\n/g, " ")}”`, lock)) : null;
  const tok = el("span", { class: "tok" }, `~${estimateTokens(e.content)} tok`);
  const field = (tag, attrs, prop, parse = (v) => v, show = (v) => v) => {
    const node = el(tag, attrs);
    node.value = Array.isArray(e[prop]) ? e[prop].join(", ") : show(e[prop] ?? "");
    node.addEventListener("input", () => {
      e[prop] = parse(node.value);
      if (prop === "content") tok.textContent = `~${estimateTokens(e.content)} tok`;
      if (prop === "title" || prop === "keys" || prop === "type") renderWiList();
      scheduleContextSave();
    });
    return node;
  };
  const check = (prop, label, title, cls) => {
    const input = el("input", { type: "checkbox", class: cls });
    input.checked = e[prop];
    input.addEventListener("change", () => { e[prop] = input.checked; renderWiList(); saveContextNow(); });
    return el("label", { title }, input, ` ${label}`);
  };
  const num = wiNumbers(all).get(e.id);
  // A one-line box drops line breaks, and scripts find cards by their exact
  // title ("Configure \nInner Self"): breaks are shown as \n and kept.
  const title = field("input", { class: "wi-title", placeholder: "Title", spellcheck: "false", "aria-label": "Title",
    title: e.title.includes("\n") ? "\\n is a line break in the title (scripts look cards up by their exact title)" : "" },
  "title", (v) => v.replace(/\\n/g, "\n"), (v) => v.replace(/\n/g, "\\n"));
  const type = typeCombo(field("input", { class: "wi-type-input", placeholder: "Type", spellcheck: "false", "aria-label": "Type" }, "type", (v) => v.trim()));
  const notes = wiSection([el("b", {}, "Notes"), el("span", { class: "role-tag" }, "never sent")],
    field("textarea", { class: "wi-notes-text", rows: 3, placeholder: "anything you want to remember about this card" }, "notes"));
  makeCollapsible(notes, "wi", "notes");
  box.replaceChildren(...kids(
    wiHeadLine(num ? String(num) : "–", title, tok),
    layerNote,
    wiTouched(e) ? el("p", { class: "warning hint" },
      "A script uses this card or its type. Scripts find their cards by title and type: changing either can make the script miss this card and make a new one.") : null,
    type.node,
    el("div", { class: "section first" },
      el("div", { class: "section-head" }, el("b", {}, "Entry"), helpIcon("world_info"), el("span", { class: "role-tag" }, "sent")),
      field("textarea", { class: "wi-content", rows: 12, placeholder: "What the model reads about this character, place, group, item or idea", "aria-label": "Entry" }, "content")),
    wiSection([el("b", {}, "Keys"), helpIcon("keys")],
      field("input", { class: "wi-keys", style: "width: 100%", placeholder: "Tessa, the deli", spellcheck: "false", "aria-label": "Keys" }, "keys", parseKeys),
      el("div", { class: "row" },
        check("always_on", "always on", "Include even when no key appears", "wi-always"),
        check("enabled", "enabled", "Disabled entries are never sent", "wi-enabled"))),
    notes,
  ));
  if (lock) {
    // Read-only where a summary sets it: all of a card a summary made; the
    // title, keys and entry (and on/off) of a card it changed or disabled.
    const nodes = lc.made ? [...box.querySelectorAll("input, textarea"), type.btn]
      : [lc.text && box.querySelector(".wi-title"), lc.text && box.querySelector(".wi-keys"),
         lc.text && box.querySelector(".wi-content"), lc.off && box.querySelector(".wi-enabled")];
    for (const n of nodes) if (n) n.disabled = true;
  }
}

function readContextFields() {
  for (const key of ["instructions", "plot_essentials", "summary"]) ctx[key] = $(`ctx-${key}`).value;
  ctx.notes = $("ctx-notes").value;
  ctx.authors_note.text = $("ctx-an-text").value;
  const depth = parseInt($("ctx-an-depth").value, 10);
  ctx.authors_note.depth = Number.isFinite(depth) && depth >= 0 ? depth : 0;
  ctx.authors_note.enabled = $("ctx-an-enabled").checked;
}

function scheduleContextSave() {
  $("ctx-status").textContent = "editing…";
  clearTimeout(ctxTimer);
  ctxTimer = setTimeout(saveContextNow, 500);
}

function saveContextNow() {
  clearTimeout(ctxTimer);
  ctxTimer = null;
  if (!ctx) return ctxSaving;
  const doc = ctxDoc, guard = ctxGuard, scene = ctxScene, at = ctxAt;
  const body = JSON.parse(JSON.stringify(ctx));
  if (scene) delete body.outline;  // the beat list has its own route (/api/scene/outline)
  // Chain the requests so they reach the server in order.
  ctxSaving = ctxSaving.then(async () => {
    if (doc !== ctxDoc) return; // a different tale was loaded meanwhile
    try {
      // The server refuses the save if another tale is open there now
      // (a second tab, or the app was restarted): this copy is then out of date.
      // `at`: the turn whose values this copy shows (the summary layer).
      state = scene
        ? await api("/api/scene/update", { id: scene, context: body, guard, at })
        : await api(`/api/context?guard=${encodeURIComponent(guard ?? "")}&at=${encodeURIComponent(at ?? "")}`, body);
      if (!ctxTimer) $("ctx-status").textContent = "";
      renderTopbar();
      renderTaleBar();
      renderPov();
      if (scene) { renderBeats(); renderUpkeep(); }
      if ($("input").value.trim()) scheduleMeter(); else renderMeter(state.meter);
    } catch (e) {
      $("ctx-status").textContent = `Not saved: ${e.message}`;
      if (e.status === 409) showStatus(e.message, "error");
    }
  });
  return ctxSaving;
}

// Send any pending edit before an action that reads the context.
function flushContext() {
  return ctxTimer ? saveContextNow() : ctxSaving;
}

for (const key of ["instructions", "plot_essentials", "summary"]) {
  $(`ctx-${key}`).addEventListener("input", () => { readContextFields(); updateTok(`ctx-${key}`); scheduleContextSave(); });
}
$("ctx-notes").addEventListener("input", () => { readContextFields(); updateNotesSize("ctx-notes"); scheduleContextSave(); });
$("ctx-an-text").addEventListener("input", () => { readContextFields(); updateTok("ctx-an-text"); scheduleContextSave(); });
$("ctx-an-depth").addEventListener("change", () => { readContextFields(); saveContextNow(); });
$("ctx-an-enabled").addEventListener("change", () => { readContextFields(); saveContextNow(); });
$("wi-add").addEventListener("click", () => {
  if (!ctx) return;
  const entry = { id: newId(), title: "", keys: [], content: "", always_on: false, enabled: true, notes: "" };
  ctx.world_info.push(entry);
  wiSelected = entry.id;
  $("wi-search").value = "";
  renderWorldInfo();
  saveContextNow();
  document.querySelector("#wi-editor .wi-title").focus();
});
$("wi-search").addEventListener("input", renderWiList);
$("wi-type").addEventListener("change", renderWiList);

// ---------------------------------------------------------------------------
// Scripts tab (section 18). Like the Context panel, the browser holds the
// working copy of the code (`scr.scripts`) and saves it whole, debounced; the
// guard makes the server refuse it if another tale is open there now.
// ---------------------------------------------------------------------------

let scr = null;  // GET /api/scripts: {scripts: {enabled, items}, states, cards, removed, last, guard}
let scrSel = null;  // id of the script shown in the editor
let scrHook = "input";
let scrTimer = null, scrSaving = Promise.resolve(), scrKey = null;
const HOOK_LABEL = { library: "Library", input: "Input", context: "Context", output: "Output" };
const HOOK_HINT = {
  library: "This script's shared code, run before each of its hooks (an AI Dungeon scenario's Library tab).",
  input: "Runs on your input before it is stored. stop = true stores it without a reply (script commands) and the scripts after this one do not run.",
  context: "Runs on the prompt as AI Dungeon-style text (World Lore:, Recent Story:) before it is sent; the next script gets this one's result.",
  output: "Runs on the model's reply before it is stored; the next script gets this one's result.",
};

// Reload the code and the data at the cursor when something changed and the tab is open.
function refreshScripts() {
  if (activeTab !== "scripts" || !state || (state.view !== "story" && !inChronicle())) return;
  // A chronicle's data is the open scene's story's (also while its Plan tab is shown).
  const doc = inChronicle() ? `c:${state.chronicle.rev}:${state.chronicle.scene.id}:${sceneTab()}` : `t:${state.tale.rev}`;
  const key = [doc, state.cursor, state.turns.length, state.generating].join("|");
  if (key === scrKey) return;
  scrKey = key;
  loadScripts();
}

async function loadScripts() {
  try { scr = await api("/api/scripts"); } catch (e) { $("scr-status").textContent = e.message; return; }
  renderScripts();
}

const scrItems = () => (scr ? scr.scripts.items : []);
const scrCurrent = () => scrItems().find((s) => s.id === scrSel) || null;
const scrName = (s) => s.name.trim() || `Script ${scrItems().findIndex((x) => x.id === s.id) + 1}`;  // by id: a save replaces the items

function scriptRunItems(runs) {
  if (!runs || !runs.length) return [el("div", { class: "muted" }, "No scripts ran.")];
  return runs.map((r) => {
    if (r.note) return el("div", { class: "script-run overlap" }, `⚠ ${r.hook}: ${r.note}`);
    if (r.skipped) return el("div", { class: "script-run muted" }, el("b", {}, `${r.script} · ${r.hook}`), ` · ${r.skipped}`);
    const changed = r.changed && r.changed.length ? ` · changed ${r.changed.map((c) => SECTION_LABEL[c] || c).join(", ")}` : "";
    return el("div", { class: `script-run${r.error ? " failed" : ""}` },
      el("div", {}, el("b", {}, r.script ? `${r.script} · ${r.hook}` : r.hook),
        r.error ? "" : ` · ${Math.round((r.duration_s || 0) * 1000)} ms${changed || (r.text_changed ? " · changed the text" : "")}${r.stop ? " · stop" : ""}`),
      r.error ? el("div", { class: "warning" }, r.error) : null,
      r.message ? el("div", {}, `📜 ${r.message}`) : null,
      r.logs && r.logs.length ? el("pre", {}, r.logs.join("\n"))
        : r.error ? null : el("div", { class: "muted" }, "No log lines (the script did not call log())."));
  });
}
const SECTION_LABEL = { system: "the system part", lore: "World Lore", story: "Recent Story", authors_note: "the Author's Note", whole: "the whole context" };

function updateScrSize() {
  const code = $("scr-code").value;
  $("scr-size").textContent = code ? `${(code.length / 1024).toFixed(1)} KB` : "empty";
}

function renderScrList() {
  const items = scrItems();
  const move = (i, d) => {
    const list = scr.scripts.items;
    [list[i], list[i + d]] = [list[i + d], list[i]];
    renderScripts();
    saveScriptsNow();
  };
  const stop = (f) => (e) => { e.stopPropagation(); f(); };
  $("scr-list").replaceChildren(
    ...(items.length ? [] : [el("p", { class: "muted" }, "No scripts. Add one manually, or with Use script in Manage scripts….")]),
    ...items.map((row, i) => {
      // The row's script as it is now: a save replaces scr, so the item drawn here may be stale.
      const id = row.id, cur = () => scrItems().find((x) => x.id === id) || row;
      const s = row;
      const on = el("input", { type: "checkbox", title: "Run this script" });
      on.checked = s.enabled;
      on.addEventListener("change", () => { cur().enabled = on.checked; saveScriptsNow(); renderScrList(); });
      const name = el("input", { class: "scr-name grow", placeholder: `Script ${i + 1}`, spellcheck: "false",
        title: "The script's name (shown in messages and in Last run)" });
      name.value = s.name;
      name.addEventListener("focus", () => { if (scrSel !== s.id) { scrSel = s.id; renderScrEditor(); markScrSelected(); } });
      name.addEventListener("change", () => { cur().name = name.value.trim(); saveScriptsNow(); });
      const size = ["library", "input", "context", "output"].reduce((n, h) => n + (s[h] || "").length, 0);
      const pkg = s.package_info;
      // A script with no package and no code (left from the old + Add script): it can only go.
      const empty = !s.package && !size;
      const meta = s.missing ? "⚠ package missing"
        : pkg ? `${pkg.name} @ ${pkg.short}${pkg.kind === "snapshot" ? " (not from a repository)" : ""}`
        : size ? `${(size / 1024).toFixed(0)} KB, no package` : "No code: remove this script";
      const del = el("button", { class: "danger", title: "Remove this script", onclick: stop(async () => {
        // Numbered as in the list (from 1), with the name when it has one.
        const named = cur().name.trim();
        if (!(await ask(`Delete script ${i + 1}${named ? `: “${named}”` : ""}? Its saved state goes on every turn (its package stays installed).`, { ok: "Delete", danger: true }))) return;
        scr.scripts.items = scr.scripts.items.filter((x) => x.id !== id);
        if (scrSel === id) scrSel = null;
        // The focus is back on this row's ✕, and renderScripts keeps a list that has the focus.
        if (document.activeElement && $("scr-list").contains(document.activeElement)) document.activeElement.blur();
        renderScripts();
        saveScriptsNow();
      }) }, "✕");
      // ↑ ↓ ✕ show on the selected row (CSS); a script with no code always shows its ✕.
      const tools = el("span", { class: `scr-tools${empty ? " always" : ""}` },
        empty ? null : el("button", { title: "Run earlier", disabled: i === 0, onclick: stop(() => move(i, -1)) }, "↑"),
        empty ? null : el("button", { title: "Run later", disabled: i === items.length - 1, onclick: stop(() => move(i, 1)) }, "↓"),
        del);
      const link = pkg && pkg.kind === "snapshot" && !s.missing ? el("div", { class: "scr-link" },
        el("button", { title: "Run this script from the repository version of its code instead of the code imported with it (its state is kept)",
          onclick: stop(() => openPackages(s.id, "", "", { link: true })) }, "Link to repository version…")) : null;
      return el("div", { class: `scr-item${s.id === scrSel ? " selected" : ""}${s.enabled ? "" : " off"}`, "data-id": s.id,
          onclick: (e) => { if (e.target === on || scrSel === s.id) return; scrSel = s.id; renderScripts(); } },
        el("span", { class: "scr-order muted", title: "Order: the scripts run top to bottom" }, `${i + 1}.`),
        on, name,
        el("span", { class: `scr-meta ${s.missing ? "warning" : "muted"}` }, meta),
        tools, link);
    }));
}

function markScrSelected() {
  for (const row of document.querySelectorAll("#scr-list .scr-item")) row.classList.toggle("selected", row.dataset.id === scrSel);
}

function renderScrEditor() {
  const s = scrCurrent();
  $("scr-editor").hidden = !s;
  if (!s) return;
  for (const b of document.querySelectorAll("#scr-hooks button")) {
    const h = b.dataset.hook;
    b.classList.toggle("active", h === scrHook);
    b.textContent = HOOK_LABEL[h] + ((s[h] || "").trim() ? " •" : "");
  }
  if (document.activeElement !== $("scr-code") || $("scr-code").dataset.script !== s.id) {
    $("scr-code").value = s[scrHook] || "";
    $("scr-code").dataset.script = s.id;
  }
  $("scr-hook-hint").textContent = HOOK_HINT[scrHook];
  $("scr-editing").textContent = `Code of ${scrName(s)} (read-only)`;
  renderScrPackage(s);
  updateScrSize();
  const st = (scr.states || {})[s.id];
  $("scr-state-of").textContent = scrName(s);
  $("scr-state").textContent = `state = ${JSON.stringify(st || {}, null, 2)}`;
}

// The selected script's package: where its code comes from, and the actions on it.
// A script is never switched to another package (2026-12-15: it would inherit state it
// does not understand); a snapshot script can be linked to its repository version.
let scrUpdates = null;  // { script, commits } after "Check for updates"
function renderScrPackage(s) {
  const pkg = s.package_info, ref = s.package;
  const box = [];
  if (s.missing) {
    box.push(el("div", { class: "warning" }, `⚠ This script cannot run: ${s.missing}. Generation is refused while it is on.`));
  }
  if (pkg) {
    const from = pkg.kind === "snapshot" ? `not from a repository (the code this ${scrOwner()} had before packages)`
      : pkg.kind === "local" ? `a clone on this PC: ${pkg.where}` : pkg.where;
    box.push(el("div", {}, el("b", {}, pkg.name), ` @ ${pkg.short}`,
      pkg.source.ref ? el("span", { class: "muted" }, ` (${pkg.source.ref})`) : null,
      el("span", { class: "muted" }, ` · ${from}`),
      pkg.upstream ? el("span", { class: "muted" }, ` · based on ${pkg.upstream}`) : null));
    if (pkg.based_on) box.push(el("div", { class: "muted" }, `Based on: ${pkg.based_on}`));
    if (pkg.notes) box.push(el("div", { class: "muted", style: "white-space: pre-wrap" }, `Notes: ${pkg.notes}`));
    if (pkg.kind === "snapshot") {
      box.push(el("div", { class: "muted" }, "Other PCs cannot install this package. Link to repository version… (on the script's row) moves the script onto a repository commit; its state is kept."));
    }
  } else if (ref) {
    box.push(el("div", {}, el("b", {}, ref.id), ` @ ${ref.commit.slice(0, 7)}`,
      el("span", { class: "muted" }, ` · ${ref.source.url || ref.source.path || ""}`)));
  } else {
    box.push(el("div", { class: "muted" }, s.library || s.input || s.context || s.output
      ? `Code of its own (moved into a package when the ${scrOwner()} is saved).` : "No code: remove this script (✕ on its row)."));
  }
  const actions = el("div", { class: "row" });
  if (s.missing && ref && s.builtin) {
    actions.append(el("button", { class: "primary", title: "This commit is shipped with the app: installed from it, no network needed",
      onclick: () => installMissingBuiltin(s) }, "Install…"));
  } else if (s.missing && ref && (ref.source.url || ref.source.path)) {
    actions.append(el("button", { class: "primary", onclick: () => openPackages(s.id, ref.source.url || ref.source.path, ref.commit) }, "Install…"));
  }
  if (s.missing && s.enabled) {
    actions.append(el("button", { onclick: () => { s.enabled = false; saveScriptsNow(); } }, "Switch off"));
  }
  if (pkg && pkg.kind !== "snapshot") {
    actions.append(el("button", { onclick: () => checkUpdates(s) }, "Check for updates"));
  }
  if (actions.childElementCount) box.push(actions);
  if (scrUpdates && scrUpdates.script === s.id) {
    const list = scrUpdates.commits;
    box.push(list.length ? el("div", { class: "pkg-commits" },
      el("div", { class: "muted" }, `${list.length} newer commit${list.length === 1 ? "" : "s"} on ${pkg?.source.ref || "the default branch"} (newest first). This ${scrOwner()} only:`),
      ...list.map((c) => el("div", { class: "pkg-item" },
        el("code", {}, c.commit.slice(0, 7)), el("span", { class: "muted" }, (c.date || "").slice(0, 10)),
        el("span", { class: "grow" }, c.message || ""),
        el("button", { onclick: () => applyUpdate(s, c.commit) }, "Use this")))) : el("div", { class: "muted" }, "Up to date."));
  }
  $("scr-package").replaceChildren(...box);
}

async function checkUpdates(s) {
  $("scr-status").textContent = "Looking for newer commits…";
  try {
    const r = await api("/api/scripts/updates", { script_id: s.id });
    scrUpdates = { script: s.id, commits: r.commits };
    $("scr-status").textContent = "";
  } catch (e) { $("scr-status").textContent = e.message; return; }
  renderScrEditor();
}

async function applyUpdate(s, commit) {
  await flushScripts();
  $("scr-status").textContent = `Installing ${commit.slice(0, 7)}…`;
  try {
    const r = await api("/api/scripts/update", { script_id: s.id, commit });
    state = r.state; scr = r.scripts; scrUpdates = null;
    $("scr-status").textContent = "";
    showStatus(`“${scrName(s)}” now runs ${r.package.name} @ ${r.package.short} (in this ${scrOwner()} only).`);
    render(); renderScripts();
  } catch (e) { $("scr-status").textContent = e.message; }
}

async function installMissingBuiltin(s) {
  await flushScripts();
  $("scr-status").textContent = "Installing…";
  try {
    const r = await api("/api/scripts/install_builtin", { script_id: s.id });
    state = r.state; scr = r.scripts; scrUpdates = null;
    $("scr-status").textContent = "";
    showStatus(`Installed ${r.package.name} @ ${r.package.short} (built in).`);
    render(); renderScripts();
  } catch (e) { $("scr-status").textContent = e.message; }
}

// ---- The Manage scripts dialog (the packages; 2026-12-15) -------------------
// Three ways in. Manage scripts… ("add"): Use script adds a script that runs an
// installed package. Install… on a script whose package is missing ("script"): the
// dialog opens at its repository and commit, and installs for that script. Link to
// repository version… on a snapshot script ("link"): only the packages from a
// repository that match the snapshot, each with Link; its state is kept.

let pkgFor = null;      // the script with the missing package, or the one being linked
let pkgMode = "add";    // "add" | "script" | "link"
let pkgPreview = null;  // the result of Look up
let pkgData = { packages: [], errors: {} };

async function openPackages(scriptId = null, location = "", commit = "", { link = false } = {}) {
  await flushScripts();
  pkgFor = scriptId;
  pkgMode = link ? "link" : scriptId ? "script" : "add";
  pkgPreview = null;
  $("pkg-preview").replaceChildren();
  $("pkg-status").textContent = "";
  const s = scrItems().find((x) => x.id === scriptId);
  const snap = link && s ? s.package_info : null;
  if (location) { $("pkg-location").value = location; $("pkg-ref").value = commit; }
  else if (snap && /^(https?:\/\/|git@)/i.test((snap.based_on || "").trim())) { $("pkg-location").value = snap.based_on.trim(); $("pkg-ref").value = ""; }
  $("pkg-for").textContent = !s ? "" : link ? `link “${scrName(s)}” to a repository version` : `for the script “${scrName(s)}”`;
  $("pkg-link-note").hidden = !link;
  if (link) {
    $("pkg-link-note").textContent = `“${s ? scrName(s) : "This script"}” runs the code imported with this ${scrOwner()}`
      + `${snap ? ` (${snap.name} @ ${snap.short}, not from a repository)` : ""}. Link it to the repository version of the same script:`
      + " it then runs that commit instead, and keeps its state. Listed: the installed packages whose name or “based on” matches.";
  }
  $("pkg-remove-row").hidden = link;
  $("packages-dialog").showModal();
  await loadPackages();
  if (location) lookupPackage();
}

async function loadPackages() {
  try { pkgData = await api("/api/packages"); } catch (e) { $("pkg-status").textContent = e.message; return; }
  renderPackages();
}

// Link to repository version…: a package from a repository whose name is the
// snapshot's without "-snapshot", or whose repository URL or name is its "based on"
// (any case). Never another snapshot.
function linkCandidate(p, snap) {
  if (!snap || p.kind === "snapshot") return false;
  const low = (x) => String(x || "").trim().toLowerCase();
  const norm = (u) => low(u).replace(/\.git$/, "").replace(/\/+$/, "");
  // The snapshot's name, and its id without "-snapshot" ("four-boxes-snapshot"); the
  // candidate's name, id, and name as an id ("Four Boxes" -> "four-boxes").
  const slugOf = (x) => low(x).replace(/[^a-z0-9]+/g, "-").replace(/^-|-$/g, "");
  const bases = new Set([low(snap.name).replace(/[-_\s]*snapshot$/, ""), slugOf(snap.name), low(snap.id).replace(/-snapshot$/, "")].filter(Boolean));
  if ([low(p.name), low(p.id), slugOf(p.name)].some((x) => x && bases.has(x))) return true;
  const on = norm(snap.based_on);
  if (!on) return false;
  const src = p.source || {};
  const url = norm(src.url || src.path || p.where);
  return on === low(p.name) || (!!url && (on === url || on.includes(url)));
}
const pkgUsedHere = (id, commit) => scrItems().some((x) => x.package && x.package.id === id && x.package.commit === commit);
const pkgScript = () => scrItems().find((x) => x.id === pkgFor) || null;

function renderPackages() {
  const s = pkgScript();
  const link = pkgMode === "link";
  const snap = link && s ? s.package_info : null;
  const list = link ? pkgData.packages.filter((p) => linkCandidate(p, snap)) : pkgData.packages;
  const errs = Object.entries(pkgData.errors || {}).map(([k, v]) => el("div", { class: "warning" }, `${k}: ${v}`));
  renderBuiltins();
  $("pkg-list").replaceChildren(...errs,
    ...(list.length ? [] : [el("p", { class: "muted" }, link
      ? `No installed package from a repository matches “${snap ? snap.name : "this script"}” by name or “based on”. Install it from its repository below.`
      : "No packages installed yet: install one from a repository below.")]),
    ...list.map((p) => {
      const used = p.used_by.length ? `used by ${p.used_by.join(", ")}` : "not used by a saved tale or chronicle";
      return el("div", { class: "pkg-item" },
        el("b", {}, p.name), el("code", {}, p.short),
        pkgUsedHere(p.id, p.source.commit) ? el("span", { class: "role-tag" }, "in use here") : null,
        el("span", { class: "muted grow" }, `${p.kind === "snapshot" ? "not from a repository" : p.where}${p.source.ref ? ` (${p.source.ref})` : ""}${p.based_on ? ` · based on ${p.based_on}` : ""} · ${used}`),
        link ? el("button", { class: "primary", onclick: () => linkPackage(p) }, "Link")
          : el("button", { title: `Add a script at the end of this ${scrOwner()}'s list that runs ${p.name} @ ${p.short}`,
            onclick: () => addPackageScript(p) }, "Use script"),
        link || p.used_by.length ? null : el("button", { class: "danger", onclick: () => removePackages([{ id: p.id, commit: p.source.commit }]) }, "Remove"));
    }));
}

// The packages shipped with the app (section 18): install with no network.
function renderBuiltins() {
  const s = pkgScript();
  const link = pkgMode === "link";
  const snap = link && s ? s.package_info : null;
  const list = (pkgData.builtin || []).filter((b) => !link || linkCandidate(b, snap));
  $("pkg-builtin-box").hidden = link && !list.length;
  $("pkg-builtin").replaceChildren(
    ...(list.length ? [] : [el("p", { class: "muted" }, "None in this copy of the app.")]),
    ...list.map((b) => {
      const installed = pkgData.packages.find((p) => p.id === b.id && p.source.commit === b.source.commit);
      const hooks = Object.entries(b.hooks || {}).map(([h, v]) => `${HOOK_LABEL[h]}: ${v.file || "stub"}`).join(", ");
      const buttons = b.damaged ? [] : link ? [
        el("button", { class: "primary", onclick: () => (installed ? linkPackage(installed) : linkPackage(b, () => installBuiltin(b, "link"))) },
          installed ? "Link" : "Install and link")] : [
        el("button", { class: installed ? "" : "primary", title: `Add a script at the end of this ${scrOwner()}'s list that runs it`,
          onclick: () => (installed ? addPackageScript(installed) : installBuiltin(b, "add")) }, installed ? "Use script" : "Install and use"),
        installed ? null : el("button", { onclick: () => installBuiltin(b, null) }, "Install")];
      const notice = el("details", { class: "pkg-notice" }, el("summary", {}, "Notice"),
        el("pre", {}, b.notice || "(no NOTICE.md)"));
      return el("div", { class: "pkg-item" },
        el("b", {}, b.name), b.short ? el("code", {}, b.short) : null,
        installed && pkgUsedHere(b.id, b.source.commit) ? el("span", { class: "role-tag" }, "in use here") : null,
        el("span", { class: "muted grow" }, `${b.where || ""}${b.source && b.source.ref ? ` (${b.source.ref})` : ""}${b.upstream ? ` · based on ${b.upstream}` : ""}${installed ? " · installed" : ""}`),
        ...buttons,
        b.damaged ? el("div", { class: "warning", style: "flex-basis: 100%" }, `Damaged, cannot be installed: ${b.damaged}`) : null,
        hooks ? el("div", { class: "muted", style: "flex-basis: 100%" }, hooks) : null,
        el("div", { style: "flex-basis: 100%" }, notice));
    }));
}

// What an install did with the package, for the status line. `use`: null (install only),
// "add" (a new script runs it), "script" (the script whose package was missing), "link".
function installedText(r, use) {
  const s = pkgScript();
  const name = s ? `“${scrName(s)}”` : "the script";
  return `Installed ${r.package.name} @ ${r.package.short}${use === "add" ? ", run by a new script at the end of the list"
    : use === "script" ? `, used for ${name}` : use === "link" ? `; ${name} runs it now and keeps its state` : ""}.`;
}
function installBody(use) {
  return { script_id: use === "script" || use === "link" ? pkgFor : null, add_script: use === "add", guard: scr ? scr.guard : null };
}
function afterInstall(r, use) {
  pkgData = r.packages; state = r.state; scr = r.scripts; scrUpdates = null;
  if (r.package.script_id) scrSel = r.package.script_id;
  else if (use === "script" || use === "link") scrSel = pkgFor;
  render(); renderScripts(); renderPackages();
  const msg = installedText(r, use);
  if (use) { $("packages-dialog").close(); showStatus(msg); } else $("pkg-status").textContent = msg;
}

async function installBuiltin(b, use) {
  await flushScripts();
  $("pkg-status").textContent = "Installing…";
  try {
    afterInstall(await api("/api/packages/install_builtin", { id: b.id, commit: b.source.commit, ...installBody(use) }), use);
  } catch (e) { $("pkg-status").textContent = e.message; }
}

// Add script manually… (section 18): the four hooks pasted become a package of
// their own (a snapshot, "not from a repository"), run by a new script here.
function openCodePackage() {
  for (const id of ["cpk-name", "cpk-library", "cpk-input", "cpk-context", "cpk-output", "cpk-based-on", "cpk-notes"]) $(id).value = "";
  $("cpk-status").textContent = "";
  $("code-pkg-dialog").showModal();
  $("cpk-name").focus();
}

async function saveCodePackage() {
  const body = { name: $("cpk-name").value.trim(), library: $("cpk-library").value, input: $("cpk-input").value,
    context: $("cpk-context").value, output: $("cpk-output").value, based_on: $("cpk-based-on").value.trim(),
    notes: $("cpk-notes").value.trim(), add_script: true, guard: scr ? scr.guard : null };
  if (!body.name) { $("cpk-status").textContent = "Give the script a name."; return; }
  await flushScripts();
  $("cpk-status").textContent = "Saving…";
  try {
    const r = await api("/api/packages/from_code", body);
    pkgData = r.packages; state = r.state; scr = r.scripts; scrUpdates = null;
    if (r.package.script_id) scrSel = r.package.script_id;
    render(); renderScripts();
    if ($("packages-dialog").open) renderPackages();
    $("code-pkg-dialog").close();
    showStatus(`Saved ${r.package.name} @ ${r.package.short}, run by the new script “${r.package.name}”.`);
  } catch (e) { $("cpk-status").textContent = e.message; }
}

// Manage scripts › Use script: a new script at the end of the list runs the package.
async function addPackageScript(p) {
  await flushScripts();
  $("pkg-status").textContent = "Adding the script…";
  try {
    const r = await api("/api/scripts/add", { id: p.id, commit: p.source.commit, guard: scr ? scr.guard : null });
    state = r.state; scr = r.scripts; scrUpdates = null; scrSel = r.script_id;
    render(); renderScripts();
    $("packages-dialog").close();
    showStatus(`Added a script running ${p.name} @ ${p.short}, at the end of the list.`);
  } catch (e) { $("pkg-status").textContent = e.message; }
}

// Link to repository version…: asks, naming both packages; `install` installs first
// (a built-in or a repository commit not installed yet), else the installed `p` is used.
async function linkPackage(p, install = null) {
  const s = pkgScript();
  if (!s) return;
  const from = s.package_info ? ` (${s.package_info.name} @ ${s.package_info.short})` : "";
  if (!(await ask(`Run “${scrName(s)}” on ${p.name} @ ${p.short} instead of its imported code${from}? Its state is kept.`,
    { ok: install ? "Install and link" : "Link" }))) return;
  if (install) { await install(); return; }
  await usePackage(p);
}

async function usePackage(p) {
  const s = pkgScript();
  try {
    const r = await api("/api/scripts/package", { script_id: pkgFor, id: p.id, commit: p.source.commit });
    state = r.state; scr = r.scripts; scrUpdates = null;
    render(); renderScripts();
    $("packages-dialog").close();
    showStatus(`${s ? `“${scrName(s)}”` : "The script"} now runs ${p.name} @ ${p.short}. Its state is kept.`);
  } catch (e) { $("pkg-status").textContent = e.message; }
}

async function removePackages(refs = null) {
  if (!(await ask(refs ? "Remove this package from this PC?" : "Remove every installed package commit that no saved tale or chronicle uses?", { ok: "Remove", danger: true }))) return;
  try {
    const r = await api("/api/packages/remove", { refs });
    pkgData = r.packages;
    renderPackages();
    const clones = r.cache_removed ? `${r.cache_removed} unused cached ${r.cache_removed === 1 ? "clone" : "clones"}` : "";
    $("pkg-status").textContent = r.removed.length ? `Removed: ${r.removed.join(", ")}${clones ? `, and ${clones}` : ""}.`
      : clones ? `Removed ${clones}.` : "Nothing to remove.";
  } catch (e) { $("pkg-status").textContent = e.message; }
}

async function lookupPackage() {
  const location = $("pkg-location").value.trim();
  if (!location) return;
  $("pkg-status").textContent = "Looking it up…";
  try {
    pkgPreview = await api("/api/packages/preview", { location, ref: $("pkg-ref").value.trim() });
    $("pkg-status").textContent = "";
  } catch (e) { pkgPreview = null; $("pkg-status").textContent = e.message; }
  renderPreview();
}

function renderPreview() {
  const pv = pkgPreview;
  if (!pv) { $("pkg-preview").replaceChildren(); return; }
  const rows = [];
  const pick = {};
  for (const hook of ["library", "input", "context", "output"]) {
    const guess = pv.hooks[hook];
    const sel = el("select", {},
      el("option", { value: "" }, "(none)"),
      el("option", { value: "@stub" }, "a stub (code typed here)…"),
      ...pv.files.map((f) => el("option", { value: f }, f)));
    sel.value = guess ? guess.file : "";
    const stub = el("textarea", { rows: 4, spellcheck: "false", hidden: true,
      placeholder: `e.g. InnerSelf("${hook}");
const modifier = (text) => {
  return { text };
};
modifier(text);` });
    sel.addEventListener("change", () => { stub.hidden = sel.value !== "@stub"; });
    pick[hook] = { sel, stub };
    rows.push(el("label", {}, HOOK_LABEL[hook]), el("div", {}, sel, stub));
  }
  const name = el("input", { value: pv.name, spellcheck: "false", title: "The package's name, shown in the Scripts tab" });
  const s = pkgScript();
  const install = async (use) => {
    const hooks = {};
    for (const [hook, { sel, stub }] of Object.entries(pick)) {
      if (sel.value === "@stub") { if (stub.value.trim()) hooks[hook] = { stub: stub.value }; }
      else if (sel.value) hooks[hook] = { file: sel.value };
    }
    await flushScripts();
    $("pkg-status").textContent = "Installing…";
    try {
      const r = await api("/api/packages/install", { location: pv.location, ref: pv.ref, commit: pv.commit, hooks,
        name: name.value.trim(), ...installBody(use) });
      pkgPreview = null; $("pkg-preview").replaceChildren();
      afterInstall(r, use);
    } catch (e) { $("pkg-status").textContent = e.message; }
  };
  const already = pv.installed.find((p) => p.source.commit === pv.commit);
  const use = pkgMode === "link"
    ? el("button", { class: "primary", onclick: () => linkPackage({ name: name.value.trim() || pv.name, short: pv.short }, () => install("link")) }, "Install and link")
    : pkgMode === "script" && s ? el("button", { class: "primary", onclick: () => install("script") }, `Install and use for “${scrName(s)}”`)
    : el("button", { class: "primary", title: `Install, then add a script at the end of this ${scrOwner()}'s list that runs it`, onclick: () => install("add") }, "Install and use");
  $("pkg-preview").replaceChildren(
    el("div", {}, el("b", {}, pv.location), ` at `, el("code", {}, pv.short), pv.ref ? ` (${pv.ref})` : " (default branch)",
      already ? el("span", { class: "muted" }, " · already installed") : null),
    pv.files.length ? null : el("div", { class: "warning" }, "No .js files in this repository at this commit."),
    el("div", { class: "muted" }, "Which file each hook runs (found by file name; change it if it is wrong). A hook whose code is not in the repository can get a stub."),
    el("div", { class: "pkg-hooks" }, ...rows, el("label", {}, "Name"), name),
    el("div", { class: "row" }, use, el("button", { onclick: () => install(null) }, "Install only")));
}

$("scr-packages").addEventListener("click", () => openPackages(null));
$("pkg-lookup").addEventListener("click", lookupPackage);
$("pkg-location").addEventListener("keydown", (e) => { if (e.key === "Enter") lookupPackage(); });
$("pkg-ref").addEventListener("keydown", (e) => { if (e.key === "Enter") lookupPackage(); });
$("pkg-remove-unused").addEventListener("click", () => removePackages(null));
$("scr-from-code").addEventListener("click", () => { if (scr) openCodePackage(); });
$("cpk-save").addEventListener("click", saveCodePackage);

function renderScripts() {
  if (!scr) return;
  if (!scrCurrent()) scrSel = scrItems()[0]?.id ?? null;
  $("scr-enabled").checked = scr.scripts.enabled;
  // Keep a name being typed: the list is redrawn only when no name box has the cursor.
  if (!$("scr-list").contains(document.activeElement)) renderScrList(); else markScrSelected();
  renderScrEditor();
  $("scr-last").replaceChildren(...scriptRunItems(scr.last));
  // The scripts' cards are Lore (World Info): they are shown (and taken over) there.
  const n = scr.cards.length + scr.removed.length;
  $("scr-cards").replaceChildren(el("div", { class: "muted" },
    n ? `${n} card${n === 1 ? "" : "s"} managed by scripts here: ` : "No cards managed by scripts here. ",
    n ? el("a", { href: "#", onclick: (e) => { e.preventDefault(); showTab("wi"); } }, "see Lore") : null));
}

async function adoptCard(card) {
  await flushContext();
  try {
    const r = await api("/api/world_info/adopt", { id: card.id });
    state = r.state;
    scr = r.scripts;
    ctx = r.context;
    wiSelected = r.entry.id;
    renderContext();
    render();
    renderScripts();
    showStatus(`“${r.entry.title || "untitled"}” is your card now (Lore tab): edit it there. It no longer changes with Undo or branches.`);
  } catch (e) { showStatus(e.message, "error"); }
}

function saveScriptsNow() {
  clearTimeout(scrTimer);
  scrTimer = null;
  if (!scr) return scrSaving;
  // The code comes from packages: only order, names, switches and packages are sent.
  const items = scr.scripts.items.map(({ id, name, enabled, package: pkg }) => (pkg ? { id, name, enabled, package: pkg } : { id, name, enabled }));
  const body = { scripts: { enabled: scr.scripts.enabled, items }, guard: scr.guard };
  scrSaving = scrSaving.then(async () => {
    try {
      const r = await api("/api/scripts", body);
      state = r.state;
      const typed = scr.scripts;  // keep a name being typed
      scr = { ...r.scripts, scripts: scrTimer ? typed : r.scripts.scripts };
      if (!scrTimer) $("scr-status").textContent = "";
      renderTopbar();
      renderTaleBar();
      renderScripts();
    } catch (e) {
      $("scr-status").textContent = `Not saved: ${e.message}`;
      if (e.status === 409) showStatus(e.message, "error");
    }
  });
  return scrSaving;
}

function flushScripts() { return scrTimer ? saveScriptsNow() : scrSaving; }

for (const b of document.querySelectorAll("#scr-hooks button")) {
  b.addEventListener("click", () => {
    const s = scrCurrent();
    if (!s) return;
    scrHook = b.dataset.hook;
    $("scr-code").value = s[scrHook] || "";
    renderScrEditor();
  });
}
$("scr-enabled").addEventListener("change", (e) => {
  if (!scr) return;
  scr.scripts.enabled = e.target.checked;
  saveScriptsNow();
});

// ---------------------------------------------------------------------------
// Export for discussion (docs/plans/2026-11-19-discussion-export.md)
// ---------------------------------------------------------------------------

let expResult = null, expTimer = null, expSeq = 0;
const turnNumber = (t) => state.turns.findIndex((x) => x.id === t.id) + 1;

function expOptions() {
  const o = { world_info: $("exp-wi").value };
  for (const box of document.querySelectorAll("#export-dialog [data-opt]")) o[box.dataset.opt] = box.checked;
  return o;
}

let expKind = "tale";  // what the Export for discussion dialog exports: "tale" or "chronicle"
function expScope() {
  const mode = $("exp-mode").value;
  const scope = expKind === "chronicle"
    ? { kind: mode === "all" ? $("exp-scope").value : "range", branch: $("exp-branch").value || null }
    : { branch: $("exp-branch").value || null };
  if (mode === "range") { scope.start = $("exp-start").value || null; scope.end = $("exp-end").value || null; }
  if (mode === "last") scope.last = $("exp-last").value || null;
  return scope;
}

function expModeShown() {
  $("exp-range").hidden = $("exp-mode").value !== "range";
  $("exp-last-box").hidden = $("exp-mode").value !== "last";
}

// `range`: {start} / {end} from a turn's buttons (on the current branch).
const expLoaded = { tale: false, chronicle: false };  // the remembered options were applied
async function openExport(range = null) {
  if (!state || (state.view !== "story" && !inChronicle())) return;
  await flushContext();
  const kind = inChronicle() ? "chronicle" : "tale";
  const switched = kind !== expKind;
  if (switched) { expResult = null; expKind = kind; }
  // A chronicle: the named branches of the open scene (its Play story), when it has any.
  $("exp-branch-box").hidden = kind !== "tale" && !(state.branches || []).length;
  $("exp-scope-box").hidden = kind !== "chronicle";
  $("exp-planning-box").hidden = kind !== "chronicle";
  const cur = activeBranch();
  $("exp-branch").replaceChildren(el("option", { value: "" }, cur ? `current story (${cur.name})` : "current story"),
    ...(state.branches || []).filter((b) => !b.active).map((b) => el("option", { value: b.id }, `${b.name} (${b.turns} turns)`)));
  if (range) {
    const prevStart = $("exp-mode").value === "range" && $("exp-branch").value === "" ? $("exp-start").value : "";
    $("exp-mode").value = "range";
    if (range.start) { $("exp-start").value = range.start; $("exp-end").value = ""; }
    if (range.end) { $("exp-end").value = range.end; $("exp-start").value = prevStart && +prevStart <= range.end ? prevStart : 1; }
  }
  expModeShown();
  // The options last used (remembered by the app, separately for tales and chronicles).
  const first = !expLoaded[kind] || switched;
  expLoaded[kind] = true;
  await refreshExport(first ? null : expOptions());
  if (first && expResult) {
    const o = expResult.options;
    $("exp-wi").value = o.world_info;
    for (const box of document.querySelectorAll("#export-dialog [data-opt]")) {
      box.checked = o[box.dataset.opt] ?? (box.dataset.opt === "script_cards" ? expResult.has_scripts : false);
    }
  }
  $("export-dialog").showModal();
  markExportRange();
}

async function refreshExport(options = expOptions(), remember = false) {
  const seq = ++expSeq;
  try {
    const r = await api(expKind === "chronicle" ? "/api/export_chronicle_text" : "/api/export_text",
      { scope: expScope(), options, remember });
    if (seq !== expSeq) return;  // a newer request is on its way
    expResult = r;
    $("exp-preview").value = r.text;
    $("exp-info").textContent = expKind === "chronicle"
      ? `~${r.token_estimate.toLocaleString()} tokens (estimate) · ${r.turn_count} turn(s) · ${r.filename}`
      : `~${r.token_estimate.toLocaleString()} tokens (estimate) · T${r.start}–T${r.end} of ${r.total} · ${r.filename}`;
    $("exp-info").className = "muted";
  } catch (e) {
    if (seq !== expSeq) return;
    $("exp-info").textContent = e.message;
    $("exp-info").className = "warning";
  }
}

function scheduleExport() {
  clearTimeout(expTimer);
  expTimer = setTimeout(() => refreshExport(), 250);
  markExportRange();
}

// While the dialog is open, the turns in its range are marked (2026-12-06): the
// range as the dialog holds it, on the story shown (the current branch only).
function markExportRange() {
  const turns = [...document.querySelectorAll("#story .turn[data-id]")];
  for (const box of turns) box.classList.remove("in-export-range");
  if (!$("export-dialog").open || $("exp-branch").value || preview || !storyLike()) return;
  const total = state.turns.length, mode = $("exp-mode").value;
  let from = 1, to = total;
  if (mode === "range") {
    from = Number($("exp-start").value) || 1;
    to = Number($("exp-end").value) || total;
  } else if (mode === "last") {
    from = total - (Number($("exp-last").value) || total) + 1;
  }
  const n = Object.fromEntries(state.turns.map((t, i) => [t.id, i + 1]));
  for (const box of turns) {
    const k = n[box.dataset.id];
    if (k && k >= from && k <= to) box.classList.add("in-export-range");
  }
}
$("export-dialog").addEventListener("close", markExportRange);

for (const id of ["exp-branch", "exp-scope", "exp-mode", "exp-wi"]) {
  $(id).addEventListener("change", () => { expModeShown(); scheduleExport(); });
}
for (const id of ["exp-start", "exp-end", "exp-last"]) $(id).addEventListener("input", scheduleExport);
for (const box of document.querySelectorAll("#export-dialog [data-opt]")) box.addEventListener("change", scheduleExport);
$("tale-export-text").addEventListener("click", () => openExport());
$("chronicle-export-text").addEventListener("click", () => openExport());

$("exp-download").addEventListener("click", async () => {
  await refreshExport(expOptions(), true);  // what is downloaded is what the options give now; they are kept
  if (!expResult) return;
  const a = el("a", { href: URL.createObjectURL(new Blob([expResult.text], { type: "text/markdown" })), download: expResult.filename });
  document.body.append(a);
  a.click();
  a.remove();
  setTimeout(() => URL.revokeObjectURL(a.href), 1000);
  showStatus(`Exported for discussion as ${expResult.filename} (your browser's download folder).`);
});

$("exp-copy").addEventListener("click", async () => {
  await refreshExport(expOptions(), true);
  if (!expResult) return;
  try {
    await navigator.clipboard.writeText(expResult.text);
    $("exp-info").textContent = `Copied (~${expResult.token_estimate.toLocaleString()} tokens).`;
  } catch {
    // No clipboard access here (e.g. VS Code's browser): select the text for Ctrl+C.
    const ta = $("exp-preview");
    ta.focus();
    ta.select();
    $("exp-info").textContent = "This browser does not allow copying from the page: the text is selected, press Ctrl+C.";
  }
});

// ---------------------------------------------------------------------------
// Preset tab
// ---------------------------------------------------------------------------

let presetData = { presets: [], errors: {}, sources: {}, builtins: {}, can_copy_to_builtin: false };
let presetsLoadedFor = null;
let presetEditing = null; // { replaceId: id | null }

// Reload the full preset list when the list of ids changes (save/delete/move/reload).
const presetsKey = () => (state ? state.presets.map((p) => p.id).join("|") : "");

async function loadPresets() {
  presetsLoadedFor = presetsKey();
  try { presetData = await api("/api/presets"); } catch (e) { showStatus(`Presets: ${e.message}`, "error"); return; }
  renderPresets();
}

function takePresets(r) {
  presetData = { presets: r.presets, errors: r.errors, sources: r.sources || {}, builtins: r.builtins || {},
    can_copy_to_builtin: !!r.can_copy_to_builtin };
}

const presetSource = (id) => (presetData.sources[id] || {}).source || "yours";

// "Verified <date>" or "From the model card" (section 8; a missing status reads as model_card).
const presetStatusText = (p) => p && p.status === "verified" ? `Verified ${p.verified_on || ""}`.trim() : "From the model card";

// Delete on yours, Go back to built-in on an edited built-in (section 8). Returns true when done.
async function deletePreset(id) {
  const edited = presetSource(id) === "edited built-in";
  const ok = edited
    ? await ask(`Go back to the built-in preset ${id}? Your edited copy (presets/${id}.json in the data folder) is deleted.`, { ok: "Go back to built-in", danger: true })
    : await ask(`Delete the preset ${id} (presets/${id}.json in the data folder)?`, { ok: "Delete", danger: true });
  if (!ok) return false;
  return !!(await presetAct("/api/presets/delete", { id }));
}

// Development only (a git checkout): the preset becomes a built-in, to be committed.
async function copyPresetToBuiltin(id) {
  if (!(await ask(`Write ${id} into the app folder's presets/${id}.json, to commit it as a built-in preset?`, { ok: "Copy to built-in" }))) return;
  if (!(await presetAct("/api/presets/copy_to_builtin", { id }))) return;
  showStatus(`Preset ${id} copied to the built-in presets.`);
  if (await ask(`${id} is now a built-in preset. Delete your copy, so the new built-in is used?`, { ok: "Delete my copy", cancel: "Keep it" })) {
    await presetAct("/api/presets/delete", { id });
  }
}

async function presetAct(path, body) {
  try {
    const r = await api(path, body);
    takePresets(r);
    state = r.state;
    presetsLoadedFor = presetsKey();
    render();
    renderPresets();
    return r;
  } catch (e) {
    showStatus(e.message, "error");
    return null;
  }
}

function renderPresets() {
  if (!state) return;
  const pi = state.preset_info;
  const active = presetData.presets.find((p) => p.id === state.preset);
  $("preset-active").replaceChildren(...[
    el("div", {}, "Active: ", el("b", {}, state.preset ?? "none"), el("span", { class: "muted" }, ` · ${pi.reason}`)),
    !state.preset && state.model ? el("div", { class: "warning" }, (state.warnings || []).join(" ")) : null,
    active ? el("div", { class: "muted" }, presetStatusText(active)) : null,
    active && active.notes ? el("div", { class: "notes" }, active.notes) : null,
  ].filter(Boolean));

  const ov = $("preset-override");
  const auto = pi.override ? "Auto (match by model)" : `Auto: ${state.preset ?? "none"}`;
  const opts = [["", auto], ...presetData.presets.map((p) => [p.id, p.id])];
  if (pi.override && !presetData.presets.some((p) => p.id === pi.override)) opts.push([pi.override, `${pi.override} (missing)`]);
  ov.replaceChildren(...opts.map(([v, label]) => el("option", { value: v }, label)),
    el("option", { value: EDIT_PRESETS }, "Edit in Settings…"));
  ov.value = pi.override ?? "";
  // Usable while a reply streams, like the other model settings (2026-12-18):
  // the running request keeps the preset it started with (its parser too).

  const errs = Object.entries(presetData.errors || {});
  $("preset-errors").replaceChildren(...errs.map(([f, e]) => el("div", { class: "warning" }, `Preset ${f} skipped: ${e}`)));

  const n = presetData.presets.length;
  $("preset-list").replaceChildren(...(n ? presetData.presets.map((p, i) => el("div", { class: `preset-row${p.id === state.preset ? " active" : ""}` },
    el("span", {}, p.id),
    el("span", { class: `preset-source${(presetData.sources[p.id] || {}).builtin_changed ? " warn-text" : ""}`,
      title: { "built-in": "Comes with the app (read-only): saving an edit makes your own copy",
        "edited built-in": "Your edited copy of a built-in preset, used instead of it",
        yours: "Your own preset, in the data folder" }[presetSource(p.id)] }, presetSource(p.id)),
    el("span", { class: `preset-status${p.status === "verified" ? " verified" : ""}`,
      title: p.status === "verified" ? "Checked on a real server (status in the preset file)"
        : "Values taken from the model card, not yet checked on a real server" },
      p.status === "verified" ? `verified ${p.verified_on || ""}`.trim() : "model card"),
    el("span", { class: "match", title: "regex patterns matched against the model id" }, (p.match || []).join("  ·  ") || "(no patterns: only usable as an override)"),
    el("button", { title: "match earlier", disabled: i === 0, onclick: () => presetAct("/api/presets/move", { id: p.id, delta: -1 }) }, "↑"),
    el("button", { title: "match later", disabled: i === n - 1, onclick: () => presetAct("/api/presets/move", { id: p.id, delta: 1 }) }, "↓"),
    el("button", { onclick: () => openPresetEditor(p, p.id) }, "Edit"),
    el("button", { title: "copy as a new preset", onclick: () => {
      const copy = structuredClone(p);
      delete copy.based_on_builtin;
      openPresetEditor({ ...copy, id: `${p.id}-copy` }, null);
    } }, "Duplicate"),
    presetData.can_copy_to_builtin && presetSource(p.id) !== "built-in"
      ? el("button", { title: "Development: write this preset into the app folder's presets/ to commit it", onclick: () => copyPresetToBuiltin(p.id) }, "Copy to built-in")
      : null,
    presetSource(p.id) === "edited built-in"
      ? el("button", { class: "danger", title: "Delete your edited copy and use the built-in preset again", onclick: () => deletePreset(p.id) }, "Go back to built-in")
      : presetSource(p.id) === "yours"
        ? el("button", { class: "danger", title: "Delete this preset", onclick: () => deletePreset(p.id) }, "✕")
        : null,
  )) : [el("p", { class: "muted" }, "No presets. Every model uses the fallback.")]));
}

// ---- preset editor: a form with labelled fields, or the preset file as JSON ----

// Tags may contain line breaks: shown as \n (and \t, \\) so they stay visible on one line.
const escTag = (s) => String(s ?? "").replace(/\\/g, "\\\\").replace(/\n/g, "\\n").replace(/\r/g, "\\r").replace(/\t/g, "\\t");
const unescTag = (t) => t.replace(/\\([\\nrt])/g, (_, c) => ({ "\\": "\\", n: "\n", r: "\r", t: "\t" })[c]);

// path: where the value lives in the preset; type decides the widget and the conversion.
// empty: what an empty field becomes ("delete" the key, null, or "").
const PRESET_FORM = [
  { title: "General", fields: [
    { path: "id", label: "Id", type: "text", hint: "The file name (presets/<id>.json in the data folder): lowercase letters, digits, . _ -" },
    { path: "match", label: "Matches models", type: "lines", hint: "Regular expressions, one per line, searched in the model id. (?i) ignores case. Without any, the preset is only used when chosen in the Preset drop-down." },
    { path: "notes", label: "Notes", type: "textarea", hint: "For you: where the values come from, what was verified." },
    { path: "max_output", label: "Max output (thinking on)", type: "int", empty: "delete", hint: "Default reply length in tokens with thinking on. Empty: 4096." },
    { path: "max_output_no_thinking", label: "Max output (thinking off)", type: "int", empty: "delete", hint: "Default reply length in tokens with thinking off. Empty: 512." },
  ] },
  { title: "Sampling", note: "Empty = not sent: the server's default applies.", fields: [
    { path: "sampling.temperature", label: "Temperature", type: "num", empty: "delete" },
    { path: "sampling.top_p", label: "Top P", type: "num", empty: "delete" },
    { path: "sampling.top_k", label: "Top K", type: "int", empty: "delete", hint: "0 usually means off" },
    { path: "sampling.min_p", label: "Min P", type: "num", empty: "delete" },
    { path: "sampling.repetition_penalty", label: "Repetition penalty", type: "num", empty: "delete", hint: "1.0 = off" },
    { path: "sampling.presence_penalty", label: "Presence penalty", type: "num", empty: "delete" },
    { path: "sampling.frequency_penalty", label: "Frequency penalty", type: "num", empty: "delete" },
    { path: "sampling.seed", label: "Seed", type: "int", empty: "delete", hint: "Fixed seed for repeatable output" },
  ] },
  { title: "Thinking", fields: [
    { path: "reasoning.supported", label: "Model can think", type: "bool", def: false },
    { path: "reasoning.can_disable", label: "Thinking can be turned off", type: "bool", def: true, hint: "Off: the thinking checkbox stays on (e.g. GLM)." },
    { path: "reasoning.default_thinking", label: "Thinking on by default", type: "bool", def: false, hint: "The state when this preset becomes active" },
    { path: "reasoning.think_open", label: "Thinking starts with", type: "tag", empty: null, hint: "e.g. <think>" },
    { path: "reasoning.think_close", label: "Thinking ends with", type: "tag", empty: null, hint: "e.g. </think>" },
    { path: "reasoning.implicit_open", label: "Reply starts inside thinking", type: "select", def: "auto",
      options: [["auto", "auto: detect it (an end tag before any start tag)"], ["always", "always"], ["never", "never"]] },
    { path: "reasoning.strip_prefixes", label: "Remove at the start", type: "taglines", hint: "Leftovers of tags the server removed, one per line (e.g. thought\\n for Gemma)" },
    { path: "reasoning.thinking_trigger_in_system", label: "Trigger in the system turn", type: "tag", empty: null, hint: "Text that switches thinking on at the start of the system message (Gemma 4: <|think|>\\n). App template; in chat mode only with the option below." },
    { path: "reasoning.effort_param", label: "Effort parameter", type: "text", empty: null, hint: "Request field for the thinking effort; a dotted path goes into nested fields (chat_template_kwargs.reasoning_effort). Empty: no effort setting." },
    { path: "reasoning.effort_values", label: "Effort values", type: "csv", hint: "Comma-separated, e.g. low, high, max" },
    { path: "reasoning.default_effort", label: "Default effort", type: "text", empty: "delete", hint: "One of the effort values, sent when thinking is on and no effort is picked (GLM-5.3: high; its server default Max can think through the whole max output). Empty: nothing is sent." },
  ] },
  { title: "Server template (Chat API)", note: "Extra request fields, as JSON objects (merged into the request body).", fields: [
    { path: "chat_mode.thinking_on", label: "When thinking is on", type: "json", empty: "delete", hint: 'e.g. {"chat_template_kwargs": {"thinking": true}}' },
    { path: "chat_mode.thinking_off", label: "When thinking is off", type: "json", empty: "delete", hint: "Always set this too: server defaults differ from the docs" },
    { path: "chat_mode.extra_body", label: "Always", type: "json", empty: "delete" },
    { path: "chat_mode.prefill_thinking", label: "Reply prefill, thinking on", type: "tag", empty: null, hint: "Start of the reply the app writes for the model (e.g. <think>). Empty: none." },
    { path: "chat_mode.prefill_no_thinking", label: "Reply prefill, thinking off", type: "tag", empty: null },
    { path: "chat_mode.system_think_trigger", label: "Trigger in chat mode too", type: "bool", def: false, hint: "Also put the thinking trigger into the system message with the Chat API" },
    { path: "chat_mode.can_disable_thinking", label: "Server can turn thinking off", type: "bool", def: true, hint: "Off: the server keeps reasoning with thinking off (GLM-5.3 on Featherless): with the Chat API the thinking checkbox stays on." },
  ] },
  { title: "App template (Text API)", toggle: "text_mode", toggleLabel: "This preset has an app template",
    note: "The model's raw prompt format. Without it the preset works with the Chat API only, and Resume needs chat prefill.", fields: [
    { path: "text_mode.bos", label: "Start of prompt", type: "tag", empty: "" },
    { path: "text_mode.effort_header", label: "Effort line", type: "tag", empty: "delete", hint: "Right after the start of the prompt, with {effort} filled in (GLM-5.3: <|system|>Reasoning Effort: {effort}). Effort labels are edited in the JSON tab. Empty: none." },
    { path: "text_mode.effort_default", label: "Effort when none applies", type: "text", empty: "delete", hint: "One of the effort values; used with thinking off or no effort picked. Needed with an effort line." },
    { path: "text_mode.system_open", label: "System turn: start", type: "tag", empty: "" },
    { path: "text_mode.system_close", label: "System turn: end", type: "tag", empty: "" },
    { path: "text_mode.user_open", label: "User turn: start", type: "tag", empty: "" },
    { path: "text_mode.user_close", label: "User turn: end", type: "tag", empty: "" },
    { path: "text_mode.assistant_open", label: "Model turn: start", type: "tag", empty: "" },
    { path: "text_mode.assistant_close", label: "Model turn: end", type: "tag", empty: "" },
    { path: "text_mode.generation_prefix_thinking", label: "Reply starts with (thinking on)", type: "tag", empty: "" },
    { path: "text_mode.generation_prefix_no_thinking", label: "Reply starts with (thinking off)", type: "tag", empty: "" },
    { path: "text_mode.stop", label: "Stop sequences", type: "taglines", hint: "One per line" },
  ] },
];

const getPath = (obj, path) => path.split(".").reduce((o, k) => (o == null ? undefined : o[k]), obj);
function setPath(obj, path, value) {
  const keys = path.split(".");
  let o = obj;
  for (const k of keys.slice(0, -1)) {
    if (o[k] == null || typeof o[k] !== "object") o[k] = {};
    o = o[k];
  }
  const last = keys[keys.length - 1];
  if (value === undefined) delete o[last]; else o[last] = value;
}

function fieldWidget(f, value) {
  const id = `pf-${f.path.replace(/\./g, "-")}`;
  let w;
  if (f.type === "bool") {
    w = el("input", { type: "checkbox", id });
    w.checked = value ?? f.def;
  } else if (f.type === "select") {
    w = el("select", { id }, ...f.options.map(([v, label]) => el("option", { value: v }, label)));
    w.value = value ?? f.def;
  } else if (f.type === "textarea" || f.type === "json" || f.type === "lines" || f.type === "taglines") {
    w = el("textarea", { id, rows: f.type === "textarea" ? 4 : f.type === "json" ? 2 : 2, spellcheck: "false" });
    w.value = f.type === "json" ? (value == null ? "" : JSON.stringify(value))
      : f.type === "lines" ? (value || []).join("\n")
      : f.type === "taglines" ? (value || []).map(escTag).join("\n")
      : value ?? "";
  } else {
    w = el("input", { id, spellcheck: "false", ...(f.type === "num" || f.type === "int" ? { type: "number", step: f.type === "int" ? "1" : "any" } : {}) });
    w.value = f.type === "tag" ? escTag(value ?? "") : f.type === "csv" ? (value || []).join(", ") : value ?? "";
  }
  w.dataset.path = f.path;
  return [el("label", { for: id }, f.label), el("div", {}, w, f.hint ? el("div", { class: "muted pf-hint" }, f.hint) : null)];
}

function renderPresetForm(preset) {
  const parts = PRESET_FORM.map((sec) => {
    const grid = el("div", { class: "pf-grid" });
    for (const f of sec.fields) grid.append(...fieldWidget(f, getPath(preset, f.path)));
    const head = [el("legend", {}, sec.title)];
    let toggle = null;
    if (sec.toggle) {
      toggle = el("input", { type: "checkbox", id: `pf-has-${sec.toggle}` });
      toggle.checked = preset[sec.toggle] != null;
      const sync = () => { grid.hidden = !toggle.checked; };
      toggle.addEventListener("change", sync);
      sync();
      head.push(el("label", { class: "inline" }, toggle, ` ${sec.toggleLabel}`));
    }
    if (sec.note) head.push(el("div", { class: "muted pf-hint" }, sec.note));
    return el("fieldset", { class: "pf-section" }, ...head, grid);
  });
  $("preset-form").replaceChildren(...parts);
}

// The form's values on top of the preset being edited (so nothing the form does not show is lost).
function presetFromForm() {
  const p = structuredClone(presetEditing.base);
  for (const sec of PRESET_FORM) {
    if (sec.toggle && !$(`pf-has-${sec.toggle}`).checked) { p[sec.toggle] = null; continue; }
    if (sec.toggle && p[sec.toggle] == null) p[sec.toggle] = {};
    for (const f of sec.fields) {
      const w = $("preset-form").querySelector(`[data-path="${f.path}"]`);
      const raw = w.type === "checkbox" ? w.checked : w.value;
      const text = typeof raw === "string" ? raw.trim() : raw;
      const empty = f.empty === "delete" ? undefined : f.empty;
      let v;
      if (f.type === "bool") v = raw;
      else if (f.type === "select") v = raw;
      else if (f.type === "num" || f.type === "int") {
        if (text === "") v = empty;
        else {
          v = Number(text);
          if (!Number.isFinite(v) || (f.type === "int" && !Number.isInteger(v))) throw new Error(`${f.label}: not ${f.type === "int" ? "a whole number" : "a number"}`);
        }
      } else if (f.type === "json") {
        if (text === "") v = empty;
        else {
          try { v = JSON.parse(text); } catch (e) { throw new Error(`${f.label}: not valid JSON (${e.message})`); }
          if (!v || typeof v !== "object" || Array.isArray(v)) throw new Error(`${f.label}: must be an object { … }`);
        }
      } else if (f.type === "lines") v = raw.split("\n").map((x) => x.trim()).filter(Boolean);
      else if (f.type === "taglines") v = raw.split("\n").filter((x) => x !== "").map(unescTag);
      else if (f.type === "csv") v = raw.split(",").map((x) => x.trim()).filter(Boolean);
      else if (f.type === "tag") v = raw === "" ? empty : unescTag(raw);
      else if (f.type === "textarea") v = raw;
      else v = text === "" ? (f.path === "id" ? "" : empty) : text;
      setPath(p, f.path, v);
    }
  }
  return p;
}

function setPresetEditorMode(mode) {
  const err = $("preset-editor-error");
  if (mode === presetEditing.mode) return;
  try {
    if (mode === "json") {
      presetEditing.base = presetFromForm();
      $("preset-json").value = JSON.stringify(presetEditing.base, null, 2);
    } else {
      presetEditing.base = JSON.parse($("preset-json").value);
      renderPresetForm(presetEditing.base);
    }
  } catch (e) {
    err.hidden = false;
    err.textContent = mode === "form" ? `Not valid JSON: ${e.message}` : e.message;
    return;
  }
  err.hidden = true;
  presetEditing.mode = mode;
  $("preset-form").hidden = mode !== "form";
  $("preset-json").hidden = mode !== "json";
  for (const b of document.querySelectorAll("#preset-editor-mode button")) b.classList.toggle("active", b.dataset.mode === mode);
}
for (const b of document.querySelectorAll("#preset-editor-mode button")) b.addEventListener("click", () => setPresetEditorMode(b.dataset.mode));

function openPresetEditor(preset, replaceId) {
  presetEditing = { replaceId, base: structuredClone(preset), mode: "form" };
  $("preset-editor").hidden = false;
  $("preset-editor-title").textContent = replaceId ? `Edit ${replaceId}` : "New preset";
  const source = replaceId ? presetSource(replaceId) : null;
  $("preset-editor-source").textContent = source === "built-in" ? "built-in: saving makes your own copy, used instead of it"
    : source === "edited built-in" ? "your edited copy of a built-in preset" : "";
  renderBuiltinNotice(replaceId);
  renderPresetForm(preset);
  $("preset-form").hidden = false;
  $("preset-json").hidden = true;
  for (const b of document.querySelectorAll("#preset-editor-mode button")) b.classList.toggle("active", b.dataset.mode === "form");
  $("preset-editor-error").hidden = true;
  $("preset-editor").scrollIntoView({ block: "start" });
  $("pf-id").focus();
}

// "The built-in version changed since you edited it" (section 8), with Compare and Go back.
function renderBuiltinNotice(id) {
  const box = $("preset-builtin-note");
  const changed = !!(id && (presetData.sources[id] || {}).builtin_changed);
  box.hidden = !changed;
  $("preset-compare").hidden = true;
  if (!changed) return;
  const mine = presetData.presets.find((p) => p.id === id);
  box.replaceChildren(
    el("span", {}, "The built-in version changed since you edited it. "),
    el("button", { onclick: () => {
      const cmp = $("preset-compare");
      cmp.hidden = !cmp.hidden;
      $("preset-compare-builtin").value = presetData.builtins[id] ?? "(the built-in file could not be read)";
      $("preset-compare-mine").value = JSON.stringify(mine, null, 2);
    } }, "Compare"),
    " ",
    el("button", { class: "danger", onclick: async () => { if (await deletePreset(id)) closePresetEditor(); } }, "Go back to built-in"),
  );
}

function closePresetEditor() {
  presetEditing = null;
  $("preset-editor").hidden = true;
}

const NEW_PRESET = {
  id: "new-preset",
  match: ["(?i)model-name"],
  notes: "",
  sampling: { temperature: 1.0, top_p: 1.0 },
  max_output: 2048,
  reasoning: { supported: false },
  text_mode: null,
  chat_mode: { extra_body: {} },
};

$("preset-new").addEventListener("click", () => {
  const p = structuredClone(NEW_PRESET);
  if (state.model) p.match = [`(?i)${state.model.split("/").pop().replace(/[.*+?^${}()|[\]\\]/g, "\\$&")}`];
  openPresetEditor(p, null);
});
$("preset-cancel").addEventListener("click", closePresetEditor);
$("preset-save").addEventListener("click", async () => {
  const errBox = $("preset-editor-error");
  let preset;
  try {
    preset = presetEditing.mode === "json" ? JSON.parse($("preset-json").value) : presetFromForm();
  } catch (e) {
    errBox.hidden = false;
    errBox.textContent = presetEditing.mode === "json" ? `Not valid JSON: ${e.message}` : e.message;
    return;
  }
  try {
    const r = await api("/api/presets/save", { preset, replace_id: presetEditing ? presetEditing.replaceId : null });
    takePresets(r);
    state = r.state;
    presetsLoadedFor = presetsKey();
    closePresetEditor();
    render();
    renderPresets();
    showStatus(`Preset ${r.saved} saved.`);
  } catch (e) {
    errBox.hidden = false;
    errBox.textContent = e.message;
  }
});
$("preset-reload").addEventListener("click", () => presetAct("/api/presets/reload", {}));
$("preset-override").addEventListener("change", async (e) => {
  if (e.target.value === EDIT_PRESETS) {  // Settings › Presets, on the active preset (section 21)
    e.target.value = state.preset_info.override ?? "";
    setModelPopover(false);
    openSettings("presets", { preset: state.preset });
    return;
  }
  await act("/api/preset_override", { id: e.target.value || null });
  renderPresets();
});

// ---------------------------------------------------------------------------
// Inspector
// ---------------------------------------------------------------------------

let record = null;

function srcClass(source, role) {
  const kind = source.split(":")[0];
  if (kind === "script") return "src-script";
  if (kind === "turn") return `src-turn-${role}`;
  if (source === "preset:effort_header") return "src-effort_header";
  if (kind === "preset") return "src-preset";
  if (kind === "guided_retry" && source.includes(":")) return "src-guided_retry-part";
  return `src-${kind}`;
}

function renderMessages(messages, spans, plain) {
  return messages.map((m, i) => {
    const body = el("div", { class: "msg-body" });
    if (plain) {
      body.textContent = m.content;
    } else {
      const mine = spans.filter((s) => s.message === ("index" in m ? m.index : i)).sort((a, b) => a.start - b.start);
      let pos = 0;
      for (const s of mine) {
        if (s.start > pos) body.append(m.content.slice(pos, s.start));
        body.append(el("span", { class: `src ${srcClass(s.source, s.role || m.role)}`, title: `${s.source} · ~${s.token_estimate} tok` }, m.content.slice(s.start, s.end)));
        pos = s.end;
      }
      if (pos < m.content.length) body.append(m.content.slice(pos));
    }
    return el("div", { class: "msg" }, el("div", { class: "msg-role" }, m.label || `${i} · ${m.role}`), body);
  });
}

// The provider turned the request away before it ran (section 7, Busy provider):
// "4 attempts · 3 × capacity_exhausted · waited 0:09"; a re-run says what it re-ran.
function attemptsLine(r) {
  const parts = [];
  if (r.attempts && r.attempts.length) {
    const n = (r.attempt_totals && r.attempt_totals.attempts) || r.attempts.length;
    parts.push(`${n} attempt${n === 1 ? "" : "s"}`);
    const counts = {};
    for (const a of r.attempts) { const k = a.code || `HTTP ${a.status ?? "?"} (${a.kind})`; counts[k] = (counts[k] || 0) + 1; }
    for (const [k, c] of Object.entries(counts)) parts.push(`${c} × ${k}`);
    parts.push(`waited ${mmss((r.attempt_totals && r.attempt_totals.waited_s) || 0)}`);
  }
  if (r.rerun_of) parts.push(`re-run of the request at ${r.rerun_of}`);
  if (!parts.length) return null;
  return el("div", { class: "muted", title: (r.attempts || []).map((a) => `${a.at} · ${a.status ?? "in stream"} · ${a.code || a.kind} · ${a.message || ""}${a.retry_after_s != null ? ` · Retry-After ${a.retry_after_s} s` : ""}${a.waited_s != null ? ` · waited ${a.waited_s} s` : ""}`).join("\n") }, parts.join(" · "));
}

function renderInspector() {
  $("inspector-empty").hidden = !!record;
  $("inspector").hidden = !record;
  if (!record) return;
  const r = record, p = r.prompt;
  const tok = r.usage ? ` · usage: ${r.usage.prompt_tokens ?? "?"} in / ${r.usage.completion_tokens ?? "?"} out` : "";
  $("insp-summary").replaceChildren(...[
    el("div", {}, el("b", {}, r.status), ` · ${r.action ?? "send"} · ${r.mode === "text" ? "Text Completions" : "Chat"} · ${r.connection} · ${r.model} · preset ${r.preset ?? "none"}${r.thinking ? " · thinking" : ""}`),
    attemptsLine(r),
    el("div", { class: "muted" },
      `${r.timestamp} · finish: ${r.finish_reason ?? "–"} · first token ${r.first_token_s != null ? r.first_token_s.toFixed(2) + "s" : "–"} · total ${r.total_s.toFixed(2)}s`),
    el("div", { class: "muted" }, `prompt ~${p.token_estimate} tok (estimate) of budget ${p.budget ?? "–"}${tok}`),
    r.thinking_style && r.mode !== "text" ? el("div", { class: "muted" }, `Thinking style: ${r.thinking_style}`) : null,
    r.max_tokens != null ? el("div", { class: "muted" }, `output limit ${r.max_tokens.toLocaleString()} tok · ${
      r.max_tokens_reason === "remaining_context" ? "the remaining context (End scene / Redo summary / Propose updates)" : "the top bar's Max output"}${
      r.output_retry ? ` · the server refused ${r.output_retry.refused.toLocaleString()}, sent again with ${r.output_retry.sent.toLocaleString()}` : ""}`) : null,
    r.error ? el("div", { class: "warning" }, r.error) : null,
    r.log_file ? el("div", { class: "muted" }, `logged to ${r.log_file}`) : null,
    r.log_error ? el("div", { class: "warning" }, r.log_error) : null,
  ].filter(Boolean));
  $("insp-warnings").replaceChildren(...[...p.warnings, ...r.parsed.flags].map((w) => el("div", { class: "warning" }, w)));
  const sc = r.scripts;
  $("insp-scripts-box").hidden = !sc;
  if (sc) {
    $("insp-scripts").replaceChildren(
      ...scriptRunItems(sc.runs),
      // 2026-12-18: the model's text and the final text one under the other.
      ...(sc.model_text != null ? [
        el("div", { class: "muted" }, sc.output ? `The model's text (the output scripts ${scriptOutputWords(sc.output, "it")}):` : "The model's text (the output scripts left it unchanged):"),
        el("pre", {}, sc.model_text),
        ...(sc.output ? [el("div", { class: "muted" }, "The final text (after the output scripts):"), el("pre", {}, r.parsed.content)] : []),
      ] : []),
    );
  }
  const showTemplate = $("show-template").checked;
  const shown = p.mode === "text"
    ? [{ role: "text", index: null, label: `prompt (Text Completions)${p.stop && p.stop.length ? ` · stop: ${p.stop.map((x) => JSON.stringify(x)).join(", ")}` : ""}`,
         content: showTemplate ? p.template_prompt : p.prompt }]
    : (showTemplate ? p.template : p.messages);
  $("insp-messages").replaceChildren(...renderMessages(shown, p.source_map, showTemplate));
  const kinds = [...new Set(p.source_map.map((s) => {
    const role = s.role || p.messages[s.message]?.role;
    const name = s.source.startsWith("turn:") ? `turn (${role})`
      : s.source.startsWith("guided_retry:") ? s.source.replace("guided_retry:", "revision: ")
      : s.source === "preset:effort_header" ? "effort header"
      : s.source.split(":")[0];
    return JSON.stringify([name, srcClass(s.source, role)]);
  }))].map((j) => JSON.parse(j));
  $("insp-legend").replaceChildren(...kinds.map(([name, cls]) => el("span", { class: cls }, name)));
  $("insp-wi").textContent =
    `Lore fired:\n${p.wi_fired.length ? p.wi_fired.map((h) => `  ${h.title || h.entry_id}  ← ${h.trigger}${h.found_in ? ` (in ${h.found_in})` : ""}`).join("\n") : "  none"}\n\n` +
    `Turns dropped for budget: ${p.dropped_turns.length}${p.dropped_turns.length ? "\n  " + p.dropped_turns.join("\n  ") : ""}` +
    (p.an_anchor ? `\n\nAuthor's Note: ${p.an_anchor}` : "");
  $("insp-sourcemap").tBodies[0].replaceChildren(...p.source_map.map((s) =>
    el("tr", {}, el("td", {}, s.source), el("td", {}, s.message), el("td", {}, s.start), el("td", {}, s.end), el("td", {}, s.token_estimate))));
  $("insp-request").textContent = JSON.stringify(r.request, null, 2);
  $("insp-parsed").textContent = JSON.stringify(r.parsed, null, 2);
  $("insp-chunk-count").textContent = r.raw_chunks.length;
  $("insp-raw").textContent = r.raw_chunks.join("\n");
}

async function loadInspector() {
  try {
    record = (await api("/api/inspector")).record;
    renderInspector();
  } catch (e) { /* inspector is best-effort */ }
}

$("show-template").addEventListener("change", renderInspector);
$("inspector-btn").addEventListener("click", () => { renderInspector(); $("inspector-dialog").showModal(); });

// Request logs (section 12): off by default, switched on in Settings › Data for troubleshooting.
function renderLogging() {
  const lg = state.logging || {};
  $("logging-row").hidden = !lg.available;
  $("write-logs").checked = !!lg.on;
  $("logging-note").textContent = lg.on ? "to logs/ in the data folder" : "off: only the last request is kept, in the Inspector";
}
$("write-logs").addEventListener("change", async (e) => { await act("/api/logging", { on: e.target.checked }); renderLogging(); });
// ---- Connections dialog ----
// ---------------------------------------------------------------------------
// Settings (section 21): a full-height panel over the current view. Every
// field saves on change (text after a pause while typing, and on leaving it),
// so closing never asks.
// ---------------------------------------------------------------------------

const MANAGE_CONNECTIONS = "__manage__";
const EDIT_PRESETS = "__edit__";
let settingsData = null;  // /api/settings

// Settings, presets or config.json written by a newer Tale Buffet (SPEC section 4.5).
function renderNewerFormats() {
  const newer = (settingsData && settingsData.newer_formats) || [];
  $("settings-newer").hidden = !newer.length;
  $("settings-newer-notes").replaceChildren(...newer.map((n) => el("div", { class: "warning" }, n)));
}

$("settings-reset-formats").addEventListener("click", async () => {
  if (!(await ask("Reset to this version's format? Each of these files is kept beside itself as .newer, then written " +
    "again in this version's format: what only the newer Tale Buffet understands is left out of it.", { ok: "Reset" }))) return;
  try {
    settingsData = await api("/api/settings/reset_formats", {});
    renderNewerFormats();
    showStatus(settingsData.copies.length ? `Kept the newer files as ${settingsData.copies.join(", ")}.` : "");
    state = await api("/api/state");
    render();
  } catch (e) { showStatus(e.message, "error"); }
});
let settingsTab = "general";
const settingFlush = new Map();  // key -> save now (text fields waiting for their pause)
const PROMPT_GROUP_ORDER = ["Story prompt", "Lore", "Chronicles", "Chats", "Creator", "Requests", "Labels"];
const CHOICE_LABELS = {
  top_bar: "Top bar", on: "On", off: "Off", last_used: "Last used",
  fields: "From the fields", adventure: "Adventure", second: "Second person", third: "Third person", first: "First person",
  coauthor: "Co-author", player: "Player", running_window: "Drop the oldest turns", trim_middle: "Keep the opening turns",
  scene: "This scene", chain: "Every scene up to this one",
  brief: "Brief (the rules)", full_no_examples: "Full, without examples", full: "Full, with examples",
  system: "System", light: "Light", dark: "Dark",
  0: "Default", 1: "+1 pt", 2: "+2 pt",  // the text sizes
};
const REFERENCE_LABELS = {
  instructions: "AI Instructions", plot_essentials: "Plot Essentials", summary: "Story summary", world_info: "Lore",
  pov: "Point of view", transcript: "Transcript", outline: "Outline (chronicles)", authors_note: "Author's Note (chronicles)",
  planning: "Planning conversation (chronicles)",
};

async function openSettings(tab = settingsTab, opts = {}) {
  try { settingsData = await api("/api/settings"); } catch (e) { showStatus(e.message, "error"); return; }
  const notes = settingsData.notes || [];
  $("settings-notes").replaceChildren(...notes.map((n) => el("div", { class: "warning" }, n)));
  renderNewerFormats();
  if (!$("settings-dialog").open) $("settings-dialog").showModal();
  await showSettingsTab(tab);
  if (tab === "presets" && opts.preset) {  // Edit in Settings: the active preset
    const p = presetData.presets.find((x) => x.id === opts.preset);
    if (p) openPresetEditor(p, p.id);
  }
}

async function showSettingsTab(tab) {
  flushSettings();
  settingsTab = tab;
  for (const b of $("settings-tabs").querySelectorAll("button")) b.classList.toggle("active", b.dataset.stab === tab);
  for (const sec of document.querySelectorAll("#settings-dialog .stab")) sec.hidden = sec.id !== `stab-${tab}`;
  if (tab === "general") renderSettingsGroups("settings-general", settingRows("general"));
  else if (tab === "requests") await renderRequestSettings();
  else if (tab === "prompt") renderPromptSettings();
  else if (tab === "connections") { $("conn-editor").hidden = true; await loadConnections(); }
  else if (tab === "presets") { $("preset-editor").hidden = true; renderPresets(); }
  else if (tab === "data") {
    renderLogging();
    renderSettingsGroups("settings-data", settingRows("data"));
    await loadConnections();  // the data folder's path
  }
}

for (const b of $("settings-tabs").querySelectorAll("button")) b.addEventListener("click", () => showSettingsTab(b.dataset.stab));
$("settings-open").addEventListener("click", () => openSettings());
$("settings-dialog").addEventListener("close", async () => {
  flushSettings();
  // Settings may change what the page shows (e.g. the Chronicle tab's planning instructions).
  try { state = await api("/api/state"); render(); } catch { /* the next action reloads it */ }
});
$("settings-filter").addEventListener("input", () => renderPromptSettings());
$("settings-filter").addEventListener("keydown", (e) => {
  if (e.key === "Escape" && $("settings-filter").value) { e.preventDefault(); e.stopPropagation(); clearSettingsFilter(); }
});
function clearSettingsFilter() {
  $("settings-filter").value = "";
  renderPromptSettings();
  $("settings-filter").focus();
}
$("settings-filter-clear").addEventListener("click", clearSettingsFilter);
$("settings-changed-only").addEventListener("change", () => renderPromptSettings());

function flushSettings() {
  const pending = [...settingFlush.values()];
  settingFlush.clear();
  for (const save of pending) save();
}

const settingRows = (tab) => (settingsData ? settingsData.settings.filter((r) => r.tab === tab) : []);
const choiceLabel = (v) => CHOICE_LABELS[v] || v;

// Each group is a collapsible section (2026-12-17), remembered per Settings tab for the
// whole app (tb.collapsed.settings-<tab>.<group>). `filtering`: groups shown open
// without changing what is remembered (Prompt texts' filter).
function renderSettingsGroups(boxId, rows, order = null, extra = {}, filtering = false) {
  const groups = new Map();
  for (const r of rows) {
    if (!groups.has(r.group)) groups.set(r.group, []);
    groups.get(r.group).push(r);
  }
  let names = [...groups.keys()];
  if (order) names.sort((a, b) => (order.indexOf(a) + 1 || 99) - (order.indexOf(b) + 1 || 99));
  const tab = boxId.replace(/^settings-/, "");
  const collapsible = tab !== "data";  // Data's rows sit inside its Request logs section
  $(boxId).replaceChildren(...(names.length ? names.map((g) => {
    const sec = el("div", { class: "settings-group section" },
      el("div", { class: "section-head" }, el("b", {}, g)), extra[g] || null, ...groups.get(g).map(settingRow));
    if (collapsible) {
      makeCollapsible(sec, `settings-${tab}`, g);
      if (filtering) setCollapsed(sec, false, false);
    }
    return sec;
  }) : [el("p", { class: "muted" }, "Nothing matches.")]));
}
for (const s of document.querySelectorAll("#stab-data > .settings-group[data-sec]")) makeCollapsible(s, "settings-data", s.dataset.sec);
makeCollapsible($("insp-prompt"), "inspector", "prompt");  // the Inspector's prompt (2026-12-18)

function settingRow(r) {
  const ctl = {
    err: el("div", { class: "error", hidden: true }),
    mark: el("span", { class: "changed", title: "Not the built-in value" }, r.changed ? "● changed" : ""),
    set: null,  // shows a value in the editor (after Reset)
  };
  ctl.reset = el("button", { title: "Put back the built-in value", disabled: !r.changed,
    onclick: () => saveSetting(r, null, ctl) }, "Reset to built-in");
  const ph = r.placeholders && r.placeholders.length ? ` Placeholders: ${r.placeholders.map((p) => `{${p}}`).join(" ")}.` : "";
  return el("div", { class: `setting${r.multiline ? " multiline" : ""}`, "data-key": r.key },
    el("div", { class: "setting-head" }, el("b", {}, r.label), ctl.mark, el("span", { class: "spacer" }), ctl.reset),
    el("div", { class: "setting-help muted" }, r.help + ph),
    settingEditor(r, ctl), ctl.err);
}

async function saveSetting(r, value, ctl) {
  settingFlush.delete(r.key);
  let data;
  try {
    data = value === null ? await api("/api/settings/reset", { key: r.key })
      : await api("/api/settings/set", { key: r.key, value });
  } catch (e) {
    ctl.err.hidden = false;
    ctl.err.textContent = `Not saved: ${e.message}`;
    return false;
  }
  settingsData = data;
  const now = data.settings.find((x) => x.key === r.key);
  Object.assign(r, now);
  ctl.err.hidden = true;
  ctl.mark.textContent = now.changed ? "● changed" : "";
  ctl.reset.disabled = !now.changed;
  if (value === null && ctl.set) ctl.set(now.value);
  if (data.error) showStatus(`Settings could not be written: ${data.error}`, "error");
  if (r.tab === "requests" && r.type === "request_model") renderRequestSettings();  // the effort values may change
  // Appearance applies at once, with Settings still open (2026-12-15).
  const val = (key) => (data.settings.find((x) => x.key === key) || {}).value;
  if (["theme", "ui_text_size", "story_text_size"].includes(r.key)) {
    if (state) Object.assign(state, { theme: val("theme"), ui_text_size: val("ui_text_size"), story_text_size: val("story_text_size") });
    applyTheme(val("theme"));
    applyTextSizes(val("ui_text_size"), val("story_text_size"));
  }
  return true;
}

// A connection + model choice: `special` ("last_used" / "top_bar") or {connection, model}.
function modelChoiceEditor(r, ctl, special) {
  const conns = settingsData.connections || [];
  const conn = el("select", {}, el("option", { value: special }, choiceLabel(special)),
    ...conns.map((c) => el("option", { value: c.id }, c.name)));
  const model = el("input", { class: "model", list: "model-list", placeholder: "model id", spellcheck: "false" });
  const show = (v) => {
    const fixed = v && typeof v === "object";
    if (fixed && !conns.some((c) => c.id === v.connection)) conn.append(el("option", { value: v.connection }, `${v.connection} (missing)`));
    conn.value = fixed ? v.connection : special;
    model.value = fixed ? v.model : "";
    model.hidden = !fixed;
  };
  show(r.value);
  ctl.set = show;
  const save = () => {
    if (conn.value === special) return saveSetting(r, special, ctl);
    if (!model.value.trim()) { model.hidden = false; model.focus(); return; }
    saveSetting(r, { connection: conn.value, model: model.value.trim() }, ctl);
  };
  conn.addEventListener("change", () => { model.hidden = conn.value === special; save(); });
  model.addEventListener("change", save);
  return el("div", { class: "row" }, conn, model);
}

function settingEditor(r, ctl) {
  if (r.type === "int" || r.type === "float") {
    const input = el("input", { class: "num", type: "number", step: r.type === "float" ? "0.01" : "1",
      min: r.minimum ?? undefined, max: r.maximum ?? undefined, value: r.value });
    ctl.set = (v) => { input.value = v; };
    input.addEventListener("change", () => {
      const n = Number(input.value);
      if (input.value.trim() === "" || !Number.isFinite(n) || (r.type === "int" && !Number.isInteger(n))) {
        ctl.err.hidden = false;
        ctl.err.textContent = r.type === "int" ? "A whole number is needed." : "A number is needed.";
        return;
      }
      saveSetting(r, n, ctl);
    });
    return el("div", { class: "row" }, input, el("span", { class: "muted" }, `built-in: ${r.default}`));
  }
  if (r.type === "bool") {
    const box = el("input", { type: "checkbox" });
    box.checked = !!r.value;
    ctl.set = (v) => { box.checked = !!v; };
    box.addEventListener("change", () => saveSetting(r, box.checked, ctl));
    return el("label", { class: "inline" }, box, " on");
  }
  if (r.type === "choice") {
    const sel = el("select", {}, ...r.choices.map((c) => el("option", { value: c }, choiceLabel(c))));
    sel.value = r.value;
    ctl.set = (v) => { sel.value = v; };
    // Number choices (the text sizes) are saved as numbers.
    sel.addEventListener("change", () => saveSetting(r, typeof r.choices[0] === "number" ? Number(sel.value) : sel.value, ctl));
    return el("div", { class: "row" }, sel);
  }
  if (r.type === "model_choice") return modelChoiceEditor(r, ctl, "last_used");
  if (r.type === "request_model") return modelChoiceEditor(r, ctl, "top_bar");
  if (r.type === "effort") {
    const values = r.effortValues || [];
    if (!values.length && r.value === "top_bar") return el("div", { class: "muted" }, "This model's preset has no effort values.");
    const opts = ["top_bar", ...values];
    if (!opts.includes(r.value)) opts.push(r.value);
    const sel = el("select", {}, ...opts.map((v) => el("option", { value: v }, v === "top_bar" ? "Top bar"
      : values.includes(v) ? v : `${v} (not a value of this preset)`)));
    sel.value = r.value;
    ctl.set = (v) => { sel.value = v; };
    sel.addEventListener("change", () => saveSetting(r, sel.value, ctl));
    return el("div", { class: "row" }, sel);
  }
  if (r.type === "reference") {
    const boxes = {};
    let scope = null;
    const rows = [];
    for (const [k, v] of Object.entries(r.value)) {
      if (k === "transcript_scope") {
        scope = el("select", {}, ...["scene", "chain"].map((c) => el("option", { value: c }, choiceLabel(c))));
        scope.value = v;
        rows.push(el("label", { class: "inline" }, "Transcript: ", scope));
      } else {
        boxes[k] = el("input", { type: "checkbox" });
        boxes[k].checked = !!v;
        rows.push(el("label", { class: "inline" }, boxes[k], ` ${REFERENCE_LABELS[k] || k}`));
      }
    }
    const value = () => ({ ...Object.fromEntries(Object.entries(boxes).map(([k, b]) => [k, b.checked])),
      ...(scope ? { transcript_scope: scope.value } : {}) });
    ctl.set = (v) => {
      for (const [k, b] of Object.entries(boxes)) b.checked = !!v[k];
      if (scope) scope.value = v.transcript_scope;
    };
    for (const c of [...Object.values(boxes), scope].filter(Boolean)) c.addEventListener("change", () => saveSetting(r, value(), ctl));
    return el("div", { class: "row" }, ...rows);
  }
  // text / template: saved after a pause while typing, and on leaving the field.
  const area = el("textarea", { rows: Math.min(16, Math.max(2, String(r.value).split("\n").length + 1)), spellcheck: "false" });
  area.value = r.value;
  ctl.set = (v) => { area.value = v; };
  let timer = null;
  const save = () => {
    clearTimeout(timer);
    settingFlush.delete(r.key);
    if (area.value !== r.value) saveSetting(r, area.value, ctl);
  };
  area.addEventListener("input", () => {
    clearTimeout(timer);
    settingFlush.set(r.key, save);
    timer = setTimeout(save, 900);
  });
  area.addEventListener("blur", save);
  return area;
}

async function renderRequestSettings() {
  const rows = settingRows("requests");
  const types = settingsData.request_types || {};
  const infos = {};
  await Promise.all(Object.keys(types).map(async (a) => {
    try { infos[a] = await api("/api/request_run", { action: a }); } catch (e) { infos[a] = { error: e.message }; }
  }));
  for (const r of rows) {
    const m = r.key.match(/^request\.(\w+)\.effort$/);
    if (m) r.effortValues = (infos[m[1]] || {}).effort_values || [];
  }
  const extra = {};
  for (const [a, name] of Object.entries(types)) {
    const info = infos[a] || {};
    extra[name] = el("div", { class: "muted" }, info.error ? `Now: cannot run (${info.error}).` : `Now: ${runLineText(info)}.`);
  }
  renderSettingsGroups("settings-requests", rows, [...Object.values(types), "Output limit"], extra);
}

function renderPromptSettings() {
  if (!settingsData) return;
  const q = $("settings-filter").value.trim().toLowerCase();
  const only = $("settings-changed-only").checked;
  const rows = settingRows("prompt").filter((r) => (!only || r.changed) && (!q
    || [r.key, r.label, r.help, typeof r.value === "string" ? r.value : ""].some((t) => t.toLowerCase().includes(q))));
  $("settings-filter-clear").hidden = !q;
  renderSettingsGroups("settings-prompt", rows, PROMPT_GROUP_ORDER, {}, !!q || only);
}

// ---- One-off requests: what runs (Settings › Requests, section 21) ----------
// Each request's dialog shows the line before the request is sent; Change for
// this request keeps the choice until the dialog closes.
const runJobs = {};  // dialog prefix -> { action, override, info, editing }

function runLineText(info) {
  if (!info || !info.model) return "";
  const parts = [info.connection_name, info.model, `thinking ${info.thinking ? "on" : "off"}`];
  if (info.effort) parts.push(`effort ${info.effort}`);
  return parts.join(" · ");
}

const runOverride = (prefix) => (runJobs[prefix] && runJobs[prefix].override) || undefined;

async function loadRun(prefix, action, keep = true) {
  let job = runJobs[prefix];
  if (!keep || !job || job.action !== action) job = runJobs[prefix] = { action, override: null, info: null, editing: false };
  try { job.info = await api("/api/request_run", { action, run: job.override }); }
  catch (e) { job.info = { error: e.message }; }
  renderRun(prefix);
  return job.info;
}

function renderRun(prefix, busy = false) {
  const box = $(`${prefix}-run`);
  const job = runJobs[prefix];
  if (!box) return;
  if (!job || !job.info) { box.replaceChildren(); return; }
  const info = job.info;
  const source = { request_default: "(from Settings)", this_request: "(this request only)", top_bar: "(the top bar's)" }[info.source] || "";
  const change = el("button", { disabled: busy, onclick: () => { job.editing = !job.editing; renderRun(prefix); } },
    job.editing ? "Close" : "Change for this request");
  const line = info.error
    ? el("div", { class: "run-line" }, el("span", { class: "warn-text" }, `Cannot run: ${info.error}. Nothing is sent.`),
      el("button", { disabled: busy, onclick: () => { job.override = { ...(job.override || {}), model: "top_bar" }; loadRun(prefix, job.action); } },
        "Use the top bar"), info.chosen ? change : null)
    : el("div", { class: "run-line" }, el("span", {}, "Runs on: ", el("b", {}, runLineText(info)), " ", el("span", { class: "muted" }, source)),
      change,
      info.source === "this_request"
        ? el("button", { disabled: busy, title: "Use these values for every request of this kind (Settings › Requests)",
          onclick: () => saveRunDefault(prefix) }, `Save as default for ${info.name}`)
        : null);
  const notes = info.notes && info.notes.length ? el("div", { class: "muted" }, info.notes.join(" · ")) : null;
  box.replaceChildren(...[line, notes, job.editing && !busy ? runEditor(prefix) : null].filter(Boolean));
}

function runEditor(prefix) {
  const job = runJobs[prefix];
  const info = job.info || {};
  const ch = info.chosen || { model: "top_bar", thinking: "top_bar", effort: "top_bar" };
  const conn = el("select", {}, el("option", { value: "top_bar" }, "Top bar's model"),
    ...(info.connections || []).map((c) => el("option", { value: c.id }, c.name)));
  conn.value = ch.model === "top_bar" ? "top_bar" : ch.model.connection;
  const model = el("input", { class: "model", list: "model-list", placeholder: "model id", spellcheck: "false" });
  model.value = ch.model === "top_bar" ? "" : ch.model.model;
  model.hidden = conn.value === "top_bar";
  conn.addEventListener("change", () => { model.hidden = conn.value === "top_bar"; });
  const thinking = el("select", {}, ...[["top_bar", "Top bar's thinking"], ["on", "Thinking on"], ["off", "Thinking off"]]
    .map(([v, l]) => el("option", { value: v }, l)));
  thinking.value = ch.thinking;
  const efforts = info.effort_values || [];
  const effort = el("select", { title: "Reasoning effort (the values of the model's preset)" },
    el("option", { value: "top_bar" }, "Top bar's effort"), ...efforts.map((v) => el("option", { value: v }, `effort ${v}`)));
  effort.value = efforts.includes(ch.effort) ? ch.effort : "top_bar";
  effort.hidden = !efforts.length;
  const apply = el("button", { class: "primary", onclick: () => {
    if (conn.value !== "top_bar" && !model.value.trim()) { model.focus(); return; }
    job.override = { model: conn.value === "top_bar" ? "top_bar" : { connection: conn.value, model: model.value.trim() },
      thinking: thinking.value, effort: effort.hidden ? (ch.effort || "top_bar") : effort.value };
    job.editing = false;
    loadRun(prefix, job.action);
  } }, "Use for this request");
  return el("div", { class: "run-edit row" }, conn, model, thinking, effort, apply);
}

async function saveRunDefault(prefix) {
  const job = runJobs[prefix];
  if (!job || !job.info || !job.info.chosen) return;
  try { job.info = await api("/api/request_run/save", { action: job.action, run: job.info.chosen }); }
  catch (e) { showStatus(e.message, "error"); return; }
  job.override = null;
  renderRun(prefix);
  showStatus(`Saved as the default for ${job.info.name} (Settings › Requests).`);
}

let connData = [];
let connTemplates = [];  // Add connection ▾ (section 7)
let connEditing = null;  // { replaceId: id | null }
const THINKING_STYLE_HELP = {
  template_kwargs: "The preset's chat_template_kwargs and effort field, as vLLM-style servers expect (Featherless, KoboldCpp, LM Studio).",
  openrouter: "Sends reasoning: {enabled, effort}; the preset's chat_template_kwargs are left out.",
  openai_effort: "Sends a top-level reasoning_effort (none for off), as NanoGPT expects; chat_template_kwargs are left out.",
};
const THINKING_STYLE_NAMES = { template_kwargs: "template switches", openrouter: "OpenRouter reasoning", openai_effort: "reasoning_effort" };
const THINKING_TEST_TEXT = { works: "works", no_reasoning: "no reasoning returned", not_supported: "not supported", error: "test failed" };

async function loadConnections() {
  let r;
  try { r = await api("/api/connections"); } catch (e) { showStatus(e.message, "error"); return; }
  connData = r.connections;
  connTemplates = r.templates || [];
  renderConnTemplates();
  renderConnections();
  $("app-version").textContent = r.version ? `Tale Buffet ${r.version}` : "";
  const df = r.data_folder;
  $("conn-data-folder").hidden = !df;
  if (df) {
    $("conn-data-path").textContent = df.path;
    $("conn-data-how").textContent = ` (${df.how})`;
  }
}

function renderConnections() {
  $("conn-list").replaceChildren(...connData.map((c) => {
    const result = el("span", { class: "test-result muted" });
    return el("div", { class: `conn-row${c.current ? " current" : ""}` },
      el("div", { class: "grow" },
        el("div", {}, el("b", {}, c.name), c.current ? el("span", { class: "muted" }, " · in use") : null),
        el("div", { class: "url" }, c.base_url),
        el("div", { class: "muted" }, `${c.mode === "text" ? "App (Text API)" : "Server (Chat API)"}${
          c.text_mode_allowed === false ? " only" : ""} · thinking: ${THINKING_STYLE_NAMES[c.thinking_style] || c.thinking_style} · `,
          c.key_env_problem ? el("span", { class: "warn-text" }, c.key_env_problem)
            : c.api_key_env ? (c.key_set ? `key set (${c.api_key_env})` : el("span", { class: "warn-text" }, `no key (${c.api_key_env})`)) : "no key needed")),
      result,
      el("button", { title: c.current && state.model
          ? `Ask the server for its model list, and send one short request with thinking on to ${state.model}`
          : "Ask the server for its model list (select a model in the top bar to also test thinking)", onclick: async () => {
        result.className = "test-result muted";
        result.textContent = "testing…";
        try {
          const r = await api("/api/connections/test", { id: c.id, model: c.current ? state.model : null });
          const th = r.thinking;
          result.className = `test-result ${r.ok && (!th || th.result === "works") ? "ok-text" : "warn-text"}`;
          result.textContent = !r.ok ? r.error : `OK · ${r.models} models`
            + (th ? ` · Thinking: ${THINKING_TEST_TEXT[th.result] || th.result}${th.detail ? ` (${th.detail})` : ""}` : "");
          if (th) result.title = `${th.model} · preset ${th.preset ?? "none"} · thinking style ${th.thinking_style}`;
        } catch (e) { result.className = "test-result warn-text"; result.textContent = e.message; }
      } }, "Test"),
      el("button", { onclick: () => openConnEditor(c, c.id) }, "Edit"),
      el("button", { class: "danger", disabled: connData.length === 1, title: "Delete this connection", onclick: async () => {
        if (!(await ask(`Delete the connection “${c.name}”? Its API key stays in .env.`, { ok: "Delete", danger: true }))) return;
        try {
          const r = await api("/api/connections/delete", { id: c.id });
          connData = r.connections; state = r.state; render(); renderConnections();
        } catch (e) { showStatus(e.message, "error"); }
      } }, "✕"));
  }));
}

function openConnEditor(c, replaceId) {
  connEditing = { replaceId };
  $("conn-editor").hidden = false;
  $("conn-editor-title").textContent = replaceId ? `Edit ${c.name}` : "New connection";
  $("conn-name").value = c.name || "";
  $("conn-id").value = c.id || "";
  $("conn-url").value = c.base_url || "";
  $("conn-mode").value = c.mode || "chat";
  $("conn-text-allowed").checked = c.text_mode_allowed !== false;
  $("conn-thinking-style").value = c.thinking_style || "template_kwargs";
  syncConnEditor();
  $("conn-prefill").value = c.supports_prefill || "unknown";
  $("conn-key").value = "";
  $("conn-key").placeholder = c.key_set ? "leave empty to keep the current key" : "paste the key here";
  // A provider that needs a key and has none: the field to fill in is outlined.
  $("conn-key").classList.toggle("missing", !!c.api_key_env && !c.key_set);
  $("conn-key-env").value = c.api_key_env || "";
  $("conn-key-remove").checked = false;
  $("conn-key-remove").parentElement.hidden = !c.key_set;
  $("conn-key-note").textContent = c.key_env_problem ? `${c.key_env_problem}: change the key variable below.`
    : c.key_set ? "A key is set. Type a new one to replace it."
    : c.api_key_env ? "No key yet: paste the API key from your account page at this provider." : "Local servers usually need no key.";
  $("conn-error").hidden = true;
  $("conn-name").focus();
}

// Add API key… (model popover): Settings › Connections, the connection's editor, the key field.
$("conn-key-add").addEventListener("click", async () => {
  setModelPopover(false);
  await openSettings("connections");
  const c = connData.find((x) => x.id === state.connection);
  if (!c) return;
  openConnEditor(c, c.id);
  $("conn-key").focus();
});

$("conn-key").addEventListener("input", (e) => {
  if (e.target.value.trim()) e.target.classList.remove("missing");
});

$("conn-data-copy").addEventListener("click", async () => {
  try {
    await navigator.clipboard.writeText($("conn-data-path").textContent);
    showStatus("Data folder path copied.");
  } catch (e) { showStatus(`Could not copy: ${e.message}`, "error"); }
});
function syncConnEditor() {
  const allowed = $("conn-text-allowed").checked;
  $("conn-mode").querySelector('option[value="text"]').disabled = !allowed;
  if (!allowed) $("conn-mode").value = "chat";
  $("conn-thinking-help").textContent = THINKING_STYLE_HELP[$("conn-thinking-style").value] || "";
}
$("conn-text-allowed").addEventListener("change", syncConnEditor);
$("conn-thinking-style").addEventListener("change", syncConnEditor);

function freeConnId(id) {
  if (!id) return "";
  let out = id, n = 2;
  while (connData.some((c) => c.id === out)) out = `${id}-${n++}`;
  return out;
}

function renderConnTemplates() {
  $("conn-add-menu").replaceChildren(...connTemplates.map((t) => el("button", { type: "button", title: t.base_url || "Any OpenAI-compatible server", onclick: (e) => {
    e.stopPropagation();
    $("conn-add-menu").hidden = true;
    const { template, label, ...c } = t;
    openConnEditor({ ...c, id: freeConnId(c.id), mode: "chat", supports_prefill: "unknown" }, null);
  } }, t.label)));
}
$("conn-add").addEventListener("click", (e) => { e.stopPropagation(); $("conn-add-menu").hidden = !$("conn-add-menu").hidden; });
$("conn-cancel").addEventListener("click", () => { $("conn-editor").hidden = true; });
$("conn-name").addEventListener("input", () => {
  if (connEditing && !connEditing.replaceId && !$("conn-id").dataset.touched) {
    $("conn-id").value = $("conn-name").value.toLowerCase().replace(/[^a-z0-9_-]+/g, "-").replace(/^-+|-+$/g, "").slice(0, 40);
  }
});
$("conn-id").addEventListener("input", () => { $("conn-id").dataset.touched = "1"; });
$("conn-editor").addEventListener("submit", async (e) => {
  e.preventDefault();
  const key = $("conn-key").value.trim();
  const body = {
    connection: {
      id: $("conn-id").value.trim(), name: $("conn-name").value.trim(), base_url: $("conn-url").value.trim(),
      mode: $("conn-mode").value, supports_prefill: $("conn-prefill").value, api_key_env: $("conn-key-env").value.trim() || null,
      thinking_style: $("conn-thinking-style").value, text_mode_allowed: $("conn-text-allowed").checked,
    },
    replace_id: connEditing.replaceId,
    api_key: $("conn-key-remove").checked ? "" : (key || null),
  };
  try {
    const r = await api("/api/connections/save", body);
    connData = r.connections;
    state = r.state;
    delete $("conn-id").dataset.touched;
    $("conn-editor").hidden = true;
    modelsLoadedFor = null;  // reload the model list (address or key may have changed)
    render();
    renderConnections();
    showStatus(`Connection “${body.connection.name || body.connection.id}” saved.`);
  } catch (err) {
    $("conn-error").hidden = false;
    $("conn-error").textContent = err.message;
  }
});


for (const b of document.querySelectorAll(".dialog-close")) b.addEventListener("click", () => b.closest("dialog").close());
$("copy-curl").addEventListener("click", async () => {
  if (!record) return;
  try {
    await navigator.clipboard.writeText(record.curl);
    showStatus("curl command copied (the API key is referenced as an environment variable, not included).");
  } catch {
    showStatus("Clipboard unavailable; the curl command is in the request record.", "warn");
  }
});

// ---------------------------------------------------------------------------
// Views: Story | Chats
// ---------------------------------------------------------------------------

const lastTabOf = { story: "context", chat: "chat", chronicle: "scene" };  // per view (Chronicle | Scene | Lore)
function renderViewParts() {
  const view = state.view, chat = view === "chat";
  document.body.classList.toggle("view-chat", chat);  // styling only: chats keep their bubbles
  for (const b of document.querySelectorAll("#view-switch button")) {
    b.classList.toggle("active", b.dataset.view === view);
  }
  $("tale-bar").hidden = view !== "story";
  $("chat-bar").hidden = !chat;
  $("chronicle-bar").hidden = view !== "chronicle";
  sideLabel();
  $("chat-list").hidden = !chat;
  $("story-nav").hidden = view !== "story";
  $("chronicle-nav").hidden = view !== "chronicle";
  for (const b of document.querySelectorAll("#tabs button")) b.hidden = !b.dataset.views.split(" ").includes(view);
  $("ctx-status").hidden = chat;
  const tabBtn = document.querySelector(`#tabs button[data-tab="${activeTab}"]`);
  if (!tabBtn || tabBtn.hidden) showTab(lastTabOf[view]);
  else lastTabOf[view] = activeTab;
  renderCreatorBar();
  if (!chat) return;

  const c = state.chat;
  if (document.activeElement !== $("chat-title")) $("chat-title").value = c.title;
  document.title = `${c.title} · Chats · Tale Buffet`;
  $("chat-status").textContent = !c.storage ? "no storage" : c.save_error ? "autosave failed" : c.saved ? "saved" : "saved with the first message";
  $("chat-status").title = c.save_error || "";
  renderChatTab();
  const key = [c.id, c.rev, c.modified, c.title, c.saved, state.turns.length, state.tale.name, state.chronicle && state.chronicle.name,
    JSON.stringify(c.attached)].join("|");
  if (key !== chatListKey) { chatListKey = key; loadChats(); }
}

for (const b of document.querySelectorAll("#view-switch button")) {
  b.addEventListener("click", async () => {
    if (b.dataset.view === state.view) return;
    if (!(await confirmSwitchWhileBusy({ sameView: false }))) return;
    await flushContext();
    await flushChat();
    await flushChronicle();
    drafts[state.view] = $("input").value;
    await act("/api/view", { view: b.dataset.view });
    $("input").value = drafts[state.view] || "";
    updateSendLabel();
  });
}

// ---- chat bar ----
$("chat-title").addEventListener("change", (e) => act("/api/chat/update", { title: e.target.value, guard: state.chat.guard }));
$("chat-new").addEventListener("click", async () => { if (!(await confirmSwitchWhileBusy())) return; await flushChat(); await act("/api/chat/new", { attach: false }); $("input").focus(); });

// ---- chat list ----
let chatListKey = null;
async function loadChats() {
  let data;
  try { data = await api("/api/chats"); } catch (e) { $("chat-items").replaceChildren(el("div", { class: "muted" }, e.message)); return; }
  const here = data.tale;
  const item = (c) => el("div", {
      class: `chat-item${c.name === data.current ? " active" : ""}`, title: c.error || c.title,
      onclick: async () => { if (c.name !== data.current && !c.error && (await confirmSwitchWhileBusy())) { await flushChat(); await act("/api/chat/open", { id: c.name }); } },
    },
    el("div", { class: "chat-main" },
      el("div", { class: "chat-name" }, c.title || c.name,
        c.role === "creator" ? el("span", { class: "badge creator-mark", title: "A Creator chat (the field guide is in its prompt)" }, "Creator") : null),
      el("div", { class: "muted" }, `${c.modified.slice(0, 16).replace("T", " ")}${c.attached && !isTale(c) && !isChron(c) ? ` · ${c.attached_kind === "chronicle" ? "chronicle " : ""}${c.attached}` : ""}${c.error ? " · unreadable" : ""}`)),
    el("button", { class: "danger", title: "Delete this chat", onclick: async (e) => {
      e.stopPropagation();
      if (!(await ask(`Delete the chat “${c.title || c.name}”? This cannot be undone.`, { ok: "Delete", danger: true }))) return;
      await act("/api/chat/delete", { id: c.name });
    } }, "✕"));
  // Chats about the open tale, then about the open chronicle, then all others (section 16).
  const isTale = (c) => here && c.attached === here && (c.attached_kind || "tale") === "tale";
  const isChron = (c) => data.chronicle && c.attached === data.chronicle && c.attached_kind === "chronicle";
  const parts = [];
  if (!data.chats.some((c) => c.name === data.current)) {
    parts.push(el("div", { class: "chat-item active" }, el("div", { class: "chat-main" },
      el("div", { class: "chat-name" }, state.chat.title), el("div", { class: "muted" }, "new · not saved yet"))));
  }
  const group = (heading, list) => parts.push(heading ? el("h4", {}, heading) : null,
    ...(list.length ? list.map(item) : [el("div", { class: "muted" }, "none yet")]));
  if (here) group(`About ${data.tale_title || here}`, data.chats.filter(isTale));
  const chron = data.chats.filter(isChron);
  if (data.chronicle && chron.length) group(`About ${data.chronicle_title || data.chronicle}`, chron);
  group(here || chron.length ? "Other chats" : null, data.chats.filter((c) => !isTale(c) && !isChron(c)));  // the panel's own heading says Chats
  replaceNavList($("chat-items"), parts.filter(Boolean));
}

// ---- chat tab ----
let chatTimer = null, chatSaving = Promise.resolve(), attachNames = null;
function renderChatTab() {
  const c = state.chat;
  if (document.activeElement !== $("chat-system") && !chatTimer) $("chat-system").value = c.system_prompt;
  $("chat-system-state").textContent = $("chat-system").value === c.default_system_prompt ? "(default)" : "";
  // Written for the other attachment state (section 16, 2026-12-13): offer this state's default.
  $("chat-prompt-note").hidden = !c.prompt_note;
  $("chat-prompt-note").firstElementChild.textContent = c.prompt_note || "";
  updateTok("chat-system");
  const a = c.attached;
  const chron = !!a && a.kind === "chronicle";
  for (const box of document.querySelectorAll("#chat-ref input")) {
    box.checked = !!c.reference[box.dataset.part];
    box.disabled = !a;
  }
  for (const row of document.querySelectorAll("#chat-ref [data-chronicle]")) row.hidden = !chron;
  $("chat-scope").value = c.reference.transcript_scope || "scene";
  $("chat-scope").disabled = !c.reference.transcript;
  const what = chron ? "chronicle" : "tale";
  $("chat-attached-note").textContent = !a ? "Not attached: a plain chat."
    : c.attached_missing ? `The ${what} “${a.name}” cannot be read (deleted or renamed?). No story reference is sent.`
    : chron ? [c.scene.note, c.scene.open ? "The open chronicle, read live" : "Read from its saved file",
      `: ${c.scene.title} at its cursor${c.scene.follows ? " (the scene open in Chronicles)" : ""}.`].filter(Boolean).join(" ").replace(" :", ":")
    : a.name === state.tale.name ? "The open tale, read live (your latest edits included)." : "Read from its saved file.";
  const sel = $("chat-attached");
  const names = attachNames || { tales: [], chronicles: [] };
  const value = a ? `${a.kind}:${a.name}` : "";
  const opts = [["", "— none —", null]];
  for (const [kind, label] of [["tale", "Tales"], ["chronicle", "Chronicles"]]) {
    const list = names[kind === "tale" ? "tales" : "chronicles"].map((x) => [`${kind}:${x.name}`, x.title || x.name, label]);
    if (a && a.kind === kind && !list.some((o) => o[0] === value)) list.push([value, `${a.name} (missing)`, label]);
    opts.push(...list);
  }
  const optKey = opts.map((o) => o[0] + "=" + o[1]).join("|");
  if (sel.dataset.key !== optKey) {
    sel.dataset.key = optKey;
    const groups = {};
    const nodes = [];
    for (const [v, label, g] of opts) {
      const o = el("option", { value: v }, label);
      if (!g) { nodes.push(o); continue; }
      if (!groups[g]) { groups[g] = el("optgroup", { label: g }); nodes.push(groups[g]); }
      groups[g].append(o);
    }
    sel.replaceChildren(...nodes);
  }
  sel.value = value;
  $("chat-scene-row").hidden = !chron || !c.scene;
  if (chron && c.scene) {
    const ss = $("chat-scene");
    const sopts = [["", `Follow the open scene${c.scene.follows ? ` (now: ${c.scene.title})` : ""}`],
      ...c.scene.scenes.map((x) => [x.id, `${"\u00a0\u00a0".repeat(x.depth)}${x.title}`])];
    const skey = sopts.map((o) => o.join("=")).join("|");
    if (ss.dataset.key !== skey) {
      ss.dataset.key = skey;
      ss.replaceChildren(...sopts.map(([v, label]) => el("option", { value: v }, label)));
    }
    ss.value = c.scene.follows ? "" : c.scene.id;
  }
  if (attachNames === null) loadAttachNames();
}
async function loadAttachNames() {
  attachNames = { tales: [], chronicles: [] };
  try { attachNames.tales = (await api("/api/tales")).tales.filter((x) => !x.error); } catch { /* no storage */ }
  try { attachNames.chronicles = (await api("/api/chronicles")).chronicles.filter((x) => !x.error); } catch { /* no storage */ }
  renderChatTab();
}
$("chat-attached").addEventListener("focus", loadAttachNames);
$("chat-attached").addEventListener("change", (e) => {
  const v = e.target.value;
  if (!v) return act("/api/chat/update", { detach: true, guard: state.chat.guard });
  const i = v.indexOf(":");
  const kind = v.slice(0, i), name = v.slice(i + 1);
  act("/api/chat/update", { attached: kind === "tale" ? name : { kind, name, scene: null }, guard: state.chat.guard });
});
$("chat-scene").addEventListener("change", (e) => {
  const a = state.chat.attached;
  act("/api/chat/update", { attached: { kind: "chronicle", name: a.name, scene: e.target.value || null }, guard: state.chat.guard });
});
$("chat-scope").addEventListener("change", (e) =>
  act("/api/chat/update", { reference: { transcript_scope: e.target.value }, guard: state.chat.guard }));
for (const box of document.querySelectorAll("#chat-ref input")) {
  box.addEventListener("change", () => act("/api/chat/update", { reference: { [box.dataset.part]: box.checked }, guard: state.chat.guard }));
}
function saveChatNow() {
  clearTimeout(chatTimer);
  chatTimer = null;
  const system_prompt = $("chat-system").value;
  const guard = state.chat.guard;  // refused if another chat is open in the app now
  chatSaving = chatSaving.then(async () => {
    try { state = await api("/api/chat/update", { system_prompt, guard }); renderTopbar(); renderMeter(state.meter); }
    catch (e) { showStatus(`Chat settings not saved: ${e.message}`, "error"); }
  });
  return chatSaving;
}
function flushChat() { return chatTimer ? saveChatNow() : chatSaving; }
$("chat-system").addEventListener("input", () => {
  updateTok("chat-system");
  $("chat-system-state").textContent = "editing…";
  clearTimeout(chatTimer);
  chatTimer = setTimeout(saveChatNow, 500);
});
for (const id of ["chat-system-reset", "chat-prompt-use-default"]) {
  $(id).addEventListener("click", () => {
    $("chat-system").value = state.chat.default_system_prompt;
    saveChatNow().then(render);
  });
}

// ---------------------------------------------------------------------------
// Copy chat text into the story (Story summary, Plot Essentials, World Info, input)
// ---------------------------------------------------------------------------

// The story and chat views each keep their own unsent text in the shared input box.
const drafts = { story: "", chat: "", chronicle: "" };

// The selected text if the selection is inside the conversation: only the text
// areas of the turns (no role labels, buttons, version switchers), one part per
// turn, joined with a blank line. Otherwise the whole reply (its raw text).
function copySource(turn) {
  const sel = window.getSelection();
  if (sel && !sel.isCollapsed && sel.rangeCount) {
    const range = sel.getRangeAt(0);
    const parts = [];
    for (const box of document.querySelectorAll("#story .turn .content")) {
      if (!range.intersectsNode(box)) continue;
      const r = document.createRange();
      r.selectNodeContents(box);
      if (range.compareBoundaryPoints(Range.START_TO_START, r) > 0) r.setStart(range.startContainer, range.startOffset);
      if (range.compareBoundaryPoints(Range.END_TO_END, r) < 0) r.setEnd(range.endContainer, range.endOffset);
      const text = r.toString().trim();
      if (text) parts.push(text);
    }
    if (parts.length) return { text: parts.join("\n\n"), selected: true };
  }
  return { text: turn.content.trim(), selected: false };
}

// Chat → story copies (section 16; targets 2026-12-13). The target: the attached tale or
// chronicle scene after a confirmation, or for an unattached chat one picked from every
// saved tale and chronicle. Never the open document by default.
const COPY_NAMES = { plot_essentials: "Plot Essentials", authors_note: "Author's Note", summary: "Opening summary",
  world_info: "Lore", outline: "Outline", input: "Story input" };

function copyTargetLabel() {
  const c = state.chat, a = c.attached;
  const title = `“${c.attached_title || a.name}”`;
  return a.kind === "chronicle" && c.scene ? `${title} · ${c.scene.title}` : title;
}

async function chooseCopyTarget(field) {
  const c = state.chat, a = c.attached;
  if (a) {
    if (c.attached_missing) { showStatus(`The attached ${a.kind} “${a.name}” cannot be read (deleted or renamed?).`, "error"); return null; }
    const label = copyTargetLabel();
    const q = field === "summary" ? `Send to ${label}'s opening summary? It is shared by all branches.` : `Send to ${label}?`;
    if (!(await ask(q, { ok: "Send" }))) return null;
    return { target: null, kind: a.kind, name: a.name, label };
  }
  return pickCopyTarget(field);
}

// The picker: every saved tale and chronicle, newest first, in two groups; only documents
// that accept the field are enabled (Author's Note and Outline: chronicles).
async function pickCopyTarget(field) {
  let data;
  try { data = await api("/api/chat/copy_targets"); } catch (e) { showStatus(e.message, "error"); return null; }
  const d = $("copy-target-dialog"), list = $("ct-list"), filter = $("ct-filter");
  $("ct-title").textContent = `Send to… (${COPY_NAMES[field]})`;
  $("ct-note").hidden = field !== "summary";
  const total = data.tales.length + data.chronicles.length;
  filter.hidden = total <= 10;
  filter.value = "";
  let answer = null;
  const draw = () => {
    const q = filter.value.trim().toLowerCase();
    const parts = [];
    for (const [kind, heading, rows] of [["tale", "Tales", data.tales], ["chronicle", "Chronicles", data.chronicles]]) {
      const ok = data.fields[kind].includes(field === "input" ? "summary" : field);
      const shown = rows.filter((r) => !q || r.title.toLowerCase().includes(q) || r.name.toLowerCase().includes(q));
      parts.push(el("h4", {}, heading));
      if (!ok) parts.push(el("div", { class: "muted" }, `${COPY_NAMES[field]}: chronicles only`));
      if (!shown.length) parts.push(el("div", { class: "muted" }, rows.length ? "none match" : "none yet"));
      for (const r of shown) {
        const scene = kind === "chronicle" ? `→ Scene ${r.scene.n}: ${r.scene.title}` : "";
        parts.push(el("button", { class: "ct-item", disabled: !ok, onclick: () => {
          answer = { target: { kind, name: r.name, scene: kind === "chronicle" ? r.scene.id : null }, kind, name: r.name,
            label: `“${r.title}”${kind === "chronicle" ? ` · ${r.scene.title}` : ""}` };
          d.close();
        } }, el("span", {}, r.title), el("span", { class: "muted" }, ` ${scene}`)));
      }
    }
    list.replaceChildren(...parts);
  };
  filter.oninput = draw;
  draw();
  $("ct-cancel").onclick = () => d.close();
  return new Promise((resolve) => {
    d.addEventListener("close", () => resolve(answer), { once: true });  // also Esc
    d.showModal();
    if (!filter.hidden) filter.focus();
  });
}

async function chatCopy(field, src) {
  if (!src.text) return;
  await flushChat();
  await flushContext();
  await flushChronicle();
  const t = await chooseCopyTarget(field);
  if (!t) return;
  if (field === "input") { await copyToInput(t, src); return; }
  try {
    const r = await api("/api/chat/copy", { field, text: src.text, target: t.target, guard: state.chat.guard });
    state = r.state;
    if (ctx && r.context) {  // the open tale: the values at its cursor now
      ctx = r.context;
      ctxAt = state.tale_layer ? state.tale_layer.at : null;
      renderContext();
    }
    // a chronicle's Scene tab reloads its copy when the Chronicles view is shown again (ctxKeyNow)
    render();
    const what = src.selected ? "Selected text" : "Reply";
    const where = `${r.scene_title ? `${r.scene_title} of ` : ""}“${r.title}”`;
    showStatus(field === "world_info" ? `Lore entry “${r.entry.title}” added to ${where}. It has no trigger keys yet: add them in its Lore tab.`
      : field === "outline" ? `${what}: its beats were added after the outline of ${where}.`
      : `${what} (${src.text.length} chars) appended to the ${COPY_NAMES[field]} of ${where}.`);
  } catch (e) { showStatus(e.message, "error"); }
}

// → Story input: the target's view with the text in its input box (a tale that is not open
// is opened first, asking about unsaved changes as Open does).
async function copyToInput(t, src) {
  if (!(await confirmSwitchWhileBusy({ sameView: false }))) return;  // it switches view
  drafts.chat = $("input").value;
  let current = "";
  if (t.kind === "tale") {
    const same = t.name === state.tale.name;
    if (!same) {
      await openTale(t.name);
      if (state.tale.name !== t.name) return;  // cancelled, or it could not be opened
    }
    await act("/api/view", { view: "story" });
    if (same) current = (drafts.story || "").trimEnd();
  } else {
    const same = state.chronicle && state.chronicle.name === t.name;
    try {
      const r = await api("/api/chat/to_scene", { target: t.target, guard: state.chat.guard });
      state = r.state;
    } catch (e) { showStatus(e.message, "error"); return; }
    render();
    if (same) current = (drafts.chronicle || "").trimEnd();
  }
  $("input").value = current ? `${current}\n\n${src.text}` : src.text;
  updateSendLabel();
  scheduleMeter();
  $("input").focus();
  showStatus(t.kind === "tale" ? `Text placed in the input box of “${state.title || "Untitled"}”. Edit it, then Send.`
    : `Text placed in the input box of ${state.chronicle.scene.title} (Play). Edit it, then Send.`);
}

// ---------------------------------------------------------------------------
// Light Markdown for chat replies. Everything is HTML-escaped first, so model
// output can never inject markup; only the patterns below become tags.
// ---------------------------------------------------------------------------

function escapeHtml(s) {
  return s.replace(/&/g, "&amp;").replace(/</g, "&lt;").replace(/>/g, "&gt;").replace(/"/g, "&quot;");
}
// ---------------------------------------------------------------------------
// Emphasis in story text (section 16): *italic*, **bold**, ***both***. Display
// only: the stored and sent text keeps its asterisks (principle 2).
// An opener must be followed by a non-space, a closer preceded by one; spans
// never cross a blank line; an unmatched * (or a run of more than three) stays
// literal. Underscores are not emphasis, and there are no escapes.
// ---------------------------------------------------------------------------

// -> [{text, em, strong, marker}], the segments joined give `text` back exactly.
function emphasisTokens(text) {
  text = text || "";
  const n = text.length;
  const em = new Int32Array(n + 1), strong = new Int32Array(n + 1);  // difference arrays
  const marker = new Uint8Array(n);
  const space = (c) => c === undefined || /\s/.test(c);
  const blankLine = /\n[ \t]*\n/y;
  let stack = [];  // open delimiters: {start, count}; the unused ones are the leftmost `count` stars
  for (let i = 0; i < n;) {
    const c = text[i];
    if (c === "\n") {
      blankLine.lastIndex = i;
      if (blankLine.test(text)) stack = [];
      i++;
      continue;
    }
    if (c !== "*") { i++; continue; }
    let j = i;
    while (text[j] === "*") j++;
    const len = j - i;
    if (len <= 3) {
      const canOpen = !space(text[j]), canClose = !space(text[i - 1]);
      let rem = len, at = i;
      if (canClose) {
        while (rem > 0 && stack.length) {
          const o = stack[stack.length - 1];
          const use = o.count >= 2 && rem >= 2 ? 2 : 1;
          const from = o.start + o.count - use, to = at + use;  // the span, markers included
          const d = use === 2 ? strong : em;
          d[from]++; d[to]--;
          marker.fill(1, from, from + use);
          marker.fill(1, at, to);
          o.count -= use; rem -= use; at += use;
          if (!o.count) stack.pop();
        }
      }
      if (rem > 0 && canOpen) stack.push({ start: at, count: rem });
    }
    i = j;
  }
  const out = [];
  let e = 0, s = 0;
  for (let i = 0; i < n; i++) {
    e += em[i]; s += strong[i];
    const seg = { em: e > 0, strong: s > 0, marker: !!marker[i] };
    const last = out[out.length - 1];
    if (last && last.em === seg.em && last.strong === seg.strong && last.marker === seg.marker) last.text += text[i];
    else out.push({ text: text[i], ...seg });
  }
  return out;
}

// Story view: emphasis as <em> / <strong>, asterisks hidden. Escaped first.
function renderEmphasisHTML(text) {
  return emphasisTokens(text).map((t) => {
    if (t.marker) return "";
    let h = escapeHtml(t.text);
    if (t.strong) h = `<strong>${h}</strong>`;
    if (t.em) h = `<em>${h}</em>`;
    return h;
  }).join("");
}

// Editor backdrop: the same characters, marked by color only (real italics or
// bold would change glyph widths and the line breaks would drift from the textarea's).
function renderEmphasisBackdrop(text) {
  const html = emphasisTokens(text).map((t) => {
    const cls = [t.marker ? "emph-mark" : null, t.em ? "emph-em" : null, t.strong ? "emph-strong" : null].filter(Boolean);
    const h = escapeHtml(t.text);
    return cls.length ? `<span class="${cls.join(" ")}">${h}</span>` : h;
  }).join("");
  return text && text.endsWith("\n") ? html + " " : html;  // a div drops the empty last line a textarea shows
}

// Puts a highlight backdrop behind a textarea (section 13): the textarea stays
// the editor (caret, selection, undo, IME, paste are native) with transparent
// text; the backdrop behind it shows the text with emphasis marked. Returns the
// wrapper; `wrapper.setEmphasis(on)` switches the marking off and on.
const BACKDROP_STYLE = ["fontFamily", "fontSize", "fontWeight", "fontStyle", "fontStretch", "fontVariant", "fontKerning",
  "fontFeatureSettings", "lineHeight", "letterSpacing", "wordSpacing", "tabSize", "textIndent", "textTransform", "textAlign",
  "whiteSpace", "overflowWrap", "wordBreak", "paddingTop", "paddingLeft", "paddingBottom",
  "borderTopWidth", "borderRightWidth", "borderBottomWidth", "borderLeftWidth", "borderRadius"];
function resyncEmphasis() {
  for (const f of emphasisSyncs) {
    if (f.ta.isConnected) f();
    else if (f.done) emphasisSyncs.delete(f);  // a closed turn editor
  }
}
if (document.fonts) document.fonts.addEventListener("loadingdone", resyncEmphasis);
window.addEventListener("resize", resyncEmphasis);
function attachEmphasis(ta) {
  const wrap = el("div", { class: "emph-wrap" });
  const back = el("div", { class: "emph-backdrop", "aria-hidden": "true" });
  if (ta.parentNode) ta.replaceWith(wrap);
  wrap.append(back, ta);
  const sync = () => {
    if (wrap.classList.contains("emph-off")) return;
    back.innerHTML = renderEmphasisBackdrop(ta.value);
    if (ta.isConnected) {
      const cs = getComputedStyle(ta);
      for (const p of BACKDROP_STYLE) back.style[p] = cs[p];
      // The textarea's scrollbar narrows its text area: the backdrop gets the same width as padding.
      const bar = ta.offsetWidth - ta.clientWidth - parseFloat(cs.borderLeftWidth) - parseFloat(cs.borderRightWidth);
      back.style.paddingRight = `${parseFloat(cs.paddingRight) + Math.max(0, bar)}px`;
      // The textarea's own box, not the wrapper's: its resize handle gives it a width
      // of its own, and a wider backdrop would break its lines elsewhere (2026-12-15).
      back.style.width = `${ta.offsetWidth}px`;
      back.style.height = `${ta.offsetHeight}px`;
      sync.done = true;
    }
    back.scrollTop = ta.scrollTop;
  };
  sync.ta = ta;
  emphasisSyncs.add(sync);
  // Text set from code (clearing after Send, drafts, → Story input) fires no input event.
  const desc = Object.getOwnPropertyDescriptor(HTMLTextAreaElement.prototype, "value");
  Object.defineProperty(ta, "value", {
    configurable: true,
    get() { return desc.get.call(this); },
    set(v) { desc.set.call(this, v); sync(); },
  });
  ta.addEventListener("input", sync);
  ta.addEventListener("scroll", () => { back.scrollTop = ta.scrollTop; });
  new ResizeObserver(sync).observe(ta);  // the drag handle, a window resize, the side panel
  wrap.setEmphasis = (on) => {
    if (wrap.classList.contains("emph-off") === !on) return;
    wrap.classList.toggle("emph-off", !on);
    if (on) sync(); else back.replaceChildren();
  };
  sync();
  return wrap;
}
attachEmphasis($("input"));  // marked in tales and chronicle Play only: updateSendLabel switches it

function inlineMd(s) {
  return s
    .replace(/`([^`]+)`/g, "<code>$1</code>")
    .replace(/\*\*([^*]+)\*\*/g, "<strong>$1</strong>")
    .replace(/(^|[^*\w])\*([^*\n]+)\*(?!\w)/g, "$1<em>$2</em>")
    .replace(/(^|[^_\w])_([^_\n]+)_(?!\w)/g, "$1<em>$2</em>");
}
function renderMarkdown(text) {
  const out = [];
  const parts = escapeHtml(text || "").split(/^```[^\n]*\n?/m);
  parts.forEach((chunk, i) => {
    if (i % 2 === 1) { out.push(`<pre><code>${chunk.replace(/\n$/, "")}</code></pre>`); return; }
    for (const block of chunk.split(/\n{2,}/)) {
      const lines = block.split("\n").filter((l) => l.trim() !== "");
      if (!lines.length) continue;
      const h = lines[0].match(/^(#{1,4})\s+(.*)$/);
      if (h && lines.length === 1) { out.push(`<h${h[1].length}>${inlineMd(h[2])}</h${h[1].length}>`); continue; }
      if (lines.every((l) => /^\s*[-*+]\s+/.test(l))) {
        out.push(`<ul>${lines.map((l) => `<li>${inlineMd(l.replace(/^\s*[-*+]\s+/, ""))}</li>`).join("")}</ul>`); continue;
      }
      if (lines.every((l) => /^\s*\d+[.)]\s+/.test(l))) {
        out.push(`<ol>${lines.map((l) => `<li>${inlineMd(l.replace(/^\s*\d+[.)]\s+/, ""))}</li>`).join("")}</ol>`); continue;
      }
      if (lines.length === 1 && /^\s*(-{3,}|\*{3,})\s*$/.test(lines[0])) { out.push("<hr>"); continue; }
      if (lines.length > 1 && lines.every((l) => /^\s*\|.*\|\s*$/.test(l))) {  // a table (the field guide's quick map)
        const cells = (l) => l.trim().replace(/^\||\|$/g, "").split("|").map((c) => inlineMd(c.trim()));
        const rows = lines.filter((l) => !/^\s*\|[\s:|-]+\|\s*$/.test(l));
        const [head, ...body] = rows;
        out.push(`<table><thead><tr>${cells(head).map((c) => `<th>${c}</th>`).join("")}</tr></thead><tbody>`
          + body.map((r) => `<tr>${cells(r).map((c) => `<td>${c}</td>`).join("")}</tr>`).join("") + "</tbody></table>");
        continue;
      }
      if (lines.every((l) => /^&gt;\s?/.test(l))) {
        out.push(`<blockquote>${lines.map((l) => inlineMd(l.replace(/^&gt;\s?/, ""))).join("<br>")}</blockquote>`); continue;
      }
      out.push(`<p>${lines.map(inlineMd).join("<br>")}</p>`);
    }
  });
  return out.join("");
}


// ---------------------------------------------------------------------------
// Chronicles (section 20): left panel, scene head, Scene / Chronicle tabs,
// End scene. The scene's Plan and Play parts use the story area, the input
// and the buttons like chats and tales do.
// ---------------------------------------------------------------------------

function renderChronicleParts() {
  if (!inChronicle()) return;
  const c = state.chronicle;
  if (document.activeElement !== $("chronicle-title")) $("chronicle-title").value = c.title;
  document.title = `${c.title} · Chronicles · Tale Buffet`;
  $("chronicle-status").textContent = !c.storage ? "no storage" : c.save_error ? "autosave failed"
    : c.saved ? "saved" : "saved with the first change";
  $("chronicle-status").title = c.save_error || (c.name ? `${c.name}.json (named after the title)` : "");
  $("chronicle-duplicate").disabled = !c.storage || state.generating;
  renderSceneList();
  // Named branches of the open scene: its story only, not the planning conversation.
  $("nav-scene-branches").hidden = sceneTab() !== "play";
  if (sceneTab() === "play") renderBranches();
  renderChronicleTab();
  renderBeats();
  const key = [c.name, c.rev, c.modified, c.title, c.saved].join("|");
  if (key !== chronicleListKey) { chronicleListKey = key; loadChronicleList(); }
}

const STATUS_LABEL = { planning: "planning", playing: "playing", finished: "ended" };

function renderSceneHead() {
  const bar = $("scene-bar");
  bar.hidden = !inChronicle();
  $("scene-intro").hidden = true;
  if (bar.hidden) return;
  const sc = state.chronicle.scene;
  $("scene-name").textContent = sc.title;
  for (const b of document.querySelectorAll("#scene-tabs button")) {
    b.classList.toggle("active", b.dataset.tab === sc.tab);
  }
  $("scene-status").textContent = `${STATUS_LABEL[sc.status]} · ${sc.mode === "player" ? "Player" : "Co-author"} mode`;
  const start = sc.started_from;
  $("scene-intro").hidden = !(start && sc.tab === "plan");
  if (start) {
    $("scene-start-from").textContent = sc.parent_title ? `(“${sc.parent_title}”)` : "";
    $("scene-start-summary").textContent = start.summary || "(no summary)";
    const edits = start.wi_edits || [];
    $("scene-start-edits-box").hidden = !edits.length;
    $("scene-start-edits").textContent = edits.map((e) => `${e.title || "Untitled"} (${e.kind})`).join("\n");
    $("scene-start-wi-box").hidden = !!edits.length && !start.wi_suggestions;
    $("scene-start-wi").textContent = start.wi_suggestions || "(none)";
    const beats = start.beats || [];
    $("scene-start-beats-box").hidden = !beats.length;
    $("scene-start-beats").textContent = beatLines(beats);
    $("scene-start-redo").disabled = state.generating || !state.model;
  }
}

// A beat's title: its leading **bold** part, else its first line (as chronicle.beat_title).
const beatTitle = (text) => {
  const first = (text || "").trim().split("\n")[0].trim();
  const m = first.match(/^\*\*(.+?)\*\*/);
  return m ? m[1].trim() : first;
};
const beatLines = (beats) => beats.map((b, i) => `${i + 1}. ${beatTitle(b.text)} — ${b.status}`).join("\n");

// ---- Scene start… (2026-11-30): restore what the scene started with ----
let ssView = null;  // POST /api/scene/start: {scene, turn, created, fields, cards}
function renderSceneStartRow() {
  const sc = inChronicle() ? state.chronicle.scene : null;
  const start = sc && sc.start;
  $("sc-start-row").hidden = !start;
  if (start) $("sc-start-hint").textContent = `as at T${start.turn}, ${(start.created || "").slice(0, 10)}`;
}
const fieldText = (key, v) => key === "authors_note"
  ? `${v.text || "(empty)"}\n(depth ${v.depth}${v.enabled ? "" : ", switched off"})`
  : key === "outline" ? (v.length ? beatLines(v) : "(no beats)") : (v || "(empty)");
function cardText(c) {
  return c ? `${c.title || "(untitled)"} · keys: ${(c.keys || []).join(", ") || "(none)"}${c.enabled ? "" : " · off"}\n${c.content || "(empty)"}` : "";
}
function ssCompare(before, after) {
  return el("div", { class: "row", style: "align-items: flex-start" },
    el("div", { class: "grow" }, el("div", { class: "muted" }, "At the start"), el("pre", { class: "wi-readonly" }, before)),
    el("div", { class: "grow" }, el("div", { class: "muted" }, "Now"), el("pre", { class: "wi-readonly" }, after)));
}
function renderSceneStartDialog() {
  const v = ssView;
  $("ss-where").textContent = `· “${state.chronicle.scene.title}”, as at T${v.turn}`;
  const items = [];
  for (const f of v.fields) {
    const box = el("input", { type: "checkbox", "data-field": f.key });
    box.checked = !f.fixed;
    box.disabled = !!f.fixed;
    items.push(el("div", { class: "field" },
      el("label", { class: "row" }, box, el("b", {}, f.label),
        f.chronicle ? el("span", { class: "warning" }, "the chronicle's: changes every scene") : null,
        f.layered ? el("span", { class: "muted" }, "a summary sets this at the cursor: the restore changes your own version, hidden there") : null,
        f.fixed ? el("span", { class: "muted" }, `not here: ${f.fixed}`) : null),
      ssCompare(fieldText(f.key, f.start), fieldText(f.key, f.now))));
  }
  if (v.cards.length) items.push(el("div", { class: "field-head" }, el("b", {}, "Lore")));
  const word = { changed: "changed since: restore it", deleted: "deleted since: bring it back", added: "added since: remove it" };
  for (const c of v.cards) {
    const box = el("input", { type: "checkbox", "data-card": c.id, "data-status": c.status });
    box.checked = c.status !== "added";
    const title = ((c.start || c.now).title || "(untitled)").replace(/\n/g, " ");
    items.push(el("div", { class: "field" },
      el("label", { class: "row" }, box, el("b", {}, title), el("span", { class: "muted" }, word[c.status]),
        c.layered ? el("span", { class: "muted" }, "a summary changes it at the cursor") : null,
        c.status === "deleted" ? el("span", { class: "muted" }, "the scripts' versions of it do not come back") : null),
      c.status === "changed" ? ssCompare(cardText(c.start), cardText(c.now))
        : el("pre", { class: "wi-readonly" }, cardText(c.start || c.now))));
  }
  if (!items.length) items.push(el("p", {}, "Nothing changed since the scene began."));
  $("ss-body").replaceChildren(...items);
  $("ss-restore").disabled = !(v.fields.length || v.cards.length);
}
$("sc-start").addEventListener("click", async () => {
  await flushContext();
  try { ssView = await api("/api/scene/start", { scene: state.chronicle.scene.id }); }
  catch (e) { showStatus(e.message, "error"); return; }
  renderSceneStartDialog();
  $("scene-start-dialog").showModal();
});
$("ss-cancel").addEventListener("click", () => $("scene-start-dialog").close());
$("ss-restore").addEventListener("click", async () => {
  if (!ssView) return;
  const body = $("ss-body");
  const fields = [...body.querySelectorAll("input[data-field]")].filter((b) => b.checked).map((b) => b.dataset.field);
  const cards = [...body.querySelectorAll("input[data-card]")].filter((b) => b.checked);
  const restore = cards.filter((b) => b.dataset.status !== "added").map((b) => b.dataset.card);
  const remove = cards.filter((b) => b.dataset.status === "added").map((b) => b.dataset.card);
  if (!fields.length && !cards.length) { showStatus("Nothing is checked."); return; }
  try {
    state = await api("/api/scene/start/restore", { scene: ssView.scene, fields, restore, remove, guard: state.chronicle.guard });
  } catch (e) { showStatus(e.message, "error"); return; }
  $("scene-start-dialog").close();
  ssView = null;
  ctxRev = null;  // the scene's fields changed on the server: reload the tabs
  render();
  const n = fields.length + cards.length;
  showStatus(`Restored ${n} item${n === 1 ? "" : "s"} from the scene start.`);
});

$("scene-start-redo").addEventListener("click", () => {
  const p = state.chronicle.scene.parent;
  if (p) startRedoSummary(p.scene, p.leaf);
});

let chronicleListKey = null;
async function loadChronicleList() {
  let data;
  try { data = await api("/api/chronicles"); } catch (e) { $("chronicle-list").replaceChildren(el("div", { class: "muted" }, e.message)); return; }
  const item = (c) => el("div", {
      class: `nav-item${c.name === data.current ? " active" : ""}`, title: c.error || `${c.title || c.name}\n${c.name}.json`,
      onclick: async () => {
        if (c.name === data.current || c.error || !(await confirmSwitchWhileBusy())) return;
        await flushContext(); await flushChronicle();
        await act("/api/chronicle/open", { name: c.name });
        if (state.chronicle.name === c.name && state.tale.open_note) showStatus(state.tale.open_note, "warn");
      },
    },
    el("div", { class: "nav-main" },
      el("div", { class: "nav-name" }, c.title || c.name),
      el("div", { class: "muted" }, c.error ? "unreadable" : c.modified.slice(0, 16).replace("T", " "))),
    el("button", { class: "danger", title: `Delete the file ${c.name}.json`, onclick: async (e) => {
      e.stopPropagation();
      if (!(await ask(`Delete the chronicle “${c.title || c.name}” (${c.name}.json) with all its scenes? This cannot be undone.`, { ok: "Delete", danger: true }))) return;
      await act("/api/chronicle/delete", { name: c.name });
      chronicleListKey = null;
      render();
    } }, "✕"));
  const parts = [];
  if (!data.current) {
    parts.push(el("div", { class: "nav-item active" }, el("div", { class: "nav-main" },
      el("div", { class: "nav-name" }, state.chronicle.title), el("div", { class: "muted" }, "new · saved with the first change"))));
  }
  parts.push(...data.chronicles.map(item));
  if (!parts.length) parts.push(el("div", { class: "muted nav-hint" }, "No chronicles yet."));
  replaceNavList($("chronicle-list"), parts);
}

function renderSceneList() {
  const c = state.chronicle, busy = state.generating;
  const rows = c.scenes.map((r) => el("div", {
      class: `nav-item${r.id === c.scene.id ? " active" : ""}`, style: `padding-left: ${6 + r.depth * 14}px`,
      onclick: async () => { if (r.id !== c.scene.id && (await confirmSwitchWhileBusy())) openScene(r.id); },
    },
    el("div", { class: "nav-main" },
      el("div", { class: "nav-name" }, r.title, el("span", { class: "scene-status" }, STATUS_LABEL[r.status])),
      el("div", { class: "muted" }, r.from_turn ? `from T${r.from_turn}${r.from_branches && r.from_branches.length ? ` · ${r.from_branches.join(", ")}` : ""}` : "first scene")),
    el("button", { title: "Rename", disabled: busy, onclick: async (e) => {
      e.stopPropagation();
      const title = await ask("Scene title:", { input: r.title, ok: "Rename" });
      if (title && title.trim() && title.trim() !== r.title) await act("/api/scene/rename", { id: r.id, title: title.trim() });
    } }, "✎"),
    r.id === c.root_scene ? null : el("button", { class: "danger", title: "Delete this scene and the scenes after it", disabled: busy,
      onclick: async (e) => {
        e.stopPropagation();
        const byId = new Map(c.scenes.map((x) => [x.id, x]));
        const follows = (x) => { for (let p = x.parent; p; p = byId.get(p.scene)?.parent) if (p.scene === r.id) return true; return false; };
        const after = c.scenes.filter(follows).length;
        const also = after ? ` and the ${after} scene${after === 1 ? "" : "s"} that follow from it` : "";
        if (!(await ask(`Delete the scene “${r.title}”${also}? Its planning and story are deleted too. This cannot be undone.`, { ok: "Delete", danger: true }))) return;
        await flushContext();
        await act("/api/scene/delete", { id: r.id });
      } }, "✕")));
  $("scene-list").replaceChildren(...rows);
}

async function openScene(id) {
  await flushContext();
  await act("/api/scene/open", { id });
}

for (const b of document.querySelectorAll("#scene-tabs button")) {
  b.addEventListener("click", async () => {
    if (!inChronicle() || b.dataset.tab === sceneTab()) return;
    if (!(await confirmSwitchWhileBusy())) return;
    await flushContext();
    await act("/api/scene/tab", { tab: b.dataset.tab });
    updateSendLabel();
  });
}
$("chronicle-new").addEventListener("click", async () => {
  if (!(await confirmSwitchWhileBusy())) return;
  await flushContext(); await flushChronicle();
  await act("/api/chronicle/new", {});
  chronicleListKey = null;
  $("chronicle-title").focus();
  $("chronicle-title").select();
});
$("chronicle-title").addEventListener("change", (e) => act("/api/chronicle/update", { title: e.target.value, guard: state.chronicle.guard }));
$("chronicle-title").addEventListener("keydown", (e) => { if (e.key === "Enter") e.target.blur(); });

// ---- Scene tab: the open scene's world state (in `ctx`, saved like the tale's context) ----
const SCENE_TEXT = { plot_essentials: "sc-plot_essentials", summary: "sc-summary" };
function renderSceneTab() {
  if (!ctxScene || !ctx) return;
  renderSceneStartRow();
  for (const [key, id] of Object.entries(SCENE_TEXT)) { $(id).value = ctx[key] || ""; updateTok(id); }
  $("sc-an-text").value = ctx.authors_note.text;
  $("sc-an-depth").value = ctx.authors_note.depth;
  $("sc-an-enabled").checked = ctx.authors_note.enabled;
  updateTok("sc-an-text");
  renderSceneMode();
  renderBeats();
}

// The outline (2026-11-26): the user's beat list, edited item by item (the
// numbering is the order, so it cannot be broken by typing). Changes go to
// the story's last turn (the starting list while there are no turns), so
// they follow Undo, Retry and branches; the server keeps them (not `ctx`).
const BEAT_LABEL = { pending: "pending", done: "done", skipped: "skipped" };
let newBeat = false;  // an empty row for a beat being added (saved once it has text)
const plainBeats = (beats) => beats.map((b) => ({ text: b.text, status: b.status }));
function sendBeats(beats) {
  const sc = state.chronicle.scene;
  return act("/api/scene/outline", { scene: sc.id, beats, guard: state.chronicle.guard });
}
function renderBeats() {
  if (!inChronicle()) return;
  if ($("sc-beats").contains(document.activeElement)) return;  // a beat is being typed: keep it
  const sc = state.chronicle.scene;
  const beats = sc.beats || [];
  const off = state.generating || !!sc.beats_fixed;  // stored on a fixed turn: refused (section 20)
  $("sc-beats-hint").textContent = sc.beats_fixed ? `As at T${sc.beats_at_turn}. ${sc.beats_fixed}.`
    : sc.beats_at_turn
    ? `As at T${sc.beats_at_turn}, the story's last turn: changes apply from there on (Undo takes them back with the turn). The Play prompt shows each status, and [next] on the first pending beat.`
    : "The scene's starting outline: the story has no turns yet.";
  $("sc-beats-tok").textContent = `~${estimateTokens(beats.map((b, i) => `${i + 1}. ${b.text}`).join("\n"))} tok`;
  const rows = beats.map((b, i) => {
    const ta = el("textarea", { class: "beat-text", rows: Math.min(8, Math.max(1, b.text.split("\n").length)), disabled: off,
      title: "The beat's text, as the model reads it. Empty it to remove the beat." });
    ta.value = b.text;
    ta.addEventListener("change", () => {
      const list = plainBeats(beats);
      if (ta.value.trim()) list[i].text = ta.value.trim(); else list.splice(i, 1);
      sendBeats(list);
    });
    const move = (to) => { const list = plainBeats(beats); const [x] = list.splice(i, 1); list.splice(to, 0, x); sendBeats(list); };
    return el("div", { class: `beat beat-${b.status}` },
      el("span", { class: "beat-n" }, `${b.n}.`),
      ta,
      el("div", { class: "beat-tools" },
        el("span", { class: "segmented" }, ...["pending", "done", "skipped"].map((st) => el("button", {
          class: b.status === st ? "active" : "", disabled: off,
          onclick: () => { if (b.status !== st) act("/api/scene/beat", { scene: sc.id, n: b.n, status: st, guard: state.chronicle.guard }); },
        }, BEAT_LABEL[st]))),
        el("button", { class: "beat-upto", disabled: off,
          title: "This beat is done and the story continues from it: the earlier beats that are not done become skipped",
          onclick: () => act("/api/scene/beat", { scene: sc.id, n: b.n, up_to: true, guard: state.chronicle.guard }) },
        "Done up to here"),
        el("button", { title: "Move up", disabled: off || i === 0, onclick: () => move(i - 1) }, "↑"),
        el("button", { title: "Move down", disabled: off || i === beats.length - 1, onclick: () => move(i + 1) }, "↓"),
        el("button", { class: "danger", title: "Remove this beat", disabled: off,
          onclick: () => { const list = plainBeats(beats); list.splice(i, 1); sendBeats(list); } }, "✕")));
  });
  if (newBeat) {
    const ta = el("textarea", { class: "beat-text", rows: 2, placeholder: "The new beat. It is added when you leave the box." });
    ta.addEventListener("blur", () => {
      newBeat = false;
      if (ta.value.trim()) sendBeats([...plainBeats(beats), { text: ta.value.trim(), status: "pending" }]);
      else renderBeats();
    });
    rows.push(el("div", { class: "beat" }, el("span", { class: "beat-n" }, `${beats.length + 1}.`), ta));
    setTimeout(() => ta.focus(), 0);
  }
  if (!rows.length) rows.push(el("div", { class: "muted" }, "No beats yet."));
  $("sc-beats").replaceChildren(...rows);
  $("sc-beat-add").disabled = off || newBeat;
}
$("sc-beat-add").addEventListener("click", () => { newBeat = true; renderBeats(); });
function renderSceneMode() {
  const mode = inChronicle() ? state.chronicle.scene.mode : null;
  for (const b of document.querySelectorAll("#scene-mode button")) b.classList.toggle("active", b.dataset.mode === mode);
}
function readSceneFields() {
  if (!ctxScene || !ctx) return;
  for (const [key, id] of Object.entries(SCENE_TEXT)) ctx[key] = $(id).value;
  ctx.authors_note.text = $("sc-an-text").value;
  const depth = parseInt($("sc-an-depth").value, 10);
  ctx.authors_note.depth = Number.isFinite(depth) && depth >= 0 ? depth : 0;
  ctx.authors_note.enabled = $("sc-an-enabled").checked;
}
for (const id of [...Object.values(SCENE_TEXT), "sc-an-text"]) {
  $(id).addEventListener("input", () => { readSceneFields(); updateTok(id); scheduleContextSave(); });
}
$("sc-an-depth").addEventListener("change", () => { readSceneFields(); saveContextNow(); });
$("sc-an-enabled").addEventListener("change", () => { readSceneFields(); saveContextNow(); });
for (const b of document.querySelectorAll("#scene-mode button")) {
  b.addEventListener("click", async () => {
    if (!inChronicle() || b.dataset.mode === state.chronicle.scene.mode) return;
    await flushContext();
    await act("/api/scene/update", { id: state.chronicle.scene.id, mode: b.dataset.mode, guard: state.chronicle.guard });
    renderSceneMode();
  });
}

// Plan replies → the scene's fields, appended after a blank line (like the chat copy buttons).
async function copyToScene(field, src) {
  if (!src.text || !ctxScene || !ctx) return;
  if (field === "outline") return copyToOutline(src);
  const name = { outline: "Outline", plot_essentials: "Plot Essentials", authors_note: "Author's Note" }[field];
  if (field === "authors_note") {
    const cur = ctx.authors_note.text.trimEnd();
    ctx.authors_note.text = cur ? `${cur}\n\n${src.text}` : src.text;
  } else {
    const cur = (ctx[field] || "").trimEnd();
    ctx[field] = cur ? `${cur}\n\n${src.text}` : src.text;
  }
  renderSceneTab();
  await saveContextNow();
  showStatus(`${src.selected ? "Selected text" : "Reply"} (${src.text.length} chars) appended to this scene's ${name}.`);
}

// → Outline: the text becomes beats (its list items, else its paragraphs).
async function copyToOutline(src) {
  const sc = state.chronicle.scene;
  const n = (sc.beats || []).length;
  let how = "replace";
  if (n) {
    const answer = await ask(`The outline has ${n} beat${n === 1 ? "" : "s"}${sc.beats_at_turn ? ` (as at T${sc.beats_at_turn})` : ""}. Replace them with the beats of this ${src.selected ? "selection" : "reply"}, or add these after them?`,
      { ok: "Replace", alt: "Add after them" });
    if (!answer) return;
    how = answer === "alt" ? "append" : "replace";
  }
  await flushContext();
  await act("/api/scene/outline", { scene: sc.id, text: src.text, how, guard: state.chronicle.guard });
  const now = (state.chronicle.scene.beats || []).length;
  showStatus(`${how === "append" ? "Added to" : "The outline is now"} ${src.selected ? "the selected text" : "the reply"}: ${now} beat${now === 1 ? "" : "s"} (Scene tab).`);
}

// ---- Chronicle tab: AI Instructions, planning prompt, continuity, notes ----
let chTimer = null, chSaving = Promise.resolve();
function renderChronicleTab() {
  const c = state.chronicle;
  if (!chTimer) {
    for (const [id, key] of [["ch-instructions", "instructions"], ["ch-planning", "planning_prompt"], ["ch-notes", "notes"]]) {
      if (document.activeElement !== $(id)) $(id).value = c[key];
    }
    if (document.activeElement !== $("ch-continuity")) $("ch-continuity").value = c.continuity_turns;
  }
  updateNotesSize("ch-notes");
  updateTok("ch-instructions");
  updateTok("ch-planning");
  $("ch-planning-state").textContent = $("ch-planning").value === c.default_planning_prompt ? "(built-in)" : "(your own, for all chronicles)";
}
function saveChronicleNow() {
  clearTimeout(chTimer);
  chTimer = null;
  const turns = parseInt($("ch-continuity").value, 10);
  const body = {
    instructions: $("ch-instructions").value, planning_prompt: $("ch-planning").value, notes: $("ch-notes").value,
    continuity_turns: Number.isFinite(turns) && turns >= 0 ? turns : 0, guard: state.chronicle.guard,
  };
  chSaving = chSaving.then(async () => {
    try { state = await api("/api/chronicle/update", body); renderTopbar(); renderMeter(state.meter); renderChronicleParts(); }
    catch (e) { showStatus(`Chronicle settings not saved: ${e.message}`, "error"); }
  });
  return chSaving;
}
function flushChronicle() { return chTimer ? saveChronicleNow() : chSaving; }
for (const id of ["ch-instructions", "ch-planning", "ch-notes"]) {
  $(id).addEventListener("input", () => {
    if (id === "ch-notes") updateNotesSize(id); else updateTok(id);
    clearTimeout(chTimer);
    chTimer = setTimeout(saveChronicleNow, 500);
  });
}
$("ch-continuity").addEventListener("change", saveChronicleNow);
$("ch-planning-reset").addEventListener("click", () => {
  $("ch-planning").value = state.chronicle.default_planning_prompt;
  saveChronicleNow();
});

// ---- End scene / Redo summary ----
// The model's summary and World Info card edits come back to this dialog;
// nothing is stored until Accept. Redo summary (an existing ending) uses the
// same dialog: Accept replaces the ending, and the Story summary of next scenes
// already started only where ticked.
let endSceneJob = null;  // {scene, leaf, text, redo}
let esEdits = [];  // the edit rows shown: {kind, title, keys, content, card_id, current, on}
function renderEndSceneButton() {
  const b = $("end-scene");
  b.hidden = sceneTab() !== "play";
  $("propose-updates").hidden = sceneTab() !== "plan";
  $("scene-sep").hidden = !sceneTab();
  $("propose-updates").disabled = state.generating || !state.model;
  if (b.hidden) return;
  const cursor = state.turns[state.turns.length - 1];
  const ended = cursor && state.chronicle.scene.endings[cursor.id];
  b.textContent = ended ? "New next scene" : "End scene";
  b.title = ended ? "The scene already ends here: start another next scene from this ending (no model call)"
    : "End the scene at the last turn: the model writes a summary for the next scene's opening summary and Lore card edits";
  const fixed = !ended && state.fixed && state.fixed.reason;  // a path with next scenes (section 20)
  if (fixed) b.title = state.fixed.reason;
  b.disabled = state.generating || !cursor || (!ended && !state.model) || !!fixed;
}
$("end-scene").addEventListener("click", () => {
  const cursor = state.turns[state.turns.length - 1];
  if (!cursor) return;
  if (state.chronicle.scene.endings[cursor.id]) newNextScene(cursor.id);
  else startEndScene(cursor.id);
});

// A line diff (longest common subsequence) for the review dialogs.
function lineDiff(a, b) {
  const x = a ? a.split("\n") : [], y = b ? b.split("\n") : [];
  const n = x.length, m = y.length;
  const L = Array.from({ length: n + 1 }, () => new Int32Array(m + 1));
  for (let i = n - 1; i >= 0; i--) for (let j = m - 1; j >= 0; j--) {
    L[i][j] = x[i] === y[j] ? L[i + 1][j + 1] + 1 : Math.max(L[i + 1][j], L[i][j + 1]);
  }
  const out = [];
  let i = 0, j = 0;
  while (i < n && j < m) {
    if (x[i] === y[j]) { out.push(["=", x[i]]); i++; j++; }
    else if (L[i + 1][j] >= L[i][j + 1]) out.push(["-", x[i++]]);
    else out.push(["+", y[j++]]);
  }
  while (i < n) out.push(["-", x[i++]]);
  while (j < m) out.push(["+", y[j++]]);
  return out;
}
function renderDiff(box, before, after) {
  const ops = lineDiff(before, after);
  box.replaceChildren(...(ops.length ? ops.map(([t, line]) => el("div", { class: t === "-" ? "diff-del" : t === "+" ? "diff-add" : "diff-same" },
    `${t === "=" ? " " : t === "-" ? "−" : "+"} ${line}`)) : [el("div", { class: "muted" }, "(empty)")]));
}

function wiEditRow(e) {
  const keys = el("input", { spellcheck: "false", placeholder: "keys, comma-separated" });
  keys.value = (e.keys || []).join(", ");
  const title = el("input", { spellcheck: "false", placeholder: "title" });
  title.value = e.title || "";
  const content = el("textarea", { rows: 4 });
  content.value = e.content || "";
  const on = el("input", { type: "checkbox" });
  on.checked = e.on !== false;
  const diff = el("div", { class: "diff" });
  const sync = () => {
    e.on = on.checked; e.title = title.value; e.content = content.value;
    e.keys = keys.value.split(",").map((k) => k.trim()).filter(Boolean);
    if (e.kind === "changed" && e.current) renderDiff(diff, e.current.content, e.content);
  };
  for (const f of [keys, title, content]) f.addEventListener("input", sync);
  on.addEventListener("change", sync);
  sync();
  const kind = { new: "new card", changed: "changed", remove: "remove" }[e.kind] || e.kind;
  const head = el("label", { class: "wi-edit-head" }, on, el("span", { class: `badge wi-kind-${e.kind}` }, kind));
  if (e.kind === "remove") {
    return el("div", { class: "wi-edit" }, el("div", { class: "row" }, head,
      el("b", {}, e.title || "Untitled"), el("span", { class: "muted" }, "disable this card in the next scene")));
  }
  const parts = [el("div", { class: "row" }, head, title, keys), content];
  if (e.kind === "changed" && e.current) {
    parts.push(el("details", { class: "wi-edit-diff", open: true },
      el("summary", {}, "Changes against the current card"), diff));
  }
  return el("div", { class: "wi-edit" }, ...parts);
}
const checkedEdits = (rows) => rows.filter((e) => e.on !== false)
  .map((e) => ({ kind: e.kind, title: e.title, keys: e.keys || [], content: e.content || "", card_id: e.card_id || null }));

async function newNextScene(leaf) {
  const ending = state.chronicle.scene.endings[leaf];
  const stored = (ending && ending.wi_edits) || [];
  if (!stored.length) {
    const title = await ask("Title of the next scene (it starts from this ending, with its summary as its opening summary):", { input: state.chronicle.next_title, ok: "Create" });
    if (title === null) return;
    await flushContext();
    await act("/api/scene/next", { scene: state.chronicle.scene.id, leaf, title: title.trim() });
    return;
  }
  // The ending's stored World Info edits are offered again (2026-11-23).
  const rows = stored.map((e) => ({ ...e, on: true }));
  $("nn-where").textContent = `from “${state.chronicle.scene.title}”`;
  $("nn-title").value = state.chronicle.next_title;
  $("nn-edits").replaceChildren(...rows.map((e) => el("label", { class: "row" },
    (() => { const c = el("input", { type: "checkbox" }); c.checked = true; c.addEventListener("change", () => { e.on = c.checked; }); return c; })(),
    el("span", { class: `badge wi-kind-${e.kind}` }, e.kind), el("span", {}, e.title || "Untitled"))));
  $("nn-create").onclick = async () => {
    await flushContext();
    try {
      state = await api("/api/scene/next", { scene: state.chronicle.scene.id, leaf, title: $("nn-title").value.trim(), wi_edits: checkedEdits(rows) });
    } catch (e) { showStatus(e.message, "error"); return; }
    $("next-scene-dialog").close();
    render();
  };
  $("next-scene-dialog").showModal();
}
$("nn-cancel").addEventListener("click", () => $("next-scene-dialog").close());

function endSceneMode(mode) {  // "ready" | "progress" | "form" | "error"
  if (endSceneJob) endSceneJob.mode = mode;
  $("es-progress").hidden = mode === "form" || mode === "ready";
  $("es-form").hidden = mode !== "form";
  $("es-start").hidden = mode !== "ready";
  $("es-accept").hidden = mode !== "form";
  $("es-retry").hidden = mode === "progress" || mode === "ready";
  $("es-cancel").textContent = mode === "progress" ? "Stop" : "Cancel";
  renderRun("es", mode === "progress");
}

async function startEndScene(leaf) {
  if (state.generating) return;
  await flushContext();
  const turn = state.turns.findIndex((t) => t.id === leaf);
  endSceneJob = { scene: state.chronicle.scene.id, leaf, text: "", redo: false };
  $("es-where").textContent = `“${state.chronicle.scene.title}” at T${turn + 1}`;
  $("es-start").textContent = "End scene";
  await loadRun("es", "end_scene", false);
  openEndSceneDialog("Asking the model for a summary and Lore changes…");
  if (!$("es-title").value || $("es-title").dataset.forScene !== endSceneJob.scene) {
    $("es-title").value = state.chronicle.next_title;
    $("es-title").dataset.forScene = endSceneJob.scene;
  }
}

// Sent from the dialog (section 21: what runs is shown first and can be changed).
async function runEndScene() {
  const job = endSceneJob;
  if (!job || state.generating) return;
  job.text = "";
  job.thought = 0;
  openEndSceneDialog(job.redo ? "Asking the model again for the summary and Lore changes…"
    : "Asking the model for a summary and Lore changes…", "progress");
  const run = runOverride("es");
  await generate(job.redo ? "redo_summary" : "end_scene",
    job.redo ? { node_id: job.leaf, scene: job.scene, run } : { node_id: job.leaf, run });
  if (endSceneJob === job && job.mode === "progress" && !state.generating) {  // refused before it started
    $("es-progress-text").textContent = `${$("status").textContent || "The request failed."} Nothing was changed.`;
    endSceneMode("error");
  }
}

async function startRedoSummary(sceneId, leaf) {
  if (state.generating) return;
  await flushContext();
  const row = state.chronicle.scenes.find((s) => s.id === sceneId);
  endSceneJob = { scene: sceneId, leaf, text: "", redo: true };
  $("es-where").textContent = `· redo the summary of “${row ? row.title : "the scene"}”`;
  $("es-start").textContent = "Redo summary";
  await loadRun("es", "redo_summary", false);
  openEndSceneDialog("Asking the model again for the summary and Lore changes…");
}

function openEndSceneDialog(text, mode = "ready") {
  $("es-progress-text").textContent = text;
  followBox($("es-stream")).textContent = "";
  $("es-limit").textContent = "";
  $("es-reasoning-box").hidden = true;
  $("es-accept").textContent = endSceneJob.redo ? "Accept (replace the ending)" : "Accept & plan next scene";
  $("es-title-row").hidden = endSceneJob.redo;
  $("es-next-box").hidden = true;
  endSceneMode(mode);
  if (!$("end-scene-dialog").open) $("end-scene-dialog").showModal();
}

function fillEndSceneForm(r) {
  $("es-summary").value = r.summary;
  $("es-wi").value = r.wi_suggestions;
  esEdits = (r.wi_edits || []).map((e) => ({ ...e, on: true }));
  $("es-edits").replaceChildren(...(esEdits.length ? esEdits.map(wiEditRow) : [el("div", { class: "muted" }, "No card edits.")]));
  // Redo summary on an ending with next scenes (2026-11-30): they stay as they
  // are, and Accept starts a new next scene from the new summary.
  const next = r.redo ? r.next || [] : [];
  $("es-edits-hint").textContent = !r.redo || next.length
    ? "the checked ones are applied to the next scene's Lore; this scene keeps its cards"
    : "kept with the ending; applied to next scenes started from it later";
  if (r.redo) {
    $("es-accept").textContent = next.length ? "Accept & plan a new next scene" : "Accept (replace the ending)";
    $("es-title-row").hidden = !next.length;
    if (next.length) $("es-title").value = r.next_title || "";
  }
  const notes = [];
  if (r.left_out) notes.push(`The scene did not fit the context: ${r.left_out} early turn(s) were left out of this request.`);
  if (r.wi_trimmed) notes.push("Not all Lore cards fit the context: the model saw only the cards the scene mentions.");
  $("es-note").hidden = !notes.length;
  $("es-note").textContent = notes.join(" ");
  $("es-beats-box").hidden = !(r.beats && r.beats.length);
  $("es-beats").textContent = beatLines(r.beats || []);
  $("es-next-box").hidden = !next.length;
  $("es-next").replaceChildren(...next.map((n) => el("div", {}, `“${n.title}”`)));
}

function handleEndSceneEvent(ev) {
  if (ev.type === "start") {
    if (ev.action !== "end_scene" && ev.action !== "redo_summary") return false;
    if (ev.warnings && ev.warnings.length) $("es-progress-text").textContent = ev.warnings.join(" · ");
    $("es-limit").textContent = outputLimitLine(ev.output_limit);
    return true;
  }
  if (ev.type === "reasoning" || ev.type === "content") {
    waitingForFirstToken = false;
    showStatus("");
    if (ev.type === "content") { endSceneJob.text += ev.text; setFollowed($("es-stream"), endSceneJob.text); }
    else $("es-progress-text").textContent = thinkingProgress(endSceneJob, ev.text);
    return true;
  }
  if (ev.type === "done") {
    waitingForFirstToken = false;
    showStatus("");
    state = ev.state;
    const r = ev.end_scene;
    showTaskNotes(ev, "es");
    if (r) {
      fillEndSceneForm(r);
      if (ev.output_note) { $("es-note").hidden = false; $("es-note").textContent = [ev.output_note, $("es-note").textContent].filter(Boolean).join(" "); }
      endSceneMode("form");
      if (!$("end-scene-dialog").open) $("end-scene-dialog").showModal();  // closed with Esc while it ran
      $("es-summary").focus();
    } else {
      $("es-progress-text").textContent = ev.status === "aborted" ? "Aborted. Nothing was changed."
        : ev.status === "empty" ? ev.error || "Empty reply. Nothing was changed."
        : `Error: ${ev.error || "no result"}. Nothing was changed.`;
      endSceneMode("error");
    }
    return true;
  }
  return ev.type === "heartbeat" || ev.type === "reclassify" || ev.type === "runaway";
}

$("es-start").addEventListener("click", () => runEndScene());
$("es-retry").addEventListener("click", () => runEndScene());
// Stop while the request runs (the dialog stays open and shows what arrived), Cancel otherwise.
$("es-cancel").addEventListener("click", () => {
  if (endSceneJob && endSceneJob.mode === "progress") stopRequest();
  else $("end-scene-dialog").close();
});
$("end-scene-dialog").addEventListener("close", () => {
  if (!state.generating) { endSceneJob = null; delete runJobs.es; }
});
$("es-accept").addEventListener("click", async () => {
  if (!endSceneJob) return;
  const job = endSceneJob;
  const edits = checkedEdits(esEdits);
  if (job.redo) {
    let r;
    try {
      await flushContext();
      r = await api("/api/scene/redo_summary", {
        scene: job.scene, leaf: job.leaf, summary: $("es-summary").value, wi_suggestions: $("es-wi").value,
        wi_edits: edits, next_title: $("es-title").value.trim(), guard: state.chronicle.guard,
      });
    } catch (e) { showStatus(e.message, "error"); return; }
    state = r.state;
    endSceneJob = null;
    $("es-title").value = "";
    $("end-scene-dialog").close();
    render();
    showStatus(r.scene
      ? `“${state.chronicle.scene.title}” starts from the new summary and is open in Plan. The next scenes already started keep the summary they started from.`
      : "The ending's summary was replaced.");
    return;
  }
  try {
    state = await api("/api/scene/end", {
      scene: job.scene, leaf: job.leaf, summary: $("es-summary").value, wi_suggestions: $("es-wi").value,
      wi_edits: edits, next_title: $("es-title").value.trim(), guard: state.chronicle.guard,
    });
  } catch (e) { showStatus(e.message, "error"); return; }
  endSceneJob = null;
  $("es-title").value = "";
  $("end-scene-dialog").close();
  render();
  const applied = edits.length ? ` ${edits.length} Lore change${edits.length === 1 ? " was" : "s were"} applied to its cards.` : "";
  showStatus(`The scene ended. “${state.chronicle.scene.title}” is open in Plan; its opening summary ends with the summary.${applied}`);
});

// The dialogs do not show the thinking itself: say how much has come, so a
// long think does not look like a hang (GLM-5.3 at Max effort, 2026-11-26).
function thinkingProgress(job, text) {
  job.thought = (job.thought || 0) + (text || "").length;
  return `The model is thinking… (${job.thought.toLocaleString()} characters so far)`;
}
// The output limit of a one-off request (2026-11-27): the remaining context, capped.
function outputLimitLine(lim) {
  if (!lim) return "";
  const why = lim.max_tokens > lim.top_bar ? `the remaining context; cap ${lim.cap.toLocaleString()}`
    : `the top bar's Max output: no more context is left`;
  return `Output limit: ${lim.max_tokens.toLocaleString()} tokens (${why})`;
}
// After the request: a refused limit, and the reasoning of a result without one.
function showTaskNotes(ev, prefix) {
  const box = $(`${prefix}-reasoning-box`);
  box.hidden = !ev.reasoning;
  box.open = false;
  $(`${prefix}-reasoning`).textContent = ev.reasoning || "";
  if (ev.output_note) $(`${prefix}-limit`).textContent = ev.output_note;
}

// ---- Scene start: Propose updates (Plot Essentials, Author's Note) ----
// The planning prompt plus a request; the reply is reviewed as a diff and
// never becomes a planning turn.
let suJob = null;  // {scene, text, result}
function renderUpkeep() {
  const sc = inChronicle() ? state.chronicle.scene : null;
  const show = !!(sc && sc.upkeep_hint) && !state.generating;
  $("upkeep-hint").hidden = !show;
  if (show) {
    $("upkeep-hint-text").textContent = `Plot Essentials and Author's Note are as “${sc.parent_title}” left them.`;
    $("upkeep-propose").disabled = !state.model;
  }
}
function renderPreviewBar() {
  $("preview-bar").hidden = !preview;
  $("composer").classList.toggle("previewing", !!preview);
  if (preview) $("guided-panel").hidden = true;
}
$("preview-back").addEventListener("click", endPreview);
$("preview-branch").addEventListener("click", () => {
  const turns = shownTurns();
  if (turns.length) newBranch(turns[turns.length - 1].id);
});

// Fixed paths (2026-11-29, section 20): where no turn may follow the cursor
// (a path with next scenes, and the branch was not forked here) the input and
// the generation buttons are put away and the bar says why. At an ending it
// offers New next scene and New branch here; a branch forked there plays on.
function renderEndedLock() {
  const cursor = sceneTab() === "play" ? state.turns[state.turns.length - 1] : null;
  const why = cursor && !preview && state.fixed ? state.fixed.add_reason : null;
  const atEnding = !!(cursor && state.chronicle.scene.endings[cursor.id]);
  $("composer").classList.toggle("ended-lock", !!why);
  $("ended-bar").hidden = !why;
  if (why) {
    $("guided-panel").hidden = true;
    $("ended-text").textContent = `${atEnding ? "The scene ends at this turn. " : ""}${why}.`;
    $("ended-next").hidden = !atEnding;
    $("ended-next").disabled = $("ended-branch").disabled = state.generating;
  }
}
$("ended-next").addEventListener("click", () => {
  const cursor = state.turns[state.turns.length - 1];
  if (cursor) newNextScene(cursor.id);
});
$("ended-branch").addEventListener("click", () => {
  const cursor = state.turns[state.turns.length - 1];
  if (cursor) newBranch(cursor.id);
});

$("upkeep-propose").addEventListener("click", () => startSceneUpdate());
$("propose-updates").addEventListener("click", () => startSceneUpdate());
$("upkeep-dismiss").addEventListener("click", () => act("/api/scene/hint_dismiss", { id: state.chronicle.scene.id }));

function sceneUpdateMode(mode) {  // "ready" | "progress" | "form" | "error"
  if (suJob) suJob.mode = mode;
  $("su-progress").hidden = mode === "form" || mode === "ready";
  $("su-form").hidden = mode !== "form";
  $("su-start").hidden = mode !== "ready";
  $("su-accept-both").hidden = mode !== "form";
  $("su-retry").hidden = mode === "progress" || mode === "ready";
  $("su-cancel").textContent = mode === "progress" ? "Stop" : "Cancel";
  renderRun("su", mode === "progress");
}

async function startSceneUpdate() {
  if (state.generating || !inChronicle()) return;
  await flushContext();
  suJob = { scene: state.chronicle.scene.id, text: "", result: null };
  $("su-where").textContent = `for “${state.chronicle.scene.title}”`;
  $("su-note").hidden = true;
  await loadRun("su", "scene_update", false);
  sceneUpdateMode("ready");
  if (!$("scene-update-dialog").open) $("scene-update-dialog").showModal();
}

// Sent from the dialog (section 21: what runs is shown first and can be changed).
async function runSceneUpdate() {
  const job = suJob;
  if (!job || state.generating) return;
  job.text = "";
  job.result = null;
  job.thought = 0;
  $("su-progress-text").textContent = "Asking the model for Plot Essentials and Author's Note…";
  followBox($("su-stream")).textContent = "";
  $("su-limit").textContent = "";
  $("su-reasoning-box").hidden = true;
  $("su-note").hidden = true;
  sceneUpdateMode("progress");
  await generate("scene_update", { run: runOverride("su") });
  if (suJob === job && job.mode === "progress" && !state.generating) {  // refused before it started
    $("su-progress-text").textContent = `${$("status").textContent || "The request failed."} Nothing was changed.`;
    sceneUpdateMode("error");
  }
}

const SU_FIELDS = [["plot_essentials", "Plot Essentials"], ["authors_note", "Author's Note"]];
function fillSceneUpdate(r) {
  suJob.result = r;
  const rows = [];
  for (const [key, label] of SU_FIELDS) {
    const proposed = r.proposed[key];
    const current = r.current[key] || "";
    if (proposed === null || proposed === undefined) {
      rows.push(el("div", { class: "field" }, el("div", { class: "field-head" }, el("b", {}, label), el("span", { class: "muted" }, " no section in the reply: no change"))));
      continue;
    }
    const diff = el("div", { class: "diff" });
    const ta = el("textarea", { rows: 8, "data-field": key });
    ta.value = proposed;
    ta.addEventListener("input", () => renderDiff(diff, current, ta.value));
    renderDiff(diff, current, proposed);
    const accept = el("button", { onclick: () => acceptSceneUpdate([key]) }, `Accept ${label}`);
    rows.push(el("div", { class: "field su-field", "data-field": key },
      el("div", { class: "field-head" }, el("b", {}, label), proposed === current ? el("span", { class: "muted" }, " (the same as now)") : null),
      el("div", { class: "su-cols" }, diff, ta), el("div", { class: "row" }, accept)));
  }
  $("su-fields").replaceChildren(...rows);
}

async function acceptSceneUpdate(keys) {
  if (!suJob || !suJob.result) return;
  if (ctxScene !== suJob.scene || !ctx) { showStatus("Another scene is open now: open the scene again to accept.", "error"); return; }
  const done = [];
  for (const key of keys) {
    const ta = $("su-fields").querySelector(`textarea[data-field="${key}"]`);
    if (!ta) continue;
    if (key === "authors_note") ctx.authors_note.text = ta.value; else ctx[key] = ta.value;
    done.push(key);
    const box = $("su-fields").querySelector(`.su-field[data-field="${key}"]`);
    if (box) box.replaceWith(el("div", { class: "field" }, el("b", {}, SU_FIELDS.find(([k]) => k === key)[1]), el("span", { class: "muted" }, " accepted")));
  }
  if (!done.length) return;
  renderSceneTab();
  await saveContextNow();  // one save of the scene's context (with its guard)
  render();
  if (!$("su-fields").querySelector("textarea")) $("scene-update-dialog").close();
  showStatus(`Accepted: ${done.map((k) => SU_FIELDS.find(([f]) => f === k)[1]).join(" and ")}.`);
}

function handleSceneUpdateEvent(ev) {
  if (ev.type === "start") {
    if (ev.action !== "scene_update") return false;
    $("su-limit").textContent = outputLimitLine(ev.output_limit);
    return true;
  }
  if (ev.type === "reasoning" || ev.type === "content") {
    waitingForFirstToken = false;
    showStatus("");
    if (ev.type === "content") { suJob.text += ev.text; setFollowed($("su-stream"), suJob.text); }
    else $("su-progress-text").textContent = thinkingProgress(suJob, ev.text);
    return true;
  }
  if (ev.type === "done") {
    waitingForFirstToken = false;
    showStatus("");
    state = ev.state;
    showTaskNotes(ev, "su");
    $("su-note").hidden = !(ev.scene_update && ev.output_note);
    $("su-note").textContent = ev.output_note || "";
    if (ev.scene_update) {
      fillSceneUpdate(ev.scene_update);
      sceneUpdateMode("form");
      if (!$("scene-update-dialog").open) $("scene-update-dialog").showModal();
    } else {
      $("su-progress-text").textContent = ev.status === "aborted" ? "Aborted. Nothing was changed."
        : ev.status === "empty" ? ev.error || "Empty reply. Nothing was changed."
        : `Error: ${ev.error || "no result"}. Nothing was changed.`;
      sceneUpdateMode("error");
    }
    return true;
  }
  return ev.type === "heartbeat" || ev.type === "reclassify" || ev.type === "runaway";
}
$("su-accept-both").addEventListener("click", () => acceptSceneUpdate(SU_FIELDS.map(([k]) => k)));
$("su-start").addEventListener("click", () => runSceneUpdate());
$("su-retry").addEventListener("click", () => runSceneUpdate());
$("su-cancel").addEventListener("click", () => {
  if (suJob && suJob.mode === "progress") stopRequest();
  else $("scene-update-dialog").close();
});
$("scene-update-dialog").addEventListener("close", () => { if (!state.generating) { suJob = null; delete runJobs.su; } });

// ---- Point of view and protagonist (2026-11-30, section 5.1) ----
// Two settings in the context (`ctx.pov`), saved with it: the mode and the
// protagonist (a typed name, or a World Info card, whose title is the name).
// The app adds one line to the prompt and never edits the fields; the server
// lists what in them contradicts the setting (`conflicts`, warnings only).
const POV_DEFAULT = { mode: "fields", protagonist: { name: "", card_id: null } };
const povOf = (c) => (c && c.pov ? c.pov : JSON.parse(JSON.stringify(POV_DEFAULT)));
const povView = () => (inChronicle() ? state.chronicle.scene.pov : state.pov);
const povChangeNoted = new Set();  // documents the change-POV note was shown for (once each)
let povProblem = null;  // {box, text}: a choice that was not saved (a mode that needs a name)

// The card a typed protagonist name links to: one titled so (any case).
function povCard(cards, name) {
  const t = (name || "").trim().toLowerCase();
  return t ? (cards || []).find((e) => e.title.trim().toLowerCase() === t) || null : null;
}
function povName(c, pov) {
  const card = pov.protagonist.card_id && (c.world_info || []).find((e) => e.id === pov.protagonist.card_id);
  return card ? (card.title.trim() || pov.protagonist.name) : pov.protagonist.name;
}

function renderPov() {
  const id = ctxScene ? "sc-pov" : "ctx-pov";
  $(ctxScene ? "ctx-pov" : "sc-pov").replaceChildren();
  const box = $(id), view = state && povView();
  if (!ctx || !view) { box.replaceChildren(); return; }
  if (box.contains(document.activeElement)) { renderPovNotes(box, view); return; }  // being typed in
  const pov = povOf(ctx);
  const mode = el("select", { class: "pov-mode", id: `${id}-mode`, title: "How the narrator tells the story" },
    ...Object.entries(view.modes).map(([k, label]) => el("option", { value: k }, label)));
  mode.value = pov.mode;
  const list = `${id}-cards`;
  const name = el("input", { class: "pov-name", id: `${id}-name`, list, spellcheck: "false",
    placeholder: "a name, or pick a Lore card", title:"Whom the story follows: type a name, or pick a card (its title is the name, renaming the card renames the protagonist)" });
  name.value = povName(ctx, pov);
  const cards = el("datalist", { id: list }, ...(ctx.world_info || []).filter((e) => e.title.trim())
    .map((e) => el("option", { value: e.title.trim() })));
  mode.addEventListener("change", () => commitPov(box, mode.value, name.value));
  name.addEventListener("change", () => commitPov(box, mode.value, name.value));
  const convert = !ctxScene && state.pov_offer
    ? el("button", { onclick: () => openPovDialog(), title: "Rewrite the imported fields without a point of view, with the model (offered until the first new turn)" }, "Convert point of view…")
    : null;
  // Items of the Setup section's label / field grid (the box itself is display: contents).
  box.replaceChildren(...kids(
    el("span", { class: "lbl" }, el("label", { for: `${id}-mode` }, "Point of view"), " ", helpIcon("pov_mode")),
    el("div", { class: "field-row" }, mode),
    el("label", { class: "lbl", for: `${id}-name` }, "Protagonist"),
    el("div", { class: "field-row" }, name, cards),
    convert ? el("span", { class: "lbl" }) : null,
    convert ? el("div", { class: "field-row" }, convert) : null,
    el("div", { class: "pov-notes full" })));
  renderPovNotes(box, view);
}

function renderPovNotes(box, view) {
  const notes = box.querySelector(".pov-notes");
  if (!notes) return;
  const items = [];
  if (povProblem && povProblem.box === box) items.push(el("div", { class: "warning" }, povProblem.text));
  if (view.card_note) items.push(el("div", { class: "warning" }, `${view.card_note}: “${view.name}” is used.`));
  if (view.pin) {
    items.push(el("div", { class: "muted" }, `Pin ${view.pin.name}'s card so the narrator always has it. `,
      el("button", { onclick: () => pinPovCard(view.pin.card_id), title: "Make the card always on" }, "Pin")));
  }
  if (view.conflicts.length) {
    items.push(el("ul", { class: "pov-conflicts warning", title: view.rules },
      ...view.conflicts.map((c) => el("li", {}, c.message))));
  }
  notes.replaceChildren(...items);
}

function commitPov(box, mode, typed) {
  const view = povView();
  const card = povCard(ctx.world_info, typed);
  const pov = { mode, protagonist: { name: card ? card.title.trim() : typed.trim(), card_id: card ? card.id : null } };
  if (view.needs_name.includes(mode) && !pov.protagonist.name) {
    povProblem = { box, text: `${view.modes[mode]} needs the protagonist's name: type it, or pick their Lore card. Not saved yet.` };
    renderPovNotes(box, view);
    return;
  }
  povProblem = null;
  const before = povOf(ctx).mode;
  ctx.pov = pov;
  if (before !== mode && view.turns > 20 && !povChangeNoted.has(ctxDocNow())) {
    povChangeNoted.add(ctxDocNow());
    showStatus(`The story so far stays as written; the narrator tends to follow the newest turns' style.${view.chronicle
      ? " In a chronicle, changing the point of view at a new scene works better." : ""}`, "warn");
  }
  saveContextNow().then(renderPov);
}

function pinPovCard(cardId) {
  const card = ctx && (ctx.world_info || []).find((e) => e.id === cardId);
  if (!card) return;
  card.always_on = true;
  renderWorldInfo();
  saveContextNow().then(renderPov);
}

// ---- Convert point of view on import (2026-11-30, section 15) ----
// After an AI Dungeon or KoboldAI Lite import, and from the Context tab until
// the first new turn: one request rewrites AI Instructions, Plot Essentials,
// the Author's Note and the protagonist card POV-neutral; reviewed per field.
let pvJob = null;  // {info, cards, text, result, target}
function povDialogMode(mode) {  // "setup" | "progress" | "form" | "error"
  $("pv-setup").hidden = mode !== "setup";
  $("pv-progress").hidden = mode === "setup" || mode === "form";
  $("pv-form").hidden = mode !== "form";
  $("pv-go").hidden = mode !== "setup" || !$("pv-convert-on").checked;
  $("pv-parts").hidden = !$("pv-convert-on").checked;
  $("pv-set").hidden = mode !== "setup";
  $("pv-accept").hidden = mode !== "form";
  $("pv-retry").hidden = mode !== "form" && mode !== "error";
  if (pvJob) pvJob.mode = mode;
  $("pv-cancel").textContent = mode === "setup" ? "Skip" : mode === "progress" ? "Stop" : "Cancel";
  renderRun("pv", mode === "progress");
}
function renderPovTemplateState() {
  const info = pvJob && pvJob.info, t = $("pv-template").value;
  if (!info) return;
  $("pv-template-state").textContent = t === info.saved_default
    ? (t === info.default_template ? "(built-in)" : "(your default)") : "(edited, used for this conversion)";
}
async function openPovDialog() {
  if (state.generating) return;
  await flushContext();
  let info, got;
  try { [info, got] = await Promise.all([api("/api/pov/convert"), api("/api/context")]); }
  catch (e) { showStatus(e.message, "error"); return; }
  if (!info.available) { showStatus("Convert point of view is offered after an AI Dungeon or KoboldAI Lite import, until the first new turn.", "error"); return; }
  pvJob = { info, cards: got.world_info || [], text: "", result: null, target: null };
  const modes = Object.entries(state.pov.modes).filter(([k]) => k !== "fields");
  $("pv-mode").replaceChildren(...modes.map(([k, label]) => el("option", { value: k }, label)));
  $("pv-mode").value = info.default_mode || "third";  // Settings' import_pov_default (section 21)
  await loadRun("pv", "pov_convert", false);
  $("pv-cards").replaceChildren(...pvJob.cards.filter((e) => e.title.trim()).map((e) => el("option", { value: e.title.trim() })));
  $("pv-name").value = info.preselect ? info.preselect.name : "";
  $("pv-template").value = info.template;
  renderPovTemplateState();
  // The optional parts (2026-12-13): the opening turn, the Story summary (when not empty).
  $("pv-opening").checked = !!info.opening;
  $("pv-opening").disabled = !info.opening;
  $("pv-summary").checked = !!info.summary;
  $("pv-summary").disabled = !info.summary;
  $("pv-summary-empty").textContent = info.summary ? "" : "(empty)";
  renderPvLacks();
  renderPvCards(true);
  $("pv-turns").hidden = !info.has_turns;
  $("pv-error").hidden = true;
  povDialogMode("setup");
  if (!$("pov-dialog").open) $("pov-dialog").showModal();
}
// A saved template from before 2026-12-13 has no Opening / Story summary sections.
const pvLacks = (t) => !/^#+\s*opening\b/im.test(t) || !/^#+\s*story summary\b/im.test(t);
function renderPvLacks() {
  $("pv-lacks").hidden = !pvJob || !pvLacks($("pv-template").value) || !($("pv-opening").checked || $("pv-summary").checked);
}
// Second-person World Info entries (2026-12-15): the flagged cards for the target's point of
// view (Third / First person), without the protagonist's card (the conversion above rewrites it).
function pvCardsFor(target) {
  if (!pvJob || !["third", "first"].includes(target.mode)) return [];
  return (pvJob.info.second_person || []).filter((c) => c.id !== target.card_id);
}
function renderPvCards(reset = false) {
  if (!pvJob) return;
  const list = pvCardsFor(pvTarget());
  const off = reset ? new Set() : new Set([...$("pv-cards-list").querySelectorAll("input:not(:checked)")].map((b) => b.dataset.pc));
  $("pv-cards-box").hidden = !list.length;
  $("pv-cards-label").textContent = `Lore entries in the second person (${list.length})`;
  if (reset) $("pv-cards-on").checked = list.length > 0;
  $("pv-cards-list").replaceChildren(...list.map((c) => el("label", {},
    el("input", { type: "checkbox", "data-pc": c.id, checked: !off.has(c.id) }), ` ${c.title}`)));
}
function pvCardIds() {
  if ($("pv-cards-box").hidden || !$("pv-cards-on").checked) return [];
  return [...$("pv-cards-list").querySelectorAll("input:checked")].map((b) => b.dataset.pc);
}
function pvTarget() {
  const typed = $("pv-name").value.trim();
  const card = povCard(pvJob.cards, typed);
  return { mode: $("pv-mode").value, name: card ? card.title.trim() : typed, card_id: card ? card.id : null };
}
function pvError(text) {
  $("pv-error").textContent = text;
  $("pv-error").hidden = !text;
}
async function startPovConvert() {
  if (!pvJob || state.generating) return;
  const target = pvTarget();
  if (!target.name) { povDialogMode("setup"); pvError("Name the protagonist (or pick their card): the fields are rewritten about them."); return; }
  pvJob.target = target;
  pvJob.text = "";
  pvJob.thought = 0;
  $("pv-progress-text").textContent = `Asking the model to rewrite the fields about ${target.name}…`;
  followBox($("pv-stream")).textContent = "";
  $("pv-limit").textContent = "";
  $("pv-reasoning-box").hidden = true;
  $("pv-note").hidden = true;
  povDialogMode("progress");
  const template = $("pv-template").value;
  const cardIds = pvCardIds();
  pvJob.cardJob = null;
  await generate("pov_convert", { pov: { ...target, opening: $("pv-opening").checked, summary: $("pv-summary").checked },
    template: template === pvJob.info.template ? null : template, run: runOverride("pv") });
  // The card run starts after the main conversion; the review shows both (2026-12-15).
  if (!pvJob || !pvJob.result || !cardIds.length) return;
  const job = cardJob("pv", target, (pvJob.info.second_person || []).filter((c) => cardIds.includes(c.id)), () => {
    fillPovReview(pvJob.result);
    povDialogMode("form");
  });
  pvJob.cardJob = job;
  povDialogMode("progress");
  await runCards(job, cardIds);
  job.refill();
}

const PV_FIELDS = [["instructions", "AI Instructions"], ["plot_essentials", "Plot Essentials"], ["authors_note", "Author's Note"]];
const PV_EXTRA = [["opening", "Opening turn"], ["summary", "Opening summary"]];  // when ticked (2026-12-13)
function fillPovReview(r) {
  pvJob.result = r;
  const rows = [];
  const requested = r.target.requested || [];
  for (const [key, label] of [...PV_FIELDS, ...PV_EXTRA.filter(([k]) => requested.includes(k))]) {
    const proposed = r.proposed[key];
    const current = r.current[key] || "";
    if ((r.proposed.missing || []).includes(key)) {
      rows.push(el("div", { class: "field" }, el("div", { class: "field-head" }, el("b", {}, label),
        el("span", { class: "muted" }, " not returned by the template: unchanged. The saved conversion request predates this part (Reset to built-in in the request)."))));
      continue;
    }
    if (proposed === null || proposed === undefined) {
      rows.push(el("div", { class: "field" }, el("div", { class: "field-head" }, el("b", {}, label), el("span", { class: "muted" }, " no change"))));
      continue;
    }
    const diff = el("div", { class: "diff" });
    const ta = el("textarea", { rows: 8, "data-field": key });
    ta.value = proposed;
    ta.addEventListener("input", () => renderDiff(diff, current, ta.value));
    renderDiff(diff, current, proposed);
    const check = el("input", { type: "checkbox", "data-check": key, checked: true });
    rows.push(el("div", { class: "field su-field" },
      el("div", { class: "field-head" }, el("label", {}, check, " ", el("b", {}, label)),
        proposed === current ? el("span", { class: "muted" }, " (the same as now)") : null),
      el("div", { class: "su-cols" }, diff, ta)));
  }
  const card = r.proposed.card, old = r.current.card;
  if (card) {
    const diff = el("div", { class: "diff" });
    const title = el("input", { class: "pv-card-title", spellcheck: "false" });
    title.value = card.title;
    const keys = el("input", { class: "pv-card-keys", spellcheck: "false", title: "Comma-separated keys" });
    keys.value = card.keys.join(", ");
    const ta = el("textarea", { rows: 8, class: "pv-card-content" });
    ta.value = card.content;
    ta.addEventListener("input", () => renderDiff(diff, old ? old.content : "", ta.value));
    renderDiff(diff, old ? old.content : "", card.content);
    rows.push(el("div", { class: "field su-field" },
      el("div", { class: "field-head" }, el("label", {}, el("input", { type: "checkbox", "data-check": "card", checked: true }), " ",
        el("b", {}, `Protagonist card (${old ? `changes “${old.title}”` : "new"}, pinned)`))),
      el("div", { class: "row" }, el("label", {}, "Title ", title), el("label", {}, "Keys ", keys)),
      el("div", { class: "su-cols" }, diff, ta)));
  } else {
    rows.push(el("div", { class: "field" }, el("div", { class: "field-head" }, el("b", {}, "Protagonist card"),
      el("span", { class: "muted" }, old ? " no change (the card is pinned on Accept)" : " none in the reply"))));
  }
  if (pvJob.cardJob) rows.push(...cardReviewRows(pvJob.cardJob));
  $("pv-fields").replaceChildren(...rows);
}

async function acceptPovConvert() {
  if (!pvJob || !pvJob.result) return;
  const f = $("pv-fields");
  const checked = (key) => { const c = f.querySelector(`input[data-check="${key}"]`); return !!(c && c.checked); };
  const fields = {};
  for (const [key] of [...PV_FIELDS, ...PV_EXTRA]) {
    const ta = f.querySelector(`textarea[data-field="${key}"]`);
    if (ta && checked(key)) fields[key] = ta.value;
  }
  const entries = pvJob.cardJob ? cardEntries(f) : [];
  const card = checked("card") && f.querySelector(".pv-card-content") ? {
    title: f.querySelector(".pv-card-title").value,
    keys: parseKeys(f.querySelector(".pv-card-keys").value),
    content: f.querySelector(".pv-card-content").value,
  } : null;
  const t = pvJob.result.target;
  try {
    const r = await api("/api/pov/convert/accept", { accepted: { ...t, fields, card }, guard: state.tale.guard });
    state = r.state;
  } catch (e) { showStatus(e.message, "error"); return; }
  let cardsNote = "";
  if (entries.length) {  // after the main Accept, as the Lore tab saves them
    try {
      const r = await api("/api/pov/cards/accept", { entries, guard: state.tale.guard });
      state = r.state;
      cardsNote = ` ${r.changed} Lore entr${r.changed === 1 ? "y" : "ies"} converted.`;
    } catch (e) { cardsNote = ` The Lore entries were not saved: ${e.message}`; }
  }
  ctxRev = null;  // reload the Context tab
  $("pov-dialog").close();
  render();
  const n = Object.keys(fields).filter((k) => k !== "opening").length + (card ? 1 : 0);
  showStatus(`Point of view: ${state.pov.modes[t.mode]}, following ${state.pov.name || t.name}. ${n} field${n === 1 ? "" : "s"} converted; the protagonist's card is pinned.${cardsNote} ${"opening" in fields ? "The opening turn was rewritten (an Edit); the other turns are as they were." : "The story turns are as they were."}`,
    cardsNote.includes("not saved") ? "error" : "");
}

async function setPovOnly() {
  if (!pvJob) return;
  const t = pvTarget();
  if (state.pov.needs_name.includes(t.mode) && !t.name) { pvError(`${state.pov.modes[t.mode]} needs the protagonist's name.`); return; }
  try {
    const r = await api("/api/pov/set", { pov: { mode: t.mode, protagonist: { name: t.name, card_id: t.card_id } }, guard: state.tale.guard });
    state = r.state;
  } catch (e) { pvError(e.message); return; }
  ctxRev = null;
  $("pov-dialog").close();
  render();
  showStatus(`Point of view: ${state.pov.modes[t.mode]}${t.name ? `, following ${t.name}` : ""}. The fields were not changed: see the Context tab for what still contradicts it.`);
}

function handlePovEvent(ev) {
  if (ev.type === "start") {
    if (ev.action !== "pov_convert") return false;
    $("pv-limit").textContent = outputLimitLine(ev.output_limit);
    return true;
  }
  if (ev.type === "reasoning" || ev.type === "content") {
    waitingForFirstToken = false;
    showStatus("");
    if (ev.type === "content") { pvJob.text += ev.text; setFollowed($("pv-stream"), pvJob.text); }
    else $("pv-progress-text").textContent = thinkingProgress(pvJob, ev.text);
    return true;
  }
  if (ev.type === "done") {
    waitingForFirstToken = false;
    showStatus("");
    state = ev.state;
    showTaskNotes(ev, "pv");
    $("pv-note").hidden = !(ev.pov_convert && ev.output_note);
    $("pv-note").textContent = ev.output_note || "";
    if (ev.pov_convert) {
      fillPovReview(ev.pov_convert);
      povDialogMode("form");
      if (!$("pov-dialog").open) $("pov-dialog").showModal();
    } else {
      $("pv-progress-text").textContent = ev.status === "aborted" ? "Aborted. Nothing was changed."
        : ev.status === "empty" ? ev.error || "Empty reply. Nothing was changed."
        : `Error: ${ev.error || "no result"}. Nothing was changed.`;
      povDialogMode("error");
    }
    return true;
  }
  return ev.type === "heartbeat" || ev.type === "reclassify" || ev.type === "runaway";
}
$("pv-convert-on").addEventListener("change", () => povDialogMode("setup"));
$("pv-template").addEventListener("input", () => { renderPovTemplateState(); renderPvLacks(); });
for (const id of ["pv-opening", "pv-summary"]) $(id).addEventListener("change", renderPvLacks);
$("pv-mode").addEventListener("change", () => renderPvCards());
$("pv-name").addEventListener("input", () => renderPvCards());
$("pv-lacks-reset").addEventListener("click", () => {
  $("pv-template").value = pvJob.info.default_template;
  renderPovTemplateState();
  renderPvLacks();
});
$("pv-template-save").addEventListener("click", async () => {
  try {
    pvJob.info = await api("/api/pov/convert/template", { template: $("pv-template").value, save_default: true });
    renderPovTemplateState();
    showStatus("Conversion request saved as default.");
  } catch (e) { showStatus(e.message, "error"); }
});
$("pv-template-reset").addEventListener("click", () => {
  $("pv-template").value = pvJob.info.default_template;
  renderPovTemplateState();
});
$("pv-go").addEventListener("click", () => startPovConvert());
$("pv-retry").addEventListener("click", () => startPovConvert());
$("pv-set").addEventListener("click", () => setPovOnly());
$("pv-accept").addEventListener("click", () => acceptPovConvert());
$("pv-cancel").addEventListener("click", () => {
  if (pvJob && pvJob.mode === "progress") {
    if (pcJob && pcJob.running) pcJob.stopped = true;  // the card run: the rest is not sent
    stopRequest();
  } else $("pov-dialog").close();
});
$("pov-dialog").addEventListener("close", () => { if (!state.generating) pvJob = null; });

// ---- Second-person World Info entries (2026-12-15, section 15) ----
// One request per card (`pov_convert_card`), one after another, with the POV
// conversion's request settings. Stop keeps the finished results and sends no
// more; a failed card is marked and the run goes on. Nothing is stored until
// Accept, which writes the ticked entries' text only. Used by the POV dialog
// (after its conversion) and, at any time, from the World Info tab.
let pcJob = null;  // the running (or last) card run
function cardJob(prefix, target, cards, refill) {
  return { prefix, target, cards, ids: cards.map((c) => c.id), results: {}, running: false, stopped: false, refill };
}
async function runCards(job, ids) {
  pcJob = job;
  job.running = true;
  job.stopped = false;
  ONE_OFF_PREFIX.pov_convert_card = job.prefix;  // where a busy provider's wait line goes
  try {
    for (let i = 0; i < ids.length && !job.stopped; i++) {
      const card = job.cards.find((c) => c.id === ids[i]);
      job.label = `Entry ${i + 1} of ${ids.length}: ${card.title}`;
      job.text = "";
      job.thought = 0;
      $(`${job.prefix}-progress-text`).textContent = job.label;
      followBox($(`${job.prefix}-stream`)).textContent = "";
      delete job.results[card.id];
      await generate("pov_convert_card", { pov: { mode: job.target.mode, name: job.target.name, card_id: card.id },
        run: runOverride(job.prefix) });
      const d = lastDone;
      if (d && d.pov_card) job.results[card.id] = { current: d.pov_card.current, proposed: d.pov_card.proposed };
      else if (job.stopped) break;  // stopped during this one: not kept, the rest not sent
      else job.results[card.id] = { error: d ? d.error || d.status : "the request could not be sent (see the status line)" };
    }
  } finally {
    job.running = false;
  }
}
function handleCardEvent(ev) {
  if (!pcJob || !pcJob.running) return false;
  const p = pcJob.prefix;
  if (ev.type === "start") return true;
  if (ev.type === "reasoning" || ev.type === "content") {
    waitingForFirstToken = false;
    showStatus("");
    if (ev.type === "content") { pcJob.text += ev.text; setFollowed($(`${p}-stream`), pcJob.text); }
    else $(`${p}-progress-text`).textContent = `${pcJob.label} · ${thinkingProgress(pcJob, ev.text)}`;
    return true;
  }
  if (ev.type === "done") {
    waitingForFirstToken = false;
    showStatus("");
    state = ev.state;
    return true;
  }
  return ev.type === "heartbeat" || ev.type === "reclassify" || ev.type === "runaway";
}
// Run some cards again from the review (failed or not sent): the dialog shows the
// progress, then the review with every result.
async function rerunCards(job, ids) {
  if (state.generating) return;
  if (job.prefix === "pv") povDialogMode("progress"); else pcDialogMode("progress");
  await runCards(job, ids);
  job.refill();
}
function cardReviewRows(job) {
  const rows = [el("h4", {}, `Lore entries in the second person (${job.ids.length})`)];
  const again = [];
  for (const id of job.ids) {
    const card = job.cards.find((c) => c.id === id), r = job.results[id];
    if (r && r.proposed != null) {
      const diff = el("div", { class: "diff" });
      const ta = el("textarea", { rows: 6, "data-card": id });
      ta.value = r.proposed;
      ta.addEventListener("input", () => renderDiff(diff, r.current, ta.value));
      renderDiff(diff, r.current, r.proposed);
      rows.push(el("div", { class: "field su-field" },
        el("div", { class: "field-head" }, el("label", {}, el("input", { type: "checkbox", "data-card-check": id, checked: true }), " ",
          el("b", {}, card.title))),
        el("div", { class: "su-cols" }, diff, ta)));
      continue;
    }
    again.push(id);
    rows.push(el("div", { class: "field" }, el("div", { class: "field-head" }, el("b", {}, card.title), " ",
      el("span", { class: r ? "pc-failed" : "muted" }, r ? `failed: ${r.error}` : "not converted (stopped before it)"), " ",
      el("button", { onclick: () => rerunCards(job, [id]) }, "Run again"))));
  }
  if (again.length > 1) rows.push(el("button", { onclick: () => rerunCards(job, again) }, `Run the ${again.length} unconverted entries again`));
  return rows;
}
function cardEntries(box) {
  return [...box.querySelectorAll("textarea[data-card]")]
    .filter((ta) => { const c = box.querySelector(`input[data-card-check="${ta.dataset.card}"]`); return c && c.checked; })
    .map((ta) => ({ id: ta.dataset.card, content: ta.value }));
}

// The World Info tab: "N entries are written in the second person · Convert…" (any time).
function renderWiSecondPerson() {
  const box = $("wi-second-person"), view = state && povView();
  const list = (view && view.second_person) || [];
  box.hidden = !list.length;
  if (!list.length) { box.replaceChildren(); return; }
  box.replaceChildren(`${list.length} entr${list.length === 1 ? "y is" : "ies are"} written in the second person`,
    el("button", { title: `Rewrite them in the third person about ${view.name || "the protagonist"} with the model, one request per entry`,
      disabled: state.generating || !!readOnlyNote(), onclick: () => openPovCardsDialog() }, "Convert…"));
}

function pcDialogMode(mode) {  // "setup" | "progress" | "form"
  $("pc-setup").hidden = mode !== "setup";
  $("pc-progress").hidden = mode !== "progress";
  $("pc-form").hidden = mode !== "form";
  $("pc-go").hidden = mode !== "setup";
  $("pc-accept").hidden = mode !== "form";
  $("pc-cancel").textContent = mode === "progress" ? "Stop" : "Cancel";
  if (pcJob) pcJob.mode = mode;
  renderRun("pc", mode === "progress");
}
async function openPovCardsDialog() {
  if (state.generating) return;
  await flushContext();
  const view = povView();
  const list = (view && view.second_person) || [];
  if (!list.length) return;
  pcJob = cardJob("pc", { mode: view.mode, name: view.name }, list, () => {
    $("pc-fields").replaceChildren(...cardReviewRows(pcJob));
    pcDialogMode("form");
  });
  $("pc-intro").textContent = `Each checked entry is rewritten in the third person about ${view.name || "the protagonist"} `
    + `(point of view: ${view.modes[view.mode]}), one request per entry, one after another. Title, keys and settings stay.`;
  $("pc-list").replaceChildren(...list.map((c) => el("label", {}, el("input", { type: "checkbox", "data-pc": c.id, checked: true }), ` ${c.title}`)));
  await loadRun("pc", "pov_convert", false);
  pcDialogMode("setup");
  if (!$("pov-cards-dialog").open) $("pov-cards-dialog").showModal();
}
$("pc-go").addEventListener("click", async () => {
  if (!pcJob || state.generating) return;
  const ids = [...$("pc-list").querySelectorAll("input:checked")].map((b) => b.dataset.pc);
  if (!ids.length) return;
  pcJob.ids = ids;
  pcDialogMode("progress");
  await runCards(pcJob, ids);
  pcJob.refill();
});
$("pc-accept").addEventListener("click", async () => {
  if (!pcJob) return;
  const entries = cardEntries($("pc-fields"));
  if (entries.length) {
    try {
      const r = await api("/api/pov/cards/accept", { entries, guard: inChronicle() ? state.chronicle.guard : state.tale.guard });
      state = r.state;
      showStatus(`${r.changed} Lore entr${r.changed === 1 ? "y" : "ies"} converted.`);
    } catch (e) { showStatus(e.message, "error"); return; }
    ctxRev = null;  // reload the Lore tab
  }
  $("pov-cards-dialog").close();
  render();
});
$("pc-cancel").addEventListener("click", () => {
  if (pcJob && pcJob.running) { pcJob.stopped = true; stopRequest(); }
  else $("pov-cards-dialog").close();
});
$("pov-cards-dialog").addEventListener("close", () => { if (pcJob && !pcJob.running && pcJob.prefix === "pc") pcJob = null; });


// ---- chronicle files: Export / Import / Duplicate; Convert a tale (2026-11-23) ----

// The planning prompt is one app setting: a file may carry another one.
async function offerPlanningPrompt(offer) {
  if (!offer) return;
  const names = offer.chronicles.length ? ` (${offer.chronicles.map((n) => `“${n}”`).join(", ")})` : "";
  const text = offer.prompt.length > 400 ? offer.prompt.slice(0, 400) + "…" : offer.prompt;
  const use = await ask(`The imported file${names} was planned with another planning prompt (AI Instructions for planning, the same for all your chronicles):\n\n${text}\n\nUse it from now on?`,
    { ok: "Use the file's planning prompt", cancel: "Keep mine" });
  if (!use) return;
  try { state = await api("/api/planning_prompt", { prompt: offer.prompt }); render(); showStatus("The file's planning prompt is used for all chronicles now (Chronicle tab)."); }
  catch (e) { showStatus(e.message, "error"); }
}

async function exportChronicleFile() {
  await flushContext(); await flushChronicle();
  let r;
  try { r = await api("/api/chronicle/export"); } catch (e) { showStatus(e.message, "error"); return; }
  // Scripts whose package another PC cannot install (section 18).
  const pkgWarn = r.warnings && r.warnings.length ? ` ⚠ ${r.warnings.join("; ")}.` : "";
  const where = await saveJsonFile(r.data, `${r.name}.json`, "Tale Buffet chronicle");
  if (where) showStatus(`Exported as ${where}. Import… in the Chronicles panel opens it again.${pkgWarn}`, pkgWarn ? "warn" : undefined);
}
wireMenu("chronicle-doc-more", "chronicle-doc-menu", { file: exportChronicleFile, cards: () => openPlatformExport("chronicle-cards") });

$("chronicle-import").addEventListener("click", async () => {
  if (!(await confirmSwitchWhileBusy())) return;
  $("chronicle-import-file").value = "";
  $("chronicle-import-file").click();
});
$("chronicle-import-file").addEventListener("change", async (e) => {
  const file = e.target.files[0];
  if (!file) return;
  let data;
  try { data = JSON.parse(await file.text()); }
  catch (err) { showStatus(`${file.name} is not valid JSON: ${err.message}`, "error"); return; }
  await flushContext(); await flushChronicle();
  try {
    const r = await api("/api/chronicle/import", { filename: file.name, data });
    state = r.state;
    chronicleListKey = null;
    ctxRev = null;
    render();
    showStatus(r.import.identical ? `This chronicle is already here as ${r.import.identical}.json: nothing was added.`
      : r.import.saved_as ? `Imported “${state.chronicle.title}” as ${r.import.saved_as}.json.`
      : `“${state.chronicle.title}” is open read-only and was not saved: ${state.chronicle.read_only} Duplicate… makes a copy you can change.`,
      r.import.saved_as || r.import.identical ? "" : "warn");
    await offerPlanningPrompt(r.import.planning_prompt);
  } catch (err) { showStatus(`Import failed: ${err.message}`, "error"); }
});

$("chronicle-duplicate").addEventListener("click", async () => {
  if (!(await warnReadOnlyCopy(state.chronicle.read_only))) return;
  await flushContext(); await flushChronicle();
  const before = state.chronicle.title;
  const title = await ask("Title of the copy (it opens after it is made; the original stays as it is):", { input: `${before} (copy)`, ok: "Duplicate" });
  if (!title || !title.trim()) return;
  await act("/api/chronicle/duplicate", { title: title.trim() });
  chronicleListKey = null;
  if (state.chronicle.title !== before) showStatus(`Made a copy: “${state.chronicle.title}” is open now; “${before}” is unchanged.`);
});

$("tale-convert").addEventListener("click", async () => {
  await flushContext();
  const title = await ask("Title of the new chronicle (a copy of this tale becomes its Scene 1, in Player mode; the tale stays as it is):",
    { input: state.title || "Untitled", ok: "Convert" });
  if (!title || !title.trim()) return;
  try {
    const r = await api("/api/tale/convert", { title: title.trim() });
    state = r.state;
    chronicleListKey = null;
    ctxRev = null;
    render();
    const w = r.convert.warnings;
    showStatus([`Converted: “${state.chronicle.title}” (${r.convert.saved_as}.json) is open on Scene 1's Play tab. End scene at a turn starts the scene cycle.`,
      ...w.map((x) => `⚠ ${x}`)].join("\n"), w.length ? "warn" : "");
  } catch (e) { showStatus(e.message, "error"); }
});

// ---------------------------------------------------------------------------
// The Creator (section 22): a kind of chat with the field guide in its
// prompt. Started from + New ▾ › With the Creator… (Tales, Chronicles) or
// Creator… (Context, Scene tabs). Review setup fills the input; Propose
// changes asks for every field and card, reviewed row by row before Accept.
// ---------------------------------------------------------------------------

function wireMenu(btnId, menuId, actions) {
  const menu = $(menuId);
  $(btnId).addEventListener("click", (e) => { e.stopPropagation(); menu.hidden = !menu.hidden; });
  for (const b of menu.querySelectorAll("button")) {  // a button without data-act has its own handler
    b.addEventListener("click", (e) => { e.stopPropagation(); menu.hidden = true; if (b.dataset.act) actions[b.dataset.act](); });
  }
}
document.addEventListener("click", (e) => {
  for (const m of document.querySelectorAll(".menu")) if (!m.hidden && !m.contains(e.target)) m.hidden = true;
});
document.addEventListener("keydown", (e) => {
  if (e.key === "Escape") for (const m of document.querySelectorAll(".menu")) m.hidden = true;
});

async function newWithCreator(kind) {
  if (state.generating) return;
  await flushContext(); await flushChronicle(); await flushChat();
  if (kind === "tale" && !(await confirmDiscard("Start a new tale"))) return;
  const what = kind === "tale" ? "tale" : "chronicle";
  const title = await ask(`Title of the new ${what} (it is saved now, and a Creator chat about it opens):`,
    { input: kind === "tale" ? "Untitled" : "Untitled chronicle", ok: "Start" });
  if (title === null) return;
  await act("/api/creator/new", { kind, title: title.trim() });
  chatListKey = null; chronicleListKey = null;
  record = null;
  renderInspector();
  $("input").focus();
}
async function openCreator(kind) {
  if (state.generating) return;
  await flushContext(); await flushChronicle(); await flushChat();
  await act("/api/creator/open", kind === "tale" ? { kind } : { kind, scene: state.chronicle.scene.id });
  chatListKey = null;
  $("input").focus();
}
async function openSample(kind) {
  if (state.generating) return;
  await flushContext(); await flushChronicle(); await flushChat();
  if (kind === "tale" && !(await confirmDiscard("Open the sample tale"))) return;
  try {
    const r = await api("/api/sample/open", { kind });
    state = r.state;
    ctxRev = null; chronicleListKey = null; chatListKey = null;
    record = null;
    render();
    renderInspector();
    showStatus(`Opened a copy of the sample: “${r.saved_as}” (the field guide's example story; ? in the top bar explains each field).`);
  } catch (e) { showStatus(e.message, "error"); }
}
const afterSwitchCheck = (fn) => async () => { if (await confirmSwitchWhileBusy()) fn(); };
wireMenu("tale-new-more", "tale-new-menu", { creator: afterSwitchCheck(() => newWithCreator("tale")), sample: afterSwitchCheck(() => openSample("tale")) });
wireMenu("chronicle-new-more", "chronicle-new-menu", { creator: afterSwitchCheck(() => newWithCreator("chronicle")), sample: afterSwitchCheck(() => openSample("chronicle")) });
$("ctx-creator").addEventListener("click", () => openCreator("tale"));
$("sc-creator").addEventListener("click", () => openCreator("chronicle"));

function renderCreatorBar() {
  const c = state.view === "chat" && state.chat && state.chat.role === "creator" ? state.chat : null;
  $("creator-bar").hidden = !c;
  $("ctx-creator").disabled = $("sc-creator").disabled = state.generating;
  if (!c) return;
  const what = c.attached ? `${c.attached.kind === "chronicle" ? "chronicle" : "tale"} “${c.attached_title || c.attached.name}”`
    + (c.scene ? `, ${c.scene.title}` : "") : "not attached";
  $("creator-about").textContent = `sets up the ${what}`;
  $("creator-review").disabled = state.generating;
  $("creator-propose").disabled = state.generating || !c.attached || c.attached_missing;
  const warn = c.creator && c.creator.warning;
  $("creator-warn").hidden = !warn;
  $("creator-warn").textContent = warn ? `⚠ ${warn}` : "";
}
$("creator-review").addEventListener("click", () => {
  const text = (state.chat.creator && state.chat.creator.review_template) || "";
  const box = $("input");
  const typed = box.value.trim();
  box.value = typed && typed !== text.trim() ? `${box.value.trimEnd()}\n\n${text}` : text;
  box.focus();
  box.setSelectionRange(box.value.length, box.value.length);
});

// ---- Propose changes ----
let crJob = null;  // {text, result, mode, rows}
function creatorMode(mode) {  // "ready" | "progress" | "form" | "error"
  if (crJob) crJob.mode = mode;
  $("cr-progress").hidden = mode === "form" || mode === "ready";
  $("cr-form").hidden = mode !== "form";
  $("cr-start").hidden = mode !== "ready";
  $("cr-accept").hidden = mode !== "form";
  $("cr-retry").hidden = mode === "progress" || mode === "ready";
  $("cr-cancel").textContent = mode === "progress" ? "Stop" : "Cancel";
  renderRun("cr", mode === "progress");
}
async function startCreatorPropose() {
  if (state.generating || !state.chat || state.chat.role !== "creator") return;
  await flushChat();
  crJob = { text: "", result: null };
  const c = state.chat;
  $("cr-where").textContent = c.attached ? `for “${c.attached_title || c.attached.name}”${c.scene ? `, ${c.scene.title}` : ""}` : "";
  $("cr-note").hidden = true;
  await loadRun("cr", "creator_propose", false);
  creatorMode("ready");
  if (!$("creator-dialog").open) $("creator-dialog").showModal();
}
async function runCreatorPropose() {
  const job = crJob;
  if (!job || state.generating) return;
  job.text = ""; job.result = null; job.thought = 0;
  $("cr-progress-text").textContent = "Asking the model for the fields and cards…";
  followBox($("cr-stream")).textContent = "";
  $("cr-limit").textContent = "";
  $("cr-reasoning-box").hidden = true;
  $("cr-note").hidden = true;
  creatorMode("progress");
  await generate("creator_propose", { run: runOverride("cr") });
  if (crJob === job && job.mode === "progress" && !state.generating) {
    $("cr-progress-text").textContent = `${$("status").textContent || "The request failed."} Nothing was changed.`;
    creatorMode("error");
  }
}

const POV_NAMES = { fields: "From the fields", adventure: "Adventure", second: "Second person", third: "Third person", first: "First person" };
const povText = (p) => [p.mode ? POV_NAMES[p.mode] || p.mode : "(mode unchanged)", p.name ? `Protagonist: ${p.name}` : ""].filter(Boolean).join(" · ");
const beatsText = (beats) => (beats || []).map((b) => `- ${b.text}`).join("\n");

function crRow(label, { current, proposed, note, rows = 6, disabled = null }) {
  const on = el("input", { type: "checkbox" });
  on.checked = !disabled;
  on.disabled = !!disabled;
  const diff = el("div", { class: "diff" });
  const ta = el("textarea", { rows });
  ta.value = proposed;
  ta.disabled = !!disabled;
  ta.addEventListener("input", () => renderDiff(diff, current, ta.value));
  renderDiff(diff, current, proposed);
  const box = el("div", { class: "field su-field" },
    el("div", { class: "field-head" }, el("label", {}, on, " ", el("b", {}, label)), note ? el("span", { class: "muted" }, ` ${note}`) : null,
      proposed === current ? el("span", { class: "muted" }, " (the same as now)") : null),
    disabled ? el("div", { class: "warn-text" }, disabled) : null,
    el("div", { class: "su-cols" }, diff, ta));
  return { box, on, ta };
}

function fillCreator(r) {
  crJob.result = r;
  const rows = crJob.rows = { fields: {}, pov: null, outline: null, edits: [] };
  const parts = [];
  for (const f of r.fields) {
    const row = crRow(f.name, { current: f.current || "", proposed: f.proposed, note: f.note, rows: f.key === "authors_note" ? 3 : 8 });
    rows.fields[f.key] = row;
    parts.push(row.box);
  }
  if (r.pov) {
    const p = r.pov.proposed;
    const link = !p.name ? "" : r.pov.link === "card" ? `linked to the card “${p.name}”`
      : r.pov.link === "new card" ? `linked to the card “${p.name}” this Accept adds (when its row is checked)`
      : "a typed name (no card has this title)";
    const on = el("input", { type: "checkbox" });
    on.checked = true;
    rows.pov = { on, value: p };
    parts.push(el("div", { class: "field" },
      el("div", { class: "field-head" }, el("label", {}, on, " ", el("b", {}, "Point of view")), el("span", { class: "muted" }, ` ${link}`)),
      el("div", {}, el("span", { class: "muted" }, "Now: "), povText(r.pov.current) || "From the fields"),
      el("div", {}, el("span", { class: "muted" }, "Proposed: "), el("b", {}, povText(p)))));
  }
  if (r.outline) {
    const row = crRow("Outline", { current: beatsText(r.outline.current), proposed: beatsText(r.outline.proposed),
      note: "the scene's beats from the cursor on (one per line, starting with “- ”)", disabled: r.outline.fixed });
    rows.outline = row;
    parts.push(row.box);
  }
  if (!parts.length) parts.push(el("p", { class: "muted" }, "No field changes proposed."));
  $("cr-fields").replaceChildren(...parts);
  const edits = r.wi_edits.map((e) => ({ ...e, on: true }));
  rows.edits = edits;
  $("cr-edits-box").hidden = !edits.length;
  $("cr-edits").replaceChildren(...edits.map((e) => {
    const row = wiEditRow(e);
    if (e.kind === "remove") {
      const m = row.querySelector(".row .muted");
      if (m) m.textContent = "disable this card (it stays in the list, switched off)";
      return row;
    }
    const pin = el("input", { type: "checkbox" });
    pin.checked = e.always_on ?? !!(e.current && e.current.always_on);
    e.always_on = pin.checked;
    pin.addEventListener("change", () => { e.always_on = pin.checked; });
    row.querySelector(".row").append(el("label", { class: "inline", title: "Pinned (always on): sent on every turn" }, pin, " pinned"));
    return row;
  }));
  $("cr-notes-box").hidden = !r.notes.length;
  $("cr-notes").replaceChildren(...r.notes.map((n) => el("div", { class: "note-text cr-note" }, n.text)));
}

async function acceptCreator() {
  if (!crJob || !crJob.result) return;
  const rows = crJob.rows;
  const fields = {};
  for (const [key, row] of Object.entries(rows.fields)) if (row.on.checked) fields[key] = row.ta.value;
  const accepted = {
    fields,
    pov: rows.pov && rows.pov.on.checked ? rows.pov.value : null,
    outline: rows.outline && rows.outline.on.checked && !rows.outline.on.disabled
      ? rows.outline.ta.value.split("\n").map((l) => l.replace(/^\s*(?:[-*]|\d+[.)])\s+/, "").trim()).filter(Boolean)
        .map((text) => ({ text, status: ((crJob.result.outline.current || []).find((b) => b.text.trim() === text) || {}).status || "pending" }))
      : null,
    wi_edits: rows.edits.filter((e) => e.on !== false).map((e) => ({ kind: e.kind, title: e.title, keys: e.keys || [],
      content: e.content || "", card_id: e.card_id || null, ...(e.kind !== "remove" ? { always_on: !!e.always_on } : {}) })),
  };
  const n = Object.keys(fields).length + (accepted.pov ? 1 : 0) + (accepted.outline ? 1 : 0) + accepted.wi_edits.length;
  if (!n) { showStatus("Nothing is checked: nothing to accept.", "warn"); return; }
  try {
    const r = await api("/api/creator/accept", { accepted, guard: state.chat.guard });
    state = r.state;
  } catch (e) { $("cr-note").hidden = false; $("cr-note").textContent = e.message; return; }
  ctxRev = null;
  render();
  $("creator-dialog").close();
  const where = state.chat.attached_title || (state.chat.attached && state.chat.attached.name) || "";
  showStatus(`Accepted ${n} change${n === 1 ? "" : "s"} into “${where}”${state.chat.scene ? `, ${state.chat.scene.title}` : ""}.`);
}

function handleCreatorEvent(ev) {
  if (ev.type === "start") {
    if (ev.action !== "creator_propose") return false;
    $("cr-limit").textContent = outputLimitLine(ev.output_limit);
    return true;
  }
  if (ev.type === "reasoning" || ev.type === "content") {
    waitingForFirstToken = false;
    showStatus("");
    if (ev.type === "content") { crJob.text += ev.text; setFollowed($("cr-stream"), crJob.text); }
    else $("cr-progress-text").textContent = thinkingProgress(crJob, ev.text);
    return true;
  }
  if (ev.type === "done") {
    waitingForFirstToken = false;
    showStatus("");
    state = ev.state;
    showTaskNotes(ev, "cr");
    $("cr-note").hidden = !(ev.creator_propose && ev.output_note);
    $("cr-note").textContent = ev.output_note || "";
    if (ev.creator_propose) {
      fillCreator(ev.creator_propose);
      creatorMode("form");
      if (!$("creator-dialog").open) $("creator-dialog").showModal();
    } else {
      $("cr-progress-text").textContent = ev.status === "aborted" ? "Aborted. Nothing was changed."
        : ev.status === "empty" ? ev.error || "Empty reply. Nothing was changed."
        : `Error: ${ev.error || "no result"}. Nothing was changed.`;
      creatorMode("error");
    }
    return true;
  }
  return ev.type === "heartbeat" || ev.type === "reclassify" || ev.type === "runaway";
}
$("creator-propose").addEventListener("click", () => startCreatorPropose());
$("cr-start").addEventListener("click", () => runCreatorPropose());
$("cr-retry").addEventListener("click", () => runCreatorPropose());
$("cr-accept").addEventListener("click", () => acceptCreator());
$("cr-cancel").addEventListener("click", () => {
  if (crJob && crJob.mode === "progress") stopRequest();
  else $("creator-dialog").close();
});
$("creator-dialog").addEventListener("close", () => { if (!state.generating) { crJob = null; delete runJobs.cr; } });

// ---------------------------------------------------------------------------
// Field guide (section 22): ⓘ help by the fields (each field's One line;
// click opens the guide there), and the ? panel with the whole guide.
// ---------------------------------------------------------------------------

let guideData = null;
let guideRendered = false;
async function loadGuide() {
  if (guideData) return guideData;
  try { guideData = await api("/api/guide"); }
  catch (e) { return { text: "", sections: [], help: {}, anchors: {}, note: `The field guide could not be loaded: ${e.message}` }; }
  return guideData;
}

// A popover: it is shown in the top layer, above an open modal dialog (Settings,
// the Inspector…), which no z-index reaches. Browsers without popovers: it is
// moved into the open dialog instead.
const helpTip = el("div", { id: "help-tip", class: "help-tip", role: "tooltip", popover: "manual", hidden: true });
document.body.append(helpTip);
const HAS_POPOVER = typeof helpTip.showPopover === "function";
function showHelpTip(node) {
  // `data-tip`: a fixed note of the page's own, not from the guide (2026-12-18, the Settings title).
  const text = guideData && guideData.help[node.dataset.help];
  helpTip.textContent = node.dataset.tip ? node.dataset.tip
    : text ? `${text} (click for the guide)` : "No help: the field guide is missing.";
  helpTip.hidden = false;
  if (HAS_POPOVER) {
    if (helpTip.matches(":popover-open")) helpTip.hidePopover();  // shown again: above a dialog opened since
    helpTip.showPopover();
  } else {
    const host = node.closest("dialog[open]") || document.body;
    if (helpTip.parentElement !== host) host.append(helpTip);
  }
  const r = node.getBoundingClientRect();
  const w = Math.min(360, window.innerWidth - 16);
  helpTip.style.maxWidth = `${w}px`;
  helpTip.style.left = `${Math.max(8, Math.min(r.left, window.innerWidth - w - 8))}px`;
  const below = r.bottom + 6;
  helpTip.style.top = `${below}px`;
  const h = helpTip.offsetHeight;
  if (below + h > window.innerHeight - 8) helpTip.style.top = `${Math.max(8, r.top - h - 6)}px`;
}
function hideHelpTip() {
  if (HAS_POPOVER && helpTip.matches(":popover-open")) helpTip.hidePopover();
  helpTip.hidden = true;
}
function wireHelp(node) {
  if (node.dataset.wired) return;
  node.dataset.wired = "1";
  const open = (e) => {
    e.preventDefault(); e.stopPropagation();
    if (node.dataset.tip) { showHelpTip(node); return; }  // a fixed note: nothing to open
    hideHelpTip(); openGuide(guideData && guideData.anchors[node.dataset.help]);
  };
  node.addEventListener("mouseenter", () => showHelpTip(node));
  node.addEventListener("focus", () => showHelpTip(node));
  node.addEventListener("mouseleave", () => { if (document.activeElement !== node) hideHelpTip(); });
  node.addEventListener("blur", hideHelpTip);
  node.addEventListener("click", open);
  node.addEventListener("keydown", (e) => { if (e.key === "Enter" || e.key === " ") open(e); });
}
function helpIcon(key) {  // an ⓘ made by the page (wired at once)
  const node = el("span", { class: "help-i", "data-help": key, tabindex: "0", role: "button", "aria-label": "What goes here" }, "ⓘ");
  wireHelp(node);
  return node;
}

function renderGuide(g) {
  if (guideRendered) return;
  guideRendered = !!guideData;
  $("guide-note").hidden = !g.note;
  $("guide-note").textContent = g.note || "";
  const jump = (id) => { const t = document.getElementById(`guide-${id}`); if (t) t.scrollIntoView({ block: "start" }); };
  $("guide-toc").replaceChildren(...g.sections.map((s) =>
    el("button", { class: s.level === 3 ? "sub" : "", onclick: () => jump(s.id) }, s.title.replace(/[*_`]/g, ""))));
  $("guide-body").innerHTML = g.sections.map((s) =>
    `<h${s.level} id="guide-${s.id}">${inlineMd(escapeHtml(s.title))}</h${s.level}>${renderMarkdown(s.text)}`).join("");
}

async function openGuide(anchor) {
  const g = await loadGuide();
  renderGuide(g);
  const d = $("guide-dialog");
  if (!d.open) d.showModal();
  const target = anchor && document.getElementById(`guide-${anchor}`);
  if (target) target.scrollIntoView({ block: "start" });
  else $("guide-body").scrollTop = 0;
}
$("guide-open").addEventListener("click", () => openGuide(null));
for (const node of document.querySelectorAll(".help-i")) wireHelp(node);

// ---------------------------------------------------------------------------
// Boot
// ---------------------------------------------------------------------------

(async () => {
  try {
    state = await api("/api/state");
    render();  // also loads the model list
    loadInspector();
    loadGuide();  // the ⓘ help texts
    if (state.startup_notes && state.startup_notes.length) showStatus(state.startup_notes.join("\n"), "warn");
  } catch (e) {
    showStatus(`Cannot reach the app: ${e.message}`, "error");
  }
})();
