"""Opt-in REAL DeepSeek vision smoke (docs/vision.md): at most 3 paid requests, under a CNY budget.

Never part of the test suite or CI. It does nothing unless DEEPSEEK_API_KEY is set in the process environment
(this script does not load .env) AND --yes-spend-money is given.

1. The first-use probe of agent/vision.py (96x96 noise PNG, "回复 OK"): must pass.
2. The same question twice -- without and with a generated image (left half red, right half blue):
   the request with the image may cost at most 1024 prompt tokens more (DeepSeek's documented per-image bound),
   and the model must name the left half's color.

Before each request the worst case of that request (text bytes + 1024 image tokens + margin as input, the
output cap as output, at the --budget-cny rates: 0.8 / 2 CNY per million) must fit what is left of the budget.
Prints JSON with results and token counts only: no keys, endpoints or image data.

    DEEPSEEK_API_KEY=... python scripts/vision_smoke.py --yes-spend-money
    python scripts/vision_smoke.py --yes-spend-money --model deepseek-flash --budget-cny 0.05
"""

import argparse
import json
import os
import struct
import sys
import zlib
from decimal import Decimal
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(ROOT / "src")]

from baseagent.agent import vision  # noqa: E402
from baseagent.agent.workers import INPUT_CNY_PER_MILLION, OUTPUT_CNY_PER_MILLION  # noqa: E402
from baseagent.kernel.context import input_bytes  # noqa: E402
from baseagent.llm.adapters import OpenAICompatModel  # noqa: E402

QUESTION = "What color is the left half of the image? Answer with one English word."
MAX_REQUESTS = 3
MAX_COMPLETION_TOKENS = 64


def halves_png(width=64, height=32):
    """Left half pure red, right half pure blue (8-bit RGB, standard library only)."""
    row = b"\x00" + b"\xff\x00\x00" * (width // 2) + b"\x00\x00\xff" * (width - width // 2)

    def chunk(tag, data):
        return struct.pack(">I", len(data)) + tag + data + struct.pack(">I", zlib.crc32(tag + data) & 0xFFFFFFFF)

    return (b"\x89PNG\r\n\x1a\n" + chunk(b"IHDR", struct.pack(">IIBBBBB", width, height, 8, 2, 0, 0, 0))
            + chunk(b"IDAT", zlib.compress(row * height, 9)) + chunk(b"IEND", b""))


def cost(prompt, completion):
    return (Decimal(prompt) * INPUT_CNY_PER_MILLION + Decimal(completion) * OUTPUT_CNY_PER_MILLION) / Decimal(1_000_000)


class Budget:
    def __init__(self, limit):
        self.limit, self.spent, self.requests = Decimal(limit), Decimal(0), 0

    def admit(self, messages, images):
        worst = cost(input_bytes(vision.text_only(messages), []) + images * vision.DEEPSEEK_IMAGE_TOKENS
                     + vision.PROBE_MARGIN_TOKENS, MAX_COMPLETION_TOKENS)
        if self.requests >= MAX_REQUESTS or self.spent + worst > self.limit:
            raise SystemExit(json.dumps({"success": False, "stopped": "budget", "spent_cny": str(self.spent),
                                         "next_request_worst_case_cny": str(worst)}))
        self.requests += 1

    def charge(self, usage):
        if usage is not None:
            self.spent += cost(usage.prompt_tokens, usage.completion_tokens)


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--yes-spend-money", action="store_true", help="Required: allow real, billed DeepSeek requests")
    parser.add_argument("--model", default="deepseek-flash")
    parser.add_argument("--budget-cny", default="0.05", help="Upper bound for all requests together (default 0.05)")
    args = parser.parse_args(argv)
    if not args.yes_spend_money:
        print("pending: pass --yes-spend-money to make real, billed requests; no model calls made.")
        return 2
    if not os.getenv("DEEPSEEK_API_KEY"):
        print("pending: DEEPSEEK_API_KEY is not set in the process environment; no model calls made.")
        return 2
    budget = Budget(args.budget_cny)
    settings = vision.VisionSettings(image_token_cap=vision.DEEPSEEK_IMAGE_TOKENS)
    report = {"model": args.model, "success": False}
    model = OpenAICompatModel(args.model, api_key_env="DEEPSEEK_API_KEY", base_url="https://api.deepseek.com",
                              timeout=120, max_completion_tokens=MAX_COMPLETION_TOKENS)

    def ask(messages, images):
        vision.check(messages, [], 96_000)          # the same pre-send rule as the harness
        budget.admit(messages, images)
        response = model.complete(messages)
        budget.charge(response.usage)
        return response

    probe = vision.probe_messages(settings)
    response = ask(probe, 1)
    result, prompt_tokens, limit = vision.judge_probe(response.usage, input_bytes(vision.text_only(probe), []))
    report["probe"] = {"result": result, "prompt_tokens": prompt_tokens, "limit": limit}
    if result != "passed":
        report["spent_cny"] = str(budget.spent)
        print(json.dumps(report, ensure_ascii=False))
        return 1
    plain = [{"role": "user", "content": [{"type": "text", "text": QUESTION}]}]
    pictured = [{"role": "user", "content": [{"type": "text", "text": QUESTION},
                                             vision.image_part("image/png", halves_png(), settings.detail)]}]
    without = ask(plain, 0)
    with_image = ask(pictured, 1)
    answer = (with_image.message.get("content") or "").strip()
    extra = (with_image.usage.prompt_tokens - without.usage.prompt_tokens
             if with_image.usage and without.usage else None)
    report.update({
        "prompt_tokens_without_image": without.usage.prompt_tokens if without.usage else None,
        "prompt_tokens_with_image": with_image.usage.prompt_tokens if with_image.usage else None,
        "image_tokens": extra, "image_tokens_ok": extra is not None and extra <= vision.DEEPSEEK_IMAGE_TOKENS,
        "answer": answer[:40], "answer_ok": "red" in answer.lower() or "红" in answer,
        "requests": budget.requests, "spent_cny": str(budget.spent)})
    report["success"] = report["image_tokens_ok"] and report["answer_ok"]
    print(json.dumps(report, ensure_ascii=False))
    return 0 if report["success"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
