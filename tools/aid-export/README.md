# AI Dungeon export scripts

AI Dungeon has no export button for adventures. These two scripts save an adventure as a file that Tale Buffet's **Tales › Import…** opens. The field guide's section "Bringing a story from AI Dungeon" walks through it step by step.

- **`aid2kobold.user.js`** ("AI Dungeon exporter for Tale Buffet"): a userscript for Violentmonkey (or Tampermonkey). Install it from https://raw.githubusercontent.com/scarglamour/tale-buffet/main/tools/aid-export/aid2kobold.user.js (the manager keeps it updated from there) or from this folder. On an adventure page it adds one button at the bottom left, **⬇ Export for Tale Buffet**, which saves `<title>.aid.json` (the `aid-adventure-export` layout: AI Instructions, Plot Essentials, the Story summary, the Author's Note and the story cards kept apart); **‹** folds it to a small tab. It runs only on `play.aidungeon.com`, reads only what the page itself loads (the adventure as AI Dungeon fetches it), and sends nothing anywhere: the file is made in your browser. (Before 3.0.0 it also saved KoboldAI Lite stories; `aid2kobold.py (its default format, `--format kobold`)` still does.)
- **`aid2kobold.py`**: the same conversion without a userscript manager, from a HAR capture of the adventure page loading (the browser's developer tools › Network › Save all as HAR) or from a raw `GetGameplayAdventure` response. Python 3, standard library only.

```
python aid2kobold.py capture.har -o story.json
python aid2kobold.py capture.har -o story.json --dump-raw adventure_raw.json
python aid2kobold.py adventure_raw.json -o story.json --include-memories
python aid2kobold.py capture.har -o story.aid.json --format full
```

The default format is the KoboldAI Lite story; `--format full` writes the full export, which keeps every field apart. Both scripts warn when they captured fewer actions than the adventure has: reload the page (or capture again) and export once more.

MIT, like Tale Buffet.
