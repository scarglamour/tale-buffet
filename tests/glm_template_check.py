"""GLM-5.3 text_mode checks for Tale Buffet.

Three steps, run in order:

  python glm_template_check.py render       # official template, rendered locally (no API, no key)
  python glm_template_check.py featherless  # Featherless debug/chat-format, compared with step 1
  python glm_template_check.py completions  # does Featherless /completions take raw prompts?

Steps 2 and 3 need FEATHERLESS_API_KEY in the environment.
Everything is also written to ./glm_check_out/ so you can diff files or paste them into chat.
"""

import argparse
import json
import os
import sys
from pathlib import Path

HF_REPO = "zai-org/GLM-5.3"
FL_MODEL = "zai-org/GLM-5.3"  # Featherless model id; change if yours differs
FL_BASE = "https://api.featherless.ai"
OUT = Path("glm_check_out")

# Placeholder words make every tag easy to see in the output.
CONV = [
    {"role": "system", "content": "SYSTEM_TEXT"},
    {"role": "user", "content": "USER_ONE"},
    {"role": "assistant", "content": "ASSISTANT_ONE", "reasoning_content": "REASONING_ONE"},
    {"role": "user", "content": "USER_TWO"},
]
CONV_NO_SYSTEM = CONV[1:]
# Ends with an assistant message: shows how a finished assistant turn is closed.
CONV_ASSISTANT_LAST = CONV + [
    {"role": "assistant", "content": "ASSISTANT_TWO", "reasoning_content": "REASONING_TWO"},
]

# name -> (messages, add_generation_prompt, chat_template_kwargs)
CASES = {
    "01_default":             (CONV, True, {}),
    "02_clear_true":          (CONV, True, {"clear_thinking": True}),
    "03_effort_low":          (CONV, True, {"clear_thinking": True, "reasoning_effort": "low"}),
    "04_effort_high":         (CONV, True, {"clear_thinking": True, "reasoning_effort": "high"}),
    "05_effort_max":          (CONV, True, {"clear_thinking": True, "reasoning_effort": "max"}),
    "06_enable_thinking_off": (CONV, True, {"clear_thinking": True, "enable_thinking": False}),
    "07_no_system":           (CONV_NO_SYSTEM, True, {"clear_thinking": True}),
    "08_assistant_last":      (CONV_ASSISTANT_LAST, False, {"clear_thinking": True}),
}


def load_tokenizer():
    from transformers import AutoTokenizer  # only the tokenizer files download, not the weights
    return AutoTokenizer.from_pretrained(HF_REPO)


def render_local(tok, messages, gen, kwargs):
    return tok.apply_chat_template(messages, tokenize=False, add_generation_prompt=gen, **kwargs)


def show(name, text):
    print(f"\n===== {name} =====")
    print(repr(text))  # repr makes \n visible
    OUT.mkdir(exist_ok=True)
    (OUT / f"{name}.txt").write_text(text, encoding="utf-8", newline="")


def api_key():
    key = os.environ.get("FEATHERLESS_API_KEY")
    if not key:
        sys.exit("Set FEATHERLESS_API_KEY first (it is in Tale Buffet's .env).")
    return key


def cmd_render(_):
    tok = load_tokenizer()
    for name, (msgs, gen, kw) in CASES.items():
        show(f"hf_{name}", render_local(tok, msgs, gen, kw))
    (OUT / "chat_template.jinja").write_text(tok.chat_template, encoding="utf-8")
    print(f"\nFull template saved to {OUT / 'chat_template.jinja'}")


def extract_prompt(data):
    """The debug endpoint's response shape isn't documented; try the obvious keys."""
    if isinstance(data, str):
        return data
    for key in ("prompt", "formatted_prompt", "text", "chat_format", "result"):
        if isinstance(data.get(key), str):
            return data[key]
    return None


def cmd_featherless(_):
    import httpx
    tok = load_tokenizer()
    url = f"{FL_BASE}/models/{FL_MODEL}/debug/chat-format"
    headers = {"Authorization": f"Bearer {api_key()}"}
    for name, (msgs, gen, kw) in CASES.items():
        if not gen:
            continue  # chat requests always add the generation prompt
        body = {"model": FL_MODEL, "messages": msgs}
        if kw:
            body["chat_template_kwargs"] = kw
        r = httpx.post(url, json=body, headers=headers, timeout=60)
        try:
            data = r.json()
        except ValueError:
            data = r.text
        OUT.mkdir(exist_ok=True)
        (OUT / f"fl_{name}.json").write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
        fl = extract_prompt(data)
        if fl is None:
            print(f"\n===== fl_{name} (HTTP {r.status_code}) — unknown response shape, raw:")
            print(json.dumps(data, ensure_ascii=False)[:2000])
            continue
        show(f"fl_{name}", fl)
        local = render_local(tok, msgs, gen, kw)
        print("SAME as local template" if fl == local else "DIFFERS from local template (compare the two .txt files)")


def cmd_completions(_):
    import httpx
    tok = load_tokenizer()
    base = render_local(tok, CONV, True, {"clear_thinking": True, "reasoning_effort": "high"})
    tests = {
        # Continue a cut-off reply (reasoning already closed).
        "resume_text": base + ("" if base.endswith("<think>") else "<think>")
                       + "</think>The rain had not stopped for three days, and",
        # Continue a cut-off reasoning.
        "resume_thinking": base + ("" if base.endswith("<think>") else "<think>")
                           + "The user wants me to continue the story. First I should",
    }
    url = f"{FL_BASE}/v1/completions"
    headers = {"Authorization": f"Bearer {api_key()}"}
    for name, prompt in tests.items():
        local_tokens = len(tok.encode(prompt, add_special_tokens=False))
        body = {"model": FL_MODEL, "prompt": prompt, "max_tokens": 120,
                "temperature": 1.0, "top_p": 0.95,
                "stop": ["<|user|>", "<|observation|>", "<|endoftext|>"]}
        r = httpx.post(url, json=body, headers=headers, timeout=180)
        data = r.json()
        OUT.mkdir(exist_ok=True)
        (OUT / f"completions_{name}.json").write_text(
            json.dumps({"prompt": prompt, "response": data}, ensure_ascii=False, indent=2), encoding="utf-8")
        billed = (data.get("usage") or {}).get("prompt_tokens")
        text = ((data.get("choices") or [{}])[0]).get("text")
        print(f"\n===== {name} (HTTP {r.status_code}) =====")
        print(f"local token count: {local_tokens}   billed prompt_tokens: {billed}")
        print("continuation:", repr(text))
        if billed is not None and abs(billed - local_tokens) > 5:
            print("WARNING: billed count differs a lot -> the server probably re-wrapped the prompt")


def main():
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = p.add_subparsers(dest="cmd", required=True)
    sub.add_parser("render").set_defaults(fn=cmd_render)
    sub.add_parser("featherless").set_defaults(fn=cmd_featherless)
    sub.add_parser("completions").set_defaults(fn=cmd_completions)
    args = p.parse_args()
    args.fn(args)


if __name__ == "__main__":
    main()
