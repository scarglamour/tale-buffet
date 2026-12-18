"""Manual smoke test against a real server (build step 4).

    python tests/smoke.py <connection> models [search]
    python tests/smoke.py <connection> chat <model> "prompt" [--max-tokens N] [--abort-after S]

Not collected by pytest (not a test_*.py file); run it by hand against a real server.

Connections come from config.json (or the defaults: featherless, koboldcpp,
lmstudio). Keys come from the environment / .env. The key is never printed.
"""

from __future__ import annotations

import argparse
import asyncio
import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from tale_buffet.tale import Tale  # noqa: E402
from tale_buffet.client import ApiClient, ApiError, run_generation  # noqa: E402
from tale_buffet.config import load_connections, load_dotenv  # noqa: E402
from tale_buffet.model import Context  # noqa: E402
from tale_buffet.prompt import build_prompt  # noqa: E402
from tale_buffet.thinking import ThinkingConfig  # noqa: E402


async def cmd_models(client: ApiClient, search: str | None) -> None:
    models = await client.list_models()
    hits = [m for m in models if not search or search.lower() in m.id.lower()]
    print(f"{len(models)} models, {len(hits)} matching")
    for m in hits[:40]:
        print(f"  {m.id}" + (f"  (ctx {m.context_length})" if m.context_length else ""))


async def cmd_chat(client: ApiClient, model: str, prompt: str, max_tokens: int, abort_after: float | None) -> int:
    tale = Tale(context=Context(instructions="Write one short paragraph of second-person interactive fiction."))
    tale.tree.append("user", prompt, origin="input")
    built = build_prompt(tale, tale.tree.path())
    body = {"model": model, "messages": built.messages, "max_tokens": max_tokens}
    print("--- request ---")
    print(json.dumps(body, indent=2, ensure_ascii=False))
    print("--- stream ---")

    current = None

    def on_event(ev):
        nonlocal current
        if ev.kind in ("reasoning", "content"):
            if ev.kind != current:
                print(f"\n[{ev.kind}] ", end="")
                current = ev.kind
            print(ev.text, end="", flush=True)
        else:
            print(f"\n[{ev.kind}] {ev.text[:80]!r}", flush=True)

    abort = asyncio.Event()
    if abort_after:
        asyncio.get_running_loop().call_later(abort_after, abort.set)
    result = await run_generation(client, body, thinking=ThinkingConfig(), on_event=on_event, abort=abort)
    print("\n--- result ---")
    print(f"status={result.status} finish={result.finish_reason} chunks={len(result.raw_chunks)} "
          f"ttft={result.first_token_s and round(result.first_token_s, 2)}s total={result.total_s:.2f}s")
    if result.usage:
        print(f"usage={result.usage}")
    if result.error:
        print(f"error={result.error}")
    print(f"reasoning chars={len(result.parsed.reasoning or '')} content chars={len(result.parsed.content)}")
    for flag in result.parsed.flags:
        print(f"flag: {flag}")
    return 0 if result.status in ("completed", "aborted") else 1


async def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("connection")
    sub = ap.add_subparsers(dest="cmd", required=True)
    m = sub.add_parser("models")
    m.add_argument("search", nargs="?")
    c = sub.add_parser("chat")
    c.add_argument("model")
    c.add_argument("prompt")
    c.add_argument("--max-tokens", type=int, default=300)
    c.add_argument("--abort-after", type=float)
    args = ap.parse_args()

    load_dotenv()
    profiles = {p.id: p for p in load_connections()}
    if args.connection not in profiles:
        print(f"unknown connection; available: {', '.join(profiles)}")
        return 2
    async with ApiClient(profiles[args.connection]) as client:
        try:
            if args.cmd == "models":
                await cmd_models(client, args.search)
                return 0
            return await cmd_chat(client, args.model, args.prompt, args.max_tokens, args.abort_after)
        except ApiError as e:
            print(f"error: {e}")
            return 1


if __name__ == "__main__":
    sys.exit(asyncio.run(main()))
