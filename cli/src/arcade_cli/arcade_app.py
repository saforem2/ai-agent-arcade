from __future__ import annotations

import json
import importlib.util
import os
import re
import signal
import subprocess
import sys
import time
from dataclasses import dataclass
from pathlib import Path

import chess
from textual.app import App, ComposeResult
from textual.containers import Horizontal, Vertical, VerticalScroll
from textual.widgets import Header, Static, TabbedContent, TabPane
from rich.text import Text

from . import main as arcade
from . import series
from . import themes

ROOT = series.resolve_root()
ENGINE = ROOT / "engine"
DEFAULT_LIVE = Path(os.environ.get("ARCADE_LIVE", ".ai-agent-arcade/live"))
_SIDE_MIN, _SIDE_MAX, _SIDE_STEP = 36, 64, 46


def load_dot_renderer():
    path = ENGINE / "tui_dots.py"
    spec = importlib.util.spec_from_file_location("arcade_dot_renderer", path)
    if spec is None or spec.loader is None:
        raise RuntimeError(f"cannot load dot renderer from {path}")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def original_board_frame(renderer, board, moves, white, black, cols, rows, now=None, fly=None):
    renderer.move_list = list(moves)
    ansi = renderer.render(
        board, fly=fly, terminal_size=(cols, rows), now=now, output=False,
        names_override=(white, black), interactive=False, embedded=True,
    )
    return renderer.strip_terminal_controls(ansi)


@dataclass(frozen=True)
class Snapshot:
    game: int
    games: int
    white: str
    black: str
    ply: int
    board: chess.Board
    rationale: dict | None
    score: str
    status: str
    phase: str  # running|paused|thinking|replay|complete|abandoned|failed


_PHASE_DOT = {"running": "●", "thinking": "◐", "paused": "‖", "replay": "▶", "complete": "✓", "abandoned": "✕", "failed": "✕", "crashed": "⚠"}


def _derive_phase(*, paused, replaying, board, result_text, runner_rc, thinking, abandoned_count) -> str:
    if replaying:
        return "replay"
    if paused:
        return "paused"
    if runner_rc is not None and runner_rc != 0:
        return "failed" if abandoned_count else "crashed"
    if result_text:
        return "complete" if board.is_game_over(claim_draw=True) else "abandoned"
    if board.is_game_over(claim_draw=True):
        return "complete"
    if thinking is not None:
        return "thinking"
    if abandoned_count:
        return "abandoned"
    return "running"


def read_text(path: Path, default: str = "") -> str:
    try:
        return path.read_text()
    except OSError:
        return default


def board_from_live(live: Path) -> tuple[chess.Board, list[str]]:
    board = chess.Board()
    moves = read_text(live / "moves.txt").split()
    for san in moves:
        board.push_san(san)
    return board, moves


def decision_history(live: Path) -> list[dict]:
    rows = []
    for line in read_text(live / "decision_log.jsonl").splitlines():
        if not line.strip():
            continue
        try:
            rows.append(json.loads(line))
        except json.JSONDecodeError:
            continue
    return rows


def latest_rationale(live: Path) -> dict | None:
    rows = decision_history(live)
    return rows[-1] if rows else None


def read_thinking(live: Path, now: float | None = None) -> tuple[str, int] | None:
    """(player, elapsed seconds) while a model is thinking, else None.

    Written by ``series.ask`` as ``<NAME> <unix start>`` and removed when
    the move lands, so a present file means a turn is in flight. ``now``
    is injectable for tests.
    """
    parts = read_text(live / "thinking.txt").split()
    if len(parts) != 2:
        return None
    try:
        elapsed = int((time.time() if now is None else now) - float(parts[1]))
    except ValueError:
        return None
    if elapsed < 0:
        return None
    return parts[0], elapsed


def decision_markup(rows: list[dict], dark: bool = True) -> str:
    accent = _ACCENTS[dark]
    if not rows:
        return f"[bold {accent['cyan']}]DECISIONS[/]\nWaiting for the first move rationale…"
    blocks = [f"[bold {accent['cyan']}]DECISIONS[/]  [{accent['muted']}]newest last · j/k scroll · g newest[/]"]
    for row in rows:
        candidates = ", ".join(row.get("candidate_moves", [])) or "—"
        blocks.append(
            f"\n[{accent['muted']}]ply {row.get('ply')}[/] [bold]{row.get('player')}[/]"
            f"\nmove: [bold {accent['pale']}]{row.get('move')}[/]"
            f"\ncandidates: {candidates}"
            f"\n{row.get('rationale') or 'No rationale supplied.'}"
            f"\n[{accent['muted']}]expected {row.get('expected_reply') or '—'} ·"
            f" reasoning tokens {row.get('reasoning_tokens', '—')}[/]"
        )
    return "\n".join(blocks)


def score_line(live: Path, white: str, black: str, summary: dict | None = None) -> str:
    if summary and summary.get("games_complete") is not None:
        wins = summary.get("wins") or {}
        base = f"{wins.get(white, 0)}–{wins.get(black, 0)} · {summary.get('draws', 0)} draws · {summary['games_complete']} complete"
        abandoned = summary.get("abandoned", 0) or summary.get("failures", 0)
        if abandoned:
            failed = summary.get("abandoned_failed")
            base += f" · {abandoned} abandoned"
            if failed:
                base += f" ({failed} failed)"
        return base
    rows = arcade.parse_results(read_text(live / "results.txt"))
    wins_white, wins_black, draws, games = arcade.head_to_head(rows, white, black)
    return f"{wins_white}–{wins_black} · {draws} draws · {games} complete"


PIECE_VALUE = {
    chess.PAWN: 1, chess.KNIGHT: 3, chess.BISHOP: 3,
    chess.ROOK: 5, chess.QUEEN: 9, chess.KING: 0,
}

# Phase pill colors per background. The pill names a transient state, so it
# shares the panel's light/dark accent system rather than raw ANSI names
# ("bold cyan" on a near-white terminal is unreadable).
_PHASE_STYLE = {
    True: {
        "running": "bold #5FAF5F",
        "thinking": "bold #78d2eb",
        "paused": "bold #D7AF5F",
        "replay": "bold #AF87D7",
        "complete": "bold #E6EEF8",
        "abandoned": "bold #FF7A7A",
        "failed": "bold #FF7A7A",
        "crashed": "bold #FF7A7A",
    },
    False: {
        "running": "bold #16713A",
        "thinking": "bold #1F5BA5",
        "paused": "bold #8A5A00",
        "replay": "bold #5F00AF",
        "complete": "bold #303030",
        "abandoned": "bold #B91C1C",
        "failed": "bold #B91C1C",
        "crashed": "bold #B91C1C",
    },
}

# Content accents per background: the historical cyan/amber palette is kept
# for dark terminals; light terminals get darker variants so the MATCH and
# DECISIONS panels stay readable on near-white surfaces.
_ACCENTS = {
    True: {
        "cyan": "#78d2eb",
        "amber": "#f0a046",
        "muted": "#697386",
        "pale": "#d9f4ff",
        "slate": "#8a93a6",
    },
    False: {
        "cyan": "#1F5BA5",
        "amber": "#B45309",
        "muted": "#5b6478",
        "pale": "#0b3d66",
        "slate": "#526079",
    },
}


def _material_text(board, white, black, dark=True):
    accent = _ACCENTS[dark]
    material = sum(
        PIECE_VALUE[piece.piece_type] * (1 if piece.color else -1)
        for piece in board.piece_map().values()
    )
    if not material:
        return f"[{accent['muted']}]level  ··············[/]"
    leader = white if material > 0 else black
    hue = accent["cyan"] if material > 0 else accent["amber"]
    margin = abs(material)
    filled = max(1, min(14, round(margin / 15 * 14)))
    return (
        f"[{hue}]{leader}[/] [bold]+{margin}[/]\n"
        f"[{hue}]{'█' * filled}[/][#4d5668]{'·' * (14 - filled)}[/]\n"
        f"[{accent['muted']}]ahead by {margin} point{'s' if margin != 1 else ''}[/]"
    )


def match_markup(board, moves, white, black, game, games, score, status,
                 standings=None, dark=True, thinking=None, *, phase=None):
    """MATCH panel: header with phase pill, material bar, and last moves."""
    accent = _ACCENTS[dark]
    replay = chess.Board()
    rows = []
    for index, san in enumerate(moves):
        try:
            move = replay.parse_san(san)
        except ValueError:
            break
        piece = replay.piece_at(move.from_square)
        capture = replay.is_capture(move)
        replay.push(move)
        mark = "#" if replay.is_checkmate() else "+" if replay.is_check() else ""
        if capture:
            mark = "×" + mark
        name = white if index % 2 == 0 else black
        hue = accent["cyan"] if index % 2 == 0 else accent["amber"]
        rows.append(
            f"[{accent['muted']}]{index // 2 + 1:>3}.[/] [{hue}]{name[:6]:<6}[/] "
            f"{piece.symbol().upper() if piece else '?'} "
            f"[{accent['slate']}]{chess.square_name(move.from_square)}→{chess.square_name(move.to_square)}[/] {mark}"
        )

    material_text = _material_text(board, white, black, dark)

    if board.is_checkmate():
        winner = black if board.turn else white
        state = f"[bold {accent['amber']}]checkmate — {winner} wins[/]"
    elif board.is_game_over(claim_draw=True):
        state = f"[{accent['slate']}]game over — {board.outcome(claim_draw=True).termination.name.lower().replace('_', ' ')}[/]"
    else:
        turn = white if board.turn else black
        state = f"{turn} to move" + (" — CHECK" if board.is_check() else "")

    moves_text = "\n".join(reversed(rows)) if rows else f"[{accent['muted']}]no moves yet[/]"
    effective = phase if phase is not None else status
    style = _PHASE_STYLE[dark].get(effective, "bold")
    dot = _PHASE_DOT.get(effective, "●")
    pill = f"[{style}]{dot} {effective.upper()}[/]"
    panel = (
        f"[bold {accent['cyan']}]MATCH[/]  {pill}\n"
        f"Game {game}/{games} · ply {len(rows)} · move {(len(rows) + 1) // 2}\n"
        f"{white} vs {black}\n{score}\n{state}"
    )
    if thinking is not None:
        name, seconds = thinking
        panel += f"\nthinking: {name} {seconds}s"
    panel += (
        f"\n\n[bold {accent['slate']}]MATERIAL[/]\n{material_text}\n\n"
        f"[bold {accent['slate']}]MOVES[/]\n{moves_text}"
    )
    if standings:
        panel += f"\n\n[bold {accent['cyan']}]STANDINGS[/]\n{standings}"
    return panel


class BrailleBoard(Static):
    """Board widget with an original dot-field style and a compact glyph style."""

    GLYPHS = {1: "●", 2: "◆", 3: "▲", 4: "■", 5: "✦", 6: "♚"}
    SPRITES = {
        1: ("  ██  ", " ████ ", "  ██  ", " ████ ", "██████"),
        2: ("  ███ ", " █████", "██ ███", "   ███", " █████"),
        3: ("  ██  ", " ████ ", " ██ █ ", " ████ ", "██████"),
        4: ("██  ██", "██████", " ████ ", " ████ ", "██████"),
        5: ("█ ██ █", "██████", " ████ ", "  ██  ", "██████"),
        6: ("  ██  ", "██████", "  ██  ", " ████ ", "██████"),
    }
    DOT_BITS = ((0x01, 0x02, 0x04, 0x40), (0x08, 0x10, 0x20, 0x80))

    def __init__(self, style: str = "original", **kwargs):
        super().__init__(**kwargs)
        self.phase = 0
        self.style_name = style
        self.board = chess.Board()
        self.white = "WHITE"
        self.black = "BLACK"
        self.moves = []
        self.renderer = load_dot_renderer()
        self.dark = True
        self.fly_animation = None
        self.replay_moves = []
        self.replay_index = 0
        self.replay_next = 0.0
        # Recording hook: when set, the widget reads this instead of the wall
        # clock so an exporter can advance animation one frame at a time.
        self.clock = None

    def _now(self) -> float:
        return self.clock() if self.clock else time.monotonic()

    def on_mount(self) -> None:
        self.set_interval(0.05, self._auto_tick)

    def _auto_tick(self) -> None:
        """Wall-clock animation. A recorder that installs ``clock`` owns the
        cadence itself, so the timer must not advance frames behind its back."""
        if self.clock is None:
            self.tick_frame()

    def tick_frame(self) -> None:
        if self.style_name == "original":
            now = self._now()
            if self.replay_moves and not self.fly_animation and now >= self.replay_next:
                if self.replay_index >= len(self.replay_moves):
                    self.replay_moves = []
                else:
                    before = chess.Board()
                    for san in self.replay_moves[:self.replay_index]:
                        before.push_san(san)
                    move = before.parse_san(self.replay_moves[self.replay_index])
                    after = before.copy(stack=False)
                    after.push(move)
                    self.fly_animation = (now, move, before)
                    self.replay_index += 1
                    self.board = after
                    self.moves = self.replay_moves[:self.replay_index]
                    self.replay_next = now + 0.7
            if self.fly_animation and now - self.fly_animation[0] >= 0.5:
                self.renderer.last_pair = (
                    self.fly_animation[1].from_square,
                    self.fly_animation[1].to_square,
                )
                self.fly_animation = None
            self._paint()

    def start_replay(self) -> None:
        if not self.moves:
            return
        self.replay_moves = list(self.moves)
        self.replay_index = 0
        self.replay_next = 0.0
        self.fly_animation = None
        self.board = chess.Board()
        self.moves = []

    def set_style(self, style: str) -> None:
        self.style_name = style
        self._paint()

    def update_position(self, board: chess.Board, white: str, black: str, moves=None) -> None:
        if self.replay_moves:
            return
        new_moves = list(moves or [])
        if len(new_moves) == len(self.moves) + 1 and new_moves[:-1] == self.moves:
            before = chess.Board()
            for san in self.moves:
                before.push_san(san)
            move = before.parse_san(new_moves[-1])
            self.fly_animation = (self._now(), move, before)
        self.board = board.copy(stack=False)
        self.white = white
        self.black = black
        self.moves = new_moves
        self._paint()

    def _paint(self) -> None:
        # The dot renderer paints its own RGB background, so the palette has
        # to follow the terminal theme explicitly — CSS can't reach in here.
        want = "dark" if self.dark else "light"
        if getattr(self.renderer, "_palette", "dark") != want:
            self.renderer.set_palette(want)
        if self.style_name == "compact":
            self._paint_compact()
            return
        self._paint_original()

    def _paint_original(self) -> None:
        cols = max(29, self.size.width or 80)
        rows = max(19, self.size.height or 40)
        now = self._now()
        board, fly = self.board, None
        if self.fly_animation:
            started, move, before = self.fly_animation
            elapsed = min(1.0, (now - started) / 0.5)
            smooth = elapsed * elapsed * (3 - 2 * elapsed)
            x0 = chess.square_file(move.from_square) * self.renderer.SQW
            y0 = (7 - chess.square_rank(move.from_square)) * self.renderer.SQH
            x1 = chess.square_file(move.to_square) * self.renderer.SQW
            y1 = (7 - chess.square_rank(move.to_square)) * self.renderer.SQH
            fly = (
                before.piece_at(move.from_square),
                x0 + (x1 - x0) * smooth,
                y0 + (y1 - y0) * smooth,
                move.from_square,
            )
            board = before
        super().update(original_board_frame(
            self.renderer, board, self.moves, self.white, self.black,
            cols=cols, rows=rows, now=now, fly=fly,
        ))

    def _paint_compact(self) -> None:
        if self.dark:
            black, white, dim, faint = "#f0a046", "#d9f4ff", "#697386", "#33485f"
        else:
            black, white, dim, faint = "#B45309", "#0b3d66", "#5b6478", "#b9c2cf"
        text = Text(justify="center")
        text.append(f"{self.black}\n\n", style=f"bold {black}")
        for rank in range(7, -1, -1):
            text.append(f"{rank + 1}  ", style=dim)
            for file in range(8):
                square = chess.square(file, rank)
                piece = self.board.piece_at(square)
                if piece:
                    glyph = self.GLYPHS[piece.piece_type]
                    style = f"bold {white}" if piece.color else f"bold {black}"
                    text.append(f" {glyph} ", style=style)
                else:
                    cell = "·" if (file + rank) % 2 else " "
                    text.append(f" {cell} ", style=faint)
            text.append("\n")
        text.append("\n   a  b  c  d  e  f  g  h\n", style=dim)
        text.append(self.white, style=f"bold {white}")
        super().update(text)

    def update(self, board: chess.Board, white: str, black: str) -> None:
        self.update_position(board, white, black)


class ArcadeApp(App):
    CSS = """
    Screen { background: $background; color: $foreground; }
    Header { background: $surface; color: $foreground; }
    HeaderIcon { display: none; }
    HeaderClock { background: transparent; }
    #body { height: 1fr; }
    #main { height: 1fr; }
    #left { width: 40; height: 1fr; }
    #narrow-col { width: 46; height: 1fr; }
    /* Tier slots: _apply_layout populates exactly one side column per width. */
    #left, #narrow-col { display: none; }
    Screen.layout-wide #left { display: block; }
    Screen.layout-wide #side { display: block; }
    Screen.layout-medium #left { display: none; }
    Screen.layout-narrow #side, Screen.layout-narrow #left { display: none; }
    Screen.layout-narrow #narrow-col { display: block; }
    #board-wrap { width: 1fr; height: 1fr; align: center middle; border: round $border; }
    # The board widget must retain the entire pane. The renderer then receives
    # stable pane dimensions instead of feeding its content dimensions back
    # into the next render and shrinking from 64×30 to 34×21.
    # The canonical renderer already centers within the supplied width. Textual
    # must left-anchor those lines or it centers their leading padding again.
    #board { width: 100%; height: 100%; content-align: left middle; text-style: bold; }
    #side { width: 36%; min-width: 46; max-width: 64; height: 1fr; }
    #left { width: 40; height: 1fr; }
    #left .panel { margin-left: 0; margin-bottom: 1; }
    #tabs { height: 1fr; }
    #tabs TabPane { padding: 0; }
    #tabs .panel { margin: 0; border: none; height: 1fr; }
    .panel { border: round $border; padding: 1 2; margin-left: 1; }
    #match { height: auto; scrollbar-size: 1 1; }
    #match-body { height: auto; }
    Screen.layout-wide #match { margin-left: 0; margin-bottom: 1; }
    Screen.layout-wide #match { max-height: 55%; }
    Screen.layout-medium #match { max-height: 50%; }
    #decisions { height: 1fr; scrollbar-size: 1 1; }
    #events { height: 1fr; display: none; margin: 0 1 1 1; padding: 0 1; color: $text-muted; background: $panel; border: round $border; overflow-y: auto; overflow-x: hidden; scrollbar-size: 1 1; }
    #events-body { height: auto; }
    #left #events, #tab-log #events { display: block; }
    Screen.layout-medium #events { height: 6; min-height: 4; }
    #left #events { height: 1fr; margin-left: 0; }
    #tab-log #events { height: 1fr; border: none; margin: 0; }
    #narrow-col #tabs { height: 55%; }
    #narrow-col #match { height: 1fr; }
    #narrow-col #decisions { height: 45%; margin-left: 0; margin-top: 1; }
    .title { color: $primary; text-style: bold; }
    """
    BINDINGS = [
        ("q", "quit", "Quit"),
        ("p", "pause", "Pause"),
        ("c", "continue_run", "Continue"),
        ("b", "toggle_board", "Board"),
        ("r", "replay", "Replay"),
        ("R", "reset", "Reset"),
        ("y", "retry_abandoned", "Retry"),
        ("j", "decision_down", "Dec down"),
        ("k", "decision_up", "Dec up"),
        ("g", "decision_newest", "Latest"),
        ("G", "decision_oldest", "Oldest"),
        ("right_square_bracket", "resize_side_wider", "Wider"),
        ("left_square_bracket", "resize_side_narrower", "Narrower"),
    ]
    def _side_width(self) -> int:
        # The CSS width is a percentage, so the rendered width is the only
        # honest starting point for a resize step.
        return max(_SIDE_MIN, min(_SIDE_MAX, self.query_one("#side").size.width))

    def _set_side_width(self, width: int) -> None:
        self.query_one("#side").styles.width = f"{max(_SIDE_MIN, min(_SIDE_MAX, width))}"

    def action_resize_side_wider(self) -> None:
        w = self._side_width()
        self._set_side_width(w + _SIDE_STEP)
        self.notify(f"Side panel {self._side_width()}")

    def action_resize_side_narrower(self) -> None:
        w = self._side_width()
        self._set_side_width(w - _SIDE_STEP)
        self.notify(f"Side panel {self._side_width()}")

    def get_system_commands(self, screen):  # type: ignore[override]
        yield from super().get_system_commands(screen)
        from textual.app import SystemCommand
        yield SystemCommand("Pause", "Pause the series runner", self.action_pause)
        yield SystemCommand("Continue", "Continue the paused runner", self.action_continue_run)
        yield SystemCommand("Toggle board style", "Switch dot-field / compact board", self.action_toggle_board)
        yield SystemCommand("Replay", "Rewind board + decisions to ply 0", self.action_replay)
        yield SystemCommand("Reset game", "Abandon live game and start fresh", self.action_reset)
        yield SystemCommand("Retry abandoned", "Re-run last ABANDONED game in series", self.action_retry_abandoned)
        yield SystemCommand("Wider side panel", "Increase MATCH/decisions width ([)", self.action_resize_side_wider)
        yield SystemCommand("Narrower side panel", "Decrease MATCH/decisions width (])", self.action_resize_side_narrower)
        yield SystemCommand("Decision newest", "Scroll decisions to newest", self.action_decision_newest)
        yield SystemCommand("Decision oldest", "Scroll decisions to oldest", self.action_decision_oldest)
        for name in getattr(themes, "THEME_NAMES", ()):
            yield SystemCommand(f"Theme: {name}", f"Switch to {name}", lambda n=name: self._apply_theme(n))

    def _apply_theme(self, name: str) -> None:
        if not getattr(themes, "HAS_THEME_SUPPORT", False):
            self.notify("Themes unavailable in this Textual build", severity="warning")
            return
        try:
            self.theme = name
        except Exception as exc:
            self.notify(str(exc), severity="error")
            return
        self._theme_locked = True  # explicit choice: stop following the system appearance
        self._theme_appearance = "light" if name.endswith("light") else "dark"
        self.is_light = name.endswith("light")
        self.refresh_state()
        self.notify(f"Theme {name}")

    def __init__(
        self,
        live: Path,
        games: int,
        start_index: int,
        resume_live: bool,
        board_style: str = "original",
        config: Path | None = None,
        run_matches: bool = True,
        theme: str | None = None,
        effort: str | None = None,
    ):
        super().__init__()
        self._theme_locked = bool(theme) or bool(os.environ.get("ARCADE_THEME"))
        if themes.HAS_THEME_SUPPORT:
            for bundled in themes.ALL_THEMES:
                self.register_theme(bundled)
            self.theme = themes.resolve_theme(theme)
        self.is_light = str(getattr(self, "theme", "") or "").endswith("light")
        self._theme_appearance = "light" if self.is_light else "dark"
        self.effort = effort
        self.live = live.resolve()
        self.games = games
        self.start_index = start_index
        self.resume_live = resume_live
        self.board_style = board_style
        self.config = config.resolve() if config else None
        self.run_matches = run_matches
        self.process: subprocess.Popen | None = None
        self.paused = False
        self.last_event_size = 0
        self.last_decision_count = 0
        self.decisions_rendered = False
        self.runner_error = ""
        self.runner_error_rendered = False
        self.replaying = False
        self._tier = ""
        self._layout_running = False
        self._layout_pending: int | None = None
        self.last_event_size = -1

    def compose(self) -> ComposeResult:
        self._match_body = Static("", id="match-body", markup=True)
        self._match = VerticalScroll(self._match_body, id="match", classes="panel", can_focus=True)
        self._decision = Static("", id="decision")
        self._decisions = VerticalScroll(self._decision, id="decisions",
                                         classes="panel", can_focus=True)
        self._events_body = Static("", id="events-body")
        self._events = VerticalScroll(self._events_body, id="events", can_focus=True)
        yield Header(show_clock=True)
        with Vertical(id="body"):
            with Horizontal(id="main"):
                with Vertical(id="left"):
                    pass
                with Vertical(id="board-wrap"):
                    yield BrailleBoard(style=self.board_style, id="board")
                with Vertical(id="side"):
                    pass
                with Vertical(id="narrow-col"):
                    with TabbedContent(id="tabs"):
                        with TabPane("MATCH", id="tab-match"):
                            pass
                        with TabPane("LOG", id="tab-log"):
                            pass
                    # decisions mounted below the tabs in the narrow tier
        # #events is mounted by _apply_layout into its tier slot.

    def _layout_tier(self, width: int) -> str:
        if width >= 180:
            return "wide"
        if width < 120:
            return "narrow"
        return "medium"

    async def _apply_layout(self, width: int) -> None:
        # Resize bursts queue overlapping call_after_refresh callbacks, so
        # serialize: a concurrent caller records the latest width and the
        # running call applies it after finishing the current move.
        if not self._running or self._layout_running:
            self._layout_pending = width if self._layout_running else self._layout_pending
            return
        self._layout_running = True
        try:
            while self._running:
                self._layout_pending = None
                tier = self._layout_tier(width)
                if tier != self._tier:
                    self._tier = tier
                    # The command palette is a screen too; tier classes must
                    # stay on the screen that owns the layout containers.
                    screen = self.default_screen
                    for name in ("wide", "medium", "narrow"):
                        screen.set_class(name == tier, f"layout-{name}")
                    for widget in (self._match, self._decisions, self._events):
                        if widget.parent is not None:
                            await widget.remove()
                    if not self._running:
                        break
                    # Shutdown can prune the target containers while we await
                    # remove(); mounting into a detached parent raises.
                    if tier == "wide":
                        targets = (self.query_one("#left"), self.query_one("#side"))
                    elif tier == "medium":
                        targets = (self.query_one("#side"), self.query_one("#body"))
                    else:
                        targets = (
                            self.query_one("#tab-match", TabPane),
                            self.query_one("#tab-log", TabPane),
                            self.query_one("#narrow-col"),
                        )
                    if not all(target.is_attached for target in targets):
                        break
                    if tier == "wide":
                        left, side = targets
                        mounted = await self._mount_live(left, self._match, self._events)
                        mounted = mounted and await self._mount_live(side, self._decisions)
                    elif tier == "medium":
                        side, body = targets
                        mounted = await self._mount_live(side, self._match, self._decisions)
                        mounted = mounted and await self._mount_live(body, self._events)
                    else:
                        tab_match, tab_log, narrow = targets
                        mounted = await self._mount_live(tab_match, self._match)
                        mounted = mounted and await self._mount_live(tab_log, self._events)
                        mounted = mounted and await self._mount_live(narrow, self._decisions)
                    if not mounted:
                        break
                    # Removing a scroll container detaches its children in
                    # Textual; after a tier move the inner Statics must be
                    # re-mounted or the pane stays blank while
                    # refresh_state() writes into a detached widget.
                    for container, body in (
                        (self._match, self._match_body),
                        (self._decisions, self._decision),
                        (self._events, self._events_body),
                    ):
                        if body.parent is None:
                            if not await self._mount_live(container, body):
                                break
                    self.refresh_state()
                if self._layout_pending is None:
                    break
                width = self._layout_pending
        finally:
            self._layout_running = False

    async def _mount_live(self, container, *widgets) -> bool:
        """Mount only while the app and target are still alive.

        Shutdown can prune containers between awaits; mounting into a
        detached parent raises ``MountError``. Treat that as a cue to stop
        applying the tier, not as an application error.
        """
        if not self._running or not container.is_attached:
            return False
        try:
            await container.mount(*widgets)
        except Exception as error:
            if not self._running or not container.is_attached:
                return False
            raise error
        return True

    def on_mount(self) -> None:
        self.title = "AI AGENT ARCADE"
        self.call_after_refresh(self._apply_layout, self.size.width)
        self.sub_title = "referee-verified model chess   ·   ctrl+p commands"
        self.live.mkdir(parents=True, exist_ok=True)
        if self.run_matches:
            self.start_runner()
        self.set_interval(0.5, self.refresh_state)
        if not self._theme_locked:
            self.set_interval(5.0, self._follow_system_theme)

    def start_runner(self) -> None:
        command = [
            sys.executable,
            "-m", "arcade_cli.series",
            "--games", str(self.games),
            "--start-index", str(self.start_index),
            "--live-dir", str(self.live),
        ]
        resume = self.resume_live or (
            (self.live / "moves.txt").exists()
            and bool(read_text(self.live / "moves.txt").split())
            and not (self.live / "result.txt").exists()
        )
        if resume:
            command.append("--resume-live")
        if self.config:
            command.extend(("--config", str(self.config)))
        if self.effort is not None:
            command.extend(("--effort", self.effort))
        env = {**os.environ, "ARCADE_LIVE": str(self.live)}
        env["AI_AGENT_ARCADE_ROOT"] = str(ROOT)
        self.process = subprocess.Popen(
            command, cwd=ROOT, env=env, stdout=subprocess.DEVNULL,
            stderr=subprocess.PIPE, text=True, start_new_session=True,
        )

    def stop_runner(self) -> None:
        if not self.process or self.process.poll() is not None:
            return
        os.killpg(self.process.pid, signal.SIGINT)
        try:
            self.process.wait(timeout=3)
        except subprocess.TimeoutExpired:
            os.killpg(self.process.pid, signal.SIGTERM)
            try:
                self.process.wait(timeout=2)
            except subprocess.TimeoutExpired:
                os.killpg(self.process.pid, signal.SIGKILL)
                self.process.wait()

    def action_pause(self) -> None:
        if self.process and self.process.poll() is None and hasattr(os, "kill"):
            os.kill(self.process.pid, 19)
            self.paused = True
            self.notify("Paused after the current system call")

    def action_continue_run(self) -> None:
        if self.process and self.process.poll() is None and self.paused:
            os.kill(self.process.pid, 18)
            self.paused = False
            self.notify("Continued")

    def action_toggle_board(self) -> None:
        self.board_style = "compact" if self.board_style == "original" else "original"
        self.query_one("#board", BrailleBoard).set_style(self.board_style)
        self.notify(f"Board style: {self.board_style}")

    def action_replay(self) -> None:
        self.start_replay()

    def action_reset(self) -> None:
        """Abandon the live game and start a fresh one from the opening position.

        The partial transcript is preserved under ``abandoned/`` first; archived
        matches are untouched.
        """
        self.stop_runner()
        saved = series.reset_live(self.live)
        self.replaying = False
        self.last_decision_count = -1
        self.last_event_size = 0
        self.runner_error = ""
        self.runner_error_rendered = False
        board = self.query_one("#board", BrailleBoard)
        board.replay_moves = []
        board.replay_index = 0
        board.fly_animation = None
        board.update_position(chess.Board(), board.white, board.black, [])
        if self.run_matches:
            self.resume_live = False
            self.start_runner()
        self.notify(
            f"Reset — abandoned game saved to {saved.name}" if saved else "Reset — no game in progress"
        )

    def _find_abandoned_index(self) -> int | None:
        """Scan live log then saved abandoned logs for the last ABANDONED N."""
        pat = re.compile(r"GAME\s+(\d+)/\d+\s+match-\d+.*?ABANDONED")
        for log_path in [self.live / "series-runner.log"]:
            text = read_text(log_path, "")
            for line in reversed(text.splitlines()):
                m = pat.search(line)
                if m:
                    return int(m.group(1))
        # Live log was truncated by reset — fall back to the newest abandoned
        # transcript (sorted by timestamp dir name descending).
        abandoned = self.live / "abandoned"
        if abandoned.is_dir():
            for entry in sorted(abandoned.iterdir(), reverse=True):
                text = read_text(entry / "series-runner.log", "")
                if not text:
                    continue
                for line in reversed(text.splitlines()):
                    m = pat.search(line)
                    if m:
                        return int(m.group(1))
        return None

    def action_retry_abandoned(self) -> None:
        """Retry the last abandoned series game: re-run that index with
        the same seat order, then continue the remaining games.

        ``candidate`` is the series counter N from ``GAME N/M … ABANDONED``
        in ``series-runner.log``. With persistent tally a fresh ``--games M``
        for the same pairing logs ``CONTINUING at K`` then ``GAME 1/M…``; N is
        still the correct ``--start-index`` for that run because the runner
        re-seeds ``completed`` from ``series-summary.json`` at length K.
        Falls back to the newest ``abandoned/*/series-runner.log`` when the
        live log was truncated by a reset (the image #1 case).
        """
        candidate = self._find_abandoned_index()
        if candidate is None:
            self.notify("No abandoned game to retry in series-runner.log", severity="warning")
            return
        if not 1 <= candidate <= self.games:
            self.notify(f"Abandoned index {candidate} outside 1..{self.games}", severity="warning")
            return
        self.stop_runner()
        # Keep series-summary.json so the tally survives the retry — the
        # runner rebuilds from it. RESET_UNLINK no longer includes it for
        # the same reason.
        for name in series.RESET_TRUNCATE:
            path = self.live / name
            if path.exists():
                path.write_text("")
        for name in series.RESET_UNLINK:
            (self.live / name).unlink(missing_ok=True)
        for stale in self.live.glob("pending.stale.*.txt"):
            stale.unlink(missing_ok=True)
        self.replaying = False
        self.last_decision_count = -1
        self.last_event_size = 0
        self.runner_error = ""
        self.runner_error_rendered = False
        board = self.query_one("#board", BrailleBoard)
        board.replay_moves = []
        board.replay_index = 0
        board.fly_animation = None
        board.update_position(chess.Board(), board.white, board.black, [])
        if self.run_matches:
            self.start_index = candidate
            self.resume_live = False
            self.start_runner()
        self.notify(f"Retry — restarting Game {candidate}/{self.games} from the opening")


    def start_replay(self) -> None:
        """Rewind the whole view -- board, match panel and decisions -- to ply 0.

        ``refresh_state`` then reads ``replay_ply`` instead of the archive's
        final state, so the sidebar reveals each rationale as its move lands.
        """
        self.query_one("#board", BrailleBoard).start_replay()
        self.replaying = True
        self.last_decision_count = -1
        self.refresh_state()

    def action_decision_down(self) -> None:
        self._decisions.scroll_relative(y=5, animate=False)

    def action_decision_up(self) -> None:
        self._decisions.scroll_relative(y=-5, animate=False)

    def action_decision_newest(self) -> None:
        self._decisions.scroll_end(animate=False)

    def action_decision_oldest(self) -> None:
        self._decisions.scroll_home(animate=False)

    def on_unmount(self) -> None:
        self.stop_runner()

    def _follow_system_theme(self) -> None:
        """Flip the palette when the OS light/dark appearance flips.

        Only active until a theme is pinned via --theme/ARCADE_THEME or the
        command palette. Never probes the tty: only the macOS appearance and
        COLORFGBG are consulted at runtime.
        """
        if self._theme_locked:
            # User picked a theme in the palette; stop following the system.
            return
        detect = getattr(themes, "detect_appearance", None)
        if detect is None:
            return
        try:
            current = detect()  # macOS defaults + COLORFGBG only: no tty probe while the TUI owns it
        except Exception:
            return
        if current is None:
            # No runtime signal (e.g. no macOS defaults and no COLORFGBG): keep
            # whatever the startup probe picked instead of flipping to dark.
            return
        if current == getattr(self, "_theme_appearance", None):
            return
        self._theme_appearance = current
        want = "ansi-light" if current == "light" else "ansi-dark"
        try:
            self.theme = want
        except Exception:
            return
        self.is_light = current == "light"
        self.refresh_state()
        self.notify(f"Following system appearance: {current}")

    def on_resize(self, event) -> None:
        self.call_after_refresh(self._apply_layout, event.size.width)

    def refresh_state(self) -> None:
        if not self._running:
            return
        names = read_text(self.live / "names.txt").split()
        if len(names) != 2 or not (self.live / "moves.txt").exists():
            return
        board, moves = board_from_live(self.live)
        history = decision_history(self.live)
        if self.replaying:
            widget = self.query_one("#board", BrailleBoard)
            ply = widget.replay_index
            if not widget.replay_moves and ply == 0:
                self.replaying = False
            else:
                board = chess.Board()
                for san in moves[:ply]:
                    board.push_san(san)
                moves = moves[:ply]
                history = history[:ply]
        rationale = history[-1] if history else None
        summary_path = self.live / "series-summary.json"
        summary = json.loads(read_text(summary_path, "{}") or "{}")
        complete = summary.get("games_complete", max(0, self.start_index - 1))
        status = "paused" if self.paused else "running"
        if self.replaying:
            status = "replay"
        elif not self.run_matches and ((self.live / "result.txt").exists() or board.is_game_over(claim_draw=True)):
            status = "complete"
        if self.process and self.process.poll() is not None:
            status = "complete" if self.process.returncode == 0 else f"failed ({self.process.returncode})"
            if self.process.returncode and not self.runner_error and self.process.stderr:
                self.runner_error = self.process.stderr.read().strip()
                if self.runner_error:
                    self.notify(self.runner_error.splitlines()[-1], severity="error", timeout=10)
        abandoned_count = int(summary.get("abandoned_failed", summary.get("abandoned", 0) or summary.get("failures", 0)) or 0)
        thinking_boot = read_thinking(self.live)
        runner_rc = self.process.returncode if (self.process and self.process.poll() is not None) else None
        result_text = read_text(self.live / "result.txt").strip()
        phase = _derive_phase(
            paused=self.paused, replaying=self.replaying, board=board,
            result_text=result_text, runner_rc=runner_rc, thinking=thinking_boot,
            abandoned_count=abandoned_count,
        )
        snap = Snapshot(
            game=min(complete + 1, self.games), games=self.games,
            white=names[0], black=names[1], ply=len(moves), board=board,
            rationale=rationale, score=score_line(self.live, names[0], names[1], summary), status=status,
            phase=phase,
        )
        # The active theme can change at runtime via the command palette, so
        # re-derive the background here rather than trusting startup state.
        self.is_light = str(getattr(self, "theme", "") or "").endswith("light")
        dark = not self.is_light
        standings = None
        if complete and (status == "complete" or status.startswith("failed")):
            try:
                standings = series.standings_line(summary)
            except (AttributeError, TypeError, ValueError):
                standings = None
        board_widget = next(iter(self.query(BrailleBoard)), None)
        if board_widget is None:
            # Shutdown prunes the board before the rest of the widgets.
            return
        if board_widget.dark != dark:
            board_widget.dark = dark
        board_widget.update_position(board, snap.white, snap.black, moves)
        thinking = None
        if status in ("running", "paused") and not self.replaying:
            thinking = read_thinking(self.live)
        self._match_body.update(match_markup(
            board, moves, snap.white, snap.black, snap.game, snap.games, snap.score, snap.status,
            standings=standings, dark=dark, thinking=thinking, phase=snap.phase,
        ))
        if len(history) != self.last_decision_count or not self.decisions_rendered:
            self._decision.update(decision_markup(history, dark=dark))
            self._decisions.scroll_end(animate=False)
            self.last_decision_count = len(history)
            self.decisions_rendered = True
        events_path = self.live / "series-runner.log"
        size = events_path.stat().st_size if events_path.exists() else 0
        events = self._events
        if size != self.last_event_size or (self.runner_error and not self.runner_error_rendered):
            lines = [line for line in read_text(events_path).splitlines() if line.strip()]
            # Log lines contain raw model output; render them literally so
            # bracketed text can't crash Textual's strict markup parser.
            body = Text("\n".join(lines))
            if self.runner_error:
                body.append("\nERROR ", style="bold red")
                body.append(self.runner_error.splitlines()[-1])
                self.runner_error_rendered = True
            self._events_body.update(body)
            events.display = bool(lines)
            events.scroll_end(animate=False)
            self.last_event_size = size

    def on_tabbed_content_tab_activated(self, event: TabbedContent.TabActivated) -> None:
        # LOG was scrolled while hidden (max_scroll_y == 0); tail it once the
        # newly visible pane has been laid out.
        if event.pane.id == "tab-log":
            self.call_after_refresh(self._events.scroll_end, animate=False)

def bundled_configs() -> list[Path]:
    out: list[Path] = []
    try:
        from importlib.resources import as_file, files
        pkg = files("arcade_cli").joinpath("configs")
        with as_file(pkg) as d:
            if d.is_dir():
                out.extend(sorted(d.glob("*.toml")))
                if out:
                    return out
    except Exception:
        pass
    for base in (series.ROOT / "configs", Path.cwd() / "configs"):
        if base.is_dir():
            found = sorted(base.glob("*.toml"))
            if found:
                return found
    return out


def main() -> None:
    import argparse

    parser = argparse.ArgumentParser(description="Single-pane model chess arena")
    parser.add_argument("--games", type=int, default=20)
    parser.add_argument("--start-index", type=int, default=1)
    parser.add_argument("--resume-live", action="store_true")
    parser.add_argument("--live-dir", type=Path, default=DEFAULT_LIVE)
    parser.add_argument("--config", type=Path,
                        help="TOML matchup file — path, or a bundled preset name "
                             "(e.g. muse, muse-mistral, muse-inkling2; .toml optional)")
    parser.add_argument("--list-configs", action="store_true",
                        help="list bundled matchup presets and exit")
    parser.add_argument("--view", action="store_true", help="view an existing live directory without starting models")
    parser.add_argument(
        "--reset",
        action="store_true",
        help="abandon an interrupted live game (kept under abandoned/) and start clean",
    )
    parser.add_argument(
        "--board-style",
        choices=("original", "compact"),
        default="original",
        help="original = animated dot field (default); compact = dense glyph grid",
    )
    parser.add_argument(
        "--theme",
        choices=themes.THEME_NAMES,
        default=None,
        help="Textual theme (default: ansi-dark/ansi-light auto-detected from "
             "the terminal background; ARCADE_THEME overrides the detection)",
    )
    parser.add_argument(
        "--effort",
        default=None,
        help="override every player's reasoning effort for this run "
             "(e.g. low, medium, high); replaces the config file's effort",
    )
    args = parser.parse_args()
    if args.list_configs:
        for p in bundled_configs():
            print(p.stem)
        return
    if args.reset:
        live = args.live_dir.resolve()
        live.mkdir(parents=True, exist_ok=True)
        saved = series.reset_live(live)
        print(f"reset: abandoned transcript kept at {saved}" if saved else "reset: live directory was already clean")
    ArcadeApp(
        args.live_dir,
        args.games,
        args.start_index,
        args.resume_live,
        board_style=args.board_style,
        config=args.config,
        run_matches=not args.view,
        theme=args.theme,
        effort=args.effort,
    ).run()

if __name__ == "__main__":
    main()
