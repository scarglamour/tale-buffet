// ==UserScript==
// @name         AI Dungeon exporter for Tale Buffet
// @namespace    scarglamour.aid2kobold
// @version      3.0.0
// @description  Captures the adventure AI Dungeon loads and saves it as a full, lossless JSON export that Tale Buffet imports (AI Instructions, Plot Essentials, summary, Author's Note and story cards kept apart).
// @homepageURL  https://github.com/scarglamour/tale-buffet
// @downloadURL  https://raw.githubusercontent.com/scarglamour/tale-buffet/main/tools/aid-export/aid2kobold.user.js
// @updateURL    https://raw.githubusercontent.com/scarglamour/tale-buffet/main/tools/aid-export/aid2kobold.user.js
// @match        https://play.aidungeon.com/*
// @run-at       document-start
// @inject-into  page
// @grant        none
// ==/UserScript==

(function () {
  "use strict";

  const TARGET_OP = "GetGameplayAdventure";
  // The KoboldAI Lite format was dropped from the userscript in 3.0.0 (it merged
  // AI Instructions, Plot Essentials and the summary into one Memory field);
  // aid2kobold.py (its default format, `--format kobold`) still writes it.

  // shortId -> merged adventure object
  const adventures = new Map();
  let lastShortId = null;

  // ------------------------------------------------------------------
  // Capture: watch the page's own GraphQL traffic
  // ------------------------------------------------------------------

  const asList = (x) => (Array.isArray(x) ? x : [x]);

  function handleGraphQL(requestBody, responseText) {
    if (!requestBody || !requestBody.includes(TARGET_OP)) return;
    let ops, results;
    try {
      ops = asList(JSON.parse(requestBody));
      results = asList(JSON.parse(responseText));
    } catch (e) {
      return;
    }
    ops.forEach((op, i) => {
      if (op.operationName !== TARGET_OP) return;
      const adv = results[i] && results[i].data && results[i].data.adventure;
      if (adv) storeAdventure(adv);
    });
  }

  function storeAdventure(adv) {
    const key = adv.shortId || adv.id;
    const prev = adventures.get(key);
    if (prev) {
      // Merge action windows (later pages / reloads add to what we have)
      const byId = new Map();
      for (const a of prev.actionWindow || []) byId.set(a.id, a);
      for (const a of adv.actionWindow || []) byId.set(a.id, a);
      adv = Object.assign({}, prev, adv, { actionWindow: [...byId.values()] });
    }
    adventures.set(key, adv);
    lastShortId = key;
    updateButton();
  }

  const isGraphQL = (url) => String(url).includes("api.aidungeon.com/graphql");

  // fetch
  const origFetch = window.fetch;
  window.fetch = async function (input, init) {
    const res = await origFetch.apply(this, arguments);
    try {
      const url = typeof input === "string" ? input : input && input.url;
      if (isGraphQL(url)) {
        let body = init && init.body;
        if (body == null && input instanceof Request) body = await input.clone().text();
        if (typeof body === "string" && body.includes(TARGET_OP)) {
          res.clone().text().then((t) => handleGraphQL(body, t)).catch(() => {});
        }
      }
    } catch (e) { /* never break the page */ }
    return res;
  };

  // XMLHttpRequest (in case the client uses it)
  const origOpen = XMLHttpRequest.prototype.open;
  const origSend = XMLHttpRequest.prototype.send;
  XMLHttpRequest.prototype.open = function (method, url) {
    this.__aidUrl = url;
    return origOpen.apply(this, arguments);
  };
  XMLHttpRequest.prototype.send = function (body) {
    if (isGraphQL(this.__aidUrl) && typeof body === "string" && body.includes(TARGET_OP)) {
      this.addEventListener("load", () => {
        try { handleGraphQL(body, this.responseText); } catch (e) {}
      });
    }
    return origSend.apply(this, arguments);
  };

  // ------------------------------------------------------------------
  // Helpers shared with aid2kobold.py
  // ------------------------------------------------------------------

  function liveActions(adv) {
    return (adv.actionWindow || [])
      .filter((a) => a.undoneAt == null && a.deletedAt == null)
      .sort((a, b) => Number(a.id) - Number(b.id));
  }

  function aiInstructions(adv) {
    const instr = (adv.state && adv.state.instructions) || adv.instructions;
    if (!instr) return "";
    if (typeof instr === "string") return instr;
    if (instr.type && typeof instr[instr.type] === "string") return instr[instr.type];
    return Object.entries(instr)
      .filter(([k, v]) => k !== "type" && typeof v === "string")
      .map(([, v]) => v)
      .join("\n");
  }

  // ------------------------------------------------------------------
  // Full export: lossless JSON for a custom frontend
  //
  // Every field AID returns is kept. Known fields get stable names; anything
  // not explicitly mapped lands in an `extra` object next to where it came
  // from, so new AID fields are carried along without code changes. The only
  // thing removed is GraphQL's `__typename` bookkeeping.
  // ------------------------------------------------------------------

  const FULL_FORMAT = "aid-adventure-export";
  const FULL_VERSION = 1;

  const ADV_KEYS = ["id", "shortId", "publicId", "shortCode", "scenarioId", "title",
    "description", "contentType", "contentRating", "nsfw", "thirdPerson", "tags", "image",
    "createdAt", "editedAt", "actionCount", "memory", "authorsNote", "instructions", "state",
    "gameState", "storyCardSnapshot", "actionWindow", "allPlayers"];
  const STATE_KEYS = ["instructions", "storySummary", "imageStyle", "storyCardInstructions",
    "storyCardStoryInformation", "memories"];
  const CARD_KEYS = ["id", "title", "type", "keys", "value", "description", "isPinned",
    "isSpoiler", "showInStoryCards", "useForCharacterCreation", "updatedAt", "deletedAt"];
  const ACTION_KEYS = ["id", "type", "text", "createdAt", "updatedAt", "undoneAt",
    "deletedAt", "imageUrl", "imageText"];
  const PLAYER_KEYS = ["id", "userId", "characterName", "createdAt", "deletedAt"];
  const MEMORY_KEYS = ["text", "actionIds"];

  const val = (x) => (x === undefined ? null : x);

  function clean(o) {
    if (Array.isArray(o)) return o.map(clean);
    if (o && typeof o === "object") {
      const out = {};
      for (const [k, v] of Object.entries(o)) if (k !== "__typename") out[k] = clean(v);
      return out;
    }
    return o;
  }

  // Leftover fields of `obj` not in `used`; undefined (= omitted) when none.
  function rest(obj, used) {
    if (!obj || typeof obj !== "object") return undefined;
    const out = {};
    for (const [k, v] of Object.entries(obj)) {
      if (!used.includes(k) && k !== "__typename") out[k] = clean(v);
    }
    return Object.keys(out).length ? out : undefined;
  }

  function mapAction(a, discarded) {
    const o = {
      id: a.id, type: val(a.type), text: val(a.text),
      createdAt: val(a.createdAt), updatedAt: val(a.updatedAt),
      imageUrl: val(a.imageUrl), imageText: val(a.imageText),
    };
    if (discarded) { o.undoneAt = val(a.undoneAt); o.deletedAt = val(a.deletedAt); }
    o.extra = rest(a, ACTION_KEYS);
    return o;
  }

  function convertFull(adv) {
    const state = adv.state || {};
    const gameState = adv.gameState || {};
    const snap = adv.storyCardSnapshot || {};
    const instr = state.instructions || adv.instructions;
    const instrObj = instr && typeof instr === "object" ? instr : null;
    const instrType = instrObj ? val(instrObj.type) : null;

    const all = (adv.actionWindow || []).slice().sort((a, b) => Number(a.id) - Number(b.id));
    const live = all.filter((a) => a.undoneAt == null && a.deletedAt == null);
    const discarded = all.filter((a) => !(a.undoneAt == null && a.deletedAt == null));

    const extra = {
      adventure: rest(adv, ADV_KEYS),
      state: rest(state, STATE_KEYS),
      instructions: rest(instrObj, ["type", instrType]),
      gameState: rest(gameState, ["placeholders"]),
      storyCardSnapshot: rest(snap, ["storyCards"]),
    };
    for (const k of Object.keys(extra)) if (extra[k] === undefined) delete extra[k];

    return {
      format: FULL_FORMAT,
      version: FULL_VERSION,
      exportedAt: new Date().toISOString(),
      source: {
        platform: "AI Dungeon",
        adventureId: val(adv.id),
        shortId: val(adv.shortId),
        publicId: val(adv.publicId),
        shortCode: val(adv.shortCode),
        scenarioId: val(adv.scenarioId),
        url: adv.shortId ? `https://play.aidungeon.com/adventure/${adv.shortId}` : null,
      },
      metadata: {
        title: val(adv.title),
        description: val(adv.description),
        contentType: val(adv.contentType),
        contentRating: val(adv.contentRating),
        nsfw: val(adv.nsfw),
        thirdPerson: val(adv.thirdPerson),
        tags: clean(val(adv.tags)),
        image: val(adv.image),
        createdAt: val(adv.createdAt),
        editedAt: val(adv.editedAt),
        actionCount: val(adv.actionCount),
      },
      context: {
        aiInstructions: aiInstructions(adv),
        aiInstructionsType: instrType,
        plotEssentials: val(adv.memory),
        authorsNote: val(adv.authorsNote),
        storySummary: val(state.storySummary),
        imageStyle: val(state.imageStyle),
        storyCardInstructions: val(state.storyCardInstructions),
        storyCardStoryInformation: val(state.storyCardStoryInformation),
      },
      placeholders: clean(gameState.placeholders || []),
      players: (adv.allPlayers || []).map((p) => ({
        id: val(p.id), userId: val(p.userId), characterName: val(p.characterName),
        createdAt: val(p.createdAt), deletedAt: val(p.deletedAt),
        extra: rest(p, PLAYER_KEYS),
      })),
      memories: (state.memories || []).map((m) => ({
        text: val(m.text), actionIds: clean(val(m.actionIds)),
        extra: rest(m, MEMORY_KEYS),
      })),
      storyCards: (snap.storyCards || []).map((c) => ({
        id: val(c.id),
        title: val(c.title),
        type: val(c.type),
        keys: (c.keys || "").split(",").map((k) => k.trim()).filter(Boolean),
        entry: val(c.value),
        notes: val(c.description),
        pinned: val(c.isPinned),
        spoiler: val(c.isSpoiler),
        showInStoryCards: val(c.showInStoryCards),
        useForCharacterCreation: val(c.useForCharacterCreation),
        updatedAt: val(c.updatedAt),
        deletedAt: val(c.deletedAt),
        extra: rest(c, CARD_KEYS),
      })),
      // The canonical timeline, opening (`start`) included, oldest first.
      actions: live.map((a) => mapAction(a, false)),
      // Retries/undos. afterActionId = the live action each one followed.
      discardedActions: discarded.map((a) => {
        const prev = live.filter((l) => Number(l.id) < Number(a.id)).pop();
        return Object.assign(mapAction(a, true), { afterActionId: prev ? prev.id : null });
      }),
      extra,
    };
  }

  // ------------------------------------------------------------------
  // UI: one export button at the bottom left (clear of AI Dungeon's side
  // panel), folding to a small tab; the folded state is remembered.
  // ------------------------------------------------------------------

  const FOLDED_KEY = "aid2kobold.folded";
  let panel = null;
  let exportBtn = null;
  let foldBtn = null;

  function currentAdventure() {
    const m = location.pathname.match(/\/adventure\/([^/]+)/);
    if (m && adventures.has(m[1])) return adventures.get(m[1]);
    return lastShortId ? adventures.get(lastShortId) : null;
  }

  // Kept here; localStorage only remembers it between visits (it may be blocked).
  let folded = false;
  try { folded = localStorage.getItem(FOLDED_KEY) === "1"; } catch (e) { /* blocked */ }

  function isFolded() {
    return folded;
  }

  function setFolded(value) {
    folded = value;
    try { localStorage.setItem(FOLDED_KEY, value ? "1" : "0"); } catch (e) { /* blocked */ }
    updateButton();
  }

  function updateButton() {
    if (!exportBtn) return;
    const adv = currentAdventure();
    const folded = isFolded();
    exportBtn.style.display = folded ? "none" : "";
    exportBtn.disabled = !adv;
    exportBtn.textContent = adv ? "⬇ Export for Tale Buffet" : "Reload page to capture";
    exportBtn.style.opacity = adv ? "1" : "0.6";
    foldBtn.textContent = folded ? "⬇" : "‹";
    foldBtn.title = folded ? "Show the Tale Buffet export button" : "Fold the export button away";
  }

  function download(data, filename) {
    const blob = new Blob([JSON.stringify(data, null, 2)], { type: "application/json" });
    const a = document.createElement("a");
    a.href = URL.createObjectURL(blob);
    a.download = filename;
    document.body.appendChild(a);
    a.click();
    a.remove();
    setTimeout(() => URL.revokeObjectURL(a.href), 5000);
  }

  function onExport() {
    const adv = currentAdventure();
    if (!adv) return;
    try {
      const live = liveActions(adv).length;
      if (adv.actionCount != null && live !== adv.actionCount) {
        const ok = confirm(
          `Captured ${live} of ${adv.actionCount} actions. ` +
          `Reload the page and export again for the full story.\n\nExport anyway?`
        );
        if (!ok) return;
      }
      const safe = (adv.title || "aid_adventure").replace(/[\\/:*?"<>|]+/g, "_").trim();
      download(convertFull(adv), `${safe}.aid.json`);
      console.log("[aid2kobold] exported", adv.title, { live });
    } catch (e) {
      console.error("[aid2kobold]", e);
      alert("Export failed: " + e.message);
    }
  }

  function styled(el, extra) {
    Object.assign(el.style, {
      padding: "8px 12px", borderRadius: "8px", border: "1px solid #555",
      background: "#1e1e2a", color: "#fff", font: "13px sans-serif", cursor: "pointer",
    }, extra || {});
    return el;
  }

  function addButton() {
    if (panel || !document.body) return;
    panel = document.createElement("div");
    Object.assign(panel.style, {
      position: "fixed", bottom: "16px", left: "16px", zIndex: 2147483647,
      display: "flex", flexDirection: "row", gap: "4px", alignItems: "stretch",
    });
    exportBtn = styled(document.createElement("button"));
    exportBtn.addEventListener("click", onExport);
    foldBtn = styled(document.createElement("button"), { padding: "8px 10px" });
    foldBtn.addEventListener("click", () => setFolded(!isFolded()));
    panel.append(exportBtn, foldBtn);
    document.body.appendChild(panel);
    updateButton();
  }

  // Body doesn't exist yet at document-start; also track SPA navigation.
  const boot = setInterval(() => { if (document.body) { addButton(); clearInterval(boot); } }, 250);
  let lastPath = location.pathname;
  setInterval(() => {
    if (location.pathname !== lastPath) { lastPath = location.pathname; updateButton(); }
  }, 1000);
})();
