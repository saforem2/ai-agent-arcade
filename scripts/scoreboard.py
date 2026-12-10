#!/usr/bin/env python3
"""Regenerate the README scoreboard from archived match.json files.

Writes two artifacts:

  docs/scoreboard.json   machine-readable summary (committed)
  README.md              block between <!-- scoreboard:start --> / <!-- scoreboard:end -->

Run:  uv run python scripts/scoreboard.py          # rewrite both
      uv run python scripts/scoreboard.py --print  # print the README block, touch nothing

Rows are keyed by the ``configs/*.toml`` preset whose seat names match the
match. Pairings that match no preset are listed under "unmatched" rather than
silently dropped. Only ``status=complete`` matches are scored; abandoned
matches are split into ``failed`` (runner gave up on the game) and ``manual``
(reset via ``--reset`` / ``R``) using the ``result`` string written by
``arcade_cli.series``.
"""
from __future__ import annotations

import argparse
import datetime
import json
import re
import sys
import tomllib
from collections import defaultdict
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
MATCH_GLOB = "games/chess/match-*/match.json"
CONFIG_GLOB = "configs/*.toml"
RESULT_RE = re.compile(r"^(\S+)\s+(1-0|0-1|1/2-1/2)\s+(\S+)$")
START = "<!-- scoreboard:start -->"
END = "<!-- scoreboard:end -->"


def load_presets(root: Path = ROOT):
    """Map frozenset(seat names) -> preset label (config file stem)."""
    out = {}
    for path in sorted(root.glob(CONFIG_GLOB)):
        try:
            data = tomllib.loads(path.read_text())
        except Exception:
            continue
        names = []
        for key, value in (data.get("players") or {}).items():
            if isinstance(value, dict) and value.get("name"):
                names.append(str(value["name"]))
        if len(names) >= 2:
            out[frozenset(names)] = path.stem
    return out


def collect(root: Path = ROOT):
    presets = load_presets(root)
    rows = defaultdict(lambda: {"wins": defaultdict(int), "draws": 0, "games": 0,
                                "abandoned_failed": 0, "abandoned_manual": 0,
                                "seats": None, "preset": None})
    for path in sorted(root.glob(MATCH_GLOB)):
        try:
            data = json.loads(path.read_text())
        except Exception:
            continue
        seats = data.get("seats") or {}
        white = (seats.get("white") or {}).get("name")
        black = (seats.get("black") or {}).get("name")
        if not white or not black:
            continue
        pair = frozenset((white, black))
        preset = presets.get(pair)
        key = preset or " / ".join(sorted(pair))
        row = rows[key]
        row["preset"] = preset
        row["seats"] = sorted(pair)
        if data.get("status") == "abandoned":
            reason = str(data.get("result") or "").lower()
            row["abandoned_failed" if "game failed" in reason else "abandoned_manual"] += 1
            continue
        if data.get("status") != "complete":
            continue
        m = RESULT_RE.match(str(data.get("result") or "").strip())
        if not m:
            continue
        left, score, right = m.groups()
        row["games"] += 1
        if score == "1/2-1/2":
            row["draws"] += 1
            continue
        row["wins"][left if score == "1-0" else right] += 1
    return rows


def render_markdown(rows, generated: str) -> str:
    lines = [
        START,
        f"_Generated from `games/chess/` on {generated} by `scripts/scoreboard.py`; source of truth is `docs/scoreboard.json`. Re-run the script to refresh._",
        "",
        "| Preset | Seats | Win–loss–draw | Games | Abandoned (failed / manual) |",
        "|---|---|---|---:|---|",
    ]
    tot = {"games": 0, "draws": 0, "failed": 0, "manual": 0}
    win_totals = defaultdict(int)
    ordered = sorted(rows.items(), key=lambda kv: (-(kv[1]["games"]), kv[0]))
    for key, row in ordered:
        seats = row["seats"] or key.split(" / ")
        wins = dict(sorted(row["wins"].items(), key=lambda kv: (-kv[1], kv[0])))
        wld = " · ".join(f"{name} {n}" for name, n in wins.items()) or "—"
        abandoned = f"{row['abandoned_failed']} / {row['abandoned_manual']} ({row['abandoned_failed'] + row['abandoned_manual']})"
        label = f"`{row['preset']}`" if row["preset"] else f"{key} *(no matching config)*"
        lines.append(f"| {label} | {' vs '.join(seats)} | {wld} · {row['draws']} draws | {row['games']} | {abandoned} |")
        tot["games"] += row["games"]
        tot["draws"] += row["draws"]
        tot["failed"] += row["abandoned_failed"]
        tot["manual"] += row["abandoned_manual"]
        for name, n in wins.items():
            win_totals[name] += n
    lines.append(f"| **All** | — | — | **{tot['games']}** | **{tot['failed']} / {tot['manual']} ({tot['failed'] + tot['manual']})** |")
    lines += [
        "",
        "Only `status=complete` matches are scored. `Abandoned` splits runner-abandoned games (`failed`: model never produced a legal move / ran out of retries) from manual resets (`manual`: you pressed `R` or passed `--reset`). Rows are keyed by `configs/*.toml` preset matched on seat names; a pairing with no matching preset is listed on its own row.",
        "",
        "Counts come from this machine's `games/chess/` archive; only `match-009` and `match-171` are committed to the repo, so a fresh clone reproduces only those rows.",
        END,
    ]
    return "\n".join(lines)


def to_json(rows, generated: str) -> dict:
    out = {"generated": generated, "source": "games/chess/match-*/match.json", "presets": {}}
    for key, row in sorted(rows.items()):
        out["presets"][key] = {
            "matched_config": row["preset"],
            "seats": row["seats"],
            "wins": dict(sorted(row["wins"].items())),
            "draws": row["draws"],
            "games": row["games"],
            "abandoned_failed": row["abandoned_failed"],
            "abandoned_manual": row["abandoned_manual"],
        }
    return out


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--print", action="store_true", help="print the README block; write nothing")
    args = ap.parse_args()
    generated = datetime.date.today().isoformat()
    rows = collect()
    block = render_markdown(rows, generated)
    if args.print:
        print(block)
        return 0
    readme = ROOT / "README.md"
    text = readme.read_text()
    if START in text and END in text:
        head, rest = text.split(START, 1)
        _, tail = rest.split(END, 1)
        text = head + block + tail
    else:
        marker = "### Running scoreboard"
        idx = text.find(marker)
        if idx == -1:
            print("error: no scoreboard markers and no '### Running scoreboard' heading in README.md", file=sys.stderr)
            return 1
        line_end = text.index("\n", idx) + 1
        text = text[:line_end] + "\n" + block + "\n" + text[line_end:]
    readme.write_text(text)
    (ROOT / "docs" / "scoreboard.json").write_text(json.dumps(to_json(rows, generated), indent=2) + "\n")
    total = sum(r["games"] for r in rows.values())
    print(f"README.md + docs/scoreboard.json updated ({total} completed games across {len(rows)} pairings)")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
