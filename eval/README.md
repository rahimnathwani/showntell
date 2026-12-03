# Evaluation history

End-to-end runs of `scripts/eval.py` across `eval/prompts.json` (`eval/results/` is gitignored).

## Running and rescoring

```bash
uv run --with mlx-whisper python scripts/eval.py --models sonnet --runs all
uv run --with mlx-whisper python scripts/eval.py --rescore eval/results/<file>.json --data /tmp/showntell-eval-...
```

## Round-by-round summary

| Round | Runs | Model | Median link (s) | Stalls | Render errors | Issues (cum.) | Player issues | Cue acc | Missing/min | Cost | Notes |
|---|---|---|---|---|---|---|---|---|---|---|---|
| `20261015-235037` | 1 | sonnet | 2.24 | 0 | 0 | 0 | 0 | 100.0% | 0.86 | $0.11 | Smoke run |
| `20261016-011956` | 10 | sonnet | 3.14 | 131 | 0 | 0 | 0 | 91.0% | 0.34 | $1.41 | Baseline before start-first / opening-in-start |
| `20261016-014839` | 10 | sonnet | 0.84 | 4 | 0 | 0 | 0 | 97.2% | 1.22 | $1.34 | Start-first cut link latency and stalls |
| `20261016-021220` | 10 | sonnet | 0.97 | 2 | 0 | 0 | 0 | 100.0% | 0.00 | $1.50 | Launch criteria round |
| `20261016-021950` | 5 | opus | 0.56 | 0 | 0 | 0 | 0 | - | - | $2.04 | Gallery walkthroughs (`--no-asr`) |
| `20261016-081519` | 10 | sonnet | 1.25 | 0 | 0 | 0 | 0 | 98.4% | 0.00 | $1.40 | Zero-stall full 10-prompt pass |
| `20261016-114223` | 10 | sonnet | 2.31 | 3 | 0 | 0 | 0 | 97.4% | 0.06 | $1.53 | Post-polish 10-prompt check |
| `20261016-184824` | 10 | sonnet | 0.96 | 1 | 0 | 55 | 4 | - | - | $2.22 | Stricter layout/authoring checks enabled |
| `20261016-191710` | 10 | sonnet | 1.16 | 0 | 0 | 72 | 1 | - | - | $2.25 | Zero stalls with layout checks |
| `20261016-194941` | 10 | sonnet | 0.88 | 1 | 0 | 82 | 11 | - | - | $2.27 | Guide / check tuning |
| `20261016-230529` | 5 | sonnet | 0.80 | 2 | 0 | 11 | 3 | - | - | $1.08 | Newer kinds subset |
| `20261021-220409` | 6 | sonnet | 1.18 | 0 | 0 | 15 | 2 | - | - | $1.03 | Layout & look checks |
| `20261022-070725` | 6 | sonnet | 1.31 | 0 | 0 | 15 | 3 | - | - | $1.15 | Theme/look checks |
| `20261022-072519` | 6 | sonnet | 0.97 | 0 | 0 | 10 | 2 | - | - | $1.11 | Reduced plain runs |
| `20261022-232542` | 6 | sonnet | 1.75 | 0 | 0 | 22 | 0 | 96.5% | 0.00 | $1.14 | Zero player issues + ASR verified |
| `20261022-233739` | 6 | sonnet | 1.88 | 1 | 0 | 14 | 6 | 97.0% | 0.00 | $1.14 | Camera & cue polish |
| `20261026-215200` | 7 | sonnet | 1.76 | 3 | 0 | 34 | 5 | 97.9% | 0.00 | $1.32 | Expanded prompt suite |
| `20261028-091433` | 6 | sonnet | 0.78 | 2 | 0 | 15 | 4 | 95.0% | 0.00 | $1.16 | Zoom & quiz prompts |
| `20261028-092036` | 4 | sonnet | 0.67 | 0 | 0 | 13 | 5 | 98.3% | 0.00 | $0.92 | Focused 4-prompt pass |
| `20261028-150031` | 6 | sonnet | 0.45 | 4 | 0 | 35 | 8 | 99.3% | 0.00 | $1.30 | Decode & quiz checks |
| `20261030-142431` | 6 | sonnet | 0.62 | 2 | 0 | 7 | 7 | 98.5% | 0.00 | $1.26 | Guide simplification |
| `20261030-144438` | 6 | sonnet | 1.02 | 0 | 0 | 20 | 4 | 98.5% | 0.00 | $1.38 | Zero-stall 6-prompt pass |
| `20261112-211711` | 10 | sonnet | 0.52 | 2 | 0 | 108 | 10 | 98.5% | 0.00 | $2.53 | Full 10-prompt run with reladraw/layouts |
| `20261119-212311` | 8 | sonnet | 1.24 | 2 | 0 | 67 | 9 | 98.2% | 0.18 | $1.84 | Diagram/layout prompts (`dns`–`cdn`) |
| `20261119-233215` | 7 | sonnet | 0.47 | 0 | 0 | 56 | 1 | - | - | $1.45 | `memory`, `plot`, `trace`, and key-path cues |
