# Tale Buffet

Tale Buffet is a local front-end for interactive fiction and solo RPG with large language models (LLMs). It works with Featherless, OpenRouter, NanoGPT, KoboldCpp, LM Studio and any other OpenAI-compatible API. It is built so that every prompt is explicit and inspectable: you can always see what was sent to the model, and where each part of it came from.

![A tale in Tale Buffet: the story in the middle, the Context tab on the right](docs/images/tale.png)

## Why

Tale Buffet started as a replacement for KoboldAI Lite for testing LLMs for roleplay and creative writing. It follows a few rules that other front-ends often break:

- **Roles are consistent.** Every turn remembers whether you or the model wrote it. Editing a turn never changes that, and the story is never merged into one block of text before it reaches the model.
- **You can see every request in detail.** Every piece of text in a prompt comes from a named source: AI Instructions, Plot Essentials, a Lore entry, a turn, the Author's Note, a preset. The **Inspector** shows the exact request and which source produced each part.
- **Instructions never land inside the model's own turn.** The Author's Note and other steering always go before the point where the model starts writing, so the model never reads them as its own thoughts.
- **Model-specific syntax stays in presets.** One model's chat tags never reach another model. When no preset matches a model, the app sends the story as a plain conversation and tells you so. This means you can switch models at will without having to edit syntax manually every time.
- **Errors never enter the story.** A failed or aborted request leaves the story as it was. You can keep a partial reply, or have the model finish it, but only if you choose to.
- **The provider formats the prompt first.** By default the app sends the story as a conversation and the provider lays it out the way the model was trained to read it. The app's own formatting is there for local models and special cases.

## What it does

- **Tales**: a turn tree with versions and named branches; Send, Continue, Retry, **Guided Retry** (rewrite a reply from your critique), Resume a cut-off reply, Edit, Undo / Redo; a one-off **Direction** for the next reply to indicate where you want to take the story; **Summarize older turns** when the story grows longer than the model can read at once, so older turns can be left out without losing key events.
- **Chronicles**: a story told in scenes. Plan each scene with the model, play it, then **End scene** to summarize it and update the next scene's Plot Essentials and Lore. Every scene keeps a snapshot of how it started.
- **Chats**: a plain assistant chat for brainstorming, on its own or attached to a tale or a chronicle scene, with buttons to copy replies into the story.
- **Creator and field guide**: an in-app guide to what belongs in each field, and the **Creator**, a chat that proposes changes to your setup for you to review.
- **Point of view**: adventure (you write "I…", the story answers "you…"), second, third or first person, with a protagonist, set once instead of written into every field.
- **Model presets**: settings that suit each model (how creative it is, how its prompt is laid out, whether it thinks before answering), picked automatically. You can edit them or add your own.
- **Scripts**: AI Dungeon-style JavaScript scripts in a sandbox, installed from GitHub, with Inner Self and Toolbox built in.
- **Import and export**: import AI Dungeon adventures and KoboldAI Lite saves; export a tale as a Tale Buffet file, a KoboldAI Lite save or AI Dungeon story cards; back up everything in one library file.
- Light and dark themes.

![A chronicle scene: the Play tab with the scene outline on the right](docs/images/chronicle.png)

## Download and run (Windows)

1. Download the zip from the [latest release](https://github.com/scarglamour/tale-buffet/releases/latest).
2. Unzip it anywhere, for example into your Documents folder.
3. Run `Tale Buffet.exe`. A console window opens, and the page opens in your browser. The console window is the app: **closing it quits Tale Buffet**. If you close only the browser tab, run `Tale Buffet.exe` again to reopen the page.

> **Your data is not in the app folder.**
> Tales, chronicles, chats, settings, presets, logs and API keys are stored in your user profile, in `%APPDATA%\Tale Buffet` (paste that into the Explorer address bar to open it). The app folder holds only the program, so you can delete it or replace it without losing anything. **Settings › Data** shows the folder in use.
>
> - **To update:** unzip the new version and delete the old app folder. Your data stays where it is.
> - **Portable use** (on a USB stick, say): create an empty folder named `data` beside `Tale Buffet.exe` before the first start. Everything is then kept in that folder. To update a portable copy, move the `data` folder into the new version's folder.
> - **The zip alone is not a backup** of your data. See [Backup and moving to another PC](#backup-and-moving-to-another-pc).

### "Windows protected your PC"

The build is not code-signed, so Windows SmartScreen may stop it on the first start. Click **More info**, then **Run anyway**. To check that the zip is the one built from this repository's source, see [Is the download safe?](#is-the-download-safe)

## Run from source (Windows, Linux, macOS)

You need Python 3.11 or newer (tested with 3.13) and git.

```sh
git clone https://github.com/scarglamour/tale-buffet.git
cd tale-buffet
```

Windows:

```bat
python -m venv .venv
.venv\Scripts\pip install -e .
start.bat
```

Linux and macOS: `./start.sh` (the first start creates `.venv` and installs the app). You can also run `python -m tale_buffet` inside the environment.

`start.bat` and `start.sh` pass any extra options on to the app. The ones you may need:

- `--port N`: use another port (the default is 8000).
- `--data DIR`: keep the data in another folder.
- `--no-browser`: do not open the page at start.
- `--allow-host NAME`: also answer under this host name (see [Privacy](#privacy) before you use it).
- `--version`: print the version and exit.

Where the data is kept: on Windows `%APPDATA%\Tale Buffet`; on macOS `~/Library/Application Support/Tale Buffet`; on Linux `$XDG_DATA_HOME/tale-buffet` or `~/.local/share/tale-buffet`. A folder named `data` in the clone makes it portable, as with the Windows build. `git pull` never touches your data.

## First connection

1. Open **⚙ Settings › Connections**. The app comes with profiles for Featherless, KoboldCpp and LM Studio; **+ Add connection ▾** adds OpenRouter, NanoGPT or any other OpenAI-compatible server (Custom).
2. For a hosted provider (Featherless, OpenRouter, NanoGPT), click **Edit** and paste your API key into **API key**. For KoboldCpp (`http://localhost:5001/v1`) or LM Studio (`http://localhost:1234/v1`), start the server and check the URL; no key is needed.
3. Click the model chip in the top bar, pick the connection and type or pick a model.

Keys are kept in the `.env` file in your data folder. They are never written into tales, exports, library files or logs, and the Inspector hides them.

To try it out, open the sample story: **+ New ▾ › Open sample…** opens a copy of _Still Water_, the field guide's example. Press **Continue** to let the model write the next part, or type your turn and press **Send**.

## How a prompt is built

Each story has a set of fields. The app builds the prompt from them in a fixed order:

| Field                    | What it is for                                                                                                              | Where it goes                                                  |
| ------------------------ | --------------------------------------------------------------------------------------------------------------------------- | -------------------------------------------------------------- |
| AI Instructions          | Standing rules: style, tone, what the narrator may and may not do                                                           | System message, first                                          |
| Plot Essentials          | The current state of the story that must never be lost                                                                      | System message, after the instructions                         |
| Opening summary          | What happened before the first turn; shared by all branches                                                                 | System message, as part of the story summary                   |
| Summaries of older turns | Made by **Summarize older turns**; they follow the branch they were made on                                                 | System message, after the opening summary                      |
| Lore                     | Entries about characters, places and things; sent when one of their keys appears in the recent turns, or always when pinned | System message, last                                           |
| The turns                | Your turns and the model's, each with its own role                                                                          | After the system message                                       |
| Author's Note            | Short-term steering                                                                                                         | Just before your latest turn (its **Depth** sets how far back) |
| Point of view            | How the narrator tells the story and whom it follows                                                                        | One line just before the Author's Note                         |
| Direction                | A one-off instruction for the next reply only; never part of the story                                                      | At the end, where the model starts writing                     |

**Chat Completions or text mode.** In the model popover, **Template** chooses who applies the model's chat template. **Server (Chat API)** sends the turns as messages and the server formats them; this is the default and the safest choice. **App (Text API)** has the app format the prompt with the tags from the model's preset. It works with local servers and models whose preset has a text template.

**Presets.** A preset holds what is specific to a model family: sampling values, chat tags, how thinking is switched on and off, the default output length. Presets are matched to the model name automatically, and the model popover shows which one is active and why. When no preset matches, a ⚠ says so and the app falls back to plain Chat Completions with no tags. The built-in presets start from the model makers' recommended values and can be tuned in **Settings › Model presets**.

**Thinking.** For reasoning models, the **Thinking** switch and **effort** are sent the way that model and server expect. The model's reasoning is kept apart from the reply, shown collapsed above it, and not sent again in later prompts.

**When the story outgrows the context.** The prompt must fit the context size minus the space kept for the reply. When it doesn't, the oldest turns are left out first: turns that already have a summary go before any others. The instructions, Plot Essentials, the summaries, the Author's Note and your latest turn are never left out. The context meter in the top bar shows how full the context is; click it for a breakdown.

**See it for yourself.** The **Inspector** button shows the last request exactly as it was sent, each part colored by the field that produced it, plus the raw response.

For what to _write_ in each field, open the field guide: **?** in the top bar, or any **ⓘ** next to a field.

## Scripts (AI Dungeon-style)

Tale Buffet runs JavaScript scripts written for AI Dungeon. A script can have up to four parts: a shared **Library** and three hooks:

- **Input** runs on your turn before it is stored. It can change the text, or stop the turn (for commands such as `/ac`).
- **Context** runs on the prompt before it is sent. It gets the prompt as text in AI Dungeon's layout, and its changes are mapped back onto the real request.
- **Output** runs on the model's reply before it is shown.

Each script keeps its own `state` between turns, and can add or change story cards, which appear in the **Lore** tab under **Managed by scripts**. The scripts' data is saved with each turn, so Undo, Retry and branches take it back with the story. If you edit a script's card, it becomes yours (**Take over**) and scripts no longer change it. Several scripts run one after another in the order of the list.

**The sandbox.** Scripts run in an embedded JavaScript engine (QuickJS) with no network, no files, no timers and no modules. Each hook run starts fresh and is limited to 2 seconds of CPU time, 32 MB of memory and 16 MB of stack; what it returns may be at most 4 MB of JSON, nested at most 100 levels. The script log keeps the last 200 lines, each up to 2,000 characters.

**Packages.** Script code is installed once as a package and shared by every story that uses it. **Scripts › Manage scripts…** installs from a GitHub repository over HTTPS (git is not needed), from a local git clone, or you can paste code with **Add script manually…**. A story stays on the exact commit it was set up with until you choose to update (**Check for updates**). Two packages are built in and install without a network:

- **Inner Self**, by [LewdLeah](https://github.com/LewdLeah/Inner-Self), in [a fork with fixes for Tale Buffet](https://github.com/scarglamour/Inner-Self/tree/tale-buffet-fixes).
- **Toolbox**, by [FaraC](https://github.com/FaraC-scripts/Toolbox).

**Known differences from AI Dungeon.** AI Dungeon runs scripts on its own servers and does not document every detail of its script API, so some edge cases may behave differently here. This includes the exact shape of a hook's return value, whether `state.message` is cleared after it is shown, how "front memory" is placed, and what `stop` does in the context and output hooks.

## Importing from AI Dungeon and KoboldAI Lite

Use **Import…** in the Tales list.

- **AI Dungeon**: AI Dungeon has no export of its own. The userscript in [`tools/aid-export/`](tools/aid-export/) adds an **Export for Tale Buffet** button to play.aidungeon.com that saves an adventure as a file. The field guide's section "Bringing a story from AI Dungeon" explains how to install and use it. The import brings in the actions (your actions as your turns, the model's text as its turns), AI Instructions, Plot Essentials, Story Summary and the memory bank, the Author's Note, the story cards as Lore (with their types and notes), and the description, tags and other details into the tale's notes. Scripts are not in the export: install them as packages. Discarded actions are left out.
- **KoboldAI Lite**: a save file's story (with the player's and the model's turns told apart), Memory as the opening summary, the Author's Note, World Info as Lore (keys, constant entries as pinned, disabled entries), and reasoning kept as reasoning. Secondary keys, probabilities and Lite's branches are not carried over. The import lists everything it skipped.

After either import, the app offers to set the **point of view** and can rewrite the fields (and the opening turn) to suit it with one request to the model, for you to review before anything changes.

## Backup and moving to another PC

- **Copy the data folder.** Everything is in it (see [Download and run](#download-and-run-windows)). Copying it to another PC, into the same place or as a portable `data` folder, moves everything, including your settings and keys.
- **Or use the library file.** **Settings › Data › Library › Export** saves every tale, chronicle and chat in one file; **Import…** on the other PC adds them. Nothing is overwritten: identical documents are skipped, and a different one with a name already in use is added as "name (2)". The library has no API keys or settings; scripts are stored as references to their packages, which install from GitHub on the other PC.

Files saved by Tale Buffet 1.0 open in every later version. A file made by a newer version opens read-only in an older one, so nothing is lost: **Duplicate** saves a copy in the older format.

## Privacy

- Everything stays on your computer. The app sends requests only to the providers you set up and, when you install a script package from GitHub, to GitHub. The page loads nothing from other sites (the fonts are bundled).
- The app answers only requests from this computer (`127.0.0.1` / `localhost`) and refuses requests from other websites. It has no login and it holds your API keys, so don't make it reachable from other devices. `--host` with `--allow-host NAME` can open it to your home network; never open it to the internet.
- Request logs are off by default. When you switch them on (**Settings › Data › Write request logs**), they are written to `logs/` in your data folder, with API keys left out. You set how many days they are kept.

## Is the download safe?

- Each release is built by GitHub Actions from this repository's source, by [the release workflow](.github/workflows/release.yml). The release notes link to the build log.
- Each release lists the zip's SHA-256 hash (also in `SHA256SUMS.txt`). Check it in PowerShell with `Get-FileHash .\<the zip>`.
- Each release's notes link to a VirusTotal report of the zip.
- If you use the GitHub CLI: `gh attestation verify <the zip> -R scarglamour/tale-buffet` checks that the zip was built by that workflow from this repository.

The build is not code-signed, so SmartScreen warns on first start. The Windows build is made with PyInstaller, and a few antivirus engines flag many PyInstaller programs, because malware is sometimes packed the same way. The VirusTotal report shows what each engine says. Running from source avoids the question altogether.

## Known limitations (1.0)

- One request at a time: you can't run two generations at once.
- The ready-made build is for Windows only; on Linux and macOS, run from source.
- No phone layout; the narrowest supported window is 960 pixels.
- Lore and the Context fields are shared by all branches of a tale. To try different setups, **Duplicate** the tale.
- AI Dungeon scripts: some details of AI Dungeon's script API can't be checked from outside, so edge cases may differ (see [Scripts](#scripts-ai-dungeon-style)).
- Toolbox's settings card can look different from AI Dungeon's, depending on the Toolbox version.
- Story cards keep their content on import, but get new ids.

## Reporting problems and contributing

- Issues are welcome. The bug report template asks for the app's version (at the foot of **Settings › Data**), the model and preset, and the request from the Inspector (**Copy as curl** leaves the key out).
- Pull requests are read as proposals: the code is developed in a separate repository, and accepted changes are ported by hand and credited in the [CHANGELOG](CHANGELOG.md).
- Code comments refer to sections ("§6.3", "SPEC §18") of the development documents, which aren't published. This README and the [user guide](docs/USER-GUIDE.md) describe the behavior.

## License and credits

- Tale Buffet is released under the MIT license ([`LICENSE`](LICENSE)).
- The IBM Plex Sans font is used under the SIL Open Font License ([notices](THIRD_PARTY_NOTICES.md)). The Windows build includes `THIRD_PARTY_NOTICES.txt` with the licenses of everything it bundles. When you install from source, each dependency carries its own license.
- The built-in script packages are shipped with their authors' permission: Inner Self by LewdLeah (with ScarGlamour's fixes for Tale Buffet) and Toolbox by FaraC.

More: the [user guide](docs/USER-GUIDE.md) walks through the app task by task, and the [CHANGELOG](CHANGELOG.md) lists what changed in each release.
