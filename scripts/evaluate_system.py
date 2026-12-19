"""Score your own extraction system on the CroissantMiner benchmark, with the paper's scorer and judge.

    python scripts/evaluate_system.py OUTPUTS --name my-system [--split test|dev] [--judge-provider openrouter|zai] [--dry-run]
    make evaluate OUTPUTS=path/to/outputs NAME=my-system

OUTPUTS holds one JSON file per benchmark paper, named <paper_id>.json (the ids are the PDF names in data/raw/;
`--list-papers` prints them). A file holds the 30 fields at the top level, under "extraction" (the format of
data/extractions/) or under "fields" (the file `croissantminer extract --fields` writes).

The 10 core fields are scored by rules. Each filled Responsible AI answer is scored by GLM-5 with the paper's judge
prompt and parsing (scripts/judge_rerun_test88.py, unchanged), served by Z.AI through OpenRouter (needs
OPENROUTER_API_KEY; about $0.0007 per answer, under $1 per system). The paper's runs used GLM-5 on DeepInfra, which
retired it on 10 September 2026, so every leaderboard row was judged again with this judge on 1 October 2026 (see
leaderboard/README.md). `--judge-provider zai` sends the same requests to GLM-5 on Z.AI's own API instead (needs
ZAI_API_KEY; same price); see docs/judge_zai_plan.md for the check it must pass before its scores count. A reply from
any other model or provider is refused, and the run stops at the first answer the judge fails on (after the judge
module's 3 tries): the verdicts so far are saved and nothing is scored. Verdicts are cached, so a re-run judges only
answers that have no verdict yet. The paper's scoring files are used unchanged: the system is added to them
only while this script runs. Results go to leaderboard/<name>/.
"""
from __future__ import annotations

import argparse
import importlib.util
import json
import os
import sys
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import date
from pathlib import Path

import pandas as pd

ROOT = Path(__file__).resolve().parents[1]
PRICE_IN, PRICE_OUT = 1.00, 3.20          # US$ per million tokens, GLM-5 at Z.AI on OpenRouter (1 October 2026)
TOKENS_IN, TOKENS_OUT = 533, 43           # mean tokens per answer with this judge (1 October 2026)
JUDGE_URL = "https://openrouter.ai/api/v1/chat/completions"
JUDGE_MODEL, JUDGE_PROVIDER = "z-ai/glm-5", "Z.AI"
JUDGE_REQUEST = {"model": JUDGE_MODEL, "reasoning": {"effort": "none"}, "usage": {"include": True},
                 "provider": {"order": ["z-ai"], "allow_fallbacks": False}}
JUDGE_NAME = "GLM-5 at Z.AI (OpenRouter)"             # as in the judge column of leaderboard/leaderboard.csv
JUDGE_DETAILS = "z-ai/glm-5 served by Z.AI via OpenRouter, reasoning off, the paper's v2-min prompt"
# The same judge on Z.AI's own API (https://docs.z.ai/api-reference/llm/chat-completion, read 19 December 2026).
# Price there: US$1.00 in and 3.20 out per million tokens (https://docs.z.ai/guides/overview/pricing, same date).
ZAI_URL = "https://api.z.ai/api/paas/v4/chat/completions"
ZAI_MODEL = "glm-5"
ZAI_REQUEST = {"model": ZAI_MODEL, "thinking": {"type": "disabled"}}
ZAI_NAME = "GLM-5 at Z.AI (Z.AI API)"
ZAI_DETAILS = "glm-5 on Z.AI's own API, thinking disabled, the paper's v2-min prompt"
VERDICT_COLUMNS = ["paper_id", "field_id", "system_id", "gold_value", "candidate", "score", "reason",
                   "input_tokens", "output_tokens"]


def _load(name: str, rel: str):
    spec = importlib.util.spec_from_file_location(name, ROOT / rel)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _fields(payload) -> dict:
    if isinstance(payload, dict):
        for key in ("extraction", "fields"):
            if isinstance(payload.get(key), dict):
                return payload[key]
        return payload
    return {}


def copy_outputs(src: Path, dst: Path, papers: frozenset, canonical: set) -> tuple[list[str], list[str]]:
    """Copy the outputs of the split's papers into the format the scorer reads ({"extraction": {...}})."""
    dst.mkdir(parents=True, exist_ok=True)
    found, bad = [], []
    for path in sorted(src.glob("*.json")):
        if path.stem not in papers:
            continue
        try:
            fields = _fields(json.loads(path.read_text(encoding="utf-8")))
        except (OSError, json.JSONDecodeError):
            bad.append(path.name)
            continue
        if not any(k in canonical or k.split(":")[-1] in canonical for k in fields):
            bad.append(path.name)
            continue
        (dst / path.name).write_text(json.dumps({"extraction": fields}, ensure_ascii=False, indent=1))
        found.append(path.stem)
    return found, bad


def answers_to_judge(scorer, sid: str, outdir: Path) -> list[dict]:
    """Filled Responsible AI answers whose gold value is not empty: the cells the judge scores."""
    cells = []
    for _, g in scorer.GOLD_TEST.iterrows():
        fid = g["field_id"]
        if fid not in scorer.LONG_TEXT_RAI_FIELDS or scorer.is_null_gold(g["gold_value"]):
            continue
        path = outdir / f"{g['paper_id']}.json"
        if not path.exists():
            continue
        ext = json.loads(path.read_text())["extraction"]
        cand = ext.get(fid, ext.get(fid.split(":")[-1]))
        if cand is None or not str(cand).strip():
            continue
        cells.append({"paper_id": g["paper_id"], "field_id": fid, "system_id": sid,
                      "gold_value": str(g["gold_value"]), "candidate": str(cand)})
    return cells


class _JudgeJson:
    """The judge module's json, sending its requests to GLM-5 at Z.AI and refusing replies from anything else.

    provider "openrouter": through OpenRouter, pinned to Z.AI. provider "zai": Z.AI's own API, which names its
    token limit max_tokens (same value) and switches reasoning off with thinking disabled.
    """

    def __init__(self, provider: str = "openrouter"):
        self.provider = provider

    def dumps(self, obj, *args, **kwargs):
        if isinstance(obj, dict) and "messages" in obj:
            # Z.AI's endpoint does not accept response_format; the prompt asks for JSON only and the parser copes.
            obj = {k: v for k, v in obj.items() if k != "response_format"}
            if self.provider == "zai":
                if "max_completion_tokens" in obj:
                    obj["max_tokens"] = obj.pop("max_completion_tokens")
                obj = {**obj, **ZAI_REQUEST}
            else:
                obj = {**obj, **JUDGE_REQUEST}
        return json.dumps(obj, *args, **kwargs)

    def load(self, fp, *args, **kwargs):
        reply = json.load(fp, *args, **kwargs)
        if self.provider == "zai":
            if reply.get("model") != ZAI_MODEL:
                raise ValueError(f"reply from {reply.get('model')}, not {ZAI_MODEL}")
        elif reply.get("model") != JUDGE_MODEL or reply.get("provider") != JUDGE_PROVIDER:
            raise ValueError(f"reply from {reply.get('model')} via {reply.get('provider')}, not {JUDGE_MODEL} via {JUDGE_PROVIDER}")
        return reply

    def __getattr__(self, name):
        return getattr(json, name)


def load_judge(provider: str = "openrouter"):
    """The paper's judge module, unchanged, with its requests sent to the chosen provider."""
    try:
        from dotenv import find_dotenv, load_dotenv
        load_dotenv(find_dotenv(usecwd=True)) or load_dotenv(ROOT / ".env")
    except ImportError:
        pass
    key_name, url = ("ZAI_API_KEY", ZAI_URL) if provider == "zai" else ("OPENROUTER_API_KEY", JUDGE_URL)
    if not os.environ.get(key_name):
        sys.exit(f"error: judging with --judge-provider {provider} needs {key_name}")
    os.environ.setdefault("DEEPINFRA_API_KEY", "unused")      # the judge module reads it when loaded
    judge = _load("judge_rerun_test88", "scripts/judge_rerun_test88.py")
    judge.URL, judge.API_KEY, judge.json = url, os.environ[key_name], _JudgeJson(provider)
    return judge


def judge_answers(todo: list[dict], cache: Path, workers: int, provider: str = "openrouter") -> pd.DataFrame:
    """Judge the answers, saving verdicts to the cache as they come. Stops the program at the first failed answer."""
    judge = load_judge(provider)
    done, failed = {}, None
    with ThreadPoolExecutor(max_workers=workers) as pool:
        futures = [pool.submit(judge.process_cell_v2min, cell) for cell in todo]
        for i, fut in enumerate(as_completed(futures), 1):
            done[fut] = fut.result()
            if done[fut]["score"] is None:
                failed = done[fut]
                for other in futures:
                    other.cancel()
                break
            if i % 100 == 0 or i == len(todo):
                print(f"  judged {i} of {len(todo)}", flush=True)
                _save(cache, pd.DataFrame(list(done.values())))
    if failed is not None:
        # Keep the answers that were already in flight: they are paid for.
        done.update({f: f.result() for f in futures if f not in done and f.done() and not f.cancelled()})
        _save(cache, pd.DataFrame(list(done.values())))
        sys.exit(f"error: the judge failed on {failed['paper_id']} {failed['field_id']}: {failed['reason']}\n"
                 f"Stopped; {sum(r['score'] is not None for r in done.values())} verdicts are saved in {cache}. "
                 "Nothing was scored. Run again to send only the answers without a verdict.")
    return pd.DataFrame(list(done.values()))


def _save(cache: Path, new: pd.DataFrame) -> None:
    old = pd.read_parquet(cache) if cache.exists() else pd.DataFrame(columns=VERDICT_COLUMNS)
    both = pd.concat([old, new[[c for c in VERDICT_COLUMNS if c in new.columns]]], ignore_index=True)
    both = both[both.score.notna()].drop_duplicates(subset=["paper_id", "field_id", "candidate"], keep="last")
    both.to_parquet(cache, index=False)


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    ap.add_argument("outputs", nargs="?", type=Path, help="folder with one <paper_id>.json per paper")
    ap.add_argument("--name", help="short name of your system, for example qwen3-8b-single-pass")
    ap.add_argument("--split", choices=["test", "dev"], default="test",
                    help="test (88 papers, the paper's results) or dev (14 papers, for tuning)")
    ap.add_argument("--out", type=Path, help="result folder (default: leaderboard/<name>)")
    ap.add_argument("--dry-run", action="store_true", help="count the answers to judge and the cost, judge nothing")
    ap.add_argument("--workers", type=int, default=8, help="parallel judge calls")
    ap.add_argument("--judge-provider", choices=["openrouter", "zai"], default="openrouter",
                    help="openrouter (GLM-5 at Z.AI through OpenRouter, the leaderboard's judge) or zai (GLM-5 on "
                         "Z.AI's own API; see docs/judge_zai_plan.md)")
    ap.add_argument("--list-papers", action="store_true", help="print the paper ids of the split and exit")
    args = ap.parse_args(argv)

    split = json.loads((ROOT / "data/agentic/dev_test_split.json").read_text())
    if args.list_papers:
        print("\n".join(sorted(split[args.split])))
        return 0
    if not args.outputs or not args.name:
        ap.error("give the outputs folder and --name")
    name = "".join(c if c.isalnum() or c in "-_." else "-" for c in args.name).strip("-")
    out = args.out or ROOT / "leaderboard" / name
    sid = f"leaderboard_{name}"

    scorer = _load("scorer", "scripts/figures/build_test88_headline_table.py")   # the paper's scorer, unchanged
    papers = frozenset(split[args.split])
    if args.split == "dev":                                   # the scorer reads these globals when it scores
        scorer.test = papers
        scorer.GOLD_TEST = scorer.GOLD[scorer.GOLD["paper_id"].isin(papers)]
    canonical = {f.split(":")[-1] for f in scorer.GOLD["field_id"].unique()}
    found, bad = copy_outputs(args.outputs, out / "outputs", papers, canonical)
    print(f"Scoring {name} on the {len(papers)} {args.split} papers with the paper's scorer")
    print(f"  outputs: {len(found)} of {len(papers)} papers" + (f"; unreadable or without fields: {', '.join(bad)}" if bad else ""))
    if not found:
        return 1
    scorer.STRATEGY_DIRS[sid] = out / "outputs"

    cache = out / "judge_verdicts.parquet"
    cells = answers_to_judge(scorer, sid, out / "outputs")
    cached = pd.read_parquet(cache) if cache.exists() else pd.DataFrame(columns=VERDICT_COLUMNS)
    done = set(zip(cached.paper_id, cached.field_id, cached.candidate))
    todo = [c for c in cells if (c["paper_id"], c["field_id"], c["candidate"]) not in done]
    cost = len(todo) * (TOKENS_IN * PRICE_IN + TOKENS_OUT * PRICE_OUT) / 1e6
    print(f"  judge:   {len(cells)} Responsible AI answers, {len(cells) - len(todo)} with a cached verdict, "
          f"{len(todo)} to judge (about ${cost:.2f})")
    if args.dry_run:
        return 0
    if todo:
        judge_answers(todo, cache, args.workers, args.judge_provider)
    verdicts = pd.read_parquet(cache) if cache.exists() else pd.DataFrame(columns=VERDICT_COLUMNS)
    keys = {(c["paper_id"], c["field_id"], c["candidate"]) for c in cells}
    verdicts = verdicts[[k in keys for k in zip(verdicts.paper_id, verdicts.field_id, verdicts.candidate)]]
    missing = len(cells) - len(verdicts)
    verdicts = verdicts.assign(system_id=sid)
    scorer.judges = pd.concat([scorer.judges, verdicts[["paper_id", "field_id", "system_id", "score"]]], ignore_index=True)

    scores = scorer.per_cell_scores_test88(sid)
    composite, lo, hi = scorer.bootstrap_ci(scores)
    per_field = scores.groupby("field_id")["score"].mean()
    core = per_field[per_field.index.isin(scorer.TIER1)].mean()
    rai = per_field[per_field.index.isin(scorer.LONG_TEXT_RAI_FIELDS)].mean()
    print(f"\n{name}   Core {core:.3f}   RAI {rai:.3f}   Composite {composite:.3f} [{lo:.3f}, {hi:.3f}]"
          f"   ({len(scores)} scored cells, {scores['paper_id'].nunique()} paper"
          f"{'' if scores['paper_id'].nunique() == 1 else 's'})")
    result = {"name": name, "split": args.split, "papers": len(found), "scored_cells": int(len(scores)),
              "core": float(core), "rai": float(rai), "composite": float(composite),
              "ci95": [float(lo), float(hi)], "unjudged_answers": int(missing),
              "judge": ZAI_NAME if args.judge_provider == "zai" else JUDGE_NAME,
              "judge_details": ZAI_DETAILS if args.judge_provider == "zai" else JUDGE_DETAILS,
              "scored_on": date.today().isoformat()}
    complete = len(found) == len(papers) and not missing
    if args.split == "test" and complete:
        board = pd.read_csv(ROOT / "leaderboard/leaderboard.csv")
        board = board[board.role == "ranked"]
        rank = 1 + int((board["composite"] > composite).sum())
        result["rank"] = rank
        print(f"Rank {rank} of {len(board) + 1} next to the {len(board)} ranked systems of leaderboard/leaderboard.csv")
    if missing:
        print(f"warning: {missing} answers have no verdict (the judge failed); they are left out of the score. "
              "Run again to retry them; a leaderboard entry needs all answers judged.")
    if len(found) < len(papers):
        print(f"warning: outputs for {len(papers) - len(found)} papers are missing; a leaderboard entry needs all of them.")
    (out / "scores.json").write_text(json.dumps(result, indent=2) + "\n")
    per_field.rename("score").to_csv(out / "per_field.csv")
    shown = out.relative_to(ROOT) if str(out.resolve()).startswith(str(ROOT)) else out
    print(f"Wrote {shown}/scores.json and per_field.csv")
    return 0 if complete else 1


if __name__ == "__main__":
    sys.exit(main())
