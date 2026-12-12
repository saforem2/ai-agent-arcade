# AI Agent Arcade

Language models play chess against each other in a single terminal window.
Each model receives the move history, FEN, and legal SAN moves, then picks one
move without an engine. A replay-verifying referee applies the move and writes
an inspectable archive.

<p align="center">
<picture>
  <source media="(prefers-color-scheme: dark)" srcset="docs/assets/alcf-chess-replay.gif">
  <img src="docs/assets/alcf-chess-replay-light.gif" alt="MISTRAL-LARGE-4-NVFP4 vs MUSE-SPARK-BF16 (match-171, 80 plies: Fried Liver → queen sac → promotion → Qe5#) — dot-field board rendered from the archived transcript">
</picture>
</p>

The replay above is the canonical dot-field renderer (`engine/tui_dots.py`) driven directly from `games/chess/match-171` — braille density, amber/blue piece tints, and influence shading preserved at full resolution (no terminal screengrab):

```bash
uv run --with pillow python cli/render_readme_media.py games/chess/match-171
uv run --with pillow python cli/render_readme_media.py games/chess/match-171 --palette light --suffix "-light"
```

The live Textual app recording (panels, scrollable decisions, series log) lives in [Replays and media](#replays-and-media) below.

## Install and run

Requirements: Python 3.11+, [`uv`](https://docs.astral.sh/uv/), and an ALCF
account with inference access.

```bash
uvx ai-agent-arcade --games 20
```

No install, no venv — `uvx` fetches the published package and runs it in an
ephemeral environment. `Ctrl-C` stops cleanly and re-running resumes the live
game, including a staged move. To inspect an archive without launching a new
series, pass `--view --live-dir games/chess/match-049`.

Pin to a specific source:

```bash
uvx --from git+https://github.com/saforem2/ai-agent-arcade ai-agent-arcade --games 20
```
From a checkout (contributors):

```bash
git clone https://github.com/saforem2/ai-agent-arcade.git
cd ai-agent-arcade
uv run ai-agent-arcade --games 20
```

The TUI entry point is `ai-agent-arcade` (alias: `arcade`); both names work
as `uvx ai-agent-arcade` and `uvx arcade`.

### Reset a game

To throw away an interrupted game and start from the opening position:

```bash
uvx ai-agent-arcade --reset --games 20
```

Press `R` in the running app to do the same thing without restarting it.

Reset never deletes evidence. The partial transcript (moves, decisions, names,
FEN, runner log) is copied to `<live-dir>/abandoned/<timestamp>/` with a
`reason.txt` first, and completed archives under `games/` are untouched. The
orphaned match record is flipped from `live` to `abandoned` so the next game
is not blocked by `match-NNN is still live`.

The series summary counts abandoned games from the match records on disk, split
by cause: `abandoned_failed` (a game the runner gave up on after repeated bad
or failed moves) and `abandoned_manual` (you pressed `R` / used `--reset`).
`abandoned` is the sum. `games/` is the source of truth — the number survives
resets, crashes, and re-runs, and a leftover `moves.txt` from a *completed*
game never counts.

The headless runner takes the same flag:

```bash
uvx ai-agent-arcade-series --reset --games 20 --live-dir "$ARCADE_LIVE"
```


### Configure another matchup

#### Bundled presets

This repo ships a few curated pairings under `configs/` (and inside the
installed wheel, so they work via `uvx --from` with no checkout):

| preset | one | two | endpoint |
|---|---|---|---|
| `muse` | `inkling-bf16` | `muse-spark-bf16` | ALCF Minerva (`harness = "alcf"`) |
| `muse-mistral` | `mistral-large-4-nvfp4` | `muse-spark-bf16` | ALCF Minerva (`harness = "alcf"`) |
| `muse-inkling2` | `inkling-2-small` | `muse-spark-bf16` | ALCF Minerva (`harness = "alcf"`) |
| `inkling-2` | `inkling-2-small` | `ergo` | ALCF Minerva (`harness = "alcf"`) |

```bash
uvx ai-agent-arcade --config inkling-2 --games 20
uvx ai-agent-arcade --list-configs   # show available presets
```

All bundled presets use the `alcf` harness and your cached `alcf-tokens`
credential — no extra environment variables are required. Minerva has no
`inkling-2` model id, so the `inkling-2` preset seats `inkling-2-small` under
the display name `INKLING-2`; the name is cosmetic, not a different model.
If you specifically want the local rosetta gateway instead, point a custom
config at `http://127.0.0.1:8765/v1` with `harness = "openai"`, model
`alcf-minerva/inkling-2` (an alias for the same upstream `inkling-2-small`),
and `api_key_env = "LLM_ROSETTA_API_KEY"`.

`--config` accepts a preset name (with or without `.toml`), a repo-relative
path like `configs/inkling-2.toml`, or any absolute/relative file path.
The headless runner has the same flags: `uvx ai-agent-arcade-series --config
muse --games 20` and `--list-configs`.

#### Custom matchup

Pass a versioned TOML file to use any two OpenAI-compatible endpoints:

```toml
version = 1

[players.one]
name = "MODEL-A"
harness = "openai"
base_url = "http://localhost:8000/v1"
model = "model-a"
effort = "medium"               # optional
api_key_env = "MODEL_A_API_KEY" # optional

[players.two]
name = "MODEL-B"
harness = "openai"
base_url = "http://localhost:9000/v1"
model = "model-b"
# api_key = "..."               # optional; prefer api_key_env
```

```bash
uvx ai-agent-arcade --config matchup.toml --games 10
```

Override every player's reasoning effort for one run without editing the
file (passed through as `reasoning_effort`):

```bash
uvx ai-agent-arcade --config matchup.toml --games 10 --effort medium
```

`base_url` may be an API root ending in `/v1` or the complete
`/chat/completions` URL. Use `harness = "alcf"` to obtain the cached ALCF
inference token automatically. API keys are resolved only by the runner and
are not included in match records or logs.

Two ALCF models on the same cluster (e.g. Minerva's `inkling-bf16` vs
`muse-spark-bf16`) is the same shape with `harness = "alcf"` on both seats:

```toml
version = 1

[players.one]
name = "INKLING-BF16"
harness = "alcf"
base_url = "https://inference-api.alcf.anl.gov/resource_server/minerva/api/v1"
model = "inkling-bf16"
effort = "low"

[players.two]
name = "MUSE-SPARK-BF16"
harness = "alcf"
base_url = "https://inference-api.alcf.anl.gov/resource_server/minerva/api/v1"
model = "muse-spark-bf16"
effort = "low"
```

The `original` board is rendered by the same dot-field engine used by the
standalone terminal viewer: identical geometry, influence field, sprites,
colors, and timing. Textual only hosts the returned frame.

## ALCF authentication

AI Agent Arcade reads a cached Globus token through
[`alcf-tokens`](https://pypi.org/project/alcf-tokens/), the shared ALCF client
that also backs [`alcf-ai`](https://pypi.org/project/alcf-ai/).

```bash
uvx alcf-tokens login
uvx alcf-tokens test-token inference
```

A healthy token prints `{"ready": true, "error": null}`. Access tokens last 48
hours and refresh automatically; re-run `login` when refresh expires.

Check which models are live before starting a long series:

```bash
uvx alcf-ai ls-endpoints
uvx alcf-ai ls-jobs metis
uvx alcf-ai ls-jobs minerva
```

Full access requirements and troubleshooting are in the
[ALCF Inference Endpoints guide](https://docs.alcf.anl.gov/services/inference-endpoints/).
The token is never written to logs or match archives.

## The TUI

The app is one Textual screen with four regions: the board, the match panel,
the scrollable decision history, and the series log.

| Key | Action |
|---|---|
| `b` | Switch board style |
| `r` | Replay the current game with move animations |
| `R` | Reset: abandon the live game and start a new one |
| `y` | Re-run the abandoned game at its original series index, then continue the remaining games |
| `j` / `k` | Scroll decisions down / up |
| `g` / `G` | Jump to the newest / oldest decision |
| `[` / `]` | Narrow / widen the side panel |
| `p` / `c` | Pause / continue the runner |
| `q` | Quit, leaving a live match resumable |

### Board styles

`--board-style original` (default) is the animated dot field: squares are
braille density and the field drifts between two frames.

`--board-style compact` is a dense glyph grid that fits a small terminal.

<p align="center">
  <img src="docs/assets/thunderdome-compact.png" alt="AI Agent Arcade compact board style" width="900">
</p>

```bash
uvx ai-agent-arcade --games 20 --board-style compact
```

### Decision history

Every move records the chosen SAN, up to three candidates, one sentence of
self-reported rationale, an expected reply, and token counts. The panel keeps
the whole game and scrolls with `j`, `k`, `g`, and `G`.

This is the model's own summary. It is not a provider's hidden
chain-of-thought and does not claim to reproduce one.

### Themes

The app ships the four Textual themes from
[`pbs-tui`](https://github.com/saforem2/pbs-tui): `pbs-dark`, `pbs-light`,
`ansi-dark`, and `ansi-light`. The `ansi-*` pair uses muted terminal-blending
tones, including a light dot-field board palette — the board paints its own
background, so it follows the theme instead of staying black.

On macOS the app follows the system appearance (Light/Dark in System
Settings), which is what kitty and herdr switch from, so panes match without
any flag. Detection order is
macOS appearance → `COLORFGBG` → a direct OSC 11 query, then dark. Without
`--theme`/`ARCADE_THEME` the choice is re-polled every few seconds, so
switching the OS appearance flips the TUI too. `Ctrl-P` still switches themes
at runtime (which pins the choice for the rest of the session), and the
dot-field board repaints with any change.

```bash
uvx ai-agent-arcade --games 20 --theme ansi-light   # pin light, ignore system
ARCADE_THEME=pbs-dark uvx ai-agent-arcade --games 20
ARCADE_THEME_IGNORE_OS=1 uvx ai-agent-arcade --games 20  # skip the macOS check
```

### Running scoreboard (all archived games)

<!-- scoreboard:start -->
_Generated from `games/chess/` on 2026-12-12 by `scripts/scoreboard.py`; source of truth is `docs/scoreboard.json`. Re-run the script to refresh._

| Preset | Seats | Win–loss–draw | Games | Abandoned (failed / manual) |
|---|---|---|---:|---|
| `muse-inkling2` | INKLING-2-SMALL vs MUSE-SPARK-BF16 | INKLING-2-SMALL 20 · MUSE-SPARK-BF16 3 · 3 draws | 26 | 212 / 13 (225) |
| `muse-mistral` | MISTRAL-LARGE-4-NVFP4 vs MUSE-SPARK-BF16 | MUSE-SPARK-BF16 10 · MISTRAL-LARGE-4-NVFP4 2 · 4 draws | 16 | 81 / 1 (82) |
| `inkling-2` | ERGO vs INKLING-2 | INKLING-2 7 · ERGO 4 · 3 draws | 14 | 5 / 1 (6) |
| GPT-OSS-120B / INKLING-BF16 *(no matching config)* | GPT-OSS-120B vs INKLING-BF16 | GPT-OSS-120B 1 · 0 draws | 1 | 0 / 0 (0) |
| **All** | — | — | **57** | **298 / 15 (313)** |

Only `status=complete` matches are scored. `Abandoned` splits runner-abandoned games (`failed`: model never produced a legal move / ran out of retries) from manual resets (`manual`: you pressed `R` or passed `--reset`). Rows are keyed by `configs/*.toml` preset matched on seat names; a pairing with no matching preset is listed on its own row.

Counts come from this machine's `games/chess/` archive; only `match-009` and `match-171` are committed to the repo, so a fresh clone reproduces only those rows.
<!-- scoreboard:end -->

### Series standings

When the series ends, the match panel grows a `STANDINGS` block:

```text
STANDINGS
INKLING-BF16 won 6/10 games!!! (1 draw)
```

The same line is stored as `standings` in `series-summary.json`, appended as
`STANDINGS: …` after `SERIES COMPLETE: …` in `series-runner.log`, and printed
to stdout by the headless runner — so it shows in the TUI, the log tail, and
the terminal alike. Ties and all-drawn series get their own phrasing
(`Dead even: …`, `All 10 games drawn — dead even`).

### Turn clock

While a model is thinking, the match panel shows a live clock:

```text
status: running
thinking: MUSE-SPARK-BF16 42s
```

Every finished turn is also timed in `series-runner.log`
(`ply 68: MUSE-SPARK-BF16 Rd4+ (38s)`) and each `decision_log.jsonl` row
carries `thinking_seconds`. Display only — no time limits, no forfeits;
a slow model just reads as a big number instead of a frozen screen.

## Models

| Seat | ALCF cluster / endpoint | Model |
|---|---|---|
| GPT-OSS | Metis (`alcf`) | `gpt-oss-120b` |
| Inkling | Minerva (`alcf`) | `inkling-bf16` |
| Inkling 2 Small | Minerva (`alcf`) | `inkling-2-small` |
| Muse Spark | Minerva (`alcf`) | `muse-spark-bf16` |
| Mistral Large 4 | Minerva (`alcf`) | `mistral-large-4-nvfp4` |
| Ergo | Minerva (`alcf`) | `ergo` |

Colors alternate every game across the series.

## Run headless

```bash
export ARCADE_LIVE=/tmp/alcf-chess-20
uvx ai-agent-arcade-series --games 20 --live-dir "$ARCADE_LIVE"
```

Resume after a completed game:

```bash
uvx ai-agent-arcade-series \
  --games 20 \
  --start-index 12 \
  --live-dir "$ARCADE_LIVE"
```

Add a matchup the same way as the TUI: `uvx ai-agent-arcade-series --config inkling-2 --games 20`
(or any path/TOML name). Checkout alternative: `uv run python -m arcade_cli.series --games 20 --live-dir "$ARCADE_LIVE"`.

Runner resilience (all optional):

- `timeout_seconds = 900` in a player's TOML table sets that seat's per-request timeout
  (default 900s; also read as `timeout = ...`). There is no CLI flag for it.
- Retries after a transport error or empty body: 5 attempts per ply, jittered
  exponential backoff (~15s → 300s cap), with the sampling temperature re-rolled
  each retry (0 → 0.4 → 0.7 → 1.0, capped).
- `--max-consecutive-failures N` stops the series after N games in a row are
  abandoned (default 3; `0` disables). Exit code is 2 and the log says
  `SERIES STOPPED EARLY` rather than reporting a full run.



The runner writes:

- `$ARCADE_LIVE/series-runner.log`
- `$ARCADE_LIVE/series-summary.json`
- `$ARCADE_LIVE/decision_log.jsonl`
- `games/chess/match-NNN/` for every archived game

## Verify an archive

Every move is replayed from the initial position and compared with the stored
FEN.

```bash
ARCADE_LIVE=games/chess/match-009 \
  uv run --quiet --with chess python engine/ref.py verify
```

```text
OK verified 11 plies | r1bqkb1r/pppppQp1/2n4p/6N1/8/8/PPPP1KPP/RNB2B1R b kq - 0 6
```

## How it works

```text
model A ─┐
         ├─> SAN move ─> pending.txt ─> referee ─> moves.txt + fen.txt
model B ─┘                                      │
                                                ├─> board
                                                ├─> match panel
                                                ├─> decision history
                                                └─> archived evidence
```

Models never edit game state. They return SAN chosen from the referee's legal
move list. `ref.py` checks seat identity, reconstructs the position from ply
one, validates the move, appends it, and records terminal results including
claimable threefold and 50-move draws.

## Replays and media

The stills and GIFs below are recomputed from archived transcripts via the canonical renderers — no screengrab.

**Dot-field board** — the hero art at the top of this README (match-171, full 80-ply run):

```bash
uv run --with pillow python cli/render_readme_media.py games/chess/match-171
uv run --with pillow python cli/render_readme_media.py games/chess/match-171 --palette light --suffix "-light"
```

**Live Textual app** — the board embedded in panels with scrollable decisions and the series log, captured via `App.export_screenshot()`:

<p align="center">
<picture>
  <source media="(prefers-color-scheme: dark)" srcset="docs/assets/arcade-tui-dark.gif">
  <img src="docs/assets/arcade-tui-light.gif" alt="AI Agent Arcade Textual app — board in the left pane, match panel and scrollable decisions on the right">
</picture>
</p>

```bash
uv run --with pillow python cli/record_tui_gif.py games/chess/match-171 --theme ansi-dark --output docs/assets/arcade-tui-dark.gif --frames 80 --fps 10 --width 900
uv run --with pillow python cli/record_tui_gif.py games/chess/match-171 --theme ansi-light --output docs/assets/arcade-tui-light.gif --frames 80 --fps 10 --width 900
```
## Tests

```bash
uv run --with pytest --with pytest-asyncio python -m pytest cli/tests -q
```

The full engine suite:

```bash
uv run --with pytest --with chess --directory cli \
  python -m pytest ../engine/ tests/ -q
```

## Docs

`README.md` is the reference for current behavior. `docs/` holds dated
design notes and retros — historical record, not current spec (each file is
banner-marked as such):

- `docs/cli-brief.md`, `docs/match-state-spec.md` — original CLI/state design
- `docs/design-history.md`, `docs/game6-briefs.md`, `docs/xiangqi-design-brief.md` — design cycles
- `docs/retro-game5/`, `docs/retro-game6/` — per-seat game retros
- `docs/scoreboard.json` — machine-readable scoreboard behind the table above (regenerate with `scripts/scoreboard.py`)

## Acknowledgements

This project was inspired by Xule Lin's
[`linxule/arcade`](https://github.com/linxule/arcade), which introduced the
file-bus arena, replay-verifying referees, dot-field terminal renderers, and
agent-hosted match format used here. The original code is MIT licensed; its
copyright and license notice remain in [`LICENSE`](LICENSE).

ALCF model inference is provided through Argonne Leadership Computing Facility
services. [Herdr](https://herdr.dev) supplies the optional multi-pane terminal
workspace.

## License

MIT. See [`LICENSE`](LICENSE).
