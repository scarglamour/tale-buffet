# Tale Buffet user guide

How to use Tale Buffet, task by task. For installing it and connecting a model, see the [README](../README.md). For what to *write* in each field, open the field guide in the app: **?** in the top bar, or any **ⓘ** next to a field.

Contents:

1. [The screen](#1-the-screen)
2. [Writing a tale](#2-writing-a-tale)
3. [Branches and versions](#3-branches-and-versions)
4. [Context and Lore](#4-context-and-lore)
5. [Model presets](#5-model-presets)
6. [Chronicles](#6-chronicles)
7. [Chats](#7-chats)
8. [Creator](#8-creator)
9. [Scripts](#9-scripts)
10. [Import and export](#10-import-and-export)
11. [Settings](#11-settings)
12. [Keyboard shortcuts](#12-keyboard-shortcuts)
13. [Troubleshooting](#13-troubleshooting)

## 1. The screen

![The tale view with the model popover open](images/layout.png)

- **Top bar**, from left to right: the button that shows or hides the left panel; **Tales | Chronicles | Chats**, the three views; the document's title (click to rename it) and its **⋯** menu (Duplicate, Convert to chronicle…, Export); the **model chip** (connection, model and context size; click it to change them); the **context meter** (how full the context is; click it for a breakdown); **?** (the field guide); **⚙ Settings**; and the button that shows or hides the side panel.
- **The model chip** opens a popover with **Connection**, **Template** (Server (Chat API) or App (Text API)), **Model** (type to search; **↻** reloads the list), **Preset**, **Thinking** with its **effort**, **Context** and **Max output**. Each view (Tales, Chronicles, Chats) keeps its own model settings, and each document remembers them.
- **Left panel**: the list of tales, chronicles or chats, with **+ New** and **Import…**. In Tales, the **Branches** of the open tale; in Chronicles, its **Scenes**.
- **The story**, in the middle: each turn with its role (**user** for yours, **assistant** for the model's). Hover over a turn for its tools (Edit, Delete, New branch here and more).
- **The composer**, below the story: the input box and the buttons **Send**, **Retry**, **Guided Retry**, **Direction**, **Undo**, **Redo**, **Summarize…** and **Inspector**.
- **Side panel**, on the right: in Tales the **Context**, **Lore** and **Scripts** tabs; in Chronicles **Chronicle**, **Scene**, **Lore** and **Scripts**; in Chats the **Chat** tab.
- **Inspector**: the last request exactly as it was sent, with each part colored by its source, plus the response. **Copy as curl** copies the request as a command (with the key left out).

## 2. Writing a tale

- **Send** adds your text as your turn and has the model reply. With an empty input box the button reads **Continue**: the model goes on from where the story stopped. On an empty story it reads **Begin**.
- **Retry** writes another version of the last reply. Every version is kept: switch between them with **‹ ›** on the turn.
- **Guided Retry** rewrites the last reply from your critique. Say what is wrong ("Clem would never apologize here"); add **Knowledge notes** for what each character does and does not know, if that's the problem. **Rewrite** (or Ctrl+Enter) makes a new version; the critique never becomes part of the story. You can edit the **Revision template** for one request, or **Save as default**.
- **Direction** opens a second box for a one-off instruction for the next reply ("Have the sheriff arrive"). It is sent with Send or Retry, stored with the reply it produced, and never sent again.
- **Undo** / **Redo** step back and forward through the story. Nothing is deleted: after Undo, the turns you stepped back over are still there, and **Redo** brings them back.
- **Edit** (on a turn) changes its text in place. The turn keeps its role: an edited reply is still the model's.
- **Delete** (on a turn) removes that version and every turn after it. Other versions of that turn stay. Deleted turns can't be brought back with Undo.
- **Resume** appears on a reply that was cut off (it hit **Max output**, or was aborted). It continues the same reply instead of starting a new one: **Resume text**, or **Resume thinking** when the model was cut off while reasoning.
- **Abort**: while the model writes, Send becomes Abort. An aborted reply is not added to the story unless you choose: **Keep partial** keeps what arrived, **Keep & continue** keeps it and resumes it, **Discard** throws it away.

Gotcha: Retry, Edit and Delete act on the turn you're on. To change an earlier part of the story, see [Branches and versions](#3-branches-and-versions).

## 3. Branches and versions

- **Versions.** A turn with several versions shows **‹ ›** and "2 of 3". On the last turn, switching changes the story. On an earlier turn it opens a **preview**: the story as it went with that version, read-only. From a preview, **New branch here** makes it a branch you can continue, and **Back** returns to where you were.
- **Undo, then Send.** Step back with Undo and send something else: the story continues from there. The old continuation is still in the tree as another version of the turn after it, so you can switch back to it.
- **Named branches.** **New branch here** (on any turn) or **+ New branch** (in the left panel, at the end of the story) starts a branch with a name you can edit. The first branch also creates "Main" for the story you had. Click a branch in **Branches** to switch to it; **✎** renames it, **✕** removes the name (the turns stay).

Gotcha: Context and Lore are shared by every branch of a tale, apart from what a summary changed on that branch (see [Context and Lore](#4-context-and-lore)). To try a different setup, **Duplicate** the tale from its **⋯** menu.

## 4. Context and Lore

The **Context** tab holds the fields that go into every prompt. The **ⓘ** next to each opens the field guide at that field.

- **AI Instructions**: standing rules for the narrator (style, tone, what it may do).
- **Plot Essentials**: the current state of the story that must never be lost.
- **Author's Note**: short-term steering, placed near the end of the prompt. **Depth** sets how far back: 1 is just before your latest turn. Untick **enabled** to stop sending it.
- **Opening summary**: what happened before the first turn. It is shared by all branches.
- **Notes**: for you only; never sent.
- **Point of view** and **Protagonist**: how the narrator tells the story (From the fields, Adventure, Second person, Third person, First person) and whom it follows. The protagonist can be a name or a Lore entry. **Convert point of view…** rewrites the fields to suit a new point of view, with one request you review before anything changes.

The **Lore** tab holds entries about characters, places and things. Each entry has a title, a **Type**, the text, and **Keys**: the entry is sent when a key appears in the last few turns or in what you're sending. Tick **always on** for an entry that must always be there (the protagonist, say). Untick **enabled** to keep an entry without sending it. **+ Add entry** adds one. Entries that scripts made are listed under **Managed by scripts**; **Take over** makes one yours.

**The context meter** in the top bar shows how much of the context the prompt fills. When the story grows too long, the oldest turns are left out. Before that happens, a bar above the input offers **Summarize older turns…**: the model summarizes the oldest turns, and can propose changes to Plot Essentials and new or changed Lore entries for you to accept or untick. A summarized stretch is shown as one block ("T1–T24 summarized") with **Show turns**, **Edit** and **Remove summary**. Summarized turns are still sent while there is room, and are the first to be left out.

Gotcha: changes a summary makes to Plot Essentials or Lore belong to the branch it was made on; the field shows a **summary** badge. **Make permanent** copies such a change into the tale's own field for every branch.

## 5. Model presets

- **Matching.** When you pick a model, the first preset whose pattern matches its name becomes active. The model popover shows it as "Auto: <preset>" and why it matched. To use another preset for this document, pick it in **Preset**.
- **No match.** A ⚠ in the model chip means no preset matched: the app uses plain Chat Completions with general sampling values. It usually works; add a preset for the best results.
- **Editing.** **Edit in Settings…** (at the end of the Preset list) opens **Settings › Model presets**. Saving a built-in preset saves your own copy, marked as edited. **Go back to built-in** drops your copy. **+ New preset** and **Duplicate** make new ones; ↑ ↓ change the order in which they are matched.
- **Thinking and effort.** For reasoning models, **Thinking** turns reasoning on or off and **effort** sets how much. Some models can't turn reasoning off on some servers; the switch then stays on and says why. The reasoning is shown collapsed above the reply.
- **Max output.** How long a reply may be. Each preset sets a default for thinking on and off. A reply that hits the limit can be continued with **Resume**.
- **Busy models.** When the provider is at capacity, the request is retried automatically for up to 3 minutes. The page shows the attempts and offers to switch to another model or abort. **Settings › Requests › Busy provider** sets this up.

## 6. Chronicles

A chronicle is a story told in scenes. Each scene is planned with the model, played like a tale, and ended with a summary that the next scene starts from.

![A chronicle scene in Play](images/chronicle.png)

- **Scenes.** The **Scenes** list in the left panel shows the scenes as a tree. Click one to open it; **✎** renames it, **✕** deletes it and the scenes after it.
- **Plan** (the tab above the story): talk the scene over with the model. When a reply has a plan you like, **→ Outline** turns its list into the scene's beats. **Propose updates…** asks the model for updated Plot Essentials and Author's Note for the scene.
- **Beats.** The **Scene** tab lists the outline's beats; each is **pending**, **done** or **skipped**, and **Done up to here** marks the ones before it too. **+ Beat** adds one. The model sees the beats and their progress.
- **Play**: the scene as a story, with every tale action. The last few turns of the previous scene are sent for continuity (**Continuity turns** in the Chronicle tab).
- **End scene** asks the model for a summary of the scene and the Lore changes it caused. Review them, untick what you don't want, edit the next scene's title, then **Accept & plan next scene**.
- **Next scenes.** One ending can lead to several next scenes: **New next scene** on an ending makes another. An ending's path is fixed once a scene starts from it: to change it, use **New branch here**.
- **Redo summary…** (on the ending turn, or in the next scene's **How the previous scene ended**) asks for the summary again. A scene that already started from the old one keeps it.
- **Scene start…** (Scene tab) shows how the scene's fields were when its first turn was played, and **Restore checked** puts back the ones you tick.
- **Convert to chronicle…** (a tale's **⋯** menu) makes a new chronicle from a copy of the tale: its whole story becomes Scene 1.

Gotcha: the **AI Instructions** in the Scene tab belong to the whole chronicle. The scene's own fields are its outline, Plot Essentials, Author's Note, Opening summary and Lore.

## 7. Chats

A chat is a plain conversation with the model, for brainstorming or discussing the story, without the story's prompt format.

- **+ New** (left panel) starts a chat. In the **Chat** tab, **About** attaches it to a tale or a chronicle scene: the model then gets the story's material as reference, with checkboxes for which parts (Plot Essentials, Lore, the story so far and more).
- **Copying into the story.** Hover over a reply for **→ Plot Ess.**, **→ Opening summary**, **→ Lore** and **→ Story input**. Select part of a reply to copy only that.
- The chat's **System prompt** can be edited; **Reset to default** restores it.

## 8. Creator

The **Creator** helps you set up a story: it reads the field guide and your fields, and proposes changes.

- Start it with **+ New ▾ › With the Creator…** (a new, empty tale or chronicle), or **Creator…** in the Context or Scene tab (the open one).
- Talk with it as in a chat: describe the story you want, or ask about the setup. **Review setup** puts a request to check your current fields into the input box. **Propose changes…** turns what you agreed on into edits to the fields and Lore entries, shown one by one. Tick the ones you want and **Accept checked**.

## 9. Scripts

The **Scripts** tab runs AI Dungeon-style scripts (see the README's [Scripts](../README.md#scripts-ai-dungeon-style) section for what they can do).

- **Adding a script.** **Manage scripts…** lists the installed packages (**Use script** adds one to this story) and installs new ones: built-in (**Install**), or from a repository (give its address and branch, **Look up**, then **Install and use**). **Add script manually…** takes code you paste in.
- **Scripts on** switches all scripts of the story on or off; each script has its own checkbox. Scripts run top to bottom; ↑ ↓ change the order.
- **Updating.** A story stays on the version of a script it was set up with. **Check for updates** lists newer versions; **Use this** switches to one.
- **Missing package.** A story from another PC may use a package that isn't installed here. The Scripts tab says so, with **Install…** and **Switch off**; the story can't generate while the script is on and missing.
- **Troubleshooting.** Under **Troubleshooting** in the Scripts tab, **Last run** shows each hook's log and errors from the last turn, and **State of … here** shows the script's saved data at the current turn. Script errors never enter the story.

## 10. Import and export

- **Import…** (Tales): Tale Buffet tale files, KoboldAI Lite saves, and AI Dungeon adventures saved with the export userscript (the field guide's "Bringing a story from AI Dungeon" explains it). After a Lite or AI Dungeon import, the app offers to set the point of view and convert the fields.
- **Import…** (Chronicles): Tale Buffet chronicle files.
- **Export** (the title's **⋯** menu):
  - **Tale Buffet file**: the whole tale or chronicle, every branch and version included. Scripts are saved as references to their packages.
  - **KoboldAI Lite save…** (tales): the current story, the Author's Note, Plot Essentials and the summary as Memory, and the enabled Lore. Branches, versions, reasoning and scripts are left out; the dialog lists what is.
  - **AI Dungeon story cards…**: the enabled Lore entries as AI Dungeon story cards.
  - **Export for discussion…**: a readable Markdown file of a stretch of the story, to attach to a chat about it. Shown when **Analysis tools** is on (Settings › General).
- **Library** (Settings › Data): **Export** saves every tale, chronicle and chat in one file; **Import…** adds them back, never overwriting. See the README's [Backup](../README.md#backup-and-moving-to-another-pc).

## 11. Settings

**⚙ Settings** opens a panel with six tabs. Changes are saved as you make them and apply from the next request.

- **General**: **Appearance** (Theme, Analysis tools, Text size); the defaults for new tales, chronicles and chats (model, Context size, Max output, AI Instructions, point of view, a chat's system prompt and more).
- **Requests**: which model, thinking and effort each one-off request uses (End scene, Redo summary, Propose updates, Summarize older turns, POV conversion, the Creator's proposals); their output limit; how busy providers are retried.
- **Prompt texts**: every text the app adds to prompts (nudges, labels, templates), each with its help and **Reset to built-in**. **Changed only** shows the ones you changed.
- **Connections**: your connections, **Test**, **Edit** (URL, API key, template options), **+ Add connection ▾**.
- **Model presets**: the preset list in matching order, and the preset editor (a form, or the JSON).
- **Data**: the data folder in use, the **Library** export and import, **Write request logs** and how long logs are kept. The app's version is at the foot.

## 12. Keyboard shortcuts

| Keys | Where | What it does |
|---|---|---|
| Enter | input box, Direction box | Send |
| Shift+Enter | input box, Direction box | new line |
| Ctrl+Z | outside text boxes | Undo |
| Ctrl+Y or Ctrl+Shift+Z | outside text boxes | Redo |
| Ctrl+[ | anywhere | show or hide the left panel |
| Ctrl+] | anywhere | show or hide the side panel |
| Ctrl+Enter | Guided Retry | Rewrite |
| Esc | anywhere | close a menu, a panel or a dialog |
| Enter / Esc | renaming a branch | save / cancel |
| Enter or Space | an ⓘ | open the field guide there |

On a Mac, Cmd works in place of Ctrl for Undo and Redo.

## 13. Troubleshooting

- **"This model is not loaded there right now."** Some providers (Featherless among them) load less-used models only on demand. It is on the provider's side, not a problem with your story. The message quotes the provider; **Try again** after a minute, or **Choose another model…**.
- **The provider is busy.** The request is retried on its own (see [Model presets](#5-model-presets)). To stop waiting, switch to another model or **Abort**.
- **No reasoning is shown.** Check that **Thinking** is on and the preset matches the model. Some servers remove the model's reasoning markers, so the reasoning can't be told apart from the reply; the app then says "Thinking was on, but no thinking came back". The Inspector's raw response shows what arrived. **Test** in Settings › Connections also checks whether a model returns reasoning.
- **A reply has odd tags or runs on into a new turn.** Usually the wrong preset or template: check **Preset** in the model popover, or switch **Template** to Server (Chat API). When a reply runs on, the app offers **Trim there**.
- **Port in use.** Another program uses port 8000. Start the app with another port: `Tale Buffet.exe --port 8001` (or `start.bat --port 8001`). If it is Tale Buffet itself, starting it again just opens the page.
- **"Made by a newer Tale Buffet".** The file was saved by a newer version. It opens read-only so nothing is lost; update the app, or **Duplicate…** it to save a copy in this version's format.
- **Where the logs are.** With **Write request logs** on (Settings › Data), every request and response is written to `logs/` in the data folder, one file per document and day. With it off, the Inspector still shows the last request.
