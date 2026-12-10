"""Run a referee-verified ALCF chess series through arcade's file bus."""

import argparse
import json
import os
import random
import shutil
import subprocess
import sys
import time
import tomllib
import urllib.error
import urllib.request
from importlib.resources import as_file, files
from pathlib import Path

import chess

DEFAULT_LIVE = Path(os.environ.get("ARCADE_LIVE", "/tmp/alcf-chess-series"))
PLAYERS = {
    "gpt-oss": {
        "name": "GPT-OSS-120B",
        "provider": "llm-rosetta",
        "model": "gpt-oss-120b",
        "endpoint": "https://inference-api.alcf.anl.gov/resource_server/metis/api/v1/chat/completions",
        "harness": "alcf",
        "effort": "low",
        "api_key": None,
    },
    "inkling": {
        "name": "INKLING-BF16",
        "provider": "llm-rosetta",
        "model": "inkling-bf16",
        "endpoint": "https://inference-api.alcf.anl.gov/resource_server/minerva/api/v1/chat/completions",
        "harness": "alcf",
        "effort": "low",
        "api_key": None,
    },
}


def _chat_endpoint(base_url):
    base = str(base_url).rstrip("/")
    return base if base.endswith("/chat/completions") else base + "/chat/completions"


def resolve_config_path(raw) -> Path | None:
    """Resolve --config to a readable file. Order:

    1. Literal filesystem path (existing file — absolute or relative).
    2. Bundled config by filename: looks inside the installed package's
       ``arcade_cli/configs`` resource (zip-safe) and falls back to
       ``configs/`` next to the repo checkout root so ``uv run`` still works.
       Accepts with or without ``.toml`` — ``muse-inkling2`` resolves to
       ``muse-inkling2.toml``.
    3. Otherwise: leave as-is (caller will surface the FileNotFoundError).

    ``None`` passes through so the default PLAYERS fallback is untouched.
    """
    if raw is None:
        return None
    p = Path(raw)
    if p.exists():
        return p
    stem = p.name
    if "/" not in str(raw) and "\\" not in str(raw):
        for cand in (stem, stem + ".toml"):
            # installed package resource
            try:
                pkg = files("arcade_cli").joinpath("configs").joinpath(cand)
                with as_file(pkg) as resolved:
                    if resolved.exists():
                        return resolved
            except Exception:
                pass
            # checkout fallback
            for base in (Path(__file__).resolve().parents[3] / "configs",
                         Path.cwd() / "configs"):
                q = base / cand
                if q.exists():
                    return q
    return p


def load_players(config_path=None):
    p = resolve_config_path(config_path)
    if p is None:
        return [dict(PLAYERS["gpt-oss"]), dict(PLAYERS["inkling"])]
    with Path(p).open("rb") as handle:
        data = tomllib.load(handle)
    if data.get("version") != 1:
        raise ValueError("match config must set version = 1")
    configured = data.get("players") or {}
    if len(configured) != 2:
        raise ValueError("match config must define exactly two [players.*] tables")
    players = []
    for key, raw in configured.items():
        missing = [field for field in ("name", "harness", "base_url", "model") if not raw.get(field)]
        if missing:
            raise ValueError(f"player {key} missing: {', '.join(missing)}")
        if any(char.isspace() for char in raw["name"]):
            raise ValueError(f"player {key}: name must not contain whitespace")
        if raw.get("api_key") and raw.get("api_key_env"):
            raise ValueError(f"player {key}: api_key and api_key_env are mutually exclusive")
        harness = raw["harness"]
        if harness not in ("openai", "alcf"):
            raise ValueError(f"player {key}: unsupported harness {harness!r}")
        api_key = raw.get("api_key")
        if raw.get("api_key_env"):
            api_key = os.environ.get(raw["api_key_env"])
            if not api_key:
                raise ValueError(f"player {key}: environment variable {raw['api_key_env']} is not set")
        timeout = raw.get("timeout_seconds", raw.get("timeout"))
        if timeout is not None:
            try:
                timeout = float(timeout)
            except (TypeError, ValueError):
                raise ValueError(f"player {key}: timeout_seconds must be a number") from None
            if timeout <= 0:
                raise ValueError(f"player {key}: timeout_seconds must be positive")
        players.append({
            "name": raw["name"],
            "harness": harness,
            "endpoint": _chat_endpoint(raw["base_url"]),
            "model": raw["model"],
            "effort": raw.get("effort"),
            "api_key": api_key,
            "request_timeout": timeout,
        })
    return players


def _packaged_engine_version():
    try:
        from importlib.metadata import version
        return version("ai-agent-arcade")
    except Exception:  # noqa: BLE001 - fallback when package not installed
        return "dev"


def resolve_root(live=DEFAULT_LIVE):
    explicit = os.environ.get("AI_AGENT_ARCADE_ROOT")
    if explicit:
        return Path(explicit).resolve()
    checkout = Path(__file__).resolve().parents[3]
    if (checkout / "engine").is_dir() and (checkout / "cli").is_dir():
        return checkout
    root = Path(live).resolve().parent / f"ai-agent-arcade-runtime-{_packaged_engine_version()}"
    engine = root / "engine"
    if not engine.exists():
        with as_file(files("arcade_cli").joinpath("_engine")) as packaged:
            shutil.copytree(packaged, engine)
    (root / "cli").mkdir(parents=True, exist_ok=True)
    (root / "games/chess").mkdir(parents=True, exist_ok=True)
    return root


ROOT = resolve_root()


def run(command, *, cwd=ROOT, env=None, timeout=300, check=True):
    return subprocess.run(
        command,
        cwd=cwd,
        env=env,
        timeout=timeout,
        check=check,
        text=True,
        capture_output=True,
    )


def append(path, text):
    with path.open("a") as handle:
        handle.write(text.rstrip() + "\n")
        handle.flush()


def board_from_log(live):
    board = chess.Board()
    moves = (live / "moves.txt").read_text().split()
    for san in moves:
        board.push_san(san)
    return board, moves


def terminal_result(board):
    outcome = board.outcome(claim_draw=True)
    if outcome is None:
        return None
    reason = outcome.termination.name.lower().replace("_", " ")
    return outcome.result(), reason


def json_objects(raw):
    """Yield every balanced top-level JSON object in ``raw``, last first.
    Reasoning models wrap the answer in markdown fences or surround it with
    prose, so a whole-body ``json.loads`` throws away a perfectly good move.
    Scanning for brace-balanced spans (string- and escape-aware) recovers it
    without regex guesswork. Later objects win: when a model restates its
    answer, the final statement is the decision.
    """
    spans, depth, start, in_string, escaped = [], 0, None, False, False
    for index, char in enumerate(raw):
        if in_string:
            if escaped:
                escaped = False
            elif char == "\\":
                escaped = True
            elif char == '"':
                in_string = False
            continue
        if char == '"':
            in_string = True
        elif char == "{":
            if depth == 0:
                start = index
            depth += 1
        elif char == "}" and depth:
            depth -= 1
            if depth == 0 and start is not None:
                spans.append(raw[start:index + 1])
    for span in reversed(spans):
        try:
            data = json.loads(span)
        except json.JSONDecodeError:
            continue
        if isinstance(data, dict):
            yield data


def parse_decision(raw, legal):
    for data in json_objects(raw or ""):
        decision = _decision_from(data, legal)
        if decision:
            return decision
    return None


def _decision_from(data, legal):
    move = data.get("move")
    if move not in legal:
        return None
    candidates = [item for item in data.get("candidate_moves", []) if item in legal][:3]
    rationale = " ".join(str(data.get("rationale", "")).split())[:280]
    expected = str(data.get("expected_reply", "")).strip()[:24]
    return {
        "move": move,
        "candidate_moves": candidates,
        "rationale": rationale,
        "expected_reply": expected,
    }


def get_inference_token():
    try:
        from alcf_tokens.auth import get_access_token
    except ImportError as exc:
        raise RuntimeError(
            "ALCF authentication requires `alcf-tokens`; run `uvx alcf-tokens login`."
        ) from exc
    try:
        return get_access_token("inference")
    except Exception as exc:
        raise RuntimeError(
            "No valid ALCF inference token. Run `uvx alcf-tokens login` and "
            "`uvx alcf-tokens test-token inference`."
        ) from exc


# Reasoning models spend the whole completion budget on the hidden reasoning
# channel and return content="" when it runs out; at 8192 nearly every empty
# response we logged was reasoning_tokens == completion_tokens. Start at 65536:
# even on 2026-12-05 a 32768 budget was exhausted in a deep endgame.
DEFAULT_MAX_TOKENS = 65536

# ERGO routinely needs minutes per move in the endgame; a 180s socket timeout
# abandoned 46 of 50 series games on 2026-12-06. Keep it generous but finite.
DEFAULT_REQUEST_TIMEOUT = 900

# Upstream (e.g. alcf-minerva) sheds load with bursty 502s. Short 2s/4s naps put
# all retries inside the same congestion window, so use a growing backoff with
# jitter and more attempts for transport errors. All failure modes share this
# attempt budget; the count is surfaced in the error message.
TRANSIENT_MAX_ATTEMPTS = 5
TRANSIENT_BACKOFF_BASE = 15  # seconds; retry n (0-based) sleeps min(300, base * 2**n) + jitter

# Sampling per attempt. Attempt 1 stays deterministic (temperature 0); retries
# draw fresh temperatures so a stuck reasoning trajectory re-rolls instead of
# re-walking the same 300s+ path into the upstream timeout.
RETRY_TEMPERATURE_BASE = 0.4
RETRY_TEMPERATURE_STEP = 0.3
RETRY_TEMPERATURE_MAX = 1.0


def _transient_backoff(retry_index):
    """Delay before retry `retry_index` (0-based: first retry after attempt 1 uses 0)."""
    return min(300, TRANSIENT_BACKOFF_BASE * (2 ** retry_index)) + random.uniform(0, 5)


def _retry_temperature(retry_index):
    """Sampling temperature for retry `retry_index` (0-based)."""
    jitter = random.uniform(0.0, 0.2)
    return min(RETRY_TEMPERATURE_MAX, RETRY_TEMPERATURE_BASE + RETRY_TEMPERATURE_STEP * retry_index + jitter)


def request_decision(player, prompt, timeout, max_tokens=DEFAULT_MAX_TOKENS, temperature=0.0):
    body = {
        "model": player["model"],
        "messages": [{"role": "user", "content": prompt}],
        "temperature": temperature,
        "max_tokens": max_tokens,
    }
    if player.get("effort"):
        body["reasoning_effort"] = player["effort"]
    payload = json.dumps(body).encode()
    api_key = get_inference_token() if player.get("harness") == "alcf" else player.get("api_key")
    headers = {"Content-Type": "application/json"}
    if api_key:
        headers["Authorization"] = f"Bearer {api_key}"
    request = urllib.request.Request(
        player["endpoint"],
        data=payload,
        headers=headers,
    )
    with urllib.request.urlopen(request, timeout=timeout) as response:
        body = json.load(response)
    return decision_response(body)


def decision_response(body):
    usage = body.get("usage") or {}
    details = usage.get("completion_tokens_details") or {}
    message = body["choices"][0]["message"]
    content = message.get("content") or ""
    raw = content or message.get("reasoning") or ""
    completion = usage.get("completion_tokens")
    reasoning = details.get("reasoning_tokens")
    truncated = (not content.strip()) and completion is not None and (
        reasoning is None or reasoning >= completion - 8
    )
    return raw, {
        "prompt_tokens": usage.get("prompt_tokens"),
        "completion_tokens": completion,
        "reasoning_tokens": reasoning,
        "truncated_reasoning": bool(truncated),
    }


def ask(player, board, moves, log, decision_log):
    live = Path(decision_log).parent
    thinking = live / "thinking.txt"
    thinking.write_text(f"{player['name']} {time.time()}\n")
    started = time.monotonic()
    try:
        return _ask(player, board, moves, log, decision_log, started)
    finally:
        thinking.unlink(missing_ok=True)


def _ask(player, board, moves, log, decision_log, started):
    legal = [board.san(move) for move in board.legal_moves]
    base_prompt = f"""You are {player['name']} in a chess match against another language model.
No chess engine, tools, code execution, web search, or outside assistance. Analyze the position yourself.
Moves so far (SAN): {' '.join(moves) if moves else '(none)'}
FEN: {board.fen()}
Legal SAN moves: {' '.join(legal)}
Return JSON only with these fields:
{{"move":"<legal SAN>","candidate_moves":["<up to 3 legal SAN moves>"],"rationale":"<one concise sentence explaining the choice>","expected_reply":"<one likely legal reply or empty string>"}}
This is a concise self-reported rationale, not hidden chain-of-thought."""
    last_raw = ""
    max_tokens = DEFAULT_MAX_TOKENS
    truncated = False  # set by the previous attempt; drives the next prompt
    max_attempts = TRANSIENT_MAX_ATTEMPTS
    for attempt in range(1, max_attempts + 1):
        prompt = base_prompt
        temperature = 0.0 if attempt == 1 else _retry_temperature(attempt - 2)
        if attempt > 1:
            if truncated:
                prompt += ("\nYour previous response exhausted the token budget before you "
                           "emitted any JSON. Think more briefly, then output ONLY the JSON object.")
            else:
                prompt += "\nYour previous response was invalid. Copy exactly one token from the legal SAN list."
            # Longer backoff with jitter so retries don't land inside the same
            # upstream congestion window (observed: bursts of 502s).
            backoff = _transient_backoff(attempt - 2)
            append(log, f"backoff: sleeping {backoff:.1f}s before attempt {attempt}")
            time.sleep(backoff)
        append(log, f"Ply {len(moves) + 1}: thinking (attempt {attempt}, temperature {temperature:.2f})")
        try:
            raw, usage = request_decision(
                player, prompt,
                timeout=player.get("request_timeout") or DEFAULT_REQUEST_TIMEOUT,
                max_tokens=max_tokens,
                temperature=temperature,
            )
        except (subprocess.TimeoutExpired, TimeoutError, urllib.error.URLError,
                urllib.error.HTTPError, OSError) as exc:
            # HTTPError is a URLError subclass but listed explicitly so a
            # future refactor of the except tuple doesn't silently drop it.
            append(log, f"transient error on attempt {attempt}: {type(exc).__name__}: {exc}")
            last_raw = str(exc)
            continue
        except Exception as exc:  # noqa: BLE001 - gateway bugs shouldn't kill the game
            # Anything else from the HTTP/JSON path (e.g. malformed body,
            # missing choices[0]) is still retryable — a bug in the gateway
            # response shouldn't kill the game on first contact.
            append(log, f"unexpected error on attempt {attempt}: {type(exc).__name__}: {exc}")
            last_raw = str(exc)
            continue
        truncated = bool(usage.get("truncated_reasoning"))
        if truncated:
            budget = usage.get("completion_tokens")
            reasoning = usage.get("reasoning_tokens")
            append(log, f"response truncated: reasoning consumed the {budget}-token budget (reasoning_tokens={reasoning}); retrying with a larger budget")
            max_tokens = min(max_tokens * 2, 131072)
            last_raw = raw or last_raw
            # fall through to next attempt with the bigger budget
            continue
        append(log, f"response: {raw or '(empty)'}")
        last_raw = raw or last_raw
        decision = parse_decision(raw, legal)
        if decision:
            row = {
                "ply": len(moves) + 1,
                "player": player["name"],
                "model": player["model"],
                "fen": board.fen(),
                "thinking_seconds": round(time.monotonic() - started, 1),
                **decision,
                **usage,
            }
            append(decision_log, json.dumps(row, ensure_ascii=False))
            return decision
        append(log, f"unparseable response on attempt {attempt}: {' '.join((raw or '(empty response)').split())[:300]}")
    detail = " ".join((last_raw or "(empty response)").split())[:300]
    raise RuntimeError(
        f"{player['name']} did not return legal SAN after {max_attempts} attempts; last response: {detail}"
    )


def post(live, name, text):
    env = {**os.environ, "CHESS_NAME": name, "ARCADE_LIVE": str(live)}
    run(["bash", str(live / "game.sh"), "say", text], cwd=live, env=env)


def apply_move(live, player, san, log):
    env = {**os.environ, "CHESS_NAME": player["name"], "ARCADE_LIVE": str(live)}
    staged = run(["bash", str(live / "game.sh"), "submit", san], cwd=live, env=env)
    append(log, staged.stdout)
    pending = (live / "pending.txt").read_text().strip()
    applied = run(
        [sys.executable, str(live / "ref.py"), "move", pending],
        cwd=live,
        env={**os.environ, "ARCADE_LIVE": str(live)},
    )
    (live / "pending.txt").unlink(missing_ok=True)
    append(log, applied.stdout)
    return applied.stdout


def reconcile_pending(live, player, board, log):
    pending_path = live / "pending.txt"
    if not pending_path.exists():
        return False
    parts = pending_path.read_text().strip().split("\t", 1)
    legal = [board.san(move) for move in board.legal_moves]
    if len(parts) != 2 or parts[0] != player["name"] or parts[1] not in legal:
        quarantine = live / f"pending.stale.{int(time.time())}.txt"
        pending_path.replace(quarantine)
        append(log, f"quarantined stale pending move as {quarantine.name}")
        return False
    apply_move(live, player, parts[1], log)
    return True


def start_match(live, white, black):
    env = {
        **os.environ,
        "ARCADE_ROOT": str(ROOT),
        "ARCADE_LIVE": str(live),
    }
    return run(
        [
            sys.executable,
            "-m",
            "arcade_cli.main",
            "--live-dir",
            str(live),
            "start",
            "chess",
            "--white",
            white["name"].lower(),
            "--black",
            black["name"].lower(),
            # No --host: the series runner applies moves itself, so there is no
            # one to poke. game.sh stays silent about a missing host seat.
        ],
        env=env,
    )


def archive_match(live, result):
    env = {
        **os.environ,
        "ARCADE_ROOT": str(ROOT),
        "ARCADE_LIVE": str(live),
    }
    return run(
        [
            sys.executable,
            "-m",
            "arcade_cli.main",
            "--live-dir",
            str(live),
            "archive",
            "--game",
            "chess",
            "--result",
            result,
        ],
        env=env,
    )


def play_one(live, game_index, games_requested, white, black, series_log, resume_live=False):
    if resume_live:
        match = current_live_match(white, black, live)
        if match is None:
            raise RuntimeError("--resume-live found no matching live match")
        match_number = match["match"]
        append(series_log, f"RESUMING match-{match_number:03d} at ply {len((live / 'moves.txt').read_text().split())}")
    else:
        started = start_match(live, white, black)
        append(series_log, started.stdout)
        match_number = next_match_number()
    match_path = ROOT / "games/chess" / f"match-{match_number:03d}" / "match.json"
    match = json.loads(match_path.read_text())
    if match["match"] != match_number:
        raise RuntimeError(f"match number mismatch in {match_path}")
    logs = {
        white["name"]: live / "white-model.log",
        black["name"]: live / "black-model.log",
    }
    for path in logs.values():
        if not resume_live:
            path.write_text("")
    decision_log = live / "decision_log.jsonl"
    if not resume_live:
        decision_log.write_text("")
    post(live, "HOST", f"Series game {game_index}/{games_requested}. {white['name']} has White; {black['name']} has Black.")
    append(series_log, f"GAME {game_index}/{games_requested} match-{match_number:03d}: {white['name']} vs {black['name']}")
    for _ in range(300):
        board, moves = board_from_log(live)
        terminal = terminal_result(board)
        if terminal:
            if not board.is_game_over():
                score, reason = terminal
                entry = f"{white['name']} {score} {black['name']}"
                with (live / "results.txt").open("a") as handle:
                    handle.write(entry + "\n")
                (live / "result.txt").write_text(f"draw ({reason})\n")
                (live / "banner.txt").write_text(f"{entry} — {reason}\n")
                post(live, "HOST", f"{entry} ({reason}).")
            break
        player = white if len(moves) % 2 == 0 else black
        if reconcile_pending(live, player, board, logs[player["name"]]):
            continue
        turn_started = time.monotonic()
        try:
            decision = ask(player, board, moves, logs[player["name"]], decision_log)
        except RuntimeError as exc:
            # ask() only raises RuntimeError for exhausted move retries; wrap
            # it so the caller can abandon one game without killing the series.
            raise GameFailed(match_number, exc) from exc
        san = decision["move"]
        elapsed = time.monotonic() - turn_started
        append(series_log, f"  ply {len(moves) + 1}: {player['name']} {san} ({elapsed:.0f}s)")
        try:
            output = apply_move(live, player, san, logs[player["name"]])
        except subprocess.CalledProcessError as exc:
            # A referee/pipe failure during apply is the same class: the ply
            # is lost, the game is recoverable, the series should continue.
            raise GameFailed(match_number, exc) from exc
        if "GAMEOVER" in output:
            break
        time.sleep(0.2)

    verified = run(
        [sys.executable, str(live / "ref.py"), "verify"],
        cwd=live,
        env={**os.environ, "ARCADE_LIVE": str(live)},
    )
    results_path = live / "results.txt"
    results = [line for line in results_path.read_text().splitlines() if line.strip()] if results_path.exists() else []
    if not results:
        raise RuntimeError(f"match-{match_number:03d} ended without a result")
    result = results[-1]
    archived = archive_match(live, result)
    append(series_log, f"  {result} | {verified.stdout.strip()} | {archived.stdout.strip()}")
    return match_number, result


def next_match_number():
    nums = []
    for path in (ROOT / "games/chess").glob("match-*/match.json"):
        nums.append(int(path.parent.name.split("-")[1]))
    return max(nums)


def current_live_match(white, black, live=None):
    wanted = (white["name"], black["name"])
    matches = []
    for path in (ROOT / "games/chess").glob("match-*/match.json"):
        data = json.loads(path.read_text())
        seats = data.get("seats") or {}
        names = (
            (seats.get("white") or {}).get("name"),
            (seats.get("black") or {}).get("name"),
        )
        if data.get("status") == "live" and names == wanted:
            matches.append(data)
    if not matches and live is not None:
        names_path = Path(live) / "names.txt"
        moves_path = Path(live) / "moves.txt"
        if names_path.exists() and tuple(names_path.read_text().split()) == wanted and moves_path.exists():
            try:
                live_match = int((Path(live) / "series.txt").read_text().strip())
            except (OSError, ValueError):
                live_match = next_match_number()
            return {"match": live_match, "status": "live"}
    return max(matches, key=lambda item: item["match"]) if matches else None


def _pairing_of(players):
    return sorted(player["name"] for player in players)


def _pairing_of_matches(matches):
    names = set()
    for row in matches or []:
        parts = (row.get("result") or "").split()
        if len(parts) == 3:
            names.add(parts[0])
            names.add(parts[2])
    return sorted(names)


def _to_abandoned(value):
    """Parse a persisted abandoned tally; None when unusable."""
    if value is None:
        return 0
    if isinstance(value, bool):
        return int(value)
    if isinstance(value, (int, float)):
        return max(0, int(value))
    try:
        return max(0, int(str(value).strip()))
    except (TypeError, ValueError):
        return None


def _reason_bucket(reason):
    """Classify a reset reason as 'failed' (runner abandoned the game) or 'manual'."""
    return "failed" if "game failed" in str(reason or "").lower() else "manual"


def _pairing_names(pairing):
    return tuple(sorted(str(name).strip().upper() for name in pairing))


def abandoned_on_disk(root=None, pairing=None):
    """Count abandoned matches for ``pairing`` from match.json on disk.

    ``pairing`` is a list/tuple of player names (case-insensitive); ``None``
    counts every pairing. Disk is the source of truth: the runner flips a
    match to ``abandoned`` via ``abandon_live_matches`` before anything else,
    so a tally rebuilt from disk can't drift, double-count a reset, or lose a
    crash. Returns ``(failed, manual)`` or ``None`` when no games dir exists.
    """
    root = Path(root) if root is not None else ROOT
    base = root / "games/chess"
    if not base.is_dir():
        return None
    wanted = _pairing_names(pairing) if pairing else None
    failed = manual = 0
    for path in base.glob("match-*/match.json"):
        try:
            data = json.loads(path.read_text())
        except (OSError, ValueError):
            continue
        if not isinstance(data, dict) or data.get("status") != "abandoned":
            continue
        if wanted is not None:
            seats = data.get("seats") or {}
            names = tuple(sorted(
                str((seats.get(side) or {}).get("name") or "").upper()
                for side in ("white", "black")
            ))
            if names != wanted:
                continue
        if _reason_bucket(data.get("result")) == "failed":
            failed += 1
        else:
            manual += 1
    return failed, manual


class _SummaryLock:
    """Advisory lock shared by every writer of series-summary.json."""

    def __init__(self, path):
        self._lock_path = Path(str(path) + ".lock")

    def __enter__(self):
        import fcntl

        self._handle = open(self._lock_path, "a+")
        fcntl.flock(self._handle.fileno(), fcntl.LOCK_EX)
        return self

    def __exit__(self, exc_type, exc, tb):
        import fcntl

        try:
            fcntl.flock(self._handle.fileno(), fcntl.LOCK_UN)
        finally:
            self._handle.close()
        return False


def _summary_pairing(data):
    stored = data.get("pairing")
    if isinstance(stored, list) and stored:
        return sorted(str(name) for name in stored)
    return _pairing_of_matches(data.get("matches"))


def _read_summary(path):
    """Return (data, error). Exactly one of the two is None."""
    try:
        raw = Path(path).read_text()
    except FileNotFoundError:
        return None, FileNotFoundError(str(path))
    except OSError as exc:
        return None, exc
    try:
        data = json.loads(raw) if raw.strip() else {}
    except ValueError as exc:
        return None, exc
    if not isinstance(data, dict):
        return None, ValueError("summary is not an object")
    return data, None


def write_summary(path, rows, games_requested, players=None):
    players = players or [PLAYERS["gpt-oss"], PLAYERS["inkling"]]
    wins = {player["name"]: 0 for player in players}
    draws = 0
    for _, result in rows:
        first, score, second = result.split()[:3]
        if score == "1-0":
            wins[first] += 1
        elif score == "0-1":
            wins[second] += 1
        else:
            draws += 1
    pairing = _pairing_of(players)
    with _SummaryLock(path):
        persisted, error = _read_summary(path)
        prior_abandoned = 0
        same_pairing = persisted is not None and (
            not _summary_pairing(persisted) or _summary_pairing(persisted) == pairing
        )
        if persisted is not None and same_pairing:
            prior_abandoned = _to_abandoned(persisted.get("abandoned"))
            if prior_abandoned is None:
                print(f"warning: {path} has a non-numeric 'abandoned' value; treating it as 0",
                      file=sys.stderr)
                prior_abandoned = 0
        # Disk is authoritative: count matches flipped to abandoned for this
        # pairing. Survives crashes between archive and counter bump, never
        # double-counts a re-reset, and keeps other pairings out.
        disk = abandoned_on_disk(pairing=pairing)
        if disk is not None:
            abandoned_failed, abandoned_manual = disk
        elif same_pairing:
            prior_failed = _to_abandoned(persisted.get("abandoned_failed")) if persisted else 0
            prior_manual = _to_abandoned(persisted.get("abandoned_manual")) if persisted else 0
            if prior_failed is None or prior_manual is None:
                # Legacy summary without a split: keep the old aggregate as manual.
                abandoned_failed, abandoned_manual = 0, prior_abandoned
            else:
                abandoned_failed, abandoned_manual = prior_failed, prior_manual
        else:
            abandoned_failed = abandoned_manual = 0
        if same_pairing and prior_abandoned > abandoned_failed + abandoned_manual:
            print(f"warning: {path} listed {prior_abandoned} abandoned but only "
                  f"{abandoned_failed + abandoned_manual} abandoned match record(s) found on disk; "
                  f"using the on-disk count", file=sys.stderr)
        abandoned = abandoned_failed + abandoned_manual
        payload = {
            "games_requested": games_requested,
            "games_complete": len(rows),
            "wins": wins,
            "draws": draws,
            "abandoned": abandoned,
            "abandoned_failed": abandoned_failed,
            "abandoned_manual": abandoned_manual,
            "matches": [{"match": number, "result": result} for number, result in rows],
            "pairing": pairing,
        }
        payload["standings"] = standings_line(payload, players)
        Path(path).write_text(json.dumps(payload, indent=2) + "\n")



def standings_line(summary, players=None):
    """One-line celebration of a finished (or in-progress) series.

    Decisive: ``INKLING-BF16 won 6/10 games!!! (1 draw)``.
    Tied: ``Dead even: A 3 — 3 B across 6 games (+2 draws)``.
    All draws: ``All 10 games drawn — dead even``.
    """
    wins = dict(summary.get("wins") or {})
    draws = summary.get("draws", 0)
    complete = summary.get("games_complete", 0)
    if not complete:
        return "No games complete yet."
    game_word = "game" if complete == 1 else "games"
    if players:
        order = [player["name"] for player in players]
    else:
        order = sorted(wins, key=lambda name: (-wins.get(name, 0), name))
    ranked = sorted(order, key=lambda name: (-wins.get(name, 0), name))
    leader = ranked[0]
    leader_wins = wins.get(leader, 0)
    runner = ranked[1] if len(ranked) > 1 else None
    runner_wins = wins.get(runner, 0) if runner else 0
    draw_word = "draw" if draws == 1 else "draws"
    if leader_wins == 0 and runner_wins == 0:
        return f"All {complete} {game_word} drawn — dead even"
    if runner is not None and leader_wins == runner_wins:
        line = f"Dead even: {leader} {leader_wins} — {runner_wins} {runner} across {complete} {game_word}"
        if draws:
            line += f" (+{draws} {draw_word})"
        return line
    line = f"{leader} won {leader_wins}/{complete} {game_word}!!!"
    if draws:
        line += f" ({draws} {draw_word})"
    return line


def existing_series_rows(before_match):
    rows = []
    for path in sorted((ROOT / "games/chess").glob("match-*/match.json")):
        data = json.loads(path.read_text())
        if data.get("match", 0) < before_match:
            continue
        result = data.get("result") or ""
        if data.get("status") == "complete" and len(result.split()) == 3:
            rows.append((data["match"], result))
    return rows


def _load_persisted_summary(path, players=None):
    """Return a validated ``series-summary.json``-shaped dict, re-deriving
    ``standings`` when absent. ``None`` when missing or invalid."""
    try:
        raw = Path(path).read_text()
    except OSError:
        return None
    try:
        data = json.loads(raw) if raw.strip() else {}
    except (ValueError, json.JSONDecodeError):
        return None
    if not isinstance(data, dict) or not isinstance(data.get("matches"), list):
        return None
    if players is not None and "standings" not in data:
        try:
            data["standings"] = standings_line(data, players)
        except Exception:
            pass
    return data


RESET_TRUNCATE = (
    "moves.txt", "fen.txt", "decision_log.jsonl", "banner.txt", "result.txt",
    "white-model.log", "black-model.log", "series-runner.log", "stage_log.txt",
)
# series-summary.json intentionally kept: pairing tally and abandoned counters
# survive reset/retry via _load_persisted_summary / write_summary.
RESET_UNLINK = ("pending.txt", "thinking.txt")
RESET_PRESERVE = (
    "moves.txt", "decision_log.jsonl", "names.txt", "series-runner.log", "fen.txt",
    "white-model.log", "black-model.log", "stage_log.txt", "chat.log",
)


def abandon_live_matches(reason="reset", root=None):
    """Flip any match record still marked ``live`` to ``abandoned``.

    ``arcade start`` refuses when the newest match is still ``live``, so
    clearing only the live directory strands the next game behind
    "match-NNN is still live — pass --force to override".
    """
    root = Path(root) if root is not None else ROOT
    abandoned = []
    for path in (root / "games/chess").glob("match-*/match.json"):
        try:
            data = json.loads(path.read_text())
        except (OSError, ValueError):
            continue
        if data.get("status") != "live":
            continue
        data["status"] = "abandoned"
        data["result"] = f"abandoned by {reason}"
        data["ended"] = time.strftime("%Y-%m-%dT%H:%M:%S")
        path.write_text(json.dumps(data, indent=2) + "\n")
        abandoned.append(path.parent.name)
    return abandoned


def reset_live(live, reason="manual reset", players=None):
    """Abandon whatever is in ``live`` and return to a clean pre-game state.

    An interrupted game is evidence, so the partial transcript is copied to
    ``abandoned/<timestamp>/`` before anything is cleared. Returns the path
    archived, or ``None`` when there was nothing live to abandon.

    Archived matches under ``games/`` are never touched.

    The abandoned tally is rebuilt from match.json on disk by
    ``write_summary``; this function only flips live matches and archives the
    transcript. A completed game's leftover ``moves.txt`` is archived for
    forensics but never counts as abandoned.
    """
    live = Path(live)
    moves = (live / "moves.txt").read_text().split() if (live / "moves.txt").exists() else []
    changed = abandon_live_matches(reason=reason)
    saved = None
    if moves:
        saved = live / "abandoned" / time.strftime("%Y%m%dT%H%M%S")
        saved.mkdir(parents=True, exist_ok=True)
        for name in RESET_PRESERVE:
            source = live / name
            if source.exists():
                shutil.copy2(source, saved / name)
        (saved / "reason.txt").write_text(f"abandoned at ply {len(moves)}: {reason}\n")
    for name in RESET_TRUNCATE:
        path = live / name
        if path.exists():
            path.write_text("")
    for name in RESET_UNLINK:
        (live / name).unlink(missing_ok=True)
    for stale in live.glob("pending.stale.*.txt"):
        stale.unlink(missing_ok=True)
    if changed:
        # A reset should be visible in the summary immediately, not only after
        # the next game finishes. Rebuild the tally from what's on disk.
        _sync_abandoned_summary(live / "series-summary.json", players)
    return saved


def _sync_abandoned_summary(path, players=None):
    """Re-derive the abandoned tally in ``path`` from match.json records.

    No-op when the summary can't be read or the disk scan is unavailable.
    The pairing comes from ``players`` when given, otherwise from the summary's
    stored ``pairing`` field (the TUI reset path has no player objects handy).
    """
    path = Path(path)
    with _SummaryLock(path):
        data, error = _read_summary(path)
        if data is None:
            if error is None or isinstance(error, FileNotFoundError):
                return
            print(f"warning: could not read {path} ({error}); abandoned tally not updated",
                  file=sys.stderr)
            return
        pairing = _pairing_of(players) if players is not None else (data.get("pairing") or _summary_pairing(data))
        stored = _summary_pairing(data)
        if players is not None and stored and stored != pairing:
            return
        if not pairing:
            # No pairing to scope the scan to: counting every match abandoned
            # across all pairings would misattribute other series' resets.
            return
        disk = abandoned_on_disk(pairing=pairing)
        if disk is None:
            return
        failed, manual = disk
        data["abandoned_failed"] = failed
        data["abandoned_manual"] = manual
        data["abandoned"] = failed + manual
        data["pairing"] = pairing
        try:
            path.write_text(json.dumps(data, indent=2) + "\n")
        except OSError as exc:
            print(f"warning: could not write {path} ({exc}); abandoned tally not updated",
                  file=sys.stderr)


def apply_effort_override(players, effort):
    """Return players with every ``effort`` replaced by the CLI override.

    Kept separate from ``run_series`` so the override is unit-testable
    without launching a series. ``effort`` is passed through to the
    provider as ``reasoning_effort``; validation lives provider-side.
    """
    return [{**player, "effort": effort} for player in players]


class GameFailed(RuntimeError):
    """A single game exhausted all move retries and was abandoned.

    Carries the match number so the caller can mark it abandoned and keep
    the series running. Distinguishing this from other RuntimeErrors is what
    lets one bad ply fail one game instead of the whole 20-game series.
    """
    def __init__(self, match_number, cause):
        super().__init__(str(cause))
        self.match_number = match_number
        self.cause = cause


def parse_args():
    parser = argparse.ArgumentParser()
    parser.add_argument("--games", type=int, default=20)
    parser.add_argument("--live-dir", type=Path, default=DEFAULT_LIVE)
    parser.add_argument("--start-index", type=int, default=1)
    parser.add_argument("--resume-live", action="store_true")
    parser.add_argument("--config", type=Path,
                        help="TOML matchup file — path, or bundled preset name "
                             "(e.g. muse, muse-mistral, muse-inkling2; .toml optional)")
    parser.add_argument("--list-configs", action="store_true",
                        help="list bundled matchup presets and exit")
    parser.add_argument(
        "--effort",
        default=None,
        help="override every player's reasoning effort (e.g. low, medium, high); "
             "replaces the config file's effort for this run only",
    )
    parser.add_argument(
        "--reset",
        action="store_true",
        help="abandon an interrupted live game (kept under abandoned/) and start clean",
    )
    parser.add_argument(
        "--max-consecutive-failures",
        type=int,
        default=3,
        help="stop the series after this many games in a row are abandoned (0 disables the breaker)",
    )
    parser.add_argument(
        "--continue-on-failure",
        action="store_true",
        default=True,
        help="when a game exhausts all move retries, abandon it and continue "
             "the series instead of exiting 1 (default: on; pass "
             "--no-continue-on-failure to restore the old hard-fail)",
    )
    parser.add_argument(
        "--no-continue-on-failure",
        dest="continue_on_failure",
        action="store_false",
        help="disable --continue-on-failure",
    )
    return parser.parse_args()


def run_series():
    global live_dir, ROOT
    args = parse_args()
    if getattr(args, "list_configs", False):
        # shared discovery with arcade_app.bundled_configs (avoid import cycle at runtime)
        found: list[Path] = []
        try:
            pkg = files("arcade_cli").joinpath("configs")
            with as_file(pkg) as d:
                if d.is_dir():
                    found = sorted(d.glob("*.toml"))
        except Exception:
            pass
        if not found:
            for base in (ROOT / "configs", Path.cwd() / "configs"):
                if base.is_dir():
                    f = sorted(base.glob("*.toml"))
                    if f:
                        found = f
                        break
        for p in found:
            print(p.stem)
        return
    players = load_players(args.config)
    if args.effort is not None:
        players = apply_effort_override(players, args.effort)
    live_dir = args.live_dir.resolve()
    ROOT = resolve_root(live_dir)
    live_dir.mkdir(parents=True, exist_ok=True)
    series_log = live_dir / "series-runner.log"
    summary = live_dir / "series-summary.json"
    if args.reset:
        if args.resume_live:
            raise ValueError("--reset and --resume-live are mutually exclusive")
        saved = reset_live(live_dir, players=players)
        print(f"reset: abandoned transcript kept at {saved}" if saved else "reset: live directory was already clean")
    if args.start_index < 1 or args.start_index > args.games:
        raise SystemExit("--start-index must be between 1 and --games")
    if args.start_index == 1 and not args.resume_live:
        # Same pairing + persisted summary -> keep the counter running instead
        # of resetting to 0. Different pairing -> fresh start.
        persisted = _load_persisted_summary(summary, players)
        wanted_names = {player["name"] for player in players}
        persisted_pairing = set(_summary_pairing(persisted)) if persisted else set()
        if persisted is not None and (not persisted_pairing or persisted_pairing == wanted_names):
            completed = [(row["match"], row["result"]) for row in persisted.get("matches", [])]
            if series_log.exists() and series_log.read_text().strip():
                append(series_log, "---")
            append(series_log, f"CONTINUING {wanted_names} at {len(completed)} complete (from {summary.name})")
        else:
            # Different pairing (or unreadable summary): start fresh rather than
            # inherit the other pairing's standings and abandoned tally.
            series_log.write_text("")
            completed = []
    else:
        completed = existing_series_rows(next_match_number() - args.start_index + 1)
        append(series_log, f"RESUME at game {args.start_index}/{args.games}")
    if args.effort is not None:
        append(series_log, f"EFFORT override: {args.effort} (replaces config for this run)")
    resume_live = args.resume_live
    failures = 0
    consecutive_failures = 0
    max_consecutive = getattr(args, "max_consecutive_failures", 3)
    stopped_early = False
    for game_index in range(args.start_index, args.games + 1):
        if game_index % 2:
            white, black = players
        else:
            white, black = players[1], players[0]
        try:
            completed.append(play_one(
                live_dir, game_index, args.games, white, black, series_log,
                resume_live=resume_live,
            ))
            consecutive_failures = 0
        except GameFailed as exc:
            if not getattr(args, "continue_on_failure", True):
                raise
            failures += 1
            consecutive_failures += 1
            # Abandon this game's match.json (via reset_live) so the next arcade
            # start isn't blocked by a still-live record, keep the partial
            # transcript for forensics, and tally the abandon in the summary.
            tag = f"match-{exc.match_number:03d}"
            append(series_log, f"GAME {game_index}/{args.games} {tag} ABANDONED after retries: {exc.cause}")
            print(f"game {game_index} abandoned ({tag}): {exc.cause} — continuing series", file=sys.stderr)
            try:
                saved = reset_live(live_dir, reason=f"game failed: {exc.cause}", players=players)
            except Exception as reset_exc:  # noqa: BLE001 - best-effort cleanup
                saved = None
                append(series_log, f"  (reset after failure also failed: {reset_exc})")
            if saved:
                append(series_log, f"  abandoned transcript kept at {saved}")
            # Don't count this game as completed; write summary from real results.
            # The abandoned tally is rebuilt from match.json on disk in write_summary.
            write_summary(summary, completed, args.games, players)
            resume_live = False
            if max_consecutive and consecutive_failures >= max_consecutive:
                append(series_log, f"STOPPING after {consecutive_failures} consecutive abandoned games (--max-consecutive-failures={max_consecutive}); {len(completed)}/{args.games} games complete")
                print(f"stopping series after {consecutive_failures} consecutive abandoned games ({len(completed)}/{args.games} complete)", file=sys.stderr)
                stopped_early = True
                break
            continue
        resume_live = False
        write_summary(summary, completed, args.games, players)
    if stopped_early:
        append(series_log, f"SERIES STOPPED EARLY: {len(completed)}/{args.games} games complete ({failures} abandoned after retries)")
    elif failures:
        append(series_log, f"SERIES COMPLETE: {args.games} games ({failures} abandoned after retries)")
    else:
        append(series_log, f"SERIES COMPLETE: {args.games} games")
    try:
        final = standings_line(json.loads(summary.read_text()), players)
    except (OSError, ValueError):
        final = standings_line(
            {"games_complete": len(completed),
             "wins": {}, "draws": 0},
            players,
        )
    append(series_log, f"STANDINGS: {final}")
    if stopped_early:
        print(f"SERIES STOPPED EARLY: {len(completed)}/{args.games} games complete — {final}", file=sys.stderr)
        raise SystemExit(2)
    print(f"SERIES COMPLETE: {args.games} games — {final}")


def main():
    try:
        run_series()
    except KeyboardInterrupt:
        raise SystemExit(130) from None
    except (ValueError, subprocess.CalledProcessError) as exc:
        detail = getattr(exc, "stderr", None) or str(exc)
        raise SystemExit(f"ai-agent-arcade: {detail.strip()}") from None


if __name__ == "__main__":
    main()
