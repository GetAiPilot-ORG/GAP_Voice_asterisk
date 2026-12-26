"""
Benchmark TTFT (first-token time) and Hinglish voice reply quality across OpenAI models.

Usage (from repo root):
    backend\\.venv\\Scripts\\python.exe -m app.scripts.bench_llm_models
    backend\\.venv\\Scripts\\python.exe -m app.scripts.bench_llm_models --models gpt-4o-mini,gpt-4.1-mini,gpt-4.1-nano
    backend\\.venv\\Scripts\\python.exe -m app.scripts.bench_llm_models --dry-run
"""
from __future__ import annotations

import argparse
import asyncio
import statistics
import time
from typing import List

from app.core.config import settings
from app.services.llm_service import LLMService
from app.voice_config import voice_cfg

DEFAULT_MODELS = ["gpt-4o-mini", "gpt-4.1-mini", "gpt-4.1-nano"]

SYSTEM_PROMPT = (
    "You are Anya, a female Indian voice assistant for a digital marketing agency on a phone call. "
    "Speak in natural, conversational Roman Hinglish (mix of everyday Hindi and English — NOT pure Hindi). "
    "Use female grammar ('kar sakti hoon', 'bata deti hoon'). "
    "Maximum 20 words per reply. First sentence under 12 words. One idea per reply. "
    "When the caller clearly says goodbye or confirms they need nothing else, give a brief warm goodbye and append [END_CALL]."
)

SAMPLE_PROMPTS = [
    "Hello, aap kaun bol rahi ho?",
    "Mujhe apne business ke liye website banwani hai, kya charge hoga?",
    "Meta ads bhi karte ho kya? Mera budget 20 hazar mahina hai.",
    "Achha thoda soch kar batata hoon, call par detail bhej sakte ho?",
    "Theek hai thank you, abhi ke liye bas itna hi. Bye.",
]


async def benchmark_model(llm: LLMService, model: str, prompts: List[str], dry_run: bool = False) -> dict:
    ttfts: List[float] = []
    totals: List[float] = []
    word_counts: List[int] = []
    replies: List[str] = []

    print(f"\n=== Model: {model} ===")
    for i, prompt in enumerate(prompts, start=1):
        if dry_run:
            reply = f"[dry-run] {model} reply for prompt #{i}"
            ttft_ms = 0.0
            total_ms = 0.0
        else:
            t0 = time.perf_counter()
            first_token_t = None
            chunks: List[str] = []
            async for token in llm.generate_stream(
                system_prompt=SYSTEM_PROMPT,
                messages=[{"role": "user", "content": prompt}],
                model=model,
                temperature=0.7,
                max_tokens=voice_cfg.OPENAI_MAX_OUTPUT_TOKENS,
            ):
                if token and first_token_t is None:
                    first_token_t = time.perf_counter()
                chunks.append(token)
            t1 = time.perf_counter()
            reply = "".join(chunks).strip()
            ttft_ms = ((first_token_t - t0) * 1000.0) if first_token_t is not None else -1.0
            total_ms = (t1 - t0) * 1000.0

        wc = len(reply.split())
        if ttft_ms >= 0:
            ttfts.append(ttft_ms)
        totals.append(total_ms)
        word_counts.append(wc)
        replies.append(reply)
        print(f"  [{i}] TTFT={ttft_ms:6.0f}ms | Total={total_ms:6.0f}ms | Words={wc:2d} | {reply}")

    return {
        "model": model,
        "avg_ttft_ms": round(statistics.mean(ttfts), 1) if ttfts else -1.0,
        "avg_total_ms": round(statistics.mean(totals), 1) if totals else -1.0,
        "avg_words": round(statistics.mean(word_counts), 1) if word_counts else 0.0,
        "max_words": max(word_counts) if word_counts else 0,
        "replies": replies,
    }


async def main() -> None:
    parser = argparse.ArgumentParser(description="Compare TTFT and Hinglish reply quality across OpenAI models.")
    parser.add_argument(
        "--models",
        default=",".join(DEFAULT_MODELS),
        help="Comma-separated list of OpenAI model IDs",
    )
    parser.add_argument("--dry-run", action="store_true", help="Print plan without calling OpenAI API")
    args = parser.parse_args()

    models = [m.strip() for m in args.models.split(",") if m.strip()]
    if not args.dry_run and not settings.openai_api_key:
        raise SystemExit("OPENAI_API_KEY is not configured. Set it in backend/.env or run with --dry-run.")

    llm = LLMService(openai_key=settings.openai_api_key or "")
    summaries = []
    for model in models:
        try:
            summaries.append(await benchmark_model(llm, model, SAMPLE_PROMPTS, dry_run=args.dry_run))
        except Exception as exc:
            print(f"  ERROR benchmarking {model}: {exc}")

    print("\n=== Summary ===")
    print(f"{'Model':<18} {'Avg TTFT':>10} {'Avg Total':>11} {'Avg Words':>10} {'Max Words':>10}")
    for s in summaries:
        print(
            f"{s['model']:<18} {s['avg_ttft_ms']:>8.1f}ms {s['avg_total_ms']:>9.1f}ms "
            f"{s['avg_words']:>10.1f} {s['max_words']:>10d}"
        )


if __name__ == "__main__":
    asyncio.run(main())
