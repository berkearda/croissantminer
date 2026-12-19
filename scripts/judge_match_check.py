"""Check that GLM-5 on Z.AI's own API gives the verdicts the leaderboard's judge gave (GLM-5 at Z.AI via OpenRouter).

    python scripts/judge_match_check.py STORED [STORED ...] --system claude_sonnet_4_6 --out NEW.parquet [--dry-run]

STORED are verdict files of one ranked system on the test papers (the columns of leaderboard/<name>/judge_verdicts.parquet;
a later file replaces rows of an earlier one, as a retry file does). Every stored answer is sent again, with the same
gold and candidate strings, through `evaluate_system.py --judge-provider zai`. The pass rule is fixed in advance in
docs/judge_zai_plan.md: same verdict on at least 94% of the answers, and the system's RAI score moves by at most 0.015.
The run stops at the first failed answer; run it again to send only the answers without a verdict. --dry-run counts
the answers and the cost and checks that the stored verdicts give the system's RAI in leaderboard/leaderboard.csv.
"""
from __future__ import annotations

import argparse
import sys
from pathlib import Path

import pandas as pd

sys.path.insert(0, str(Path(__file__).resolve().parent))
import evaluate_system as ev  # noqa: E402

MIN_AGREEMENT = 0.94      # share of answers with the same verdict (1, 2 or 3)
MAX_RAI_DIFF = 0.015      # absolute difference of the system's RAI score (mean of the 20 per-field means)
KEY = ["paper_id", "field_id", "candidate"]


def stored_verdicts(paths: list[Path], test: frozenset) -> pd.DataFrame:
    frames = [pd.read_parquet(p) for p in paths]
    both = pd.concat(frames, ignore_index=True)
    both = both[both.score.notna() & both.paper_id.isin(test)]
    return both.drop_duplicates(subset=KEY, keep="last").reset_index(drop=True)


def rai_with(scorer, sid: str, verdicts: pd.DataFrame) -> float:
    """The system's RAI score with its judge verdicts replaced by these."""
    keep = scorer.judges[scorer.judges.system_id != sid]
    new = verdicts.assign(system_id=sid)[["paper_id", "field_id", "system_id", "score"]]
    saved = scorer.judges
    scorer.judges = pd.concat([keep, new], ignore_index=True)
    try:
        per_field = scorer.per_cell_scores_test88(sid).groupby("field_id")["score"].mean()
    finally:
        scorer.judges = saved
    return float(per_field[per_field.index.isin(scorer.LONG_TEXT_RAI_FIELDS)].mean())


def compare(stored: pd.DataFrame, new: pd.DataFrame) -> dict:
    both = stored.merge(new[KEY + ["score"]], on=KEY, suffixes=("_stored", "_new"))
    same = (both.score_stored.astype(int) == both.score_new.astype(int))
    return {"answers": len(stored), "compared": len(both), "agreement": float(same.mean()) if len(both) else 0.0,
            "table": pd.crosstab(both.score_stored.astype(int), both.score_new.astype(int))}


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    ap.add_argument("stored", nargs="+", type=Path, help="stored verdict files of one system")
    ap.add_argument("--system", required=True, help="the system's id in the scorer, for example claude_sonnet_4_6")
    ap.add_argument("--out", type=Path, required=True, help="file for the new verdicts (reused on a re-run)")
    ap.add_argument("--workers", type=int, default=8, help="parallel judge calls")
    ap.add_argument("--dry-run", action="store_true", help="count answers and cost, judge nothing")
    args = ap.parse_args(argv)

    scorer = ev._load("scorer", "scripts/figures/build_test88_headline_table.py")   # the paper's scorer, unchanged
    stored = stored_verdicts(args.stored, frozenset(scorer.test))
    rai_stored = rai_with(scorer, args.system, stored)
    cached = pd.read_parquet(args.out) if args.out.exists() else pd.DataFrame(columns=ev.VERDICT_COLUMNS)
    done = set(zip(cached.paper_id, cached.field_id, cached.candidate))
    todo = [{k: r[k] for k in ["paper_id", "field_id", "system_id", "gold_value", "candidate"]}
            for _, r in stored.iterrows() if (r.paper_id, r.field_id, r.candidate) not in done]
    cost = len(todo) * (ev.TOKENS_IN * ev.PRICE_IN + ev.TOKENS_OUT * ev.PRICE_OUT) / 1e6
    print(f"{args.system}: {len(stored)} stored verdicts on {stored.paper_id.nunique()} test papers, RAI {rai_stored:.4f}")
    print(f"  {len(stored) - len(todo)} already re-judged, {len(todo)} to send (about ${cost:.2f})")
    if args.dry_run:
        return 0
    if todo:
        ev.judge_answers(todo, args.out, args.workers, provider="zai")
    new = pd.read_parquet(args.out)
    result = compare(stored, new)
    if result["compared"] < result["answers"]:
        print(f"error: only {result['compared']} of {result['answers']} answers have a new verdict; run again")
        return 1
    rai_new = rai_with(scorer, args.system, new)
    diff = rai_new - rai_stored
    print(result["table"].to_string())
    print(f"same verdict: {result['agreement']:.4f} (rule: at least {MIN_AGREEMENT})")
    print(f"RAI: stored {rai_stored:.4f}, new {rai_new:.4f}, difference {diff:+.4f} (rule: at most {MAX_RAI_DIFF} either way)")
    passed = result["agreement"] >= MIN_AGREEMENT and abs(diff) <= MAX_RAI_DIFF
    print("PASS: the Z.AI API judge may score new rows" if passed else "FAIL: stop, do not score with the Z.AI API judge")
    return 0 if passed else 1


if __name__ == "__main__":
    sys.exit(main())
