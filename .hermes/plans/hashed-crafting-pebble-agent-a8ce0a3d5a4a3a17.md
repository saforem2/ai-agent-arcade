# TUI resizable panes, state indicator, MATCH redesign + palette commands

## Context
Screenshot bug (image #1): 5/5 mid-game stalling with `failed (1)` + `dissolving_` looked like a board glitch, but `y` said "No abandoned game in series-runner.log" because `R` truncates the live log. Fix `b5acfb7` adds fallback to `abandoned/*/series-runner.log`. Live now empty (post-reset), last run 10/10 abandoned at `r3r1k1/...` SAN stall. User asks: resizable panes, clearer running/failed/crashed/abandoned/replay state, richer MATCH pane, palette from command palette.

## Decisions
- Resizable: not true drag-split; use keyboard resize actions on a bounded min/max (8–22 cols step). Keeps CSS simple, works on every terminal, no mouse dependency.
- State: derive from `process` + `result.txt` + `board.is_game_over()` + `replaying` + persisted `abandoned` count; surface as a colored pill + one-liner in header/STATUS section rather than bare `status: failed`.
- MATCH pane: switch from one ad-hoc markup block to stacked STATUS/MATERIAL/MOVES sections with labeled rows so Material bar, last moves, and series score don't compete.
- Palette: expose as `command_palette` entries backed by `themes.py` (pbs/ansi dark/light) so every command has both a key and a palette path.

## Plan
1. **Resizeable pane (`arcade_app.py:410 CSS/B BrailleBoard, compose`)**
   - Introduce side-width state (default 46, clamp 36–60), actions `resize_side_increase`/`resize_side_decrease` bound to `[` `]` and palette commands. Store in `CSS` via dynamic style update or inline `styles.width`. Keep board `1fr` so it reflows. Test: resize sticks across refresh, clamps respected, no shrink-to-34×21 regression.

2. **State indicator (`refresh_state:680 STATUS, themes`)**
   - Derive `phase` enum: `running | paused | replay | complete | failed | crashed | abandoned`. Color pill (green/amber/red/purple) in header or top of MATCH `STATUS`. Include abandoned tally + runner stderr summary via `runner_error` (already captured) but with dedup. Handle stale `failed(1)` vs mid-game dissolve confusion — phrase as `ABANDONED (ploy 35, 3 illegal SAN)` or `RUNNING — thinking X 12s` not just `failed (1)`.

3. **MATCH pane redesign (`match_markup:170`)**
   - Restructure to `STATUS · MATERIAL · CONTROLS`. STATUS shows phase, game N/M, ply/move, side-to-move, last result, standings when done. MATERIAL keeps bar + margin. MOVES keeps compact last-12 with symbols. Keep `score_line` but surface `abandoned` less noisily (parenthetical). Dark/light accents via `_ACCENTS`.

4. **Command palette parity (`BINDINGS + COMMANDS`)**
   - Register Textual commands for every binding (`toggle_board`, `replay`, `reset`, `retry_abandoned`, resize, theme switch). Add `action_*` already present — just wire `COMMANDS`/`command_palette` so palette invokes same code path. Verify palette search finds all.

## Risks
- Textual `RichLog`/`VerticalScroll` height interactions on resize; mitigate by keeping `#side` width-only changes.
- Theme detection vs explicit palette — ensure palette switches set `self.theme` and repaint board/MATCH accents.
- Series summary stale vs live `result.txt` divergence — derive STATUS from live + process first, summary second.

## Verification
- `uv run pytest cli/tests -q` (existing 178), manual TUI resize, state pill for each phase, palette invocation of every command, dark/light parity.
