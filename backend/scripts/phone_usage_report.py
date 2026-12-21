"""What her phone play cost, per session (var/phone_usage.jsonl). `uv run python scripts/phone_usage_report.py`

A session: calls with no gap over 10 minutes. Prices are per million tokens (input, cached input, output), as listed on
OpenRouter 2026-12-20; tokens saved for reuse are counted at 1.25x input, as OpenAI's prompt caching guide says. An
estimate, the OpenAI bill is the truth. Her practice and place reviews aren't in it.
"""
import json
import time
from collections import defaultdict
from pathlib import Path

PRICES = {"gpt-6-luna": (0.10, 0.01, 0.50), "gpt-6.1-terra": (1.0, 0.05, 5.0), "gpt-6.2-sol": (2.0, 0.10, 10.0)}
GAP = 600


def cost(row: dict) -> float | None:
    price = next((p for name, p in PRICES.items() if row["model"].startswith(name)), None)
    if price is None:
        return None
    fresh = row["input"] - row["cached"]
    fresh += 0.25 * (row.get("written") or 0)
    return (fresh * price[0] + row["cached"] * price[1] + row["output"] * price[2]) / 1e6


def main() -> None:
    path = Path("var/phone_usage.jsonl")
    rows = [json.loads(line) for line in path.read_text().splitlines()] if path.exists() else []
    sessions: list[list[dict]] = []
    for row in sorted(rows, key=lambda r: r["at"]):
        if not sessions or row["at"] - sessions[-1][-1]["at"] > GAP:
            sessions.append([])
        sessions[-1].append(row)
    if not sessions:
        print("Nothing recorded yet.")
    for session in sessions[-10:]:
        total = sum(cost(r) or 0 for r in session)
        start = time.strftime("%Y-%m-%d %H:%M", time.localtime(session[0]["at"]))
        print(f"{start}  {(session[-1]['at'] - session[0]['at']) / 60:.0f} min  "
              f"{len({r['turn'] for r in session if r['turn']})} turns  about ${total:.3f}")
        kinds: dict[tuple, list[dict]] = defaultdict(list)
        for row in session:
            kinds[row["what"], row["model"]].append(row)
        for (what, model), some in sorted(kinds.items()):
            known = cost(some[0]) is not None
            print(f"    {what:8} {model:26} {len(some):4} calls  in {sum(r['input'] for r in some):>9,} "
                  f"(cached {sum(r['cached'] for r in some):,})  out {sum(r['output'] for r in some):,}  "
                  + (f"${sum(cost(r) for r in some):.3f}" if known else "no price known"))


if __name__ == "__main__":
    main()
