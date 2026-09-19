"""jevgrep — instant semantic code search.

Two-stage pipeline:
  1. Fast local candidate pass (ripgrep, or a pure-Python fallback) narrows the
     whole repo down to a shortlist of the most keyword-relevant lines.
  2. One batched call to TypeSafe's Jev model (Cloudflare Workers AI) re-ranks
     that shortlist by *meaning*, using a single `choice` question whose options
     are the candidates. The returned per-choice probabilities are the scores.

The heavy lifting (scanning the repo) stays local and fast; exactly one network
call does the semantic ranking, so it feels like grep, not a chatbot.
"""

from __future__ import annotations

import argparse
import json
import os
import re
import shutil
import subprocess
import sys
import time
from dataclasses import dataclass
from pathlib import Path

try:
    import requests
except ImportError:  # pragma: no cover - guidance only
    print("jevgrep: missing dependency 'requests'. Run: pip install requests", file=sys.stderr)
    raise SystemExit(2)

OPENROUTER_URL = "https://openrouter.ai/api/alpha/decisions"
DEFAULT_MODEL = "typesafe/jev-1.13"

# Directories that never hold source worth searching.
SKIP_DIRS = {
    ".git", ".hg", ".svn", "node_modules", "dist", "build", "target",
    "__pycache__", ".venv", "venv", ".mypy_cache", ".pytest_cache",
    ".next", ".cache", "vendor", ".idea", ".vscode",
}
# Only these extensions are scanned by the Python fallback (ripgrep uses its own
# smart defaults + .gitignore and does not need this list).
TEXT_EXTS = {
    ".py", ".js", ".ts", ".tsx", ".jsx", ".go", ".rs", ".rb", ".java", ".kt",
    ".c", ".h", ".cpp", ".hpp", ".cc", ".cs", ".php", ".swift", ".scala",
    ".sh", ".bash", ".zsh", ".sql", ".html", ".css", ".scss", ".vue", ".svelte",
    ".md", ".txt", ".toml", ".yaml", ".yml", ".json", ".ini", ".cfg", ".env",
}

# Words too generic to help the keyword pass; dropped from queries.
STOPWORDS = {
    "the", "a", "an", "and", "or", "of", "to", "in", "on", "at", "for", "with",
    "is", "are", "was", "were", "be", "been", "being", "do", "does", "did",
    "where", "what", "which", "who", "how", "why", "when", "that", "this",
    "it", "its", "from", "by", "as", "if", "then", "than", "into", "out",
    "s", "me", "my", "find", "show", "get", "code", "function", "method",
}


@dataclass
class Candidate:
    path: str      # repo-relative, forward slashes
    line: int      # 1-based
    text: str      # the matched line, trimmed
    kw_hits: int   # distinct query keywords present on the line


def tokenize(query: str) -> list[str]:
    """Query -> distinct lowercase keywords, stopwords removed."""
    words = re.findall(r"[A-Za-z0-9_]+", query.lower())
    out: list[str] = []
    seen: set[str] = set()
    for w in words:
        if len(w) < 2 or w in STOPWORDS or w in seen:
            continue
        seen.add(w)
        out.append(w)
    return out


def _count_hits(text: str, keywords: list[str]) -> int:
    low = text.lower()
    return sum(1 for k in keywords if k in low)


def candidates_ripgrep(root: Path, keywords: list[str], limit: int) -> list[Candidate]:
    """Use ripgrep for the candidate pass. Returns [] if rg is unavailable."""
    rg = shutil.which("rg")
    if not rg:
        return []
    args = [rg, "--line-number", "--no-heading", "--color", "never",
            "--ignore-case", "--max-columns", "400", "--max-filesize", "2M"]
    for k in keywords:
        args += ["-e", re.escape(k)]
    args.append(".")
    try:
        proc = subprocess.run(
            args, cwd=str(root), capture_output=True, text=True,
            encoding="utf-8", errors="replace", timeout=30,
        )
    except (OSError, subprocess.SubprocessError):
        return []
    # rg exits 1 when there are simply no matches; that's fine.
    lines = proc.stdout.splitlines()
    return _rank_lines(lines, keywords, limit)


def _rank_lines(rg_lines: list[str], keywords: list[str], limit: int) -> list[Candidate]:
    scored: list[Candidate] = []
    for raw in rg_lines:
        # format: relpath:lineno:text
        parts = raw.split(":", 2)
        if len(parts) < 3:
            continue
        path, lineno, text = parts
        if not lineno.isdigit():
            continue
        text = text.strip()
        if not text:
            continue
        hits = _count_hits(text, keywords)
        if hits == 0:
            continue
        scored.append(Candidate(
            path=path.replace("\\", "/"),
            line=int(lineno),
            text=text[:200],
            kw_hits=hits,
        ))
    # More distinct keywords on a line = stronger candidate; break ties by shorter line.
    scored.sort(key=lambda c: (-c.kw_hits, len(c.text)))
    return scored[:limit]


def candidates_python(root: Path, keywords: list[str], limit: int) -> list[Candidate]:
    """Pure-Python fallback candidate pass (no ripgrep required)."""
    collected: list[str] = []
    for dirpath, dirnames, filenames in os.walk(root):
        dirnames[:] = [d for d in dirnames
                       if d not in SKIP_DIRS and not d.endswith(".egg-info")]
        for fn in filenames:
            if Path(fn).suffix.lower() not in TEXT_EXTS:
                continue
            fp = Path(dirpath) / fn
            try:
                if fp.stat().st_size > 2_000_000:
                    continue
                with fp.open("r", encoding="utf-8", errors="replace") as fh:
                    rel = fp.relative_to(root).as_posix()
                    for i, line in enumerate(fh, 1):
                        low = line.lower()
                        if any(k in low for k in keywords):
                            collected.append(f"{rel}:{i}:{line.rstrip()}")
            except (OSError, ValueError):
                continue
    return _rank_lines(collected, keywords, limit)


def find_candidates(root: Path, keywords: list[str], limit: int) -> tuple[list[Candidate], str]:
    cands = candidates_ripgrep(root, keywords, limit)
    if cands:
        return cands, "ripgrep"
    return candidates_python(root, keywords, limit), "python"


def build_request(query: str, cands: list[Candidate], model: str) -> dict:
    """One `choice` question; each candidate is an option keyed c0..cN.

    OpenRouter's Decisions endpoint takes {model, state, questions} at the top
    level (unlike Cloudflare Workers AI, which nested state/questions under
    `input`).
    """
    criteria = {
        f"c{i}": f"{c.path}:{c.line}: {c.text}"
        for i, c in enumerate(cands)
    }
    return {
        "model": model,
        "state": f"Code search query: {query}",
        "questions": {
            "match": {
                "type": "choice",
                "instructions": (
                    "Each choice is a candidate code location formatted as "
                    "'path:line: snippet'. Select the candidate whose code is "
                    "the best semantic match for the search query in the state. "
                    "Judge by intent and behavior, not just shared keywords."
                ),
                "criteria": criteria,
            }
        },
    }


def parse_probabilities(payload: dict) -> dict[str, float]:
    """Pull the choice probabilities out of Cloudflare's response envelope.

    Cloudflare wraps model output as {result: ..., success: bool, errors: [...]}.
    The Jev result carries answers.<name>.{choice, probabilities, confidence}.
    """
    if isinstance(payload.get("success"), bool) and not payload["success"]:
        errs = payload.get("errors") or payload.get("messages") or "unknown error"
        raise RuntimeError(f"API error: {errs}")
    if isinstance(payload.get("error"), dict):  # OpenAI/OpenRouter-style error
        raise RuntimeError(f"API error: {payload['error'].get('message', payload['error'])}")
    result = payload.get("result", payload)
    answers = result.get("answers")
    if answers is None and isinstance(result.get("output"), dict):
        answers = result["output"].get("answers")
    if not isinstance(answers, dict) or "match" not in answers:
        raise RuntimeError(f"Unexpected response shape: {json.dumps(payload)[:400]}")
    ans = answers["match"]
    probs = ans.get("probabilities")
    if isinstance(probs, dict) and probs:
        return {k: float(v) for k, v in probs.items()}
    # Degrade gracefully: no distribution, just the single chosen option.
    choice = ans.get("choice")
    if choice is not None:
        return {str(choice): 1.0}
    raise RuntimeError(f"Response had no probabilities or choice: {json.dumps(ans)[:400]}")


def rank(cands: list[Candidate], probs: dict[str, float]) -> list[tuple[Candidate, float]]:
    ranked = []
    for i, c in enumerate(cands):
        ranked.append((c, probs.get(f"c{i}", 0.0)))
    ranked.sort(key=lambda t: t[1], reverse=True)
    return ranked


def call_jev(req: dict, api_key: str, timeout: float) -> dict:
    resp = requests.post(
        OPENROUTER_URL,
        headers={
            "Authorization": f"Bearer {api_key}",
            "Content-Type": "application/json",
            "HTTP-Referer": "https://github.com/zaydmulani09/jevgrep",
            "X-Title": "jevgrep",
        },
        json=req,
        timeout=timeout,
    )
    if resp.status_code >= 400:
        raise RuntimeError(f"HTTP {resp.status_code}: {resp.text[:400]}")
    return resp.json()


def load_env(root: Path) -> None:
    """Load .env from the search root or cwd (real env vars still win)."""
    try:
        from dotenv import load_dotenv
    except ImportError:
        return
    for candidate in (root / ".env", Path.cwd() / ".env"):
        if candidate.is_file():
            load_dotenv(candidate, override=False)


# ---- output ---------------------------------------------------------------

def _color(enabled: bool):
    if enabled:
        return dict(cyan="\033[36m", green="\033[32m", dim="\033[2m", reset="\033[0m", bold="\033[1m")
    return dict(cyan="", green="", dim="", reset="", bold="")


def print_results(query: str, ranked: list[tuple[Candidate, float]], limit: int,
                  engine: str, elapsed_ms: float, use_color: bool) -> None:
    c = _color(use_color)
    shown = [(cand, p) for cand, p in ranked if p > 0][:limit] or ranked[:limit]
    for cand, prob in shown:
        loc = f"{cand.path}:{cand.line}"
        print(f"{c['cyan']}{loc}{c['reset']}  "
              f"{c['green']}{prob * 100:5.1f}%{c['reset']}  "
              f"{cand.text}")
    print(f"{c['dim']}-- {len(shown)} results | candidates via {engine} | {elapsed_ms:.0f} ms{c['reset']}",
          file=sys.stderr)


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(
        prog="jevgrep",
        description="Semantic code search: keyword shortlist locally, meaning-ranked by TypeSafe Jev.",
    )
    ap.add_argument("query", help="natural-language query, e.g. \"auth check before writing to the db\"")
    ap.add_argument("-p", "--path", default=".", help="repo root to search (default: cwd)")
    ap.add_argument("-n", "--limit", type=int, default=10, help="results to show (default: 10)")
    ap.add_argument("-c", "--candidates", type=int, default=30,
                    help="shortlist size sent to Jev (default: 30, keep <=50)")
    ap.add_argument("--model", default=DEFAULT_MODEL, help=f"model id (default: {DEFAULT_MODEL})")
    ap.add_argument("--timeout", type=float, default=20.0, help="API timeout seconds")
    ap.add_argument("--dry-run", action="store_true",
                    help="show local candidates only; no API call (no token needed)")
    ap.add_argument("--json", action="store_true", help="emit JSON instead of text")
    ap.add_argument("--no-color", action="store_true", help="disable ANSI color")
    args = ap.parse_args(argv)

    # Matched source lines can hold arbitrary Unicode; Windows consoles default
    # to cp1252 and would crash on it. Force UTF-8 and replace anything unmappable.
    for stream in (sys.stdout, sys.stderr):
        try:
            stream.reconfigure(encoding="utf-8", errors="replace")
        except (AttributeError, ValueError):
            pass

    root = Path(args.path).resolve()
    if not root.is_dir():
        print(f"jevgrep: not a directory: {root}", file=sys.stderr)
        return 2
    load_env(root)

    keywords = tokenize(args.query)
    if not keywords:
        print("jevgrep: query has no searchable keywords", file=sys.stderr)
        return 2

    t0 = time.perf_counter()
    cands, engine = find_candidates(root, keywords, max(1, args.candidates))
    if not cands:
        print(f"jevgrep: no candidate lines matched keywords {keywords}", file=sys.stderr)
        return 1

    use_color = (not args.no_color) and sys.stdout.isatty()

    if args.dry_run:
        elapsed = (time.perf_counter() - t0) * 1000
        if args.json:
            print(json.dumps([c.__dict__ for c in cands], indent=2))
        else:
            c = _color(use_color)
            for cand in cands:
                print(f"{c['cyan']}{cand.path}:{cand.line}{c['reset']}  "
                      f"{c['dim']}[{cand.kw_hits} kw]{c['reset']}  {cand.text}")
            print(f"{c['dim']}-- {len(cands)} candidates | {engine} | {elapsed:.0f} ms | dry-run{c['reset']}",
                  file=sys.stderr)
        return 0

    api_key = os.getenv("OPENROUTER_API_KEY")
    if not api_key:
        print("jevgrep: set OPENROUTER_API_KEY (in .env or environment). "
              "See README. Use --dry-run to skip the API.",
              file=sys.stderr)
        return 2

    req = build_request(args.query, cands, args.model)
    try:
        payload = call_jev(req, api_key, args.timeout)
        probs = parse_probabilities(payload)
    except (requests.RequestException, RuntimeError) as e:
        print(f"jevgrep: {e}", file=sys.stderr)
        return 1

    ranked = rank(cands, probs)
    elapsed = (time.perf_counter() - t0) * 1000

    if args.json:
        out = [{"path": c.path, "line": c.line, "score": p, "text": c.text}
               for c, p in ranked if p > 0][:args.limit]
        print(json.dumps(out, indent=2))
    else:
        print_results(args.query, ranked, args.limit, engine, elapsed, use_color)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
